#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""官方 SDK 后端（lark-oapi）离线自测：本地假服务器顶替 open.feishu.cn。

验证：
  · lark.Client 能通过 .domain() 指向本地（线上不会设）
  · make_client(backend="sdk"/"auto") 选对实现
  · send_card 走 /open-apis/im/v1/messages，content 是 JSON 字符串、uuid 透传
  · upload_image 是 multipart，能拿回 image_key
  · 错误码翻译（99991672 → 去开权限）
  · Pusher 用 SDK 后端时多收件人共享同一个 uuid

跑法：python test_feishu_sdk_mock.py   （不联网，不需要真实凭证）
"""

import io
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import mw_feishu

SEEN = {"token": 0, "messages": [], "images": 0, "fail_next": False}


class Fake(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n)
        if self.path.endswith("/auth/v3/tenant_access_token/internal"):
            SEEN["token"] += 1
            body = json.loads(raw)
            assert body["app_id"] == "cli_sdk", body
            return self._send({"code": 0, "msg": "ok",
                               "tenant_access_token": "t-sdk", "expire": 7200})
        if self.path.startswith("/open-apis/im/v1/messages"):
            assert self.headers.get("Authorization") == "Bearer t-sdk"
            body = json.loads(raw)
            if SEEN["fail_next"]:
                SEEN["fail_next"] = False
                return self._send({"code": 99991672, "msg": "Access denied"})
            assert isinstance(body["content"], str), "content 必须是 JSON 字符串"
            json.loads(body["content"])
            SEEN["messages"].append(body)
            return self._send({"code": 0, "msg": "ok",
                               "data": {"message_id": f"om_{len(SEEN['messages'])}"}})
        if self.path.startswith("/open-apis/im/v1/images"):
            assert b'name="image_type"' in raw and b"message" in raw, "缺 image_type"
            SEEN["images"] += 1
            return self._send({"code": 0, "data": {"image_key": "img_sdk"}})
        return self._send({"code": 404, "msg": "no route"}, 404)


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    # 1. 显式 sdk 后端
    cli = mw_feishu.make_client("cli_sdk", "sec_sdk", backend="sdk", base=base, min_interval=0)
    assert cli.name == "sdk", cli.name
    mid = cli.send_card("ou_sdk1", mw_feishu.build_card("園田智代子", mw_feishu.SAMPLE, total=104),
                        uuid="u-sdk-1")
    assert mid == "om_1", mid
    assert SEEN["messages"][0]["uuid"] == "u-sdk-1"
    assert SEEN["messages"][0]["msg_type"] == "interactive"

    # 2. token 由 SDK 自己缓存：再发一条不应重复取 token
    before = SEEN["token"]
    cli.send_text("ou_sdk1", "hello")
    assert SEEN["token"] == before, f"SDK 又去取 token 了（{before} → {SEEN['token']}）"

    # 3. 图片上传
    key = cli.upload_image(b"\xff\xd8\xff\xe0fake", "m1.jpg")
    assert key == "img_sdk" and SEEN["images"] == 1

    # 4. 错误码翻译
    SEEN["fail_next"] = True
    try:
        cli.send_text("ou_sdk1", "boom")
        raise AssertionError("应该抛 FeishuError")
    except mw_feishu.FeishuError as e:
        assert "im:message:send_as_bot" in str(e), str(e)

    # 5. auto 后端：装了 SDK 就该选 sdk
    auto = mw_feishu.make_client("cli_sdk", "sec_sdk", backend="auto", base=base, min_interval=0)
    assert auto.name == "sdk", auto.name

    # 6. Pusher 全链路（SDK 后端，多收件人同 uuid）
    cfg = {"feishu_mode": "app", "feishu_backend": "sdk", "feishu_app_id": "cli_sdk",
           "feishu_app_secret": "sec_sdk", "feishu_to_opens": "ou_a,ou_b",
           "feishu_to_chats": "oc_x", "feishu_max_items": "2"}
    import os
    os.environ["FEISHU_BASE"] = base          # 让 Pusher 内部 client 也指向假服务器
    p = mw_feishu.Pusher(cfg)
    assert p.backend == "sdk", p.backend
    n = p.push_new("genshin", mw_feishu.SAMPLE, total=7)
    assert n == 3, n
    tail = SEEN["messages"][-3:]
    assert {m["receive_id"] for m in tail} == {"ou_a", "ou_b", "oc_x"}, tail
    assert len({m["uuid"] for m in tail}) == 1, "同一条上新对多个收件人应复用 uuid"

    srv.shutdown()
    print(f"OK  sdk 后端：token={SEEN['token']}  messages={len(SEEN['messages'])}  images={SEEN['images']}")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(main())
