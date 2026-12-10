#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓取调度：分层刷新 + 预算分配 + 并发执行。

为什么需要它
------------
    旧 run_once() 是「for tag in plan: 同步抓」的串行循环，能撑多少用户完全
    取决于单个请求的耗时（500ms ⇒ 实际 2 rps，pacer 的 4 rps 有一半浪费）。
    加上所有 tag 都按同一个 poll_interval 刷，冷门词（1 个订阅者）和热门词
    抢同一份预算 —— 结果是热门词的延迟被冷门词拖累。

这一层的三件事
--------------
    分层：按订阅人数决定刷新间隔（人多刷新快），把预算优先给热门词
    预算：每轮最多发 max_rps × poll_interval 个请求，按「落后程度」排序取前 N 个
    并发：worker 线程池 + 全局令牌桶，让 max_rps 真正跑满而不越界

不变的东西：全局 max_rps 仍是硬上限（站点实测 4，≥6 会静默限流）。
"""

import json
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

# 检测频率只有一个来源：用户（userid）上绑定的 scan_interval。
# 没单独设过的人走这个全局默认值；**不再按订阅人数分档**。
DEFAULT_SCAN = 30
DEFAULT_FREQ = DEFAULT_SCAN   # 旧名字保留，避免外部脚本 import 报错


def freq_for(scan_interval, default=DEFAULT_SCAN):
    """用户绑定的频率 → 实际间隔。0/空表示"用全局默认"。"""
    iv = int(scan_interval or 0)
    return iv if iv > 0 else int(default)


def quota_for(interval, days=30, tags=1, min_per_min=1):
    """按刷新间隔推导配额，避免「两天就没额度」。

    返回 (req_per_min, req_total)：
        req_per_min = 每分钟实际需要的请求数
        req_total   = 整个订阅期需要的请求数
    """
    interval = max(1.0, float(interval))
    per_min = max(int(min_per_min), int(math.ceil(60.0 / interval)))
    total = int(math.ceil(86400.0 / interval)) * max(1, int(days)) * max(1, int(tags))
    return per_min, total


class TagState:
    """每个 tag 上次抓取时间。单进程写，原子替换落盘。

    没进 DB 是刻意的：它每轮都变，属于调度热状态，丢了最多重抓一轮。
    """

    def __init__(self, path):
        self.path = os.path.abspath(path)
        self._lock = threading.Lock()
        self._data = {}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                self._data = json.load(f) or {}
        except (FileNotFoundError, json.JSONDecodeError):
            self._data = {}

    def last(self, tag):
        return int(self._data.get(tag) or 0)

    def mark(self, tag, ts=None):
        with self._lock:
            self._data[tag] = int(ts if ts is not None else time.time())

    def save(self):
        with self._lock:
            tmp = self.path + ".tmp"
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._data, f)
            os.replace(tmp, self.path)

    def prune(self, alive):
        """丢掉已经没人订阅的 tag，防止文件无限增长。"""
        with self._lock:
            drop = [t for t in self._data if t not in alive]
            for t in drop:
                self._data.pop(t, None)
            return len(drop)


def pick_due(plan, state, budget, now=None, intervals=None, default=DEFAULT_SCAN):
    """从 {tag: [user,...]} 里挑出这一轮该抓的 tag。

    budget：本轮最多发几个请求（= max_rps × poll_interval）
    intervals：{tag: 秒}，由订阅者各自的 scan_interval 聚合而来
               （reliable_store.tag_intervals 取最快者）。没给就用 default。
    **不再有"按订阅人数分档"这一层** —— 频率只跟 userid 上绑定的值有关。

    排序：先按「超期倍数」降序（越久没抓越优先），再按订阅人数降序。
    """
    now = int(now if now is not None else time.time())
    budget = max(0, int(budget))
    intervals = intervals or {}
    cands = []
    for tag, users in plan.items():
        freq = int(intervals.get(tag) or default)
        last = state.last(tag)
        waited = now - last
        if waited < freq:
            continue
        overdue = waited / float(freq) if freq else 1.0
        cands.append((overdue, len(users), freq, tag, users))
    cands.sort(key=lambda c: (c[0], c[1]), reverse=True)
    out = []
    for overdue, n, freq, tag, users in cands[:budget]:
        out.append({"tag": tag, "users": users, "freq": freq,
                    "waited": now - state.last(tag)})
    return out


class Runner:
    """worker 线程池 + 全局令牌桶。令牌桶保证整体不超过 max_rps。"""

    def __init__(self, max_rps=4.0, workers=6):
        self.worker_count = max(1, int(workers))
        self.max_rps = max(0.0, float(max_rps))
        self._interval = (1.0 / self.max_rps) if self.max_rps > 0 else 0.0
        self._lock = threading.Lock()
        self._next = time.time()
        self._pool = None

    def _take_token(self):
        if not self._interval:
            return
        with self._lock:
            now = time.time()
            t = max(now, self._next)
            self._next = t + self._interval
        if t > now:
            time.sleep(t - now)

    def map(self, fn, items):
        """对每个 item 执行 fn(item)，返回 (item, result|exception) 列表。

        fn 里**不要**再调 pacer —— 限速只在这一层做，避免双重限速。
        """
        if not items:
            return []
        if self.worker_count <= 1:
            out = []
            for it in items:
                self._take_token()
                out.append((it, _safe(fn, it)))
            return out

        def wrap(it):
            self._take_token()
            return it, _safe(fn, it)

        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=self.worker_count,
                                            thread_name_prefix="fetch")
        return list(self._pool.map(wrap, items))

    def close(self):
        if self._pool is not None:
            self._pool.shutdown(wait=False)
            self._pool = None


def _safe(fn, item):
    try:
        return fn(item)
    except Exception as e:                      # 任何异常都不能让整轮挂掉
        return e


def explain(plan, state, budget, now=None, intervals=None, default=DEFAULT_SCAN):
    """给管理端/日志用：这一轮为什么抓这些、跳过了什么。"""
    now = int(now if now is not None else time.time())
    intervals = intervals or {}
    rows = []
    for tag, users in sorted(plan.items(), key=lambda kv: -len(kv[1])):
        freq = int(intervals.get(tag) or default)
        waited = now - state.last(tag)
        rows.append({"tag": tag, "subs": len(users), "freq": freq,
                     "waited": waited, "due": waited >= freq})
    due_n = sum(1 for r in rows if r["due"])
    return {"budget": budget, "tags": len(rows), "due": due_n,
            "planned": min(due_n, budget), "rows": rows}
