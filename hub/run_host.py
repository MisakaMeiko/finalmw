#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主机端一键启动：本地机器 ⇄ 飞书，四个进程编成一个。

    hub_server.py      抓 mercari → 判定上新 → 写 outbox（SQL 模式）
    bot_gateway.py     签名网关（只监听 127.0.0.1，适配器与 hub 之间的唯一通道）
    feishu_adapter.py  出站：outbox → 飞书单聊卡片；入站：长连接收 /bind /add
    webapp.py          可选：飞书网页应用（订阅页），要有公网 HTTPS 才开

凭据从 `hub/feishu.env` 读（`setup_feishu.py` 生成），也可以用环境变量覆盖。

用法：
    python setup_feishu.py --app-id cli_xxx --app-secret xxx --user 张三
    python run_host.py                 # 常驻
    python run_host.py --no-hub        # 只起网关+适配器（排障用，不抓取）
    python run_host.py --duration 20   # 跑 20 秒自检后自动退出
"""

import argparse
import os
import signal
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))

PROCS = {}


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


def wait_health(url, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        try:
            with urllib.request.urlopen(url + "/health", timeout=1) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


def start(name, args, env, log_dir):
    os.makedirs(log_dir, exist_ok=True)
    path = os.path.join(log_dir, name + ".log")
    f = open(path, "a", encoding="utf-8", buffering=1)
    f.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} start {name} =====\n")
    p = subprocess.Popen([sys.executable, "-X", "utf8", "-u"] + args, cwd=HERE, env=env,
                         stdout=f, stderr=subprocess.STDOUT)
    PROCS[name] = {"p": p, "log": path, "f": f}
    print(f"  [启动] {name:<14} pid={p.pid}  log={os.path.relpath(path, HERE)}")
    return p


def tail(path, n=6):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return "".join(f.readlines()[-n:]).rstrip()
    except Exception:
        return ""


def stop_all():
    for name, rec in PROCS.items():
        p = rec["p"]
        if p.poll() is None:
            p.terminate()
    end = time.time() + 8
    for name, rec in PROCS.items():
        p = rec["p"]
        while p.poll() is None and time.time() < end:
            time.sleep(0.1)
        if p.poll() is None:
            p.kill()
        try:
            rec["f"].close()
        except Exception:
            pass


def port_busy(port, host="127.0.0.1", timeout=0.6):
    """能连上就说明已经有人在监听。比 bind 探测可靠：Windows 下两个 socket
    可以同时 bind 同一端口（allow_reuse_address），bind 测不出来，但会真的
    变成"两套实例抢同一条飞书长连接"，消息被随机分给其中一套。"""
    import socket
    s = socket.socket()
    s.settimeout(timeout)
    try:
        return s.connect_ex((host, int(port))) == 0
    finally:
        s.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description="Mercari Hub 主机端一键启动（飞书客户端）")
    ap.add_argument("--env-file", default=os.path.join(HERE, "feishu.env"))
    ap.add_argument("--config", default="", help="hub 配置，默认读 env 里的 HUB_CONFIG")
    ap.add_argument("--no-hub", action="store_true", help="不起抓取进程（只验证飞书链路）")
    ap.add_argument("--no-inbound", action="store_true",
                    help="不建长连接（只做出站推送；排障/离线自检时用）")
    ap.add_argument("--with-webapp", action="store_true", help="额外起网页应用（需公网 HTTPS）")
    ap.add_argument("--interval", type=float, default=5.0,
                    help="适配器轮询 outbox 的间隔（秒，默认 5；越小越即时，开销可忽略）")
    ap.add_argument("--duration", type=float, default=0, help="跑 N 秒后自动退出（自检用）")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args(argv)

    env = read_env(a.env_file)
    env.update(os.environ)
    missing = [k for k in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "BRIDGE_SECRET") if not env.get(k)]
    if missing:
        print(f"feishu.env 缺 {', '.join(missing)}。先跑：\n"
              f"  python setup_feishu.py --app-id cli_xxx --app-secret xxx --user 你的用户名")
        return 2
    if len(env["BRIDGE_SECRET"]) < 32:
        print("BRIDGE_SECRET 至少 32 字符（setup_feishu.py 会自动生成）")
        return 2

    # 单实例前置检查：飞书长连接是"集群模式"，同一应用起两个客户端时消息只会
    # 随机投给其中一个。两套实例并存会导致「同一个人一会儿在、一会儿不在」，
    # 所以这里直接拒绝启动，而不是让两套互相抢消息。
    busy = [p for p in (env.get("GATEWAY_PORT", "8089"),) if port_busy(p)]
    if busy:
        print(f"网关端口 {', '.join(busy)} 已经有进程在监听 —— 说明已经有一份实例在跑。\n"
              f"  · 先确认：netstat -ano | findstr :{busy[0]}\n"
              f"  · 停掉旧实例（或在旧窗口 Ctrl+C）后再启动\n"
              f"  · 千万不要同时跑两份：飞书长连接会把同一条消息随机分给其中一个客户端")
        return 3

    db = env.get("PERM_DB") or os.path.join(HERE, "normalsql", "normalsql.db")
    if not os.path.isabs(db):
        db = os.path.join(HERE, db)
    env["PERM_DB"] = db
    gw_port = env.get("GATEWAY_PORT", "8089")
    gw_url = f"http://127.0.0.1:{gw_port}"
    env["GATEWAY_HOST"] = "127.0.0.1"
    env["GATEWAY_PORT"] = gw_port
    env.setdefault("BRIDGE_CHANNEL", "feishu")
    env["PYTHONIOENCODING"] = "utf-8"
    hub_cfg = a.config or env.get("HUB_CONFIG") or os.path.join(HERE, "config.hub.sql.ini")

    print("主机端启动")
    print(f"  应用     {env['FEISHU_APP_ID']}")
    print(f"  权限库   {db}{'' if os.path.exists(db) else '  ← 还不存在，先跑 setup_feishu.py'}")
    print(f"  网关     {gw_url}")
    print(f"  后端     {env.get('FEISHU_BACKEND', 'auto')}")
    print()

    log_dir = os.path.join(HERE, "logs")
    ok = True
    try:
        start("bot_gateway", ["bot_gateway.py"], env, log_dir)
        if not wait_health(gw_url):
            print("  网关 20 秒内没起来，先看 logs/bot_gateway.log：")
            print(tail(os.path.join(log_dir, "bot_gateway.log")))
            stop_all()
            return 3
        print(f"  [就绪] 网关 {gw_url}/health OK")

        adapter_args = ["feishu_adapter.py", "--gateway", gw_url, "--db", db,
                        "--interval", str(a.interval)]
        if a.verbose:
            adapter_args.append("--verbose")
        if not a.no_inbound:
            adapter_args.insert(1, "--inbound")
        start("feishu_adapter", adapter_args, env, log_dir)
        if not a.no_hub:
            start("hub_server", ["hub_server.py", "--config", hub_cfg], env, log_dir)
        if a.with_webapp:
            start("webapp", ["webapp.py"], env, log_dir)

        print("\n  进程在跑；Ctrl+C 停止。日志在 mercari_watch/hub/logs/")
        print("  收工自检：让用户私聊机器人发 /status，能回话就说明双向通了\n")

        deadline = time.time() + a.duration if a.duration else None
        while True:
            time.sleep(1.0)
            for name, rec in list(PROCS.items()):
                code = rec["p"].poll()
                if code is not None:
                    print(f"  [退出] {name} 退出码 {code}，日志尾部：")
                    print(tail(rec["log"]))
                    ok = False
                    raise SystemExit(1)
            if deadline and time.time() >= deadline:
                print("  [自检] 到时间，正常退出")
                break
    except KeyboardInterrupt:
        print("\n  [停止] Ctrl+C")
    finally:
        stop_all()
        for name in PROCS:
            print(f"\n--- {name}.log 尾部 ---")
            print(tail(PROCS[name]["log"]))
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True, write_through=True)
    except Exception:
        pass
    raise SystemExit(main())
