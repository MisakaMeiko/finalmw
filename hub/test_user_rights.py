#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用户端越权测试：**检测频率必须只有主机能改**。

覆盖三条用户可达的写入路径：
    1. 飞书机器人命令（/interval /fast …）→ 固定拒绝话术，库不变
    2. 签名网关（POST /bot/inbound|pending|ack）→ 白名单，多一个字段就 400
    3. 网页应用（POST /api/tags、/api/login）→ 只认 session/action/tags

跑法（mercari_watch 或 finalmw 的 hub 目录下）：
    python -m unittest test_user_rights -v
"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import bot_commands                     # noqa: E402
import bot_gateway                      # noqa: E402
import bridge                           # noqa: E402
import perms                            # noqa: E402
import webapp                           # noqa: E402
from reliable_store import ReliableStore  # noqa: E402

SECRET = "rights-test-secret-0123456789abcdef"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "rights.db")
        self.store = ReliableStore(self.db)
        self.uid = self.store.user_by_name("alice") or None
        uid = self.store.create_user("alice")
        perms.grant(self.store, "alice", days=30, max_tags=5, scan_interval=10)
        code, _ = self.store.issue_code(uid)
        self.store.redeem_code(code, "bridge", "u-alice")
        self.store.mutate_tags("bridge", "u-alice", ["手表"])
        self.uid = uid
        self.open_id = "u-alice"

    def tearDown(self):
        self.tmp.cleanup()

    def scan(self):
        return self.store.sub(self.uid)["scan_interval"]


class TestBotCommands(Base):
    """机器人口径：频率命令直接拒绝，且不改库。"""

    def say(self, text):
        return bot_commands.dispatch(self.store, bridge.Inbound(
            channel="bridge", uid=self.open_id, text=text, msg_id="m-" + text))

    def test_frequency_commands_are_denied(self):
        for cmd in ("/interval 5s", "/fast", "/freq 1s", "/speed 0", "/rate 3"):
            self.assertIn("用户端不能修改", self.say(cmd), cmd)

    def test_denial_does_not_touch_db(self):
        before = self.scan()
        for cmd in ("/interval 5s", "/fast 1s", "/freq 1"):
            self.say(cmd)
        self.assertEqual(self.scan(), before)

    def test_user_cannot_see_write_verb(self):
        # 用户能看到当前频率（只读），但没有设置入口
        st = self.say("/status")
        self.assertIn("检测频率", st)
        self.assertNotIn("/interval", st)

    def test_tags_still_work(self):
        self.assertIn("已添加", self.say("/add 相机"))


class TestGatewayWhitelist(Base):
    """网关：白名单字段。多传权限字段一律 400，且库不变。"""

    def setUp(self):
        super().setUp()
        handler = type("G", (bot_gateway.Gateway,),
                       {"store": self.store, "secret": SECRET, "channel": "bridge"})
        self.server = bot_gateway.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        super().tearDown()

    def post(self, path, body):
        raw = json.dumps(body, ensure_ascii=False).encode()
        ts = int(time.time())
        req = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.server.server_port, path), data=raw,
            headers={"Content-Type": "application/json",
                     "X-Bridge-Ts": str(ts),
                     "X-Bridge-Sig": bot_gateway.request_signature("POST", path, raw, ts, SECRET)})
        try:
            r = urllib.request.urlopen(req, timeout=5)
        except urllib.error.HTTPError as e:
            r = e
        with r:
            return r.status, json.load(r)

    def test_inbound_rejects_scan_interval(self):
        before = self.scan()
        code, out = self.post("/bot/inbound", {
            "channel": "bridge", "uid": self.open_id, "text": "/status",
            "msg_id": "x1", "scan_interval": 1})
        self.assertEqual(code, 400, out)
        self.assertIn("scan_interval", out["error"])
        self.assertEqual(self.scan(), before)

    def test_inbound_rejects_expire_and_max_tags(self):
        for key, val in (("expire_at", 4102444800), ("max_tags", 99)):
            code, out = self.post("/bot/inbound", {
                "channel": "bridge", "uid": self.open_id, "text": "/status",
                "msg_id": "x-" + key, key: val})
            self.assertEqual(code, 400, (key, out))
        self.assertEqual(self.store.sub(self.uid)["max_tags"], 5)

    def test_inbound_rejects_user_id_and_sql(self):
        for key in ("user_id", "sql"):
            code, out = self.post("/bot/inbound", {
                "channel": "bridge", "uid": self.open_id, "text": "/status",
                "msg_id": "y-" + key, key: 1})
            self.assertEqual(code, 400, (key, out))

    def test_pending_rejects_extra_fields(self):
        code, out = self.post("/bot/pending", {
            "channel": "bridge", "uid": self.open_id, "since": 0, "freq": 1})
        self.assertEqual(code, 400, out)

    def test_ack_rejects_extra_fields(self):
        code, out = self.post("/bot/ack", {
            "channel": "bridge", "uid": self.open_id, "id": 1,
            "success": True, "scan_interval": 5})
        self.assertEqual(code, 400, out)

    def test_normal_inbound_still_works(self):
        code, out = self.post("/bot/inbound", {
            "channel": "bridge", "uid": self.open_id, "text": "/status", "msg_id": "ok1"})
        self.assertEqual(code, 200, out)
        self.assertIn("alice", out["reply"])


