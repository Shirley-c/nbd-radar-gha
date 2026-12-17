#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""36 氪抓取器（36kr.com）。

36 氪前端是纯 SPA：任何页面 HTML 都是同一份 25KB 空壳，内容只能走网关接口。
好消息是网关不需要签名、不需要登录，也不会触发页面上那个「正在进行安全检测」。

  统一入口  POST https://gateway.36kr.com + path
  body      {"partner_id":"wap","param":{...},"timestamp":<ms>}

已接 8 个源：

  kr/newsflash  快讯          /api/mis/nav/newsflash/flow    每页 30 条，可翻页
  kr/hot        24 小时热榜    /api/mis/nav/home/nav/rank/hot 50 条，带阅读/点赞
  kr/latest     最新          /api/mis/nav/ifm/subNav/flow  subnavNick=web_news
  kr/recommend  推荐          同上  web_recommend
  kr/finance    财经          同上  ccs
  kr/venture    创投          同上  contact
  kr/auto       汽车          同上  travel
  kr/ai         AI            同上  AI

不接：项目推荐 aireport（平台招商稿）；科技频道已下线（technology 静默回退成「最新」同一批稿）。

正文：
  快讯的正文就在列表的 widgetContent 里，不用进详情页，本脚本直接入库。
  文章正文拿不到——https://36kr.com/p/{id} 对脚本返回 14.5KB 空壳（安全检测页），
  所以文章只存 标题 + summary + 作者 + 链接。

