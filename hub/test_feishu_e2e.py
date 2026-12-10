#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""端到端自测：hub 网关 + 飞书适配器 + 假飞书服务器，全在 127.0.0.1。

验证链路：
    outbox(待发) → bot_gateway /bot/pending（HMAC 签名 + 租约）→ feishu_adapter
    → 飞书 im/v1/messages（假服务器记录）→ /bot/ack → outbox 状态变 sent

跑法：python test_feishu_e2e.py
"""

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "py"))

from reliable_store import ReliableStore        # noqa: E402

SECRET = "e2e-" + "x" * 40
UID = "ou_e2e_user"
TAG = "genshin"
TITLE = "【新品】テスト フィギュア 未開封"
TOKEN = "t-e2e-token"
ENC = {"encoding": "utf-8", "errors": "replace"}

RECV = {"messages": []}


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def make_db(path):
    store = ReliableStore(path)
    uid = store.create_user("e2e")
    now = int(time.time())
    store.set_sub(uid, now + 86400 * 30, max_tags=5, status="active")
    with store._tx() as c:
        c.execute("INSERT INTO identities(user_id,channel,uid,bound_at,last_seen)"
                  " VALUES(?,?,?,?,?)", (uid, "feishu", UID, now, now))
        idn = c.execute("SELECT id FROM identities WHERE channel=? AND uid=?",
                        ("feishu", UID)).fetchone()["id"]
        c.execute("INSERT OR IGNORE INTO tags VALUES(?,?,'active',?)", (uid, TAG, now))
    add_item(store, "m999", TITLE, 4500)
    return store


def add_item(store, item_id, title, price):
    """往 outbox 塞一条待发（等价于抓取端发现上新）。"""
    with store._tx() as c:
        idn = c.execute("SELECT id FROM identities WHERE channel=? AND uid=?",
                        ("feishu", UID)).fetchone()["id"]
        item = {"id": item_id, "title": title, "price": price,
                "url": f"https://jp.mercari.com/item/{item_id}", "thumb": ""}
        c.execute("INSERT INTO outbox(identity_id,tag,item_id,payload) VALUES(?,?,?,?)",
                  (idn, TAG, item_id, json.dumps(item, ensure_ascii=False)))


class FakeFeishu(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n)
        if self.path.endswith("/auth/v3/tenant_access_token/internal"):
            return self._send({"code": 0, "tenant_access_token": TOKEN, "expire": 7200})
        if self.path.startswith("/open-apis/im/v1/messages"):
            body = json.loads(raw)
            assert self.headers.get("Authorization") == f"Bearer {TOKEN}"
            RECV["messages"].append(body)
            return self._send({"code": 0, "data": {"message_id": "om_e2e"}})
        return self._send({"code": 0})


def wait_health(url, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        try:
            with urllib.request.urlopen(url + "/health", timeout=1) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.2)
    return False


def main():
    tmp = tempfile.mkdtemp(prefix="mwfe2e-")
    db = os.path.join(tmp, "perms.db")
    make_db(db)

    fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeFeishu)
    fake.daemon_threads = True
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    fport = fake.server_address[1]

    gport = free_port()
    env = dict(os.environ)
    env.update({"PERM_DB": db, "BRIDGE_SECRET": SECRET, "BRIDGE_CHANNEL": "feishu",
                "GATEWAY_PORT": str(gport), "GATEWAY_HOST": "127.0.0.1",
                "PYTHONIOENCODING": "utf-8"})
    gw = subprocess.Popen([sys.executable, os.path.join(HERE, "bot_gateway.py")],
                          env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, **ENC)
    gw_url = f"http://127.0.0.1:{gport}"
    try:
        if not wait_health(gw_url):
            out = gw.stdout.read() if gw.stdout else ""
            raise SystemExit(f"网关没起来：{out[:400]}")
        print(f"[e2e] gateway {gw_url} / fake feishu :{fport}")

        aenv = dict(os.environ)
        aenv.update({"FEISHU_APP_ID": "cli_e2e", "FEISHU_APP_SECRET": "sec_e2e",
                     "FEISHU_BASE": f"http://127.0.0.1:{fport}",
                     "PYTHONIOENCODING": "utf-8"})

        def run_adapter(backend):
            e = dict(aenv, FEISHU_BACKEND=backend)
            r = subprocess.run([sys.executable, os.path.join(HERE, "feishu_adapter.py"),
                                "--gateway", gw_url, "--secret", SECRET,
                                "--uids", UID, "--once", "--verbose"],
                               env=e, capture_output=True, text=True, timeout=60, **ENC)
            if r.returncode != 0:
                print(r.stdout)
                print(r.stderr)
                raise SystemExit(f"适配器（{backend}）退出码 {r.returncode}")
            for line in r.stdout.strip().splitlines():
                if "后端" in line or "投递" in line or "完成" in line:
                    print(f"  [{backend}] {line}")

        # 第一轮：纯标准库后端
        run_adapter("http")
        assert len(RECV["messages"]) == 1, RECV["messages"]
        msg = RECV["messages"][0]
        assert msg["receive_id"] == UID, msg
        assert msg["msg_type"] == "interactive", msg
        text = json.dumps(json.loads(msg["content"]), ensure_ascii=False)
        assert TITLE in text and "4,500" in text, text[:400]
        expected_uuid = "mw" + __import__('hashlib').sha256((UID + ':1').encode()).hexdigest()[:40]
        assert msg["uuid"] == expected_uuid, msg.get("uuid")

        con = sqlite3.connect(db)
        state = con.execute("SELECT state FROM outbox WHERE item_id='m999'").fetchone()[0]
        con.close()
        assert state == "sent", f"outbox 状态应为 sent，实际 {state}"

        # 第二轮：官方 SDK 后端（新的一条上新）
        add_item(ReliableStore(db), "m1000", "SDK 后端测试 ポスター", 7800)
        run_adapter("sdk")
        assert len(RECV["messages"]) == 2, "SDK 后端没发出第二条"
        text2 = json.dumps(json.loads(RECV["messages"][1]["content"]), ensure_ascii=False)
        assert "SDK 后端测试" in text2 and "7,800" in text2, text2[:400]
        con = sqlite3.connect(db)
        st2 = con.execute("SELECT state FROM outbox WHERE item_id='m1000'").fetchone()[0]
        con.close()
        assert st2 == "sent", f"SDK 后端 outbox 状态应为 sent，实际 {st2}"

        # 第三轮：没新消息，两种后端都不该重发
        before = len(RECV["messages"])
        for backend in ("http", "sdk"):
            run_adapter(backend)
        assert len(RECV["messages"]) == before, "重复投递了"
        print(f"[e2e] OK：http/sdk 两个后端各投递成功，共 {before} 条，outbox=sent，重复轮次无重发")
        return 0
    finally:
        gw.terminate()
        try:
            gw.wait(timeout=5)
        except Exception:
            gw.kill()
        fake.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    raise SystemExit(main())
