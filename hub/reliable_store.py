"""Transactional subscriptions, inbound idempotency, item dedup and leased outbox."""
import hashlib
import json
import secrets
import time

from db import Store
from tag_rules import normalize_tag

SCHEMA = '''
CREATE TABLE IF NOT EXISTS scrape_state(tag TEXT PRIMARY KEY, last_ok INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS scraped_items(tag TEXT NOT NULL,item_id TEXT NOT NULL,
 payload TEXT NOT NULL, PRIMARY KEY(tag,item_id));
CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY,identity_id INTEGER NOT NULL REFERENCES identities(id) ON DELETE CASCADE,
 tag TEXT NOT NULL,item_id TEXT NOT NULL,payload TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'pending',
 attempts INTEGER NOT NULL DEFAULT 0,next_at REAL NOT NULL DEFAULT 0,lease_until REAL NOT NULL DEFAULT 0,
 due_at REAL NOT NULL DEFAULT 0, sent_at REAL,
 receipt TEXT, last_error TEXT, UNIQUE(identity_id,tag,item_id));
CREATE TABLE IF NOT EXISTS inbound_results(channel TEXT NOT NULL,uid TEXT NOT NULL,msg_id TEXT NOT NULL,
 digest TEXT NOT NULL,result TEXT NOT NULL,PRIMARY KEY(channel,uid,msg_id));
CREATE TABLE IF NOT EXISTS quota_usage(user_id INTEGER NOT NULL,at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_usage_user ON quota_usage(user_id,at);
'''


def usable(c, user_id, now):
    row = c.execute('SELECT u.status AS user_status,s.* FROM users u JOIN subscriptions s ON s.user_id=u.id WHERE u.id=?', (user_id,)).fetchone()
    return row if row and row['user_status'] == 'active' and row['status'] == 'active' and now < row['expire_at'] + row['grace_sec'] else None


# 管理员 /send 直发消息用的哨兵 tag：不是真实的订阅词，不入抓取、不受名额限制。
# 它存在的意义是复用 outbox 的“租约 + 回执 + 重试”通道，让管理员消息也能可靠送达。
MSG_TAG = "__msg__"


