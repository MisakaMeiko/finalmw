#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Bot 命令路由：用户在飞书里发什么，这里回什么。

普通命令（所有已绑定用户）
    /bind <码>        绑定身份（唯一对未绑定用户开放的命令）
    /status           查看到期时间、tag 名额、检测频率
    /list             看已订阅的 tag
    /add a,b          添加 tag（受 max_tags 限制）
    /del a            删除 tag
    /help             帮助

管理命令（只有 MW_ADMIN_USERS 里的人能用，默认 admin）
    /new license 用户名 [天数] [名额] [频率]   开通并生成绑定码
    /license 用户名 [天数] [名额] [频率]       同上（简写）
    /sql                                      用户总览：tag 数/名额、频率、到期、绑定
    /set tags 用户名 N                         改 tag 名额（缩容会移除多余的词）
    /set interval 用户名 10s|auto               改检测频率（立即生效）
    /set expire 用户名 30d | 2026-12-31 23:59   改到期时间
    /set quota 用户名 50000|unlimited [每分钟]  改请求额度
    /tag add 用户名 关键词[,关键词]             替用户加词
    /tag del 用户名 关键词                      替用户删词
    /add user 用户名 关键词                     /tag add 的别名
    /send user 用户名 消息内容                  直接给他发一条私聊文本

