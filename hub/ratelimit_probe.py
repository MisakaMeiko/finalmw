#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""限流阈值实测：到底多少 req/s 才会掉进「200 但空列表」。

背景
----
4 req/s 不是协议里的数字，是**观察到的经验线**。真实阈值取决于服务端按什么计数
（源 IP / 设备 uuid / DPoP key / TLS 指纹），所以换机器、换出口、换设备号之后
阈值可能完全不同 —— 这个脚本就是用来把"我们的线"测出来的。

它做什么
--------
对每一档 rps（默认 3/4/5/6）跑 N 秒，按固定节奏发真实搜索请求，统计：
    ok     = 200 且 items 非空
    empty  = 200 但 items 为空   ← **这就是静默限流的信号**
    err    = 429 / 403 / 5xx / 网络错误
并给出 p50/p95 延迟。empty 出现的那一刻，就是这一档已经越线。

用法
----
    python ratelimit_probe.py --rps 3,4,5 --secs 20            # 常规探测
    python ratelimit_probe.py --rps 6,8 --secs 30 --yes        # 探更高（自带风险）
    python ratelimit_probe.py --rps 4 --uuid-rotate            # 测"是不是按设备号限流"
    python ratelimit_probe.py --rps 4 --proxy 127.0.0.1:7890   # 换出口再测一遍

判读
----
    同一档位、换 uuid → empty 消失   ⇒ 限流按**设备号**算，多身份可叠加
    同一档位、换出口 IP → empty 消失 ⇒ 限流按**源 IP**算，多出口可叠加
    两者都不变                       ⇒ 限流更粗（整个网段/ASN），只能降速

