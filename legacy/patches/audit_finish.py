from pathlib import Path
h=Path(__file__).resolve().parent
p=h.parent/'py'/'mw_feishu.py';s=p.read_text(encoding='utf8')
line='from safe_network import api_base, fetch_product_image, limited_read, product_url\n';s=s.replace(line,'');s=s.replace('import urllib.request\n','import urllib.request\n'+line,1)
s=s.replace('        self._last = {}\n','        self._lock = threading.Lock()\n        self._last = {}\n')
s=s.replace('raw = e.read()', 'raw = limited_read(e)')
s=s.replace('if r.get("code") not in (0, None):','if not 200 <= code < 300 or r.get("code") != 0:')
s=s.replace('if r.get("code") not in (0, None) or not r.get("tenant_access_token"):','if not 200 <= code < 300 or r.get("code") != 0 or not r.get("tenant_access_token"):')
start=s.index('def _unsafe_fetch_image_legacy(');end=s.index('\ndef build_item_card',start);s=s[:start]+s[end:]
s=s.replace('r.read().decode("utf-8")','limited_read(r).decode("utf-8")').replace('e.read().decode("utf-8")','limited_read(e).decode("utf-8")')
s=s.replace('if r.get("code") not in (0, None) or r.get("StatusCode") not in (0, None):','if not 200 <= code < 300 or (r.get("code") != 0 and r.get("StatusCode") != 0):')
s=s.replace('    price = int(item.get("price") or 0)','    try:\n        price = int(item.get("price") or 0)\n    except (TypeError, ValueError, OverflowError):\n        price = 0')
p.write_text(s,encoding='utf8')
# Stronger inbound idempotency ignores transport timestamp and retry JSON formatting.
p=h/'reliable_store.py';s=p.read_text(encoding='utf8');s=s.replace('digest = hashlib.sha256(raw).hexdigest()', '''semantic = {'channel': inbound.channel, 'uid': inbound.uid, 'text': inbound.text,
                    'chat_id': inbound.chat_id, 'is_group': inbound.is_group, 'union_id': inbound.union_id}
        digest = hashlib.sha256(json.dumps(semantic, sort_keys=True, ensure_ascii=False).encode()).hexdigest()''');p.write_text(s,encoding='utf8')
# Subscription update reads must be inside write transaction.
p=h/'db.py';s=p.read_text(encoding='utf8');s=s.replace('        old = self.sub(user_id)\n        fields =','        fields =',1);s=s.replace('        with self._tx() as c:\n            if old is None:', '        with self._tx() as c:\n            old = self._d(c.execute("SELECT * FROM subscriptions WHERE user_id=?", (user_id,)).fetchone())\n            if old is None:',1)
s=s.replace('            user_id = row["user_id"]\n            exist =', '''            user_id = row['user_id']
            account = c.execute('SELECT status FROM users WHERE id=?', (user_id,)).fetchone()
            if not account or account['status'] != 'active':
                return False, '账号已停用', None
            exist =''')
p.write_text(s,encoding='utf8')
# Keep all subprocesses on the same DB (env wins only when explicitly supplied).
p=h/'hub_server.py';s=p.read_text(encoding='utf8');s=s.replace('db_path = cfg.get("perm_db") or ""','db_path = os.environ.get("PERM_DB") or cfg.get("perm_db") or ""');s=s.replace("(admin_key={cfg['admin_key'][:4]}…)",'(admin key configured)');s=s.replace('            nxt = float(self.cfg["poll_interval"])','            nxt = max(0.1, float(self.cfg["poll_interval"]))');p.write_text(s,encoding='utf8')
# Avoid one transient lease/network failure terminating all future outbound notifications.
p=h/'feishu_adapter.py';s=p.read_text(encoding='utf8');s=s.replace('    r = gw.lease(uid)', '''    try:
        r = gw.lease(uid)
    except Exception:
        print('[适配器] 网关暂时不可用，下轮重试')
        return 0, 1''');s=s.replace('            gw.ack(uid, m.get("id"), m.get("receipt"), False, str(e))','            try:\n                gw.ack(uid, m.get("id"), m.get("receipt"), False, "delivery failed")\n            except Exception:\n                pass  # lease expiry retries with stable idempotency key')
s=s.replace('        gw.ack(uid, m.get("id"), m.get("receipt"), True)','        try:\n            ack = gw.ack(uid, m.get("id"), m.get("receipt"), True)\n            if not ack.get("ok"):\n                print("[适配器] 确认未成功，等待租约重试")\n        except Exception:\n            print("[适配器] 确认暂时失败，等待租约重试")')
s=s.replace('uuid=f"mw{m.get(\'mid\')}"','uuid="mw" + hashlib.sha256((uid + ":" + str(m.get("mid"))).encode()).hexdigest()[:40]')
p.write_text(s,encoding='utf8')
print('final audit patches applied')
