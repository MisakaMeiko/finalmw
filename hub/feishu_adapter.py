#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书 Bot 适配器：把「hub 的签名网关」和「飞书开放平台」缝在一起。

分工（照 bot_gateway.py 的设计，适配器只做外壳，不做身份判断）：

    飞书用户 ──消息──▶ 飞书开放平台 ──长连接/事件──▶ 本适配器
                                                    │ POST /bot/inbound (HMAC)
                                                    ▼
                                             bot_gateway ──▶ hub DB（身份/权限/订阅）
                                                    │
    飞书用户 ◀──发送消息── 本适配器 ◀── /bot/pending lease ◀── 上新 outbox

跑法：

    set BRIDGE_SECRET=...            # 与 bot_gateway 同一份密钥
    set FEISHU_APP_ID=cli_xxx
    set FEISHU_APP_SECRET=xxx
    set GATEWAY_URL=http://127.0.0.1:8089
    python feishu_adapter.py --once          # 只跑一轮（排障用）
    python feishu_adapter.py                 # 常驻：拉取→发送→回执

两个半边：
  · 出站（纯标准库，随时能跑）：租约 /bot/pending → 飞书 im/v1/messages → /bot/ack
  · 入站（可选）：装 lark-oapi 后 `pip install lark-oapi`，用长连接收 im.message.receive_v1，
    不需要公网 IP；不装就只能出站（用户没法在飞书里 /bind /add）。
