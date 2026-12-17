#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""第一财经抓取器。

和每经不一样，一财有 JSON 列表接口，不用解析列表页：
    频道  https://www.yicai.com/api/ajax/getlistbycid?cid={id}&page={n}&pagesize=50
    快讯  https://www.yicai.com/api/ajax/getbrieflist?page={n}&pagesize=50
正文仍然要取文章页 https://www.yicai.com/news/{NewsID}.html，容器是 div.m-txt。

产物写进 thepaper.db，source 记成 yicai/{cid}（快讯是 yicai/brief）。
"""

from __future__ import annotations

import argparse
import gzip
import html as htmllib
import json
import re
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import thepaper_poll as tp

CN = timezone(timedelta(hours=8))
BASE = "https://www.yicai.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

# (cid, 名称)。brief 是 7×24 快讯接口，走另一条路。
CHANNELS = [
    (54, "A 股"), (53, "金融"), (49, "大政"), (57, "产经"), (52, "全球"),
    (56, "海外市场"), (58, "科技"), (51, "区域"), (200, "评论"),
    (61, "商业人文"), (438, "阅读周刊"), (59, "地产"), (201, "汽车"),
    (100000320, "资讯"),
]
DELAY = 1.0
TAG_RE = re.compile(r"<[^>]+>")


def fetch(url: str, timeout: int = 30, retries: int = 2) -> str:
    last = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Accept": "application/json, text/html;q=0.9",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Accept-Encoding": "gzip",
                "Referer": BASE + "/",
            })
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return raw.decode("utf-8", "ignore")
        except Exception as exc:            # noqa: BLE001
            last = exc
            time.sleep(1.5 + i * 2)
    raise RuntimeError(f"取页失败：{str(last)[:120]}")


def get_json(url: str):
    return json.loads(fetch(url))


def clean(s: str) -> str:
    s = TAG_RE.sub("", s)
    s = htmllib.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def parse_ts(s: str) -> int:
    """CreateDate 形如 2026-12-09T18:29:54。"""
    try:
        return int(datetime.fromisoformat(s.replace("Z", "")).replace(tzinfo=CN).timestamp())
    except Exception:                       # noqa: BLE001
        return int(time.time())


def item_from_news(a: dict) -> dict:
    aid = a.get("NewsID")
    return {
        "cont_id": f"yicai:{aid}",
        "title": (a.get("NewsTitle") or "").strip(),
        "url": f"{BASE}/news/{aid}.html",
        "pub_ts": parse_ts(a.get("CreateDate") or ""),
        "author": a.get("NewsAuthor") or "",
        "summary": a.get("NewsNotes") or "",
        "external": False,
    }


def item_from_brief(a: dict) -> dict:
    lid = a.get("LiveID")
    return {
        "cont_id": f"yicai:{lid}",
        "title": (a.get("LiveTitle") or "").strip(),
        "url": f"{BASE}/brief/{lid}.html",
        "pub_ts": parse_ts(a.get("CreateDate") or ""),
        "author": "",
        "summary": (a.get("LiveContent") or "")[:180],
        "external": False,
        "body": (a.get("LiveContent") or "").strip(),   # 快讯正文就在列表里
    }


# ---------------------------------------------------------------- 正文

BODY_OPEN_RE = re.compile(r'<div[^>]*class="m-txt"[^>]*>')


def _div_block(html: str, start: int) -> str:
    depth = 0
    end = start
    for m in re.finditer(r"<div\b|</div>", html[start:]):
        depth += 1 if m.group(0) == "<div" else -1
        if depth == 0:
            end = start + m.end()
            break
    return html[start:end]


def parse_body(html: str) -> tuple[str, str]:
    m = BODY_OPEN_RE.search(html)
    if not m:
        return "", ""
    block = _div_block(html, m.start())
    block = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", block, flags=re.S)
    paras = [clean(p) for p in re.split(r"</p>|<br\s*/?>", block)]
    paras = [p for p in paras if len(p) > 1]
    text = "\n".join(paras)
    summ = ""
    for p in paras:
        if len(p) >= 30:
            summ = p
            break
    if not summ and paras:
        summ = paras[0]
    return text, summ[:180]


def save_body(conn, cont_id: str, url: str, delay: float) -> int:
    try:
        text, summ = parse_body(fetch(url))
    except Exception:                        # noqa: BLE001
        text, summ = "", ""
    if not text:
        return 0
    conn.execute("UPDATE items SET body=?, body_len=?, summary=?, summary_len=?,"
                 " body_tries=body_tries+1 WHERE cont_id=?",
                 (text, len(text), summ or None, len(summ), cont_id))
    conn.commit()
    time.sleep(delay)
    return len(text)


def fill_bodies(conn, items, delay: float) -> None:
    for n, it in enumerate(items, 1):
        row = conn.execute("SELECT body_len FROM items WHERE cont_id=?",
                           (it["cont_id"],)).fetchone()
        if not row or row[0]:
            continue
        if it.get("body"):                        # 快讯：列表里已经带正文
            conn.execute("UPDATE items SET body=?, body_len=?, summary=?, summary_len=?"
                         " WHERE cont_id=?",
                         (it["body"], len(it["body"]), it.get("summary"),
                          len(it.get("summary") or ""), it["cont_id"]))
            conn.commit()
            print(f"      正文 {n}/{len(items)}  {len(it['body']):>5} 字（快讯） {it['title'][:24]}")
            continue
        size = save_body(conn, it["cont_id"], it["url"], delay)
        print(f"      正文 {n}/{len(items)}  {size:>5} 字  {it['title'][:24]}")


# ---------------------------------------------------------------- 抓取

def pull_channel(conn, cid: int, name: str, cutoff: int, pagesize: int,
                 max_pages: int, args) -> tuple[int, int]:
    """翻页把 24 小时内的稿子攒齐，一次性入库——分多次入库会被"只留最近一批"清掉。"""
    items = []
    for page in range(1, max_pages + 1):
        url = (f"{BASE}/api/ajax/getlistbycid?cid={cid}&page={page}"
               f"&pagesize={pagesize}")
        arr = get_json(url)
        if not arr:
            break
        batch = [item_from_news(a) for a in arr if a.get("NewsID") and a.get("NewsTitle")]
        items += [it for it in batch if it["pub_ts"] >= cutoff]
        oldest = min((it["pub_ts"] for it in batch), default=0)
        if oldest < cutoff:
            break
        time.sleep(args.delay)
    items.sort(key=lambda x: x["pub_ts"], reverse=True)
    for it in items:
        it["source"] = f"yicai/{cid}"
        it["source_name"] = f"一财·{name}"
    if not items:
        return 0, 0
    got, new = tp.save_items(conn, items, want_body=False)
    if not args.no_body:
        fill_bodies(conn, items, args.body_delay)
    return got, new


def pull_brief(conn, cutoff: int, pagesize: int, max_pages: int, args) -> tuple[int, int]:
    items = []
    for page in range(1, max_pages + 1):
        arr = get_json(f"{BASE}/api/ajax/getbrieflist?page={page}&pagesize={pagesize}")
        if not arr:
            break
        batch = [item_from_brief(a) for a in arr if a.get("LiveID") and a.get("LiveTitle")]
        items += [it for it in batch if it["pub_ts"] >= cutoff]
        oldest = min((it["pub_ts"] for it in batch), default=0)
        if oldest < cutoff:
            break
        time.sleep(args.delay)
    items.sort(key=lambda x: x["pub_ts"], reverse=True)
    for it in items:
        it["source"] = "yicai/brief"
        it["source_name"] = "一财·快讯"
    if not items:
        return 0, 0
    got, new = tp.save_items(conn, items, want_body=False)
    if not args.no_body:
        fill_bodies(conn, items, 0)
    return got, new


def main():
    ap = argparse.ArgumentParser(description="第一财经抓取")
    ap.add_argument("--db", default=str(tp.DEFAULT_DB))
    ap.add_argument("--only", help="只跑指定栏目，逗号分隔（cid 或名称）")
    ap.add_argument("--hours", type=float, default=26)
    ap.add_argument("--pagesize", type=int, default=50)
    ap.add_argument("--max-pages", type=int, default=8)
    ap.add_argument("--delay", type=float, default=DELAY)
    ap.add_argument("--body-delay", type=float, default=0.6)
    ap.add_argument("--no-body", action="store_true")
    ap.add_argument("--dry", action="store_true")
    args = ap.parse_args()

    cutoff = int(time.time()) - int(args.hours * 3600)
    keys = [k.strip() for k in (args.only or "").split(",") if k.strip()]
    picked = [(cid, n) for cid, n in CHANNELS
              if not keys or str(cid) in keys or any(k in n for k in keys)]
    do_brief = not keys or "brief" in keys or any("快讯" in k for k in keys)

    conn = tp.open_db(args.db)
    t0 = time.time()
    total = new = 0

    if do_brief:
        got, n = pull_brief(conn, cutoff, args.pagesize, args.max_pages, args)
        total += got
        new += n
        print(f"{'快讯':<10} {got:>4} 条  新增 {n:>3}")
        time.sleep(args.delay)

    for cid, name in picked:
        try:
            got, n = pull_channel(conn, cid, name, cutoff, args.pagesize,
                                  args.max_pages, args)
            total += got
            new += n
            print(f"{name:<10} {got:>4} 条  新增 {n:>3}（cid={cid}）")
        except Exception as exc:            # noqa: BLE001
            print(f"{name:<10} 失败：{str(exc)[:100]}")
        time.sleep(args.delay)

    # 每个源只保留最近一批，避免徽标和列表对不上
    conn.execute("DELETE FROM orders WHERE source LIKE 'yicai/%' AND ts <"
                 " (SELECT MAX(o2.ts) FROM orders o2 WHERE o2.source=orders.source)")
    stale = conn.execute("DELETE FROM items WHERE cont_id LIKE 'yicai:%'"
                         " AND cont_id NOT IN (SELECT cont_id FROM orders)").rowcount
    conn.commit()
    n = conn.execute("SELECT COUNT(*) FROM items WHERE cont_id LIKE 'yicai:%'").fetchone()[0]
    conn.close()
    print(f"\n本轮耗时 {time.time() - t0:.1f}s；抓回 {total} 条，新增 {new} 条；"
          f"清掉旧稿 {stale} 条；库内一财 {n} 条")


if __name__ == "__main__":
    sys.exit(main())