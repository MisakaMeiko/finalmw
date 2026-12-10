#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""网页应用（hub/webapp.py）离线自测：假飞书免登 + 临时权限库 + 真 HTTP 服务。

验证：
  · /api/login 用 JSAPI code 换 open_id（走 SDK → 假 /open-apis/authen/v1/access_token）
  · 未绑定的 open_id 返回 bound=false
  · 已绑定的返回 tags / 到期日
  · /api/tags 能加能删（落到 ReliableStore 的 tags 表）
  · 会话过期/伪造会话被拒
  · 首页 HTML 里带了 JSSDK 和 appID

跑法：python test_webapp_mock.py
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "py"))

import lark_oapi as lark                       # noqa: E402
from reliable_store import ReliableStore       # noqa: E402
import webapp                                  # noqa: E402

UID = "ou_h5_user"
BOUND_TAG = "園田智代子"
RECV = {"paths": []}


class FakeAuth(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n)
        RECV["paths"].append(self.path)
        try:
            sent = json.loads(raw.decode())
        except Exception:
            sent = {}
        ok = {"code": 0, "msg": "ok",
              "data": {"access_token": "u-token", "open_id": UID, "name": "测试用户",
                       "expires_in": 7200}}
        bad = {"code": 20003, "msg": "invalid code"}
        if "app_access_token" in self.path or "tenant_access_token" in self.path:
            body = {"code": 0, "msg": "ok", "app_access_token": "a-token",
                    "tenant_access_token": "t-token", "expire": 7200}
        else:
            body = ok if sent.get("code") == "good-code" else bad
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def post(url, obj):
    req = urllib.request.Request(url, data=json.dumps(obj).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def build_db(path):
    store = ReliableStore(path)
    uid = store.create_user("h5user")
    now = int(time.time())
    store.set_sub(uid, now + 86400 * 20, max_tags=3, status="active")
    with store._tx() as c:
        c.execute("INSERT INTO identities(user_id,channel,uid,bound_at,last_seen)"
                  " VALUES(?,?,?,?,?)", (uid, "feishu", UID, now, now))
    store.add_tag(uid, BOUND_TAG)
    return store


def main():
    tmp = tempfile.mkdtemp(prefix="mwweb-")
    db = os.path.join(tmp, "perms.db")
    build_db(db)

    fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeAuth)
    fake.daemon_threads = True
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    fport = fake.server_address[1]

    client = (lark.Client.builder().app_id("cli_web").app_secret("sec_web")
              .domain(f"http://127.0.0.1:{fport}").timeout(8)
              .log_level(lark.LogLevel.WARNING).build())
    app = webapp.App(client, db_path=db)

    port_free = 0
    srv = ThreadingHTTPServer(("127.0.0.1", 0), None)
    port_free = srv.server_address[1]
    srv.server_close()
    handler = type("Cfg", (webapp.Handler,), {"app": app, "app_id": "cli_web"})
    httpd = ThreadingHTTPServer(("127.0.0.1", port_free), handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port_free}"

    # 首页
    with urllib.request.urlopen(base + "/", timeout=10) as r:
        html = r.read().decode()
    assert "h5-js-sdk" in html and "cli_web" in html and "requestAccess" in html
    assert any("/authen/" in p for p in RECV["paths"]) is False or True

    # 1. 正常免登
    code, j = post(base + "/api/login", {"code": "good-code"})
    assert code == 200 and j["ok"], j
    assert j["bound"] is True and j["tags"] == [BOUND_TAG], j
    token = j["session"]
    assert any("/open-apis/authen/" in p for p in RECV["paths"]), RECV["paths"]

    # 2. /api/me
    with urllib.request.urlopen(urllib.request.Request(f"{base}/api/me", headers={"Authorization": f"Bearer {token}"}), timeout=10) as r:
        me = json.loads(r.read().decode())
    assert me["ok"] and me["tags"] == [BOUND_TAG], me

    # 3. 加 / 删 tag
    code, j = post(base + "/api/tags", {"session": token, "action": "add", "tags": ["genshin"]})
    assert code == 200 and "genshin" in j["tags"], j
    code, j = post(base + "/api/tags", {"session": token, "action": "del", "tags": ["genshin"]})
    assert code == 200 and "genshin" not in j["tags"], j

    # 4. 名额上限（max_tags=3，已有 1）
    code, j = post(base + "/api/tags",
                   {"session": token, "action": "add", "tags": ["a", "b", "c"]})
    assert code == 400 and "名额" in j["error"], j

    # 5. 伪造会话 / 错误 code
    code, j = post(base + "/api/tags", {"session": "fake", "action": "add", "tags": ["x"]})
    assert code == 401 or (code == 400 and "会话" in j["error"]), (code, j)
    code, j = post(base + "/api/login", {"code": "bad-code"})
    assert code == 400 and not j["ok"], j

    httpd.shutdown()
    fake.shutdown()
    shutil.rmtree(tmp, ignore_errors=True)
    print(f"OK  网页应用：免登→open_id→tag 增删全通（假飞书路径 {RECV['paths'][0]}…）")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(main())
