#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书客户端里的「mw 订阅页」（网页应用后端）。

作用：让用户不用装 exe，在飞书工作台/侧边栏点开就能看到自己的订阅、加删关键词。
身份不靠用户输入，靠飞书 JSAPI 免登：
    网页 tt.requestAccess({appID}) → code → 后端换 open_id → 查 identities 表

路由：
    GET  /               订阅页（内嵌 JSSDK，PC/移动端都能开）
    GET  /health         探活
    POST /api/login      {"code": "..."} → {session, bound, name, tags, expire}
    POST /api/tags       {"session": "...", "action": "add|del", "tags": ["..."]}
    GET  /api/me?session=...

配置（环境变量）：
    FEISHU_APP_ID / FEISHU_APP_SECRET   自建应用凭证
    FEISHU_BASE                         自测时指向本地假服务器
    PERM_DB                             hub 权限库路径（默认 hub_data/perms.db）
    WEBAPP_PORT                         默认 8790
    WEBAPP_HOST                         默认 127.0.0.1（线上一般放 Nginx 后面）

跑法：
    set FEISHU_APP_ID=cli_xxx & set FEISHU_APP_SECRET=xxx & python webapp.py
    浏览器自测（不在飞书里）：http://127.0.0.1:8790/?code=调试码
"""

import json
from http_guard import read_json, BoundedHTTPServer
import os
import secrets
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "py"))

import lark_oapi as lark                                   # noqa: E402
from lark_oapi.api.authen.v1 import (                      # noqa: E402
    CreateAccessTokenRequest, CreateAccessTokenRequestBody)

try:
    from reliable_store import ReliableStore
except ImportError:                                        # 单独跑时也能起（只看不写）
    ReliableStore = None

SESSION_TTL = 30 * 60
JSSDK = "https://lf-scm-cn.feishucdn.com/lark/op/h5-js-sdk-1.5.48.js"


def make_client():
    app_id = os.environ.get("FEISHU_APP_ID", "")
    app_secret = os.environ.get("FEISHU_APP_SECRET", "")
    if not (app_id and app_secret):
        raise SystemExit("需要 FEISHU_APP_ID / FEISHU_APP_SECRET")
    return lark.Client.builder() \
        .app_id(app_id).app_secret(app_secret) \
        .domain(os.environ.get("FEISHU_BASE", lark.FEISHU_DOMAIN)) \
        .timeout(12).log_level(lark.LogLevel.WARNING).build()


def page_html(app_id, debug_code=""):
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Mercari 上新订阅</title>
<script type="text/javascript" src="{JSSDK}"></script>
<style>
 body{{font:15px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;margin:0;padding:16px;
      background:#f5f6f7;color:#1f2329}}
 .card{{background:#fff;border-radius:12px;padding:16px;margin-bottom:12px;box-shadow:0 1px 3px rgba(0,0,0,.08)}}
 h1{{font-size:18px;margin:0 0 8px}} .muted{{color:#8f959e;font-size:13px}}
 input{{flex:1;padding:9px 12px;border:1px solid #dee0e3;border-radius:8px;font-size:15px}}
 button{{padding:9px 14px;border:0;border-radius:8px;background:#3370ff;color:#fff;font-size:15px}}
 button.ghost{{background:#eef1f5;color:#1f2329}}
 .row{{display:flex;gap:8px;margin-top:10px}}
 .tag{{display:inline-flex;align-items:center;gap:6px;background:#eef1f5;border-radius:999px;
       padding:5px 10px;margin:4px 6px 0 0;font-size:14px}}
 .tag b{{cursor:pointer;color:#8f959e;font-weight:400}}
 .err{{color:#d83931}} .ok{{color:#2ea121}}
</style></head>
<body>
<div class="card">
  <h1>Mercari 上新订阅</h1>
  <div class="muted" id="who">正在获取飞书身份…</div>
</div>
<div class="card">
  <div style="margin-bottom:6px">已订阅</div>
  <div id="tags" class="muted">—</div>
  <div class="row">
    <input id="kw" placeholder="关键词，如 園田智代子">
    <button onclick="addTag()">添加</button>
  </div>
  <div class="row"><button class="ghost" onclick="refresh()">刷新</button></div>
</div>
<div class="card muted" id="msg"></div>
<script>
const APP_ID = {json.dumps(app_id).replace("<", chr(92) + "u003c")};
const DEBUG_CODE = {json.dumps(debug_code).replace("<", chr(92) + "u003c")};
let SESSION = null;

function ui(id) {{ return document.getElementById(id); }}
function say(t, cls) {{ ui('msg').className = 'card ' + (cls || 'muted'); ui('msg').textContent = t; }}

async function login(code) {{
  const r = await fetch('/api/login', {{method:'POST', headers:{{'Content-Type':'application/json'}},
                                      body: JSON.stringify({{code: code}})}});
  const j = await r.json();
  if (!j.ok) {{ say('登录失败：' + j.error, 'err'); return; }}
  SESSION = j.session;
  ui('who').textContent = j.bound
      ? '已绑定：' + j.name + '　到期 ' + j.expire
      : '这个飞书身份还没绑定账号，先在机器人里发 /bind 绑定码';
  render(j.tags || []);
}}

function render(tags) {{
  const box = ui('tags');
  if (!tags.length) {{ box.className='muted'; box.textContent='（空）'; return; }}
  box.className = '';
  box.replaceChildren();
  for (const t of tags) {{
    const chip = document.createElement('span'); chip.className = 'tag';
    chip.appendChild(document.createTextNode(t));
    const remove = document.createElement('b'); remove.textContent = '×';
    remove.addEventListener('click', () => delTag(t));
    chip.appendChild(remove); box.appendChild(chip);
  }}
}}

async function refresh() {{
  if (!SESSION) return;
  const j = await (await fetch('/api/me', {{headers: {{Authorization: 'Bearer ' + SESSION}}}})).json();
  if (j.ok) {{ render(j.tags || []); say('已刷新'); }} else say(j.error, 'err');
}}

async function addTag() {{
  const v = ui('kw').value.trim(); if (!v || !SESSION) return;
  await submit('add', [v]); ui('kw').value = '';
}}

async function delTag(t) {{ await submit('del', [t]); }}

async function submit(action, tags) {{
  const r = await fetch('/api/tags', {{method:'POST', headers:{{'Content-Type':'application/json'}},
      body: JSON.stringify({{session: SESSION, action: action, tags: tags}})}});
  const j = await r.json();
  if (j.ok) {{ render(j.tags || []); say(action === 'add' ? '已添加' : '已删除', 'ok'); }}
  else say(j.error || '操作失败', 'err');
}}

function boot() {{
  if (DEBUG_CODE) {{ login(DEBUG_CODE); return; }}
  if (window.tt && window.tt.requestAccess) {{
    window.tt.requestAccess({{
      appID: APP_ID, scopeList: [],
      success: (res) => login(res.code),
      fail: (e) => say('免登失败（请确认是在飞书客户端内打开）：' + JSON.stringify(e), 'err')
    }});
  }} else {{
    say('不在飞书客户端内。请从飞书工作台打开，或在网址后加 ?code=调试码', 'err');
  }}
}}
boot();
</script></body></html>"""


