#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""权限库：用户 / 微信身份 / 订阅（期限）/ 绑定码 / tag / 审计。

设计要点（与旧的 license.json 方案的区别）
------------------------------------------
    旧：期限写在被 ES256 签名的 license.json 里，用户端持有一份，
        想改期限只能重签 + 重打包 + 重装。
    新：期限只在服务器这一张 subscriptions 表里。用户端是微信，
        手上没有任何可被篡改或可被信任的副本，判定一律在主机侧。

    身份：identities(channel, uid) 唯一。openid / external_userid / wxid
          由微信平台产生，用户无法伪造，也不需要我们再签发会话。
    绑定码：bind_codes 只存 sha256 摘要，一次性，过期/吊销即废。
    期限：subscriptions.expire_at 是**唯一权威**，UTC 秒。
          每次改动写 sub_audit 并 version+1，可追溯、可回滚。

时间约定：库里全部存 UTC 秒（int），展示层再转 +08:00。
"""

import threading
import hashlib
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS users(
    id         INTEGER PRIMARY KEY,
    name       TEXT UNIQUE NOT NULL,
    status     TEXT NOT NULL DEFAULT 'active',   -- active | suspended | banned
    note       TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS identities(
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    channel    TEXT NOT NULL,                    -- wecom_kf | mp | wecom_app | wx | bridge
    uid        TEXT NOT NULL,                    -- external_userid / openid / wxid
    union_id   TEXT,
    bound_at   INTEGER NOT NULL,
    last_seen  INTEGER,
    UNIQUE(channel, uid)
);
CREATE INDEX IF NOT EXISTS ix_ident_user ON identities(user_id);

CREATE TABLE IF NOT EXISTS subscriptions(
    user_id      INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    status       TEXT NOT NULL DEFAULT 'pending', -- pending|active|expired|suspended|revoked
    expire_at    INTEGER NOT NULL,                -- ★ 唯一权威，UTC 秒
    grace_sec    INTEGER NOT NULL DEFAULT 0,
    max_tags     INTEGER NOT NULL DEFAULT 2,
    req_total    INTEGER,
    req_per_min  INTEGER,
    scan_interval INTEGER NOT NULL DEFAULT 0,     -- ★ 检测频率（秒）；0 = 用分层默认
    version      INTEGER NOT NULL DEFAULT 1,
    updated_at   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS tags(
    user_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    tag      TEXT NOT NULL,
    state    TEXT NOT NULL DEFAULT 'active',      -- active | banned
    added_at INTEGER NOT NULL,
    PRIMARY KEY(user_id, tag)
);

CREATE TABLE IF NOT EXISTS bind_codes(
    id               INTEGER PRIMARY KEY,
    code_hash        TEXT UNIQUE NOT NULL,        -- sha256(明文)，不存明文
    code_hint        TEXT NOT NULL,               -- 后 4 位，管理端认领用
    user_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expire_at        INTEGER NOT NULL,
    created_at       INTEGER NOT NULL,
    used_at          INTEGER,
    used_identity_id INTEGER,
    revoked_at       INTEGER
);
CREATE INDEX IF NOT EXISTS ix_code_user ON bind_codes(user_id);

CREATE TABLE IF NOT EXISTS sub_audit(
    id        INTEGER PRIMARY KEY,
    user_id   INTEGER NOT NULL,
    field     TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    reason    TEXT NOT NULL DEFAULT '',
    operator  TEXT NOT NULL DEFAULT 'admin',
    at        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audit_user ON sub_audit(user_id, at);

-- 桥梁消息幂等：同一个 msg_id 只处理一次（微信侧会重复投递）
CREATE TABLE IF NOT EXISTS bot_msgs(
    msg_id TEXT PRIMARY KEY,
    at     INTEGER NOT NULL
);
"""


def _code_hash(code):
    return hashlib.sha256(code.strip().upper().encode("utf-8")).hexdigest()


