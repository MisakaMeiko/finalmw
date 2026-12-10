#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""频率上限压测：从低频逐档爬升，检测到封禁立刻停手并通知。

检测的封禁信号：
  - HTTP 429                       → 明确的限流
  - HTTP 403 + Cloudflare 挑战页     → 人机拦截
  - HTTP 401/400 但 code=16/17 之外的异常
  - 连续 3 次连接层失败（RST/超时）    → 可能已被丢包
  - HTTP 200 但 items 连续为 0 且此前非 0 → 降级（不算封禁，会记录）

用法：
  python mw_ratelimit.py                       # 默认路由：显式代理 127.0.0.1:7890
  python mw_ratelimit.py --route direct        # 直连（会烧你自己的出口 IP，慎用）
  python mw_ratelimit.py --ladder 0.5,1,2,4 --step-seconds 15 --max-requests 40
  python mw_ratelimit.py --dry-run             # 只打印计划，不发请求

产出：
  data/logs/ratelimit_<时间戳>.md / .json      完整报告
  封禁/恢复时各弹一次托盘气泡
"""

import argparse
import json
import os
import random
import statistics
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import mw_api
import mw_auth
import mw_notify

STATE_DIR = os.path.join(HERE, "data")
LOG_DIR = os.path.join(STATE_DIR, "logs")

CF_MARKERS = (b"Just a moment", b"cf-mitigated", b"Attention Required",
              b"Access denied", b"cloudflare", b"<title>Access Denied")


def classify(status, body_bytes, err):
    """返回 (kind, detail)。kind: ok / ratelimited / blocked / authfail / neterr / degraded"""
    if err:
        return "neterr", err
    if status == 200:
        return "ok", ""
    if status == 429:
        return "ratelimited", body_bytes[:160].decode("utf-8", "replace")
    if status == 403:
        low = body_bytes[:4096]
        if any(m in low for m in CF_MARKERS):
            return "blocked", "Cloudflare 挑战/拦截页"
        return "blocked", body_bytes[:160].decode("utf-8", "replace")
    if status in (401,):
        return "authfail", body_bytes[:160].decode("utf-8", "replace")
    if status in (0,):
        return "neterr", body_bytes[:160].decode("utf-8", "replace")
    return "other", body_bytes[:160].decode("utf-8", "replace")


def one_request(client, keyword, page_size, timeout_note=""):
    """发一个请求，返回 dict(status, ms, kind, detail, items)。不重试、不抛异常。"""
    body = mw_api.build_query(keyword, page_size, "", mw_api.SORT_CREATED,
                              device_uuid=client.keys.device_uuid)
    t0 = time.time()
    err = None
    status = 0
    data = b""
    items = None
    try:
        status, data, ms, _ = client._once(mw_api.SEARCH_PATH, body)
    except Exception as e:
        err = repr(e)
    ms = int((time.time() - t0) * 1000)
    kind, detail = classify(status, data, err)
    if kind == "ok":
        try:
            items = len(json.loads(data.decode("utf-8")).get("items") or [])
        except Exception:
            items = None
    return {"status": status, "ms": ms, "kind": kind, "detail": detail, "items": items}


def pct(values, p):
    if not values:
        return 0
    values = sorted(values)
    k = min(len(values) - 1, int(round((p / 100.0) * (len(values) - 1))))
    return values[k]


def run_step(client, keyword, page_size, rps, step_seconds, max_requests, concurrency=1):
    """按固定 rps 发 step_seconds 秒或 max_requests 次。

    单请求延迟约 0.4 s，顺序发送最多只能到 ~2.5 req/s，所以要压更高频必须并发：
    开 concurrency 个线程，每个线程按 rps/concurrency 的节奏发，合起来就是目标 rps。
    任何线程发现限流/拦截就置 stop，所有线程立刻停。
    """
    import threading
    n = max(1, min(int(round(rps * step_seconds)), max_requests))
    concurrency = max(1, min(concurrency, n))
    per = [n // concurrency] * concurrency
    for i in range(n - sum(per)):
        per[i] += 1
    interval = concurrency / rps if rps > 0 else 0
    stop = threading.Event()
    lock = threading.Lock()
    results = []
    ban_holder = {}

    def worker(quota):
        # http.client 的连接不是线程安全的：每个线程用自己的 Client（身份密钥同一份）
        c = mw_auth.Client(client.data_dir, proxy=client.proxy, retry_max=0,
                           timeout=client.timeout, verbose=False)
        streak = 0
        next_t = time.time()
        try:
            for _ in range(quota):
                if stop.is_set():
                    return
                now = time.time()
                if next_t > now:
                    time.sleep(next_t - now)
                r = one_request(c, keyword, page_size)
                next_t += interval          # 绝对节拍：延迟吃掉等待时间，不会越跑越慢
                with lock:
                    results.append(r)
                if r["kind"] == "ok":
                    streak = 0
                elif r["kind"] in ("ratelimited", "blocked"):
                    with lock:
                        ban_holder.setdefault("ban", r)
                    stop.set()
                    return
                elif r["kind"] == "neterr":
                    streak += 1
                    if streak >= 3:
                        with lock:
                            ban_holder.setdefault("ban", r)
                        stop.set()
                        return
        finally:
            c.close()

    t_start = time.time()
    threads = [threading.Thread(target=worker, args=(q,), daemon=True) for q in per]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.time() - t_start
    ban = ban_holder.get("ban")
    kinds = {}
    for r in results:
        kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
    oks = [r["ms"] for r in results if r["kind"] == "ok"]
    step = {
        "rps": rps,
        "concurrency": concurrency,
        "requests": len(results),
        "elapsed_s": round(elapsed, 2),
        "effective_rps": round(len(results) / elapsed, 2) if elapsed else 0,
        "kinds": kinds,
        "lat_p50": pct(oks, 50),
        "lat_p95": pct(oks, 95),
        "lat_max": max(oks) if oks else 0,
        "zero_item_streak": 0,
        "ban": ban,
    }
    # 降级检测：200 但 items 连续为 0（按时间顺序）
    streak = 0
    for r in sorted(results, key=lambda x: x.get("t", 0)):
        if r["kind"] == "ok" and r.get("items") == 0:
            streak += 1
            step["zero_item_streak"] = max(step["zero_item_streak"], streak)
        else:
            streak = 0
    return step


def wait_recovery(client, keyword, page_size, interval_s, max_tries, log):
    """封禁后慢慢试，直到恢复 200。返回恢复耗时（秒）或 None。"""
    t0 = time.time()
    for i in range(max_tries):
        r = one_request(client, keyword, page_size)
        log(f"    [恢复探测 {i+1}/{max_tries}] {r['kind']} status={r['status']} "
            f"({r['ms']}ms) 已过 {int(time.time()-t0)}s")
        if r["kind"] == "ok":
            return int(time.time() - t0), r
        time.sleep(interval_s)
    return None, None


def main(argv=None):
    ap = argparse.ArgumentParser(description="Mercari API 频率上限压测")
    ap.add_argument("--keyword", default="テスト")
    ap.add_argument("--page-size", type=int, default=3)
    ap.add_argument("--ladder", default="0.5,1,2,3,5,8",
                    help="每秒请求数档位，逗号分隔，从低到高")
    ap.add_argument("--step-seconds", type=float, default=15,
                    help="每档持续秒数")
    ap.add_argument("--max-requests", type=int, default=60, help="单档最多请求数")
    ap.add_argument("--concurrency", type=int, default=4,
                    help="并发线程数（单请求约 0.4 s，1 个线程最多 ~2.5 req/s）")
    ap.add_argument("--route", default="proxy", choices=["proxy", "direct", "auto"],
                    help="proxy=走 127.0.0.1:7890（默认，封的是代理出口 IP）")
    ap.add_argument("--proxy", default="127.0.0.1:7890")
    ap.add_argument("--recover-interval", type=float, default=20,
                    help="封禁后恢复探测间隔（秒）")
    ap.add_argument("--recover-max", type=int, default=12,
                    help="恢复探测最多几次")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-notify", action="store_true")
    a = ap.parse_args(argv)

    ladder = [float(x) for x in a.ladder.split(",") if x.strip()]
    ladder.sort()
    plan = []
    for rps in ladder:
        n = min(int(round(rps * a.step_seconds)), a.max_requests)
        plan.append({"rps": rps, "n": max(1, n)})

    print("=== 压测计划 ===")
    print(f"关键词={a.keyword}  page_size={a.page_size}  每档={a.step_seconds}s / 最多 {a.max_requests} 次")
    for p in plan:
        print(f"  {p['rps']:>5} req/s  → {p['n']:>3} 次")
    total = sum(p["n"] for p in plan)
    print(f"  合计上限 {total} 次请求（遇到封禁立即停止）")

    if a.dry_run:
        print("\n--dry-run：未发请求。")
        return 0

    if a.route == "direct":
        route_note = "direct（烧本机出口 IP）"
        client = mw_auth.Client(STATE_DIR, proxy="none", retry_max=0, timeout=15, verbose=False)
    elif a.route == "proxy":
        route_note = a.proxy
        client = mw_auth.Client(STATE_DIR, proxy=a.proxy, retry_max=0, timeout=15, verbose=False)
    else:
        client, notes = mw_api.pick_client(STATE_DIR, prefer=a.proxy, alt="none",
                                           timeout=15, keyword=a.keyword)
        client.retry_max = 0
        client.verbose = False
        route_note = "auto: " + " / ".join(notes)
    print(f"[路由] {route_note}")
    os.makedirs(LOG_DIR, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    md_path = os.path.join(LOG_DIR, f"ratelimit_{stamp}.md")
    js_path = os.path.join(LOG_DIR, f"ratelimit_{stamp}.json")

    lines = []

    def log(msg):
        print(msg, flush=True)
        lines.append(msg)

    log(f"[启动] {time.strftime('%Y-%m-%d %H:%M:%S')} 路由={client.info()['proxy']} "
        f"device={client.keys.device_uuid[:8]}…")
    warm = client.warmup()
    log(f"[预热] {warm} ms")

    steps = []
    ban_at = None
    ban_kind = None
    for p in plan:
        log(f"[档位] {p['rps']} req/s × {p['n']} 次 …")
        step = run_step(client, a.keyword, a.page_size, p["rps"],
                        a.step_seconds, p["n"], a.concurrency)
        steps.append(step)
        log(f"        实际 {step['effective_rps']} req/s, "
            f"耗时 {step['elapsed_s']}s, 结果 {step['kinds']}, "
            f"p50={step['lat_p50']}ms p95={step['lat_p95']}ms")
        if step["ban"]:
            ban_at = p["rps"]
            ban_kind = step["ban"]["kind"]
            log(f"        ⚠ 触发封禁：{step['ban']['kind']} status={step['ban']['status']} "
                f"{step['ban']['detail'][:120]}")
            break
        if step["zero_item_streak"] >= 3:
            log(f"        ⚠ 连续 {step['zero_item_streak']} 次返回 0 条（疑似降级，继续观察）")

    recovered_in = None
    recovered_status = None
    if ban_at is not None:
        if not a.no_notify:
            mw_notify.toast("Mercari 频率压测：已触发封禁",
                            f"档位 {ban_at} req/s 时被 {ban_kind} 拦下\n"
                            f"正在等待恢复，稍后再报", duration_ms=15000, keep_s=8)
        log(f"[封禁] 在 {ban_at} req/s 这一档被拦，立即停止加压，开始等恢复（每 "
            f"{a.recover_interval}s 试一次，最多 {a.recover_max} 次）…")
        recovered_in, r = wait_recovery(client, a.keyword, a.page_size,
                                        a.recover_interval, a.recover_max, log)
        if recovered_in is not None:
            recovered_status = r["status"]
            log(f"[恢复] {recovered_in}s 后恢复正常（HTTP {r['status']}）")
            if not a.no_notify:
                mw_notify.toast("Mercari 频率压测：已恢复",
                                f"封禁约持续 {recovered_in}s，已恢复正常", keep_s=6)
        else:
            log("[恢复] 探测次数用尽仍未恢复 —— 建议停一段时间再试，或换出口 IP")
            if not a.no_notify:
                mw_notify.toast("Mercari 频率压测：仍未恢复",
                                f"已等待 {a.recover_max} 次探测仍未通，建议停用一段时间",
                                keep_s=8)

    ok_steps = [s for s in steps if "ok" in s["kinds"] and not s["ban"]]
    safe_rps = max([s["rps"] for s in ok_steps], default=0) if ok_steps else 0
    summary = {
        "when": time.strftime("%Y-%m-%d %H:%M:%S"),
        "route": client.info()["proxy"],
        "keyword": a.keyword,
        "plan": plan,
        "steps": steps,
        "ban_at_rps": ban_at,
        "ban_kind": ban_kind,
        "recovered_in_s": recovered_in,
        "safe_rps_all_ok": safe_rps,
        "advice_rps": round(safe_rps / 4, 2) if safe_rps else 0,
        "total_requests": sum(s["requests"] for s in steps),
    }

    print("\n=== 结论 ===")
    if ban_at:
        print(f"  首次封禁: {ban_at} req/s（{ban_kind}）")
        print(f"  完全跑通且无异常的档位: ≤ {safe_rps} req/s")
        print(f"  恢复情况: {'%d s 后恢复' % recovered_in if recovered_in else '未恢复'}")
    else:
        print(f"  跑完全部档位未触发封禁，最高 {max(ladder)} req/s 仍然正常")
        print(f"  保守建议: ≤ {round(max(ladder) / 4, 2)} req/s")
    print(f"  报告: {md_path}")

    with open(js_path, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("# Mercari API 频率压测报告\n\n")
        f.write(f"- 时间：{summary['when']}\n- 路由：{summary['route']}\n")
        f.write(f"- 关键词：`{summary['keyword']}`（page_size={a.page_size}）\n")
        f.write(f"- 总请求数：{summary['total_requests']}\n\n")
        f.write("| 档位 req/s | 实际 | 请求数 | p50 ms | p95 ms | 结果 | 封禁 |\n")
        f.write("|---|---|---|---|---|---|---|\n")
        for s in steps:
            f.write(f"| {s['rps']} | {s['effective_rps']} | {s['requests']} | "
                    f"{s['lat_p50']} | {s['lat_p95']} | {s['kinds']} | "
                    f"{'**' + s['ban']['kind'] + '**' if s['ban'] else '—'} |\n")
        f.write("\n## 结论\n\n")
        if ban_at:
            f.write(f"- 首次封禁档位：**{ban_at} req/s**（{ban_kind}）\n")
            f.write(f"- 完全正常的最高档位：**{safe_rps} req/s**\n")
            f.write(f"- 恢复：{('%d 秒' % recovered_in) if recovered_in else '未观察到恢复'}\n")
            f.write(f"- 建议长期运行的频率：**≤ {summary['advice_rps']} req/s**"
                    f"（30 s 一次 = 0.033 req/s，余量充足）\n")
        else:
            f.write(f"- 全部档位未触发封禁，最高测试到 **{max(ladder)} req/s**\n")
            f.write(f"- 建议长期运行频率：**≤ {round(max(ladder)/4, 2)} req/s**\n")
        f.write("\n## 原始日志\n\n```\n" + "\n".join(lines) + "\n```\n")
    client.close()
    return 0


if __name__ == "__main__":
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(main())
