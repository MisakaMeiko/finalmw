#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主机端 Hub：授权 + 收 tag + 统一抓取 + 分发推送。

角色分工
---------
    主机（你）    签 license、看谁在用、随时删 tag 或停用账号
    用户（客户）  只能提交 tag；间隔、配额、档案都改不了
    抓取          主机统一做：同一个 tag 被多个用户订阅，只请求一次，结果分发给所有人

一次完整生命周期
----------------
    POST /api/activate          ← 首启：用 license 换登记（token 由 license 下发）
    POST /api/submit            ← 用户交 tag 列表（≤ max_tags、字符白名单、去重、禁词拒收）
    [调度线程]                  ← 每 poll_interval 秒，把 active 且有配额的用户 tag 去重后抓一遍
                                  新商品 → 写进每个相关用户的 queues\\<user>.jsonl
    GET  /api/pull              ← 用户取消息；**返回前再校验一次 tag 仍在授权列表里**
    POST /api/admin/remove_tag  ← 主机删 tag：users 里删掉 + 队列里该 tag 的消息立刻丢弃

「删除即停」= 两道闸：**入队时**查一次 tags，**pull 返回前**再查一次，队列里的陈旧消息直接丢。
即使删除瞬间队列里还有旧消息，也不会再推给用户。

用法
----
    python hub_server.py                 # 常驻（读 config.hub.ini）
    python hub_server.py --once          # 只跑一轮抓取就退出（调试验证用）
    python hub_server.py --port 8787     # 临时改端口
