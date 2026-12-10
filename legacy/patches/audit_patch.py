"""One-off, guarded audit patch; not a runtime entry point."""
from pathlib import Path
ROOT=Path(__file__).resolve().parent

def replace(file,old,new):
 p=ROOT/file
 s=p.read_text(encoding='utf-8'); assert s.count(old)==1,(file,old[:90],s.count(old));p.write_text(s.replace(old,new),encoding='utf-8')

# Web DOM: never insert user-controlled names/tags into HTML or inline handlers.
replace('webapp.py','const APP_ID = {json.dumps(app_id)};','const APP_ID = {json.dumps(app_id).replace("<", chr(92) + "u003c")};')
replace('webapp.py','const DEBUG_CODE = {json.dumps(debug_code)};','const DEBUG_CODE = {json.dumps(debug_code).replace("<", chr(92) + "u003c")};')
p=ROOT/'webapp.py';s=p.read_text(encoding='utf-8');a=s.index("  ui('who').innerHTML");b=s.index('  render(j.tags',a)
s=s[:a]+'''  ui('who').textContent = j.bound
      ? '已绑定：' + j.name + '　到期 ' + j.expire
      : '这个飞书身份还没绑定账号，先在机器人里发 /bind 绑定码';
'''+s[b:]
a=s.index('  box.innerHTML = tags.map');b=s.index('\n}}\n',a)
s=s[:a]+'''  box.replaceChildren();
  for (const t of tags) {{
    const chip = document.createElement('span'); chip.className = 'tag';
    chip.appendChild(document.createTextNode(t));
    const remove = document.createElement('b'); remove.textContent = '×';
    remove.addEventListener('click', () => delTag(t));
    chip.appendChild(remove); box.appendChild(chip);
  }}'''+s[b:]
s=s.replace("fetch('/api/me?session=' + encodeURIComponent(SESSION))", "fetch('/api/me', {{headers: {{Authorization: 'Bearer ' + SESSION}}}})")
p.write_text(s,encoding='utf-8')
replace('webapp.py','import json\n','import json\nfrom http_guard import read_json, BoundedHTTPServer\n')
replace('webapp.py','        if not code or len(code) > 512:','        if not isinstance(code, str) or not code or len(code) > 512:')
replace('webapp.py','        with self._lock:\n            self._sessions[token]', '''        with self._lock:
            now = time.time()
            self._sessions = {k:v for k,v in self._sessions.items() if v['exp'] > now}
            if len(self._sessions) >= 2048:
                raise ValueError('会话容量已满，请稍后重试')
            self._sessions[token]''')
a=(ROOT/'webapp.py').read_text(encoding='utf8');start=a.index('        s = self._sessions.get(token)',a.index('    def session('));end=a.index('\n    def me(',start)
a=a[:start]+'''        if not isinstance(token, str) or len(token) > 128:
            raise ValueError('无效会话')
        with self._lock:
            s = self._sessions.get(token)
            if not s or s['exp'] <= time.time():
                self._sessions.pop(token, None)
                raise ValueError('会话已过期，刷新页面重进')
            return dict(s)
'''+a[end:];(ROOT/'webapp.py').write_text(a,encoding='utf8')
replace('webapp.py','        tags = [t.strip() for t in (tags or []) if isinstance(t, str) and t.strip()]','        if not isinstance(tags, list) or len(tags) > 20 or any(not isinstance(t, str) for t in tags):\n            raise ValueError("tags 必须为最多20项的字符串数组")\n        tags = [t.strip() for t in tags if t.strip()]')
replace('webapp.py','    def log_message(self, fmt, *args):','    def setup(self):\n        super().setup()\n        self.connection.settimeout(10)\n\n    def log_message(self, fmt, *args):')
replace('webapp.py','        self.end_headers()\n        self.wfile.write(data)','''        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Connection', 'close')
        self.close_connection = True
        self.end_headers()
        self.wfile.write(data)''')