class App:
    """业务逻辑，和 HTTP 层分开，方便单测。"""

    def __init__(self, client, db_path=None, store=None):
        self.client = client
        self.db_path = db_path or os.environ.get(
            "PERM_DB", os.path.join(HERE, "hub_data", "perms.db"))
        self._store = store
        self._lock = threading.Lock()
        self._sessions = {}

    @property
    def store(self):
        if self._store is None:
            if ReliableStore is None:
                raise RuntimeError("找不到 reliable_store（要在 hub/ 目录下运行）")
            self._store = ReliableStore(self.db_path)
        return self._store

    # ------------------------------------------------------------ 免登
    def exchange_code(self, code):
        """JSAPI 的 code → open_id。只信飞书返回的，绝不信前端传的 open_id。"""
        req = (CreateAccessTokenRequest.builder()
               .request_body(CreateAccessTokenRequestBody.builder()
                             .grant_type("authorization_code").code(code).build())
               .build())
        try:
            resp = self.client.authen.v1.access_token.create(req)
        except Exception as e:                  # SDK 对取 token 失败会直接抛
            raise ValueError("身份服务暂时不可用") from None
        if not resp.success():
            raise ValueError("身份验证失败")
        d = resp.data
        return getattr(d, "open_id", None), getattr(d, "name", "") or ""

    def login(self, code):
        if not isinstance(code, str) or not code or len(code) > 512:
            raise ValueError("code 不合法")
        open_id, name = self.exchange_code(code)
        if not open_id:
            raise ValueError("飞书没有返回 open_id（检查应用权限 contact:user.base:readonly 或免登配置）")
        token = secrets.token_urlsafe(24)
        with self._lock:
            now = time.time()
            self._sessions = {k:v for k,v in self._sessions.items() if v['exp'] > now}
            if len(self._sessions) >= 2048:
                raise ValueError('会话容量已满，请稍后重试')
            self._sessions[token] = {"open_id": open_id, "exp": time.time() + SESSION_TTL}
        return {"ok": True, "session": token, "open_id": open_id, **self._profile(open_id, name)}

    def _profile(self, open_id, name=""):
        idn = self.store.identity("feishu", open_id)
        if not idn:
            return {"bound": False, "name": name, "tags": [], "expire": ""}
        u = self.store.user(idn["user_id"]) or {}
        if u.get('status') != 'active':
            raise ValueError('账号已停用')
        sub = self.store.sub(idn["user_id"]) or {}
        exp = sub.get("expire_at")
        return {"bound": True,
                "name": u.get("name") or name,
                "tags": self.store.tags(idn["user_id"]),
                "expire": time.strftime("%Y-%m-%d", time.localtime(exp)) if exp else "—"}

    # ------------------------------------------------------------ 会话
    def session(self, token):
        if not isinstance(token, str) or len(token) > 128:
            raise ValueError('无效会话')
        with self._lock:
            s = self._sessions.get(token)
            if not s or s['exp'] <= time.time():
                self._sessions.pop(token, None)
                raise ValueError('会话已过期，刷新页面重进')
            return dict(s)

    def me(self, token):
        s = self.session(token)
        return {"ok": True, **self._profile(s["open_id"])}

    def change_tags(self, token, action, tags):
        if action not in ("add", "del"):
            raise ValueError("action 只能是 add / del")
        s = self.session(token)
        idn = self.store.identity("feishu", s["open_id"])
        if not idn:
            raise ValueError("还没绑定账号，先在机器人里发 /bind 绑定码")
        if not isinstance(tags, list) or len(tags) > 20 or any(not isinstance(t, str) for t in tags):
            raise ValueError("tags 必须为最多20项的字符串数组")
        tags = [t.strip() for t in tags if t.strip()]
        if not tags:
            raise ValueError("关键词为空")
        if len(tags) > 20:
            raise ValueError("一次最多 20 个")
        left = self.store.mutate_tags("feishu", s["open_id"], tags,
                                      remove=(action == "del"))
        return {"ok": True, "tags": left}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    app = None
    app_id = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Connection', 'close')
        self.close_connection = True
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _body(self):
        return read_json(self)

    def _only(self, body, allowed):
        """只允许指定字段，多一个就 400。频率/期限/名额永远进不来。"""
        extra = sorted(set(body) - set(allowed))
        if extra:
            raise ValueError("不接受字段: " + ", ".join(extra))

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/health":
            return self._json(200, {"ok": True})
        if u.path in ("/", "/index.html"):
            q = urllib.parse.parse_qs(u.query)
            return self._send(200, page_html(self.app_id, (q.get("code") or [""])[0] if os.environ.get("WEBAPP_ALLOW_DEBUG_CODE") == "1" else ""),
                              "text/html; charset=utf-8")
        if u.path == "/api/me":
            q = urllib.parse.parse_qs(u.query)
            try:
                return self._json(200, self.app.me(self.headers.get("Authorization", "").removeprefix("Bearer ")))
            except ValueError as e:
                return self._json(401, {"ok": False, "error": str(e)})
        return self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        try:
            body = self._body()
            if not isinstance(body, dict):
                return self._json(400, {"ok": False, "error": "body 必须是对象"})
            # 网页端只允许改关键词；频率/期限/名额这些权限字段一律拒收
            if u.path == "/api/login":
                self._only(body, {"code"})
                return self._json(200, self.app.login(body.get("code", "")))
            if u.path == "/api/tags":
                self._only(body, {"session", "action", "tags"})
                return self._json(200, self.app.change_tags(
                    body.get("session", ""), body.get("action", ""), body.get("tags")))
            return self._json(404, {"ok": False, "error": "not found"})
        except ValueError as e:
            return self._json(400, {"ok": False, "error": str(e)})
        except Exception as e:                      # 不把内部堆栈暴露给客户端
            print(f"[webapp] 500 {u.path}: {type(e).__name__}: {e}")
            return self._json(500, {"ok": False, "error": "服务器内部错误"})


def serve(app, app_id, host="127.0.0.1", port=8790):
    handler = type("Configured", (Handler,), {"app": app, "app_id": app_id})
    srv = BoundedHTTPServer((host, port), handler)
    srv.daemon_threads = True
    print(f"订阅页: http://{host}:{port}/  （app_id={app_id}）")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


def main():
    client = make_client()
    app = App(client)
    app_id = os.environ.get("FEISHU_APP_ID", "")
    serve(app, app_id, os.environ.get("WEBAPP_HOST", "127.0.0.1"),
          int(os.environ.get("WEBAPP_PORT", "8790")))


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True, write_through=True)
    except Exception:
        pass
    main()
