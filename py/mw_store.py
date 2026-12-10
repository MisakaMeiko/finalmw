#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地存储：已见 ID 去重 + 每个 tag 一份商品档案。

## 存储结构（2026-12-02 改成「快照 + 追加日志」，只为上新写盘）

    <tag>.tsv        快照：一行一条，永远唯一 id，格式与 C 版逐字段一致
    <tag>.journal    追加日志：每轮只写「变化了的那几条」，攒够再合并进快照

TSV 格式（首行注释头，C 版可直接读）：

    # tag=園田智代子 last=1796136575 count=104
    <first_seen>\t<last_seen>\t<id>\t<price>\t<title>\t<thumb_url>\t<item_url>

journal 每行一个操作（\t 分隔，标题里的制表符/换行已净化）：

    A\t<first_seen>\t<last_seen>\t<id>\t<price>\t<title>\t<thumb>\t<url>   新商品（上新必写）
    U\t<last_seen>\t<id>\t<price>                                        在售商品「最近见到」+ 价格
    T\t<id>\t<title>\t<thumb>\t<url>                                     文案/图片/链接变了
    S\t<last_seen>                                                        本轮抓取时间（用于「已消失」判断）

加载 = 快照 + 按顺序重放 journal。journal 攒到 `max(64 KB, 快照的 1/4)` 就自动压实
（重写快照并清空 journal）。写量从「每轮重抄整本」降到「每轮几 KB」。

`History.sync_all()` 是手动入口：把 journal 全部合并进快照、重写整本档案。
命令行：`python mw_store.py --sync`（默认顺带刷新记录页，`--no-report` 可关）。