"""

import argparse
from http_guard import read_json, BoundedHTTPServer
import hashlib
import secrets
import configparser
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "py"))

import mw_api          # noqa: E402  抓取
import mw_auth
from reliable_store import ReliableStore
import mw_license      # noqa: E402  许可证验签
import mw_store        # noqa: E402  Seen（每 tag 去重）/ History（可选存档）
import sched as mw_sched  # noqa: E402  分层刷新 + 预算 + 并发

DEFAULTS = {
    "host": "127.0.0.1",
    "port": "8787",
    "admin_key": "change-me",
    "data_dir": "hub_data",
    "poll_interval": "30",
    "max_rps": "4",
    "page_size": "120",
    "pages": "1",
    "baseline_pages": "2",
    "archive": "1",
    "proxy": "none",
    "workers": "6",
    "default_scan": "30",
    "max_item_age_hours": "24",
}

TAG_MAX_LEN = 40


def _safe(name):
    out = "".join("_" if c in '<>:"/\\|?*' else c for c in name).strip().strip(".")
    return out or "tag"


def _parse_default_scan(cfg):
    """检测频率只有一个来源：用户身上绑定的 scan_interval。

    没单独设过的人用这个默认值；旧配置里的 tiers=... 会被忽略
    （不再按订阅人数分档），保留该行只为不让老 ini 报错。
    """
    raw = str(cfg.get("default_scan") or "").strip()
    try:
        v = int(float(raw))
    except ValueError:
        v = mw_sched.DEFAULT_SCAN
    return v if v > 0 else mw_sched.DEFAULT_SCAN


class Pacer:
    """全局令牌桶：所有 tag 共用，保证整体不超过 max_rps（站点安全线实测 4）。"""

    def __init__(self, max_rps):
        self.lock = threading.Lock()
        self.max_rps = max(0.0, float(max_rps or 0))
        self.interval = (1.0 / self.max_rps) if self.max_rps > 0 else 0.0
        self.next_t = time.time()

    def wait(self):
        if not self.interval:
            return
        with self.lock:
            now = time.time()
            t = max(now, self.next_t)
            self.next_t = t + self.interval
        if t > now:
            time.sleep(t - now)


class Hub:
    # ------------------------------------------------------------ 初始化
    def __init__(self, cfg):
        self.cfg = cfg
        self.root = os.path.abspath(os.path.join(HERE, cfg["data_dir"]))
        for sub in ("users", "queues", "seen", "history", "logs"):
            os.makedirs(os.path.join(self.root, sub), exist_ok=True)
        self.lock = threading.RLock()
        self.log_path = os.path.join(self.root, "logs", "hub.log")
        self.log_max_bytes = 8 * 1024 * 1024        # 单文件 8 MB 后轮转成 hub.log.1
        self.logf = open(self.log_path, "a", encoding="utf-8", buffering=1)
        self.pacer = Pacer(float(cfg["max_rps"]))
        self.tag_state = mw_sched.TagState(os.path.join(self.root, "tag_state.json"))
        self.default_scan = _parse_default_scan(cfg)
        self.max_item_age = int(float(cfg.get("max_item_age_hours") or 24) * 3600)
        self.runner = mw_sched.Runner(0,
                                      int(cfg.get("workers", "6") or 6))
        db_path = os.environ.get("PERM_DB") or cfg.get("perm_db") or ""
        self.sql = ReliableStore(os.path.join(HERE, db_path)) if db_path else None
        self._clients = []
        self._client_local = threading.local()
        self.hist = mw_store.History(os.path.join(self.root, "history"))
        self.stop = threading.Event()
        self.client = None
        self._mid = self._load_mid()
        self.login_codes = {}  # 仅保存摘要；重启后未兑换码与会话全部失效
        self.sessions = {}

    def issue_login_code(self, user):
        if not isinstance(user, str) or not user or _safe(user) != user:
            return 400, {"ok": False, "error": "无效用户名"}
        with self.lock:
            now = time.time()
            self.login_codes = {k: v for k, v in self.login_codes.items()
                                if v["expire"] > now and v["user"] != user}
            code = secrets.token_hex(16).upper()
            self.login_codes[hashlib.sha256(code.encode()).hexdigest()] = {
                "user": user, "expire": now + 600}
        return 200, {"ok": True, "user": user, "license_code": code,
                     "expires_at": int(now + 600), "expires_in": 600}

    def check_session(self, user, token, session):
        with self.lock:
            auth = self.sessions.get(session)
            rec = self.load_user(user)
            return bool(auth and auth == (user, token) and rec
                        and rec.get("token") == token and rec.get("active")
                        and int((rec.get("license") or {}).get("expire") or 0) > time.time())

    def log(self, msg):
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
        with self.lock:
            try:
                if self.logf.tell() > self.log_max_bytes:
                    self.logf.close()
                    try:
                        os.replace(self.log_path, self.log_path + ".1")
                    except OSError:
                        pass
                    self.logf = open(self.log_path, "a", encoding="utf-8", buffering=1)
            except Exception:
                pass
            self.logf.write(line + "\n")
        print(line, flush=True)

    # ------------------------------------------------------------ 存储
    def _upath(self, user):
        return os.path.join(self.root, "users", _safe(user) + ".json")

    def _qpath(self, user):
        return os.path.join(self.root, "queues", _safe(user) + ".jsonl")

    def _spath(self, tag):
        return os.path.join(self.root, "seen", _safe(tag) + ".json")

    def load_user(self, user):
        try:
            with open(self._upath(user), "r", encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return None

    def save_user(self, rec):
        p = self._upath(rec["user"])
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False, indent=1)
        os.replace(tmp, p)

    def all_users(self):
        out = []
        for fn in sorted(os.listdir(os.path.join(self.root, "users"))):
            if fn.endswith(".json") and not fn.startswith("."):
                rec = self.load_user(fn[:-5])
                if rec:
                    out.append(rec)
        return out

    def _load_mid(self):
        try:
            with open(os.path.join(self.root, "state.json"), "r", encoding="utf-8") as f:
                return int(json.load(f).get("mid") or 0)
        except Exception:
            return 0

    def next_mid(self):
        with self.lock:
            self._mid += 1
            with open(os.path.join(self.root, "state.json"), "w", encoding="utf-8") as f:
                json.dump({"mid": self._mid}, f)
            return self._mid

    # ------------------------------------------------------------ 队列
    def _read_queue(self, user):
        out = []
        try:
            with open(self._qpath(user), "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            out.append(json.loads(line))
                        except json.JSONDecodeError:
                            continue
        except FileNotFoundError:
            pass
        return out

    def _write_queue(self, user, msgs):
        p = self._qpath(user)
        if not msgs:
            try:
                os.remove(p)
            except FileNotFoundError:
                pass
            return
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for m in msgs:
                f.write(json.dumps(m, ensure_ascii=False) + "\n")
        os.replace(tmp, p)

    def enqueue(self, user, tag, items):
        msg = {"mid": self.next_mid(), "tag": tag, "ts": int(time.time()),
               "items": [{"id": it["id"], "title": it.get("title") or it["id"],
                          "price": int(it.get("price") or 0),
                          "thumb": it.get("thumb") or "",
                          "url": it.get("url") or ""} for it in items]}
        with self.lock:
            with open(self._qpath(user), "a", encoding="utf-8") as f:
                f.write(json.dumps(msg, ensure_ascii=False) + "\n")

    def drop_queue_tag(self, user, tag):
        """删掉队列里某个 tag 的待发消息（删除 tag 时立刻生效）。"""
        with self.lock:
            msgs = self._read_queue(user)
            keep = [m for m in msgs if m.get("tag") != tag]
            self._write_queue(user, keep)
            return len(msgs) - len(keep)

    def drop_queue_except(self, user, allowed):
        with self.lock:
            msgs = self._read_queue(user)
            keep = [m for m in msgs if m.get("tag") in allowed]
            self._write_queue(user, keep)
            return len(msgs) - len(keep)

    # ------------------------------------------------------------ 授权
    def activate(self, user, lic, license_code=""):
        if not isinstance(user, str) or not user or _safe(user) != user:
            return 400, {"ok": False, "error": "无效用户名"}
        if not isinstance(license_code, str) or len(license_code.strip()) != 32:
            return 403, {"ok": False, "error": "必须输入主机提供的十分钟 license 认证码"}
        digest = hashlib.sha256(license_code.strip().upper().encode()).hexdigest()
        # 整个兑换过程持锁，保证一次性使用且并发不可重放。
        with self.lock:
            grant = self.login_codes.get(digest)
            if not grant or grant["user"] != user or time.time() >= grant["expire"]:
                return 403, {"ok": False, "error": "license 认证码无效、已过期或已使用"}
            code, result = self._activate_license(user, lic)
            if code != 200:
                return code, result
            rec = self.load_user(user)
            if not rec.get("active"):
                return 403, {"ok": False, "error": "账号已被主机停用"}
            self.login_codes.pop(digest, None)
            session = secrets.token_urlsafe(32)
            self.sessions[session] = (user, rec["token"])
            return 200, {**result, "session_token": session}

    def _activate_license(self, user, lic):
        ok, why = mw_license.verify(lic)
        if not ok:
            return 403, {"ok": False, "error": why}
        if str(lic.get("user")) != str(user):
            return 400, {"ok": False, "error": "license 里的用户与请求不一致"}
        with self.lock:
            rec = self.load_user(user)
            now = int(time.time())
            if rec is None:
                rec = {
                    "user": user, "token": lic["client_token"], "active": True,
                    "tags": [], "banned": [],
                    "max_tags": int(lic["max_tags"]),
                    "req_total": int(lic["req_total"]),
                    "req_per_min": int(lic["req_per_min"]),
                    "quota_used": 0, "win": [], "created": now, "last_seen": now,
                    "license": lic,
                }
                self.log(f"[激活] {user}: 上限 {rec['max_tags']} 个 tag, "
                         f"额度 {rec['req_total']} 次 / {rec['req_per_min']} 每分钟")
            else:
                # token 为空 = 主机主动解绑（reset_device），允许这次重新绑定
                if rec.get("token") and rec.get("token") != lic.get("client_token"):
                    return 409, {"ok": False,
                                 "error": "该用户已在另一份安装上激活；换机请让主机 reset_device"}
                rec["token"] = lic["client_token"]
                rec["license"] = lic
                rec["last_seen"] = now
                # 注意：**不覆盖** max_tags / req_total / req_per_min。
                # 配额以主机端为准（hub_admin quota 改过的值不会被客户端重启冲回去）；
                # license 只决定「最初授权」和「有效期」。
                self.log(f"[激活] {user}: 重新激活（配额以主机端为准）")
            self.save_user(rec)
        return 200, {"ok": True, **self.status(user)}

    def status(self, user):
        rec = self.load_user(user)
        if rec is None:
            return {"ok": False, "error": "未激活"}
        left = max(0, int(rec["req_total"]) - int(rec["quota_used"]))
        return {"ok": True, "user": user, "active": bool(rec["active"]),
                "tags": rec["tags"], "max_tags": rec["max_tags"],
                "tags_left": max(0, rec["max_tags"] - len(rec["tags"])),
                "quota_used": rec["quota_used"], "req_total": rec["req_total"],
                "req_per_min": rec["req_per_min"],
                "quota_left": left, "quota_exhausted": left <= 0,
                "banned": rec.get("banned", []), "note": rec.get("note", ""),
                "expire": rec.get("license", {}).get("expire")}

    # ------------------------------------------------------------ 用户提交
    def clean_tags(self, tags):
        out, seen = [], set()
        for t in tags or []:
            if not isinstance(t, str):
                continue
            t = t.replace("\t", " ").replace("\n", " ").replace("\r", " ").strip()
            if not t or len(t) > TAG_MAX_LEN or t in seen:
                continue
            seen.add(t)
            out.append(t)
        return out

    def submit(self, user, tags):
        with self.lock:
            rec = self.load_user(user)
            if rec is None:
                return 403, {"ok": False, "error": "未激活，请先 activate"}
            if not rec.get("active"):
                return 403, {"ok": False, "error": "账号已被主机停用"}
            cleaned = self.clean_tags(tags)
            banned = [t for t in cleaned if t in rec.get("banned", [])]
            cleaned = [t for t in cleaned if t not in banned]
            if len(cleaned) > rec["max_tags"]:
                return 400, {"ok": False,
                             "error": f"最多 {rec['max_tags']} 个 tag（收到 {len(cleaned)} 个）"}
            if not cleaned:
                return 400, {"ok": False, "error": "没有可用的 tag"}
            old = set(rec["tags"])
            rec["tags"] = cleaned
            self.save_user(rec)
            dropped = self.drop_queue_except(user, set(cleaned))
        self.log(f"[提交] {user}: {len(cleaned)} 个 tag -> {' | '.join(cleaned)}"
                 + (f"（丢弃 {dropped} 条旧消息）" if dropped else "")
                 + (f"（拒收禁词 {banned}）" if banned else ""))
        return 200, {"ok": True, "added": sorted(set(cleaned) - old),
                     "removed": sorted(old - set(cleaned)),
                     "banned": banned, **self.status(user)}

    def remove_tag(self, user, tag, ban=False):
        """主机删 tag：从授权列表移除 + 队列里该 tag 的消息立刻丢弃。"""
        with self.lock:
            rec = self.load_user(user)
            if rec is None:
                return 404, {"ok": False, "error": "用户不存在"}
            had = tag in rec.get("tags", [])
            rec["tags"] = [t for t in rec.get("tags", []) if t != tag]
            if ban and tag not in rec.get("banned", []):
                rec.setdefault("banned", []).append(tag)
            self.save_user(rec)
            dropped = self.drop_queue_tag(user, tag)
        self.log(f"[删tag] {user}: {tag}（{'已存在' if had else '本来没有'}, "
                 f"丢弃 {dropped} 条待发消息{', 已加入禁词' if ban else ''}）")
        return 200, {"ok": True, "removed": tag, "dropped": dropped,
                     "banned": bool(ban), **self.status(user)}

    def set_active(self, user, active):
        with self.lock:
            rec = self.load_user(user)
            if rec is None:
                return 404, {"ok": False, "error": "用户不存在"}
            rec["active"] = bool(active)
            self.save_user(rec)
            if not active:
                dropped = self.drop_queue_except(user, set())
            else:
                dropped = 0
        self.log(f"[{'停用' if not active else '启用'}] {user}"
                 + (f"（清空 {dropped} 条待发消息）" if dropped else ""))
        return 200, {"ok": True, "user": user, "active": bool(active), **self.status(user)}

    def clear_tags(self, user):
        """主机清空某用户全部 tag（并丢弃其待发消息）。"""
        with self.lock:
            rec = self.load_user(user)
            if rec is None:
                return 404, {"ok": False, "error": "用户不存在"}
            old = list(rec.get("tags", []))
            rec["tags"] = []
            self.save_user(rec)
            dropped = self.drop_queue_except(user, set())
        self.log(f"[清空] {user}: 移除 {len(old)} 个 tag, 丢弃 {dropped} 条待发消息")
        return 200, {"ok": True, "removed": old, "dropped": dropped, **self.status(user)}

    def reset_device(self, user):
        """解绑当前安装：下次 activate 会绑定新 license 的 token，配额和 tag 保留。"""
        with self.lock:
            rec = self.load_user(user)
            if rec is None:
                return 404, {"ok": False, "error": "用户不存在"}
            rec["token"] = ""
            self.save_user(rec)
        self.log(f"[解绑] {user}: 已允许换机重新激活")
        return 200, {"ok": True, "user": user, "note": "下次启动客户端会重新绑定"}

    def set_quota(self, user, req_total=None, req_per_min=None, max_tags=None,
                  reset_used=False, note=None):
        """续费 / 改配额 / 收缩 tag 名额。

        - 只传想改的项，其余不动；
        - max_tags 调小时，超出的 tag 按提交顺序截断（留下的继续抓，删掉的立刻停推）；
        - reset_used=True 相当于"续费"：已用次数清零。
        """
        with self.lock:
            rec = self.load_user(user)
            if rec is None:
                return 404, {"ok": False, "error": "用户不存在"}
            before = {"max_tags": rec["max_tags"], "req_total": rec["req_total"],
                      "req_per_min": rec["req_per_min"], "quota_used": rec["quota_used"]}
            if req_total is not None:
                rec["req_total"] = max(0, int(req_total))
            if req_per_min is not None:
                rec["req_per_min"] = max(1, int(req_per_min))
            dropped_tags = []
            if max_tags is not None:
                rec["max_tags"] = max(0, int(max_tags))
                if len(rec["tags"]) > rec["max_tags"]:
                    dropped_tags = rec["tags"][rec["max_tags"]:]
                    rec["tags"] = rec["tags"][:rec["max_tags"]]
            if reset_used:
                rec["quota_used"] = 0
                rec["win"] = []
            if note is not None:
                rec["note"] = str(note)
            rec["quota_exhausted"] = int(rec["quota_used"]) >= int(rec["req_total"])
            self.save_user(rec)
            dropped_msgs = 0
            for t in dropped_tags:
                dropped_msgs += self.drop_queue_tag(user, t)
        self.log(f"[配额] {user}: {before['quota_used']}/{before['req_total']} → "
                 f"{rec['quota_used']}/{rec['req_total']}"
                 f"（每分钟 {before['req_per_min']}→{rec['req_per_min']}），"
                 f"tag 名额 {before['max_tags']}→{rec['max_tags']}"
                 + (f"，截断 {dropped_tags} 并丢弃 {dropped_msgs} 条消息" if dropped_tags else ""))
        return 200, {"ok": True, "dropped_tags": dropped_tags,
                     "dropped_messages": dropped_msgs, **self.status(user)}

    # ------------------------------------------------------------ 配额
    def charge(self, user):
        if self.sql is not None:
            return self.sql.charge_user(user)
        """一轮里某个 (用户, tag) 记 1 次请求：扣总配额 + 每分钟窗口。"""
        with self.lock:
            rec = self.load_user(user)
            if rec is None or not rec.get("active"):
                return False
            used, total = int(rec["quota_used"]), int(rec["req_total"])
            if used >= total:
                if not rec.get("quota_exhausted"):
                    rec["quota_exhausted"] = True
                    self.save_user(rec)
                    self.log(f"[配额] {user}: 用尽（{used}/{total}），此后不再抓取")
                return False
            now = time.time()
            win = [t for t in rec.get("win", []) if now - t < 60]
            if len(win) >= int(rec["req_per_min"]):
                rec["win"] = win
                self.save_user(rec)
                return False
            win.append(now)
            rec["win"] = win
            rec["quota_used"] = used + 1
            rec["quota_exhausted"] = False
            rec["last_seen"] = int(now)
            self.save_user(rec)
            return True

    # ------------------------------------------------------------ 抓取
    def plan(self):
        if self.sql is not None:
            return self.sql.scrape_plan()
        """{tag: [user, ...]}，只含 active / 有配额 / 未被 ban 的订阅。"""
        with self.lock:
            plan = {}
            for rec in self.all_users():
                if not rec.get("active"):
                    continue
                if int(rec["quota_used"]) >= int(rec["req_total"]):
                    continue
                for tag in rec.get("tags", []):
                    if tag in rec.get("banned", []):
                        continue
                    plan.setdefault(tag, []).append(rec["user"])
            return plan

    def detect_new(self, tag, items):
        """首次见到的 tag 只建基线（不推送），之后按 seen 做差集。"""
        p = self._spath(tag)
        first = not os.path.exists(p)
        seen = mw_store.Seen(p)
        if first:
            seen.seed(tag, items)
            self.log(f"[基线] {tag}: 登记 {len(items)} 件在售商品（不推送）")
            return []
        return seen.check_and_add(tag, items)

    def run_once(self):
        """一轮：按订阅人数分层，取预算内最该抓的 tag，并发抓完。

        预算 = max_rps × poll_interval，即这一轮"合法"能发多少个请求。
        全部 tag 都到点时才可能顶满预算；正常情况下分层刷新会让热门词
        先跑、冷门词隔几轮跑一次，同样预算喂更多用户。
        """
        plan = self.plan()
        if not plan:
            self.log("[空闲] 没有可抓取的 tag")
            return 0
        interval = max(1.0, float(self.cfg["poll_interval"]))
        budget = max(1, int(round(float(self.cfg["max_rps"]) * interval)))
        # 频率只认订阅者 userid 上绑定的 scan_interval；同 tag 多人订阅取最快者
        intervals = (self.sql.tag_intervals(plan, self.default_scan)
                     if self.sql is not None else {})
        due = mw_sched.pick_due(plan, self.tag_state, budget,
                                intervals=intervals, default=self.default_scan)
        if not due:
            self.log(f"[空闲] {len(plan)} 个 tag 都未到刷新时间")
            return 0
        for t in due:                     # 先标记，避免同一轮内被重复挑中
            self.tag_state.mark(t["tag"])
        results = self.runner.map(self.scrape_tag, due)
        self.tag_state.prune(set(plan))
        self.tag_state.save()

        done = 0
        for task, res in results:
            if isinstance(res, Exception):
                self.log(f"[错误] {task['tag']}: {type(res).__name__}: {res}")
            elif res is not None:
                done += 1
        if len(due) >= budget:
            n_due = mw_sched.explain(plan, self.tag_state, budget,
                                     intervals=intervals,
                                     default=self.default_scan)["due"]
            self.log(f"[预算] 本轮顶满 {budget} 个请求，还有 {n_due} 个 tag 已到点未抓")
        return done

    def get_fetch_client(self):
        client = getattr(self._client_local, "client", None)
        if client is None:
            if self.client is None:
                raise RuntimeError("抓取客户端未初始化")
            client = mw_auth.Client(self.client.data_dir, proxy=self.client.proxy,
                                    timeout=self.client.timeout, retry_max=self.client.retry_max,
                                    country_code=self.client.country_code)
            client.request_pacer = self.pacer
            self._client_local.client = client
            with self.lock:
                self._clients.append(client)
        return client

    def scrape_tag(self, task):
        """并发单元：一个 tag 一次抓取。返回 (tag, 新增数) 或 None（无人扣费）。"""
        tag, users = task["tag"], task["users"]
        if self.stop.is_set():
            return None
        charged = [u for u in users if self.charge(u)]
        if not charged:
            return None
        first = (not self.sql.has_baseline(tag)) if self.sql is not None else not os.path.exists(self._spath(tag))
        pages = int(self.cfg["baseline_pages"] if first else self.cfg["pages"])
        want = int(self.cfg["page_size"]) * max(1, pages)
        t0 = time.time()
        try:
            res = mw_api.fetch(self.get_fetch_client(), tag, want=want,
                               page_size=int(self.cfg["page_size"]),
                               max_pages=pages,
                               sort=mw_api.SORT_CREATED)
        except Exception as e:                      # 任何异常都不能让调度线程死
            self.log(f"[错误] {tag}: {type(e).__name__}: {e}")
            raise
        ms = int((time.time() - t0) * 1000)
        items = res["items"]
        if self.sql is not None:
            if not items:
                self.log(f"[空结果] {tag}: 不覆盖基线，不推送；后续轮次重新检查")
                return tag, 0
            count, stale = self.sql.observe_and_enqueue(
                tag, items, charged, default_scan=self.default_scan,
                max_age_sec=self.max_item_age)
            same = max(0, len(items) - count - stale)
            extra = f" · 旧货跳过 {stale}" if stale else ""
            self.log(f"[抓取] {tag}: 页面 {len(items)} 条 · 新增 {count} · 无变化 {same}{extra}")
            return tag, count
        new = self.detect_new(tag, items)
        if self.cfg.get("archive", "1") == "1":
            try:
                self.hist.observe(tag, items)
            except Exception as e:
                self.log(f"[档案] {tag}: 写入失败 {e}")
        if new:
            for u in charged:
                self.enqueue(u, tag, new)
            self.log(f"[上新] {tag}: {len(new)} 件（{ms} ms，{task['freq']}s 档，"
                     f"订阅 {len(users)}）→ {len(charged)} 个用户 {charged}")
        else:
            self.log(f"[抓取] {tag}: {len(items)} 条 无新增（{ms} ms）")
        return tag, len(new)

    def run(self):
        self.log(f"[调度] 每 {self.cfg['poll_interval']}s 一轮，全局上限 {self.cfg['max_rps']} req/s")
        while not self.stop.is_set():
            t0 = time.time()
            n = self.run_once()
            self.log(f"[轮次] 抓了 {n} 个 tag，用时 {int((time.time()-t0)*1000)} ms")
            # 可分片睡眠，便于 Ctrl+C / 停服
            nxt = max(0.1, float(self.cfg["poll_interval"]))
            end = time.time() + nxt
            while time.time() < end and not self.stop.is_set():
                time.sleep(min(1.0, end - time.time()))

    def shutdown(self):
        self.stop.set()
        for client in self._clients:
            client.close()
        try:
            self.tag_state.save()
        except Exception:
            pass
        try:
            self.runner.close()
        except Exception:
            pass
        try:
            if self.client:
                self.client.close()
        except Exception:
            pass


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "MercariHub/1.0"
    hub = None            # main() 里注入
    admin_key = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, fmt, *args):        # 交给 Hub 自己的日志，别污染 stderr
        pass

    # ---------- 基础
    def _send(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        return read_json(self)

    def _user(self):
        """用户端鉴权：X-User + X-Token（token 来自 license）。返回 (user, rec) 或 (None, None)。"""
        u = (self.headers.get("X-User") or "").strip()
        t = (self.headers.get("X-Token") or "").strip()
        if not u or not t:
            return None, None
        session = (self.headers.get("X-Session") or "").strip()
        if not self.hub.check_session(u, t, session):
            return None, None
        rec = self.hub.load_user(u)
        return u, rec

    def _admin(self):
        key = self.admin_key or ""
        return bool(key) and secrets.compare_digest((self.headers.get("X-Admin-Key") or "").encode(), key.encode())

    # ---------- 路由
    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            if u.path == "/health":
                return self._send(200, {"ok": True, "ts": int(time.time())})

            if u.path == "/api/pull":
                user, rec = self._user()
                if not user:
                    return self._send(403, {"ok": False, "error": "鉴权失败"})
                since = int(q.get("since") or 0)
                return self._send(200, self.hub_pull(user, since))

            if u.path == "/api/status":
                user, rec = self._user()
                if not user:
                    return self._send(403, {"ok": False, "error": "鉴权失败"})
                return self._send(200, self.hub.status(user))

            if u.path == "/api/admin/state":
                if not self._admin():
                    return self._send(403, {"ok": False, "error": "admin key 不对"})
                return self._send(200, self.admin_state())
        except Exception as e:
            return self._send(500, {"ok": False, "error": "请求失败"})
        return self._send(404, {"ok": False, "error": "no such endpoint"})

    def do_POST(self):
        u = urlparse(self.path)
        try:
            body = self._body()
            if u.path == "/api/activate":
                user = (body.get("user") or "").strip()
                lic = body.get("license") or {}
                if not user or not isinstance(lic, dict):
                    return self._send(400, {"ok": False, "error": "缺 user / license"})
                code, out = self.hub.activate(user, lic, body.get("license_code", ""))
                return self._send(code, out)

            if u.path == "/api/submit":
                user, rec = self._user()
                if not user:
                    return self._send(403, {"ok": False, "error": "鉴权失败"})
                extra = sorted(set(body) - {"tags"})
                if extra:                     # 用户端只能提交关键词
                    return self._send(400, {"ok": False,
                                            "error": "不接受字段: " + ", ".join(extra)})
                code, out = self.hub.submit(user, body.get("tags") or [])
                return self._send(code, out)

            if u.path.startswith("/api/admin/"):
                if not self._admin():
                    return self._send(403, {"ok": False, "error": "admin key 不对"})
                if u.path == "/api/admin/issue_license":
                    code, out = self.hub.issue_login_code(body.get("user"))
                    return self._send(code, out)
                if u.path == "/api/admin/remove_tag":
                    code, out = self.hub.remove_tag(
                        (body.get("user") or "").strip(), (body.get("tag") or "").strip(),
                        ban=bool(body.get("ban")))
                    return self._send(code, out)
                if u.path == "/api/admin/set_active":
                    code, out = self.hub.set_active(
                        (body.get("user") or "").strip(), bool(body.get("active")))
                    return self._send(code, out)
                if u.path == "/api/admin/set_quota":
                    code, out = self.hub.set_quota(
                        (body.get("user") or "").strip(),
                        req_total=body.get("req_total"),
                        req_per_min=body.get("req_per_min"),
                        max_tags=body.get("max_tags"),
                        reset_used=bool(body.get("reset_used")),
                        note=body.get("note"))
                    return self._send(code, out)
                if u.path == "/api/admin/clear_tags":
                    code, out = self.hub.clear_tags((body.get("user") or "").strip())
                    return self._send(code, out)
                if u.path == "/api/admin/reset_device":
                    code, out = self.hub.reset_device((body.get("user") or "").strip())
                    return self._send(code, out)
        except Exception as e:
            return self._send(500, {"ok": False, "error": "请求失败"})
        return self._send(404, {"ok": False, "error": "no such endpoint"})

    # ---------- 具体实现
    def hub_pull(self, user, since):
        """取消息：**返回前再校验 tag 是否仍在授权列表里**（删除即停的第二道闸）。

        语义：取走即确认（ACK）。返回给客户端的消息会同时从队列删除；
        客户端记住 `server_mid` 作为下次的 `since` 即可。被删 tag 的陈旧消息一律丢弃。
        """
        with self.hub.lock:
            rec = self.hub.load_user(user)
            if rec is None:
                return {"ok": False, "error": "未激活"}
            allowed = set(rec.get("tags", []))
            out, dropped = [], 0
            for msg in self.hub._read_queue(user):
                if msg.get("tag") not in allowed:
                    dropped += 1          # 删除即停：tag 已不在授权里 → 丢弃，不推
                    continue
                if msg["mid"] > since:
                    out.append(msg)
                else:
                    dropped += 1          # 客户端已确认过或序号更旧
            self.hub._write_queue(user, [])   # 取走即清空（ACK 语义）
            mid = self.hub._mid
        if dropped:
            self.hub.log(f"[队列] {user}: 丢弃 {dropped} 条过期/无授权消息")
        st = self.hub.status(user)
        return {"ok": True, "messages": out, "server_mid": mid,
                "tags": st["tags"], "active": st["active"],
                "quota_left": st["quota_left"], "quota_exhausted": st["quota_exhausted"]}

    def admin_state(self):
        rows = []
        for rec in self.hub.all_users():
            left = max(0, int(rec["req_total"]) - int(rec["quota_used"]))
            rows.append({"user": rec["user"], "active": rec["active"],
                         "tags": rec["tags"], "banned": rec.get("banned", []),
                         "quota": f"{rec['quota_used']}/{rec['req_total']}",
                         "quota_left": left, "quota_exhausted": left <= 0,
                         "max_tags": rec["max_tags"],
                         "per_min": rec["req_per_min"],
                         "queue": len(self.hub._read_queue(rec["user"])),
                         "last_seen": rec.get("last_seen"),
                         "expire": (rec.get("license") or {}).get("expire"),
                         "note": rec.get("note", "")})
        return {"ok": True, "users": rows, "mid": self.hub._mid}


# ---------------------------------------------------------------- 入口
def load_config(path):
    cp = configparser.ConfigParser()
    cp.optionxform = str
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8-sig") as f:
            cp.read_file(f)
    cfg = dict(DEFAULTS)
    if cp.has_section("hub"):
        for k, v in cp.items("hub"):
            cfg[k.strip()] = (v or "").strip()
    return cfg


def main(argv=None):
    ap = argparse.ArgumentParser(description="Mercari Hub（主机端）")
    ap.add_argument("--config", default=os.path.join(HERE, "config.hub.ini"))
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--once", action="store_true", help="只跑一轮抓取就退出")
    a = ap.parse_args(argv)

    cfg = load_config(a.config)
    if a.host:
        cfg["host"] = a.host
    if a.port:
        cfg["port"] = str(a.port)

    hub = Hub(cfg)
    Handler.hub = hub
    Handler.admin_key = cfg["admin_key"]

    proxy = (cfg.get("proxy") or "none").lower()
    alt = "none" if proxy in ("", "none", "direct", "-") else "127.0.0.1:7890"
    hub.client, notes = mw_api.pick_client(
        os.path.join(hub.root, "history"), prefer=cfg.get("proxy", "none"),
        alt=alt if proxy not in ("none", "") else "127.0.0.1:7890",
        country_code="HK", keyword="mercari", request_pacer=hub.pacer)
    hub.client.retry_max = 6
    hub.want = int(cfg["page_size"]) * max(1, int(cfg["pages"]))
    hub.log(f"[启动] 路由 {' / '.join(notes)} → {hub.client.info()['proxy']}; "
            f"间隔 {cfg['poll_interval']}s, 全局 {cfg['max_rps']} req/s")

    if a.once:
        n = hub.run_once()
        hub.log(f"[单轮] 抓了 {n} 个 tag，退出")
        return 0

    try:
        srv = BoundedHTTPServer((cfg["host"], int(cfg["port"])), Handler)
    except OSError as e:
        hub.log(f"[致命] 端口 {cfg['host']}:{cfg['port']} 起不来（{e}）。"
                f"是不是已经有一个 hub 在跑？用 hub_admin.py state 看一眼，"
                f"或换端口 --port 8788。")
        return 2
    srv.daemon_threads = True
    th = threading.Thread(target=srv.serve_forever, name="http", daemon=True)
    th.start()
    if cfg["admin_key"]:
        hub.log(f"[监听] http://{cfg['host']}:{cfg['port']}  (admin key configured)")
    else:
        hub.log(f"[监听] http://{cfg['host']}:{cfg['port']}  (警告：没配 admin_key，管理接口不可用)")
    try:
        hub.run()
    except KeyboardInterrupt:
        hub.log("[停止] Ctrl+C")
    finally:
        hub.shutdown()
        srv.shutdown()
    return 0


if __name__ == "__main__":
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(main())
