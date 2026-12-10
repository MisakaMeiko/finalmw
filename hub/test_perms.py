#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""权限库 / 判定 / Bot 路由 / 桥梁协议的集成测试。

跑法（在 mercari_watch 目录下）：
    python -m unittest discover -s hub -p test_perms.py -v

覆盖的核心承诺：
    1. 绑定码一次性、可撤销、可过期，且一个微信号只能绑一个账号
    2. 期限改动**在线立即生效**（缩短立刻拦，续期立刻放）
    3. 到期后抓取调度那份名单里不再出现该用户（旧 plan() 的漏洞）
    4. 每次权限变更都留审计
    5. 桥梁签名窗口校验
"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import bot_commands                      # noqa: E402
import bridge                            # noqa: E402
import perms                             # noqa: E402
from db import Store                     # noqa: E402

CH = "wecom_kf"


def mk_store(tmp):
    return Store(os.path.join(tmp, "perms.db"))


def inbound(uid, text, channel=CH, msg_id=""):
    return bridge.Inbound(channel=channel, uid=uid, text=text, msg_id=msg_id)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = mk_store(self.tmp.name)
        self.uid = "wm_test_uid_001"
        self.store.create_user("alice")

    def tearDown(self):
        self.tmp.cleanup()

    def grant_and_bind(self, days=30, max_tags=2):
        perms.grant(self.store, "alice", days=days, max_tags=max_tags)
        code, _ = self.store.issue_code(self.store.user_by_name("alice")["id"])
        ok, msg, info = self.store.redeem_code(code, CH, self.uid)
        self.assertTrue(ok, msg)
        return code, info

    def say(self, text, uid=None):
        return bot_commands.dispatch(self.store, inbound(uid or self.uid, text))