"""

import argparse
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "py"))

import bridge                                  # noqa: E402
import mw_feishu                               # noqa: E402

CHANNEL = os.environ.get("BRIDGE_CHANNEL", "feishu")
# 默认一件商品一张卡片；FEISHU_CARD_MERGE=1 回到「同一 tag 合并成一张卡」
MERGE_CARDS = os.environ.get("FEISHU_CARD_MERGE", "0") == "1"


class Gateway:
    """签名 HTTP 客户端（与 bot_gateway.request_signature 逐字节一致）。"""

    def __init__(self, base, secret, channel=CHANNEL, timeout=15):
        self.base = base.rstrip("/")
        self.secret = secret
        self.channel = channel
        self.timeout = timeout
        from safe_network import api_base
        # Internal gateways must stay loopback or use explicit TLS (no credentials in URL).
        import urllib.parse
        parsed = urllib.parse.urlsplit(base)
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError('Invalid gateway URL')
        if parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1','localhost','::1')):
            raise ValueError('Gateway must use HTTPS or loopback HTTP')

    def post(self, path, body):
        body = dict(body)
        body.pop("ts", None)  # msg_id retry must keep an identical semantic body
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ts = int(time.time())
        bound = (b"POST\n" + path.encode() + b"\n" + raw)
        sig = bridge.sign(bound, ts, self.secret)
        req = urllib.request.Request(self.base + path, data=raw, method="POST")
        req.add_header("Content-Type", "application/json; charset=utf-8")
        req.add_header("X-Bridge-Ts", str(ts))
        req.add_header("X-Bridge-Sig", sig)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                return json.loads(e.read().decode("utf-8"))
            except Exception:
                return {"ok": False, "error": f"HTTP {e.code}"}

    def lease(self, uid):
        return self.post("/bot/pending", {"channel": self.channel, "uid": uid})

    def ack(self, uid, delivery_id, receipt, success, error=""):
        return self.post("/bot/ack", {"channel": self.channel, "uid": uid, "id": delivery_id,
                                      "receipt": receipt, "success": success,
                                      "error": str(error)[:300]})

    def inbound(self, uid, msg_id, text, chat_id="", union_id=""):
        return self.post("/bot/inbound", {"channel": self.channel, "uid": uid,
                                          "union_id": union_id, "chat_id": chat_id,
                                          "is_group": False, "msg_id": msg_id,
                                          "text": text, "ts": int(time.time())})


_IMG_CACHE = {}


def _img_key(fs, item):
    """商品图：下载 mercari 缩略图 → 上传飞书拿 image_key（按 item id 缓存）。"""
    if os.environ.get("FEISHU_CARD_IMAGE", "1") != "1" or fs is None:
        return None
    iid = str(item.get("id") or "")
    if not iid:
        return None
    if iid in _IMG_CACHE:
        return _IMG_CACHE[iid]
    key = None
    data = mw_feishu.fetch_image(item.get("thumb") or "")
    if data:
        try:
            key = fs.upload_image(data, f"{iid}.jpg")
            print(f"[适配器] 商品图 {iid} {len(data)}B → {key}", flush=True)
        except Exception as e:
            print(f"[适配器] 商品图上传失败 {iid}：{e}（本条卡片不带图）")
    else:
        print(f"[适配器] 商品图下载失败 {iid}：{item.get('thumb')!r}（本条卡片不带图）")
    if len(_IMG_CACHE) >= 2048:
        _IMG_CACHE.clear()
    _IMG_CACHE[iid] = key
    return key


def _digest(*parts):
    return "mw" + hashlib.sha256(":".join(str(p) for p in parts).encode()).hexdigest()[:40]


def _card_from_message(msg, fs=None):
    """网关给的 messages[] → 飞书卡片（一条 = 一个商品，或一条命令回复）。"""
    if msg.get("kind") == "reply" or not msg.get("item"):
        return None, (msg.get("text") or "").strip()
    it = msg["item"]
    tag = msg.get("tag") or ""
    return mw_feishu.build_item_card(tag, it, img_key=_img_key(fs, it),
                                     subtitle=f"msg #{msg.get('mid')}"), ""


def _send_one(gw, fs, uid, m, verbose=False):
    """一条 outbox 消息 = 一张卡片（一件商品）。成功 True；失败已回执 False。"""
    mid = m.get("mid")
    try:
        if m.get("item"):
            it = m["item"]
            tag = m.get("tag") or ""
            card = mw_feishu.build_item_card(
                tag, it, img_key=_img_key(fs, it),
                subtitle=f"msg #{mid}" if mid is not None else "")
            fs.send_card(uid, card, uuid=_digest(uid, m.get("id")))
        else:
            _, text = _card_from_message(m, fs)
            if not text:
                raise mw_feishu.FeishuError(-1, "空消息")
            fs.send_text(uid, text, uuid=_digest(uid, m.get("id")))
    except Exception as e:
        print(f"[适配器] {uid} 投递 #{mid} 失败：{e}")
        try:
            gw.ack(uid, m.get("id"), m.get("receipt"), False, "delivery failed")
        except Exception:
            pass
        return False
    if verbose:
        print(f"[适配器] {uid} 投递 #{mid} ok")
    try:
        res = gw.ack(uid, m.get("id"), m.get("receipt"), True)
        if isinstance(res, dict) and not res.get("ok"):
            print("[适配器] 确认未成功，等待租约重试")
    except Exception:
        print("[适配器] 确认暂时失败，等待租约重试")
    return True


def push_once(gw, fs, uid, verbose=False):
    """租一轮 → 按消息顺序逐条发送 → 逐条回执。返回 (成功数, 失败数)。

    抓取是所有订阅者共享的一次；下发按各自 scan_interval 到点才被租到。
    **默认一件商品一张卡片**（不合并），每张卡带「一键打开商品页」按钮 + 明文网址。
    设 FEISHU_CARD_MERGE=1 可回到旧行为：同一窗口同一 tag 的多件合并成一张卡。
    """
    try:
        r = gw.lease(uid)
    except Exception:
        print('[适配器] 网关暂时不可用，下轮重试')
        return 0, 1
    if not r.get("ok"):
        print(f"[适配器] {uid} 拉取失败：{r.get('error')}")
        return 0, 0
    msgs = r.get("messages") or []

    if MERGE_CARDS:
        return _push_merged(gw, fs, uid, msgs, verbose)

    ok_n = bad_n = 0
    for m in msgs:
        if _send_one(gw, fs, uid, m, verbose):
            ok_n += 1
        else:
            bad_n += 1
    return ok_n, bad_n


def _push_merged(gw, fs, uid, msgs, verbose=False):
    """旧行为：同一 tag 的多件合并成一张卡片（FEISHU_CARD_MERGE=1 时启用）。"""
    groups, plain = {}, []
    for m in msgs:
        if m.get("item"):
            groups.setdefault(m.get("tag") or "", []).append(m)
        else:
            plain.append(m)

    ok_n = bad_n = 0
    for tag, group in groups.items():
        items = [m["item"] for m in group]
        try:
            img_keys = {}
            for it in items:
                k = _img_key(fs, it)
                if k:
                    img_keys[str(it.get("id"))] = k
            card = mw_feishu.build_card(tag, items,
                                        img_keys=img_keys or None,
                                        subtitle="合并 %d 件" % len(items))
            fs.send_card(uid, card, uuid=_digest(uid, tag, group[0].get("mid")))
        except Exception as e:
            bad_n += len(group)
            print(f"[适配器] {uid} 投递 {tag}（{len(group)} 件）失败：{e}")
            for m in group:
                try:
                    gw.ack(uid, m.get("id"), m.get("receipt"), False, "delivery failed")
                except Exception:
                    pass
            continue
        ok_n += len(group)
        if verbose:
            print(f"[适配器] {uid} 投递 {tag} {len(group)} 件 ok")
        for m in group:
            try:
                res = gw.ack(uid, m.get("id"), m.get("receipt"), True)
                if isinstance(res, dict) and not res.get("ok"):
                    print("[适配器] 确认未成功，等待租约重试")
            except Exception:
                print("[适配器] 确认暂时失败，等待租约重试")

    for m in plain:
        if _send_one(gw, fs, uid, m, verbose):
            ok_n += 1
        else:
            bad_n += 1
    return ok_n, bad_n


# ---------------------------------------------------------------- 入站（可选）
def uids_from_db(db_path, channel=CHANNEL):
    """从 identities 表读已绑定的 uid；新用户 /bind 之后下一轮自动纳入。"""
    import sqlite3
    if not (db_path and os.path.exists(db_path)):
        return []
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    try:
        return [r[0] for r in con.execute(
            "SELECT uid FROM identities WHERE channel=? ORDER BY id", (channel,))]
    finally:
        con.close()


def run_inbound(gw, app_id, app_secret, verbose=False, fs=None):
    """长连接收消息。需要 pip install lark-oapi；没装就只跑出站。"""
    try:
        import lark_oapi as lark
        from lark_oapi.api.im.v1 import P2ImMessageReceiveV1
    except ImportError:
        print("[适配器] 未安装 lark-oapi，入站命令（/bind /add）不可用；出站推送不受影响。\n"
              "          需要入站：pip install lark-oapi")
        return False

    def on_message(data: "P2ImMessageReceiveV1"):
        try:
            ev = data.event
            m = ev.message
            sender = ev.sender
            uid = (sender.sender_id or {}).open_id if sender else ""
            text = ""
            if m.message_type == "text":
                text = json.loads(m.content or "{}").get("text", "")
            if not (uid and text):
                return
            if m.chat_type != "p2p":
                return
            print(f"[入站] 私聊消息 ({m.message_type})", flush=True)
            r = gw.inbound(uid, m.message_id, text, chat_id=m.chat_id)
            reply = (r or {}).get("reply")
            if reply and not (r or {}).get("drop"):
                try:
                    (fs or mw_feishu.make_client(app_id, app_secret)).send_text(
                        uid, reply, uuid="r" + m.message_id[:20])
                    print(f"[入站] 已回复 {uid}（{len(reply)} 字）", flush=True)
                except Exception as e:
                    print(f"[入站] 回复失败：{e}", flush=True)
        except Exception as e:
            print(f"[适配器] 入站处理异常：{e}")

    handler = (lark.EventDispatcherHandler.builder("", "")
               .register_p2_im_message_receive_v1(on_message).build())
    cli = lark.ws.Client(app_id, app_secret, event_handler=handler,
                         log_level=lark.LogLevel.INFO if verbose else lark.LogLevel.WARNING)
    print("[适配器] 长连接启动，等待飞书事件…（Ctrl+C 退出）")
    cli.start()
    return True


def main(argv=None):
    ap = argparse.ArgumentParser(description="飞书 Bot 适配器（hub 网关外壳）")
    ap.add_argument("--gateway", default=os.environ.get("GATEWAY_URL", "http://127.0.0.1:8089"))
    ap.add_argument("--secret", default=os.environ.get("BRIDGE_SECRET", ""))
    ap.add_argument("--interval", type=float, default=20.0, help="出站轮询间隔（秒）")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--uids", default=os.environ.get("FEISHU_UIDS", ""),
                    help="要拉取的飞书 open_id（逗号分隔）；留空则每轮从 identities 表读")
    ap.add_argument("--db", default=os.environ.get("PERM_DB", ""),
                    help="hub 权限库路径（--uids 为空时用它查已绑定的 open_id）")
    ap.add_argument("--inbound", action="store_true", help="同时开长连接收消息（需 lark-oapi）")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args(argv)

    backend = os.environ.get("FEISHU_BACKEND", "auto")
    print(f"[适配器] 启动中…（backend={backend}）", flush=True)
    if len(a.secret) < 32:
        print("BRIDGE_SECRET 至少 32 字符，且必须与 bot_gateway 一致")
        return 2
    app_id = os.environ.get("FEISHU_APP_ID", "")
    app_secret = os.environ.get("FEISHU_APP_SECRET", "")
    if not (app_id and app_secret):
        print("缺 FEISHU_APP_ID / FEISHU_APP_SECRET")
        return 2
    gw = Gateway(a.gateway, a.secret)
    if backend == "sdk":
        print("[适配器] 加载官方 SDK（import lark_oapi 首次约 30s，请稍等）…", flush=True)
    fs = mw_feishu.make_client(app_id, app_secret, backend=backend,
                               min_interval=0.25, verbose=a.verbose)
    print(f"[适配器] 飞书后端：{fs.name}", flush=True)
    fixed = [u.strip() for u in a.uids.split(",") if u.strip()]
    if not fixed and not a.db:
        print("既没给 --uids 也没给 --db：不知道要服务哪些 open_id。"
              "用 --db normalsql/normalsql.db 让它自动读 identities 表。")
        return 2

    if a.inbound:
        import threading
        threading.Thread(target=run_inbound,
                         args=(gw, app_id, app_secret, a.verbose, fs),
                         daemon=True).start()

    total_ok = total_bad = 0
    warned = False
    while True:
        t0 = time.time()
        uids = fixed or uids_from_db(a.db)
        if not uids and not warned:
            print(f"[适配器] {a.db or '(未配置 DB)'} 里还没有 feishu 身份；"
                  f"等用户在机器人里发 /bind 之后会自动开始推送")
            warned = True
        for uid in uids:
            ok_n, bad_n = push_once(gw, fs, uid, a.verbose)
            total_ok += ok_n
            total_bad += bad_n
        if a.once:
            break
        time.sleep(max(1.0, a.interval - (time.time() - t0)))
    print(f"[适配器] 完成：成功 {total_ok}，失败 {total_bad}")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True, write_through=True)
    except Exception:
        pass
    raise SystemExit(main())
