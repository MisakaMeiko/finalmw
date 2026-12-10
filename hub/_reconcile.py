#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""对账诊断：平台当前页 vs 我们的已见表 vs 投递表。

回答一个问题：**平台上的商品，我们到底是"没看到"还是"看到了没推"**。

用法：
    python _reconcile.py 智代子
"""
import os
import sys
import time

HUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HUB)
sys.path.insert(0, os.path.join(os.path.dirname(HUB), "py"))

import mw_api  # noqa: E402
import sqlite3  # noqa: E402


def ts_of(it):
    v = it.get("created")
    try:
        t = int(v)
    except (TypeError, ValueError):
        return None
    return t // 1000 if t > 10 ** 12 else t


def main():
    tag = sys.argv[1] if len(sys.argv) > 1 else "智代子"
    db = os.path.join(HUB, "normalsql", "normalsql.db")
    c = sqlite3.connect(db, timeout=10)
    c.row_factory = sqlite3.Row

    client, _ = mw_api.pick_client(os.path.join(HUB, "normalsql", "runtime", "history"),
                                   prefer="none", alt="127.0.0.1:7890",
                                   country_code="HK", keyword="mercari")
    items = mw_api.fetch(client, tag, want=120, page_size=120, max_pages=1,
                         sort=mw_api.SORT_CREATED)["items"]
    now = time.time()

    seen = {r[0] for r in c.execute("SELECT item_id FROM scraped_items WHERE tag=?", (tag,))}
    pushed = {r[0] for r in c.execute("SELECT DISTINCT item_id FROM outbox WHERE tag=?", (tag,))}
    baseline = c.execute("SELECT last_ok FROM scrape_state WHERE tag=?", (tag,)).fetchone()

    ordered = sorted(items, key=lambda it: -(ts_of(it) or 0))
    print("tag=%s  页面 %d 条  基线时间 %s" % (
        tag, len(items),
        time.strftime("%m-%d %H:%M:%S", time.localtime(baseline[0])) if baseline else "无"))
    print("\n最新 12 条（按 created 倒序）:")
    print("  %-22s %-10s %-8s %-8s" % ("item_id", "上架", "我们已见", "已推送"))
    for it in ordered[:12]:
        iid = str(it.get("id"))
        t = ts_of(it)
        print("  %-22s %-10s %-8s %-8s" % (
            iid,
            time.strftime("%m-%d %H:%M", time.localtime(t)) if t else "—",
            "是" if iid in seen else "否",
            "是" if iid in pushed else "否"))

    fresh_unseen = [it for it in ordered
                    if (ts_of(it) or 0) > now - 3600 and str(it.get("id")) not in seen]
    print("\n最近 1 小时上架、但我们没见过的: %d 条" % len(fresh_unseen))
    for it in fresh_unseen[:5]:
        print("   %s  %s" % (it.get("id"), (it.get("title") or "")[:40]))

    recent_seen_not_pushed = [it for it in ordered
                              if (ts_of(it) or 0) > now - 6 * 3600
                              and str(it.get("id")) in seen
                              and str(it.get("id")) not in pushed]
    print("最近 6 小时上架、已见但从未推送的: %d 条（基线或去重吞掉的）" % len(recent_seen_not_pushed))
    for it in recent_seen_not_pushed[:5]:
        print("   %s  %s" % (it.get("id"), (it.get("title") or "")[:40]))


if __name__ == "__main__":
    main()
