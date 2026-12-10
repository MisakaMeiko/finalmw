#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书推送通道（零第三方依赖，只用 urllib）。

两种接入方式，配置里 mode 选一个：

    mode=app       企业自建应用机器人（推荐）
                   → tenant_access_token + POST /open-apis/im/v1/messages
                   → 可以给「指定 open_id 的用户」发单聊，也能发群（chat_id）
                   → 前提：自建应用 + 机器人能力 + 权限 im:message:send_as_bot
                           且目标用户在本企业内、在应用可用范围内

    mode=webhook   群自定义机器人
                   → POST https://open.feishu.cn/open-apis/bot/v2/hook/TOKEN
                   → 只能发到「这个 webhook 所在的群」，不能单聊指定用户
                   → 优点：5 分钟接完，不需要管理员建应用

    mode=off       不推送（默认）

配置（config.ini）：

    [feishu]
    mode=app
    app_id=cli_xxxxxxxxxxxx
    app_secret=xxxxxxxxxxxxxxxxxxxxxxxx
    to_opens=ou_aaa,ou_bbb          ; 单聊接收人（open_id），逗号分隔
    to_chats=oc_ccc                 ; 可选，群接收（chat_id）
    webhook=                        ; mode=webhook 时填
    sign_secret=                    ; webhook 开了「签名校验」时填
    max_items=4                     ; 一条卡片最多列几件
    with_image=0                    ; 1 = 上传缩略图到飞书（多一次 API，慢）
    min_interval_ms=250             ; 单个接收人两次推送最小间隔（飞书限 5 QPS/人）

命令行自测：

    python mw_feishu.py --dry-run                    # 只打印卡片 JSON，不发
    python mw_feishu.py --to ou_xxx --text "hello"   # 发纯文本
    python mw_feishu.py --to ou_xxx                  # 发一条样例上新卡片
