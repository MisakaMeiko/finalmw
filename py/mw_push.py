#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一推送门面：托盘气泡（本机）+ 飞书（手机 / 群里）。

为什么单独一层
--------------
主循环 mw_watch.py 只关心「有上新 → 推一次」，具体推到哪里是配置问题。
以后要加 Telegram / 企业微信 / Bark，只改这里，不动抓取逻辑。

用法（mw_watch.py 已经接好，一般不用自己调）：

    import mw_push
    mw_push.push_new(cfg, tag, items, total=total, enable_toast=notify_on)

    python mw_push.py --test         # 用 config.ini 的 [feishu] 发一条样例
"""

import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import mw_feishu
import mw_notify

_lock = threading.Lock()
_pusher = None
_pusher_sig = None
_last_alert = {}


def _sig(cfg):
    keys = ("feishu_mode", "feishu_backend", "feishu_app_id", "feishu_to_opens",
            "feishu_to_chats", "feishu_webhook", "feishu_max_items", "feishu_with_image",
            "feishu_min_interval_ms")
    return tuple(cfg.get(k, "") for k in keys)


def get_pusher(cfg, verbose=False):
    """按配置缓存 Pusher；配置变了（热重载）自动重建。"""
    global _pusher, _pusher_sig
    sig = _sig(cfg)
    with _lock:
        if _pusher is not None and _pusher_sig == sig:
            return _pusher
        try:
            _pusher = mw_feishu.Pusher(cfg, verbose=verbose)
        except Exception as e:
            print(f"[推送] 飞书初始化失败，本次降级为只弹托盘：{e}")
            _pusher = None
        _pusher_sig = sig
        return _pusher


def push_new(cfg, tag, items, total=None, enable_toast=True, max_lines=3, subtitle=""):
    """一次上新：托盘气泡 + 飞书卡片。两边互不阻塞，任何一边失败都不影响另一边。"""
    if not items:
        return {"toast": False, "feishu": 0}
    toast_ok = False
    try:
        toast_ok = mw_notify.notify_new(tag, items, total=total,
                                        enable=enable_toast, max_lines=max_lines)
    except Exception as e:
        print(f"[推送] 托盘失败（忽略）：{e}")
    sent = 0
    p = get_pusher(cfg)
    if p is not None and p.enabled:
        try:
            sent = p.push_new(tag, items, total=total, subtitle=subtitle)
        except Exception as e:
            print(f"[推送] 飞书失败（忽略）：{e}")
    return {"toast": toast_ok, "feishu": sent}


def push_alert(cfg, title, body, min_gap_s=120):
    """告警（限流 / 抓取异常）：飞书文本，默认 2 分钟内同类不重复。"""
    now = time.time()
    if now - _last_alert.get(title, 0.0) < min_gap_s:
        return 0
    _last_alert[title] = now
    p = get_pusher(cfg)
    if p is None or not p.enabled:
        return 0
    try:
        return p.push_text(f"【{title}】\n{body}")
    except Exception as e:
        print(f"[推送] 告警失败（忽略）：{e}")
        return 0


def _load_cfg(path):
    import configparser
    cp = configparser.ConfigParser()
    cp.optionxform = str
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8-sig") as f:
            cp.read_file(f)
    cfg = {}
    if cp.has_section("feishu"):
        cfg = {f"feishu_{k.strip()}": (v or "").strip() for k, v in cp.items("feishu")}
    return cfg


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cfg = _load_cfg(os.path.join(HERE, "config.ini"))
    if "--test" not in argv:
        print("用法：python mw_push.py --test   （用 config.ini [feishu] 发一条样例卡片）")
        print(f"当前 feishu.mode = {cfg.get('feishu_mode', '(未配置)')}")
        return 0
    p = get_pusher(cfg, verbose=True)
    if p is None or not p.enabled:
        print("飞书未启用：在 config.ini 加 [feishu] 段，或设置 FEISHU_APP_ID / FEISHU_WEBHOOK 环境变量")
        return 1
    n = p.push_new("園田智代子", mw_feishu.SAMPLE, total=104, subtitle="测试推送")
    print(f"飞书已发 {n} 条（mode={p.mode}）")
    return 0 if n else 1


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True, write_through=True)
    except Exception:
        pass
    raise SystemExit(main())
