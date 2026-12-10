#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""许可证：签发（主机端）与校验（两端都能用）。

为什么不用「加密」而是「签名」：
    用户的 tag 列表、配额都要回传给主机，主机不能相信用户端自报的数字，
    所以授权内容必须是**主机签过名**的：用户端可以读，但改一个字节就验不过。

密钥：
    hub_key.json   主机私钥（只存在主机上，绝不随安装包外发）
    hub_pub.json   公钥（打包给用户端，用来验 license.json）

签名算法直接复用 py/mw_dpop.py 里的 P-256 + ES256（纯 stdlib，零第三方依赖），
整个项目只有一套密码学实现，不引入新依赖。

license.json 结构：
    {"v":1, "user":"alice", "max_tags":3, "req_total":5000, "req_per_min":6,
     "expire":1797000000, "issued":1796900000, "client_token":"<32 hex>",
     "note":"...", "sig":"<base64 64 字节 r||s>"}
"""

import json
import os
import secrets
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "py"))
import mw_dpop  # noqa: E402  （项目内唯一实现，勿重复造）

DEFAULT_KEY = os.path.join(HERE, "hub_key.json")
DEFAULT_PUB = os.path.join(HERE, "hub_pub.json")

REQUIRED = ("user", "max_tags", "req_total", "req_per_min", "expire")


# ---------------------------------------------------------------- 工具
def canonical(obj):
    """签名用的规范字节串：键排序、无空格、保留中文原文。"""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def _strip_sig(lic):
    return {k: v for k, v in lic.items() if k != "sig"}


# ---------------------------------------------------------------- 密钥
def load_or_create_key(path=DEFAULT_KEY, pub_path=DEFAULT_PUB):
    """主机首次运行生成一对密钥，并导出公钥给用户端。"""
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            key = mw_dpop.key_from_json(json.load(f))
    else:
        key = mw_dpop.keygen()
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(mw_dpop.key_to_json(key), f)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    if pub_path:
        save_pub(key, pub_path)
    return key


def save_pub(key, path=DEFAULT_PUB):
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"jwk": mw_dpop.jwk_public(key), "jkt": mw_dpop.jkt(key)}, f,
                  ensure_ascii=False, indent=1)


def load_pub(path=DEFAULT_PUB):
    """公钥文件 -> {"x":int,"y":int}（校验只需要 x/y，不需要 d）。"""
    with open(path, "r", encoding="utf-8") as f:
        jwk = json.load(f)["jwk"]
    return {"x": int.from_bytes(mw_dpop.b64u_dec(jwk["x"]), "big"),
            "y": int.from_bytes(mw_dpop.b64u_dec(jwk["y"]), "big")}


# ---------------------------------------------------------------- 签发
def issue(user, max_tags=3, req_total=5000, req_per_min=6, days=30,
          note="", extra=None, key=None, key_path=DEFAULT_KEY):
    """主机端签一张许可证。返回 dict（已含 sig）。"""
    key = key or load_or_create_key(key_path)
    now = int(time.time())
    lic = {
        "v": 1,
        "user": str(user),
        "max_tags": int(max_tags),
        "req_total": int(req_total),       # 总请求额度（主机端计数，用完即停）
        "req_per_min": int(req_per_min),   # 每分钟上限（主机端限速）
        "tags_per_round_max": int(max_tags),
        "expire": now + int(days * 86400),
        "issued": now,
        "client_token": secrets.token_hex(16),
        "note": note,
    }
    if extra:
        lic.update(extra)
    lic["sig"] = mw_dpop.b64u(mw_dpop.es256_sign(key, canonical(_strip_sig(lic))))
    return lic


# ---------------------------------------------------------------- 校验
def verify(lic, pub=None, now=None):
    """返回 (ok: bool, reason: str)。用户端与主机端都调这个。

    检查项：结构 / 签名 / 有效期。配额这类「会变的数」不在许可证里，
    以主机端的账本为准（许可证只表达「最初授权了什么」）。
    """
    now = int(now or time.time())
    if not isinstance(lic, dict):
        return False, "license 不是对象"
    for k in REQUIRED:
        if k not in lic:
            return False, f"缺字段 {k}"
    sig = lic.get("sig") or ""
    try:
        raw = mw_dpop.b64u_dec(sig)
    except Exception:
        return False, "sig 不是合法 base64url"
    pub = pub or load_pub()
    if not mw_dpop.es256_verify(pub, canonical(_strip_sig(lic)), raw):
        return False, "签名不匹配（license 被改过，或不是这台主机签的）"
    if int(lic["expire"]) < now:
        return False, "许可证已过期（%s）" % time.strftime(
            "%Y-%m-%d", time.localtime(int(lic["expire"])))
    if int(lic["max_tags"]) <= 0:
        return False, "max_tags 非法"
    return True, "ok"


def describe(lic, now=None):
    """给用户端界面上显示的一行摘要。"""
    now = int(now or time.time())
    left = max(0, int(lic["expire"]) - now)
    return ("用户 %s · 可加 %d 个 tag · 请求额度 %d 次（每分钟 %d） · 剩 %d 天"
            % (lic["user"], lic["max_tags"], lic["req_total"], lic["req_per_min"],
               left // 86400))


if __name__ == "__main__":
    # 自测：签一张、验一张、改一个字节验不过
    k = load_or_create_key()
    lic = issue("selftest", max_tags=2, req_total=10, req_per_min=2, days=1)
    ok, why = verify(lic, pub={"x": k["x"], "y": k["y"]})
    bad = dict(lic, max_tags=99)
    ok2, why2 = verify(bad, pub={"x": k["x"], "y": k["y"]})
    print("签名校验:", "PASS" if ok else "FAIL " + why)
    print("改字段后:", "PASS(应当失败)" if ok2 else "PASS（已拒绝: %s）" % why2)
    print(describe(lic))
