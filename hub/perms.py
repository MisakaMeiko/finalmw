#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""权限判定与在线调控：全项目唯一一处"能不能用"的判定。

为什么必须集中
--------------
    旧代码的期限判定散在两处：HTTP 入口 check_session 看 expire，
    抓取调度 plan()/charge() 只看 active 和配额 —— 于是"授权过期但没重新
    激活"的用户依然会被持续抓取。线上跑就是白烧请求。
    这里把判定收成一个纯函数 sub_state()，HTTP、Bot 命令、抓取调度全部调它。

三件事
------
    sub_state()        判定（active / expired / suspended / revoked / no_sub）
    guard()            请求级拦截：身份 → 账号 → 订阅，一步过不去就回一句话
    set_expire/renew…  调控：改一次库即刻生效，不需要重签、不需要用户重装

时间：库里是 UTC 秒；对外展示和 --at 参数按 +08:00 解释。
"""

import calendar
import time
from dataclasses import dataclass

TZ_OFFSET = 8 * 3600

BIND_PROMPT = (
    "你还没有绑定账号。\n"
    "请把管理员发给你的绑定码发给我，格式：\n"
    "/bind XXXX-XXXX-XXXX-XXXX"
)
EXPIRE_PROMPT = (
    "你的服务已到期，抓取与推送已停止。\n"
    "已订阅的 tag 会保留，续期后自动恢复。\n"
    "续期请联系管理员；查看到期时间发 /status。"
)
SUSPEND_PROMPT = "你的账号已被暂停，请联系管理员。"
REVOKED_PROMPT = "你的账号已被停用。"
DISABLED_PROMPT = "账号状态异常（已被管理员停用），请联系管理员。"


@dataclass
class Verdict:
    state: str                 # ok|unbound|no_sub|expired|suspended|revoked|user_disabled
    identity: dict = None
    user: dict = None
    sub: dict = None
    reply: str = None          # 非 None = 拦下，直接把这句话回给用户

    @property
    def allowed(self):
        return self.state == "ok"


# ---------------------------------------------------------------- 判定
def sub_state(sub, now=None):
    """纯函数：给定订阅记录，返回状态。不写库、不依赖外部。"""
    now = int(now if now is not None else time.time())
    if sub is None:
        return "no_sub"
    st = (sub.get("status") or "").strip()
    if st == "revoked":
        return "revoked"
    if st == "suspended":
        return "suspended"
    if st == "expired":
        return "expired"
    if st != "active":
        return "no_sub"
    if now >= int(sub.get("expire_at") or 0) + int(sub.get("grace_sec") or 0):
        return "expired"
    return "ok"


def guard(store, channel, uid, cmd="", now=None):
    """请求级唯一闸门。cmd 是给"未绑定/已到期"时决定放行哪些命令用的。

    放行白名单：unbound → bind/help；expired → status/help/bind/renew；
    其余情况按状态回一句固定话术。
    """
    cmd = (cmd or "").lstrip("/").lower()
    idn = store.identity(channel, uid)
    if idn is None:
        if cmd in ("bind", "help", "start"):
            return Verdict("unbound")
        return Verdict("unbound", reply=BIND_PROMPT)

    u = store.user(idn["user_id"])
    if u is None or u.get("status") != "active":
        return Verdict("user_disabled", identity=idn, user=u, reply=DISABLED_PROMPT)

    sub = store.sub(idn["user_id"])
    st = sub_state(sub, now)

    if st == "revoked":
        return Verdict(st, idn, u, sub, REVOKED_PROMPT)
    if st == "suspended":
        return Verdict(st, idn, u, sub, SUSPEND_PROMPT)
    if st in ("expired", "no_sub"):
        # 惰性落一次状态位，避免每条消息都写库；到期即视为停用
        if st == "expired" and sub and sub.get("status") != "expired":
            store.set_sub_status(sub["user_id"], "expired", "到期（惰性判定）")
            sub = store.sub(sub["user_id"])
        if cmd in ("status", "help", "bind", "renew"):
            return Verdict(st, idn, u, sub)
        return Verdict(st, idn, u, sub, EXPIRE_PROMPT)

    store.touch(idn["id"])
    return Verdict("ok", idn, u, sub)


def scrape_eligible(store, now=None):
    """抓取调度用：只返回"账号启用 + 订阅有效"的用户。补上旧 plan() 的漏洞。"""
    now = int(now if now is not None else time.time())
    out = []
    for u in store.list_users():
        if u.get("status") != "active":
            continue
        sub = store.sub(u["id"])
        if sub_state(sub, now) != "ok":
            continue
        out.append({"user": u, "sub": sub, "tags": store.tags(u["id"])})
    return out


# ---------------------------------------------------------------- 展示
def fmt_ts(ts, tz=TZ_OFFSET):
    if not ts:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(int(ts) + tz))


def parse_ts(text, tz=TZ_OFFSET):
    """'2026-12-31 23:59' 或 '2026-12-31' → UTC 秒（按 +08:00 解释）。

    必须用 calendar.timegm 而不是 time.mktime：mktime 会套用本机时区，
    服务器如果在 UTC 上跑，同一个参数会算出不同结果 —— 那是线上事故。
    """
    text = (text or "").strip()
    for pat in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            wall_as_utc = calendar.timegm(time.strptime(text, pat))
            return wall_as_utc - tz
        except ValueError:
            continue
    raise ValueError("时间格式应为 2026-12-31 或 '2026-12-31 23:59'（+08:00）")


def describe(sub_user, sub, now=None):
    now = int(now if now is not None else time.time())
    if sub is None:
        return f"{sub_user.get('name')}: 未授权"
    st = sub_state(sub, now)
    left = int(sub["expire_at"]) - now
    days = left // 86400
    tail = ""
    if st == "ok":
        tail = f"剩余 {days} 天" if days >= 1 else f"剩余 {left // 3600} 小时"
    iv = int(sub.get("scan_interval") or 0)
    speed = f"{iv} 秒" if iv else "自动"
    return (f"{sub_user.get('name')}: {st} · 到期 {fmt_ts(sub['expire_at'])}"
            f"（{tail or '已过期'}）· tag {sub['max_tags']} · 刷新 {speed}"
            f" · 额度 {fmt_quota(sub)}")


# ---------------------------------------------------------------- 检测频率
SCAN_MIN = 5          # 冷门词都靠这个下限保命：再快就是在拿站点安全线赌
SCAN_MAX = 86400


def parse_secs(text, default=0):
    """'30' / '30s' / '2m' / '1h' / 'auto' / '' → 秒（0 = 跟随分层默认）。"""
    t = str(text or "").strip().lower()
    if t in ("", "auto", "0", "-"):
        return int(default)
    mult = 1
    if t.endswith("s"):
        t = t[:-1]
    elif t.endswith("m"):
        t, mult = t[:-1], 60
    elif t.endswith("h"):
        t, mult = t[:-1], 3600
    try:
        v = int(round(float(t) * mult))
    except ValueError:
        raise ValueError(f"刷新频率写法不对: {text}（用 30 / 30s / 2m / 1h / auto）")
    if v and v < SCAN_MIN:
        raise ValueError(f"刷新频率不能低于 {SCAN_MIN} 秒（站点安全线 4 req/s）")
    if v > SCAN_MAX:
        raise ValueError(f"刷新频率不能超过 {SCAN_MAX} 秒")
    return v


def fmt_secs(v, default=None):
    v = int(v or 0)
    if not v:
        try:
            from sched import DEFAULT_SCAN as d
        except ImportError:
            d = 30
        return f"默认（{int(default or d)} 秒）"
    if v % 3600 == 0:
        return f"{v // 3600} 小时"
    if v % 60 == 0:
        return f"{v // 60} 分钟"
    return f"{v} 秒"


# ---------------------------------------------------------------- 调控
def _target(store, name):
    u = store.user_by_name(name)
    if u is None:
        raise KeyError(f"用户不存在: {name}")
    return u


def set_expire(store, name, at=None, reason="管理员设定到期时间"):
    """直接指定绝对到期时间 —— 缩短、延长都走这条。"""
    u = _target(store, name)
    ts = at if isinstance(at, int) else parse_ts(at)
    sub = store.sub(u["id"]) or {}
    return store.set_sub(u["id"], ts,
                         max_tags=sub.get("max_tags", 2),
                         req_total=sub.get("req_total"),
                         req_per_min=sub.get("req_per_min"),
                         grace_sec=sub.get("grace_sec", 0),
                         status="active", reason=reason)


def renew(store, name, days=30, reason="续期"):
    """在原到期时间上顺延；已过期则从现在算，不吃掉空档也不倒扣。"""
    u = _target(store, name)
    sub = store.sub(u["id"]) or {}
    now = int(time.time())
    base = max(now, int(sub.get("expire_at") or 0))
    return store.set_sub(u["id"], base + int(days) * 86400,
                         max_tags=sub.get("max_tags", 2),
                         req_total=sub.get("req_total"),
                         req_per_min=sub.get("req_per_min"),
                         grace_sec=sub.get("grace_sec", 0),
                         status="active", reason=f"{reason} +{days}d")


def grant(store, name, days=3, max_tags=1, req_total=None, req_per_min=None,
          scan_interval=0, reason="开通"):
    """从此刻起开通/重开一段服务。scan_interval=0 表示跟随分层默认。"""
    u = _target(store, name)
    return store.set_sub(u["id"], int(time.time()) + int(days) * 86400,
                         max_tags=max_tags, req_total=req_total,
                         req_per_min=req_per_min, grace_sec=0,
                         status="active", scan_interval=scan_interval,
                         reason=f"{reason} {days}d")


# ---------------------------------------------------------------- 请求额度
KEEP = "keep"          # set_quota 的"本次不改"哨兵


def parse_quota(text):
    """'5000' → 5000；'unlimited' / 'none' / 'off' / '0' / '' → None（不限）。"""
    t = str(text if text is not None else "").strip().lower()
    if t in ("", "unlimited", "no", "none", "off", "-", "0"):
        return None
    try:
        v = int(float(t))
    except ValueError:
        raise ValueError(f"额度写法不对：{text}（用 5000 / unlimited）")
    if v < 0:
        raise ValueError("额度不能是负数")
    return v


def fmt_quota(sub):
    """额度展示：两个字段都是 NULL 才是"不限"。"""
    if not sub:
        return "不限"
    total = sub.get("req_total")
    per_min = sub.get("req_per_min")
    if total is None and per_min is None:
        return "不限"
    t = "不限" if total is None else f"{int(total):,} 次"
    m = "不限" if per_min is None else f"{int(per_min)}/分"
    return f"总 {t} · {m}"


def set_quota(store, name, req_total=KEEP, req_per_min=KEEP, reset_used=False,
              reason="管理员调整请求额度"):
    """改「总请求额度 / 每分钟上限」，**不动期限、名额、检测频率**。

    req_total / req_per_min：
        KEEP（默认） = 保持原值
        None         = 设为不限（对应库里 NULL）
        整数         = 具体额度
    reset_used：顺手把已用次数（quota_usage）清零，等于"把额度重新灌满"。
    """
    u = _target(store, name)
    sub = store.sub(u["id"])
    if sub is None:
        raise KeyError(f"用户 {name} 还没有订阅记录，先用 add / grant 开通")
    total = sub.get("req_total") if req_total is KEEP else req_total
    per_min = sub.get("req_per_min") if req_per_min is KEEP else req_per_min
    if total is not None and int(total) < 0:
        raise ValueError("总额度不能是负数")
    if per_min is not None and int(per_min) < 1:
        raise ValueError("每分钟上限至少 1（不限请写 unlimited）")
    cur = store.set_sub(u["id"], sub["expire_at"],
                        max_tags=sub["max_tags"],
                        req_total=total,
                        req_per_min=per_min,
                        grace_sec=sub["grace_sec"],
                        status=sub["status"],
                        scan_interval=None,          # None = 不改频率
                        reason=reason)
    if reset_used:
        store.reset_quota_usage(u["id"])
    return cur


def set_max_tags(store, name, n, reason="管理员调整名额"):
    """改 tag 名额；缩容时把超出的词从列表尾部移除（和 perm_admin maxtags 一致）。

    返回 (新订阅行, 被移除的 tag 列表)。
    """
    u = _target(store, name)
    sub = store.sub(u["id"])
    if sub is None:
        raise KeyError(f"用户 {name} 还没有订阅记录，先用 add / grant 开通")
    n = max(0, int(n))
    dropped = store.tags(u["id"])[n:]
    cur = store.set_sub(u["id"], sub["expire_at"], max_tags=n,
                        req_total=sub["req_total"],
                        req_per_min=sub["req_per_min"],
                        grace_sec=sub["grace_sec"],
                        status=sub["status"],
                        scan_interval=None,
                        reason=reason)
    for t in dropped:
        store.remove_tag(u["id"], t)
    return cur, dropped


def set_scan_interval(store, name, secs, reason="管理员设定检测频率"):
    """只改检测频率，其它字段原样保留（含 status，不会把过期用户救活）。"""
    u = _target(store, name)
    sub = store.sub(u["id"])
    if sub is None:
        raise KeyError(f"用户 {name} 还没有订阅记录，先用 grant 开通")
    secs = int(secs)
    if secs and secs < SCAN_MIN:
        raise ValueError(f"刷新频率不能低于 {SCAN_MIN} 秒")
    return store.set_sub(u["id"], sub["expire_at"],
                         max_tags=sub["max_tags"],
                         req_total=sub["req_total"],
                         req_per_min=sub["req_per_min"],
                         grace_sec=sub["grace_sec"],
                         status=sub["status"],
                         scan_interval=secs,
                         reason=reason)


def suspend(store, name, reason="管理员暂停"):
    u = _target(store, name)
    return store.set_sub_status(u["id"], "suspended", reason)


def resume(store, name, reason="管理员恢复"):
    u = _target(store, name)
    sub = store.sub(u["id"])
    if sub is None:
        raise KeyError(f"用户 {name} 还没有订阅记录，先用 grant 开通")
    st = sub_state(sub)
    if st == "revoked":
        raise ValueError(f"{name} 已被停用（revoked），不可恢复；如需重开请用 grant")
    if st in ("expired", "no_sub"):
        raise ValueError(f"{name} 已过期，请用 renew 或 set_expire 一并续期")
    return store.set_sub_status(u["id"], "active", reason)


def revoke(store, name, reason="管理员停用"):
    u = _target(store, name)
    store.set_sub_status(u["id"], "revoked", reason)
    store.set_user_status(u["id"], "banned")
    return store.sub(u["id"])


def unbind(store, name, uid=None):
    """解绑微信身份（相当于旧版 reset_device）：换微信时用。"""
    u = _target(store, name)
    ids = [i for i in store.identities_of(u["id"]) if uid is None or i["uid"] == uid]
    with store._tx() as c:
        for i in ids:
            c.execute("DELETE FROM identities WHERE id=?", (i["id"],))
    return len(ids)
