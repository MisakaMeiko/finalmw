from pathlib import Path
py=Path(__file__).resolve().parent.parent/'py'; hub=Path(__file__).resolve().parent
def rep(p,old,new,count=1):
 s=p.read_text(encoding='utf8'); assert s.count(old)==count,(p.name,old[:60],s.count(old));p.write_text(s.replace(old,new,count),encoding='utf8')
p=py/'mw_feishu.py'
# Initial network import/base/response edits already applied.
# GET helper handles token/health metadata with bounded response reading.
rep(p,'        return json.loads(r.read().decode("utf-8"))','        return json.loads(limited_read(r).decode("utf-8"))')
old='''    def _wait_slot(self, receive_id):
        last = self._last.get(receive_id, 0.0)
        gap = time.time() - last
        if gap < self.min_interval:
            time.sleep(self.min_interval - gap)
        self._last[receive_id] = time.time()'''
new='''    def _wait_slot(self, receive_id):
        # Serialize per-recipient pacing and bound cache growth.
        with self._lock:
            last = self._last.get(receive_id, 0.0)
            gap = time.time() - last
            if gap < self.min_interval:
                time.sleep(self.min_interval - gap)
            self._last[receive_id] = time.time()
            if len(self._last) > 4096:
                now = time.time()
                self._last = {k:v for k,v in self._last.items() if now-v < 3600}'''
rep(p,old,new,2)
start='''def fetch_image(url, timeout=10):
    """下载商品图（mercari 的 static.mercdn.net 缩略图），失败返回 None。"""
    if not url:
        return None
    try:'''
rep(p,start,'''def fetch_image(url, timeout=10):
    """仅从允许的 Mercari 缩略图域名下载，并限制重定向和大小。"""
    return fetch_product_image(url, timeout=timeout)


def _unsafe_fetch_image_legacy(url, timeout=10):
    if not url:
        return None
    try:''')
rep(p,'with urllib.request.urlopen(req, timeout=timeout) as r:\n            data = r.read()','with urllib.request.urlopen(req, timeout=timeout) as r:\n            data = limited_read(r, 5 * 1024 * 1024)')
# Product link validation in both card builders
rep(p,'url = item.get("url") or ""','url = product_url(item.get("url") or "")')
rep(p,'url = it.get("url") or ""','url = product_url(it.get("url") or "")')
# Remove fallback logs that include sensitive body fragments
p=hub/'hub_server.py';rep(p,'self.log(f"[监听] http://{cfg[\'host\']}:{cfg[\'port\']}  (admin_key={cfg[\'admin_key\'][:4]}…)")','self.log(f"[监听] http://{cfg[\'host\']}:{cfg[\'port\']}  (admin key 已配置)")')
# Local test allowlist remains safe for custom localhost port, official API only standard HTTPS
print('network patch applied')
