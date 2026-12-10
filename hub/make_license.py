#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""签发许可证 + 打包用户安装目录。

一条命令搞定「授权 → 打包 → 发给用户」：

    python make_license.py --user alice --tags 3 --req-total 5000 --req-per-min 6 --days 30

**用户端源码在 ..\\userpy\\**（client_app.py / mw_license.py / mw_dpop.py / mw_notify.py /
客户使用手册.md）。打包前先把 hub 与 py 里的最新实现同步过去，再从那里复制进
dist\\<user>\\，保证「只有一处真源」，不会出现两份代码不一致。

产物 dist\\alice\\（整个目录压缩发给用户，双击 client_app.py 就能用）：

    license.json    主机签名的授权（用户改不动，改了验签就挂）
    hub_pub.json    主机公钥
    client_app.py   用户端程序（只有填 tag 的功能）
    mw_license.py   验签
    mw_dpop.py      P-256/ES256 实现（mw_license 依赖）
    mw_notify.py    托盘气泡
    client.ini      主机地址 + 轮询间隔
    使用说明.txt     面向用户的手册（已填好用户/名额/到期/主机地址）

主机私钥 hub_key.json **绝不会**被复制进去。
"""

import argparse
import os
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
USERPY = os.path.normpath(os.path.join(HERE, "..", "userpy"))
PYDIR = os.path.normpath(os.path.join(HERE, "..", "py"))
sys.path.insert(0, HERE)
sys.path.insert(0, PYDIR)

import mw_license  # noqa: E402

MANUAL_SRC = os.path.join(USERPY, "客户使用手册.md")

# 用户端要带的运行时文件：(源, userpy 里的文件名)
RUNTIME = [
    (os.path.join(HERE, "mw_license.py"), "mw_license.py"),
    (os.path.join(PYDIR, "mw_dpop.py"), "mw_dpop.py"),
    (os.path.join(PYDIR, "mw_notify.py"), "mw_notify.py"),
]

PACK = ["license.json", "hub_pub.json", "client_app.py", "mw_license.py",
        "mw_dpop.py", "mw_notify.py", "client.ini", "使用说明.txt"]


def sync_userpy(verbose=True):
    """把 hub / py 里的最新实现同步到 userpy，避免两份代码漂移。"""
    os.makedirs(USERPY, exist_ok=True)
    done = []
    for src, name in RUNTIME:
        if not os.path.exists(src):
            if verbose:
                print(f"   [跳过] 找不到 {src}")
            continue
        dst = os.path.join(USERPY, name)
        shutil.copy2(src, dst)
        done.append(name)
    if verbose and done:
        print(f"== 已同步到 userpy\\: {', '.join(done)} ==")
    return done


def main(argv=None):
    ap = argparse.ArgumentParser(description="签发 license 并打包用户安装目录")
    ap.add_argument("--user", required=True)
    ap.add_argument("--tags", type=int, default=3, help="最多能加几个 tag")
    ap.add_argument("--req-total", type=int, default=5000, help="总请求额度（次）")
    ap.add_argument("--req-per-min", type=int, default=6, help="每分钟请求上限")
    ap.add_argument("--days", type=int, default=30, help="有效期（天）")
    ap.add_argument("--note", default="", help="备注，会写进 license")
    ap.add_argument("--hub-url", default="http://127.0.0.1:8787")
    ap.add_argument("--poll", type=int, default=20, help="用户端多久拉一次推送（秒）")
    ap.add_argument("--out", default=os.path.join(HERE, "dist"))
    ap.add_argument("--no-package", action="store_true", help="只签 license，不打包")
    ap.add_argument("--no-sync", action="store_true", help="不把最新实现同步到 userpy")
    a = ap.parse_args(argv)

    if not a.no_sync:
        sync_userpy()

    key = mw_license.load_or_create_key()          # 首次会自动生成 hub_key.json
    lic = mw_license.issue(a.user, max_tags=a.tags, req_total=a.req_total,
                           req_per_min=a.req_per_min, days=a.days, note=a.note, key=key)

    ok, why = mw_license.verify(lic, pub={"x": key["x"], "y": key["y"]})
    if not ok:
        print("自检失败，未签发:", why)
        return 2

    print("== 许可证已签发 ==")
    print("  ", mw_license.describe(lic))
    print("   token:", lic["client_token"])

    if a.no_package:
        path = os.path.join(HERE, "license.json")
        with open(path, "w", encoding="utf-8") as f:
            import json
            json.dump(lic, f, ensure_ascii=False, indent=1)
        print("   ->", path)
        return 0

    out = os.path.join(a.out, a.user)
    os.makedirs(out, exist_ok=True)
    import json
    with open(os.path.join(out, "license.json"), "w", encoding="utf-8") as f:
        json.dump(lic, f, ensure_ascii=False, indent=1)
    shutil.copy2(mw_license.DEFAULT_PUB, os.path.join(out, "hub_pub.json"))

    # 用户端程序与运行时依赖：全部从 userpy 取
    for name in ("client_app.py", "mw_license.py", "mw_dpop.py", "mw_notify.py"):
        src = os.path.join(USERPY, name)
        if not os.path.exists(src):
            print(f"打包失败：userpy\\ 里缺少 {name}（先跑一次不带 --no-sync 的版本）")
            return 3
        shutil.copy2(src, os.path.join(out, name))

    with open(os.path.join(out, "client.ini"), "w", encoding="utf-8") as f:
        f.write("[client]\n; 主机地址（由主机生成，用户不用改）\n"
                f"hub_url={a.hub_url}\n; 多久拉一次推送（秒）\npoll_seconds={a.poll}\n")

    # 给用户的使用说明：把授权信息填进模板，发出去就是一份能直接看的文档
    try:
        with open(MANUAL_SRC, "r", encoding="utf-8") as f:
            manual = f.read()
        manual = (manual.replace("{{USER}}", a.user)
                        .replace("{{TAGS}}", str(a.tags))
                        .replace("{{HUB}}", a.hub_url)
                        .replace("{{EXPIRE}}", time.strftime(
                            "%Y-%m-%d %H:%M", time.localtime(lic["expire"]))))
        with open(os.path.join(out, "使用说明.txt"), "w", encoding="utf-8") as f:
            f.write(manual)
    except FileNotFoundError:
        print("   （没找到 userpy\\客户使用手册.md，跳过使用说明）")

    print("== 打包完成 ==")
    for fn in sorted(os.listdir(out)):
        mark = "" if fn in PACK else "   <-- 额外文件"
        print("   ", os.path.join(out, fn) + mark)
    print("\n把这个目录压缩发给用户即可；hub_key.json 留在主机，不要外发。")
    return 0


if __name__ == "__main__":
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(main())
