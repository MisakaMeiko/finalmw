#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次性诊断：用真实抓取结果看看"上架时间"分布，验证新鲜度闸门会拦掉多少。"""
import os
import sys
import time

HUB = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HUB)
sys.path.insert(0, os.path.join(os.path.dirname(HUB), "py"))

import mw_api  # noqa: E402


def age_hours(it, now):
    v = it.get("created")
    if not v:
        return None
    try:
        ts = int(v)
    except (TypeError, ValueError):
        return None
    if ts > 10 ** 12:
        ts //= 1000
    return (now - ts) / 3600.0


def main():
    tag = sys.argv[1] if len(sys.argv) > 1 else "智代子"
    hours = float(sys.argv[2]) if len(sys.argv) > 2 else 24.0
    client, _ = mw_api.pick_client(os.path.join(HUB, "normalsql", "runtime", "history"),
                                   prefer="none", alt="127.0.0.1:7890",
                                   country_code="HK", keyword="mercari")
    items = mw_api.fetch(client, tag, want=120, page_size=120, max_pages=1,
                         sort=mw_api.SORT_CREATED)["items"]
    now = time.time()
    ages = [a for a in (age_hours(it, now) for it in items) if a is not None]
    over = [(it["id"], age_hours(it, now)) for it in items
            if (age_hours(it, now) or 0) > hours]
    print(f"tag={tag}  抓取 {len(items)} 条")
    if ages:
        print("上架时间：最新 %.1f 小时前 / 最老 %.0f 小时前" % (min(ages), max(ages)))
    print("超过 %.0f 小时的：%d 条（闸门会跳过，但仍记入已见）" % (hours, len(over)))
    for iid, a in sorted(over, key=lambda x: -(x[1] or 0))[:8]:
        print("   %-22s %6.1f 小时前" % (iid, a))


if __name__ == "__main__":
    main()
