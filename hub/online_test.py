#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书在线测试：给指定 open_id 发「图片消息」+「带图卡片」，并可跑一次真实 outbox 推送。

用法：
    python online_test.py --ou ou_xxx                      # 发图片 + 带图卡片
    python online_test.py --ou ou_xxx --live               # 再走一遍 gateway → 适配器 → 飞书
    python online_test.py --ou ou_xxx --image 路径.png      # 指定图片
"""

import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "py"))

import mw_feishu                                   # noqa: E402
from reliable_store import ReliableStore           # noqa: E402

TAG = "園田智代子"
ITEM_ID = "m_online_test_" + str(int(time.time()))     # 每次跑用新 id，避免 outbox 去重挡住


def read_env(path):
    out = {}
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="飞书在线测试（发图 + 带图卡片 + 可选真实链路）")
    ap.add_argument("--ou", required=True, help="接收人 open_id")
    ap.add_argument("--image", default=os.path.join(HERE, "feishu_card_preview.png"))
    ap.add_argument("--env-file", default=os.path.join(HERE, "feishu.env"))
    ap.add_argument("--live", action="store_true", help="再把一条 outbox 交给适配器推送")
    a = ap.parse_args(argv)

    env = read_env(a.env_file)
    app_id = env.get("FEISHU_APP_ID") or os.environ.get("FEISHU_APP_ID", "")
    app_secret = env.get("FEISHU_APP_SECRET") or os.environ.get("FEISHU_APP_SECRET", "")
    if not (app_id and app_secret):
        print("缺 FEISHU_APP_ID / FEISHU_APP_SECRET")
        return 2
    cli = mw_feishu.make_client(app_id, app_secret,
                               backend=env.get("FEISHU_BACKEND", "auto"), verbose=True)

    print(f"[1/3] 上传图片 {os.path.basename(a.image)}")
    data = open(a.image, "rb").read()
    key = None
    try:
        key = cli.upload_image(data, os.path.basename(a.image))
        print(f"      image_key = {key}（{len(data)} 字节）")
    except mw_feishu.FeishuError as e:
        print(f"      上传失败（先跳过图片，继续测文字/卡片）：{e}")
        print("      → 去权限管理加 im:resource:upload 并发版，然后重跑这个脚本")
    if not key:
        mid = cli.send_text(a.ou, "在线测试：主机端已连通飞书（图片权限未开，卡片稍后补发）",
                            uuid=f"txt-{int(time.time())}")
        print(f"[2/3] 已发文本消息 message_id = {mid}")
    else:
        print("[2/3] 发「图片消息」")
        mid1 = cli.send(a.ou, "image", {"image_key": key}, uuid=f"img-{int(time.time())}")
        print(f"      message_id = {mid1}")

    print("[2/3] 发「带图卡片」（一件商品一张卡，不合并）")
    items = [
        {"id": "m1", "title": "【新品】園田智代子 アクスタ 未開封", "price": 3200,
         "url": "https://jp.mercari.com/item/m1", "thumb": ""},
        {"id": "m2", "title": "アイドルマスター 缶バッジ 5個セット", "price": 1800,
         "url": "https://jp.mercari.com/item/m2", "thumb": ""},
    ]
    for i, it in enumerate(items, 1):
        card = mw_feishu.build_item_card(
            TAG, it, img_key=key if (i == 1 and key) else None,
            subtitle="在线测试 · 主机端直发")
        mid = cli.send_card(a.ou, card, uuid=f"card-{int(time.time())}-{i}")
        print(f"      [{i}/{len(items)}] {it['id']} message_id = {mid}")

    if not a.live:
        return 0

    print("[3/3] 真实链路测试：写一条 outbox，让适配器自己推")
    db = env.get("PERM_DB") or os.path.join(HERE, "normalsql", "normalsql.db")
    if not os.path.isabs(db):
        db = os.path.join(HERE, db)
    st = ReliableStore(db)
    idn = st.identity("feishu", a.ou)
    if not idn:
        print(f"      {a.ou} 还没绑定身份，先 /bind")
        return 2
    uid = idn["user_id"]
    if TAG not in st.tags(uid):
        st.add_tag(uid, TAG)
        print(f"      已订阅 {TAG}")
    item = {"id": ITEM_ID, "title": "【在线测试】Mercari 上新 フィギュア",
            "price": 1980, "url": f"https://jp.mercari.com/item/{ITEM_ID}", "thumb": ""}
    with st._tx() as c:
        c.execute("INSERT OR IGNORE INTO outbox(identity_id,tag,item_id,payload)"
                  " VALUES(?,?,?,?)", (idn["id"], TAG, ITEM_ID,
                                       json.dumps(item, ensure_ascii=False)))
    print(f"      已写入 outbox（item {ITEM_ID}），等适配器轮询…")
    deadline = time.time() + 30
    state = None
    while time.time() < deadline:
        con_state = None
        with st._conn() as c:
            row = c.execute("SELECT state,attempts FROM outbox WHERE item_id=?",
                            (ITEM_ID,)).fetchone()
            con_state = (row["state"], row["attempts"]) if row else None
        if con_state and con_state[0] == "sent":
            state = con_state
            break
        time.sleep(1)
    print(f"      outbox 状态 = {state}")
    print("      适配器日志尾部：")
    log = os.path.join(HERE, "logs", "feishu_adapter.log")
    if os.path.exists(log):
        for line in open(log, encoding="utf-8").read().splitlines()[-6:]:
            print("        " + line)
    return 0 if state and state[0] == "sent" else 1


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass
    raise SystemExit(main())
