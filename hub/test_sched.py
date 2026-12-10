#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""调度层测试：分层频率、预算上限、优先级、并发限速、配额推导。

跑法（mercari_watch 目录下）：
    python -m unittest discover -s hub -p test_sched.py -v
"""

import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import sched as mw_sched                 # noqa: E402


class TestFreq(unittest.TestCase):
    """频率只来自用户绑定的 scan_interval；没有"按订阅人数分档"。"""

    def test_user_value_is_used_as_is(self):
        self.assertEqual(mw_sched.freq_for(5), 5)
        self.assertEqual(mw_sched.freq_for(120), 120)

    def test_zero_or_none_uses_global_default(self):
        self.assertEqual(mw_sched.freq_for(0), mw_sched.DEFAULT_SCAN)
        self.assertEqual(mw_sched.freq_for(None), mw_sched.DEFAULT_SCAN)
        self.assertEqual(mw_sched.freq_for(0, default=90), 90)

    def test_no_subscriber_count_logic(self):
        # 无论"订阅人数"填多少，都不会改变结果（该参数已不存在）
        self.assertEqual(mw_sched.freq_for(7), 7)


class TestQuota(unittest.TestCase):
    def test_per_min_matches_interval(self):
        self.assertEqual(mw_sched.quota_for(30)[0], 2)
        self.assertEqual(mw_sched.quota_for(15)[0], 4)
        self.assertEqual(mw_sched.quota_for(8)[0], 8)
        self.assertEqual(mw_sched.quota_for(3)[0], 20)

    def test_total_matches_days(self):
        per_min, total = mw_sched.quota_for(30, days=30, tags=1)
        self.assertEqual(total, 86400)
        per_min, total = mw_sched.quota_for(60, days=30, tags=2)
        self.assertEqual(total, 43200 * 2)

    def test_old_default_would_die_in_two_days(self):
        # 默认 5000 额度 + 30s 刷新 → 不到两天耗尽，说明配额必须按 R 推导
        _, total_one_month = mw_sched.quota_for(30, days=30, tags=1)
        self.assertGreater(total_one_month, 5000 * 10)


class TestPickDue(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = mw_sched.TagState(os.path.join(self.tmp.name, "tag_state.json"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_fresh_tag_not_due(self):
        now = 1_000_000
        self.state.mark("hot", now)
        plan = {"hot": ["u1", "u2", "u3", "u4", "u5"]}
        self.assertEqual(mw_sched.pick_due(plan, self.state, 10, now, default=30), [])
        # 该 tag 的订阅者设了 8 秒 → 过 8 秒就到点（人数不参与计算）
        due = mw_sched.pick_due(plan, self.state, 10, now + 8,
                                intervals={"hot": 8}, default=30)
        self.assertEqual([d["tag"] for d in due], ["hot"])

    def test_budget_is_hard_cap(self):
        now = 1_000_000
        plan = {f"t{i}": ["u1"] for i in range(300)}
        due = mw_sched.pick_due(plan, self.state, 120, now)
        self.assertEqual(len(due), 120)

    def test_hot_tags_win_when_starved(self):
        now = 1_000_000
        plan = {f"cold{i}": ["u1"] for i in range(50)}
        plan["hot"] = [f"u{i}" for i in range(5)]
        # 冷门 60s 档刚好到点，热门 8s 档已超期很久
        for tag in plan:
            self.state.mark(tag, now - 65)
        self.state.mark("hot", now - 600)
        due = mw_sched.pick_due(plan, self.state, 1, now)
        self.assertEqual(due[0]["tag"], "hot")

    def test_priority_by_overdue_then_subs(self):
        now = 1_000_000
        self.state.mark("a", now - 200)   # 1 个订阅，60s 档 → 超期 3.3 倍
        self.state.mark("b", now - 200)   # 5 个订阅，8s 档 → 超期 25 倍
        plan = {"a": ["u1"], "b": ["u1", "u2", "u3", "u4", "u5"]}
        due = mw_sched.pick_due(plan, self.state, 2, now)
        self.assertEqual([d["tag"] for d in due], ["b", "a"])

    def test_state_roundtrip_and_prune(self):
        self.state.mark("keep", 123)
        self.state.mark("drop", 456)
        self.state.save()
        again = mw_sched.TagState(self.state.path)
        self.assertEqual(again.last("keep"), 123)
        self.assertEqual(again.prune({"keep"}), 1)
        again.save()
        third = mw_sched.TagState(self.state.path)
        self.assertEqual(third.last("drop"), 0)


class TestRunner(unittest.TestCase):
    def test_serial_mode(self):
        r = mw_sched.Runner(max_rps=0, workers=1)
        out = r.map(lambda x: x * 2, [1, 2, 3])
        self.assertEqual([v for _, v in out], [2, 4, 6])
        r.close()

    def test_exception_does_not_kill_batch(self):
        def boom(x):
            if x == 2:
                raise RuntimeError("boom")
            return x

        r = mw_sched.Runner(max_rps=0, workers=3)
        out = dict(r.map(boom, [1, 2, 3]))
        self.assertEqual(out[1], 1)
        self.assertIsInstance(out[2], RuntimeError)
        self.assertEqual(out[3], 3)
        r.close()

    def test_rate_limit_is_respected(self):
        # 4 rps → 5 个任务至少要 1 秒（第 5 个排到 1s 之后）
        r = mw_sched.Runner(max_rps=4, workers=4)
        t0 = time.time()
        r.map(lambda x: x, list(range(5)))
        elapsed = time.time() - t0
        r.close()
        self.assertGreater(elapsed, 0.9)
        self.assertLess(elapsed, 3.0)


class TestExplain(unittest.TestCase):
    def test_counts(self):
        with tempfile.TemporaryDirectory() as d:
            st = mw_sched.TagState(os.path.join(d, "s.json"))
            now = 1_000_000
            st.mark("a", now - 100)
            plan = {"a": ["u1"], "b": ["u1", "u2"]}
            info = mw_sched.explain(plan, st, 10, now)
            self.assertEqual(info["tags"], 2)
            self.assertEqual(info["due"], 2)
            self.assertEqual(info["planned"], 2)


class TestPerUserInterval(unittest.TestCase):
    """用户级检测频率：只认订阅者身上绑定的值，不看订阅人数。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = mw_sched.TagState(os.path.join(self.tmp.name, "s.json"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_user_interval_drives_the_tag(self):
        now = 1_000_000
        self.state.mark("t", now - 12)
        plan = {"t": ["u1"]}
        # 没设频率 → 走全局默认 60，12 秒还没到
        self.assertEqual(mw_sched.pick_due(plan, self.state, 5, now, default=60), [])
        # 设了 10 秒 → 立刻该抓
        due = mw_sched.pick_due(plan, self.state, 5, now,
                                intervals={"t": 10}, default=60)
        self.assertEqual([d["tag"] for d in due], ["t"])
        self.assertEqual(due[0]["freq"], 10)

    def test_subscriber_count_no_longer_matters(self):
        now = 1_000_000
        self.state.mark("t", now - 9)
        one = mw_sched.pick_due({"t": ["u1"]}, self.state, 5, now,
                                intervals={"t": 8})
        many = mw_sched.pick_due({"t": ["u1", "u2", "u3", "u4", "u5"]},
                                 self.state, 5, now, intervals={"t": 8})
        self.assertEqual(one[0]["freq"], many[0]["freq"])

    def test_zero_means_default(self):
        now = 1_000_000
        self.state.mark("t", now - 30)
        plan = {"t": ["u1"]}
        self.assertEqual(mw_sched.pick_due(plan, self.state, 5, now,
                                           intervals={"t": 0}, default=60), [])
        self.assertEqual(len(mw_sched.pick_due(plan, self.state, 5, now,
                                               intervals={"t": 0}, default=30)), 1)

    def test_interval_still_respects_budget(self):
        now = 1_000_000
        plan = {f"t{i}": ["u1"] for i in range(10)}    # 全部 5s 加急
        due = mw_sched.pick_due(plan, self.state, 3, now,
                                intervals={t: 5 for t in plan})
        self.assertEqual(len(due), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