a=(ROOT/'webapp.py').read_text(encoding='utf8');start=a.index('        n = int(',a.index('    def _body('));end=a.index('\n    def do_GET(',start);a=a[:start]+'        return read_json(self)\n'+a[end:];(ROOT/'webapp.py').write_text(a,encoding='utf8')
replace('webapp.py','page_html(self.app_id, (q.get("code") or [""])[0])','page_html(self.app_id, (q.get("code") or [""])[0] if os.environ.get("WEBAPP_ALLOW_DEBUG_CODE") == "1" else "")')
replace('webapp.py','self.app.me((q.get("session") or [""])[0])','self.app.me(self.headers.get("Authorization", "").removeprefix("Bearer "))')
replace('webapp.py','    srv = ThreadingHTTPServer((host, port), handler)','    srv = BoundedHTTPServer((host, port), handler)')
replace('webapp.py','raise ValueError(f"换 token 失败：{e}")','raise ValueError("身份服务暂时不可用") from None')
replace('webapp.py','raise ValueError(f"换 token 失败：{resp.code} {resp.msg}")','raise ValueError("身份验证失败")')
# Hub legacy HTTP: bounded input, no stack/path leakage.
replace('hub_server.py','import argparse\n','import argparse\nfrom http_guard import read_json, BoundedHTTPServer\n')
a=(ROOT/'hub_server.py').read_text(encoding='utf8');start=a.index('        n = int(',a.index('    def _body('));end=a.index('\n    def _user(',start);a=a[:start]+'        return read_json(self)\n'+a[end:];a=a.replace('        body = self._body()\n        try:', '        try:\n            body = self._body()');a=a.replace('f"{type(e).__name__}: {e}"','"请求失败"');a=a.replace('srv = ThreadingHTTPServer((cfg["host"], int(cfg["port"])), Handler)','srv = BoundedHTTPServer((cfg["host"], int(cfg["port"])), Handler)');(ROOT/'hub_server.py').write_text(a,encoding='utf8')
replace('hub_server.py','    def log_message(self, fmt, *args):','    def setup(self):\n        super().setup()\n        self.connection.settimeout(10)\n\n    def log_message(self, fmt, *args):')
replace('hub_server.py','        return bool(key) and (self.headers.get("X-Admin-Key") or "") == key','        return bool(key) and secrets.compare_digest((self.headers.get("X-Admin-Key") or "").encode(), key.encode())')
# Retry startup CPU loop, environment override, config consistency.
replace('run_host.py','        except Exception:\n            time.sleep(0.25)','        except Exception:\n            pass\n        time.sleep(0.25)')
replace('run_host.py','    env = dict(os.environ)\n    env.update(read_env(a.env_file))','    env = read_env(a.env_file)\n    env.update(os.environ)')
replace('run_host.py','    env.setdefault("GATEWAY_HOST", "127.0.0.1")','    env["GATEWAY_HOST"] = "127.0.0.1"')
replace('feishu_adapter.py','            print(f"[入站] {uid} → {text[:60]!r}  ({m.message_type})", flush=True)','            if m.chat_type != "p2p":\n                return\n            print(f"[入站] 私聊消息 ({m.message_type})", flush=True)')
replace('feishu_adapter.py','raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")','body = dict(body)\n        body.pop("ts", None)  # msg_id retry must keep an identical semantic body\n        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")')
replace('feishu_adapter.py','        card, text = _card_from_message(m, fs)\n        try:','        try:\n            card, text = _card_from_message(m, fs)')
replace('feishu_adapter.py','    _IMG_CACHE[iid] = key','    if len(_IMG_CACHE) >= 2048:\n        _IMG_CACHE.clear()\n    _IMG_CACHE[iid] = key')
# Bound backoff exponent even when an existing DB contains bad attempts.
replace('reliable_store.py','delay = min(300, 2 ** row[\'attempts\'])','delay = min(300, 2 ** min(9, max(0, row[\'attempts\'])))')
replace('reliable_store.py','        tags = list(dict.fromkeys(normalize_tag(t) for t in tags))','        if not isinstance(tags, list) or len(tags) > 20:\n            raise ValueError("tags 必须为最多20项的数组")\n        tags = list(dict.fromkeys(normalize_tag(t) for t in tags))')
replace('bot_gateway.py','import json\n','import json\nfrom http_guard import BoundedHTTPServer\n')
replace('bot_gateway.py','    srv = ThreadingHTTPServer((os.environ.get','    srv = BoundedHTTPServer((os.environ.get')
replace('bot_gateway.py','except (ValueError, KeyError, TypeError) as e:', 'except (ValueError, KeyError, TypeError, OverflowError) as e:')
print('audit patch applied')