class FakeApp:
    """webapp 只依赖 app.login / app.change_tags 两个方法，测试用替身即可。"""

    def __init__(self):
        self.calls = []

    def login(self, code):
        return {"ok": True, "session": "s"}

    def change_tags(self, token, action, tags):
        self.calls.append((action, tags))
        return {"ok": True, "tags": tags}


class TestWebappWhitelist(unittest.TestCase):
    def setUp(self):
        self.app = FakeApp()
        handler = type("W", (webapp.Handler,), {"app": self.app, "app_id": "cli_test"})
        self.server = webapp.BoundedHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def post(self, path, body):
        raw = json.dumps(body, ensure_ascii=False).encode()
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.server.server_port, path),
                                     data=raw, headers={"Content-Type": "application/json"})
        try:
            r = urllib.request.urlopen(req, timeout=5)
        except urllib.error.HTTPError as e:
            r = e
        with r:
            return r.status, json.load(r)

    def test_tags_rejects_interval(self):
        code, out = self.post("/api/tags", {"session": "s", "action": "add",
                                           "tags": ["x"], "scan_interval": 1})
        self.assertEqual(code, 400, out)
        self.assertIn("scan_interval", out["error"])
        self.assertEqual(self.app.calls, [])

    def test_tags_rejects_expire(self):
        code, out = self.post("/api/tags", {"session": "s", "action": "add",
                                           "tags": ["x"], "expire_at": 1})
        self.assertEqual(code, 400, out)

    def test_tags_normal_ok(self):
        code, out = self.post("/api/tags", {"session": "s", "action": "add", "tags": ["x"]})
        self.assertEqual(code, 200, out)
        self.assertEqual(self.app.calls, [("add", ["x"])])

    def test_login_rejects_extra(self):
        code, out = self.post("/api/login", {"code": "c", "max_tags": 9})
        self.assertEqual(code, 400, out)


class TestBridgeCheckKeys(unittest.TestCase):
    def test_allowlist(self):
        bridge.check_keys({"channel": "bridge", "uid": "u", "since": 0}, "/bot/pending")
        with self.assertRaises(bridge.BridgeError):
            bridge.check_keys({"channel": "bridge", "uid": "u", "since": 0, "x": 1},
                              "/bot/pending")

    def test_forbidden_anywhere(self):
        with self.assertRaises(bridge.BridgeError):
            bridge.check_keys({"channel": "bridge", "uid": "u", "msg_id": "1",
                               "text": "/status", "expire_at": 1}, "/bot/inbound")

    def test_unknown_endpoint(self):
        with self.assertRaises(bridge.BridgeError):
            bridge.check_keys({}, "/bot/nope")


if __name__ == "__main__":
    unittest.main(verbosity=2)
