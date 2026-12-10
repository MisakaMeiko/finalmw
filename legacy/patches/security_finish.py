from pathlib import Path
h=Path(__file__).resolve().parent
p=h/'perms.py';s=p.read_text(encoding='utf8');s=s.replace('    if st not in ("active", "expired"):', '    if st == "expired":\n        return "expired"\n    if st != "active":');p.write_text(s,encoding='utf8')
p=h.parent/'py'/'mw_auth.py';s=p.read_text(encoding='utf8');s=s.replace('import gzip','import gzip\nimport io',1);s=s.replace('            data = resp.read()', '''            data = resp.read(8 * 1024 * 1024 + 1)
            if len(data) > 8 * 1024 * 1024:
                raise ValueError('API response exceeds 8 MiB')''');s=s.replace('                data = gzip.decompress(data)','''                with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
                    data = compressed.read(16 * 1024 * 1024 + 1)
                if len(data) > 16 * 1024 * 1024:
                    raise ValueError('Decompressed response exceeds 16 MiB')''');s=s.replace('            except Exception:\n                pass\n        return resp.status', '            except (ValueError, OSError, EOFError):\n                self.close()\n                raise\n        return resp.status');s=s.replace('attempt <= self.retry_max','attempt <= min(12, max(0, self.retry_max))');s=s.replace('2 ** (attempt - 1)','2 ** min(12, attempt - 1)');p.write_text(s,encoding='utf8')
p=h/'webapp.py';s=p.read_text(encoding='utf8');s=s.replace('        u = self.store.user(idn["user_id"]) or {}\n        sub =', '''        u = self.store.user(idn["user_id"]) or {}
        if u.get('status') != 'active':
            raise ValueError('账号已停用')
        sub =''');p.write_text(s,encoding='utf8')
p=h.parent/'py'/'mw_feishu.py';s=p.read_text(encoding='utf8');s=s.replace('                self._last = {k:v for k,v in self._last.items() if now-v < 3600}','                self._last = dict(list(self._last.items())[-2048:])');p.write_text(s,encoding='utf8')
p=h/'feishu_adapter.py';s=p.read_text(encoding='utf8');s=s.replace('        self.timeout = timeout','''        self.timeout = timeout
        from safe_network import api_base
        # Internal gateways must stay loopback or use explicit TLS (no credentials in URL).
        import urllib.parse
        parsed = urllib.parse.urlsplit(base)
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError('Invalid gateway URL')
        if parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1','localhost','::1')):
            raise ValueError('Gateway must use HTTPS or loopback HTTP')''',1);p.write_text(s,encoding='utf8')
print('bounds and status checks applied')
