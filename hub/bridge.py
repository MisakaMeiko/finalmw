#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Bot Bridge：把「微信 Bot 实现」和「本服务器」解耦的一层薄协议。

为什么加这一层
--------------
    具体用哪个 wechatbot（企业微信微信客服 / 公众号 / 个人微信协议库 /
    某个开源的 wechaty 项目）会变，但"身份 + 权限 + 抓取"这套内核不该跟着变。
    所以：**任何** bot 只要能发一条带签名的 JSON 过来，就能当用户端外壳。

协议 v1
-------
    Bot 侧  → 服务器   POST /bot/inbound
        头： X-Bridge-Ts: <unix 秒>
             X-Bridge-Sig: hex(hmac_sha256(SECRET, Ts + "." + body_bytes))
        体： {"channel":"wecom_kf",        # 渠道标识，写死在 bot 侧
             "uid":"wmAbCd...",           # ★ 微信给的唯一身份：external_userid/openid/wxid
             "union_id":null,             # 可选，跨应用并号用
             "chat_id":"...",             # 可选，群/会话 id（仅用于回消息定位，不用于认人）
             "is_group":false,
             "msg_id":"a1b2c3",           # ★ 幂等键，重复投递必须同值
             "text":"/add 园田智代子",
             "ts":1796487482}

    服务器 → Bot 侧，二选一：
        (a) 同步回包：上述请求的 HTTP 200 响应体 {"ok":true,"reply":"...","drop":false}
            "drop":true 表示这条不该回（比如重复投递），bot 侧保持安静。
        (b) 主动推送：GET /bot/pending?uid=...&since=<mid>
            → {"ok":true,"messages":[{"mid":1,"text":"...","kind":"notify"}],"server_mid":1}
            bot 侧定时拉取并投递（企业微信/公众号有主动消息频次限制，拉取节奏由 bot 控）。

安全
----
    桥梁走公网，必须有 HTTPS + 共享密钥 HMAC + 时间窗（默认 300s）。
    身份 uid 由**微信平台**产生、由 bot 侧转述；服务器只信 HMAC 覆盖到的东西，
    所以密钥泄露等于身份可伪造 —— SECRET 只放服务器和 bot，进环境变量，不进代码库。
"""

import hashlib
import hmac
import json
import time
from dataclasses import dataclass, field

CHANNELS = ("wecom_kf", "wecom_app", "mp", "wx", "feishu", "bridge")


@dataclass
class Inbound:
    channel: str
    uid: str
    text: str = ""
    msg_id: str = ""
    union_id: str = ""
    chat_id: str = ""
    is_group: bool = False
    ts: int = 0
    raw: dict = field(default_factory=dict)

    @property
    def cmd(self):
        t = (self.text or "").strip()
        if not t.startswith("/"):
            return ""
        return t[1:].split()[0].lower() if t[1:].strip() else ""

    @property
    def args(self):
        t = (self.text or "").strip()
        if not t.startswith("/"):
            return t
        parts = t[1:].split(None, 1)
        return parts[1].strip() if len(parts) > 1 else ""


class BridgeError(ValueError):
    pass


# 每个端点只接受这些字段。**白名单**而不是黑名单：新增内部字段（比如
# scan_interval / expire_at）不会被旧代码悄悄放行，而是直接 400。
ALLOWED = {
    "/bot/inbound": ("channel", "uid", "union_id", "chat_id", "is_group",
                     "msg_id", "text", "ts"),
    "/bot/pending": ("channel", "uid", "since"),
    "/bot/ack": ("channel", "uid", "id", "receipt", "success", "error"),
}

# 即使哪天有人把它们加进白名单，这几个也永远不允许从外部传：
# 它们直接决定"这个用户能用多久、多久抓一次、抓多少"。
FORBIDDEN = ("user_id", "userid", "target_user", "sql", "scan_interval",
             "interval", "freq", "frequency", "expire_at", "expires",
             "max_tags", "req_total", "req_per_min", "status", "admin",
             "admin_key", "token", "session", "password")


def check_keys(body, path):
    """按端点白名单校验字段；越界即拒。返回原始 body 便于链式调用。"""
    if not isinstance(body, dict):
        raise BridgeError("body 必须是对象")
    bad = [k for k in body if k in FORBIDDEN]
    if bad:
        raise BridgeError("不接受权限字段: " + ", ".join(sorted(bad)))
    allowed = ALLOWED.get(path)
    if allowed is None:
        raise BridgeError("未知端点")
    extra = [k for k in body if k not in allowed]
    if extra:
        raise BridgeError("不接受字段: " + ", ".join(sorted(extra)))
    return body


def sign(body_bytes, ts, secret):
    """服务器与 bot 侧共用的签名函数。body_bytes 必须是原始字节。"""
    if isinstance(body_bytes, str):
        body_bytes = body_bytes.encode("utf-8")
    return hmac.new(secret.encode("utf-8"),
                    f"{ts}.".encode("utf-8") + body_bytes,
                    hashlib.sha256).hexdigest()


def verify(body_bytes, ts, sig, secret, skew=300, now=None):
    """校验时间窗 + HMAC。返回 (ok, reason)。"""
    now = int(now if now is not None else time.time())
    if not secret:
        return False, "未配置 bridge secret"
    if not ts or not sig:
        return False, "缺少 X-Bridge-Ts / X-Bridge-Sig"
    try:
        ts_i = int(ts)
    except (TypeError, ValueError):
        return False, "时间戳非法"
    if abs(now - ts_i) > int(skew):
        return False, f"时间戳超出 ±{skew}s 窗口（检查服务器时钟）"
    want = sign(body_bytes, ts_i, secret)
    if not hmac.compare_digest(want, str(sig).lower()):
        return False, "签名不匹配"
    return True, "ok"


def parse(body_bytes):
    """把 bot 投递的 JSON 解析成 Inbound。字段缺失就报清楚，别静默。"""
    if isinstance(body_bytes, (bytes, bytearray)):
        try:
            body = json.loads(body_bytes.decode("utf-8"))
        except Exception as e:
            raise BridgeError(f"body 不是合法 JSON: {e}")
    else:
        body = body_bytes or {}
    if not isinstance(body, dict):
        raise BridgeError("body 必须是对象")
    uid = str(body.get("uid") or "").strip()
    if not uid:
        raise BridgeError("缺 uid（微信身份）")
    channel = str(body.get("channel") or "bridge").strip()
    if channel not in CHANNELS:
        channel = "bridge"
    text = body.get("text")
    return Inbound(channel=channel, uid=uid,
                   text="" if text is None else str(text),
                   msg_id=str(body.get("msg_id") or ""),
                   union_id=str(body.get("union_id") or ""),
                   chat_id=str(body.get("chat_id") or ""),
                   is_group=bool(body.get("is_group")),
                   ts=int(body.get("ts") or 0),
                   raw=body)


def parse_reply(text):
    """把一条外向消息包装成 bot 侧要投递的结构。"""
    return {"kind": "text", "text": text}
