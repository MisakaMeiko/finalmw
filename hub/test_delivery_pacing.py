#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下发节奏测试：抓取共享一次，**下发按每个 userid 自己绑定的频率**。

两段式语义：
    抓取：tag 有多人订阅时按最快者的 scan_interval 抓一次（共享）
    下发：每条新品按「接收者自己的 scan_interval」算出 due_at，
          due_at 之前 lease 拿不到；同一窗口内的多件共用 due_at，
          adapter 到点后**一件一张卡**发出去（`test_card_delivery.py` 验卡片形态）。

跑法：
    python -m unittest test_delivery_pacing -v
"""

import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import perms                              # noqa: E402
from reliable_store import ReliableStore  # noqa: E402

CH = "bridge"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ReliableStore(os.path.join(self.tmp.name, "pace.db"))
        self.uid = self.store.create_user("alice")
        perms.grant(self.store, "alice", days=30, max_tags=5, scan_interval=60)
        code, _ = self.store.issue_code(self.uid)
        self.store.redeem_code(code, CH, "u-alice")
        self.store.add_tag(self.uid, "表")

    def tearDown(self):
        self.tmp.cleanup()

    def feed(self, items, default_scan=30):
        """喂一次抓取结果（第一次只建基线，不推送）。"""
        return self.store.observe_and_enqueue("表", items, [self.uid],
                                              default_scan=default_scan)

    def rows(self):
        with self.store._conn() as c:
            return [dict(r) for r in c.execute(
                "SELECT id,tag,item_id,state,due_at,sent_at FROM outbox ORDER BY id")]

    def lease(self):
        return self.store.lease(CH, "u-alice")


class TestDeliveryPacing(Base):
    def test_first_item_is_due_immediately(self):
        self.feed([{"id": "a"}])                       # 建基线
        self.assertEqual(self.rows(), [])
        self.feed([{"id": "a"}, {"id": "b"}])          # b 是新品
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertLessEqual(rows[0]["due_at"], time.time() + 1)
        self.assertEqual(len(self.lease()), 1)

    def test_second_item_waits_for_user_interval(self):
        self.feed([{"id": "a"}])
        self.feed([{"id": "a"}, {"id": "b"}])
        got = self.lease()
        self.assertEqual(len(got), 1)
        self.store.ack(CH, "u-alice", got[0]["id"], got[0]["receipt"], True)

        self.feed([{"id": "a"}, {"id": "b"}, {"id": "c"}])   # c 是新的一件
        rows = [r for r in self.rows() if r["item_id"] == "c"]
        self.assertEqual(len(rows), 1)
        sent = [r for r in self.rows() if r["item_id"] == "b"][0]["sent_at"]
        self.assertAlmostEqual(rows[0]["due_at"] - sent, 60, delta=2)
        self.assertEqual(self.lease(), [])                    # 还没到点，拿不到

    def test_fast_user_gets_five_seconds(self):
        perms.set_scan_interval(self.store, "alice", 5)
        self.feed([{"id": "a"}])
        self.feed([{"id": "a"}, {"id": "b"}])
        got = self.lease()
        self.store.ack(CH, "u-alice", got[0]["id"], got[0]["receipt"], True)
        self.feed([{"id": "a"}, {"id": "b"}, {"id": "c"}])
        row = [r for r in self.rows() if r["item_id"] == "c"][0]
        sent = [r for r in self.rows() if r["item_id"] == "b"][0]["sent_at"]
        self.assertAlmostEqual(row["due_at"] - sent, 5, delta=2)

    def test_batch_shares_one_due_at(self):
        self.feed([{"id": "a"}])
        self.feed([{"id": "a"}, {"id": "b"}])
        got = self.lease()
        self.store.ack(CH, "u-alice", got[0]["id"], got[0]["receipt"], True)
        # 同一窗口连来两件
        self.feed([{"id": "a"}, {"id": "b"}, {"id": "c"}, {"id": "d"}])
        rows = [r for r in self.rows() if r["item_id"] in ("c", "d")]
        self.assertEqual(len(rows), 2)
        self.assertAlmostEqual(rows[0]["due_at"], rows[1]["due_at"], delta=0.01)

    def test_default_scan_used_when_unset(self):
        perms.set_scan_interval(self.store, "alice", 0)     # 用默认
        self.feed([{"id": "a"}])
        self.feed([{"id": "a"}, {"id": "b"}])
        got = self.lease()
        self.store.ack(CH, "u-alice", got[0]["id"], got[0]["receipt"], True)
        self.feed([{"id": "a"}, {"id": "b"}, {"id": "c"}])
        row = [r for r in self.rows() if r["item_id"] == "c"][0]
        sent = [r for r in self.rows() if r["item_id"] == "b"][0]["sent_at"]
        self.assertAlmostEqual(row["due_at"] - sent, 30, delta=2)

    def test_lease_ignores_future_rows(self):
        self.feed([{"id": "a"}])
        self.feed([{"id": "a"}, {"id": "b"}])
        got = self.lease()
        self.store.ack(CH, "u-alice", got[0]["id"], got[0]["receipt"], True)
        self.feed([{"id": "a"}, {"id": "b"}, {"id": "c"}])
        for _ in range(3):
            self.assertEqual(self.lease(), [])

    def test_retry_bypasses_due_window(self):
        """发送失败的行重试只看 next_at，不该再被下发窗口卡住。"""
        self.feed([{"id": "a"}])
        self.feed([{"id": "a"}, {"id": "b"}])
        got = self.lease()
        self.store.ack(CH, "u-alice", got[0]["id"], got[0]["receipt"], False, "boom")
        with self.store._tx() as c:                     # 把退避压到 0，模拟时间已到
            c.execute("UPDATE outbox SET next_at=0 WHERE id=?", (got[0]["id"],))
        self.assertEqual(len(self.lease()), 1)


class TestFreshnessGate(Base):
    """老商品不该被当成新品推送（重新上架 / 改价 / 审核解除都会让它重新出现在结果里）。"""

    def setUp(self):
        super().setUp()
        self.feed([{"id": "base"}])          # 建基线

    def test_old_item_is_skipped(self):
        old = {"id": "old1", "created": int((time.time() - 30 * 86400) * 1000)}
        fresh = {"id": "new1", "created": int(time.time() * 1000)}
        n, stale = self.store.observe_and_enqueue(
            "表", [{"id": "base"}, old, fresh], [self.uid],
            default_scan=30, max_age_sec=24 * 3600)
        self.assertEqual(n, 1)
        self.assertEqual(stale, 1)
        self.assertEqual([r["item_id"] for r in self.rows()], ["new1"])

    def test_old_item_still_marked_seen(self):
        old = {"id": "old2", "created": int((time.time() - 3 * 86400) * 1000)}
        self.store.observe_and_enqueue("表", [{"id": "base"}, old], [self.uid],
                                       default_scan=30, max_age_sec=24 * 3600)
        with self.store._conn() as c:
            seen = c.execute("SELECT 1 FROM scraped_items WHERE tag='表' AND item_id='old2'").fetchone()
        self.assertIsNotNone(seen)            # 不推送，但记住它，下轮不再纠结

    def test_missing_created_is_fresh(self):
        n, stale = self.store.observe_and_enqueue(
            "表", [{"id": "base"}, {"id": "nocreated"}], [self.uid],
            default_scan=30, max_age_sec=24 * 3600)
        self.assertEqual((n, stale), (1, 0))

    def test_gate_can_be_disabled(self):
        old = {"id": "old3", "created": int((time.time() - 400 * 86400) * 1000)}
        n, stale = self.store.observe_and_enqueue(
            "表", [{"id": "base"}, old], [self.uid],
            default_scan=30, max_age_sec=None)     # 0/None = 关闭
        self.assertEqual((n, stale), (1, 0))

    def test_epoch_seconds_accepted(self):
        old = {"id": "old4", "created": int(time.time() - 100 * 86400)}   # 秒而不是毫秒
        n, stale = self.store.observe_and_enqueue(
            "表", [{"id": "base"}, old], [self.uid],
            default_scan=30, max_age_sec=24 * 3600)
        self.assertEqual((n, stale), (0, 1))


if __name__ == "__main__":
    unittest.main(verbosity=2)
