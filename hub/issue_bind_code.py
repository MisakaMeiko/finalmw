#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""新用户开通：生成一个 license（绑定码），用户在飞书发 /bind 即自动入库。

默认行为（不需要先手动建用户）：
    python issue_bind_code.py --user 张三
        → 用户不存在就自动建（30 天、5 个 tag）
        → 签发 72 小时一次性码
        → 用户私聊机器人发 /bind 码 → identities 表自动写入 (channel='feishu', uid=open_id)

常用：
    python issue_bind_code.py --user 张三 --days 90 --max-tags 10
    python issue_bind_code.py --user 张三 --extend-days 30     # 续期 + 新码
    python issue_bind_code.py --list                           # 看所有用户和未用码
    python issue_bind_code.py --user 张三 --show                # 只看状态
"""

import argparse
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from reliable_store import ReliableStore      # noqa: E402
import perms                                  # noqa: E402


def fmt(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "—"


def main(argv=None):
    ap = argparse.ArgumentParser(description="生成飞书绑定码（含自动建用户）")
    ap.add_argument("--user", default="", help="hub 用户名；不存在会自动创建")
    ap.add_argument("--db", default=os.path.join(HERE, "normalsql", "normalsql.db"))
    ap.add_argument("--days", type=int, default=30, help="新用户的订阅天数（默认 30）")
    ap.add_argument("--max-tags", type=int, default=1, help="新用户的 tag 名额（默认 1）")
    ap.add_argument("--ttl-hours", type=float, default=72, help="绑定码有效期小时（默认 72）")
    ap.add_argument("--extend-days", type=int, default=0, help="老用户续期 N 天")
    ap.add_argument("--interval", default="",
                    help="检测频率：30s / 2m / auto（默认 auto = 按订阅人数分层）")
    ap.add_argument("--no-create", action="store_true", help="用户不存在就报错，不自动建")
    ap.add_argument("--show", action="store_true", help="只看状态，不发码")
    ap.add_argument("--list", action="store_true", help="列出所有用户")
    a = ap.parse_args(argv)

    try:
        scan = perms.parse_secs(a.interval) if a.interval else 0
    except ValueError as e:
        print(f"参数错误：{e}")
        return 2
    scan_set = bool(a.interval)

    db = a.db if os.path.isabs(a.db) else os.path.join(HERE, a.db)
    if not os.path.exists(db):
        print(f"库不存在：{db}\n先跑 setup_feishu.py 初始化")
        return 2
    store = ReliableStore(db)

    if a.list:
        users = store.list_users()
        if not users:
            print("还没有用户")
            return 0
        print(f"{'ID':<4}{'用户':<16}{'状态':<10}{'到期':<18}{'tag':<8}{'刷新':<12}"
              f"{'飞书身份':<40}{'未用码'}")
        for u in users:
            sub = store.sub(u["id"]) or {}
            tags = store.tags(u["id"])
            ids = store.identities_of(u["id"])
            codes = [c for c in store.list_codes(u["id"]) if not c["used_at"] and not c["revoked_at"]]
            hint = f"…{codes[0]['code_hint']}（{fmt(codes[0]['expire_at'])} 到期）" if codes else "—"
            iv = sub.get("scan_interval") or 0
            speed = f"{iv}s" if iv else "auto"
            print(f"{u['id']:<4}{u['name']:<16}{u['status']:<10}{fmt(sub.get('expire_at')):<18}"
                  f"{len(tags)}/{sub.get('max_tags') or 0:<5}{speed:<12}"
                  f"{', '.join(i['uid'] for i in ids)[:38]:<40}{hint}")
        return 0

    if not a.user:
        print("要给谁发码？加 --user 名字（不存在会自动建）；或 --list 看现有用户")
        return 2

    u = store.user_by_name(a.user)
    created = False
    if u is None:
        if a.no_create:
            print(f"没有用户「{a.user}」（加了 --no-create，拒建）")
            return 2
        uid = store.create_user(a.user, note="issue_bind_code 自动创建")
        store.set_sub(uid, int(time.time()) + a.days * 86400,
                      max_tags=a.max_tags, status="active", scan_interval=scan,
                      reason="自动开通（issue_bind_code）")
        u = store.user(uid)
        created = True

    uid = u["id"]
    if a.extend_days:
        old = store.sub(uid)
        base = max(int(time.time()), int(old["expire_at"]) if old else 0)
        store.set_sub(uid, base + a.extend_days * 86400,
                      max_tags=int(old["max_tags"]) if old else a.max_tags,
                      status="active", reason="issue_bind_code 续期")
    if scan_set and not created:
        perms.set_scan_interval(store, a.user, scan, reason="issue_bind_code 设定")

    sub = store.sub(uid) or {}
    ids = store.identities_of(uid)
    print(f"{'已新建' if created else '已存在'}用户 #{uid}「{a.user}」")
    print(f"  订阅：{sub.get('status')}，到期 {fmt(sub.get('expire_at'))}，"
          f"tag {len(store.tags(uid))}/{sub.get('max_tags')}")
    print(f"  检测频率：{perms.fmt_secs(sub.get('scan_interval'))}")
    print(f"  已绑定飞书身份：{', '.join(i['uid'] for i in ids) or '（还没绑定）'}")
    if a.show:
        return 0

    code, exp = store.issue_code(uid, ttl_sec=int(a.ttl_hours * 3600))
    print(f"\n绑定码（{a.ttl_hours:g} 小时有效，一次性）：\n  {code}\n")
    print(f"到期：{fmt(exp)}")
    print(f"把这段直接发给用户：\n"
          f"  在飞书里私聊机器人，发送： /bind {code}\n")
    print("用户发送后，程序会自动往 identities 表写入：")
    print("  INSERT INTO identities(user_id, channel, uid) VALUES"
          f"({uid}, 'feishu', '<对方的 open_id>')")
    print("之后他就按 /add 的关键词收上新推送。")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass
    raise SystemExit(main())