class TestBind(Base):
    def test_bind_then_add(self):
        self.grant_and_bind(max_tags=2)
        r = self.say("/add 園田智代子,genshin")
        self.assertIn("已添加 2 个 tag", r)
        self.assertIn("当前 2/2", r)
        r = self.say("/add 第三个")
        self.assertIn("名额是 2", r)

    def test_code_is_one_shot(self):
        self.grant_and_bind()
        code = self.store.list_codes()[0]
        self.assertIsNotNone(code["used_at"])
        ok, msg, _ = self.store.redeem_code("AAAA-BBBB-CCCC-DDDD", CH, "wm_other")
        self.assertFalse(ok)

    def test_unbound_user_gets_bind_prompt(self):
        r = self.say("/add foo", uid="wm_unknown")
        self.assertIn("/bind", r)

    def test_uid_cannot_bind_two_accounts(self):
        self.grant_and_bind()
        self.store.create_user("bob")
        perms.grant(self.store, "bob", days=10)
        code2, _ = self.store.issue_code(self.store.user_by_name("bob")["id"])
        ok, msg, _ = self.store.redeem_code(code2, CH, self.uid)
        self.assertFalse(ok)
        self.assertIn("其他账号", msg)

    def test_reissue_revokes_old_code(self):
        self.store.create_user("carol")
        perms.grant(self.store, "carol", days=5)
        cid = self.store.user_by_name("carol")["id"]
        c1, _ = self.store.issue_code(cid)
        c2, _ = self.store.issue_code(cid)
        ok, msg, _ = self.store.redeem_code(c1, CH, "wm_carol")
        self.assertFalse(ok)
        self.assertIn("撤销", msg)
        ok, msg, _ = self.store.redeem_code(c2, CH, "wm_carol")
        self.assertTrue(ok, msg)

    def test_expired_code_rejected(self):
        self.store.create_user("dave")
        perms.grant(self.store, "dave", days=5)
        c, _ = self.store.issue_code(self.store.user_by_name("dave")["id"], ttl_sec=-1)
        ok, msg, _ = self.store.redeem_code(c, CH, "wm_dave")
        self.assertFalse(ok)
        self.assertIn("过期", msg)

    def test_concurrent_redeem_once(self):
        self.store.create_user("eve")
        perms.grant(self.store, "eve", days=5)
        c, _ = self.store.issue_code(self.store.user_by_name("eve")["id"])
        results = []

        def go(i):
            results.append(self.store.redeem_code(c, CH, f"wm_eve_{i}")[0])

        ts = [threading.Thread(target=go, args=(i,)) for i in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(results.count(True), 1, results)


class TestExpireControl(Base):
    def test_shorten_takes_effect_immediately(self):
        self.grant_and_bind(days=30, max_tags=3)
        self.assertIn("已添加", self.say("/add a"))
        perms.set_expire(self.store, "alice", int(time.time()) - 10, reason="测试缩短")
        r = self.say("/add b")
        self.assertIn("已到期", r)
        self.assertNotIn("已添加", r)
        # 到期后仍允许查状态（只读命令不受期限影响）
        r = self.say("/status")
        self.assertIn("账号 alice", r)
        self.assertIn("到期", r)

    def test_renew_restores_without_rebind(self):
        self.grant_and_bind(days=30, max_tags=3)
        self.say("/add a")
        perms.set_expire(self.store, "alice", int(time.time()) - 10)
        self.assertIn("已到期", self.say("/add b"))
        perms.renew(self.store, "alice", days=7)
        r = self.say("/add b")
        self.assertIn("已添加", r)
        self.assertIn("a", r)
        self.assertIn("b", r)

    def test_renew_from_now_when_already_expired(self):
        self.grant_and_bind(days=1)
        perms.set_expire(self.store, "alice", int(time.time()) - 86400 * 100)
        sub = perms.renew(self.store, "alice", days=5)
        self.assertGreater(sub["expire_at"], int(time.time()) + 4 * 86400)

    def test_renew_stacks_on_remaining_time(self):
        self.grant_and_bind(days=10)
        before = self.store.sub(self.store.user_by_name("alice")["id"])["expire_at"]
        after = perms.renew(self.store, "alice", days=10)["expire_at"]
        self.assertAlmostEqual(after - before, 10 * 86400, delta=2)

    def test_suspend_and_resume(self):
        self.grant_and_bind()
        perms.suspend(self.store, "alice")
        self.assertIn("暂停", self.say("/add x"))
        perms.resume(self.store, "alice")
        self.assertIn("已添加", self.say("/add x"))

    def test_revoke_is_terminal(self):
        self.grant_and_bind()
        perms.revoke(self.store, "alice")
        self.assertIn("停用", self.say("/add x"))
        with self.assertRaises(ValueError):
            perms.resume(self.store, "alice")

    def test_audit_records_every_change(self):
        self.grant_and_bind(days=30)
        uid = self.store.user_by_name("alice")["id"]
        perms.set_expire(self.store, "alice", int(time.time()) + 3600, reason="缩短到1小时")
        rows = self.store.audit(uid)
        fields = [r["field"] for r in rows]
        self.assertIn("expire_at", fields)
        self.assertTrue(any("缩短到1小时" in (r["reason"] or "") for r in rows))

    def test_scrape_plan_excludes_expired(self):
        self.grant_and_bind(days=30)
        self.say("/add keepme")
        self.assertEqual(len(perms.scrape_eligible(self.store)), 1)
        perms.set_expire(self.store, "alice", int(time.time()) - 1)
        self.assertEqual(perms.scrape_eligible(self.store), [])
        perms.renew(self.store, "alice", days=3)
        plan = perms.scrape_eligible(self.store)
        self.assertEqual(len(plan), 1)
        self.assertIn("keepme", plan[0]["tags"])

    def test_grace_period(self):
        self.grant_and_bind(days=30)
        uid = self.store.user_by_name("alice")["id"]
        now = int(time.time())
        self.store.set_sub(uid, now - 10, max_tags=2, grace_sec=3600)
        self.assertEqual(perms.sub_state(self.store.sub(uid)), "ok")
        self.store.set_sub(uid, now - 7200, max_tags=2, grace_sec=3600)
        self.assertEqual(perms.sub_state(self.store.sub(uid)), "expired")


class TestBridge(Base):
    SECRET = "test-bridge-secret"

    def test_sign_verify_roundtrip(self):
        body = json.dumps({"uid": "u1", "text": "/status"}).encode()
        ts = int(time.time())
        sig = bridge.sign(body, ts, self.SECRET)
        ok, why = bridge.verify(body, ts, sig, self.SECRET)
        self.assertTrue(ok, why)

    def test_tampered_body_rejected(self):
        body = json.dumps({"uid": "u1", "text": "/status"}).encode()
        ts = int(time.time())
        sig = bridge.sign(body, ts, self.SECRET)
        bad = json.dumps({"uid": "u2", "text": "/status"}).encode()
        ok, why = bridge.verify(bad, ts, sig, self.SECRET)
        self.assertFalse(ok)

    def test_stale_timestamp_rejected(self):
        body = b'{"uid":"u1"}'
        ts = int(time.time()) - 3600
        sig = bridge.sign(body, ts, self.SECRET)
        ok, why = bridge.verify(body, ts, sig, self.SECRET)
        self.assertFalse(ok)
        self.assertIn("窗口", why)

    def test_parse_requires_uid(self):
        with self.assertRaises(bridge.BridgeError):
            bridge.parse(b'{"text":"/status"}')

    def test_parse_channel_and_cmd(self):
        ib = bridge.parse(json.dumps(
            {"channel": "wecom_kf", "uid": "wm1", "text": "/add 園田智代子,genshin"}
        ).encode())
        self.assertEqual(ib.channel, "wecom_kf")
        self.assertEqual(ib.cmd, "add")
        self.assertEqual(ib.args, "園田智代子,genshin")
        self.assertEqual(bot_commands._split_tags(ib.args), ["園田智代子", "genshin"])


class TestMisc(Base):
    def test_parse_ts_and_describe(self):
        ts = perms.parse_ts("2026-12-31 23:59")
        self.assertEqual(perms.fmt_ts(ts), "2026-12-31 23:59")

    def test_unbind_allows_new_wechat(self):
        self.grant_and_bind()
        self.store.create_user("frank")
        perms.grant(self.store, "frank", days=5)
        perms.unbind(self.store, "alice")
        code, _ = self.store.issue_code(self.store.user_by_name("alice")["id"])
        ok, msg, _ = self.store.redeem_code(code, CH, "wm_new_phone")
        self.assertTrue(ok, msg)

    def test_del_and_list(self):
        self.grant_and_bind(max_tags=3)
        self.say("/add a,b")
        self.assertIn("已删除 1", self.say("/del a"))
        self.assertIn("b", self.say("/list"))


class TestScanInterval(Base):
    """检测频率：开通时设定、随时改、留审计、不影响期限。"""

    def test_grant_sets_interval(self):
        perms.grant(self.store, "alice", days=30, scan_interval=15)
        uid = self.store.user_by_name("alice")["id"]
        self.assertEqual(self.store.sub(uid)["scan_interval"], 15)

    def test_set_interval_keeps_other_fields(self):
        perms.grant(self.store, "alice", days=30, max_tags=5)
        uid = self.store.user_by_name("alice")["id"]
        before = self.store.sub(uid)
        after = perms.set_scan_interval(self.store, "alice", 20)
        self.assertEqual(after["expire_at"], before["expire_at"])
        self.assertEqual(after["max_tags"], 5)
        self.assertEqual(after["status"], before["status"])
        self.assertEqual(after["scan_interval"], 20)

    def test_interval_change_is_audited(self):
        perms.grant(self.store, "alice", days=30)
        uid = self.store.user_by_name("alice")["id"]
        perms.set_scan_interval(self.store, "alice", 25, reason="加急试跑")
        rows = self.store.audit(uid)
        self.assertTrue(any(r["field"] == "scan_interval" and "加急试跑" in (r["reason"] or "")
                            for r in rows), rows)

    def test_interval_does_not_revive_expired(self):
        perms.grant(self.store, "alice", days=1)
        perms.set_expire(self.store, "alice", int(time.time()) - 10)
        sub = perms.set_scan_interval(self.store, "alice", 15)
        self.assertEqual(perms.sub_state(sub), "expired")

    def test_floor_rejected(self):
        perms.grant(self.store, "alice", days=30)
        with self.assertRaises(ValueError):
            perms.set_scan_interval(self.store, "alice", 1)

    def test_parse_secs(self):
        self.assertEqual(perms.parse_secs("30"), 30)
        self.assertEqual(perms.parse_secs("30s"), 30)
        self.assertEqual(perms.parse_secs("2m"), 120)
        self.assertEqual(perms.parse_secs("1h"), 3600)
        self.assertEqual(perms.parse_secs("auto"), 0)
        self.assertEqual(perms.parse_secs(""), 0)
        with self.assertRaises(ValueError):
            perms.parse_secs("1")
        with self.assertRaises(ValueError):
            perms.parse_secs("abc")

    def test_describe_shows_speed(self):
        perms.grant(self.store, "alice", days=30, scan_interval=15)
        uid = self.store.user_by_name("alice")["id"]
        line = perms.describe(self.store.user(uid), self.store.sub(uid))
        self.assertIn("刷新 15 秒", line)


class TestTagIntervalAggregation(Base):
    """同一 tag 多人订阅：取最快的那个 userid 绑定的频率；都没设 → 全局默认。"""

    def setUp(self):
        super().setUp()
        self.store.create_user("bob")
        perms.grant(self.store, "bob", days=30, max_tags=5, scan_interval=0)
        self.a = self.store.user_by_name("alice")["id"]
        self.b = self.store.user_by_name("bob")["id"]

    def test_fastest_subscriber_wins(self):
        perms.grant(self.store, "alice", days=30, scan_interval=5)
        iv = self.store.tag_intervals({"同词": [self.a, self.b]}, default=30)
        self.assertEqual(iv["同词"], 5)

    def test_default_when_none_set(self):
        perms.grant(self.store, "alice", days=30, scan_interval=0)
        iv = self.store.tag_intervals({"同词": [self.a, self.b]}, default=30)
        self.assertEqual(iv["同词"], 30)

    def test_slow_subscriber_does_not_slow_others(self):
        perms.grant(self.store, "alice", days=30, scan_interval=600)
        iv = self.store.tag_intervals({"同词": [self.a, self.b]}, default=30)
        self.assertEqual(iv["同词"], 30)     # bob 没设，走默认 30，不被 600 拖慢


if __name__ == "__main__":
    unittest.main(verbosity=2)
