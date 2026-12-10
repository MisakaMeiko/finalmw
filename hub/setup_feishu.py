#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主机端初始化：把「一台本地机器 + 一个飞书自建应用」接通。

它做四件事：
    1. 校验应用凭证（真的打一次飞书 auth 接口 + 查机器人信息）
    2. 生成 / 复用 BRIDGE_SECRET，写进 hub/feishu.env（0600 语义，别进仓库）
    3. 建（或复用）一个 hub 用户 + 订阅期限，签发一次性绑定码
    4. 打印「用户下一步要做什么」——私聊机器人发 /bind 码

用法：
    python setup_feishu.py --app-id cli_xxx --app-secret xxx --user 张三 --days 30
    python setup_feishu.py --check-only                 # 只体检，不写任何文件
    python setup_feishu.py ... --skip-verify            # 离线/无网时跳过飞书校验
"""

import argparse
import configparser
import json
import os
import secrets
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "py"))

import mw_feishu                                  # noqa: E402
from reliable_store import ReliableStore          # noqa: E402

ENV_FILE = os.path.join(HERE, "feishu.env")
DEFAULT_DB = os.path.join("normalsql", "normalsql.db")


def load_cfg(path):
    cp = configparser.ConfigParser()
    cp.optionxform = str
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8-sig") as f:
            cp.read_file(f)
    return {k.strip(): (v or "").strip() for k, v in cp.items("hub")} if cp.has_section("hub") else {}


def read_env(path):
    out = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    return out


def write_env(path, values):
    lines = ["# 由 setup_feishu.py 生成；含密钥，不要提交到仓库、不要发给别人",
             "# 用法：run_host.py 会自动读这个文件"]
    for k, v in values.items():
        lines.append(f"{k}={v}")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def ensure_user(db_path, user, days, max_tags):
    """建/复用用户 + 订阅，返回 (user_id, bind_code 或 None, sub)。"""
    store = ReliableStore(db_path)
    u = store.user_by_name(user)
    if u is None:
        uid = store.create_user(user, note="feishu host setup")
        u = store.user(uid)
    uid = u["id"]
    now = int(time.time())
    sub = store.sub(uid)
    if sub is None or sub["status"] != "active" or sub["expire_at"] < now:
        store.set_sub(uid, now + days * 86400, max_tags=max_tags, status="active",
                      reason="setup_feishu.py 初始化")
    code, exp = store.issue_code(uid, ttl_sec=72 * 3600)
    return uid, code, int(exp), store.sub(uid)


def main(argv=None):
    ap = argparse.ArgumentParser(description="飞书主机端初始化")
    ap.add_argument("--config", default=os.path.join(HERE, "config.hub.sql.ini"))
    ap.add_argument("--app-id", default=os.environ.get("FEISHU_APP_ID", ""))
    ap.add_argument("--app-secret", default=os.environ.get("FEISHU_APP_SECRET", ""))
    ap.add_argument("--user", default="demo", help="要给谁开通（hub 用户名）")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--max-tags", type=int, default=1)
    ap.add_argument("--db", default="", help="覆盖 perm_db（默认取 config 里的 perm_db）")
    ap.add_argument("--env-file", default=ENV_FILE)
    ap.add_argument("--check-only", action="store_true")
    ap.add_argument("--skip-verify", action="store_true", help="不调飞书接口（离线）")
    a = ap.parse_args(argv)

    cfg = load_cfg(a.config)
    db_rel = a.db or cfg.get("perm_db") or DEFAULT_DB
    db_path = db_rel if os.path.isabs(db_rel) else os.path.join(HERE, db_rel)

    # 已有 env 文件里的值可以补位
    env = read_env(a.env_file)
    app_id = a.app_id or env.get("FEISHU_APP_ID", "")
    app_secret = a.app_secret or env.get("FEISHU_APP_SECRET", "")
    bridge_secret = env.get("BRIDGE_SECRET") or secrets.token_urlsafe(36)

    print(f"[1/4] 数据库：{db_path}")
    if not os.path.exists(os.path.dirname(db_path)):
        os.makedirs(os.path.dirname(db_path), exist_ok=True)

    if a.check_only:
        ok, lines, _ = mw_feishu.check(app_id, app_secret, require_targets=False)
        print(f"[2/4] 凭证体检：{'通过' if ok else '未通过'}")
        for line in lines:
            print("      " + line)
        print(f"[3/4] env 文件：{a.env_file if os.path.exists(a.env_file) else '（还没生成）'}")
        print("[4/4] 只体检，未修改任何文件")
        return 0 if ok else 1

    print("[2/4] 校验应用凭证")
    if a.skip_verify:
        print("      跳过（--skip-verify）；上线前务必跑一次 --check-only")
    else:
        ok, lines, _ = mw_feishu.check(app_id, app_secret, require_targets=False)
        for line in lines:
            print("      " + line)
        if not ok:
            print("\n凭证没过，先别往下走。常见：app_id/app_secret 抄错、没加机器人能力、没发版。")
            return 1

    print("[3/4] 写 feishu.env + 建用户/订阅/绑定码")
    values = {
        "FEISHU_APP_ID": app_id,
        "FEISHU_APP_SECRET": app_secret,
        "FEISHU_BACKEND": env.get("FEISHU_BACKEND", "auto"),
        "BRIDGE_SECRET": bridge_secret,
        "BRIDGE_CHANNEL": "feishu",
        "PERM_DB": db_path,
        "GATEWAY_PORT": env.get("GATEWAY_PORT", "8089"),
        "HUB_CONFIG": a.config,
    }
    if os.environ.get("FEISHU_BASE"):
        values["FEISHU_BASE"] = os.environ["FEISHU_BASE"]
    write_env(a.env_file, values)

    uid, code, exp, sub = ensure_user(db_path, a.user, a.days, a.max_tags)
    print(f"      用户 #{uid} 「{a.user}」 到期 {time.strftime('%Y-%m-%d', time.localtime(sub['expire_at']))}"
          f"，tag 名额 {sub['max_tags']}")

    print("[4/4] 下一步（用户侧操作）")
    print(f"""
  1) 把绑定码发给用户：   {code}
     有效期：{time.strftime('%Y-%m-%d %H:%M', time.localtime(exp))}（72 小时，一次性）

  2) 用户在飞书里私聊机器人，发：
         /bind {code}
     绑定成功后机器人会回：到期时间 + tag 名额

  3) 用户继续发：
         /add 園田智代子      （多个用逗号：/add a,b）
         /list  /status  /del 关键词

  4) 你这边启动主机端（三个进程一体化）：
         cd mercari_watch\\hub
         python run_host.py
     然后抓到上新就会自动推到已绑定用户的飞书单聊。
""")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True, write_through=True)
    except Exception:
        pass
    raise SystemExit(main())
