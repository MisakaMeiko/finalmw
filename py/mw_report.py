#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""记录页 HTML 生成：结构/字段/徽标与 C 版 `src/history.c` 保持一致。

- 卡片流：缩略图 + 标题（跳商品页）+ 价格 + 商品 ID
- 状态徽标：`新增 · 在售`（24h 内首次发现）/ `在售` / `已消失` / `未抓取`
- 顶部统计：累计 / 24h 新增 / 在售 / 已消失 / 最后抓取 / 页面生成
- 搜索框实时筛选（存 sessionStorage），页面 30 秒自动刷新
"""

import html
import os
import time

CSS = (
    ":root{color-scheme:light dark}"
    "body{margin:0;font:14px/1.5 -apple-system,'Segoe UI','Yu Gothic UI',sans-serif;"
    "background:#f5f6f8;color:#1b1f24}"
    "header{position:sticky;top:0;z-index:9;background:#fff;border-bottom:1px solid #e3e6ea;"
    "padding:14px 20px;box-shadow:0 1px 4px rgba(0,0,0,.04)}"
    "h1{margin:0 0 6px;font-size:18px}"
    ".stats{display:flex;gap:16px;flex-wrap:wrap;font-size:13px;color:#5a636e}"
    ".stats b{color:#1b1f24}"
    ".bar{margin-top:10px;display:flex;gap:10px;align-items:center;flex-wrap:wrap}"
    "input#q{flex:1 1 240px;max-width:360px;padding:7px 10px;border:1px solid #cfd4da;"
    "border-radius:8px;font-size:13px;background:#fff;color:inherit}"
    ".hint{font-size:12px;color:#8a929c}"
    "main{padding:16px 20px 40px;display:grid;gap:14px;"
    "grid-template-columns:repeat(auto-fill,minmax(260px,1fr))}"
    ".card{background:#fff;border:1px solid #e3e6ea;border-radius:12px;overflow:hidden;"
    "display:flex;flex-direction:column}"
    ".thumb{display:block;aspect-ratio:1/1;background:#eceff3}"
    ".thumb img{width:100%;height:100%;object-fit:cover;display:block}"
    ".body{padding:10px 12px 12px;display:flex;flex-direction:column;gap:6px}"
    ".title{color:inherit;text-decoration:none;font-weight:600;font-size:13px;line-height:1.4;"
    "display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}"
    ".title:hover{text-decoration:underline}"
    ".price{font-weight:700;font-size:15px}"
    ".meta{font-size:11.5px;color:#77808a;line-height:1.6}"
    ".meta b{color:#3d454e;font-weight:600}"
    ".badge{display:inline-block;font-size:11px;padding:1px 8px;border-radius:999px;"
    "border:1px solid transparent;align-self:flex-start}"
    ".b-new{background:#e7f6ec;color:#1a7f43;border-color:#bfe6cd}"
    ".b-live{background:#eef3ff;color:#2f5bd7;border-color:#cfdcfb}"
    ".b-gone{background:#f2f3f5;color:#77808a;border-color:#e0e3e8}"
    "footer{padding:0 20px 30px;font-size:12px;color:#8a929c}"
    "code{background:#eceff3;padding:1px 5px;border-radius:4px}"
)

JS = (
    "(function(){var q=document.getElementById('q'),g=document.getElementById('grid');"
    "var saved=sessionStorage.getItem('mwq');if(saved){q.value=saved;apply();}"
    "q.addEventListener('input',function(){sessionStorage.setItem('mwq',q.value);apply();});"
    "function apply(){var v=q.value.trim().toLowerCase();"
    "Array.prototype.forEach.call(g.children,function(c){"
    "c.style.display=(!v||c.textContent.toLowerCase().indexOf(v)>=0)?'':'none';});}"
    "})();"
)


def fmt_ts(ts):
    if not ts:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(ts)))


def build_html(tag, recs, last_snapshot, tsv_path, now=None, refresh=30):
    now = int(now or time.time())
    e = html.escape

    new24 = sum(1 for r in recs if now - r["first_seen"] <= 86400)
    if last_snapshot > 0:
        live = sum(1 for r in recs if r["last_seen"] >= last_snapshot)
        gone = len(recs) - live
    else:
        live, gone = 0, 0

    cards = []
    for r in sorted(recs, key=lambda r: (-r["first_seen"], r["id"])):
        title = r["title"] or r["id"]
        if last_snapshot > 0 and r["last_seen"] >= last_snapshot:
            if now - r["first_seen"] <= 86400:
                cls, txt = "b-new", "新增 · 在售"
            else:
                cls, txt = "b-live", "在售"
        elif last_snapshot <= 0:
            cls, txt = "b-live", "未抓取"
        else:
            cls, txt = "b-gone", "已消失"
        thumb = r.get("thumb") or ""
        img = (f'<img src="{e(thumb)}" loading="lazy" alt="{e(title)}" '
               f'onerror="this.style.display=\'none\'">') if thumb else ""
        cards.append(
            f'<article class="card"><a class="thumb" href="{e(r["url"])}" target="_blank" '
            f'rel="noreferrer noopener">{img}</a><div class="body">'
            f'<a class="title" href="{e(r["url"])}" target="_blank" rel="noreferrer noopener">{e(title)}</a>'
            f'<div class="price">¥{int(r["price"] or 0)}</div>'
            f'<span class="badge {cls}">{txt}</span>'
            f'<div class="meta">首次 <b>{fmt_ts(r["first_seen"])}</b><br>'
            f'最近 <b>{fmt_ts(r["last_seen"])}</b><br>ID <code>{e(r["id"])}</code></div>'
            f'</div></article>')

    return (
        '<!doctype html><html lang="ja"><head><meta charset="utf-8">'
        f'<meta http-equiv="refresh" content="{refresh}">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{e(tag)} · Mercari 记录</title><style>{CSS}</style></head><body>'
        f'<header><h1>{e(tag)}</h1><div class="stats">'
        f'<span>累计 <b>{len(recs)}</b> 条</span>'
        f'<span>24h 新增 <b>{new24}</b></span>'
        f'<span>在售 <b>{live}</b></span>'
        f'<span>已消失 <b>{gone}</b></span>'
        f'<span>最后抓取 <b>{fmt_ts(last_snapshot)}</b></span>'
        f'<span>页面生成 <b>{fmt_ts(now)}</b></span></div>'
        '<div class="bar"><input id="q" placeholder="筛选标题 / 商品 ID…">'
        f'<span class="hint">每 {refresh} 秒自动刷新 · 数据文件 <code>{e(tsv_path)}</code>'
        ' · Python 直连 API 版</span></div></header>'
        f'<main id="grid">{"".join(cards)}</main>'
        '<footer>本地记录，仅保存你监测过的 tag；图片来自 Mercari CDN，需要联网才能看到。</footer>'
        f'<script>{JS}</script></body></html>'
    )


def write_report(history, tag, out_dir=None):
    """生成 <tag>.html，返回 (path, count)。"""
    recs = history.records(tag)
    last = history.last(tag)
    tsv = history.path_for(tag)
    path = os.path.join(out_dir or history.base,
                        os.path.basename(history.path_for(tag)).rsplit(".", 1)[0] + ".html")
    text = build_html(tag, recs, last, tsv)
    tmp = path + ".tmp"
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)
    return path, len(recs)


if __name__ == "__main__":
    import argparse
    import mw_store
    ap = argparse.ArgumentParser()
    ap.add_argument("tag", nargs="*", default=None)
    ap.add_argument("--dir", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                  "data", "history"))
    a = ap.parse_args()
    h = mw_store.History(a.dir)
    tags = a.tag or [f[:-4] for f in os.listdir(a.dir) if f.endswith(".tsv")]
    for t in tags:
        p, n = write_report(h, t)
        print(f"{t}: {n} 条 -> {p}")
