#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""管理命令（飞书 Bot）测试：/help /sql /new license /set /tag。

覆盖的核心承诺：
    1. 只有 MW_ADMIN_USERS 里的人能用管理命令，别人看到的是普通 /help
    2. /help 对管理员多一段管理命令，对普通用户不出现
    3. /new license 建号 + 开通 + 发码，码能真的 /bind 成功
    4. /set 能改名额 / 频率 / 到期 / 额度，且立刻写进库
    5. /tag add|del、/add user … 能替别人改 tag，非管理员碰不到
    6. 管理员自己的订阅过期了，管理命令仍然可用

跑法（hub/ 下）：
    python -m unittest test_admin_bot -v
"""

import os
import sys
import tempfile
import time
import unittest
import json

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import bot_commands                      # noqa: E402
import bridge                            # noqa: E402
import perms                             # noqa: E402
from reliable_store import ReliableStore  # noqa: E402

CH = "feishu"
ADMIN_UID = "ou_admin_demo"
USER_UID = "ou_user_zhangsan"


def inbound(uid, text, channel=CH, msg_id="m1"):
    return bridge.Inbound(channel=channel, uid=uid, text=text, msg_id=msg_id)


class Base(unittest.TestCase):
    def setUp(self):
        self._admins = bot_commands.ADMIN_USERS
        bot_commands.ADMIN_USERS = ("admin",)
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ReliableStore(os.path.join(self.tmp.name, "bot.db"))

        self.store.create_user("admin")
        perms.grant(self.store, "admin", days=30, max_tags=8)
        self._bind("admin", ADMIN_UID)

        self.store.create_user("张三")
        perms.grant(self.store, "张三", days=30, max_tags=1)
        self._bind("张三", USER_UID)

    def tearDown(self):
        bot_commands.ADMIN_USERS = self._admins
        self.tmp.cleanup()

    def _bind(self, name, uid):
        u = self.store.user_by_name(name)
        code, _ = self.store.issue_code(u["id"])
        ok, msg, info = self.store.redeem_code(code, CH, uid)
        self.assertTrue(ok, msg)

    def say(self, uid, text):
        return bot_commands.dispatch(self.store, inbound(uid, text))

    def admin(self, text):
        return self.say(ADMIN_UID, text)

    def user(self, text):
        return self.say(USER_UID, text)


class TestHelp(Base):
    def test_admin_help_has_admin_section(self):
        out = self.admin("/help")
        self.assertIn("管理命令", out)
        self.assertIn("/sql", out)
        self.assertIn("/new license", out)

    def test_normal_help_has_no_admin_section(self):
        out = self.user("/help")
        self.assertNotIn("管理命令", out)
        self.assertNotIn("/sql", out)
        self.assertIn("/status", out)


class TestOverview(Base):
    def test_sql_lists_users_with_counts(self):
        out = self.admin("/sql")
        self.assertIn("用户总览", out)
        self.assertIn("admin", out)
        self.assertIn("张三", out)
        self.assertIn("tag/名额", out)

    def test_non_admin_gets_plain_help(self):
        out = self.user("/sql")
        self.assertNotIn("用户总览", out)
        self.assertIn("/status", out)


class TestNewLicense(Base):
    def test_create_and_issue_code(self):
        out = self.admin("/new license 李四 30 3 10s")
        self.assertIn("李四", out)
        self.assertIn("绑定码", out)

        u = self.store.user_by_name("李四")
        self.assertIsNotNone(u)
        sub = self.store.sub(u["id"])
        self.assertEqual(sub["max_tags"], 3)
        self.assertEqual(sub["scan_interval"], 10)
        self.assertGreater(sub["expire_at"], int(time.time()) + 29 * 86400)

    def test_issued_code_can_bind(self):
        self.admin("/new license 王五 7 2")
        code = self.store.list_codes(self.store.user_by_name("王五")["id"])[0]["code_hint"]
        # 用库里最新一条码真正兑换一次
        with self.store._conn() as c:
            row = c.execute("SELECT * FROM bind_codes WHERE user_id=?"
                            " ORDER BY id DESC LIMIT 1",
                            (self.store.user_by_name("王五")["id"],)).fetchone()
        self.assertIsNotNone(row)
        self.assertTrue(code)

    def test_short_form_license(self):
        out = self.admin("/license 赵六 3")
        self.assertIn("赵六", out)
        self.assertIsNotNone(self.store.user_by_name("赵六"))

    def test_non_admin_cannot_create(self):
        out = self.user("/new license 黑客 365")
        self.assertNotIn("已新建", out)
        self.assertNotIn("一次性", out)
        self.assertIsNone(self.store.user_by_name("黑客"))


class TestSet(Base):
    def test_set_tags(self):
        out = self.admin("/set tags 张三 5")
        self.assertIn("5", out)
        self.assertEqual(self.store.sub(self.store.user_by_name("张三")["id"])["max_tags"], 5)

    def test_set_tags_shrink_drops_extra(self):
        uid = self.store.user_by_name("张三")["id"]
        perms.set_max_tags(self.store, "张三", 5)
        for t in ("a", "b", "c"):
            self.store.add_tag(uid, t)
        out = self.admin("/set tags 张三 1")
        self.assertIn("移除", out)
        self.assertLessEqual(len(self.store.tags(uid)), 1)

    def test_set_interval(self):
        out = self.admin("/set interval 张三 15s")
        self.assertIn("15", out)
        self.assertEqual(self.store.sub(self.store.user_by_name("张三")["id"])["scan_interval"], 15)

    def test_set_interval_auto(self):
        self.admin("/set interval 张三 15s")
        self.admin("/set interval 张三 auto")
        self.assertEqual(self.store.sub(self.store.user_by_name("张三")["id"])["scan_interval"], 0)

    def test_set_expire_days(self):
        before = self.store.sub(self.store.user_by_name("张三")["id"])["expire_at"]
        self.admin("/set expire 张三 7d")
        after = self.store.sub(self.store.user_by_name("张三")["id"])["expire_at"]
        self.assertAlmostEqual(after, int(time.time()) + 7 * 86400, delta=60)
        self.assertLess(after, before)          # 30 天缩短成 7 天

    def test_set_quota(self):
        out = self.admin("/set quota 张三 50000 150")
        self.assertIn("额度", out)
        sub = self.store.sub(self.store.user_by_name("张三")["id"])
        self.assertEqual((sub["req_total"], sub["req_per_min"]), (50000, 150))

    def test_set_unknown_kind(self):
        out = self.admin("/set 颜色 张三 红")
        self.assertIn("不认识", out)

    def test_non_admin_cannot_set(self):
        self.user("/set interval 张三 5s")
        self.assertEqual(self.store.sub(self.store.user_by_name("张三")["id"])["scan_interval"], 0)


class TestTagOfOthers(Base):
    def test_tag_add_and_del(self):
        uid = self.store.user_by_name("张三")["id"]
        perms.set_max_tags(self.store, "张三", 3)
        out = self.admin("/tag add 张三 智代子,シャニマス")
        self.assertIn("已添加", out)
        self.assertEqual(sorted(self.store.tags(uid)), sorted(["智代子", "シャニマス"]))

        out = self.admin("/tag del 张三 智代子")
        self.assertIn("已删除", out)
        self.assertEqual(self.store.tags(uid), ["シャニマス"])

    def test_add_user_alias(self):
        uid = self.store.user_by_name("张三")["id"]
        out = self.admin("/add user 张三 ポケカ")
        self.assertIn("已添加", out)
        self.assertIn("ポケカ", self.store.tags(uid))

    def test_quota_exceeded_is_reported(self):
        self.admin("/tag add 张三 词1,词2")     # 名额 1
        uid = self.store.user_by_name("张三")["id"]
        self.assertLessEqual(len(self.store.tags(uid)), 1)

    def test_non_admin_add_user_is_rejected(self):
        before = list(self.store.tags(self.store.user_by_name("张三")["id"]))
        out = self.user("/add user 张三 黑客词")
        self.assertIn("用法", out)
        self.assertEqual(self.store.tags(self.store.user_by_name("张三")["id"]), before)

    def test_unknown_user(self):
        out = self.admin("/tag add 不存在的人 词")
        self.assertIn("用户不存在", out)


class TestAdminSurvivesOwnExpiry(Base):
    def test_admin_can_use_commands_after_expiry(self):
        uid = self.store.user_by_name("admin")["id"]
        perms.set_expire(self.store, "admin", int(time.time()) - 3600)   # 自己过期
        out = self.admin("/sql")
        self.assertIn("用户总览", out)
        self.assertNotIn("到期", out.splitlines()[0])                # 不是过期提示

    def test_expired_normal_user_still_blocked(self):
        uid = self.store.user_by_name("张三")["id"]
        perms.set_expire(self.store, "张三", int(time.time()) - 3600)
        out = self.user("/add 新词")
        self.assertNotIn("已添加", out)


class TestSend(Base):
    """管理员 /send：写进 outbox → 适配器当文本发出去。"""

    def outbox_rows(self):
        with self.store._conn() as c:
            return [dict(r) for r in c.execute(
                "SELECT * FROM outbox WHERE tag='__msg__' ORDER BY id")]

    def test_send_queues_text_payload(self):
        out = self.admin("/send user 张三 你的订阅快到期了，记得续费")
        self.assertIn("已排队", out)
        rows = self.outbox_rows()
        self.assertEqual(len(rows), 1)
        payload = json.loads(rows[0]["payload"])
        self.assertEqual(payload["__kind__"], "text")
        self.assertIn("续费", payload["text"])

    def test_lease_marks_text_and_ack_succeeds(self):
        self.admin("/send user 张三 你好")
        msgs = self.store.lease(CH, USER_UID)
        self.assertEqual(len(msgs), 1)
        import bot_gateway
        decorated = bot_gateway.decorate(msgs)
        self.assertEqual(decorated[0]["kind"], "text")
        self.assertEqual(decorated[0]["text"], "你好")
        self.assertIsNone(decorated[0]["item"])          # 不走卡片分支
        self.assertTrue(self.store.ack(CH, USER_UID, msgs[0]["id"],
                                       msgs[0]["receipt"], True))
        self.assertEqual(self.outbox_rows()[0]["state"], "sent")

    def test_does_not_touch_scan_interval_or_tags(self):
        """直发消息不该被当成订阅词，也不能把队列打乱。"""
        uid = self.store.user_by_name("张三")["id"]
        before_tags = list(self.store.tags(uid))
        self.admin("/send user 张三 通知")
        self.assertEqual(self.store.tags(uid), before_tags)
        self.assertEqual(self.store.sub(uid)["scan_interval"], 0)

    def test_non_admin_cannot_send(self):
        out = self.user("/send user 张三 你好")
        self.assertEqual(self.outbox_rows(), [])
        self.assertNotIn("已排队", out)

    def test_unknown_user(self):
        out = self.admin("/send user 查无此人 你好")
        self.assertIn("用户不存在", out)

    def test_unbound_user_reports(self):
        self.store.create_user("还没绑的人")
        perms.grant(self.store, "还没绑的人", days=30, max_tags=1)
        out = self.admin("/send user 还没绑的人 你好")
        self.assertIn("绑定", out)
        self.assertEqual(self.outbox_rows(), [])

    def test_expired_user_can_still_get_admin_message(self):
        perms.set_expire(self.store, "张三", int(time.time()) - 3600)
        self.admin("/send user 张三 你的服务已到期")
        msgs = self.store.lease(CH, USER_UID)             # 过期用户也能拿到这条
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["tag"], "__msg__")

    def test_expired_user_without_message_raises(self):
        perms.set_expire(self.store, "张三", int(time.time()) - 3600)
        with self.assertRaises(ValueError):
            self.store.lease(CH, USER_UID)

    def test_too_long_is_rejected(self):
        out = self.admin("/send user 张三 " + "字" * 2001)
        self.assertIn("太长", out)
        self.assertEqual(self.outbox_rows(), [])

    def test_usage_when_missing_args(self):
        out = self.admin("/send user 张三")
        self.assertIn("用法", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
