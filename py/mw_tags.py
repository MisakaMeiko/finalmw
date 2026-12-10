#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tag 增删改查（安全写 config.ini，保留注释与其它配置）。

用法：
  python mw_tags.py                 # 看当前 tag 列表
  python mw_tags.py add ポケモンカード   # 加一个
  python mw_tags.py add シャニマス 原神   # 一次加多个
  python mw_tags.py remove genshin  # 按名字删
  python mw_tags.py remove 2        # 按编号删
  python mw_tags.py set 園田智代子 genshin 原神   # 直接整组替换

改完不用重启：`mw_watch.py` 每轮都会检查 config.ini 有没有变，变了就热重载，
新 tag 的第一轮只建基线（不刷屏），之后正常推新。
"""

import argparse
import io
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(HERE, "config.ini")
SECTION = "[tags]"


def read_lines(path):
    with io.open(path, "r", encoding="utf-8-sig") as f:
        return f.read().splitlines()


def write_lines(path, lines):
    tmp = path + ".tmp"
    with io.open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)


def parse_tags(lines):
    """返回 [(key, value), ...]，保持文件里的顺序。"""
    out = []
    in_sec = False
    for line in lines:
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            in_sec = (s.lower() == SECTION)
            continue
        if not in_sec or not s or s.startswith(";") or s.startswith("#"):
            continue
        k, _, v = s.partition("=")
        if v.strip():
            out.append((k.strip(), v.strip()))
    return out


def rewrite_tags(lines, tags):
    """只替换 [tags] 段里的条目，其余行原样保留。"""
    head, tail = [], []
    idx = None
    for i, line in enumerate(lines):
        if line.strip().lower() == SECTION:
            idx = i
            break
    if idx is None:
        lines = lines + ["", SECTION]
        idx = len(lines) - 1
    head = lines[:idx + 1]
    # 段尾：到下一个 [section] 或文件结束
    rest = lines[idx + 1:]
    cut = len(rest)
    for j, line in enumerate(rest):
        if line.strip().startswith("[") and line.strip().endswith("]"):
            cut = j
            break
    tail = rest[cut:]
    body = [f"{k}={v}" for k, v in tags]
    return head + body + ([""] if tail else []) + tail


def main(argv=None):
    ap = argparse.ArgumentParser(description="管理 mercari_watch 的 tag 列表与每 tag 频率")
    ap.add_argument("action", nargs="?", default="list",
                    choices=["list", "add", "remove", "set", "interval"])
    ap.add_argument("values", nargs="*", help="tag 名（remove 也可给编号）")
    ap.add_argument("--interval", type=int, default=0,
                    help="该 tag 的抓取周期（毫秒），0/省略=用 config 的 interval_ms")
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    a = ap.parse_args(argv)

    if not os.path.exists(a.config):
        print(f"找不到配置文件: {a.config}")
        return 1
    lines = read_lines(a.config)
    tags = parse_tags(lines)
    cur = [v for _, v in tags]

    def split(v):
        name, _, iv = v.partition("|")
        return name.strip(), iv.strip()

    def join(name, iv):
        return f"{name}|{iv}" if iv else name

    def default_ms():
        for line in lines:
            s = line.strip()
            if s.lower().startswith("interval_ms"):
                _, _, v = s.partition("=")
                v = v.split(";")[0].strip()
                if v.isdigit():
                    return int(v)
        return 30000

    def save(new_values):
        new = [(str(i + 1), v) for i, v in enumerate(new_values)]
        write_lines(a.config, rewrite_tags(lines, new))
        print("已写入", a.config)
        show(new_values)

    def show(values):
        if not values:
            print("（当前没有任何 tag）")
        d = default_ms()
        for i, v in enumerate(values, 1):
            name, iv = split(v)
            eff = iv or str(d)
            mark = "" if iv else "  （默认）"
            print(f"  {i}. {name}  每 {int(eff)/1000:g}s{mark}")

    if a.action == "list":
        print(f"当前 {len(cur)} 个 tag（{a.config}）:")
        show(cur)
        return 0

    if a.action == "set":
        if not a.values:
            print("set 需要至少一个 tag 名")
            return 2
        vals = []
        for v in a.values:
            name, iv = split(v)
            vals.append(join(name, iv or (str(a.interval) if a.interval else "")))
        save(list(dict.fromkeys(vals)))
        return 0

    if a.action == "add":
        if not a.values:
            print("add 需要 tag 名，例如: python mw_tags.py add ポケモンカード --interval 20000")
            return 2
        added = []
        names = [split(v)[0] for v in cur]
        for v in a.values:
            name, iv = split(v)
            if name in names:
                print(f"已存在，跳过: {name}")
                continue
            cur.append(join(name, iv or (str(a.interval) if a.interval else "")))
            names.append(name)
            added.append(name)
        if not added:
            return 0
        save(cur)
        print("新增:", ", ".join(added))
        print("常驻进程 2 秒内自动重载（新 tag 首轮只建基线，不推送）")
        return 0

    if a.action == "interval":
        if len(a.values) < 2:
            print("用法: python mw_tags.py interval 園田智代子 15000   （毫秒，0=恢复默认）")
            return 2
        target, ms = a.values[0], a.values[1]
        iv = "" if ms in ("0", "") else str(int(ms))
        hit = False
        for i, v in enumerate(cur):
            name, _ = split(v)
            if name == target or (target.isdigit() and i + 1 == int(target)):
                cur[i] = join(name, iv)
                hit = True
                print(f"已设置 {name}: " + (f"每 {int(iv)/1000:g}s" if iv else "恢复默认周期"))
                break
        if not hit:
            print(f"没找到: {target}")
            return 1
        save(cur)
        return 0

    if a.action == "remove":
        if not a.values:
            print("remove 需要 tag 名或编号，例如: python mw_tags.py remove genshin")
            return 2
        removed = []
        names = [split(v)[0] for v in cur]
        for v in a.values:
            if v.isdigit() and 1 <= int(v) <= len(cur):
                removed.append(split(cur.pop(int(v) - 1))[0])
            elif v in names:
                idx = names.index(v)
                removed.append(split(cur.pop(idx))[0])
                names.pop(idx)
            else:
                print(f"没找到: {v}")
        if not removed:
            return 0
        save(cur)
        print("已删除:", ", ".join(removed), "（档案文件保留，不会被删）")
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
