#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主循环：并发调度 + 全局限速 + 每 tag 独立频率。

结构：
    [调度器] 最小堆，按 next_due 排序，到点把 tag 交给线程池
        │
    [线程池 workers] 每个线程一个独立 http.client 连接
        │  取令牌（全局令牌桶 max_rps，一键限速）
        ▼
    fetch → 去重/落盘 → 推送 → 记录页 → 排下一次

频率控制三层：
    1. 每 tag 独立周期：config.ini 里 `3=ポケモンカード|20000`（毫秒，可省略）
    2. 全局上限：`max_rps`（0=不限），令牌桶统一放行 —— 这就是「一键限制频率」
    3. 自适应：429/403 该 tag 间隔 ×2；连续空结果（软限流）也 ×2，成功后逐轮回落

用法：
  python mw_watch.py                    # 常驻
  python mw_watch.py --once             # 所有 tag 各抓一次就退出
  python mw_watch.py --rounds 3         # 每 tag 抓 3 次后退出
  python mw_watch.py --max-rps 2        # 临时把全局上限压到 2 req/s
  python mw_watch.py --workers 4        # 临时改并发线程数
  python mw_watch.py --no-notify        # 不弹气泡
"""

import argparse
import configparser
import heapq
import json
import os
import random
import socket
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import mw_api
import mw_auth
import mw_notify
import mw_push
import mw_report
import mw_store

DEFAULTS = {
    "interval_ms": "30000",      # 未单独指定周期的 tag 用这个
    "jitter_pct": "25",
    "retry_max": "12",
    "proxy": "none",
    "page_size": "120",
    "pages": "1",
    "baseline_pages": "2",
    "workers": "8",
    "max_rps": "4",              # 0 = 不限速
    "empty_guard": "3",          # 连续 N 次 200+0 条算软限流
    "data_dir": os.path.join(HERE, "data", "history"),
    "state_dir": os.path.join(HERE, "data"),
    "notify_toast": "1",
    "auto_report": "1",
    # 记录页 HTML 每次重写都是整份（几百 KB），所以默认最多 60 秒写一次；
    # 一有上新立即写。设 0 = 每轮都写（老行为）。
    "report_min_interval_ms": "60000",
    "country_code": "HK",
    "timeout": "25",
}

LOCK_PORT = 49731


def acquire_single_instance(port=LOCK_PORT):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", port))
        s.listen(1)
        return s
    except OSError:
        s.close()
        return None


def load_config(path):
    cp = configparser.ConfigParser()
    cp.optionxform = str
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8-sig") as f:
            cp.read_file(f)
    cfg = dict(DEFAULTS)
    if cp.has_section("general"):
        for k, v in cp.items("general"):
            cfg[k.strip()] = (v or "").strip()
    # [feishu] 整段拍平进 cfg（key 加 feishu_ 前缀），热重载时一起刷新
    if cp.has_section("feishu"):
        for k, v in cp.items("feishu"):
            cfg["feishu_" + k.strip()] = (v or "").strip()
    tags = []
    if cp.has_section("tags"):
        for k in sorted(cp.options("tags")):
            v = (cp.get("tags", k) or "").strip()
            if v and v not in tags:
                tags.append(v)
    if not tags:
        tags = ["園田智代子"]
    for key in ("data_dir", "state_dir"):
        p = os.path.expandvars(os.path.expanduser(cfg[key]))
        if not os.path.isabs(p):
            p = os.path.normpath(os.path.join(HERE, p))
        cfg[key] = p
    return cfg, tags


def parse_specs(cfg, raw_tags):
    """'名前' 或 '名前|20000' → [(name, interval_ms), ...]，保持顺序、去重。"""
    default_ms = int(cfg["interval_ms"])
    out, seen = [], set()
    for raw in raw_tags:
        name, sep, iv = raw.partition("|")
        name = name.strip()
        iv = iv.strip()
        if not name or name in seen:
            continue
        try:
            ms = int(iv) if sep and iv else default_ms
        except ValueError:
            ms = default_ms
        ms = max(500, min(ms, 24 * 3600 * 1000))
        seen.add(name)
        out.append((name, ms))
    return out


class Logger:
    def __init__(self, path, quiet=False):
        self.path = path
        self.quiet = quiet
        self.lock = threading.Lock()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.f = open(path, "a", encoding="utf-8", buffering=1)

    def __call__(self, msg):
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
        with self.lock:
            self.f.write(line + "\n")
            if not self.quiet:
                try:
                    print(line, flush=True)
                except Exception:
                    pass

    def close(self):
        try:
            self.f.close()
        except Exception:
            pass


class Pacer:
    """全局令牌桶：所有线程共用一个节拍，保证整体不超过 max_rps。

    max_rps <= 0 表示不限速；运行中可以随时改（改完立即生效）。
    """

    def __init__(self, max_rps):
        self.lock = threading.Lock()
        self.set_rate(max_rps)

    def set_rate(self, max_rps):
        with self.lock:
            self.max_rps = max(0.0, float(max_rps or 0))
            self.interval = (1.0 / self.max_rps) if self.max_rps > 0 else 0.0
            self.next_t = time.time()

    def wait(self):
        if not self.interval:
            return
        with self.lock:
            now = time.time()
            t = max(now, self.next_t)
            self.next_t = t + self.interval
        if t > now:
            time.sleep(t - now)


class Sched:
    """最小堆调度：按 next_due 排序，到点交出 tag 名。"""

    def __init__(self):
        self.cv = threading.Condition()
        self.heap = []
        self.stopped = False
        self.seq = 0

    def push(self, due, name):
        with self.cv:
            self.seq += 1
            heapq.heappush(self.heap, (due, self.seq, name))
            self.cv.notify()

    def pop_due(self, timeout=1.0):
        """返回到点的 tag 名；超时返回 None；停止返回 False。"""
        with self.cv:
            end = time.time() + timeout
            while True:
                if self.stopped:
                    return False
                if self.heap:
                    due, _, name = self.heap[0]
                    now = time.time()
                    if due <= now:
                        heapq.heappop(self.heap)
                        return name
                    wait = min(end - now, due - now)
                else:
                    wait = end - time.time()
                if wait <= 0:
                    return None
                self.cv.wait(wait)

    def stop(self):
        with self.cv:
            self.stopped = True
            self.cv.notify_all()


def main(argv=None):
    ap = argparse.ArgumentParser(description="Mercari 监测（并发 + 每 tag 独立频率）")
    ap.add_argument("--config", default=os.path.join(HERE, "config.ini"))
    ap.add_argument("--once", action="store_true", help="每个 tag 抓一次就退出")
    ap.add_argument("--rounds", type=int, default=0, help="每个 tag 抓 N 次后退出（0=一直跑）")
    ap.add_argument("--tag", action="append", default=None,
                    help="覆盖 tag 列表，可写 名前|毫秒")
    ap.add_argument("--interval", type=int, default=0, help="覆盖所有 tag 的默认周期(ms)")
    ap.add_argument("--max-rps", type=float, default=None, help="覆盖全局上限 req/s，0=不限")
    ap.add_argument("--workers", type=int, default=0, help="覆盖并发线程数")
    ap.add_argument("--page-size", type=int, default=0, help="覆盖每页条数")
    ap.add_argument("--pages", type=int, default=0, help="覆盖每轮翻几页")
    ap.add_argument("--no-notify", action="store_true", help="不弹托盘气泡")
    ap.add_argument("--no-feishu", action="store_true", help="不推飞书（临时关掉 [feishu]）")
    ap.add_argument("--no-report", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--json", action="store_true", help="每次抓取输出一行 JSON")
    ap.add_argument("--allow-multi", action="store_true")
    a = ap.parse_args(argv)

    lock = None
    if not a.allow_multi:
        lock = acquire_single_instance()
        if lock is None:
            print("已经有一个 mw_watch.py 在跑了（单实例锁 127.0.0.1:%d）；"
                  "确实要并行加 --allow-multi" % LOCK_PORT)
            return 3

    cfg, raw_tags = load_config(a.config)
    if a.tag:
        raw_tags = a.tag
    if a.interval:
        cfg["interval_ms"] = str(a.interval)
    if a.max_rps is not None:
        cfg["max_rps"] = str(a.max_rps)
    if a.workers:
        cfg["workers"] = str(a.workers)
    if a.page_size:
        cfg["page_size"] = str(a.page_size)
    if a.pages:
        cfg["pages"] = str(a.pages)
    if a.no_feishu:
        cfg["feishu_mode"] = "off"

    specs = parse_specs(cfg, raw_tags)
    if not specs:
        print("没有可用的 tag")
        return 2

    log = Logger(os.path.join(cfg["state_dir"], "logs", "watch.log"), a.quiet)
    hist = mw_store.History(cfg["data_dir"])
    pacer = Pacer(float(cfg["max_rps"]))

    # ---- 选路
    alt = "none" if (cfg["proxy"] or "").lower() in ("", "none", "direct", "-") else "127.0.0.1:7890"
    client, probes = mw_api.pick_client(cfg["state_dir"], prefer=cfg["proxy"], alt=alt,
                                        timeout=min(15, int(cfg["timeout"])),
                                        country_code=cfg["country_code"], keyword=specs[0][0])
    client.retry_max = int(cfg["retry_max"])
    client.timeout = int(cfg["timeout"])
    client.verbose = True

    # http.client 连接不是线程安全的 → 每个线程一个 Client（同一份 identity/出口）
    proxy_used = client.proxy
    tls = threading.local()

    def get_client():
        c = getattr(tls, "c", None)
        if c is None:
            c = mw_auth.Client(cfg["state_dir"], proxy=proxy_used,
                               retry_max=int(cfg["retry_max"]),
                               timeout=int(cfg["timeout"]),
                               country_code=cfg["country_code"], verbose=False)
            c.warmup()
            tls.c = c
        return c

    workers = max(1, min(int(cfg["workers"]), len(specs)))
    notify_on = (cfg.get("notify_toast", "1") == "1") and not a.no_notify
    do_report = (cfg.get("auto_report", "1") == "1") and not a.no_report
    page_size = int(cfg["page_size"])
    pages = int(cfg["pages"])
    baseline_pages = int(cfg["baseline_pages"])
    empty_guard = max(1, int(cfg["empty_guard"]))
    report_min_s = max(0.0, float(cfg.get("report_min_interval_ms", "60000")) / 1000.0)

    log(f"[启动] {len(specs)} 个 tag, workers={workers}, max_rps={cfg['max_rps']} req/s, "
        f"page_size={page_size}, data={cfg['data_dir']}")
    log("[频率] " + " | ".join(f"{n}={ms/1000:.0f}s" for n, ms in specs[:8])
        + (" …" if len(specs) > 8 else ""))
    log(f"[选路] " + " / ".join(probes) + f" → 使用 {client.info()['proxy']}")
    log(f"[身份] jkt={client.info()['jkt'][:16]}… device={client.keys.device_uuid[:8]}… "
        f"TLS预热={client.warmup()}ms")

    # ---- 每 tag 状态
    state_lock = threading.Lock()
    states = {}
    for name, ms in specs:
        states[name] = {"interval": ms,        # 配置周期
                        "eff": 1.0,            # 自适应倍数
                        "primed": hist.last(name) > 0,
                        "done": 0,
                        "empty": 0,
                        "backoff": 1.0}
    sched = Sched()
    start = time.time()
    for name, _ in specs:
        sched.push(start, name)

    stop_evt = threading.Event()
    stats = {"requests": 0, "ok": 0, "new": 0, "errors": 0, "limited": 0,
             "empty": 0, "pushes": 0, "t0": start}
    stats_lock = threading.Lock()
    notify_lock = threading.Lock()
    report_last = {}          # tag -> 上次写记录页的时间（避免每轮重写几百 KB）
    rounds_needed = 1 if a.once else a.rounds
    feishu_alerts = (cfg.get("feishu_alerts", "0") == "1")

    def alert(title, body):
        """限流/异常告警推到飞书（feishu_alerts=1 才开，同类 2 分钟去重）。"""
        if not feishu_alerts:
            return
        with notify_lock:
            mw_push.push_alert(cfg, title, body)

    def tag_interval(name):
        with state_lock:
            s = states[name]
            return max(500, int(s["interval"] * s["eff"] * s["backoff"]))

    def do_fetch(name):
        with state_lock:
            s = states[name]
            first = not s["primed"]
            bp = 1 if (first and len(specs) > 20) else (baseline_pages if first else pages)
            want = page_size * bp

        pacer.wait()
        t0 = time.time()
        try:
            res = mw_api.fetch(get_client(), name, want=want, page_size=page_size,
                               max_pages=bp, sort=mw_api.SORT_CREATED)
        except mw_auth.ApiError as e:
            ms = int((time.time() - t0) * 1000)
            with stats_lock:
                stats["requests"] += 1
                stats["errors"] += 1
            if getattr(e, "status", 0) in (429, 403):
                with state_lock:
                    s["backoff"] = min(16.0, s["backoff"] * 2)
                    s["primed"] = True
                with stats_lock:
                    stats["limited"] += 1
                rps = pacer.max_rps or 0
                log(f"[限流] {name}: HTTP {e.status} {e.message[:100]} | "
                    f"全局上限 {rps:g} req/s → 该 tag 间隔 ×{s['backoff']:.0f}"
                    f"（{tag_interval(name)/1000:.0f}s）")
                if notify_on:
                    with notify_lock:
                        mw_notify.toast("Mercari 触发限流，已自动降速",
                                        f"{name}\nHTTP {e.status}\n"
                                        f"该 tag 下次 {tag_interval(name)/1000:.0f}s 后",
                                        duration_ms=12000, keep_s=7)
                alert("Mercari 限流", f"{name}: HTTP {e.status}\n"
                                      f"已降速到 {tag_interval(name)/1000:.0f}s 一次")
            else:
                log(f"[错误] {name}: {e} ({ms} ms)")
            return

        ms = int((time.time() - t0) * 1000)
        prev_last = hist.last(name)
        new, total, gone = hist.observe(name, res["items"])
        with state_lock:
            s["primed"] = True
            s["done"] += 1
            empty_run = 0
            if not res["items"]:
                s["empty"] += 1
                empty_run = s["empty"]
            else:
                s["empty"] = 0
            if s["backoff"] > 1.0 and res["items"]:
                s["backoff"] = max(1.0, s["backoff"] * 0.75)
        with stats_lock:
            stats["requests"] += 1
            stats["ok"] += 1
            if not first:                 # 基线那一次不算「新增」
                stats["new"] += len(new)
            if not res["items"]:
                stats["empty"] += 1

        if first:
            catchup = [dict(r) for r in new
                       if prev_last and int(r.get("created") or 0) >= prev_last]
            log(f"[基线] {name}: 登记 {total} 件在售商品 "
                f"({len(res['items'])} 条/{res['pages']} 页, {ms} ms)"
                + (f" · 停跑期间新增 {len(catchup)} 件待推" if catchup else ""))
            if catchup:
                with stats_lock:
                    stats["pushes"] += 1
                with notify_lock:
                    mw_push.push_new(cfg, name, catchup, total=total,
                                     enable_toast=notify_on, subtitle="停跑期间上架")
        else:
            log(f"[抓取] {name}: {len(res['items'])} 条 新增 {len(new)} "
                f"(档案 {total} 件, {res['pages']} 页, {ms} ms) "
                f"| 下次 {tag_interval(name)/1000:.0f}s")
            if new:
                with stats_lock:
                    stats["pushes"] += 1
                with notify_lock:
                    mw_push.push_new(cfg, name, [dict(r) for r in new],
                                     total=total, enable_toast=notify_on)

        if empty_run >= empty_guard:
            with state_lock:
                s["eff"] = min(8.0, s["eff"] * 2)
                s["empty"] = 0
            log(f"[软限流] {name}: 连续 {empty_run} 次 200 但 0 条 → "
                f"间隔放大 ×{s['eff']:.0f}（{tag_interval(name)/1000:.0f}s）")
            if notify_on:
                with notify_lock:
                    mw_notify.toast("Mercari 疑似限流",
                                    f"{name} 连续 {empty_run} 次返回空结果\n"
                                    f"已放慢到 {tag_interval(name)/1000:.0f}s 一次",
                                    duration_ms=12000, keep_s=7)
            alert("Mercari 疑似限流", f"{name}: 连续 {empty_run} 次空结果，"
                                      f"已放慢到 {tag_interval(name)/1000:.0f}s 一次")
        elif res["items"]:
            with state_lock:
                if s["eff"] > 1.0:
                    s["eff"] = max(1.0, s["eff"] * 0.75)

        if do_report:
            # 记录页是整份重写（几百 KB），所以节流：有上新立即写，否则最多 report_min_s 写一次
            with state_lock:
                last_rep = report_last.get(name, 0.0)
            if new or report_min_s <= 0 or (time.time() - last_rep) >= report_min_s:
                with state_lock:
                    report_last[name] = time.time()
                try:
                    mw_report.write_report(hist, name)
                except Exception as e:
                    log(f"[记录] {name}: HTML 生成失败 {e}")

        if a.json:
            try:
                print(json.dumps({"t": int(time.time()), "tag": name,
                                  "items": len(res["items"]), "new": len(new),
                                  "total": total, "ms": ms,
                                  "next_s": round(tag_interval(name) / 1000.0, 1)},
                                 ensure_ascii=False), flush=True)
            except Exception:
                pass

    def s_eff_gt_one(name):
        with state_lock:
            return states[name]["eff"] > 1.0

    def worker():
        while not stop_evt.is_set():
            name = sched.pop_due(1.0)
            if name is False:
                return
            if name is None:
                continue
            if name not in states:      # 配置里被删掉的 tag，堆里的残留条目直接丢
                continue
            try:
                do_fetch(name)
            except Exception as e:
                log(f"[异常] {name}: {e!r}")
            with state_lock:
                s = states[name]
                finished = s["done"]
            if rounds_needed and finished >= rounds_needed:
                with state_lock:
                    all_done = all(states[n]["done"] >= rounds_needed for n, _ in specs)
                if all_done:
                    stop_evt.set()
                    sched.stop()
                    return
            else:
                jitter = 1 + random.uniform(-0.1, 0.1)
                sched.push(time.time() + tag_interval(name) / 1000.0 * jitter, name)

    threads = [threading.Thread(target=worker, daemon=True, name=f"w{i}")
               for i in range(workers)]
    for t in threads:
        t.start()

    # ---- config.ini 热重载：改 tag / 周期 / 限速都不用重启
    def cfg_mtime():
        try:
            return os.path.getmtime(a.config)
        except OSError:
            return 0

    def config_watcher():
        nonlocal page_size, pages, baseline_pages, empty_guard, do_report, report_min_s
        last = cfg_mtime()
        while not stop_evt.is_set():
            time.sleep(2.0)
            m = cfg_mtime()
            if not m or m == last:
                continue
            last = m
            try:
                new_cfg, new_raw = load_config(a.config)
            except Exception as e:
                log(f"[配置] 解析失败，保持原配置: {e}")
                continue
            if a.tag:
                new_raw = a.tag
            new_specs = parse_specs(new_cfg, new_raw)
            if not new_specs:
                log("[配置] tags 为空，忽略这次修改")
                continue
            old_names = set(states.keys())
            new_names = {n for n, _ in new_specs}
            added = [n for n in new_names - old_names]
            removed = [n for n in old_names - new_names]
            with state_lock:
                for n, ms in new_specs:
                    if n in states:
                        if states[n]["interval"] != ms:
                            states[n]["interval"] = ms
                    else:
                        states[n] = {"interval": ms, "eff": 1.0,
                                     "primed": hist.last(n) > 0, "done": 0,
                                     "empty": 0, "backoff": 1.0}
                for n in removed:
                    states.pop(n, None)
            page_size = int(new_cfg["page_size"])
            pages = int(new_cfg["pages"])
            baseline_pages = int(new_cfg["baseline_pages"])
            empty_guard = max(1, int(new_cfg["empty_guard"]))
            do_report = (new_cfg.get("auto_report", "1") == "1") and not a.no_report
            report_min_s = max(0.0, float(new_cfg.get("report_min_interval_ms", "60000")) / 1000.0)
            pacer.set_rate(float(new_cfg["max_rps"]))
            for n in added:
                sched.push(time.time(), n)
            log(f"[配置] 已重载 tags={len(new_specs)} 个, max_rps={new_cfg['max_rps']}"
                + (f", 新增={added}" if added else "")
                + (f", 移除={removed}" if removed else "")
                + f", page_size={page_size}")
            freq = " | ".join(f"{n}={ms/1000:.0f}s" for n, ms in new_specs[:8])
            log(f"[频率] {freq}" + (" …" if len(new_specs) > 8 else ""))

    watcher = threading.Thread(target=config_watcher, daemon=True, name="cfg")
    watcher.start()

    try:
        while any(t.is_alive() for t in threads):
            time.sleep(0.5)
    except KeyboardInterrupt:
        log("[停止] 收到 Ctrl+C")
        stop_evt.set()
        sched.stop()
    finally:
        elapsed = max(1e-6, time.time() - start)
        log(f"[退出] {stats['requests']} 次请求 ({stats['requests']/elapsed:.2f} req/s 平均), "
            f"成功 {stats['ok']}, 新增 {stats['new']}, 推送 {stats['pushes']} 次, "
            f"空结果 {stats['empty']}, 限流 {stats['limited']}, 错误 {stats['errors']}")
        log(f"[存储] 追加 {hist.stats['appended_lines']} 行日志, 压实 {hist.stats['compactions']} 次"
            f"（快照只在压实/手动 sync 时重写）")
        client.close()
        log.close()
        if lock is not None:
            try:
                lock.close()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = sys.stdout
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(main())
