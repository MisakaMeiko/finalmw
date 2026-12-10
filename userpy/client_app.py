#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用户端：只能填 tag，然后同步到主机；主机按你的 tag 抓取并推送。

用户拿到的安装包里只有这四个文件：
    client_app.py    本文件
    license.json     主机签给你的授权（用公钥验签，改一个字节就失效）
    hub_pub.json     主机的公钥
    mw_notify.py     弹气泡用
外加一个 client.ini（主机地址 + 轮询间隔，由主机生成）。

能做什么：填 tag（不超过 license 里的 max_tags）、同步、收推送。
不能做什么：改抓取间隔、改配额、删 tag、看别人的数据 —— 这些只有主机能做。
要删 tag 只能联系主机，主机删完立刻停推（队列里的旧消息也会被丢弃）。

用法：
    python client_app.py                     # 图形界面
    python client_app.py --cli status        # 命令行：看授权与剩余配额
    python client_app.py --cli submit "園田智代子,genshin"
    python client_app.py --cli pull --since 0
"""

import argparse
import json
import os
import queue
import sys
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))

LICENSE_FILE = os.path.join(HERE, "license.json")
PUB_FILE = os.path.join(HERE, "hub_pub.json")
CONF_FILE = os.path.join(HERE, "client.ini")

TAG_MAX_LEN = 40


# ---------------------------------------------------------------- 本地配置
def load_conf():
    conf = {"hub_url": "http://127.0.0.1:8787", "poll_seconds": "20"}
    try:
        import configparser
        cp = configparser.ConfigParser()
        cp.optionxform = str
        with open(CONF_FILE, "r", encoding="utf-8-sig") as f:
            cp.read_file(f)
        if cp.has_section("client"):
            for k, v in cp.items("client"):
                conf[k.strip()] = (v or "").strip()
    except Exception:
        pass
    return conf


def load_license():
    with open(LICENSE_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def check_license(lic):
    """本地先验一遍签名：license 被改过就直接拒绝，连请求都不发。"""
    sys.path.insert(0, HERE)
    import mw_license
    pub = mw_license.load_pub(PUB_FILE)
    return mw_license.verify(lic, pub=pub)


# ---------------------------------------------------------------- HTTP
class Api:
    def __init__(self, base, user, token, timeout=20):
        self.base = base.rstrip("/")
        self.user = user
        self.token = token
        self.timeout = timeout
        self.session = ""

    def _call(self, method, path, body=None):
        if path != "/api/activate" and not self.session:
            return {"ok": False, "error": "未通过 license 认证，不提供服务"}
        url = self.base + path
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("X-User", self.user)
        req.add_header("X-Token", self.token)
        req.add_header("X-Session", self.session)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                return json.loads(e.read().decode("utf-8"))
            except Exception:
                return {"ok": False, "error": f"HTTP {e.code}"}
        except Exception as e:
            return {"ok": False, "error": f"连不上主机：{type(e).__name__}: {e}"}

    def activate(self, lic, license_code):
        self.session = ""
        if not license_code or not license_code.strip():
            return {"ok": False, "error": "未输入 license，不提供服务"}
        result = self._call("POST", "/api/activate", {
            "user": self.user, "license": lic, "license_code": license_code.strip()})
        if result.get("ok"):
            self.session = result.get("session_token") or ""
            if not self.session:
                return {"ok": False, "error": "主机未返回认证会话，请升级主机"}
        return result

    def status(self):
        return self._call("GET", "/api/status")

    def submit(self, tags):
        return self._call("POST", "/api/submit", {"tags": tags})

    def pull(self, since=0):
        return self._call("GET", f"/api/pull?since={int(since)}")


# ---------------------------------------------------------------- 推送展示
def toast(title, message):
    """优先用同目录的 mw_notify 弹气泡，没有就退回控制台。"""
    try:
        sys.path.insert(0, HERE)
        import mw_notify
        return mw_notify.toast(title, message)
    except Exception:
        print(f"[推送] {title}\n{message}")
        return False


def format_message(msg):
    items = msg.get("items") or []
    lines = []
    for it in items[:3]:
        lines.append(f"¥{it.get('price', 0)} {(it.get('title') or it.get('id'))[:40]}")
    if len(items) > 3:
        lines.append(f"…另有 {len(items) - 3} 件")
    return f"{msg.get('tag')} · 新上架 {len(items)} 件", "\n".join(lines)


# ---------------------------------------------------------------- CLI
def cmd_cli(a):
    conf = load_conf()
    lic = load_license()
    ok, why = check_license(lic)
    if not ok:
        print("许可证无效:", why)
        return 2
    api = Api(conf["hub_url"], lic["user"], lic["client_token"])

    try:
        license_code = input("请输入主机提供的 license（生成后10分钟内有效）：").strip()
    except (EOFError, KeyboardInterrupt):
        license_code = ""
    act = api.activate(lic, license_code)
    if not act.get("ok"):
        print("认证失败:", act.get("error"))
        return 3
    st = act
    if not st.get("active", True):
        print("注意：账号已被主机停用，提交与推送都会失败")

    if a.action == "status":
        print(f"用户 {lic['user']} @ {conf['hub_url']}")
        print(f"  tag {len(st['tags'])}/{st['max_tags']}  配额 {st['quota_used']}/{st['req_total']}"
              f"（剩 {st['quota_left']}）  激活 {st['active']}")
        print(f"  已提交: {' | '.join(st['tags']) or '（空）'}")
        return 0

    if a.action == "submit":
        tags = [t.strip() for t in (a.tags or "").split(",") if t.strip()]
        r = api.submit(tags)
        if not r.get("ok"):
            print("提交失败:", r.get("error"))
            return 4
        if r.get("banned"):
            print("主机拒收（已被拉黑，请联系主机）:", " | ".join(r["banned"]))
        if r.get("removed"):
            print("主机端已移除:", " | ".join(r["removed"]))
        print("已提交:", " | ".join(r["tags"]), f"（{len(r['tags'])}/{r['max_tags']}）")
        return 0

    if a.action == "pull":
        r = api.pull(since=a.since)
        if not r.get("ok"):
            print("拉取失败:", r.get("error"))
            return 5
        for m in r["messages"]:
            title, body = format_message(m)
            print(f"[{m['mid']}] {title}\n{body}")
            if a.notify:
                toast(title, body)
        if not r["messages"]:
            print("（没有新消息）")
        print(f"server_mid={r.get('server_mid')} 配额剩 {r.get('quota_left')}  "
              f"当前 tag: {' | '.join(r.get('tags') or []) or '（空）'}")
        return 0

    print("未知动作")
    return 1


# ---------------------------------------------------------------- GUI
def run_gui():
    import tkinter as tk
    from tkinter import messagebox, simpledialog

    conf = load_conf()
    lic = load_license()
    ok, why = check_license(lic)
    if not ok:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("许可证无效", why)
        return 2

    api = Api(conf["hub_url"], lic["user"], lic["client_token"])
    state = {"since": 0, "stop": False}
    poll_s = max(5, int(float(conf.get("poll_seconds") or 20)))

    root = tk.Tk()
    root.title(f"Mercari Watch · {lic['user']}")
    root.geometry("640x460")
    root.minsize(560, 400)
    try:
        root.attributes("-topmost", False)
    except Exception:
        pass

    # 认证成功之前不创建 tag 控件、不启动拉取线程。
    root.withdraw()
    license_code = simpledialog.askstring(
        "主机认证", "请输入主机提供的 license（生成后10分钟内有效）：", parent=root)
    act = api.activate(lic, license_code)
    if not act.get("ok"):
        messagebox.showerror("认证失败", act.get("error") or "未认证，不提供服务", parent=root)
        root.destroy()
        return 3
    root.deiconify()

    # 顶部：授权信息
    info = tk.StringVar(value="正在连接主机…")
    tk.Label(root, textvariable=info, anchor="w", justify="left",
             bg="#f3f4f6", padx=10, pady=8).pack(fill="x")

    body = tk.Frame(root, padx=12, pady=10)
    body.pack(fill="both", expand=True)

    tk.Label(body, text="输入 tag（只能添加，删除请联系主机）：", anchor="w").pack(fill="x")
    row = tk.Frame(body)
    row.pack(fill="x", pady=6)
    entry = tk.Entry(row)
    entry.pack(side="left", fill="x", expand=True)
    add_btn = tk.Button(row, text="添加", width=8)
    add_btn.pack(side="left", padx=6)

    tk.Label(body, text="已提交的 tag（只读）：", anchor="w").pack(fill="x", pady=(10, 2))
    lb = tk.Listbox(body, height=8, activestyle="none")
    lb.pack(fill="both", expand=True)

    bottom = tk.Frame(body)
    bottom.pack(fill="x", pady=8)
    sync_btn = tk.Button(bottom, text="同步到主机", width=14)
    sync_btn.pack(side="left")
    status = tk.StringVar(value="")
    tk.Label(bottom, textvariable=status, anchor="w", fg="#555").pack(side="left", padx=10)

    pending = []          # 本地待提交（最多 max_tags 个）
    remote = {"tags": [], "max_tags": int(lic["max_tags"])}
    ui_q = queue.Queue()  # 后台线程 → 主线程的 UI 更新通道

    def refresh_info(st):
        remote["max_tags"] = int(st.get("max_tags") or lic["max_tags"])
        info.set(
            f"用户 {lic['user']} · 可加 {remote['max_tags']} 个 tag · "
            f"配额 {st.get('quota_used', 0)}/{st.get('req_total', lic['req_total'])}"
            f"（剩 {st.get('quota_left', '-')}） · 主机 {conf['hub_url']}")
        lb.delete(0, "end")
        for t in st.get("tags") or []:
            lb.insert("end", t)
        remote["tags"] = list(st.get("tags") or [])
        pending.clear()
        status.set(f"已同步 · 最新序号 {st.get('server_mid', '-')}")
        if not st.get("active", True):
            status.set("账号已被主机停用，请联系主机")
        elif st.get("quota_exhausted"):
            status.set("配额已用尽，请联系主机续费")

    def on_add(_evt=None):
        t = entry.get().strip()
        if not t:
            return
        if len(t) > TAG_MAX_LEN:
            messagebox.showwarning("太长", f"tag 最长 {TAG_MAX_LEN} 个字符")
            return
        if t in remote["tags"] or t in pending:
            status.set("已经加过了")
            return
        if len(remote["tags"]) + len(pending) >= remote["max_tags"]:
            messagebox.showinfo("名额已满",
                                f"许可证最多 {remote['max_tags']} 个 tag。\n要换 tag 请联系主机删除。")
            return
        pending.append(t)
        lb.insert("end", f"{t}    ← 待同步")
        entry.delete(0, "end")
        status.set(f"待同步 {len(pending)} 个")

    def on_sync():
        if not pending:
            status.set("没有待同步的内容")
            return
        r = api.submit(remote["tags"] + pending)
        if not r.get("ok"):
            messagebox.showerror("同步失败", r.get("error") or "未知错误")
            return
        refresh_info(r)
        status.set("同步完成")

    def poll_loop():
        """后台线程只做网络 + 把 UI 更新塞进队列（tkinter 只能在主线程碰控件）。"""
        while not state["stop"]:
            r = api.pull(since=state["since"])
            if r.get("ok"):
                for m in r.get("messages") or []:
                    title, body_txt = format_message(m)
                    ui_q.put(lambda t=title, b=body_txt: toast(t, b))
                    state["since"] = max(state["since"], int(m["mid"]))
                if r.get("messages"):
                    ui_q.put(lambda rr=r: refresh_info(rr))
                if r.get("quota_exhausted"):
                    ui_q.put(lambda: status.set("配额已用尽，请联系主机"))
            else:
                ui_q.put(lambda e=r.get("error"): status.set(f"拉取失败：{e}"))
            for _ in range(poll_s):
                if state["stop"]:
                    return
                time.sleep(1)

    def pump_ui():
        try:
            while True:
                fn = ui_q.get_nowait()
                fn()
        except queue.Empty:
            pass
        root.after(300, pump_ui)

    add_btn.config(command=on_add)
    entry.bind("<Return>", on_add)
    sync_btn.config(command=on_sync)

    st = act
    if st.get("ok"):
        refresh_info(st)
    else:
        status.set("未激活：" + (st.get("error") or ""))

    threading.Thread(target=poll_loop, daemon=True, name="poll").start()
    pump_ui()

    def on_close():
        state["stop"] = True
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()
    return 0


# ---------------------------------------------------------------- 入口
def preflight():
    """启动前检查：缺 license.json / hub_pub.json 就给一句人话，别甩 traceback。"""
    return [p for p in (LICENSE_FILE, PUB_FILE) if not os.path.exists(p)]


def main(argv=None):
    ap = argparse.ArgumentParser(description="Mercari Watch 用户端（只能填 tag）")
    ap.add_argument("--cli", action="store_true", help="命令行模式")
    ap.add_argument("action", nargs="?", default="status",
                    choices=["status", "submit", "pull"])
    ap.add_argument("tags", nargs="?", default="", help="submit 用：逗号分隔")
    ap.add_argument("--since", type=int, default=0)
    ap.add_argument("--notify", action="store_true", help="pull 时顺便弹气泡")
    a = ap.parse_args(argv)

    missing = preflight()
    if missing:
        msg = ("缺少 " + " / ".join(os.path.basename(p) for p in missing)
               + "。\n请把主机发给你的 license.json 和 hub_pub.json\n放到这个目录：\n" + HERE)
        print(msg)
        if not a.cli:
            try:
                import tkinter as tk
                from tkinter import messagebox
                r = tk.Tk()
                r.withdraw()
                messagebox.showerror("缺少授权文件", msg)
                r.destroy()
            except Exception:
                pass
        return 2

    if a.cli:
        return cmd_cli(a)
    return run_gui()


if __name__ == "__main__":
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(main())