class Store:
    """一个 sqlite 文件就是全部权限状态。每次操作开连接，WAL 下够用。"""

    def __init__(self, path):
        self._local = threading.local()
        self.path = os.path.abspath(path)
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with self._conn() as c:
            c.executescript(SCHEMA)
            self._migrate(c)

    def _migrate(self, c):
        """给老库补列。SKIP 已有列，所以重复跑安全（幂等）。"""
        cols = {r["name"] for r in c.execute("PRAGMA table_info(subscriptions)")}
        if "scan_interval" not in cols:
            c.execute("ALTER TABLE subscriptions ADD COLUMN"
                      " scan_interval INTEGER NOT NULL DEFAULT 0")

    # ------------------------------------------------------------ 底层
    @contextmanager
    def _conn(self):
        existing = getattr(self._local, "connection", None)
        if existing is not None:
            yield existing
            return
        c = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        c.row_factory = sqlite3.Row
        try:
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("PRAGMA busy_timeout=5000")
            yield c
        finally:
            c.close()

    @contextmanager
    def _tx(self):
        existing = getattr(self._local, "connection", None)
        if existing is not None:
            yield existing
            return
        """写事务：BEGIN IMMEDIATE，保证绑定码兑换这类操作不可并发重放。"""
        c = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        c.row_factory = sqlite3.Row
        try:
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("PRAGMA busy_timeout=5000")
            c.execute("BEGIN IMMEDIATE")
            self._local.connection = c
            try:
                yield c
            except Exception:
                c.execute("ROLLBACK")
                raise
            c.execute("COMMIT")
        finally:
            self._local.connection = None
            c.close()

    @staticmethod
    def _d(row):
        return dict(row) if row is not None else None

    # ------------------------------------------------------------ 用户
    def create_user(self, name, note=""):
        now = int(time.time())
        with self._tx() as c:
            c.execute("INSERT INTO users(name, note, created_at) VALUES(?,?,?)",
                      (name, note, now))
            uid = c.execute("SELECT id FROM users WHERE name=?", (name,)).fetchone()["id"]
        return uid

    def user(self, user_id):
        with self._conn() as c:
            return self._d(c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone())

    def user_by_name(self, name):
        with self._conn() as c:
            return self._d(c.execute("SELECT * FROM users WHERE name=?", (name,)).fetchone())

    def set_user_status(self, user_id, status):
        with self._tx() as c:
            c.execute("UPDATE users SET status=? WHERE id=?", (status, user_id))

    def list_users(self):
        with self._conn() as c:
            return [self._d(r) for r in c.execute("SELECT * FROM users ORDER BY id")]

    # ------------------------------------------------------------ 微信身份
    def identity(self, channel, uid):
        with self._conn() as c:
            return self._d(c.execute(
                "SELECT * FROM identities WHERE channel=? AND uid=?",
                (channel, uid)).fetchone())

    def identities_of(self, user_id):
        with self._conn() as c:
            return [self._d(r) for r in c.execute(
                "SELECT * FROM identities WHERE user_id=? ORDER BY id", (user_id,))]

    def touch(self, identity_id):
        with self._tx() as c:
            c.execute("UPDATE identities SET last_seen=? WHERE id=?",
                      (int(time.time()), identity_id))

    # ------------------------------------------------------------ 订阅（期限）
    def sub(self, user_id):
        with self._conn() as c:
            return self._d(c.execute(
                "SELECT * FROM subscriptions WHERE user_id=?", (user_id,)).fetchone())

    def set_sub(self, user_id, expire_at, max_tags=1, req_total=None,
                req_per_min=None, grace_sec=0, status="active",
                scan_interval=None, reason="", operator="admin"):
        """写期限/配额/检测频率。这是"调控用户使用权限"的唯一入口，全部留审计。

        scan_interval：该用户的关键词多久抓一次（秒）。0 = 跟随分层默认；
        None = 本次不修改（老调用方不需要动）。
        """
        now = int(time.time())
        fields = {"expire_at": int(expire_at), "max_tags": int(max_tags),
                  "req_total": req_total, "req_per_min": req_per_min,
                  "grace_sec": int(grace_sec), "status": status}
        if scan_interval is not None:
            fields["scan_interval"] = max(0, int(scan_interval))
        with self._tx() as c:
            old = self._d(c.execute("SELECT * FROM subscriptions WHERE user_id=?", (user_id,)).fetchone())
            if old is None:
                c.execute(
                    "INSERT INTO subscriptions(user_id, status, expire_at, grace_sec,"
                    " max_tags, req_total, req_per_min, scan_interval, version, updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,1,?)",
                    (user_id, status, int(expire_at), int(grace_sec), int(max_tags),
                     req_total, req_per_min, int(fields.get("scan_interval") or 0), now))
                for f, v in fields.items():
                    if v is None:
                        continue
                    c.execute("INSERT INTO sub_audit(user_id, field, old_value, new_value,"
                              " reason, operator, at) VALUES(?,?,?,?,?,?,?)",
                              (user_id, f, None, str(v), reason or "首次授权", operator, now))
            else:
                changed = {k: v for k, v in fields.items() if k in old and old[k] != v}
                if not changed:
                    return old
                sets = ", ".join(f"{k}=?" for k in changed)
                c.execute(f"UPDATE subscriptions SET {sets}, version=version+1,"
                          f" updated_at=? WHERE user_id=?",
                          (*changed.values(), now, user_id))
                for k, v in changed.items():
                    c.execute("INSERT INTO sub_audit(user_id, field, old_value, new_value,"
                              " reason, operator, at) VALUES(?,?,?,?,?,?,?)",
                              (user_id, k, str(old[k]), str(v), reason, operator, now))
        return self.sub(user_id)

    def reset_quota_usage(self, user_id):
        """把某用户已用请求次数清零（quota_usage 由 ReliableStore 建，纯 Store 库可能没有这张表）。"""
        with self._tx() as c:
            has = c.execute("SELECT 1 FROM sqlite_master WHERE type='table'"
                            " AND name='quota_usage'").fetchone()
            if not has:
                return 0
            n = c.execute("DELETE FROM quota_usage WHERE user_id=?", (user_id,)).rowcount
        return int(n or 0)

    def set_sub_status(self, user_id, status, reason=""):
        now = int(time.time())
        old = self.sub(user_id)
        if old is None or old["status"] == status:
            return old
        with self._tx() as c:
            c.execute("UPDATE subscriptions SET status=?, version=version+1, updated_at=?"
                      " WHERE user_id=?", (status, now, user_id))
            c.execute("INSERT INTO sub_audit(user_id, field, old_value, new_value,"
                      " reason, operator, at) VALUES(?, 'status', ?, ?, ?, 'admin', ?)",
                      (user_id, old["status"], status, reason, now))
        return self.sub(user_id)

    def audit(self, user_id, limit=50):
        with self._conn() as c:
            return [self._d(r) for r in c.execute(
                "SELECT * FROM sub_audit WHERE user_id=? ORDER BY id DESC LIMIT ?",
                (user_id, int(limit)))]

    # ------------------------------------------------------------ tag
    def tags(self, user_id, state="active"):
        with self._conn() as c:
            return [r["tag"] for r in c.execute(
                "SELECT tag FROM tags WHERE user_id=? AND state=? ORDER BY added_at",
                (user_id, state))]

    def add_tag(self, user_id, tag):
        with self._tx() as c:
            c.execute("INSERT OR IGNORE INTO tags(user_id, tag, state, added_at)"
                      " VALUES(?,?, 'active', ?)", (user_id, tag, int(time.time())))

    def remove_tag(self, user_id, tag):
        with self._tx() as c:
            cur = c.execute("DELETE FROM tags WHERE user_id=? AND tag=?", (user_id, tag))
            return cur.rowcount

    def clear_tags(self, user_id):
        with self._tx() as c:
            cur = c.execute("DELETE FROM tags WHERE user_id=?", (user_id,))
            return cur.rowcount

    # ------------------------------------------------------------ 绑定码
    def issue_code(self, user_id, ttl_sec=72 * 3600, reason="签发绑定码"):
        """生成一次性绑定码：只存摘要，同用户旧未用码作废。"""
        now = int(time.time())
        raw = secrets.token_hex(8).upper()                      # 16 hex
        code = "-".join(raw[i:i + 4] for i in range(0, 16, 4))  # XXXX-XXXX-XXXX-XXXX
        with self._tx() as c:
            c.execute("UPDATE bind_codes SET revoked_at=? WHERE user_id=? AND used_at IS NULL"
                      " AND revoked_at IS NULL", (now, user_id))
            c.execute("INSERT INTO bind_codes(code_hash, code_hint, user_id, expire_at,"
                      " created_at) VALUES(?,?,?,?,?)",
                      (_code_hash(code), code[-4:], user_id, now + int(ttl_sec), now))
        return code, now + int(ttl_sec)

    def list_codes(self, user_id=None):
        q = ("SELECT bc.*, u.name FROM bind_codes bc JOIN users u ON u.id=bc.user_id")
        args = ()
        if user_id is not None:
            q += " WHERE bc.user_id=?"
            args = (user_id,)
        q += " ORDER BY bc.id DESC LIMIT 100"
        with self._conn() as c:
            return [self._d(r) for r in c.execute(q, args)]

    def revoke_code(self, hint):
        with self._tx() as c:
            cur = c.execute("UPDATE bind_codes SET revoked_at=? WHERE code_hint=?"
                            " AND used_at IS NULL AND revoked_at IS NULL",
                            (int(time.time()), hint.upper()))
            return cur.rowcount

    def redeem_code(self, code_plain, channel, uid, union_id=None):
        """兑换绑定码 → 建立微信身份。返回 (ok, msg, info|None)。"""
        now = int(time.time())
        digest = _code_hash(code_plain)
        with self._tx() as c:
            row = c.execute("SELECT * FROM bind_codes WHERE code_hash=?", (digest,)).fetchone()
            if row is None:
                return False, "绑定码无效", None
            if row["revoked_at"]:
                return False, "绑定码已被撤销", None
            if row["used_at"]:
                return False, "绑定码已被使用", None
            if int(row["expire_at"]) <= now:
                return False, "绑定码已过期", None

            user_id = row['user_id']
            account = c.execute('SELECT status FROM users WHERE id=?', (user_id,)).fetchone()
            if not account or account['status'] != 'active':
                return False, '账号已停用', None
            exist = c.execute("SELECT * FROM identities WHERE channel=? AND uid=?",
                              (channel, uid)).fetchone()
            if exist is not None and exist["user_id"] != user_id:
                return False, "该微信已绑定其他账号，请联系管理员解绑", None
            if exist is None:
                c.execute("INSERT INTO identities(user_id, channel, uid, union_id, bound_at,"
                          " last_seen) VALUES(?,?,?,?,?,?)",
                          (user_id, channel, uid, union_id, now, now))
                idn_id = c.execute("SELECT id FROM identities WHERE channel=? AND uid=?",
                                   (channel, uid)).fetchone()["id"]
            else:
                idn_id = exist["id"]
                c.execute("UPDATE identities SET last_seen=? WHERE id=?", (now, idn_id))

            c.execute("UPDATE bind_codes SET used_at=?, used_identity_id=? WHERE id=?",
                      (now, idn_id, row["id"]))
            sub = c.execute("SELECT * FROM subscriptions WHERE user_id=?",
                            (user_id,)).fetchone()
        return True, "绑定成功", {"user_id": user_id, "identity_id": idn_id,
                                 "sub": self._d(sub)}

    # ------------------------------------------------------------ 检测频率
    def scan_intervals(self):
        """{user_id: 秒} —— 只返回被单独设定过频率的用户（0 = 用全局默认）。"""
        with self._conn() as c:
            rows = c.execute("SELECT user_id, scan_interval FROM subscriptions"
                             " WHERE scan_interval>0")
            return {int(r["user_id"]): int(r["scan_interval"]) for r in rows}

    def tag_intervals(self, plan, default=30):
        """{tag: 秒} —— 频率只来自订阅者 userid 上绑定的 scan_interval。

        同一 tag 有多个订阅者时取「最快」的那一个（否则付费加急的人收不到货），
        没设过频率的人按 default 计入。**不按订阅人数分档**。
        """
        per_user = self.scan_intervals()
        out = {}
        for tag, users in plan.items():
            vals = [per_user.get(u) or int(default) for u in users]
            if vals:
                out[tag] = min(int(v) for v in vals)
        return out

    # ------------------------------------------------------------ 权限查询
    def identities_by_uid(self, uid):
        with self._conn() as c:
            return [self._d(r) for r in c.execute(
                "SELECT * FROM identities WHERE uid=?", (uid,))]

    # ------------------------------------------------------------ 幂等
    def claim_msg(self, msg_id):
        """返回 True 表示这条消息第一次见，可以处理；False 表示重复投递，丢弃。"""
        if not msg_id:
            return True
        with self._tx() as c:
            try:
                c.execute("INSERT INTO bot_msgs(msg_id, at) VALUES(?,?)",
                          (msg_id, int(time.time())))
                return True
            except sqlite3.IntegrityError:
                return False
