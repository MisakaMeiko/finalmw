#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主机端权限管理 CLI（微信 Bot 版）：发绑定码、调控期限、停用、审计。

所有操作只改 SQLite 一张表，**对已运行的服务即时生效**，不需要重签授权、
不需要重新打包、不需要用户重装或重新登录。

用法
----
    python perm_admin.py list
    python perm_admin.py add alice --days 30 --max-tags 3
    python perm_admin.py code alice --ttl 72h          # 打印一次性绑定码
    python perm_admin.py codes [--user alice]
    python perm_admin.py renew alice --days 30
    python perm_admin.py renew alice --hours 12
    python perm_admin.py expire alice --at "2026-12-31 23:59"
    python perm_admin.py suspend alice
    python perm_admin.py resume alice
    python perm_admin.py revoke alice
    python perm_admin.py unbind alice                  # 换微信号
    python perm_admin.py audit alice

时间一律按 +08:00 解释；库里存 UTC。
"""

import argparse
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import perms                             # noqa: E402
from db import Store                     # noqa: E402

def default_db():
    """按优先级找权限库：环境变量 PERM_DB → feishu.env 里的 PERM_DB → 本包默认库。

    之所以要这样：部署时库在 normalsql/normalsql.db，而早期默认值写的是
    hub_data/perms.db —— 两个路径会让人在"列表里看不到刚发的码"上浪费半小时。
    """
    v = (os.environ.get("PERM_DB") or "").strip()
    if v:
        return v if os.path.isabs(v) else os.path.join(HERE, v)
    envf = os.path.join(HERE, "feishu.env")
    if os.path.exists(envf):
        try:
            with open(envf, "r", encoding="utf-8") as f:
                for line in f:
                    if line.strip().startswith("PERM_DB="):
                        p = line.split("=", 1)[1].strip()
                        return p if os.path.isabs(p) else os.path.join(HERE, p)
        except OSError:
            pass
    for cand in ("normalsql/normalsql.db", "hub_data/perms.db"):
        if os.path.exists(os.path.join(HERE, cand)):
            return os.path.join(HERE, cand)
    return os.path.join(HERE, "hub_data/perms.db")


DEFAULT_DB = default_db()


def _store(a):
    return Store(a.db)


def _ttl(text, default_hours=72):
    t = (text or "").strip().lower()
    if not t:
        return default_hours * 3600
    try:
        if t.endswith("h"):
            return int(float(t[:-1]) * 3600)
        if t.endswith("d"):
            return int(float(t[:-1]) * 86400)
        return int(float(t) * 3600)
    except ValueError:
        raise SystemExit(f"TTL 格式不对: {text}（用 72h / 3d / 12）")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Mercari Hub 权限管理（飞书 Bot 版）")
    ap.add_argument("--db", default=DEFAULT_DB)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list", help="列出所有用户与期限")
    p = sub.add_parser("add", help="建用户并开通一段服务")
    p.add_argument("user")
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--max-tags", type=int, default=1)
    p.add_argument("--req-total", type=int, default=None)
    p.add_argument("--req-per-min", type=int, default=None)
    p.add_argument("--interval", default="",
                   help="检测频率：30s / 2m / auto（默认 auto）")

    p = sub.add_parser("code", help="签发一次性绑定码")
    p.add_argument("user")
    p.add_argument("--ttl", default="72h")
    p.add_argument("--interval", default="",
                   help="顺带设定检测频率：30s / 2m / auto（不改则不填）")

    p = sub.add_parser("interval", help="只改检测频率（不动期限和名额）")
    p.add_argument("user")
    p.add_argument("--secs", required=True, help="15s / 2m / 1h / auto")
    p.add_argument("--reason", default="管理员设定检测频率")

    p = sub.add_parser("maxtags", help="改 tag 名额（缩容会截断多余的词）")
    p.add_argument("user")
    p.add_argument("--n", type=int, required=True)
    p.add_argument("--reason", default="管理员调整名额")

    p = sub.add_parser("quota", help="改请求额度：总次数 / 每分钟上限（不动期限和名额）")
    p.add_argument("user")
    p.add_argument("--total", default=None,
                   help="总次数，如 50000；unlimited = 不限（默认不改）")
    p.add_argument("--per-min", dest="per_min", default=None,
                   help="每分钟上限，如 120；unlimited = 不限（默认不改）")
    p.add_argument("--reset", action="store_true", help="把已用次数清零（额度重新灌满）")
    p.add_argument("--reason", default="管理员调整请求额度")

    p = sub.add_parser("tags", help="列出某用户的 tag")
    p.add_argument("user")

    p = sub.add_parser("tag-add", help="替用户加 tag（占名额）")
    p.add_argument("user")
    p.add_argument("words", nargs="+")

    p = sub.add_parser("tag-del", help="替用户删 tag")
    p.add_argument("user")
    p.add_argument("words", nargs="+")

    p = sub.add_parser("tag-clear", help="清空某用户全部 tag")
    p.add_argument("user")

    p = sub.add_parser("rename", help="改用户名（id 和身份不变）")
    p.add_argument("old")
    p.add_argument("new")

    p = sub.add_parser("delete", help="彻底删除用户（级联删身份/订阅/tag/码/队列）")
    p.add_argument("user")
    p.add_argument("--yes", action="store_true", help="确认删除，不加则只预览")

    p = sub.add_parser("codes", help="列出绑定码")
    p.add_argument("--user", default=None)

    p = sub.add_parser("revoke-code", help="按后四位撤销绑定码")
    p.add_argument("hint")

    p = sub.add_parser("renew", help="顺延期限（已过期则从此刻起算）")
    p.add_argument("user")
    p.add_argument("--days", type=int, default=None)
    p.add_argument("--hours", type=int, default=None)
    p.add_argument("--reason", default="续期")

    p = sub.add_parser("expire", help="直接指定到期时间（可缩短）")
    p.add_argument("user")
    p.add_argument("--at", required=True, help='如 "2026-12-31 23:59"（+08:00）')
    p.add_argument("--reason", default="管理员设定到期时间")

    for name, help_txt in (("suspend", "暂停"), ("resume", "恢复"), ("revoke", "停用")):
        p = sub.add_parser(name, help=help_txt)
        p.add_argument("user")

    p = sub.add_parser("unbind", help="解绑微信身份（换号）")
    p.add_argument("user")
    p.add_argument("--uid", default=None)

    p = sub.add_parser("audit", help="查看权限变更审计")
    p.add_argument("user")
    p.add_argument("--limit", type=int, default=30)

    a = ap.parse_args(argv)
    st = _store(a)

    try:
        if a.cmd == "list":
            users = st.list_users()
            if not users:
                print("（还没有用户，用 add 建一个）")
                return 0
            for u in users:
                sub_row = st.sub(u["id"])
                print("  " + perms.describe(u, sub_row))
                ids = st.identities_of(u["id"])
                print("      渠道身份: " + (" | ".join(f"{i['channel']}:{i['uid'][:10]}…"
                                                    for i in ids) or "（未绑定）"))
                tags = st.tags(u["id"])
                print("      tags: " + (" | ".join(tags) or "（空）"))
            return 0

        if a.cmd == "add":
            u = st.user_by_name(a.user)
            if u is None:
                uid = st.create_user(a.user)
                print(f"已创建用户 {a.user} (id={uid})")
            sub_row = perms.grant(st, a.user, days=a.days, max_tags=a.max_tags,
                                  req_total=a.req_total, req_per_min=a.req_per_min,
                                  scan_interval=perms.parse_secs(a.interval)
                                  if a.interval else 0,
                                  reason="管理员开通")
            print(perms.describe(st.user_by_name(a.user), sub_row))
            return 0

        if a.cmd == "code":
            u = st.user_by_name(a.user)
            if u is None:
                print(f"用户不存在: {a.user}（先 add）")
                return 2
            if a.interval:
                sub_row = perms.set_scan_interval(st, a.user,
                                                  perms.parse_secs(a.interval))
                print(f"检测频率已设：{perms.fmt_secs(sub_row.get('scan_interval'))}")
            code, exp = st.issue_code(u["id"], ttl_sec=_ttl(a.ttl))
            print(f"用户: {a.user}")
            print(f"绑定码: {code}")
            print(f"有效期至: {perms.fmt_ts(exp)}（一次性，绑定后作废）")
            print("把这个码发给用户，让他在飞书里发： /bind " + code)
            return 0

        if a.cmd == "interval":
            secs = perms.parse_secs(a.secs)
            sub_row = perms.set_scan_interval(st, a.user, secs, reason=a.reason)
            print(perms.describe(st.user_by_name(a.user), sub_row))
            if not secs:
                print("  已恢复默认档（未单独设定的人都是 30 秒）")
            return 0

        if a.cmd == "quota":
            if a.total is None and a.per_min is None and not a.reset:
                print("没给 --total / --per-min / --reset，什么也没改")
                print("例：python perm_admin.py quota 张三 --total 50000 --per-min 120")
                print("     python perm_admin.py quota 张三 --total unlimited --reset")
                return 2
            total = perms.KEEP if a.total is None else perms.parse_quota(a.total)
            per_min = perms.KEEP if a.per_min is None else perms.parse_quota(a.per_min)
            sub_row = perms.set_quota(st, a.user, req_total=total, req_per_min=per_min,
                                      reset_used=a.reset, reason=a.reason)
            print(perms.describe(st.user_by_name(a.user), sub_row))
            print(f"  额度：{perms.fmt_quota(sub_row)}"
                  + ("（已用次数已清零）" if a.reset else ""))
            if total is None and per_min is None:
                print("  注意：总次数与每分钟都设为「不限」，这个用户不会因额度被停抓")
            return 0

        if a.cmd == "codes":
            uid = None
            if a.user:
                u = st.user_by_name(a.user)
                if u is None:
                    print(f"用户不存在: {a.user}")
                    return 2
                uid = u["id"]
            rows = st.list_codes(uid)
            if not rows:
                print("（没有绑定码）")
                return 0
            for r in rows:
                state = ("已用 " + perms.fmt_ts(r["used_at"])) if r["used_at"] else (
                    "已撤销" if r["revoked_at"] else (
                        "已过期" if r["expire_at"] <= int(time.time()) else "可用"))
                print(f"  {r['name']:<10} …{r['code_hint']}  {state:<18} "
                      f"签发 {perms.fmt_ts(r['created_at'])}  到期 {perms.fmt_ts(r['expire_at'])}")
            return 0

        if a.cmd == "revoke-code":
            n = st.revoke_code(a.hint)
            print(f"撤销 {n} 条" if n else "没找到可撤销的码")
            return 0

        if a.cmd == "renew":
            if a.days is None and a.hours is None:
                print("至少给 --days 或 --hours")
                return 2
            u = st.user_by_name(a.user)
            if u is None:
                print(f"用户不存在: {a.user}（先 add）")
                return 2
            cur = st.sub(u["id"]) or {}
            base = max(int(time.time()), int(cur.get("expire_at") or 0))
            delta = int((a.days or 0) * 86400 + (a.hours or 0) * 3600)
            sub_row = st.set_sub(u["id"], base + delta,
                                 max_tags=cur.get("max_tags", 2),
                                 req_total=cur.get("req_total"),
                                 req_per_min=cur.get("req_per_min"),
                                 grace_sec=cur.get("grace_sec", 0),
                                 status="active",
                                 reason=f"{a.reason} +{delta}s")
            print(perms.describe(u, sub_row))
            return 0

        if a.cmd == "expire":
            sub_row = perms.set_expire(st, a.user, a.at, reason=a.reason)
            print(perms.describe(st.user_by_name(a.user), sub_row))
            return 0

        if a.cmd == "suspend":
            print(perms.describe(st.user_by_name(a.user), perms.suspend(st, a.user)))
            return 0

        if a.cmd == "resume":
            print(perms.describe(st.user_by_name(a.user), perms.resume(st, a.user)))
            return 0

        if a.cmd == "revoke":
            print(perms.describe(st.user_by_name(a.user), perms.revoke(st, a.user)))
            return 0

        if a.cmd == "unbind":
            n = perms.unbind(st, a.user, a.uid)
            print(f"解绑 {n} 个微信身份；用户下次发 /bind 用新码即可换号")
            return 0

        if a.cmd == "tags":
            u = st.user_by_name(a.user)
            if u is None:
                print(f"用户不存在: {a.user}")
                return 2
            rows = st.tags(u["id"])
            sub_row = st.sub(u["id"]) or {}
            print(f"{a.user}: {len(rows)}/{sub_row.get('max_tags')} 个 tag")
            for t in rows:
                print("  ·", t)
            banned = st.tags(u["id"], "banned")
            if banned:
                print("  禁词:", " | ".join(banned))
            return 0

        if a.cmd == "tag-add":
            u = st.user_by_name(a.user)
            if u is None:
                print(f"用户不存在: {a.user}")
                return 2
            sub_row = st.sub(u["id"]) or {}
            limit = int(sub_row.get("max_tags") or 0)
            have = st.tags(u["id"])
            want = [w.strip() for w in a.words if w.strip()]
            merged = list(dict.fromkeys(have + want))
            if len(merged) > limit:
                print(f"名额不够：已有 {len(have)}，要加 {len(want)}，名额 {limit}")
                print("先用 maxtags 扩名额，或先 tag-del 掉不用的")
                return 2
            banned = set(st.tags(u["id"], "banned"))
            for w in want:
                if w in banned:
                    print(f"跳过禁词: {w}")
                    continue
                st.add_tag(u["id"], w)
            print(f"{a.user}: {len(st.tags(u['id']))}/{limit} 个 tag")
            for t in st.tags(u["id"]):
                print("  ·", t)
            return 0

        if a.cmd == "tag-del":
            u = st.user_by_name(a.user)
            if u is None:
                print(f"用户不存在: {a.user}")
                return 2
            n = 0
            for w in a.words:
                n += st.remove_tag(u["id"], w.strip())
            print(f"已删除 {n} 个；剩余 {len(st.tags(u['id']))} 个")
            return 0

        if a.cmd == "tag-clear":
            u = st.user_by_name(a.user)
            if u is None:
                print(f"用户不存在: {a.user}")
                return 2
            n = st.clear_tags(u["id"])
            print(f"{a.user}: 已清空 {n} 个 tag")
            return 0

        if a.cmd == "maxtags":
            u = st.user_by_name(a.user)
            if u is None:
                print(f"用户不存在: {a.user}")
                return 2
            sub_row = st.sub(u["id"])
            if sub_row is None:
                print(f"{a.user} 还没有订阅记录，先用 add 开通")
                return 2
            n = max(0, int(a.n))
            dropped = st.tags(u["id"])[n:]
            sub_row = st.set_sub(u["id"], sub_row["expire_at"], max_tags=n,
                                 req_total=sub_row["req_total"],
                                 req_per_min=sub_row["req_per_min"],
                                 grace_sec=sub_row["grace_sec"],
                                 status=sub_row["status"],
                                 reason=a.reason)
            for t in dropped:
                st.remove_tag(u["id"], t)
            print(perms.describe(u, sub_row))
            if dropped:
                print("  因缩容移除:", " | ".join(dropped))
            return 0

        if a.cmd == "rename":
            old = st.user_by_name(a.old)
            if old is None:
                print(f"用户不存在: {a.old}")
                return 2
            if st.user_by_name(a.new) is not None:
                print(f"已存在同名用户: {a.new}")
                return 2
            with st._tx() as c:
                c.execute("UPDATE users SET name=? WHERE id=?", (a.new, old["id"]))
            print(f"已改名: {a.old} → {a.new}（id={old['id']}，身份/tag/期限都跟着走）")
            return 0

        if a.cmd == "delete":
            u = st.user_by_name(a.user)
            if u is None:
                print(f"用户不存在: {a.user}")
                return 2
            uid = u["id"]
            counts = {
                "身份": len(st.identities_of(uid)),
                "tag": len(st.tags(uid)),
                "码": len(st.list_codes(uid)),
            }
            if not a.yes:
                print(f"将删除用户「{a.user}」(id={uid})：{counts}")
                print("确认请加 --yes（不可恢复；建议先备份库）")
                return 1
            with st._tx() as c:
                c.execute("DELETE FROM sub_audit WHERE user_id=?", (uid,))
                c.execute("DELETE FROM users WHERE id=?", (uid,))
            print(f"已删除用户「{a.user}」(id={uid})：{counts}")
            return 0

        if a.cmd == "audit":
            u = st.user_by_name(a.user)
            if u is None:
                print(f"用户不存在: {a.user}")
                return 2
            rows = st.audit(u["id"], a.limit)
            if not rows:
                print("（没有记录）")
                return 0
            for r in rows:
                print(f"  {perms.fmt_ts(r['at'])}  {r['field']:<12} "
                      f"{str(r['old_value']):<12} → {str(r['new_value']):<12} {r['reason']}")
            return 0
    except (ValueError, KeyError) as e:
        print(f"操作失败: {e}")
        return 2
    return 0


if __name__ == "__main__":
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(main())
