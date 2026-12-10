#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主机端冒烟测试：run_host 起网关+适配器，模拟「用户绑定 + 抓到上新」，看飞书是否收到。

链路（全在 127.0.0.1）：
    run_host.py
      ├─ bot_gateway → 真签名网关
      └─ feishu_adapter → 轮询网关 → 发消息到「假飞书」
    测试脚本：2 秒后往 DB 里插 identity + tag + outbox，等价于用户 /bind + 抓到上新

跑法：python test_host_smoke.py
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "py"))

from reliable_store import ReliableStore        # noqa: E402

UID = "ou_smoke_user"
TAG = "園田智代子"
TITLE = "【新品】冒烟测试 アクスタ"
TOKEN = "t-smoke"
ENC = {"encoding": "utf-8", "errors": "replace"}
RECV = {"messages": [], "token": 0}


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
        if self.path.endswith("/tenant_access_token/internal"):
            RECV["token"] += 1
            return self._send({"code": 0, "tenant_access_token": TOKEN, "expire": 7200})
        if self.path.startswith("/open-apis/im/v1/messages"):
            body = json.loads(raw)
            RECV["messages"].append(body)
            return self._send({"code": 0, "data": {"message_id": "om_smoke"}})
        return self._send({"code": 0, "data": {}})


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def main():
    tmp = tempfile.mkdtemp(prefix="mwhost-")
    db = os.path.join(tmp, "perms.db")
    ReliableStore(db)                      # 建表
    env_file = os.path.join(tmp, "feishu.env")
    gw_port = free_port()

    fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeFeishu)
    fake.daemon_threads = True
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    fport = fake.server_address[1]

    with open(env_file, "w", encoding="utf-8") as f:
        f.write("\n".join([
            "FEISHU_APP_ID=cli_smoke",
            "FEISHU_APP_SECRET=sec_smoke",
            "FEISHU_BACKEND=http",
            "BRIDGE_SECRET=" + "s" * 40,
            "BRIDGE_CHANNEL=feishu",
            f"PERM_DB={db}",
            f"GATEWAY_PORT={gw_port}",
            f"FEISHU_BASE=http://127.0.0.1:{fport}",
        ]) + "\n")

    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    p = subprocess.Popen([sys.executable, "-X", "utf8", "-u", "run_host.py",
                          "--env-file", env_file, "--no-hub", "--no-inbound",
                          "--duration", "30", "--interval", "2"],
                         cwd=HERE, env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, **ENC)
    try:
        # 等适配器就绪
        time.sleep(3)
        pass  # 适配器是懒取 token：第一次真发才取

        # 模拟用户 /bind（identity）+ /add（tag）+ 抓到上新（outbox）
        store = ReliableStore(db)
        now = int(time.time())
        uid = store.create_user("smoke")
        store.set_sub(uid, now + 86400 * 7, max_tags=3, status="active")
        with store._tx() as c:
            c.execute("INSERT INTO identities(user_id,channel,uid,bound_at,last_seen)"
                      " VALUES(?,?,?,?,?)", (uid, "feishu", UID, now, now))
            idn = c.execute("SELECT id FROM identities WHERE channel=? AND uid=?",
                            ("feishu", UID)).fetchone()["id"]
            c.execute("INSERT OR IGNORE INTO tags VALUES(?,?,'active',?)", (uid, TAG, now))
            item = {"id": "m_smoke", "title": TITLE, "price": 2600,
                    "url": "https://jp.mercari.com/item/m_smoke", "thumb": ""}
            c.execute("INSERT INTO outbox(identity_id,tag,item_id,payload) VALUES(?,?,?,?)",
                      (idn, TAG, "m_smoke", json.dumps(item, ensure_ascii=False)))

        deadline = time.time() + 10
        while time.time() < deadline and not RECV["messages"]:
            time.sleep(0.3)
        assert RECV["messages"], "飞书没收到上新卡片"
        msg = RECV["messages"][0]
        assert msg["receive_id"] == UID, msg
        card = json.dumps(json.loads(msg["content"]), ensure_ascii=False)
        assert TITLE in card and "2,600" in card, card[:300]
        print(f"OK  主机端冒烟：run_host → 网关 → 适配器 → 飞书（{msg['msg_type']}，"
              f"uuid={msg['uuid']}）")
        return 0
    finally:
        p.terminate()
        try:
            out = p.communicate(timeout=10)[0]
        except subprocess.TimeoutExpired:
            p.kill()
            out = p.communicate()[0]
        fake.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)
        if os.environ.get("SHOW_LOG"):
            print(out)


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass
    sys.exit(main())

