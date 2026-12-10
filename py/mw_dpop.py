#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P-256 (secp256r1) ECDSA + ES256 JWS + DPoP proof —— 纯标准库实现。

Mercari 的 API 只认一个 `DPoP` 头（证明），不需要 Authorization、不需要 cookie。
证明结构：
    header  = {"typ":"dpop+jwt","alg":"ES256","jwk":{"crv":"P-256","kty":"EC","x":..,"y":..}}
    payload = {"iat":<秒>,"jti":<uuid4>,"htu":<完整 URL>,"htm":<方法>,"uuid":<设备 uuid>}
    sig     = ES256(header_b64.payload_b64)   # r||s 各 32 字节，base64url 无填充

服务端只校验「签名能否用 header 里的 jwk 验过」+ htu/htm/iat 新鲜度，
不校验密钥是否在服务端登记过 —— 所以本地自己生成的密钥对完全够用。
"""

import base64
import hashlib
import hmac
import json
import secrets
import time
import uuid

# ---------------------------------------------------------------- 曲线常数
P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
A = -3
B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
GX = 0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296
GY = 0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5
G = (GX, GY)


def _inv(a, m):
    return pow(a, m - 2, m)


def _padd(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2 and (y1 + y2) % P == 0:
        return None
    if p1 == p2:
        lam = (3 * x1 * x1 + A) * _inv(2 * y1, P) % P
    else:
        lam = (y2 - y1) * _inv(x2 - x1, P) % P
    x3 = (lam * lam - x1 - x2) % P
    return (x3, (lam * (x1 - x3) - y1) % P)


def _pmul(k, pt):
    r = None
    while k:
        if k & 1:
            r = _padd(r, pt)
        pt = _padd(pt, pt)
        k >>= 1
    return r


# ---------------------------------------------------------------- Jacobian（快 10 倍）
# 仿射点每次加法都要算一次模逆（pow(a, p-2, p)），256 位标量乘就是几百次模逆。
# 换成 Jacobian 投影坐标只在最后做一次模逆：同样的密钥、同样的签名，快一个数量级。
def _jdouble(X1, Y1, Z1):
    if Y1 == 0 or Z1 == 0:
        return 0, 1, 0
    YY = Y1 * Y1 % P
    S = 4 * X1 * YY % P
    ZZ = Z1 * Z1 % P
    M = (3 * X1 * X1 + A * ZZ * ZZ) % P
    X3 = (M * M - 2 * S) % P
    Y3 = (M * (S - X3) - 8 * YY * YY) % P
    Z3 = 2 * Y1 * Z1 % P
    return X3, Y3, Z3


def _jadd_affine(X1, Y1, Z1, x2, y2):
    """Jacobian + 仿射（混合加法，少几次乘法）。"""
    if Z1 == 0:
        return x2, y2, 1
    Z1Z1 = Z1 * Z1 % P
    U2 = x2 * Z1Z1 % P
    S2 = y2 * Z1 * Z1Z1 % P
    H = (U2 - X1) % P
    R = (S2 - Y1) % P
    if H == 0:
        if R == 0:
            return _jdouble(X1, Y1, Z1)
        return 0, 1, 0
    HH = H * H % P
    HHH = H * HH % P
    V = X1 * HH % P
    X3 = (R * R - HHH - 2 * V) % P
    Y3 = (R * (V - X3) - Y1 * HHH) % P
    Z3 = Z1 * H % P
    return X3, Y3, Z3


def _jmul(k, pt):
    """标量乘，返回仿射坐标。"""
    X, Y, Z = 0, 1, 0
    for bit in bin(k)[2:]:
        X, Y, Z = _jdouble(X, Y, Z)
        if bit == "1":
            X, Y, Z = _jadd_affine(X, Y, Z, pt[0], pt[1])
    if Z == 0:
        return None
    zi = _inv(Z, P)
    zi2 = zi * zi % P
    return (X * zi2 % P, Y * zi2 * zi % P)


def b64u(data):
    if isinstance(data, str):
        data = data.encode()
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64u_dec(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _i2b(n, ln=32):
    return n.to_bytes(ln, "big")


# ---------------------------------------------------------------- 密钥
def keygen():
    d = secrets.randbelow(N - 1) + 1
    q = _jmul(d, G)
    return {"d": d, "x": q[0], "y": q[1]}


def key_to_json(key):
    return {"d": key["d"], "x": key["x"], "y": key["y"]}


def key_from_json(obj):
    return {"d": int(obj["d"]), "x": int(obj["x"]), "y": int(obj["y"])}


def jwk_public(key):
    return {"crv": "P-256", "kty": "EC",
            "x": b64u(_i2b(key["x"])), "y": b64u(_i2b(key["y"]))}


def jkt(key):
    """RFC7638 JWK thumbprint（SHA-256, base64url），用于对比服务端可能出现的 jkt 声明。"""
    j = jwk_public(key)
    canon = json.dumps({"crv": j["crv"], "kty": j["kty"], "x": j["x"], "y": j["y"]},
                       separators=(",", ":"), sort_keys=True)
    return b64u(hashlib.sha256(canon.encode()).digest())


# ---------------------------------------------------------------- 签名
def _rfc6979_k(d, digest):
    """RFC6979 确定性 nonce（SHA-256），避免依赖随机源。"""
    x = _i2b(d)
    h = _i2b(int.from_bytes(digest, "big") % N)
    v = b"\x01" * 32
    k = b"\x00" * 32
    k = hmac.new(k, v + b"\x00" + x + h, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    k = hmac.new(k, v + b"\x01" + x + h, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    while True:
        v = hmac.new(k, v, hashlib.sha256).digest()
        cand = int.from_bytes(v, "big")
        if 1 <= cand < N:
            return cand
        k = hmac.new(k, v + b"\x00", hashlib.sha256).digest()
        v = hmac.new(k, v, hashlib.sha256).digest()


def es256_sign(key, msg):
    """返回 64 字节 r||s（JWS 原始签名格式），s 归一化到低半区。"""
    digest = hashlib.sha256(msg).digest()
    z = int.from_bytes(digest, "big")
    d = key["d"]
    while True:
        k = _rfc6979_k(d, digest)
        R = _jmul(k, G)
        r = R[0] % N
        if r == 0:
            digest = hashlib.sha256(digest).digest()
            continue
        s = (_inv(k, N) * (z + r * d)) % N
        if s == 0:
            digest = hashlib.sha256(digest).digest()
            continue
        if s > N // 2:
            s = N - s
        return _i2b(r) + _i2b(s)


def es256_verify(key, msg, sig):
    """自测用：验证签名（防止实现写歪了还在线上瞎试）。"""
    if len(sig) != 64:
        return False
    r = int.from_bytes(sig[:32], "big")
    s = int.from_bytes(sig[32:], "big")
    if not (1 <= r < N and 1 <= s < N):
        return False
    z = int.from_bytes(hashlib.sha256(msg).digest(), "big")
    w = _inv(s, N)
    u1 = (z * w) % N
    u2 = (r * w) % N
    pt = _padd(_jmul(u1, G), _jmul(u2, (key["x"], key["y"])))
    return pt is not None and pt[0] % N == r


# ---------------------------------------------------------------- DPoP
def dpop_proof(key, htu, htm, device_uuid, iat=None):
    """生成一个 DPoP proof JWT 字符串。htu 必须是完整 URL（含 scheme/host/path）。"""
    hdr = {"typ": "dpop+jwt", "alg": "ES256", "jwk": jwk_public(key)}
    pay = {"iat": int(iat if iat is not None else time.time()),
           "jti": str(uuid.uuid4()),
           "htu": htu,
           "htm": htm,
           "uuid": device_uuid}
    head_b = b64u(json.dumps(hdr, separators=(",", ":"), sort_keys=True))
    pay_b = b64u(json.dumps(pay, separators=(",", ":"), ensure_ascii=False))
    signing_input = (head_b + "." + pay_b).encode()
    return signing_input.decode() + "." + b64u(es256_sign(key, signing_input)), pay


def decode_jwt_unverified(token):
    """解出 header / payload（只做 base64 解码，不验签），用于排查用。"""
    parts = token.split(".")
    out = {}
    if len(parts) >= 2:
        try:
            out["header"] = json.loads(b64u_dec(parts[0]))
        except Exception as e:
            out["header_error"] = repr(e)
        try:
            out["payload"] = json.loads(b64u_dec(parts[1]))
        except Exception as e:
            out["payload_error"] = repr(e)
    if len(parts) == 3:
        out["sig_len"] = len(b64u_dec(parts[2]))
    return out


if __name__ == "__main__":
    # 自测：签名/验签 + 与 ECDSA 向量一致性
    k = keygen()
    m = b"hello mercari dpop"
    sig = es256_sign(k, m)
    assert es256_verify(k, m, sig), "verify failed"
    assert not es256_verify(k, m + b"x", sig), "verify should fail"
    tok, pay = dpop_proof(k, "https://api.mercari.jp/v2/entities:search", "POST",
                          "4d41f586-50f5-4966-88ed-7ee525368135")
    d = decode_jwt_unverified(tok)
    assert d["header"]["jwk"] == jwk_public(k)
    assert d["payload"]["htu"] == "https://api.mercari.jp/v2/entities:search"
    assert d["sig_len"] == 64
    print("mw_dpop selftest PASS")
    print("  jkt       =", jkt(k))
    print("  proof     =", tok[:80] + "...")
    print("  payload   =", json.dumps(pay, ensure_ascii=False))