去重文件 `_seen.json`：{"tag": {"id": last_seen_ts, ...}, ...}（可选，主流程用快照差集）
"""

import json
import os
import tempfile
import threading
import time

JOURNAL_EXT = ".journal"
SNAPSHOT_EXT = ".tsv"
MIN_JOURNAL_BYTES = 64 * 1024      # journal 至少攒这么大才考虑压实
JOURNAL_RATIO = 4                  # 或者攒到快照大小的 1/4


def _atomic_write(path, text):
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".mw-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _safe_name(tag):
    bad = '<>:"/\\|?*'
    out = "".join("_" if c in bad else c for c in tag).strip().strip(".")
    return out or "tag"


def _clean(s):
    """字段里不能有制表符/换行（TSV 与 journal 都是）。"""
    return (s or "").replace("\t", " ").replace("\r", " ").replace("\n", " ")


class History:
    """一个 tag 一份快照 + 一份追加日志；进程内全量载入内存，只追加增量。"""

    def __init__(self, base_dir, auto_compact=True, journal_limit_bytes=None):
        self.base = os.path.abspath(base_dir)
        os.makedirs(self.base, exist_ok=True)
        self.tags = {}      # tag -> {"recs": {id: rec}, "last": ts}
        self.loaded = set()
        self.lock = threading.RLock()   # 多线程并发抓取：同进程内串行化读写
        self.auto_compact = auto_compact
        self.journal_limit_bytes = journal_limit_bytes
        self.stats = {"appended_lines": 0, "compactions": 0}

    # ------------------------------------------------------------ 路径
    def path_for(self, tag, ext=SNAPSHOT_EXT):
        return os.path.join(self.base, _safe_name(tag) + ext)

    def journal_path(self, tag):
        return self.path_for(tag, JOURNAL_EXT)

    def discover_tags(self):
        """目录里已有快照或日志的 tag 名（供 --sync 扫描用）。"""
        names = set()
        for fn in os.listdir(self.base):
            for ext in (SNAPSHOT_EXT, JOURNAL_EXT):
                if fn.endswith(ext) and not fn.startswith("."):
                    names.add(fn[:-len(ext)])
        return sorted(names)

    # ------------------------------------------------------------ 读
    def load(self, tag):
        with self.lock:
            return self._load_locked(tag)

    def _load_locked(self, tag):
        if tag in self.loaded:
            return self.tags.setdefault(tag, {"recs": {}, "last": 0})
        slot = {"recs": {}, "last": 0}
        self._load_snapshot_locked(tag, slot)
        self._replay_journal_locked(tag, slot)
        self.tags[tag] = slot
        self.loaded.add(tag)
        return slot

    def _load_snapshot_locked(self, tag, slot):
        p = self.path_for(tag)
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.rstrip("\n")
                    if not line:
                        continue
                    if line.startswith("#"):
                        for part in line[1:].split():
                            k, _, v = part.partition("=")
                            if k == "last":
                                try:
                                    slot["last"] = max(slot["last"], int(v))
                                except ValueError:
                                    pass
                        continue
                    f7 = line.split("\t")
                    if len(f7) < 7:
                        continue
                    fs, ls, iid, price, title, thumb, url = f7[:7]
                    try:
                        slot["recs"][iid] = {
                            "first_seen": int(fs), "last_seen": int(ls), "id": iid,
                            "price": int(float(price or 0)), "title": title,
                            "thumb": thumb, "url": url,
                        }
                    except ValueError:
                        continue
        except FileNotFoundError:
            pass

    def _replay_journal_locked(self, tag, slot):
        """按顺序重放追加日志；坏行跳过，不炸整个档案。"""
        p = self.journal_path(tag)
        try:
            f = open(p, "r", encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return
        with f:
            for line in f:
                line = line.rstrip("\n")
                if not line:
                    continue
                parts = line.split("\t")
                op = parts[0]
                try:
                    if op == "A" and len(parts) >= 8:
                        fs, ls, iid, price, title, thumb, url = parts[1:8]
                        slot["recs"][iid] = {
                            "first_seen": int(fs), "last_seen": int(ls), "id": iid,
                            "price": int(float(price or 0)), "title": title,
                            "thumb": thumb, "url": url,
                        }
                        slot["last"] = max(slot["last"], int(ls))
                    elif op == "U" and len(parts) >= 4:
                        ls, iid, price = parts[1:4]
                        rec = slot["recs"].get(iid)
                        if rec is not None:
                            rec["last_seen"] = int(ls)
                            rec["price"] = int(float(price or 0))
                            slot["last"] = max(slot["last"], int(ls))
                    elif op == "T" and len(parts) >= 5:
                        iid, title, thumb, url = parts[1:5]
                        rec = slot["recs"].get(iid)
                        if rec is not None:
                            rec["title"] = title or rec["title"]
                            rec["thumb"] = thumb or rec["thumb"]
                            rec["url"] = url or rec["url"]
                    elif op == "S" and len(parts) >= 2:
                        slot["last"] = max(slot["last"], int(parts[1]))
                except (ValueError, IndexError):
                    continue

    # ------------------------------------------------------------ 写
    def save(self, tag):
        """手动把该 tag 压实成快照（= sync_all 的单个版本）。"""
        with self.lock:
            self._save_locked(tag)

    def _save_locked(self, tag):
        """写快照 + 清空 journal（压实）。整个档案里唯一会「重抄整本」的地方。"""
        slot = self.tags.get(tag) or {"recs": {}, "last": 0}
        lines = [f"# tag={tag} last={slot['last']} count={len(slot['recs'])}"]
        for rec in sorted(slot["recs"].values(),
                          key=lambda r: (-r["first_seen"], r["id"])):
            lines.append("\t".join([
                str(rec["first_seen"]), str(rec["last_seen"]), rec["id"],
                str(rec["price"]), _clean(rec["title"]), rec["thumb"], rec["url"]]))
        _atomic_write(self.path_for(tag), "\n".join(lines) + "\n")
        try:
            os.remove(self.journal_path(tag))
        except FileNotFoundError:
            pass
        self.stats["compactions"] += 1

    def _append_journal_locked(self, tag, lines):
        if not lines:
            return
        p = self.journal_path(tag)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
            f.flush()
            try:
                os.fsync(f.fileno())     # 上新那一下必须落盘，别等系统缓存
            except OSError:
                pass
        self.stats["appended_lines"] += len(lines)

    def _maybe_compact_locked(self, tag):
        if not self.auto_compact:
            return False
        try:
            jb = os.path.getsize(self.journal_path(tag))
        except OSError:
            return False
        try:
            sb = os.path.getsize(self.path_for(tag))
        except OSError:
            sb = 0
        limit = self.journal_limit_bytes or max(MIN_JOURNAL_BYTES, sb // JOURNAL_RATIO)
        if jb >= limit:
            self._save_locked(tag)
            return True
        return False

    # ------------------------------------------------------------ 主入口
    def observe(self, tag, items, now=None):
        """把本轮抓到的商品并入档案，只把「变化了的那几条」写进 journal。

        返回 (new_list, total, disappeared)
          new_list   —— 此前档案里没有的商品（按 created 新→旧）
          disappeared—— 上一轮在、这一轮没再出现的条数
        """
        now = int(now or time.time())
        with self.lock:
            slot = self._load_locked(tag)
            prev_ids = set(slot["recs"].keys())
            prev_last = slot["last"]
            new, journal = [], []
            for it in items:
                iid = it.get("id")
                if not iid:
                    continue
                try:
                    price = int(float(it.get("price") or 0))
                except (TypeError, ValueError):
                    price = 0
                title = _clean(it.get("title"))
                thumb = it.get("thumb") or ""
                url = it.get("url") or ""
                rec = slot["recs"].get(iid)
                if rec is None:
                    rec = {"first_seen": now, "last_seen": now, "id": iid,
                           "price": price, "title": title or iid,
                           "thumb": thumb,
                           "url": url or f"https://jp.mercari.com/item/{iid}"}
                    slot["recs"][iid] = rec
                    new.append(rec)
                    journal.append("A\t%d\t%d\t%s\t%d\t%s\t%s\t%s" % (
                        rec["first_seen"], rec["last_seen"], iid, rec["price"],
                        rec["title"], rec["thumb"], rec["url"]))
                    continue

                # 已存在：只在真有变化时写日志
                text_changed = False
                if title and title != rec["title"]:
                    rec["title"] = title
                    text_changed = True
                if thumb and thumb != rec["thumb"]:
                    rec["thumb"] = thumb
                    text_changed = True
                if url and url != rec["url"]:
                    rec["url"] = url
                    text_changed = True
                price = price or rec["price"]
                if rec["last_seen"] != now or price != rec["price"]:
                    rec["price"] = price
                    rec["last_seen"] = now
                    journal.append("U\t%d\t%s\t%d" % (now, iid, price))
                if text_changed:
                    journal.append("T\t%s\t%s\t%s\t%s" % (
                        iid, rec["title"], rec["thumb"], rec["url"]))

            seen_now = {it.get("id") for it in items}
            slot["last"] = now
            journal.append("S\t%d" % now)
            self._append_journal_locked(tag, journal)
            self._maybe_compact_locked(tag)
            total = len(slot["recs"])
        disappeared = 0
        if prev_last > 0:
            disappeared = len([i for i in prev_ids if i and i not in seen_now])
        new.sort(key=lambda r: -int(r.get("first_seen") or 0))
        return new, total, disappeared

    # ------------------------------------------------------------ 手动全量更新
    def sync_all(self, tags=None, log=None):
        """把追加日志全部合并进快照（= 手动「更新所有商品」）。

        默认处理所有已加载 + 目录里有快照/日志的 tag；返回
        {tag: {"count": n, "journal_lines": k, "tsv_bytes": b}}。
        """
        out = {}
        with self.lock:
            names = list(tags) if tags else sorted(set(self.loaded) | set(self.discover_tags()))
            for tag in names:
                slot = self._load_locked(tag)
                jlines = 0
                try:
                    with open(self.journal_path(tag), "r", encoding="utf-8",
                              errors="replace") as f:
                        jlines = sum(1 for _ in f)
                except FileNotFoundError:
                    pass
                self._save_locked(tag)
                size = os.path.getsize(self.path_for(tag))
                out[tag] = {"count": len(slot["recs"]), "journal_lines": jlines,
                            "tsv_bytes": size}
                if log:
                    log(f"  {tag}: {len(slot['recs'])} 条 (合并 {jlines} 行日志, "
                        f"快照 {size/1024:.1f} KB)")
        return out

    # ------------------------------------------------------------ 查询
    def records(self, tag):
        with self.lock:
            return list(self._load_locked(tag)["recs"].values())

    def last(self, tag):
        with self.lock:
            return self._load_locked(tag)["last"]

    def disk_usage(self, tag):
        """(快照字节, 日志字节, 日志行数) —— 用来确认写放大是否真的降下来了。"""
        with self.lock:
            try:
                sb = os.path.getsize(self.path_for(tag))
            except OSError:
                sb = 0
            try:
                jp = self.journal_path(tag)
                jb = os.path.getsize(jp)
                with open(jp, "r", encoding="utf-8", errors="replace") as f:
                    jl = sum(1 for _ in f)
            except OSError:
                jb, jl = 0, 0
            return sb, jb, jl


class Seen:
    """轻量去重表（跨进程持久化），用于「上一轮见过就不重复推送」。"""

    def __init__(self, path, keep=50000):
        self.path = os.path.abspath(path)
        self.keep = keep
        self.data = {}
        self.load()

    def load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                self.data = json.load(f)
        except Exception:
            self.data = {}

    def save(self):
        for tag in list(self.data.keys()):
            ids = self.data[tag]
            if len(ids) > self.keep:
                self.data[tag] = dict(sorted(ids.items(), key=lambda kv: -kv[1])[:self.keep])
        _atomic_write(self.path, json.dumps(self.data, ensure_ascii=False))

    def check_and_add(self, tag, items, now=None):
        """返回此前没见过的 item 列表，并把它们记进去。"""
        now = int(now or time.time())
        bucket = self.data.setdefault(tag, {})
        fresh = []
        for it in items:
            iid = it.get("id")
            if not iid:
                continue
            if iid not in bucket:
                fresh.append(it)
            bucket[iid] = now
        self.save()
        return fresh

    def seed(self, tag, items, now=None):
        now = int(now or time.time())
        bucket = self.data.setdefault(tag, {})
        for it in items:
            if it.get("id"):
                bucket.setdefault(it["id"], now)
        self.save()


def _selftest():
    import shutil
    tmp = tempfile.mkdtemp(prefix="mw-store-test-")
    try:
        def mk(i, price=100):
            return {"id": f"m{i}", "price": price, "title": f"T{i}",
                    "thumb": f"t{i}", "url": f"u{i}", "created": i}

        h = History(tmp)
        # 首轮：3 条全新 -> 只写 journal，不写快照
        new, total, gone = h.observe("t", [mk(1), mk(2), mk(3)], now=1000)
        assert len(new) == 3 and total == 3, (len(new), total)
        assert not os.path.exists(h.path_for("t")), "首轮不该重抄整本快照"
        sb, jb, jl = h.disk_usage("t")
        assert sb == 0 and jl >= 3, (sb, jl)
        # 已存在的不该重复算新
        new, total, gone = h.observe("t", [mk(1), mk(2)], now=1060)
        assert len(new) == 0 and total == 3, (len(new), total)
        # 新增 1 条 + 改价
        new, total, gone = h.observe("t", [mk(1), mk(2), mk(4, 400)], now=1120)
        assert len(new) == 1 and new[0]["id"] == "m4", new
        # 换进程：快照 + 重放 journal 必须得到同一份
        h2 = History(tmp)
        recs = h2.records("t")
        assert len(recs) == 4, len(recs)
        assert h2.last("t") == 1120, h2.last("t")
        assert {r["id"] for r in recs} == {"m1", "m2", "m3", "m4"}
        # 手动全量更新（sync_all）后才出现快照，且格式与 C 版一致
        out = h2.sync_all(["t"])
        assert out["t"]["count"] == 4 and out["t"]["journal_lines"] >= 4, out
        text = open(h2.path_for("t"), encoding="utf-8").read()
        assert text.startswith("# tag=t last=1120 count=4"), text.splitlines()[0]
        assert "\tm4\t400\tT4\t" in text, text
        assert not os.path.exists(h2.journal_path("t")), "压实后 journal 应被清空"
        # 压实后继续观察：没有上新，日志里只该有「最近见到(U)」和「本轮时间(S)」，不该重抄快照
        h3 = History(tmp)
        h3.observe("t", [mk(1), mk(2), mk(3), mk(4, 400)], now=1180)
        sb, jb, jl = h3.disk_usage("t")
        ops = [ln.split("\t")[0] for ln in
               open(h3.journal_path("t"), encoding="utf-8").read().splitlines() if ln]
        assert sb > 0 and jl == 5 and ops.count("A") == 0, (sb, jl, ops)
        # 日志攒够阈值自动压实
        h4 = History(tmp, journal_limit_bytes=200)
        for i in range(10):
            h4.observe("t", [mk(1), mk(2), mk(3), mk(4, 400)], now=2000 + i * 30)
        assert os.path.getsize(h4.path_for("t")) > 0
        assert h4.stats["compactions"] >= 1, h4.stats
        # Seen 去重
        s = Seen(os.path.join(tmp, "_seen.json"))
        items = [mk(1), mk(2), mk(3)]
        assert len(s.check_and_add("t", items, now=3000)) == 3
        assert len(s.check_and_add("t", items, now=3010)) == 0
        assert len(Seen(os.path.join(tmp, "_seen.json")).data["t"]) == 3
        print("mw_store selftest PASS (journal-only 首轮 / 重放一致 / sync_all 压实 / "
              "自动压实 / seen 去重)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _cli():
    import argparse
    ap = argparse.ArgumentParser(description="商品档案：查看 / 手动合并日志（更新所有商品）")
    ap.add_argument("tag", nargs="*", default=None, help="要查看或同步的 tag（默认全部）")
    ap.add_argument("--dir", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                  "data", "history"))
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--sync", action="store_true",
                    help="把追加日志全部合并进快照（手动更新所有商品）")
    ap.add_argument("--report", dest="report", action="store_true", default=None,
                    help="同步后顺带刷新记录页（--sync 默认开）")
    ap.add_argument("--no-report", dest="report", action="store_false")
    a = ap.parse_args()

    if a.selftest:
        _selftest()
        return 0

    h = History(a.dir)

    if a.sync:
        tags = a.tag or None
        print(f"== 手动更新商品档案 ({a.dir}) ==")
        t0 = time.time()
        out = h.sync_all(tags, log=print)
        print(f"完成: {len(out)} 个 tag, {int((time.time()-t0)*1000)} ms")
        if a.report is not False:
            try:
                import mw_report
                for t in (tags or sorted(out)):
                    p, n = mw_report.write_report(h, t)
                    print(f"  记录页 {t}: {n} 条 -> {p}")
            except Exception as e:
                print(f"  记录页生成失败: {e}")
        return 0

    tags = a.tag or h.discover_tags() or ["園田智代子"]
    for t in tags:
        recs = h.records(t)
        sb, jb, jl = h.disk_usage(t)
        print(f"{t}: {len(recs)} 条, last={h.last(t)}, "
              f"快照 {sb/1024:.1f} KB, 日志 {jl} 行/{jb/1024:.1f} KB")
        for r in recs[:5]:
            print(" ", r["id"], r["price"], r["title"][:40])
    return 0


if __name__ == "__main__":
    import sys
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(_cli())