cont_id：文章 kr:a<itemId>，快讯 kr:n<itemId>。
"""

from __future__ import annotations

import argparse
import gzip
import json
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

import thepaper_poll as tp

CN = timezone(timedelta(hours=8))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
GW = "https://gateway.36kr.com"

# (source, 名称, 类型, nick/None, 页数)
SOURCES = [
    ("kr/newsflash", "36氪·快讯",       "flash", None,          3),
    ("kr/hot",       "36氪·24小时热榜", "hot",   None,          1),
    ("kr/latest",    "36氪·最新",       "flow",  "web_news",    2),
    ("kr/recommend", "36氪·推荐",       "flow",  "web_recommend", 1),
    ("kr/finance",   "36氪·财经",       "flow",  "ccs",         2),
    ("kr/venture",   "36氪·创投",       "flow",  "contact",     2),
    ("kr/auto",      "36氪·汽车",       "flow",  "travel",      2),
    ("kr/ai",        "36氪·AI",         "flow",  "AI",          2),
]


def gw(path: str, param: dict, referer: str = "https://36kr.com/",
       timeout: int = 25, retries: int = 2) -> dict:
    """调网关，返回 data 部分。"""
    last = None
    for i in range(retries + 1):
        body = {"partner_id": "wap", "param": param,
                "timestamp": int(time.time() * 1000)}
        req = urllib.request.Request(
            GW + path, data=json.dumps(body).encode(),
            headers={"User-Agent": UA,
                     "Content-Type": "application/json;charset=UTF-8",
                     "Accept": "*/*", "Referer": referer,
                     "Origin": "https://36kr.com", "Accept-Encoding": "gzip"},
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                j = json.loads(raw.decode("utf-8", "ignore"))
            if j.get("code") != 0:
                raise RuntimeError(f"code={j.get('code')} msg={str(j.get('msg'))[:60]}")
            return j.get("data") or {}
        except Exception as exc:            # noqa: BLE001
            last = exc
            time.sleep(1.0 + i * 1.5)
    raise RuntimeError(f"{path} 取数失败：{str(last)[:110]}")


def _ts(ms) -> int:
    try:
        n = int(ms)
    except (TypeError, ValueError):
        return int(time.time())
    return n // 1000 if n > 10 ** 11 else n


def article_url(item_id: int, route: str = "") -> str:
    if route.startswith("detail_newsflash"):
        return f"https://36kr.com/newsflashes/{item_id}"
    return f"https://36kr.com/p/{item_id}"


def norm_article(it: dict, rank: int = 0) -> dict | None:
    m = it.get("templateMaterial") or {}
    title = (m.get("widgetTitle") or "").strip()
    iid = it.get("itemId") or m.get("itemId")
    if not title or not iid:
        return None
    return {
        "cont_id": "kr:a%d" % int(iid),
        "title": title,
        "url": article_url(int(iid), it.get("route") or ""),
        "pub_ts": _ts(m.get("publishTime") or it.get("publishTime")),
        "author": (m.get("authorName") or "36氪").strip(),
        "_summ": (m.get("summary") or "").strip(),
        "_body": "",
        "_hot": 0, "_pos": 0, "_label": "",
    }


def norm_flash(it: dict) -> dict | None:
    m = it.get("templateMaterial") or {}
    title = (m.get("widgetTitle") or "").strip()
    iid = it.get("itemId") or m.get("itemId")
    if not title or not iid:
        return None
    content = (m.get("widgetContent") or "").strip()
    return {
        "cont_id": "kr:n%d" % int(iid),
        "title": title,
        "url": article_url(int(iid), it.get("route") or "detail_newsflash"),
        "pub_ts": _ts(m.get("publishTime")),
        "author": "36氪快讯",
        "_summ": content[:120],
        "_body": content,
        "_hot": 0, "_pos": 0, "_label": "",
    }


def norm_hot(it: dict, rank: int) -> dict | None:
    m = it.get("templateMaterial") or {}
    title = (m.get("widgetTitle") or "").strip()
    iid = it.get("itemId") or m.get("itemId")
    if not title or not iid:
        return None
    read = m.get("statRead") or 0
    praise = m.get("statPraise") or 0
    bits = [f"第 {rank} 位"]
    if read:
        bits.append("阅读 %s" % (f"{read/10000:.1f}万" if read >= 10000 else read))
    if praise:
        bits.append(f"{praise} 赞")
    return {
        "cont_id": "kr:a%d" % int(iid),
        "title": title,
        "url": article_url(int(iid), it.get("route") or ""),
        "pub_ts": _ts(m.get("publishTime") or it.get("publishTime")),
        "author": (m.get("authorName") or "36氪").strip(),
        "_summ": " · ".join(bits),
        "_body": "",
        "_hot": int(read or 0), "_pos": rank, "_label": "",
    }


def fetch_source(kind: str, nick: str | None, pages: int, referer: str) -> list[dict]:
    out: list[dict] = []
    if kind == "flash":
        cb = ""
        for ev in range(pages):
            d = gw("/api/mis/nav/newsflash/flow",
                   {"siteId": 1, "platformId": 2, "pageSize": 30,
                    "pageEvent": ev, "pageCallback": cb}, referer)
            batch = [norm_flash(x) for x in (d.get("itemList") or [])]
            out += [x for x in batch if x]
            cb = d.get("pageCallback") or ""
            if not cb or not d.get("hasNextPage"):
                break
            time.sleep(0.5)
        return out

    if kind == "hot":
        d = gw("/api/mis/nav/home/nav/rank/hot",
               {"siteId": 1, "platformId": 2}, referer)
        for i, x in enumerate(d.get("hotRankList") or [], 1):
            a = norm_hot(x, i)
            if a:
                out.append(a)
        return out

    cb = ""
    for ev in range(pages):
        d = gw("/api/mis/nav/ifm/subNav/flow",
               {"subnavType": 1, "subnavNick": nick, "siteId": 1, "platformId": 2,
                "pageSize": 20, "pageEvent": ev, "pageCallback": cb}, referer)
        batch = [norm_article(x) for x in (d.get("itemList") or [])]
        out += [x for x in batch if x]
        cb = d.get("pageCallback") or ""
        if not cb:
            break
        time.sleep(0.5)
    return out


def save(conn, items: list[dict]) -> tuple[int, int]:
    got, n_new = tp.save_items(conn, items, want_body=False)
    for it in items:
        summ = it.get("_summ") or ""
        body = it.get("_body") or ""
        conn.execute(
            "UPDATE items SET summary=CASE WHEN ?<>'' THEN ? ELSE summary END,"
            " summary_len=CASE WHEN ?<>'' THEN ? ELSE summary_len END,"
            " body=CASE WHEN ?<>'' THEN ? ELSE body END,"
            " body_len=CASE WHEN ?<>'' THEN ? ELSE body_len END,"
            " hot_num=?, band_pos=?, peak_hot=MAX(COALESCE(peak_hot,0),?)"
            " WHERE cont_id=?",
            (summ, summ, summ, len(summ), body, body, body, len(body),
             it.get("_hot", 0), it.get("_pos", 0), it.get("_hot", 0), it["cont_id"]))
    conn.commit()
    return got, n_new


def main():
    ap = argparse.ArgumentParser(description="36 氪抓取器")
    ap.add_argument("--db", default=str(tp.DEFAULT_DB))
    ap.add_argument("--hours", type=float, default=26)
    ap.add_argument("--only", default="")
    args = ap.parse_args()

    cutoff = int(time.time()) - int(args.hours * 3600)
    conn = tp.open_db(args.db)
    t0 = time.time()
    total_new = 0

    for source, name, kind, nick, pages in SOURCES:
        if args.only and args.only != source:
            continue
        referer = ("https://36kr.com/newsflashes/" if kind == "flash"
                   else "https://36kr.com/information/%s/" % (nick or "web_news"))
        try:
            raw = fetch_source(kind, nick, pages, referer)
        except Exception as exc:            # noqa: BLE001
            print(f"{source:<14} 失败：{str(exc)[:90]}")
            continue
        items = [x for x in raw if x["pub_ts"] >= cutoff]
        for it in items:
            it["source"] = source
            it["source_name"] = name
        if not items:
            print(f"{source:<14} 空（或全部掉出时间窗）")
            continue

        got, n_new = save(conn, items)
        # 只保留本入口最近一批顺序
        conn.execute("DELETE FROM orders WHERE source=? AND ts <"
                     " (SELECT MAX(ts) FROM orders WHERE source=?)", (source, source))
        conn.commit()
        total_new += n_new
        ts = [x["pub_ts"] for x in items]
        nbody = sum(1 for x in items if x["_body"])
        print(f"{source:<14} {len(items):>3} 条  新增 {n_new:>3}  全文 {nbody:>3}  "
              f"{datetime.fromtimestamp(min(ts), CN):%m-%d %H:%M} → "
              f"{datetime.fromtimestamp(max(ts), CN):%m-%d %H:%M}  "
              f"首条 {items[0]['title'][:24]}")
        time.sleep(0.5)

    n = conn.execute("SELECT COUNT(*) FROM items WHERE cont_id LIKE 'kr:%'").fetchone()[0]
    per = conn.execute("SELECT source, COUNT(*) FROM orders WHERE source LIKE 'kr/%'"
                       " GROUP BY source ORDER BY source").fetchall()
    conn.close()
    print("\n各入口入库：" + "  ".join(f"{s.split('/')[-1]}={c}" for s, c in per))
    print(f"本轮 {time.time() - t0:.1f}s；新增 {total_new}；库内 36氪 {n} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