"""

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from safe_network import api_base, fetch_product_image, limited_read, product_url

BASE = "https://open.feishu.cn"
TIMEOUT = 12
MAX_ITEMS_DEFAULT = 4
UUID_MAX = 50

# 常见错误码 → 人话
ERR_HINT = {
    99991661: "tenant_access_token 无效/过期（检查 app_id/app_secret 是否同一应用）",
    99991663: "tenant_access_token 不匹配（可能用了别的应用或授权的 token）",
    99991664: "token 类型不对（要用 tenant_access_token，不是 user_access_token）",
    99991672: "应用没有该接口权限：去开放平台「权限管理」勾上消息里列出的 scope 并发布版本",
    99991668: "应用未启用机器人能力：应用能力 → 机器人 → 添加",
    99991400: "请求参数不合法（content 必须是 JSON 字符串，不是对象）",
    230001: "消息内容为空/格式错误",
    230002: "机器人不在该群，或被移出",
    230006: "机器人对该用户不可用：检查用户是否在应用可用范围",
    230013: "接收人不存在或不在应用可用范围（open_id 与 app 不匹配也会这样）",
    230020: "触发频控（同一用户 5 QPS / 1000 次每分钟）",
    230027: "没有发送权限（权限未生效，重新发布应用版本）",
    230098: "群 chat_id 无效",
}
TOKEN_INVALID = (99991661, 99991663, 99991664)
# check() 用到的 1x1 透明 PNG（只用来探上传权限，不会真的发出去）
_PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")


class FeishuError(RuntimeError):
    def __init__(self, code, msg, path=""):
        self.code = code
        self.msg = msg
        self.path = path
        hint = ERR_HINT.get(code)
        super().__init__(f"[{code}] {msg}" + (f" → {hint}" if hint else "") +
                         (f" ({path})" if path else ""))


def _json_bytes(obj):
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _post(url, body, headers=None, timeout=TIMEOUT):
    req = urllib.request.Request(url, data=_json_bytes(body), method="POST")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            raw = limited_read(r)
            code = r.status
    except urllib.error.HTTPError as e:
        raw = limited_read(e)
        code = e.code
    try:
        return code, json.loads(raw.decode("utf-8"))
    except Exception:
        return code, {"code": -1, "msg": raw[:400].decode("utf-8", "replace")}


def _get(url, headers=None, timeout=TIMEOUT):
    req = urllib.request.Request(url, method="GET")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(limited_read(r).decode("utf-8"))


def _multipart(fields, files):
    """极简 multipart/form-data，避开来路不明的第三方包。files: {name: (filename, bytes, mime)}"""
    boundary = "----mwfeishu" + hashlib.sha1(os.urandom(8)).hexdigest()
    out = bytearray()
    for k, v in fields.items():
        out += f"--{boundary}\r\n".encode()
        out += f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode()
        out += str(v).encode() + b"\r\n"
    for k, (fn, data, mime) in files.items():
        out += f"--{boundary}\r\n".encode()
        out += (f'Content-Disposition: form-data; name="{k}"; filename="{fn}"\r\n'
                f"Content-Type: {mime}\r\n\r\n").encode()
        out += data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


class Feishu:
    """app 模式客户端（纯标准库）：token 缓存 + 自动续期 + 幂等 uuid + 按接收人限速。"""

    name = "http"

    def __init__(self, app_id, app_secret, base=None, timeout=TIMEOUT,
                 min_interval=0.25, verbose=False):
        self.app_id = app_id
        self.app_secret = app_secret
        # FEISHU_BASE 只给自测（指向本地假服务器）用，线上不要设
        self.base = api_base(base or os.environ.get("FEISHU_BASE") or BASE)
        self.timeout = timeout
        self.min_interval = max(0.0, float(min_interval))
        self.verbose = verbose
        self._token = ""
        self._token_exp = 0.0
        self._lock = threading.Lock()
        self._last = {}            # receive_id -> 上次发送时间

    # ---------------------------------------------------------------- token
    def token(self, force=False):
        with self._lock:
            now = time.time()
            if not force and self._token and now < self._token_exp:
                return self._token
            code, r = _post(f"{self.base}/open-apis/auth/v3/tenant_access_token/internal",
                            {"app_id": self.app_id, "app_secret": self.app_secret},
                            timeout=self.timeout)
            if not 200 <= code < 300 or r.get("code") != 0 or not r.get("tenant_access_token"):
                raise FeishuError(r.get("code", code), r.get("msg", "获取 tenant_access_token 失败"),
                                  "/auth/v3/tenant_access_token/internal")
            self._token = r["tenant_access_token"]
            self._token_exp = now + max(60, int(r.get("expire", 7200)) - 300)
            return self._token

    def _auth_post(self, path, body):
        for attempt in (0, 1):
            tk = self.token(force=attempt > 0)
            code, r = _post(f"{self.base}{path}", body,
                            {"Authorization": f"Bearer {tk}"}, timeout=self.timeout)
            if r.get("code") in TOKEN_INVALID and attempt == 0:
                continue
            if not 200 <= code < 300 or r.get("code") != 0:
                raise FeishuError(r.get("code", code), r.get("msg", "飞书接口报错"), path)
            return r.get("data") or r
        raise FeishuError(-1, "token 重试后仍失败", path)

    # ---------------------------------------------------------------- 限速
    def _wait_slot(self, receive_id):
        # Serialize per-recipient pacing and bound cache growth.
        with self._lock:
            last = self._last.get(receive_id, 0.0)
            gap = time.time() - last
            if gap < self.min_interval:
                time.sleep(self.min_interval - gap)
            self._last[receive_id] = time.time()
            if len(self._last) > 4096:
                now = time.time()
                self._last = dict(list(self._last.items())[-2048:])

    # ---------------------------------------------------------------- 发消息
    def send(self, receive_id, msg_type, content, id_type="open_id", uuid=None):
        """content 传 dict，这里负责序列化成飞书要的 JSON 字符串。"""
        if isinstance(content, (dict, list)):
            content = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
        # 官方限制：卡片/富文本 30KB，纯文本 150KB（错误码 230025）
        limit = 150 * 1024 if msg_type == "text" else 30 * 1024
        if len(content.encode("utf-8")) > limit:
            raise FeishuError(-1, f"消息体 {len(content.encode('utf-8'))} 字节超过 {limit} 上限（230025）")
        body = {"receive_id": receive_id, "msg_type": msg_type, "content": content}
        if uuid:
            body["uuid"] = str(uuid)[:UUID_MAX]
        self._wait_slot(receive_id)
        q = urllib.parse.urlencode({"receive_id_type": id_type})
        data = self._auth_post(f"/open-apis/im/v1/messages?{q}", body)
        mid = (data or {}).get("message_id")
        if self.verbose:
            print(f"[飞书] {id_type}={receive_id} {msg_type} → message_id={mid}")
        return mid

    def send_text(self, receive_id, text, id_type="open_id", uuid=None):
        return self.send(receive_id, "text", {"text": text}, id_type, uuid)

    def send_card(self, receive_id, card, id_type="open_id", uuid=None):
        return self.send(receive_id, "interactive", card, id_type, uuid)

    # ---------------------------------------------------------------- 图片
    def upload_image(self, data, filename="thumb.jpg"):
        tk = self.token()
        body, ctype = _multipart({"image_type": "message"},
                                 {"image": (filename, data, "image/jpeg")})
        req = urllib.request.Request(f"{self.base}/open-apis/im/v1/images", data=body, method="POST")
        req.add_header("Content-Type", ctype)
        req.add_header("Authorization", f"Bearer {tk}")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                r_obj = json.loads(limited_read(r).decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                r_obj = json.loads(limited_read(e).decode("utf-8"))
            except Exception:
                r_obj = {"code": e.code, "msg": "上传图片失败"}
        if r_obj.get("code") not in (0, None) or not (r_obj.get("data") or {}).get("image_key"):
            raise FeishuError(r_obj.get("code", -1), r_obj.get("msg", "上传图片失败"), "/im/v1/images")
        return r_obj["data"]["image_key"]


class FeishuSDK:
    """官方 lark-oapi 后端，与 Feishu 同接口（send_text / send_card / upload_image）。

    SDK 自己管 tenant_access_token（内置缓存 + 提前续期 + 失效重试），
    这层只补三件它不管的事：错误码翻译、按接收人限速、卡片/图片请求装配。

    import 失败不在这里爆炸 —— 由 make_client() 决定退回纯标准库实现。
    """

    name = "sdk"

    def __init__(self, app_id, app_secret, base=None, timeout=TIMEOUT,
                 min_interval=0.25, verbose=False):
        import lark_oapi as lark
        self._lark = lark
        self.app_id = app_id
        self.app_secret = app_secret
        self.base = api_base(base or os.environ.get("FEISHU_BASE") or BASE)
        self.timeout = timeout
        self.min_interval = max(0.0, float(min_interval))
        self.verbose = verbose
        self._lock = threading.Lock()
        self._last = {}
        self.client = (lark.Client.builder()
                       .app_id(app_id)
                       .app_secret(app_secret)
                       .domain(self.base)          # 国际版/自测时改这里
                       .timeout(int(timeout))
                       .log_level(lark.LogLevel.INFO if verbose else lark.LogLevel.WARNING)
                       .build())

    def token(self, force=False):
        """SDK 内部管理 token，这里只给上层一个可读的事实。"""
        return "sdk-managed"

    def _wait_slot(self, receive_id):
        # Serialize per-recipient pacing and bound cache growth.
        with self._lock:
            last = self._last.get(receive_id, 0.0)
            gap = time.time() - last
            if gap < self.min_interval:
                time.sleep(self.min_interval - gap)
            self._last[receive_id] = time.time()
            if len(self._last) > 4096:
                now = time.time()
                self._last = dict(list(self._last.items())[-2048:])

    def send(self, receive_id, msg_type, content, id_type="open_id", uuid=None):
        from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody
        if isinstance(content, (dict, list)):
            content = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
        limit = 150 * 1024 if msg_type == "text" else 30 * 1024
        size = len(content.encode("utf-8"))
        if size > limit:
            raise FeishuError(-1, f"消息体 {size} 字节超过 {limit} 上限（230025）")
        body = (CreateMessageRequestBody.builder()
                .receive_id(receive_id).msg_type(msg_type).content(content))
        if uuid:
            body.uuid(str(uuid)[:UUID_MAX])
        req = (CreateMessageRequest.builder()
               .receive_id_type(id_type)
               .request_body(body.build())
               .build())
        self._wait_slot(receive_id)
        resp = self.client.im.v1.message.create(req)
        if not resp.success():
            raise FeishuError(resp.code, resp.msg or "发送失败", "/open-apis/im/v1/messages")
        mid = resp.data.message_id if resp.data else None
        if self.verbose:
            print(f"[飞书SDK] {id_type}={receive_id} {msg_type} → message_id={mid}")
        return mid

    def send_text(self, receive_id, text, id_type="open_id", uuid=None):
        return self.send(receive_id, "text", {"text": text}, id_type, uuid)

    def send_card(self, receive_id, card, id_type="open_id", uuid=None):
        return self.send(receive_id, "interactive", card, id_type, uuid)

    def upload_image(self, data, filename="thumb.jpg"):
        import io
        from lark_oapi.api.im.v1 import CreateImageRequest, CreateImageRequestBody
        body = (CreateImageRequestBody.builder()
                .image(io.BytesIO(data))
                .image_type("message")
                .build())
        resp = self.client.im.v1.image.create(
            CreateImageRequest.builder().request_body(body).build())
        if not resp.success() or not (resp.data and resp.data.image_key):
            raise FeishuError(resp.code, resp.msg or "上传图片失败", "/open-apis/im/v1/images")
        return resp.data.image_key


def check(app_id="", app_secret="", base=None, to_opens=(), to_chats=(), timeout=TIMEOUT,
          require_targets=True):
    """连通性自检：不发明消息，只回答「现在能不能真连上飞书」。

    依次查：网络/DNS → 应用凭证 → 机器人能力 → 收件人格式。
    返回 (ok, [每行结论], [数据])。
    """
    lines, data = [], {}
    base = (base or os.environ.get("FEISHU_BASE") or BASE).rstrip("/")
    host = urllib.parse.urlparse(base).hostname or base

    # 1. 网络
    try:
        import socket
        ip = socket.gethostbyname(host)
        lines.append(f"[1/6] 网络 {host} → {ip}  OK")
    except Exception as e:
        lines.append(f"[1/6] 网络 {host} 失败：{e}")
        return False, lines, data

    if not (app_id and app_secret):
        lines.append("[2/6] 应用凭证 缺失：feishu.app_id / feishu.app_secret（或环境变量 FEISHU_APP_ID/SECRET）")
        return False, lines, data

    # 2. 凭证换 tenant_access_token
    cli = Feishu(app_id, app_secret, base=base, timeout=timeout)
    try:
        tk = cli.token()
        data["tenant_access_token"] = tk[:12] + "…"
        lines.append("[2/6] tenant_access_token  OK（凭证有效）")
    except FeishuError as e:
        lines.append(f"[2/6] tenant_access_token 失败：{e}")
        return False, lines, data

    # 3. 机器人能力（bot/v3/info 的返回是 {"bot": {...}}，不是 data）
    bot = {}
    try:
        code, r = _http_get(f"{base}/open-apis/bot/v3/info", {"Authorization": f"Bearer {tk}"})
        bot = r.get("bot") or r.get("data") or {}
        if r.get("code") in (0, None) and bot:
            data["bot"] = {"name": bot.get("app_name"), "open_id": bot.get("open_id"),
                           "activate_status": bot.get("activate_status")}
            act = bot.get("activate_status")
            state = {0: "初始化（租户待安装）", 1: "租户停用", 2: "租户启用 ✅",
                     3: "安装后待启用", 4: "升级待启用",
                     5: "license 过期停用", 6: "套餐到期/降级停用"}.get(act, f"状态 {act}")
            lines.append(f"[3/6] 机器人能力  OK（{bot.get('app_name')} / {bot.get('open_id')}，{state}）")
        else:
            lines.append(f"[3/6] 机器人能力 失败：{r.get('code')} {r.get('msg')}"
                         " → 开发者后台「应用能力 → 机器人」添加并发布")
            return False, lines, data
    except Exception as e:
        lines.append(f"[3/6] 机器人能力查询失败：{e}")

    # 4. 发消息权限（用不存在的 open_id 试探：权限缺失会报 99991672，权限正常报 230013 之类）
    probe = "ou_probe_invalid_open_id"
    try:
        cli.send(probe, "text", {"text": "permission probe"})
        lines.append("[4/6] 发消息权限  OK（意外地发出去了？这个 open_id 不该存在）")
    except FeishuError as e:
        if e.code in (99991672, 99991671, 230027):
            lines.append("[4/6] 发消息权限 缺失：" + str(e)[:160] +
                         " → 权限管理勾 im:message:send_as_bot 再发版")
            return False, lines, data
        lines.append(f"[4/6] 发消息权限  OK（试探返回 {e.code}，属预期：收件人不存在）")
    except Exception as e:
        lines.append(f"[4/6] 发消息权限 探测异常：{e}")

    # 5. 图片上传权限（发图片消息/卡片缩略图要 im:resource:upload；缺了只警告不致命）
    try:
        cli.upload_image(_PNG_1PX, "probe.png")
        lines.append("[5/6] 图片上传权限  OK（im:resource:upload 已开）")
    except FeishuError as e:
        if e.code in (99991672, 99991671):
            lines.append("[5/6] 图片上传权限 缺失：缺 im:resource:upload"
                         " → 想发图片/卡片缩略图就去权限管理勾它（纯文字/卡片推送不受影响）")
        else:
            lines.append(f"[5/6] 图片上传权限 探测异常：{e}")
    except Exception as e:
        lines.append(f"[5/6] 图片上传权限 探测异常：{e}")

    # 6. 收件人
    opens = [x for x in (to_opens or ()) if x.strip()]
    chats = [x for x in (to_chats or ()) if x.strip()]
    bad = [x for x in opens if not x.startswith("ou_")] + \
          [x for x in chats if not x.startswith("oc_")]
    if not (opens or chats):
        if require_targets:
            lines.append("[6/6] 收件人 未配置：feishu.to_opens（ou_ 开头）或 to_chats（oc_ 开头）")
            return False, lines, data
        lines.append("[6/6] 收件人 稍后由 /bind 或网页应用免登自动获取（跳过）")
        return True, lines, data
    if bad:
        lines.append(f"[6/6] 收件人 格式可疑（应以 ou_ / oc_ 开头）：{', '.join(bad)}")
        return False, lines, data
    data["targets"] = opens + chats
    lines.append(f"[6/6] 收件人  OK（{len(opens)} 个单聊、{len(chats)} 个群）")

    lines.append("结论：链路可用。想确认真能收到，再跑 "
                 "python mw_feishu.py --mode app --to <ou_…>（会真发一条卡片）")
    return True, lines, data


def _http_get(url, headers=None, timeout=TIMEOUT):
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(limited_read(r).decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(limited_read(e).decode("utf-8"))
        except Exception:
            return e.code, {"code": -1, "msg": f"HTTP {e.code}"}


def make_client(app_id, app_secret, backend="auto", base=None, timeout=TIMEOUT,
                min_interval=0.25, verbose=False):
    """选后端：http（纯标准库，默认）/ sdk（官方 lark-oapi）/ auto（= http，见下）。

    为什么 auto 不再优先 SDK：本机实测 `import lark_oapi` 冷启动 ~30s（会拖 1.1 万个
    模块，含整包 API 定义）。抓取主循环不能为了发一条通知卡半分钟，所以默认走标准库，
    要官方 SDK 就显式 backend="sdk"（或 FEISHU_BACKEND=sdk），代价是启动慢一次。
    """
    backend = (backend or "auto").lower()
    if backend == "auto":
        backend = "http"          # 不探测 SDK：探测本身就贵 30s
    if backend == "http":
        return Feishu(app_id, app_secret, base=base, timeout=timeout,
                      min_interval=min_interval, verbose=verbose)
    if backend == "sdk":
        try:
            import lark_oapi  # noqa: F401
        except ImportError:
            raise FeishuError(-1, "backend=sdk 但没装 lark-oapi："
                                 "pip install -r requirements-feishu.txt")
        return FeishuSDK(app_id, app_secret, base=base, timeout=timeout,
                         min_interval=min_interval, verbose=verbose)
    raise FeishuError(-1, f"未知 backend: {backend}（可选 sdk / http / auto）")


class Webhook:
    """群自定义机器人：只能发到 webhook 绑定的那个群。"""

    def __init__(self, url, sign_secret="", timeout=TIMEOUT, verbose=False):
        self.url = url
        self.sign_secret = sign_secret
        self.timeout = timeout
        self.verbose = verbose

    def _sign(self, ts):
        key = f"{ts}\n{self.sign_secret}".encode("utf-8")
        return base64.b64encode(hmac.new(key, b"", hashlib.sha256).digest()).decode()

    def send(self, payload):
        body = dict(payload)
        if self.sign_secret:
            ts = str(int(time.time()))
            body["timestamp"] = ts
            body["sign"] = self._sign(ts)
        code, r = _post(self.url, body, timeout=self.timeout)
        if not 200 <= code < 300 or (r.get("code") != 0 and r.get("StatusCode") != 0):
            raise FeishuError(r.get("code", code), r.get("msg") or r.get("StatusMessage", "webhook 发送失败"),
                              "/bot/v2/hook")
        if self.verbose:
            print("[飞书] webhook ok")
        return True


# ---------------------------------------------------------------- 卡片构造
def _md(text):
    return {"tag": "lark_md", "content": text}


def fmt_ts(ts, fmt="%Y-%m-%d %H:%M"):
    """mercari 的 created 是 unix 秒，按本机时区显示（服务器请设 TZ=Asia/Shanghai）。"""
    try:
        ts = int(ts or 0)
    except (TypeError, ValueError):
        ts = 0
    if ts <= 0:
        return ""
    return time.strftime(fmt, time.localtime(ts))


def fetch_image(url, timeout=10):
    """仅从允许的 Mercari 缩略图域名下载，并限制重定向和大小。"""
    return fetch_product_image(url, timeout=timeout)



ITEM_ID_RE = re.compile(r"^m[0-9]{6,20}$")


def item_page_url(item):
    """商品页地址：优先用抓取结果里的 url，缺失时按商品号还原（只认 m+数字）。"""
    url = product_url(item.get("url") or "")
    if url:
        return url
    iid = str(item.get("id") or "")
    if ITEM_ID_RE.match(iid):
        return "https://jp.mercari.com/item/" + iid
    return ""


def build_item_card(tag, item, total=None, img_key=None, subtitle=""):
    """单件上新卡片：**一张卡 = 一个商品**，不合并。

    卡片内容：商品图 · 价格 · 标题 · 上新时间 · 商品号
              + 「一键打开商品页」按钮（点了直接进 mercari 商品页）
              + 明文商品网址（可以长按/右键复制）
    """
    iid = str(item.get("id") or "")
    title = (item.get("title") or iid or "(无标题)").replace("\n", " ").strip()
    try:
        price = int(item.get("price") or 0)
    except (TypeError, ValueError, OverflowError):
        price = 0
    url = item_page_url(item)
    created = fmt_ts(item.get("created"))
    elems = []
    if img_key:
        elems.append({"tag": "img", "img_key": img_key,
                      "alt": {"tag": "plain_text", "content": title[:40]}})
    elems.append({"tag": "div", "text": _md(f"**¥{price:,}**　{title}")})
    meta = []
    if created:
        meta.append(f"🕒 上新 {created}")
    if total:
        meta.append(f"档案在售 {total} 件")
    if iid:
        meta.append(f"商品号 {iid}")
    if meta:
        elems.append({"tag": "div", "text": _md("　·　".join(meta))})
    if url:
        elems.append({"tag": "action", "actions": [{
            "tag": "button", "type": "primary", "size": "medium",
            "text": {"tag": "plain_text", "content": "一键打开商品页"}, "url": url}]})
        elems.append({"tag": "note", "elements": [{
            "tag": "plain_text", "content": f"商品网址 {url}"}]})
    if subtitle:
        elems.append({"tag": "note", "elements": [{
            "tag": "plain_text", "content": subtitle}]})
    return {
        "config": {"wide_screen_mode": True, "update_multi": False},
        "header": {"template": "blue",
                   "title": {"tag": "plain_text", "content": f"{tag} · Mercari 上新"}},
        "elements": elems,
    }


def build_card(tag, items, total=None, max_items=MAX_ITEMS_DEFAULT,
               img_keys=None, subtitle=""):
    """一条卡片放一个 tag 的一批上新。img_keys: {item_id: image_key}。"""
    n = len(items)
    head = items[:max_items]
    elems = []
    for it in head:
        iid = str(it.get("id") or "")
        title = (it.get("title") or iid or "(无标题)").replace("\n", " ").strip()
        price = int(it.get("price") or 0)
        url = product_url(it.get("url") or "")
        line = f"**¥{price:,}**　{title}"
        created = fmt_ts(it.get("created"))
        if created:
            line += f"\\n🕒 上新 {created}"
        elems.append({"tag": "div", "text": _md(line)})
        if img_keys and iid in img_keys:
            elems.append({"tag": "img", "img_key": img_keys[iid],
                          "alt": {"tag": "plain_text", "content": title[:40]}})
        if url:
            elems.append({"tag": "action", "actions": [{
                "tag": "button", "type": "default", "size": "small",
                "text": {"tag": "plain_text", "content": "查看商品"}, "url": url}]})
    if n > max_items:
        elems.append({"tag": "div", "text": _md(f"…另有 **{n - max_items}** 件未展开")})
    elems.append({"tag": "hr"})
    note = subtitle or (f"档案在售 {total} 件" if total else "")
    elems.append({"tag": "note", "elements": [{
        "tag": "plain_text",
        "content": f"{time.strftime('%Y-%m-%d %H:%M')} · {note}".strip(" ·")}]})
    return {
        "config": {"wide_screen_mode": True, "update_multi": False},
        "header": {"template": "blue" if n < 10 else "red",
                   "title": {"tag": "plain_text", "content": f"{tag} · Mercari 上新 {n} 件"}},
        "elements": elems,
    }


def build_webhook_card(card, at_opens=None):
    """webhook 版：卡片 + @ 指定用户（<at user_id=ou_xxx>）。"""
    body = {"msg_type": "interactive", "card": card}
    if at_opens:
        ats = " ".join(f'<at user_id="{o}"></at>' for o in at_opens)
        card = json.loads(json.dumps(card))
        card.setdefault("elements", []).insert(
            0, {"tag": "div", "text": _md(ats)})
        body["card"] = card
    return body


# ---------------------------------------------------------------- 门面
class Pusher:
    """按 config 段决定用哪种模式，对上层只暴露 push_new / push_text。"""

    def __init__(self, cfg, verbose=False):
        g = lambda k, d="": (cfg.get(f"feishu_{k}", d) or d).strip()
        self.mode = (g("mode", "off") or "off").lower()
        self.to_opens = [x.strip() for x in g("to_opens").split(",") if x.strip()]
        self.to_chats = [x.strip() for x in g("to_chats").split(",") if x.strip()]
        self.max_items = int(g("max_items", str(MAX_ITEMS_DEFAULT)) or MAX_ITEMS_DEFAULT)
        self.with_image = g("with_image", "1") != "0"
        # 一件商品一张卡片：默认开；想回到「一个 tag 合并成一张卡」写 one_card_per_item=0
        self.one_per_item = g("one_card_per_item", "1") != "0"
        self.verbose = verbose
        self.app = None
        self.hook = None
        self.backend = "webhook" if self.mode == "webhook" else "-"
        min_iv = float(g("min_interval_ms", "250") or 250) / 1000.0
        if self.mode == "app":
            app_id = g("app_id") or os.environ.get("FEISHU_APP_ID", "")
            app_secret = g("app_secret") or os.environ.get("FEISHU_APP_SECRET", "")
            if not (app_id and app_secret):
                raise FeishuError(-1, "mode=app 但缺 app_id / app_secret（可放环境变量 FEISHU_APP_ID/SECRET）")
            # backend=sdk 用官方 lark-oapi；http 是纯标准库；auto 装了 SDK 就优先 SDK
            self.app = make_client(app_id, app_secret,
                                   backend=g("backend", "auto") or os.environ.get("FEISHU_BACKEND", "auto"),
                                   min_interval=min_iv, verbose=verbose)
            self.backend = self.app.name
        elif self.mode == "webhook":
            url = g("webhook") or os.environ.get("FEISHU_WEBHOOK", "")
            if not url:
                raise FeishuError(-1, "mode=webhook 但缺 webhook 地址")
            self.hook = Webhook(url, g("sign_secret") or os.environ.get("FEISHU_SIGN_SECRET", ""),
                                verbose=verbose)

    @property
    def enabled(self):
        return self.mode in ("app", "webhook")

    def _targets(self):
        out = [("open_id", o) for o in self.to_opens]
        out += [("chat_id", c) for c in self.to_chats]
        return out

    def _img_keys(self, items):
        if not (self.with_image and self.app):
            return {}
        keys = {}
        for it in items[:self.max_items]:
            url = it.get("thumb") or ""
            if not url:
                continue
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=8) as r:
                    keys[str(it.get("id"))] = self.app.upload_image(r.read(), f"{it.get('id')}.jpg")
            except Exception as e:
                if self.verbose:
                    print(f"[飞书] 缩略图跳过 {it.get('id')}: {e}")
        return keys

    def push_new(self, tag, items, total=None, subtitle=""):
        """一件商品一张卡片（默认）。`one_card_per_item=0` 才回退成合并卡片。"""
        if not (self.enabled and items):
            return 0
        limit = self.max_items if not self.one_per_item else max(self.max_items, 20)
        items = items[:limit] if limit else items
        if not self.one_per_item:
            uuid = hashlib.sha1(("|".join(sorted(str(i.get('id')) for i in items)) + tag)
                                .encode("utf-8")).hexdigest()[:32]
            if self.hook:
                card = build_card(tag, items, total, self.max_items, None, subtitle)
                self.hook.send(build_webhook_card(card, self.to_opens))
                return 1
            card = build_card(tag, items, total, self.max_items, self._img_keys(items), subtitle)
            sent = 0
            for id_type, rid in self._targets():
                try:
                    self.app.send_card(rid, card, id_type=id_type, uuid=uuid)
                    sent += 1
                except FeishuError as e:
                    print(f"[飞书] 推给 {rid} 失败：{e}")
            return sent

        keys = self._img_keys(items)
        sent = 0
        for it in items:
            iid = str(it.get("id") or "")
            card = build_item_card(tag, it, total=total, img_key=keys.get(iid),
                                   subtitle=subtitle)
            uuid = hashlib.sha1((tag + "|" + (iid or it.get("url") or "")).encode("utf-8")) \
                .hexdigest()[:32]
            if self.hook:
                self.hook.send(build_webhook_card(card, self.to_opens))
                sent += 1
                continue
            for id_type, rid in self._targets():
                try:
                    self.app.send_card(rid, card, id_type=id_type, uuid=uuid)
                    sent += 1
                except FeishuError as e:
                    print(f"[飞书] 推给 {rid} 失败（{iid}）：{e}")
        return sent

    def push_text(self, text, uuid=None):
        if not self.enabled:
            return 0
        if self.hook:
            self.hook.send({"msg_type": "text", "content": {"text": text}})
            return 1
        n = 0
        for id_type, rid in self._targets():
            try:
                self.app.send_text(rid, text, id_type=id_type, uuid=uuid)
                n += 1
            except FeishuError as e:
                print(f"[飞书] 文本推给 {rid} 失败：{e}")
        return n


SAMPLE = [
    {"id": "m12345678901", "title": "【新品】園田智代子 アクスタ 未開封", "price": 3200,
     "url": "https://jp.mercari.com/item/m12345678901",
     "thumb": "https://static.mercdn.net/thumb/item/webp/m12345678901_1.jpg"},
    {"id": "m12345678902", "title": "アイドルマスター 缶バッジ 5個セット", "price": 1800,
     "url": "https://jp.mercari.com/item/m12345678902", "thumb": ""},
]


def main(argv=None):
    ap = argparse.ArgumentParser(description="飞书推送自测")
    ap.add_argument("--config", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.ini"))
    ap.add_argument("--mode", default="", help="覆盖 feishu.mode")
    ap.add_argument("--to", default="", help="临时覆盖收件人 open_id（逗号分隔）")
    ap.add_argument("--text", default="", help="发一条纯文本")
    ap.add_argument("--backend", default="", choices=["", "sdk", "http", "auto"],
                    help="sdk=官方 lark-oapi，http=纯标准库，auto=装了 SDK 就用（默认）")
    ap.add_argument("--dry-run", action="store_true", help="只打印卡片 JSON")
    ap.add_argument("--check", action="store_true",
                    help="连通性自检：网络→凭证→机器人能力→收件人（不发消息）")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args(argv)

    import configparser
    cp = configparser.ConfigParser()
    cp.optionxform = str
    if os.path.exists(a.config):
        with open(a.config, "r", encoding="utf-8-sig") as f:
            cp.read_file(f)
    cfg = {}
    if cp.has_section("feishu"):
        cfg = {f"feishu_{k.strip()}": (v or "").strip() for k, v in cp.items("feishu")}
    if a.mode:
        cfg["feishu_mode"] = a.mode
    if a.to:
        cfg["feishu_to_opens"] = a.to
    if a.backend:
        cfg["feishu_backend"] = a.backend

    card = build_card("園田智代子", SAMPLE, total=104, img_keys=None)
    if a.dry_run:
        print(json.dumps(card, ensure_ascii=False, indent=2))
        return 0
    if a.check:
        ok, lines, data = check(
            cfg.get("feishu_app_id") or os.environ.get("FEISHU_APP_ID", ""),
            cfg.get("feishu_app_secret") or os.environ.get("FEISHU_APP_SECRET", ""),
            base=os.environ.get("FEISHU_BASE") or None,
            to_opens=[x.strip() for x in (cfg.get("feishu_to_opens") or "").split(",") if x.strip()],
            to_chats=[x.strip() for x in (cfg.get("feishu_to_chats") or "").split(",") if x.strip()])
        for line in lines:
            print(line)
        return 0 if ok else 1
    p = Pusher(cfg, verbose=a.verbose)
    if not p.enabled:
        print("feishu.mode=off，没有推送。加 --mode app 或 --mode webhook，或在 config.ini 里配 [feishu]")
        return 1
    print(f"后端：{p.backend}（mode={p.mode}）")
    if a.text:
        print("发送文本：", p.push_text(a.text))
    else:
        print("发送卡片：", p.push_new("園田智代子", SAMPLE, total=104))
    return 0


if __name__ == "__main__":
    # Windows 控制台默认 GBK，¥ 和 emoji 会直接炸；统一改 UTF-8
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace", line_buffering=True, write_through=True)
        except Exception:
            pass
    raise SystemExit(main())
