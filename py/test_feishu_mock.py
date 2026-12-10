#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书通道的离线自测：本地假服务器顶替 open.feishu.cn，验证请求形状。

跑法：python test_feishu_mock.py
它只连 127.0.0.1，不产生任何真实飞书调用。
"""

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import mw_feishu

SEEN = {"token": 0, "messages": [], "images": 0}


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

    def do_GET(self):
        if self.path == "/open-apis/bot/v3/info":
            assert self.headers.get("Authorization") == "Bearer t-fake-token"
            return self._send({"code": 0, "msg": "ok",
                               "data": {"app_name": "MercariWatch", "open_id": "ou_bot",
                                        "activate_status": 2}})
        return self._send({"code": 404, "msg": "no route"}, 404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n)
        if self.path.endswith("/auth/v3/tenant_access_token/internal"):
            SEEN["token"] += 1
            body = json.loads(raw)
            assert body["app_id"] == "cli_test", body
            assert body["app_secret"] == "secret_test", body
            return self._send({"code": 0, "msg": "ok",
                               "tenant_access_token": "t-fake-token", "expire": 7200})
        if self.path.startswith("/open-apis/im/v1/messages"):
            assert "receive_id_type=open_id" in self.path or "receive_id_type=chat_id" in self.path, self.path
            assert self.headers.get("Authorization") == "Bearer t-fake-token", self.headers.get("Authorization")
            body = json.loads(raw)
            assert isinstance(body["content"], str), "content 必须是 JSON 字符串"
            json.loads(body["content"])                      # 内容本身还得是合法 JSON
            assert body["msg_type"] in ("text", "interactive"), body["msg_type"]
            SEEN["messages"].append(body)
            return self._send({"code": 0, "msg": "ok",
                               "data": {"message_id": f"om_{len(SEEN['messages'])}"}})
        if self.path.startswith("/open-apis/im/v1/images"):
            SEEN["images"] += 1
            return self._send({"code": 0, "data": {"image_key": "img_fake"}})
        return self._send({"code": 404, "msg": "no route"}, 404)


def main():
    srv = HTTPServer(("127.0.0.1", 0), Fake)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    app = mw_feishu.Feishu("cli_test", "secret_test", base=base, min_interval=0)
    mid = app.send_card("ou_user1", mw_feishu.build_card("園田智代子", mw_feishu.SAMPLE, total=104),
                        uuid="abc123")
    assert mid == "om_1", mid
    app.send_text("ou_user1", "hello")
    assert SEEN["token"] == 1, "token 应该被缓存，只取一次"
    assert len(SEEN["messages"]) == 2
    assert SEEN["messages"][0]["receive_id"] == "ou_user1"
    assert SEEN["messages"][0]["uuid"] == "abc123"

    # Pusher 门面：http 后端多收件人 + 去重 uuid（backend 显式钉死，避免 auto 选到 SDK）
    cfg = {"feishu_mode": "app", "feishu_backend": "http", "feishu_app_id": "cli_test",
           "feishu_app_secret": "secret_test", "feishu_to_opens": "ou_a,ou_b",
           "feishu_to_chats": "oc_x", "feishu_max_items": "2"}
    p = mw_feishu.Pusher(cfg)
    assert p.backend == "http", p.backend
    p.app.base = base
    p.app._token = ""          # 让它重新拿 token（走假服务器）
    sent = p.push_new("genshin", mw_feishu.SAMPLE, total=7,
                      subtitle="测试")
    assert sent == 3, sent
    tail = SEEN["messages"][-3:]
    assert {m["receive_id"] for m in tail} == {"ou_a", "ou_b", "oc_x"}, tail
    assert len({m["uuid"] for m in tail}) == 1, "同一条上新对多个接收人用同一个 uuid"
    card = json.loads(tail[0]["content"])
    assert card["header"]["title"]["content"].endswith("上新 2 件"), card["header"]
    assert card["header"]["template"] == "blue"

    # 大标题 >10 件走红色
    many = [dict(mw_feishu.SAMPLE[0], id=f"m{i}") for i in range(12)]
    assert mw_feishu.build_card("x", many, max_items=4)["header"]["template"] == "red"

    # 错误码要能翻成人话
    try:
        raise mw_feishu.FeishuError(99991672, "no permission")
    except mw_feishu.FeishuError as e:
        assert "im:message:send_as_bot" in str(e), str(e)

    # webhook 签名
    hook = mw_feishu.Webhook(base + "/hook")
    hook.url = base + "/hook"

    # 连通性自检：凭证/机器人/收件人都对 → ok
    ok, lines, data = mw_feishu.check("cli_test", "secret_test", base=base,
                                      to_opens=["ou_a"], to_chats=[])
    assert ok, lines
    assert data["bot"]["name"] == "MercariWatch", data
    assert any("机器人能力" in x for x in lines), lines

    # 缺凭证 → 直接给结论，不去打网络
    ok2, lines2, _ = mw_feishu.check("", "", base=base)
    assert not ok2 and "凭证" in lines2[1], lines2

    # 收件人缺失 → 不 ok，且提示填哪个字段
    ok3, lines3, _ = mw_feishu.check("cli_test", "secret_test", base=base)
    assert not ok3 and any("收件人" in x for x in lines3), lines3

    srv.shutdown()
    print("OK  token=%d  messages=%d" % (SEEN["token"], len(SEEN["messages"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
