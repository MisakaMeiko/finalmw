"""Restricted remote fetches for product images and credential-bearing APIs."""
import ipaddress
import os
import socket
import urllib.parse
import urllib.request

MAX_RESPONSE = 2 * 1024 * 1024

# 198.18.0.0/15 是 RFC 2544 基准测试网段，现实中不会被路由。透明代理 / TUN 模式
# （Clash fake-ip、Surge 等）会把所有域名解析到这一网段，于是"解析结果必须是公网
# 地址"这条 SSRF 防线会把正常的商品图也拦掉。
# 默认仍然拦；本机在代理环境下需要看图时显式打开：
#     set MW_TRUST_FAKE_IP=1
FAKE_IP_NETS = (ipaddress.ip_network("198.18.0.0/15"),)


def _trusted_fake_ip(addr):
    if os.environ.get("MW_TRUST_FAKE_IP") != "1":
        return False
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return any(ip in net for net in FAKE_IP_NETS)


def _is_public(addr):
    return ipaddress.ip_address(addr).is_global or _trusted_fake_ip(addr)


def api_base(value):
    parsed = urllib.parse.urlsplit(value)
    if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ('', '/'):
        raise ValueError('Invalid API base')
    if parsed.scheme == 'https' and parsed.hostname in ('open.feishu.cn', 'open.larksuite.com') and parsed.port in (None, 443):
        return value.rstrip('/')
    if parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', '::1', 'localhost'):
        return value.rstrip('/')  # explicit localhost fixtures only
    raise ValueError('API base must be official HTTPS or localhost test server')


def safe_image_url(value):
    if not isinstance(value, str) or len(value) > 2048:
        return False
    p = urllib.parse.urlsplit(value)
    if p.scheme != 'https' or p.username or p.password or p.port not in (None, 443):
        return False
    host = (p.hostname or '').lower()
    if host != 'static.mercdn.net':
        return False
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return bool(addresses) and all(_is_public(a[4][0]) for a in addresses)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def limited_read(response, limit=MAX_RESPONSE):
    data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Remote response too large')
    return data


def fetch_product_image(url, timeout=10):
    try:
        if not safe_image_url(url):
            return None
        opener = urllib.request.build_opener(NoRedirect())
        request = urllib.request.Request(url, headers={'User-Agent':'MercariWatch/1.0'})
        with opener.open(request, timeout=timeout) as r:
            if not r.headers.get('Content-Type', '').lower().startswith('image/'):
                return None
            data = limited_read(r, 5 * 1024 * 1024)
        return data if len(data) > 512 else None
    except Exception:
        return None


def product_url(value):
    try:
        p = urllib.parse.urlsplit(value)
        if p.scheme == 'https' and p.hostname == 'jp.mercari.com' and not p.username and not p.password and p.port in (None,443):
            return value
    except (TypeError, ValueError):
        pass
    return ''