安全
----
默认上限 8，超过要 --yes。跑之前把 hub 停掉（mw-stop），否则两边的请求会叠加，
测出来的数字没有意义。
"""

import argparse
import os
import random
import statistics
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "py"))

import mw_api          # noqa: E402
import mw_auth         # noqa: E402

HARD_CAP = 8.0


class Probe:
    def __init__(self, data_dir, proxy="", rotate_uuid=False, page_size=10,
                 keyword="園田智代子", timeout=15):
        self.data_dir = data_dir
        self.proxy = proxy
        self.rotate_uuid = rotate_uuid
        self.page_size = page_size
        self.keyword = keyword
        self.timeout = timeout
        self._local = threading.local()
        self._lock = threading.Lock()
        self._clients = []
        self.base_uuid = uuid.uuid4().hex

    def client(self):
        c = getattr(self._local, "c", None)
        if c is None:
            c = mw_auth.Client(self.data_dir, proxy=self.proxy, retry_max=0,
                               timeout=self.timeout, verbose=False)
            if self.rotate_uuid:
                c.keys.device_uuid = str(uuid.uuid4())
            self._local.c = c
            with self._lock:
                self._clients.append(c)
        return c

    def one(self):
        """发一条最小请求，返回 (kind, ms, detail)。"""
        c = self.client()
        if self.rotate_uuid:
            c.keys.device_uuid = str(uuid.uuid4())      # 每条换设备号
        t0 = time.time()
        try:
            r = mw_api.search(c, self.keyword, page_size=self.page_size)
        except mw_auth.ApiError as e:
            return ("err", int((time.time() - t0) * 1000), f"HTTP {e.status}")
        except Exception as e:                            # 网络层
            return ("err", int((time.time() - t0) * 1000), type(e).__name__)
        ms = int((time.time() - t0) * 1000)
        return ("ok" if r["items"] else "empty", ms, f"items={len(r['items'])}")

    def close(self):
        for c in self._clients:
            try:
                c.close()
            except Exception:
                pass


def run_step(probe, rps, secs, warm=True):
    """按 rps 跑 secs 秒，返回统计 dict。"""
    n_total = int(round(rps * secs))
    if n_total < 1:
        return None
    results = []
    lock = threading.Lock()
    start = time.time()

    def task(i):
        # 绝对时间排期，避免"发完再睡"导致速率漂移
        due = start + i / rps
        wait = due - time.time()
        if wait > 0:
            time.sleep(wait)
        kind, ms, detail = probe.one()
        with lock:
            results.append((kind, ms, detail))

    workers = max(1, min(int(rps * 2) + 2, 16))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="probe") as pool:
        list(pool.map(task, range(n_total)))

    kinds = [r[0] for r in results]
    lat = sorted(r[1] for r in results)
    def pct(p):
        return lat[min(len(lat) - 1, int(len(lat) * p))] if lat else 0
    return {
        "rps": rps,
        "n": len(results),
        "ok": kinds.count("ok"),
        "empty": kinds.count("empty"),
        "err": kinds.count("err"),
        "p50": pct(0.5),
        "p95": pct(0.95),
        "detail": [r[2] for r in results if r[0] != "ok"][:5],
        "elapsed": round(time.time() - start, 2),
    }


def verdict(st):
    if st["err"] and st["ok"] == 0:
        return "❌ 全失败（出口不通或被封）"
    if st["err"]:
        return "❌ 有报错"
    if st["empty"] == 0:
        return "✅ 安全"
    if st["empty"] < st["n"] * 0.2:
        return "⚠️ 开始抖（少量空列表）"
    return "❌ 已越线（大量空列表）"


def main(argv=None):
    ap = argparse.ArgumentParser(description="Mercari 搜索接口限流阈值实测")
    ap.add_argument("--rps", default="3,4,5", help="要测的档位，逗号分隔（默认 3,4,5）")
    ap.add_argument("--secs", type=int, default=20, help="每档跑多久（默认 20 秒）")
    ap.add_argument("--keyword", default="園田智代子", help="用热词，空列表才说明被限流")
    ap.add_argument("--size", type=int, default=10, help="pageSize（小一点省流量）")
    ap.add_argument("--proxy", default="", help="出口代理 host:port；留空=直连")
    ap.add_argument("--uuid-rotate", action="store_true", help="每条请求换设备号（测是否按设备限流）")
    ap.add_argument("--data-dir", default="", help="身份目录（默认临时目录，不复用生产身份）")
    ap.add_argument("--yes", action="store_true", help="超过 8 req/s 需要显式确认")
    a = ap.parse_args(argv)

    steps = [float(x) for x in a.rps.replace(" ", "").split(",") if x]
    if not steps:
        print("--rps 至少要给一档")
        return 2
    if max(steps) > HARD_CAP and not a.yes:
        print(f"最高档 {max(steps)} 超过内置上限 {HARD_CAP}；确认要测请加 --yes")
        return 2

    data_dir = a.data_dir or tempfile.mkdtemp(prefix="mwprobe-")
    probe = Probe(data_dir, proxy=a.proxy, rotate_uuid=a.uuid_rotate,
                  page_size=a.size, keyword=a.keyword)
    print(f"出口: {a.proxy or '直连'}   设备号: {'每条轮换' if a.uuid_rotate else '固定'}")
    print(f"关键词: {a.keyword}   pageSize: {a.size}   每档 {a.secs}s")
    print("注意：先确认 hub 已停（mw-stop），否则两边请求叠加，数字不准。\n")

    print(f"{'rps':>5} {'请求':>5} {'ok':>5} {'空':>4} {'错':>4} {'p50':>6} {'p95':>6}  结论")
    print("-" * 62)
    rows = []
    for rps in steps:
        st = run_step(probe, rps, a.secs)
        if st is None:
            continue
        rows.append(st)
        print(f"{st['rps']:>5.1f} {st['n']:>5} {st['ok']:>5} {st['empty']:>4} "
              f"{st['err']:>4} {st['p50']:>5}ms {st['p95']:>5}ms  {verdict(st)}")
        if st["detail"]:
            print(f"        样例：{st['detail']}")
        time.sleep(3)          # 档位之间歇一下，别让上一档的惩罚延续过来

    probe.close()

    safe = [r["rps"] for r in rows if r["empty"] == 0 and r["err"] == 0]
    if safe:
        print(f"\n结论：{'/'.join(f'{x:g}' for x in safe)} req/s 全部干净；"
              f"建议把 max_rps 设在这条线下（留 20% 余量）。")
    else:
        print("\n结论：最小档就已经出现空列表 —— 这个出口当前已经很紧，先查是不是有别的程序在跑。")
    if a.uuid_rotate:
        print("提示：本次按「每条轮换设备号」跑。若空列表消失，说明限流认设备号，多身份能叠加。")
    print("提示：想确认是否按 IP 限流，用 --proxy 换一个出口再跑同一档位对比。")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass
    raise SystemExit(main())
