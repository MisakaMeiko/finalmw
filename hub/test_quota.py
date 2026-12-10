#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""请求额度（req_total / req_per_min）调控测试。

覆盖：
    · 额度是 NULL = 不限（默认状态不会莫名停抓）
    · 设了总额度后，抓到上限就 charge 失败（= 停止抓取）
    · 把额度调大，立刻恢复（不用重启服务）
    · --reset 清零已用次数（额度重新灌满）
    · 每分钟上限按 60 秒滑动窗口生效
    · set_quota 不动期限 / 名额 / 检测频率
    · 命令行 `perm_admin.py quota` 能改（端到端走 CLI）

跑法（hub/ 下）：
    python -m unittest test_quota -v
"""

import os
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import perms                              # noqa: E402
from reliable_store import ReliableStore  # noqa: E402


def mk_store(tmp):
    return ReliableStore(os.path.join(tmp, "quota.db"))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = mk_store(self.tmp.name)
        self.uid = self.store.create_user("alice")
        perms.grant(self.store, "alice", days=30, max_tags=2)

    def tearDown(self):
        self.tmp.cleanup()


class TestQuota(Base):
    def test_default_is_unlimited(self):
        sub = self.store.sub(self.uid)
        self.assertIsNone(sub["req_total"])
        self.assertIsNone(sub["req_per_min"])
        for _ in range(50):                      # 不限 = 一直能抓
            self.assertTrue(self.store.charge_user(self.uid))

    def test_total_cap_stops_scraping(self):
        perms.set_quota(self.store, "alice", req_total=3)
        got = [self.store.charge_user(self.uid) for _ in range(5)]
        self.assertEqual(got, [True, True, True, False, False])

    def test_raise_limit_takes_effect_immediately(self):
        perms.set_quota(self.store, "alice", req_total=2)
        self.store.charge_user(self.uid)
        self.store.charge_user(self.uid)
        self.assertFalse(self.store.charge_user(self.uid))
        perms.set_quota(self.store, "alice", req_total=10)   # 调大
        self.assertTrue(self.store.charge_user(self.uid))    # 立刻能继续

    def test_reset_refills_quota(self):
        perms.set_quota(self.store, "alice", req_total=2)
        self.store.charge_user(self.uid)
        self.store.charge_user(self.uid)
        self.assertFalse(self.store.charge_user(self.uid))
        perms.set_quota(self.store, "alice", reset_used=True)  # 只清零，额度不变
        self.assertTrue(self.store.charge_user(self.uid))

    def test_per_minute_window(self):
        perms.set_quota(self.store, "alice", req_per_min=2)
        self.assertTrue(self.store.charge_user(self.uid))
        self.assertTrue(self.store.charge_user(self.uid))
        self.assertFalse(self.store.charge_user(self.uid))     # 这一分钟满了
        # 把窗口里的记录挪到 61 秒前，模拟"过了一分钟"
        with self.store._tx() as c:
            c.execute("UPDATE quota_usage SET at=at-61 WHERE user_id=?", (self.uid,))
        self.assertTrue(self.store.charge_user(self.uid))

    def test_unlimited_token(self):
        p = perms.parse_quota
        self.assertIsNone(p("unlimited"))
        self.assertIsNone(p("不限" if False else "none"))
        self.assertIsNone(p("0"))
        self.assertEqual(p("50000"), 50000)
        self.assertEqual(p(120), 120)
        with self.assertRaises(ValueError):
            p("-5")
        with self.assertRaises(ValueError):
            p("很多")

    def test_other_fields_untouched(self):
        before = dict(self.store.sub(self.uid))
        perms.set_scan_interval(self.store, "alice", 15)
        before = dict(self.store.sub(self.uid))
        perms.set_quota(self.store, "alice", req_total=999, req_per_min=60)
        after = dict(self.store.sub(self.uid))
        self.assertEqual(after["expire_at"], before["expire_at"])
        self.assertEqual(after["max_tags"], before["max_tags"])
        self.assertEqual(after["scan_interval"], before["scan_interval"])
        self.assertEqual(after["status"], before["status"])
        self.assertEqual((after["req_total"], after["req_per_min"]), (999, 60))

    def test_describe_shows_quota(self):
        perms.set_quota(self.store, "alice", req_total=5000, req_per_min=120)
        line = perms.describe(self.store.user_by_name("alice"), self.store.sub(self.uid))
        self.assertIn("5,000", line)
        self.assertIn("120/分", line)
        self.assertEqual(perms.fmt_quota({"req_total": None, "req_per_min": None}), "不限")


class TestCli(Base):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, os.path.join(HERE, "perm_admin.py"),
                               "--db", self.store.path, *args],
                              capture_output=True, text=True, timeout=60,
                              encoding="utf-8", errors="replace")

    def test_cli_quota(self):
        r = self.run_cli("quota", "alice", "--total", "50000", "--per-min", "150")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        sub = self.store.sub(self.uid)
        self.assertEqual((sub["req_total"], sub["req_per_min"]), (50000, 150))

    def test_cli_unlimited(self):
        perms.set_quota(self.store, "alice", req_total=10, req_per_min=5)
        r = self.run_cli("quota", "alice", "--total", "unlimited", "--per-min", "unlimited")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        sub = self.store.sub(self.uid)
        self.assertIsNone(sub["req_total"])
        self.assertIsNone(sub["req_per_min"])

    def test_cli_without_args_changes_nothing(self):
        r = self.run_cli("quota", "alice")
        self.assertEqual(r.returncode, 2)
        sub = self.store.sub(self.uid)
        self.assertIsNone(sub["req_total"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
