#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""搜索接口封装：POST https://api.mercari.jp/v2/entities:search

已验证事实（详见 capture/FINDINGS.md）：
  - 请求体必须带 searchCondition，关键词在 searchCondition.keyword 里；
  - sort 合法值：SORT_SCORE / SORT_PRICE / SORT_CREATED_TIME（其余一律 400）；
  - order：ORDER_DESC / ORDER_ASC；
  - 单页上限 120（pageSize=120 实测返回 95~120 条）；
  - 翻页靠 meta.nextPageToken（形如 "v1:1"）→ 请求体 pageToken；
  - searchCondition.createdAfterDate 可做「只要某时间之后上架」的增量查询。

命令行：
  python mw_api.py --capture-test 園田智代子        # 验收项 1：抓 ≥100 条
  python mw_api.py --capture-test 園田智代子 --pages 2
  python mw_api.py 園田智代子 --size 30 --json
"""

import argparse
import json
import os
import sys
import time

import mw_auth

SORT_CREATED = "SORT_CREATED_TIME"
SORT_SCORE = "SORT_SCORE"
SORT_PRICE = "SORT_PRICE"
SEARCH_PATH = "/v2/entities:search"
ITEM_URL = "https://jp.mercari.com/item/{}"
SHOP_ITEM_URL = "https://jp.mercari.com/shops/product/{}"
THUMB_FALLBACK = "https://static.mercdn.net/thumb/item/webp/{}_1.jpg"


def build_query(keyword, page_size=30, page_token="", sort=SORT_CREATED,
                order="ORDER_DESC", after_ts=None, before_ts=None,
                device_uuid="", status=None):
    cond = {
        "keyword": keyword, "excludeKeyword": "", "sort": sort, "order": order,
        "status": status or [], "sizeId": [], "categoryId": [], "brandId": [], "sellerId": [],
        "priceMin": 0, "priceMax": 0, "itemConditionId": [], "shippingPayerId": [],
        "shippingFromArea": [], "shippingMethod": [], "colorId": [], "hasCoupon": False,
        "attributes": [], "itemTypes": [], "skuIds": [], "shopIds": [],
        "excludeShippingMethodIds": [],
    }
    if after_ts:
        cond["createdAfterDate"] = str(int(after_ts))
    if before_ts:
        cond["createdBeforeDate"] = str(int(before_ts))
    return {
        "userId": "",
        "config": {"responseToggles": ["QUERY_SUGGESTION_WEB_1", "DEAD_END_QUERY_SUGGESTION"]},
        "pageSize": int(page_size),
        "pageToken": page_token or "",
        "searchSessionId": os.urandom(16).hex(),
        "source": "BaseSerp",
        "indexRouting": "INDEX_ROUTING_UNSPECIFIED",
        "thumbnailTypes": [],
        "searchCondition": cond,
        "serviceFrom": "suruga",
        "withItemBrand": True, "withItemSize": False, "withItemPromotions": True,
        "withItemSizes": True, "withShopname": False, "useDynamicAttribute": True,
        "withSuggestedItems": True, "withOfferPricePromotion": True, "withProductSuggest": True,
        "withParentProducts": False, "withProductArticles": True, "withSearchConditionId": False,
        "withAuction": True,
        "laplaceDeviceUuid": device_uuid,
    }


def normalize(raw):
    """API item -> 统一结构（字段与 C 版 history 保持一致）。"""
    iid = raw.get("id") or ""
    thumbs = raw.get("thumbnails") or []
    thumb = thumbs[0] if thumbs else THUMB_FALLBACK.format(iid)
    try:
        price = int(float(raw.get("price") or 0))
    except (TypeError, ValueError):
        price = 0
    try:
        created = int(float(raw.get("created") or 0))
    except (TypeError, ValueError):
        created = 0
    return {
        "id": iid,
        "title": raw.get("name") or iid,
        "price": price,
        "created": created,
        "thumb": thumb,
        # ITEM_TYPE_BEYOND = Mercari Shops 商品，走 /shops/product/<id>
        "url": (SHOP_ITEM_URL if (raw.get("itemType") == "ITEM_TYPE_BEYOND")
                else ITEM_URL).format(iid),
        "status": raw.get("status") or "",
        "type": raw.get("itemType") or "",
    }


def search(client, keyword, page_size=30, page_token="", sort=SORT_CREATED,
           order="ORDER_DESC", after_ts=None, before_ts=None, status=None):
    """单页查询。返回 dict: items / next / num_found / ms。"""
    body = build_query(keyword, page_size, page_token, sort, order,
                       after_ts=after_ts, before_ts=before_ts,
                       device_uuid=client.keys.device_uuid, status=status)
    obj, ms = client.call(SEARCH_PATH, body, what=f"search<{keyword}>")
    meta = obj.get("meta") or {}
    return {
        "items": [normalize(x) for x in (obj.get("items") or [])],
        "next": meta.get("nextPageToken") or "",
        "num_found": int(float(meta.get("numFound") or 0)),
        "ms": ms,
    }


def fetch(client, keyword, want=60, page_size=120, max_pages=2,
          after_ts=None, sort=SORT_CREATED, order="ORDER_DESC"):
    """按需翻页，直到凑够 want 条或没有下一页。

    返回 dict: items(已按 id 去重) / pages / ms / num_found / requests
    """
    seen = set()
    out = []
    token = ""
    pages = 0
    total_ms = 0
    num_found = 0
    while pages < max_pages:
        r = search(client, keyword, page_size=page_size, page_token=token,
                   sort=sort, order=order, after_ts=after_ts)
        pages += 1
        total_ms += r["ms"]
        num_found = r["num_found"] or num_found
        for it in r["items"]:
            if it["id"] and it["id"] not in seen:
                seen.add(it["id"])
                out.append(it)
        token = r["next"]
        if not token or len(out) >= want or not r["items"]:
            break
    return {"items": out, "pages": pages, "ms": total_ms,
            "num_found": num_found, "requests": pages}


def probe(client, keyword="mercari", page_size=3):
    """发一个极小的搜索请求测通路，返回端到端毫秒（失败 -1）。用于选路。"""
    t0 = time.time()
    try:
        search(client, keyword, page_size=page_size)
        return int((time.time() - t0) * 1000)
    except Exception:
        return -1


def pick_client(data_dir, prefer="none", alt="127.0.0.1:7890", timeout=15,
                country_code="HK", keyword="mercari", request_pacer=None):
    """直连 / 代理 各打一发小请求，返回 (最快可用 client, 探测结果说明)。

    本机实测：直连（TUN）0.3~0.6 s，显式代理 0.3~17 s 抖动大；只开系统代理时反过来。
    所以每次启动现测现选，比写死配置稳。
    """
    cands = []
    for p in (prefer, alt):
        if p is not None and p not in cands:
            cands.append(p)
    best, best_ms, notes = None, None, []
    for p in cands:
        c = mw_auth.Client(data_dir, proxy=p, retry_max=1, timeout=timeout,
                           country_code=country_code, verbose=False)
        c.request_pacer = request_pacer
        ms = probe(c, keyword)
        notes.append(f"{(p or 'direct')}={ms if ms > 0 else 'FAIL'}")
        if ms > 0 and (best_ms is None or ms < best_ms):
            if best is not None:
                best.close()
            best, best_ms = c, ms
        else:
            c.close()
    if best is None:
        best = mw_auth.Client(data_dir, proxy=prefer, timeout=timeout,
                              country_code=country_code, verbose=False)
    return best, notes


def _make_client(args):
    here = os.path.dirname(os.path.abspath(__file__))
    data_dir = args.data_dir or os.path.join(here, "data")
    explicit = args.proxy if args.proxy is not None else os.environ.get("MW_PROXY")
    if explicit:                      # 命令行/env 指定了就走单一路径，不探测
        return mw_auth.Client(data_dir, proxy=explicit, retry_max=args.retry_max, verbose=True)
    client, notes = pick_client(data_dir, prefer="none", alt="127.0.0.1:7890",
                                country_code=args.country_code)
    client.retry_max = args.retry_max
    client.verbose = True
    client.notes = notes
    return client


def main(argv=None):
    ap = argparse.ArgumentParser(description="Mercari 搜索 API 直连客户端")
    ap.add_argument("keyword", nargs="?", default="園田智代子")
    ap.add_argument("--capture-test", metavar="KEYWORD", default=None,
                    help="验收模式：抓 ≥100 条并打印统计")
    ap.add_argument("--pages", type=int, default=2)
    ap.add_argument("--size", type=int, default=30)
    ap.add_argument("--want", type=int, default=100)
    ap.add_argument("--sort", default=SORT_CREATED)
    ap.add_argument("--order", default="ORDER_DESC")
    ap.add_argument("--after", type=int, default=0, help="createdAfterDate（unix 秒）")
    ap.add_argument("--proxy", default=None)
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--country-code", default="HK")
    ap.add_argument("--retry-max", type=int, default=12)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    keyword = a.capture_test or a.keyword
    client = _make_client(a)
    warm = client.warmup()

    if a.capture_test:
        print(f"== capture-test: {keyword} ==")
        print(f"身份: jkt={client.info()['jkt'][:16]}… device={client.keys.device_uuid[:8]}… "
              f"proxy={client.info()['proxy']} warmup={warm}ms")
        t0 = time.time()
        res = fetch(client, keyword, want=max(a.want, 100), page_size=120,
                    max_pages=a.pages, after_ts=a.after or None,
                    sort=a.sort, order=a.order)
        total = int((time.time() - t0) * 1000)
        ids = [x["id"] for x in res["items"]]
        print(f"条数: {len(res['items'])} (去重后), 请求页数: {res['pages']}, "
              f"numFound: {res['num_found']}, 唯一 id: {len(set(ids))}")
        print(f"耗时: API {res['ms']} ms / 端到端 {total} ms")
        print(f"重试: {client.stats['retry']} 次, 失败: {client.stats['fail']} 次")
        if res["items"]:
            first, last = res["items"][0], res["items"][-1]
            print(f"最新: {first['id']} ¥{first['price']} "
                  f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(first['created']))} "
                  f"{first['title'][:40]}")
            print(f"最旧: {last['id']} ¥{last['price']} "
                  f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(last['created']))} "
                  f"{last['title'][:40]}")
            print(f"缩略图: {first['thumb']}")
        ok = len(res["items"]) >= 100 and len(set(ids)) == len(ids)
        print("RESULT:", "PASS" if ok else "FAIL")
        if a.json:
            print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0 if ok else 1

    r = search(client, keyword, page_size=a.size, sort=a.sort, order=a.order,
               after_ts=a.after or None)
    if a.json:
        print(json.dumps(r, ensure_ascii=False, indent=1))
    else:
        print(f"{keyword}: {len(r['items'])} 条, numFound={r['num_found']}, "
              f"next={r['next'] or '-'}, {r['ms']} ms")
        for it in r["items"][:10]:
            print(f"  {it['id']} ¥{it['price']:>7} "
                  f"{time.strftime('%m-%d %H:%M', time.localtime(it['created']))} {it['title'][:50]}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