class ReliableStore(Store):
    def __init__(self, path):
        super().__init__(path)
        with self._conn() as c:
            c.executescript(SCHEMA)
            self._migrate_outbox(c)

    @staticmethod
    def _migrate_outbox(c):
        """老库补列：due_at（什么时候才允许发出去）、sent_at（上次成功时间）。

        due_at 是这次改造的核心：抓取是共享的一次，但**每个用户按自己绑定的
        scan_interval 决定什么时候收到**。due_at ≤ now 才会被 lease 取走。
        """
        cols = {r[1] for r in c.execute("PRAGMA table_info(outbox)")}
        if "due_at" not in cols:
            c.execute("ALTER TABLE outbox ADD COLUMN due_at REAL NOT NULL DEFAULT 0")
            c.execute("UPDATE outbox SET due_at=0")      # 老数据立即到期，不受影响
        if "sent_at" not in cols:
            c.execute("ALTER TABLE outbox ADD COLUMN sent_at REAL")
        c.execute("CREATE INDEX IF NOT EXISTS ix_outbox_due"
                  " ON outbox(identity_id, state, due_at)")

    def mutate_tags(self, channel, uid, tags, remove=False):
        if not isinstance(tags, list) or len(tags) > 20:
            raise ValueError("tags 必须为最多20项的数组")
        tags = list(dict.fromkeys(normalize_tag(t) for t in tags))
        with self._tx() as c:
            identity = c.execute('SELECT * FROM identities WHERE channel=? AND uid=?', (channel, uid)).fetchone()
            sub = usable(c, identity['user_id'], time.time()) if identity else None
            if not sub:
                raise ValueError('身份未绑定或服务不可用')
            user_id = identity['user_id']
            have = [r[0] for r in c.execute("SELECT tag FROM tags WHERE user_id=? AND state='active'", (user_id,))]
            banned = {r[0] for r in c.execute("SELECT tag FROM tags WHERE user_id=? AND state='banned'", (user_id,))}
            if not remove and banned.intersection(tags):
                raise ValueError('包含管理员禁用的 tag')
            if not remove and len(set(have + tags)) > sub['max_tags']:
                raise ValueError('tag 名额不足')
            for tag in tags:
                if remove:
                    c.execute("DELETE FROM tags WHERE user_id=? AND tag=? AND state='active'", (user_id, tag))
                    c.execute("UPDATE outbox SET state='cancelled',receipt=NULL WHERE identity_id IN (SELECT id FROM identities WHERE user_id=?) AND tag=? AND state IN ('pending','sending')", (user_id, tag))
                else:
                    c.execute("INSERT OR IGNORE INTO tags VALUES(?,?,'active',?)", (user_id, tag, int(time.time())))
            return [r[0] for r in c.execute("SELECT tag FROM tags WHERE user_id=? AND state='active' ORDER BY added_at,tag", (user_id,))]

    def inbound_once(self, inbound, raw, dispatch):
        # Outer write transaction includes business writes and cached result. Nested
        # Store operations reuse this connection, so a failed handler rolls back all.
        semantic = {'channel': inbound.channel, 'uid': inbound.uid, 'text': inbound.text,
                    'chat_id': inbound.chat_id, 'is_group': inbound.is_group, 'union_id': inbound.union_id}
        digest = hashlib.sha256(json.dumps(semantic, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        with self._tx() as c:
            row = c.execute('SELECT * FROM inbound_results WHERE channel=? AND uid=? AND msg_id=?',
                            (inbound.channel, inbound.uid, inbound.msg_id)).fetchone()
            if row:
                if row['digest'] != digest:
                    raise ValueError('msg_id 已被不同内容使用')
                return row['result'], True
            reply = dispatch(self, inbound)
            c.execute('INSERT INTO inbound_results VALUES(?,?,?,?,?)',
                      (inbound.channel, inbound.uid, inbound.msg_id, digest, reply or ''))
            return reply, False

    def has_baseline(self, tag):
        with self._conn() as c:
            return c.execute('SELECT 1 FROM scrape_state WHERE tag=?', (tag,)).fetchone() is not None

    def scrape_plan(self):
        with self._conn() as c:
            rows = c.execute("SELECT DISTINCT t.tag,u.id FROM tags t JOIN users u ON u.id=t.user_id JOIN subscriptions s ON s.user_id=u.id WHERE t.state='active' AND u.status='active' AND s.status='active' AND s.expire_at+s.grace_sec>? AND EXISTS(SELECT 1 FROM identities i WHERE i.user_id=u.id)", (time.time(),))
            plan = {}
            for tag, user_id in rows:
                plan.setdefault(tag, []).append(user_id)
            return plan

    def observe_and_enqueue(self, tag, items, users, default_scan=30, max_age_sec=None):
        """抓到的这批商品 → 按每个用户自己的节奏排进 outbox。

        两段式：
          抓取：所有订阅者共享这一次请求（调用方已按最快者决定频率）
          下发：每个 user_id 按 subscriptions.scan_interval 决定最早什么时候收到；
                同一窗口内到的新品会共用同一个 due_at，于是被合并成一条卡片。
        """
        now = time.time()
        intervals = self.scan_intervals()
        with self._tx() as c:
            first = c.execute('SELECT 1 FROM scrape_state WHERE tag=?', (tag,)).fetchone() is None
            old = {r[0] for r in c.execute('SELECT item_id FROM scraped_items WHERE tag=?', (tag,))}
            new = [it for it in {str(x.get('id')): x for x in items if x.get('id')}.values() if str(it['id']) not in old]
            for it in items:
                if it.get('id'):
                    c.execute('INSERT OR REPLACE INTO scraped_items VALUES(?,?,?)', (tag, str(it['id']), json.dumps(it, ensure_ascii=False)))
            c.execute('INSERT OR REPLACE INTO scrape_state VALUES(?,?)', (tag, int(now)))
            # 新鲜度闸门：老商品的 id 第一次出现（重新上架/改价/审核解除）时，
            # 只按 id 去重会被当成"新品"。这里按 created 时间再拦一道。
            def _created_ts(it):
                v = it.get("created")
                if not v:
                    return None
                try:
                    ts = int(v)
                except (TypeError, ValueError):
                    return None
                return ts // 1000 if ts > 10 ** 12 else ts

            fresh, stale = [], 0
            for it in new:
                ts = _created_ts(it)
                if max_age_sec and ts and (now - ts) > max_age_sec:
                    stale += 1
                    continue
                fresh.append(it)

            for user_id in users:
                if not usable(c, user_id, now) or not c.execute("SELECT 1 FROM tags WHERE user_id=? AND tag=? AND state='active'", (user_id, tag)).fetchone():
                    continue
                if first or not fresh:
                    continue
                interval = float(intervals.get(user_id) or int(default_scan))
                for identity in c.execute('SELECT id FROM identities WHERE user_id=?', (user_id,)).fetchall():
                    iid = identity[0]
                    last = c.execute('SELECT MAX(sent_at) FROM outbox WHERE identity_id=? AND tag=?',
                                     (iid, tag)).fetchone()[0]
                    base = max(now, (float(last) if last else 0.0) + interval)
                    # 同一窗口里已经有排队中的 → 跟它对齐，合并成一条
                    pend = c.execute("SELECT MIN(due_at) FROM outbox WHERE identity_id=? AND tag=?"
                                     " AND state='pending' AND due_at>?", (iid, tag, now)).fetchone()[0]
                    due = float(pend) if pend else base
                    for it in fresh:
                        c.execute('INSERT OR IGNORE INTO outbox(identity_id,tag,item_id,payload,due_at)'
                                  ' VALUES(?,?,?,?,?)',
                                  (iid, tag, str(it['id']), json.dumps(it, ensure_ascii=False), due))
            return (0, 0) if first else (len(fresh), stale)

    def charge_user(self, user_id):
        with self._tx() as c:
            now = time.time()
            sub = usable(c, user_id, now)
            if not sub:
                return False
            total = c.execute('SELECT COUNT(*) FROM quota_usage WHERE user_id=?', (user_id,)).fetchone()[0]
            minute = c.execute('SELECT COUNT(*) FROM quota_usage WHERE user_id=? AND at>?', (user_id, now-60)).fetchone()[0]
            if sub['req_total'] is not None and total >= sub['req_total']:
                return False
            if sub['req_per_min'] is not None and minute >= sub['req_per_min']:
                return False
            c.execute('INSERT INTO quota_usage VALUES(?,?)', (user_id, now))
            return True

    def push_text(self, user_id, text, channel="feishu"):
        """给某个用户排一条纯文本消息（管理员 /send 用）。

        复用 outbox 的租约/回执/重试通道：tag 用哨兵 MSG_TAG，payload 里标 kind=text，
        适配器拿到后走「发文本」而不是「拼卡片」。返回写入的 outbox 行 id。
        """
        text = (text or "").strip()
        if not text:
            raise ValueError("消息不能为空")
        if len(text) > 2000:
            raise ValueError("消息太长（最多 2000 字）")
        with self._tx() as c:
            idn = c.execute("SELECT * FROM identities WHERE user_id=? AND channel=?"
                            " ORDER BY id LIMIT 1", (user_id, channel)).fetchone()
            if idn is None:
                idn = c.execute("SELECT * FROM identities WHERE user_id=?"
                                " ORDER BY id LIMIT 1", (user_id,)).fetchone()
            if idn is None:
                raise ValueError("该用户还没绑定飞书身份（先让他 /bind）")
            now = time.time()
            item_id = "txt:%s" % secrets.token_hex(8)
            cur = c.execute(
                "INSERT INTO outbox(identity_id,tag,item_id,payload,state,due_at,next_at)"
                " VALUES(?,?,?,?,'pending',?,0)",
                (idn["id"], MSG_TAG, item_id,
                 json.dumps({"__kind__": "text", "text": text}, ensure_ascii=False), now))
            return cur.lastrowid

    def lease(self, channel, uid, lease_seconds=60, max_attempts=8):
        with self._tx() as c:
            now = time.time()
            idn = c.execute('SELECT * FROM identities WHERE channel=? AND uid=?', (channel, uid)).fetchone()
            if not idn:
                raise ValueError('身份未绑定或服务不可用')
            sub = usable(c, idn['user_id'], now)
            if not sub:
                # 过期用户默认拿不到东西；但管理员直发的消息要能送达（比如催续费）
                pending_msg = c.execute(
                    "SELECT 1 FROM outbox WHERE identity_id=? AND tag=? AND state='pending'",
                    (idn['id'], MSG_TAG)).fetchone()
                if not pending_msg:
                    raise ValueError('身份未绑定或服务不可用')
            else:
                # 取消“已经不订阅的词”的排队消息；管理员直发（MSG_TAG）不在此列
                c.execute("UPDATE outbox SET state='cancelled',receipt=NULL WHERE identity_id=? AND state IN ('pending','sending') AND tag<>? AND tag NOT IN (SELECT tag FROM tags WHERE user_id=? AND state='active')", (idn['id'], MSG_TAG, idn['user_id']))
            c.execute("UPDATE outbox SET state='failed',receipt=NULL WHERE identity_id=? AND attempts>=? AND state='sending' AND lease_until<=?", (idn['id'], max_attempts, now))
            rows = c.execute("SELECT * FROM outbox WHERE identity_id=? AND attempts<? AND ((state='pending' AND next_at<=? AND due_at<=?) OR (state='sending' AND lease_until<=?)) ORDER BY id LIMIT 20", (idn['id'], max_attempts, now, now, now)).fetchall()
            if not sub:                       # 过期用户：只放行管理员消息
                rows = [r for r in rows if r['tag'] == MSG_TAG]
            out = []
            for row in rows:
                receipt = secrets.token_urlsafe(24)
                c.execute("UPDATE outbox SET state='sending',attempts=attempts+1,lease_until=?,receipt=? WHERE id=?", (now+lease_seconds, receipt, row['id']))
                out.append({'id': row['id'], 'mid': row['id'], 'tag': row['tag'], 'item': json.loads(row['payload']), 'receipt': receipt, 'attempt': row['attempts']+1})
            return out

    def ack(self, channel, uid, delivery_id, receipt, success, error=''):
        with self._tx() as c:
            row = c.execute('SELECT o.* FROM outbox o JOIN identities i ON i.id=o.identity_id WHERE o.id=? AND i.channel=? AND i.uid=?', (delivery_id, channel, uid)).fetchone()
            if not row or not receipt or not secrets.compare_digest(str(row['receipt'] or ''), str(receipt)):
                raise ValueError('投递回执与身份不匹配')
            owner = c.execute('SELECT user_id FROM identities WHERE id=?', (row['identity_id'],)).fetchone()
            is_msg = row['tag'] == MSG_TAG        # 管理员消息不受订阅/词表限制
            if not owner or (not is_msg and (
                    not usable(c, owner[0], time.time()) or not c.execute(
                        "SELECT 1 FROM tags WHERE user_id=? AND tag=? AND state='active'",
                        (owner[0], row['tag'])).fetchone())):
                raise ValueError('账号或订阅已经失效')
            if row['state'] == 'sent' and success:
                return True
            if row['state'] != 'sending' or row['lease_until'] <= time.time():
                raise ValueError('投递租约已失效')
            state = 'sent' if success else ('failed' if row['attempts'] >= 8 else 'pending')
            delay = min(300, 2 ** min(9, max(0, row['attempts'])))
            c.execute('UPDATE outbox SET state=?,next_at=?,lease_until=0,last_error=?,'
                      ' sent_at=COALESCE(?,sent_at) WHERE id=?',
                      (state, time.time()+delay, str(error)[:500],
                       time.time() if success else None, delivery_id))
            return True
