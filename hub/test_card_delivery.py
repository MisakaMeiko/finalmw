#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""卡片投递测试：**一件商品一张卡片**（不合并），且每张卡带跳转按钮 + 商品网址。

覆盖：
    · 同一 tag 同时来 3 件 → 3 张卡、3 次回执（旧行为是 1 张合并卡）
    · 卡片里「一键打开商品页」按钮的 url 与商品网址文本一致
    · 抓取结果缺 url 时按商品号还原；还原不了就不放按钮
    · 单件发送失败只回执该条失败，不牵连同批其它件
    · 纯文本消息仍然走文本通道
    · FEISHU_CARD_MERGE=1 时回退成旧的合并卡片

跑法（hub/ 下）：
    python -m unittest test_card_delivery -v
"""

import importlib
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import feishu_adapter as fa                     # noqa: E402
import mw_feishu                                # noqa: E402


def _item(iid, price=1000, title="", url=None, created=1796622800):
    it = {"id": iid, "title": title or f"商品 {iid}", "price": price,
          "created": created,
          "thumb": "https://static.mercdn.net/thumb/item/webp/%s_1.jpg" % iid}
    if url is not None:
        it["url"] = url
    return it


def _msg(row_id, iid, tag="表", mid=None, **kw):
    return {"id": row_id, "mid": mid if mid is not None else 900 + row_id,
            "receipt": "rcpt-%d" % row_id, "tag": tag,
            "item": _item(iid, **kw)}


class FakeGW:
    def __init__(self, msgs):
        self.msgs = msgs
        self.acks = []

    def lease(self, uid):
        return {"ok": True, "messages": self.msgs}

    def ack(self, uid, delivery_id, receipt, success, error=""):
        self.acks.append((delivery_id, success))
        return {"ok": True}


class FakeFS:
    name = "fake"

    def __init__(self, fail_ids=()):
        self.cards = []
        self.texts = []
        self.uuids = []
        self.fail_ids = set(fail_ids)

    def send_card(self, uid, card, id_type="open_id", uuid=None):
        body = json.dumps(card, ensure_ascii=False)
        for fid in self.fail_ids:
            if fid in body:
                raise RuntimeError("boom:%s" % fid)
        self.cards.append(card)
        self.uuids.append(uuid)

    def send_text(self, uid, text, id_type="open_id", uuid=None):
        self.texts.append(text)

    def upload_image(self, data, name):
        return "img_key_" + name


def card_urls(card):
    """卡片里所有跳转按钮的 url。"""
    out = []
    for el in card.get("elements") or []:
        if el.get("tag") == "action":
            for a in el.get("actions") or []:
                if a.get("url"):
                    out.append(a["url"])
    return out


def card_notes(card):
    return [e.get("content", "") for el in card.get("elements") or []
            if el.get("tag") == "note"
            for e in (el.get("elements") or [])]


class Base(unittest.TestCase):
    def setUp(self):
        self._env = os.environ.get("FEISHU_CARD_IMAGE")
        os.environ["FEISHU_CARD_IMAGE"] = "0"      # 测试不联网下载商品图
        fa._IMG_CACHE.clear()

    def tearDown(self):
        if self._env is None:
            os.environ.pop("FEISHU_CARD_IMAGE", None)
        else:
            os.environ["FEISHU_CARD_IMAGE"] = self._env
        fa._IMG_CACHE.clear()


class TestOneCardPerItem(Base):
    def test_three_items_make_three_cards(self):
        msgs = [_msg(1, "m11111111111"), _msg(2, "m22222222222"), _msg(3, "m33333333333")]
        gw = FakeGW(msgs)
        fs = FakeFS()
        ok, bad = fa.push_once(gw, fs, "ou_alice")
        self.assertEqual((ok, bad), (3, 0))
        self.assertEqual(len(fs.cards), 3)                 # 不合并
        for card, m in zip(fs.cards, msgs):
            self.assertIn(m["tag"], card["header"]["title"]["content"])
            self.assertIn(m["item"]["id"], json.dumps(card, ensure_ascii=False))
        self.assertEqual([a[0] for a in gw.acks], [1, 2, 3])
        self.assertTrue(all(a[1] for a in gw.acks))

    def test_each_card_has_button_and_plain_url(self):
        url = "https://jp.mercari.com/item/m44444444444"
        gw = FakeGW([_msg(7, "m44444444444", url=url)])
        fs = FakeFS()
        fa.push_once(gw, fs, "ou_alice")
        card = fs.cards[0]
        self.assertEqual(card_urls(card), [url])
        joined = "\n".join(card_notes(card))
        self.assertIn(url, joined)                          # 明文网址可复制
        self.assertIn("一键打开", json.dumps(card, ensure_ascii=False))

    def test_url_rebuilt_from_item_id(self):
        gw = FakeGW([_msg(8, "m55555555555", url="")])      # 抓取结果里没 url
        fs = FakeFS()
        fa.push_once(gw, fs, "ou_alice")
        self.assertEqual(card_urls(fs.cards[0]),
                         ["https://jp.mercari.com/item/m55555555555"])

    def test_no_button_when_url_unknown(self):
        gw = FakeGW([_msg(9, "weird-id", url="http://evil.example/x")])
        fs = FakeFS()
        fa.push_once(gw, fs, "ou_alice")
        self.assertEqual(card_urls(fs.cards[0]), [])
        self.assertEqual(len(fs.cards), 1)

    def test_one_failure_does_not_block_others(self):
        msgs = [_msg(1, "m11111111111"), _msg(2, "m22222222222"), _msg(3, "m33333333333")]
        gw = FakeGW(msgs)
        fs = FakeFS(fail_ids=["m22222222222"])
        ok, bad = fa.push_once(gw, fs, "ou_alice")
        self.assertEqual((ok, bad), (2, 1))
        self.assertEqual(gw.acks, [(1, True), (2, False), (3, True)])

    def test_text_message_uses_text_channel(self):
        gw = FakeGW([{"id": 5, "mid": 905, "receipt": "r5", "text": "已订阅【表】"}])
        fs = FakeFS()
        ok, bad = fa.push_once(gw, fs, "ou_alice")
        self.assertEqual((ok, bad), (1, 0))
        self.assertEqual(fs.texts, ["已订阅【表】"])
        self.assertEqual(fs.cards, [])


class TestCardShape(Base):
    def test_card_has_price_time_itemid(self):
        card = mw_feishu.build_item_card("表", _item("m66666666666", price=3500))
        body = json.dumps(card, ensure_ascii=False)
        self.assertIn("¥3,500", body)
        self.assertIn("m66666666666", body)
        self.assertIn("上新", body)

    def test_item_page_url_guard(self):
        self.assertEqual(mw_feishu.item_page_url({"id": "m12345678901"}),
                         "https://jp.mercari.com/item/m12345678901")
        self.assertEqual(mw_feishu.item_page_url({"id": "m1", "url": "https://jp.mercari.com/item/m1"}),
                         "https://jp.mercari.com/item/m1")
        # 非 mercari 的 url 一律丢掉；商品号像真的才按号还原
        self.assertEqual(mw_feishu.item_page_url({"id": "m1234567890",
                                                  "url": "javascript:alert(1)"}),
                         "https://jp.mercari.com/item/m1234567890")
        self.assertEqual(mw_feishu.item_page_url({"id": "DROP TABLE"}), "")


class TestMergeModeStillWorks(Base):
    """FEISHU_CARD_MERGE=1 时回到一张合并卡（回滚开关）。"""

    def setUp(self):
        super().setUp()
        os.environ["FEISHU_CARD_MERGE"] = "1"
        self.mod = importlib.reload(fa)

    def tearDown(self):
        os.environ.pop("FEISHU_CARD_MERGE", None)
        importlib.reload(fa)
        super().tearDown()

    def test_same_tag_merges_into_one_card(self):
        msgs = [_msg(1, "m11111111111"), _msg(2, "m22222222222")]
        gw = FakeGW(msgs)
        fs = FakeFS()
        ok, bad = self.mod.push_once(gw, fs, "ou_alice")
        self.assertEqual((ok, bad), (2, 0))
        self.assertEqual(len(fs.cards), 1)
        self.assertIn("2 件", fs.cards[0]["header"]["title"]["content"])


class TestPusherOnePerItem(Base):
    """单机版 `mw_watch` 走的 `Pusher.push_new` 也必须一件一卡。"""

    def make_pusher(self, one_per_item=True):
        p = object.__new__(mw_feishu.Pusher)
        p.mode = "app"
        p.to_opens = ["ou_x"]
        p.to_chats = []
        p.max_items = 4
        p.with_image = False
        p.verbose = False
        p.app = FakeFS()
        p.hook = None
        p.backend = "fake"
        p.one_per_item = one_per_item
        return p

    def test_push_new_sends_one_card_per_item(self):
        p = self.make_pusher()
        items = [_item("m7000000000%d" % i, price=100 * i) for i in range(1, 7)]
        sent = p.push_new("表", items, total=99)
        self.assertEqual(sent, 6)
        self.assertEqual(len(p.app.cards), 6)              # 6 件 = 6 张卡
        self.assertEqual(len(set(p.app.uuids)), 6)         # 每张卡独立幂等键
        for card, it in zip(p.app.cards, items):
            self.assertEqual(card_urls(card),
                             ["https://jp.mercari.com/item/" + it["id"]])

    def test_merge_switch_on_pusher(self):
        p = self.make_pusher(one_per_item=False)
        items = [_item("m7000000000%d" % i) for i in range(1, 4)]
        sent = p.push_new("表", items, total=99)
        self.assertEqual(sent, 1)
        self.assertEqual(len(p.app.cards), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
