#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主机端管理命令行：删 tag / 停用账号 / 看全局状态。

为什么单独做一个：用 PowerShell 的 Invoke-RestMethod 传中文 tag 会被编码成 `?????`，
这个脚本全程 UTF-8，直接怼接口，不会串码。

用法
----
    python hub_admin.py state                          # 所有用户：tags / 配额 / 队列长度
    python hub_admin.py remove_tag test1 園田智代子      # 删一个 tag（立刻停推）
    python hub_admin.py remove_tag test1 園田智代子 --ban  # 删掉并拉黑，防止用户自己加回来
    python hub_admin.py clear_tags test1               # 清空该用户全部 tag
    python hub_admin.py disable test1                  # 停用整个账号（清空待发消息）
    python hub_admin.py enable test1
    python hub_admin.py quota test1 --total 20000 --per-min 8 --reset   # 续费 / 调速
    python hub_admin.py quota test1 --max-tags 5       # 扩容 tag 名额（缩容会截断）
    python hub_admin.py reset_device test1             # 解绑，让用户可以换机重激活

默认从 config.hub.ini 读地址和 admin_key，也可 --url / --key 覆盖。
"""

import argparse
import configparser
import json
import os
import sys
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))


def load_cfg(path=None):
    path = path or os.path.join(HERE, "config.hub.ini")
    cfg = {"host": "127.0.0.1", "port": "8787", "admin_key": ""}
    try:
        cp = configparser.ConfigParser()
        cp.optionxform = str
        with open(path, "r", encoding="utf-8-sig") as f:
            cp.read_file(f)
        if cp.has_section("hub"):
            for k, v in cp.items("hub"):
                cfg[k.strip()] = (v or "").strip()
    except Exception:
        pass
    return cfg


def call(base, key, method, path, body=None):
    url = base.rstrip("/") + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json; charset=utf-8")
    req.add_header("X-Admin-Key", key)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8"))
        except Exception:
            return {"ok": False, "error": f"HTTP {e.code}"}
    except Exception as e:
        return {"ok": False, "error": f"连不上主机：{type(e).__name__}: {e}"}


def main(argv=None):
    ap = argparse.ArgumentParser(description="Mercari Hub 管理端")
    ap.add_argument("action", choices=["state", "remove_tag", "clear_tags",
                                       "disable", "enable", "quota", "reset_device", "issue_license"])
    ap.add_argument("args", nargs="*")
    ap.add_argument("--url", default=None)
    ap.add_argument("--key", default=None)
    ap.add_argument("--config", default=None)
    ap.add_argument("--ban", action="store_true", help="remove_tag 时顺便拉黑")
    ap.add_argument("--total", type=int, default=None, help="quota：总请求额度")
    ap.add_argument("--per-min", type=int, default=None, help="quota：每分钟上限")
    ap.add_argument("--max-tags", type=int, default=None, help="quota：tag 名额")
    ap.add_argument("--reset", action="store_true", help="quota：已用次数清零（续费）")
    ap.add_argument("--note", default=None, help="quota：备注")
    a = ap.parse_args(argv)

    cfg = load_cfg(a.config)
    base = a.url or f"http://{cfg['host']}:{cfg['port']}"
    key = a.key or cfg["admin_key"]

    if a.action == "issue_license":
        if len(a.args) != 1:
            print("用法: hub_admin.py issue_license <license中的用户名>")
            return 2
        r = call(base, key, "POST", "/api/admin/issue_license", {"user": a.args[0]})
        if not r.get("ok"):
            print("签发失败:", r.get("error"))
            return 1
        print(f"用户: {r['user']}")
        print(f"license: {r['license_code']}")
        print("生成后10分钟内有效，仅可使用一次；重新签发会使该用户旧码失效。")
        return 0

    if a.action == "state":
        r = call(base, key, "GET", "/api/admin/state")
        if not r.get("ok"):
            print("失败:", r.get("error"))
            return 1
        print(f"全局消息序号 mid={r['mid']}  用户数 {len(r['users'])}")
        for u in r["users"]:
            flag = "启用" if u["active"] else "停用"
            warn = "  ⚠ 配额用尽" if u.get("quota_exhausted") else ""
            print(f"  {u['user']:<10} {flag}  配额 {u['quota']:<12} "
                  f"上限 {u['max_tags']} 个 tag  队列 {u['queue']} 条{warn}")
            print(f"      tags : {' | '.join(u['tags']) or '（空）'}")
            if u["banned"]:
                print(f"      禁词 : {' | '.join(u['banned'])}")
            if u.get("note"):
                print(f"      备注 : {u['note']}")
        return 0

    if a.action == "remove_tag":
        if len(a.args) < 2:
            print("用法: hub_admin.py remove_tag <user> <tag> [--ban]")
            return 2
        user, tag = a.args[0], a.args[1]
        r = call(base, key, "POST", "/api/admin/remove_tag",
                 {"user": user, "tag": tag, "ban": a.ban})
        if not r.get("ok"):
            print("失败:", r.get("error"))
            return 1
        print(f"已删除 {user} 的 tag: {r['removed']}（丢弃 {r['dropped']} 条待发消息"
              f"{', 已拉黑' if r.get('banned') else ''}）")
        print(f"  该用户现在: {' | '.join(r['tags']) or '（空）'}  "
              f"名额 {r['tags_left']}/{r['max_tags']}  配额剩 {r['quota_left']}")
        return 0

    if a.action == "clear_tags":
        if not a.args:
            print("用法: hub_admin.py clear_tags <user>")
            return 2
        r = call(base, key, "POST", "/api/admin/clear_tags", {"user": a.args[0]})
        if not r.get("ok"):
            print("失败:", r.get("error"))
            return 1
        print(f"{r['user']}: 已清空 {len(r['removed'])} 个 tag"
              f"（{' | '.join(r['removed']) or '空'}），丢弃 {r['dropped']} 条待发消息")
        return 0

    if a.action == "reset_device":
        if not a.args:
            print("用法: hub_admin.py reset_device <user>")
            return 2
        r = call(base, key, "POST", "/api/admin/reset_device", {"user": a.args[0]})
        if not r.get("ok"):
            print("失败:", r.get("error"))
            return 1
        print(f"{r['user']}: 已解绑 —— {r.get('note', '')}")
        return 0

    if a.action == "quota":
        if not a.args:
            print("用法: hub_admin.py quota <user> [--total N] [--per-min N] "
                  "[--max-tags N] [--reset] [--note 文本]")
            return 2
        body = {"user": a.args[0]}
        for k, v in (("req_total", a.total), ("req_per_min", a.per_min),
                     ("max_tags", a.max_tags), ("note", a.note)):
            if v is not None:
                body[k] = v
        if a.reset:
            body["reset_used"] = True
        if len(body) == 1:
            print("没有要改的项（至少给一个 --total / --per-min / --max-tags / --reset）")
            return 2
        r = call(base, key, "POST", "/api/admin/set_quota", body)
        if not r.get("ok"):
            print("失败:", r.get("error"))
            return 1
        print(f"{r['user']}: 配额 {r['quota_used']}/{r['req_total']}"
              f"（剩 {r['quota_left']}，每分钟 {r['req_per_min']}），"
              f"tag 名额 {len(r['tags'])}/{r['max_tags']}")
        if r.get("dropped_tags"):
            print(f"  因名额收缩截断: {' | '.join(r['dropped_tags'])}"
                  f"（丢弃 {r['dropped_messages']} 条待发消息）")
        return 0

    if a.action in ("disable", "enable"):
        if not a.args:
            print(f"用法: hub_admin.py {a.action} <user>")
            return 2
        r = call(base, key, "POST", "/api/admin/set_active",
                 {"user": a.args[0], "active": a.action == "enable"})
        if not r.get("ok"):
            print("失败:", r.get("error"))
            return 1
        print(f"{r['user']}: {'已启用' if r['active'] else '已停用'}")
        return 0

    return 0


if __name__ == "__main__":
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(main())