安全约定
--------
* 管理员身份**只认数据库里的用户名字**（identities → users.name），不认命令里的自称；
* 非管理员发管理命令 → 一律回落到普通 /help，不暴露这些命令存在；
* 管理命令在 guard() 之前处理，所以管理员自己的订阅过期了也能用。
"""

import os
import time

from tag_rules import split_tags

try:                                    # 作为包导入
    from . import perms
    from .perms import fmt_ts, guard
except ImportError:                     # hub_server.py 把 hub/ 加进 sys.path 后直接导入
    import perms                        # noqa: F401
    from perms import fmt_ts, guard

TAG_MAX_LEN = 40

# 谁能用管理命令：逗号分隔的用户名（数据库 users.name），默认只有 admin
ADMIN_USERS = tuple(x.strip() for x in os.environ.get("MW_ADMIN_USERS", "admin").split(",")
                    if x.strip())

# 检测频率是主机侧权限（subscriptions.scan_interval），用户端没有任何改法。
# 这几个命令名统一回一句固定话术，避免"看起来能调"的错觉。
FREQ_CMDS = ("interval", "freq", "frequency", "fast", "speed", "rate",
             "scan", "turbo", "delay")

FREQ_DENY = (
    "检测频率由主机统一设定，用户端不能修改。\n"
    "需要更快或更慢请直接联系管理员，管理员改完后立即生效（无需重新绑定）。"
)

HELP = (
    "可用命令：\n"
    "/bind <绑定码>  绑定账号（首次使用）\n"
    "/status         查看到期时间与名额\n"
    "/list           查看已订阅的 tag\n"
    "/add a,b        添加 tag\n"
    "/del a          删除 tag\n"
    "/help           本帮助"
)

ADMIN_HELP = (
    "管理命令（仅管理员）：\n"
    "/new license 用户名 [天数] [名额] [频率]   开通 + 生成绑定码\n"
    "        例：/new license 李四 30 3 10s\n"
    "/sql                          用户总览（tag 数/频率/到期/额度）\n"
    "/set tags 用户名 N             改 tag 名额\n"
    "/set interval 用户名 10s|auto   改检测频率\n"
    "/set expire 用户名 30d         改到期（也可写 2026-12-31 23:59）\n"
    "/set quota 用户名 50000        改总额度（unlimited = 不限）\n"
    "/tag add 用户名 关键词[,关键词]  替用户加词\n"
    "/tag del 用户名 关键词          替用户删词\n"
    "/add user 用户名 关键词        = /tag add\n"
    "/send user 用户名 消息内容      直接给他发一条私聊消息"
)


# ---------------------------------------------------------------- 身份判定
def _self_user(store, inbound):
    """按 (channel, uid) 找到绑定用户；未绑定返回 None。"""
    try:
        idn = store.identity(inbound.channel, inbound.uid)
    except Exception:
        return None
    if not idn:
        return None
    return store.user(idn["user_id"])


def is_admin(store, inbound):
    u = _self_user(store, inbound)
    return bool(u) and str(u.get("name")) in ADMIN_USERS


def _split_tags(arg):
    return split_tags(arg)


def _admin_call(fn, *args):
    """管理命令统一兜底：把异常翻成一句人话，别让网关 500。"""
    try:
        return fn(*args)
    except KeyError as e:
        return f"失败：{e.args[0] if e.args else e}"
    except ValueError as e:
        return f"参数不对：{e}"
    except Exception as e:                       # 兜底，绝不把栈丢给用户
        return f"执行失败：{type(e).__name__}: {e}"


# ---------------------------------------------------------------- 管理命令实现
def _quota_short(sub):
    total = sub.get("req_total")
    per_min = sub.get("req_per_min")
    if total is None and per_min is None:
        return "不限"
    return "%s/%s" % ("-" if total is None else int(total),
                      "-" if per_min is None else int(per_min))


def _left_text(expire_at):
    left = int(expire_at or 0) - int(time.time())
    if left <= 0:
        return "已过期"
    if left >= 86400:
        return "剩%d天" % (left // 86400)
    return "剩%d小时" % max(1, left // 3600)


def admin_overview(store):
    """/sql：用户总览。列：名字｜tag/名额｜频率｜到期｜绑定｜额度(总/分)。"""
    users = store.list_users()
    if not users:
        return "库里还没有用户。用 /new license 用户名 开通。"
    lines = ["用户总览 · %d 人" % len(users),
             "名字｜tag/名额｜频率｜到期｜绑定｜额度"]
    for u in users:
        sub = store.sub(u["id"]) or {}
        tags = store.tags(u["id"])
        try:
            bound = "已绑" if store.identities_of(u["id"]) else "未绑"
        except Exception:
            bound = "?"
        lines.append("%s｜%d/%s｜%s｜%s｜%s｜%s" % (
            u["name"], len(tags), sub.get("max_tags", 0),
            perms.fmt_secs(sub.get("scan_interval")),
            _left_text(sub.get("expire_at")), bound, _quota_short(sub)))
    return "\n".join(lines)


def _parse_new_args(args):
    """[天数] [名额] [频率] —— 数字按顺序，带 d 的算天数，带 s/m/h 的算频率。"""
    days, tags, interval = 30, 3, ""
    nums = []
    for a in args:
        low = str(a).strip().lower()
        if not low:
            continue
        if low in ("auto",):
            interval = low
        elif low[-1:] in ("s", "m", "h") and low[:-1].replace(".", "").isdigit():
            interval = low
        elif low[-1:] == "d" and low[:-1].isdigit():
            days = int(low[:-1])
        elif low.isdigit():
            nums.append(int(low))
    if nums:
        days = nums[0]
    if len(nums) > 1:
        tags = nums[1]
    return days, tags, interval


def admin_new_license(store, args):
    """/new license 用户名 [天数] [名额] [频率]"""
    if not args:
        return ("用法：/new license 用户名 [天数] [名额] [频率]\n"
                "例：/new license 李四 30 3 10s")
    name = str(args[0]).strip()
    if not name or len(name) > 40:
        return "用户名不合法（1~40 字）"
    days, tags, interval = _parse_new_args(args[1:])
    days = max(1, min(3650, int(days)))
    tags = max(1, min(100, int(tags)))

    u = store.user_by_name(name)
    created = u is None
    if created:
        uid = store.create_user(name, note="bot /new license")
    else:
        uid = u["id"]

    sub = perms.grant(store, name, days=days, max_tags=tags,
                      scan_interval=perms.parse_secs(interval) if interval else 0,
                      reason="bot 管理员开通")
    code, exp = store.issue_code(uid, ttl_sec=72 * 3600)
    return ("%s：%s\n"
            "到期：%s（%d 天）\n"
            "tag 名额：%d｜频率：%s\n"
            "绑定码：%s\n"
            "码有效期至 %s（一次性）\n"
            "发给对方，让他在飞书私聊我发：/bind %s") % (
        "已新建并开通" if created else "已重新开通（期限从今天起算）", name,
        fmt_ts(sub["expire_at"]), days,
        tags, perms.fmt_secs(sub.get("scan_interval")),
        code, fmt_ts(exp), code)


def admin_set(store, args):
    """/set tags|interval|expire|quota 用户名 ..."""
    if len(args) < 3:
        return ("用法：\n"
                "/set tags 用户名 5\n"
                "/set interval 用户名 10s|auto\n"
                "/set expire 用户名 30d 或 2026-12-31 23:59\n"
                "/set quota 用户名 50000|unlimited [每分钟]")
    kind = args[0].lower()
    name = args[1]
    rest = args[2:]

    if kind in ("tags", "tag", "maxtags"):
        if not rest[0].isdigit():
            return "名额要写数字，例：/set tags 李四 5"
        n = int(rest[0])
        sub, dropped = perms.set_max_tags(store, name, n, reason="bot 管理员改名额")
        msg = "%s：tag 名额 → %d（现有 %d 个）" % (name, n, len(store.tags(sub["user_id"])))
        if dropped:
            msg += "\n因缩容移除：%s" % " | ".join(dropped)
        return msg

    if kind in ("interval", "freq", "frequency", "scan"):
        secs = perms.parse_secs(rest[0])
        sub = perms.set_scan_interval(store, name, secs, reason="bot 管理员改频率")
        return "%s：检测频率 → %s（立即生效）" % (name, perms.fmt_secs(sub.get("scan_interval")))

    if kind in ("expire", "expiry", "until"):
        raw = " ".join(rest).strip()
        now = int(time.time())
        low = raw.lower()
        if low[-1:] in ("d", "h") and low[:-1].isdigit():
            secs = int(low[:-1]) * (86400 if low[-1] == "d" else 3600)
            at = now + secs
        else:
            at = perms.parse_ts(raw)          # 支持 "2026-12-31 23:59"
        sub = perms.set_expire(store, name, at, reason="bot 管理员改到期")
        return "%s：到期 → %s（%s）" % (name, fmt_ts(sub["expire_at"]),
                                      _left_text(sub["expire_at"]))

    if kind in ("quota", "req"):
        total = perms.parse_quota(rest[0])
        per_min = perms.KEEP
        if len(rest) > 1:
            per_min = perms.parse_quota(rest[1])
        sub = perms.set_quota(store, name, req_total=total, req_per_min=per_min,
                              reason="bot 管理员改额度")
        return "%s：额度 → %s" % (name, perms.fmt_quota(sub))

    return "不认识的设置项：%s（可用 tags / interval / expire / quota）" % kind


def admin_tag(store, args):
    """/tag add|del 用户名 关键词[,关键词]"""
    if len(args) < 3:
        return ("用法：\n/tag add 李四 关键词1,关键词2\n/tag del 李四 关键词\n"
                "（也可以写 /add user 李四 关键词）")
    action = args[0].lower()
    name = args[1]
    words = _split_tags(" ".join(args[2:]))
    if not words:
        return "要给出关键词，例：/tag add 李四 ポケモンカード"

    u = store.user_by_name(name)
    if u is None:
        return "用户不存在：%s（先用 /new license %s 开通）" % (name, name)
    uid = u["id"]
    sub = store.sub(uid) or {}

    if action in ("add", "a"):
        banned = set(store.tags(uid, "banned"))
        hit = [t for t in words if t in banned]
        words = [t for t in words if t not in banned]
        too_long = [t for t in words if len(t) > TAG_MAX_LEN]
        words = [t for t in words if len(t) <= TAG_MAX_LEN]
        if not words:
            msg = "没有可加的词。"
            if hit:
                msg += "\n管理员禁用的词：%s" % " | ".join(hit)
            if too_long:
                msg += "\n太长（>%d 字）：%s" % (TAG_MAX_LEN, " | ".join(too_long))
            return msg
        have = store.tags(uid)
        limit = int(sub.get("max_tags") or 0)
        merged = list(dict.fromkeys(have + words))
        if limit and len(merged) > limit:
            return ("%s 的名额是 %d 个，现有 %d 个，再加 %d 个会超额。\n"
                    "先 /set tags %s %d 扩容，或 /del 掉不用的。") % (
                name, limit, len(have), len(words), name, len(merged))
        for t in words:
            store.add_tag(uid, t)
        left = store.tags(uid)
        msg = "%s：已添加 %d 个，现有 %d/%s" % (name, len(words), len(left), limit or "不限")
        if hit:
            msg += "\n已跳过禁用词：%s" % " | ".join(hit)
        return msg

    if action in ("del", "rm", "remove", "d"):
        n = sum(store.remove_tag(uid, t) for t in words)
        left = store.tags(uid)
        return "%s：已删除 %d 个，剩余 %d/%s" % (name, n, len(left), sub.get("max_tags") or "不限")

    return "用法：/tag add 用户名 关键词 或 /tag del 用户名 关键词"


def admin_send(store, args):
    """/send user 用户名 消息内容 —— 直接给某个用户发一条私聊文本。"""
    if len(args) < 3:
        return ("用法：/send user 用户名 消息内容\n"
                "例：/send user 李四 你的订阅后天到期，记得续费")
    if args[0].lower() not in ("user", "u", "给"):
        return "用法：/send user 用户名 消息内容"
    name = args[1]
    text = " ".join(args[2:]).strip()
    if not text:
        return "消息不能为空"
    u = store.user_by_name(name)
    if u is None:
        return "用户不存在：%s（先用 /new license %s 开通）" % (name, name)
    push = getattr(store, "push_text", None)
    if push is None:
        return "当前库不支持直发消息（需要 ReliableStore）"
    push(u["id"], text)
    return ("已排队发给 %s，适配器下一轮（≤5 秒）发送。\n"
            "内容：%s" % (name, text if len(text) <= 60 else text[:60] + "…"))


# ---------------------------------------------------------------- 主路由
def dispatch(store, inbound):
    """返回要回给用户的文本。空字符串 = 不回（重复消息等）。"""
    cmd = inbound.cmd
    arg = inbound.args

    # 频率相关命令：一律拒绝（不查库、不看权限，直接回固定话术）
    if cmd in FREQ_CMDS:
        return FREQ_DENY

    # 绑定：唯一允许未绑定身份调用的写操作
    if cmd == "bind":
        if not arg:
            return "用法：/bind XXXX-XXXX-XXXX-XXXX"
        ok, msg, info = store.redeem_code(arg, inbound.channel, inbound.uid, inbound.union_id)
        if not ok:
            return f"绑定失败：{msg}"
        sub = store.sub(info["user_id"])
        u = store.user(info["user_id"])
        return (f"绑定成功，欢迎 {u['name']}。\n"
                f"服务到期：{fmt_ts(sub['expire_at'] if sub else None)}\n"
                f"tag 名额：{sub['max_tags'] if sub else 0}\n"
                f"发 /help 看命令。")

    admin = is_admin(store, inbound)

    if cmd in ("help", "", "start") and not arg:
        if admin:                                    # 管理员的帮助多一段
            return HELP + "\n\n" + ADMIN_HELP
        v = guard(store, inbound.channel, inbound.uid, "help")
        if v.reply:
            return v.reply
        return HELP

    # ---- 管理命令：在 guard 之前，管理员订阅过期也能用
    if admin:
        parts = arg.split()
        if cmd == "sql":
            return _admin_call(admin_overview, store)
        if cmd == "license":
            return _admin_call(admin_new_license, store, parts)
        if cmd == "new":
            if parts and parts[0].lower() in ("license", "lic", "code"):
                return _admin_call(admin_new_license, store, parts[1:])
            return "用法：/new license 用户名 [天数] [名额] [频率]"
        if cmd == "set":
            return _admin_call(admin_set, store, parts)
        if cmd == "send":
            return _admin_call(admin_send, store, parts)
        if cmd == "tag":
            return _admin_call(admin_tag, store, parts)
        if cmd in ("add", "sub") and parts[:1] and parts[0].lower() == "user":
            return _admin_call(admin_tag, store, ["add"] + parts[1:])
    elif cmd in ("add", "sub") and arg.lower().startswith("user "):
        # 非管理员写 /add user … 会造出一个奇怪的 tag，直接纠正
        return "用法：/add 关键词1,关键词2"

    v = guard(store, inbound.channel, inbound.uid, cmd)
    if v.reply:
        return v.reply
    # 到这里说明 guard 放行了这条命令（到期用户只放行只读/续期命令）
    uid = v.user["id"]
    sub = v.sub or {}

    if cmd in ("status", "me"):
        now_ts = sub.get("expire_at")
        left = int(now_ts or 0) - int(time.time())
        days = left // 86400
        tags = store.tags(uid)
        return (f"账号 {v.user['name']}\n"
                f"到期：{fmt_ts(now_ts)}（{'剩 %d 天' % days if days >= 1 else '不足 1 天'}）\n"
                f"tag：{len(tags)}/{sub.get('max_tags')}\n"
                f"检测频率：{perms.fmt_secs(sub.get('scan_interval'))}\n"
                f"已订阅：{' | '.join(tags) or '（空）'}")

    if cmd == "list":
        tags = store.tags(uid)
        return f"已订阅 {len(tags)}/{sub.get('max_tags')}：\n" + (
            "\n".join("· " + t for t in tags) or "（空）")

    if cmd in ("add", "sub"):
        if not v.allowed:
            return perms.EXPIRE_PROMPT
        want = _split_tags(arg)
        if not want:
            return "用法：/add 关键词1,关键词2"
        bad = [t for t in want if len(t) > TAG_MAX_LEN]
        if bad:
            return f"这些 tag 太长（最多 {TAG_MAX_LEN} 字）：{' | '.join(bad)}"
        banned = set(store.tags(uid, "banned"))
        hit = [t for t in want if t in banned]
        want = [t for t in want if t not in banned]
        have = store.tags(uid)
        merged = list(dict.fromkeys(have + want))
        limit = int(sub.get("max_tags") or 0)
        if len(merged) > limit:
            return (f"tag 名额是 {limit} 个，当前 {len(have)} 个，"
                    f"这次加 {len(want)} 个会超额。\n要换 tag 先 /del 掉不用的。")
        if hasattr(store, "mutate_tags"):
            merged = store.mutate_tags(inbound.channel, inbound.uid, want)
        else:
            for t in want:
                store.add_tag(uid, t)
        msg = f"已添加 {len(want)} 个 tag。当前 {len(merged)}/{limit}：\n" + "\n".join(
            "· " + t for t in merged)
        if hit:
            msg += f"\n（管理员禁用的词已忽略：{' | '.join(hit)}）"
        return msg

    if cmd in ("del", "rm", "remove"):
        if not v.allowed:
            return perms.EXPIRE_PROMPT
        want = _split_tags(arg)
        if not want:
            return "用法：/del 关键词"
        before = store.tags(uid)
        if hasattr(store, "mutate_tags"):
            left = store.mutate_tags(inbound.channel, inbound.uid, want, remove=True)
            n = len(before) - len(left)
        else:
            n = sum(store.remove_tag(uid, t) for t in want)
            left = store.tags(uid)
        return f"已删除 {n} 个。当前 {len(left)}/{sub.get('max_tags')}：\n" + (
            "\n".join("· " + t for t in left) or "（空）")

    if cmd == "renew":
        return ("续期请联系管理员，由管理员在线调整到期时间，改完立即生效。\n"
                f"当前到期：{fmt_ts(sub.get('expire_at'))}")

    return HELP


def status_line(store, user_id, now=None):
    """给管理端用的一行摘要。"""
    u = store.user(user_id)
    return perms.describe(u, store.sub(user_id), now)
