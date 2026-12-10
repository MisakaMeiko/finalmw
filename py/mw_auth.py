#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""鉴权 / 传输层。

结论（capture/FINDINGS.md 有完整证据）：
  - Mercari 网页端调 api.mercari.jp **不带 Authorization**，也没有 bearer token；
  - 唯一的凭证是 `DPoP` 头（ES256 JWT proof）+ `X-Platform: web`；
  - 服务端只用 proof header 里自带的 jwk 验签，**不校验密钥是否注册过**；
  - 因此本地自己生成一对 P-256 密钥即可，永久有效、无需续期、无需浏览器。

所以这个模块不做「token 缓存/刷新」，只做：密钥持久化 + 连接复用 + 退避重试。
"""

import gzip
import io
import http.client
import json
import os
import random
import socket
import ssl
import time
import uuid

import mw_dpop

API_HOST = "api.mercari.jp"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36 Edg/158.0.0.0")


class ApiError(Exception):
    def __init__(self, status, message, body=""):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message
        self.body = body


class Keys:
    """设备身份：一份 P-256 私钥 + 一个固定 device uuid，落盘复用。"""

    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, "identity.json")
        self.data_dir = data_dir
        self.key = None
        self.device_uuid = None
        self.load()

    def load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                obj = json.load(f)
            self.key = mw_dpop.key_from_json(obj["key"])
            self.device_uuid = obj["device_uuid"]
            return
        except FileNotFoundError:
            pass
        except Exception:
            pass
        self.key = mw_dpop.keygen()
        self.device_uuid = str(uuid.uuid4())
        self.save()

    def save(self):
        os.makedirs(self.data_dir, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"device_uuid": self.device_uuid,
                       "key": mw_dpop.key_to_json(self.key),
                       "jkt": mw_dpop.jkt(self.key),
                       "created": int(time.time())}, f, ensure_ascii=False)
        os.replace(tmp, self.path)

    def reset(self):
        try:
            os.remove(self.path)
        except OSError:
            pass
        self.load()


class Client:
    """到 api.mercari.jp 的最小客户端：连接复用 + 每请求现签 DPoP + 退避重试。"""

    def __init__(self, data_dir, proxy=None, timeout=25, retry_max=12,
                 country_code="HK", verbose=False, fallback_proxy=None):
        self.data_dir = data_dir
        self.keys = Keys(data_dir)
        self.proxy = (proxy or "").strip()
        self.fallback_proxy = fallback_proxy
        self.timeout = timeout
        self.retry_max = retry_max
        self.country_code = country_code
        self.verbose = verbose
        self.conn = None
        self.request_pacer = None
        self.ssl_ctx = ssl.create_default_context()
        self.stats = {"req": 0, "retry": 0, "fail": 0, "switch": 0}

    # ------------------------------------------------------------ 连接
    def _connect(self):
        if self.conn is not None:
            return self.conn
        if self.proxy and self.proxy.lower() not in ("none", "direct", "-"):
            host, _, port = self.proxy.partition(":")
            conn = http.client.HTTPSConnection(host, int(port or 7890),
                                               timeout=self.timeout, context=self.ssl_ctx)
            conn.set_tunnel(API_HOST, 443)
        else:
            conn = http.client.HTTPSConnection(API_HOST, 443, timeout=self.timeout,
                                               context=self.ssl_ctx)
        self.conn = conn
        return conn

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None

    # ------------------------------------------------------------ 请求
    def _once(self, path, body_obj, method="POST"):
        if self.request_pacer is not None:
            self.request_pacer.wait()
        url = f"https://{API_HOST}{path}"
        raw = json.dumps(body_obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        proof, payload = mw_dpop.dpop_proof(self.keys.key, url, method, self.keys.device_uuid)
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "Accept-Encoding": "gzip",
            "Accept-Language": "ja",
            "Origin": "https://jp.mercari.com",
            "Referer": "https://jp.mercari.com/",
            "User-Agent": UA,
            "X-Platform": "web",
            "X-Country-Code": self.country_code,
            "DPoP": proof,
            "Connection": "keep-alive",
        }
        conn = self._connect()
        t0 = time.time()
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = resp.read(8 * 1024 * 1024 + 1)
            if len(data) > 8 * 1024 * 1024:
                raise ValueError('API response exceeds 8 MiB')
        except Exception:
            self.close()
            raise
        ms = int((time.time() - t0) * 1000)
        if resp.getheader("Content-Encoding") == "gzip":
            try:
                with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
                    data = compressed.read(16 * 1024 * 1024 + 1)
                if len(data) > 16 * 1024 * 1024:
                    raise ValueError('Decompressed response exceeds 16 MiB')
            except (ValueError, OSError, EOFError):
                self.close()
                raise
        return resp.status, data, ms, payload

    def call(self, path, body_obj, method="POST", what=""):
        """返回 (json_obj, ms)。429/5xx/网络错误按指数退避重试 retry_max 次。

        连续 3 次网络层失败且配置了 fallback_proxy 时，自动在「直连 ↔ 代理」之间切一次，
        再继续重试（应对 Clash 只开系统代理 / 只开 TUN 两种情况的差异）。
        """
        attempt = 0
        net_fails = 0
        while True:
            attempt += 1
            self.stats["req"] += 1
            try:
                status, data, ms, proof = self._once(path, body_obj, method)
            except (socket.timeout, ssl.SSLError, OSError, http.client.HTTPException) as e:
                status, data, ms, proof = 0, str(e).encode(), 0, None
            if status == 200:
                try:
                    return json.loads(data.decode("utf-8")), ms
                except Exception as e:
                    raise ApiError(200, f"响应不是合法 JSON: {e}", data[:300].decode("utf-8", "replace"))
            text = data.decode("utf-8", "replace")
            if status == 0:
                net_fails += 1
            if (status == 0 and net_fails >= 3 and self.fallback_proxy is not None
                    and self.fallback_proxy != self.proxy):
                self.proxy = self.fallback_proxy
                self.fallback_proxy = None
                self.close()
                self.stats["switch"] += 1
                if self.verbose:
                    print(f"    [切换] 连续网络失败 → 改用 {self.proxy or '直连'}")
            transient = status in (0, 408, 425, 429, 500, 502, 503, 504)
            if transient and (attempt <= min(12, max(0, self.retry_max))):
                delay = min(8.0, 0.6 * (2 ** min(12, attempt - 1))) * (0.7 + random.random() * 0.6)
                self.stats["retry"] += 1
                if self.verbose:
                    print(f"    [重试 {attempt}/{self.retry_max}] {what} HTTP {status} "
                          f"{text[:80]} → {delay:.1f}s 后重来")
                time.sleep(delay)
                continue
            self.stats["fail"] += 1
            raise ApiError(status, text[:300] or "空响应", text)

    def warmup(self, tries=3):
        """预热 TLS 连接（省掉首轮 3~10 s 的握手开销）。返回耗时 ms，失败 -1。"""
        for i in range(tries):
            t0 = time.time()
            try:
                self._connect().connect()
                return int((time.time() - t0) * 1000)
            except Exception:
                self.close()
                if i + 1 < tries:
                    time.sleep(1.0 + i)
        return -1

    def info(self):
        return {"device_uuid": self.keys.device_uuid,
                "jkt": mw_dpop.jkt(self.keys.key),
                "jwk": mw_dpop.jwk_public(self.keys.key),
                "proxy": self.proxy or "direct",
                "identity": self.keys.path}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
    ap.add_argument("--proxy", default="")
    ap.add_argument("--reset", action="store_true")
    a = ap.parse_args()
    c = Client(a.data_dir, proxy=a.proxy, verbose=True)
    if a.reset:
        c.keys.reset()
        print("identity 已重置")
    print(json.dumps(c.info(), ensure_ascii=False, indent=1))
    print("TLS warmup:", c.warmup(), "ms")
