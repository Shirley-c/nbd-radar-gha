#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IT之家抓取器（ithome.com）。

两个数据源，都是站点自己页面在用的：

  滚动新闻  GET  https://www.ithome.com/list/          首屏 50 条
           POST https://www.ithome.com/category/listpage?page=N   每页 50 条
           每条带频道标签（[数码之家]/[业界]…）+ 精确到秒的时间，覆盖全站

  频道页    GET  mobile / digi / pc / game / auto / 5g 的首屏
           POST /category/collectionpage?domain=<slug>&ot=<毫秒时间戳>  继续往前翻

正文：文章页 <div id="paragraph">，开头有个“感谢IT之家网友…的线索投递”小 div，去掉。

source 记成 ithome/roll、ithome/{slug}，工作台按前缀归位。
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

import thepaper_poll as tp

CN = timezone(timedelta(hours=8))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
ROLL_URL = "https://www.ithome.com/list/"
LISTPAGE = "https://www.ithome.com/category/listpage?page={}"
COLLECT = "https://www.ithome.com/category/collectionpage?domain={}&ot={}"

# slug, 名称, 频道页
CHANNELS = [
    ("mobile", "手机", "https://mobile.ithome.com/"),
    ("digi", "数码", "https://digi.ithome.com/"),
    ("pc", "电脑", "https://www.ithome.com/pc/"),
    ("game", "游戏", "https://game.ithome.com/"),
    ("auto", "汽车", "https://auto.ithome.com/"),
    ("5g", "5G", "https://www.ithome.com/5g/"),
]

DELAY = 0.8
TAG_RE = re.compile(r"<[^>]+>")
ART_RE = re.compile(r"^(?:https?:)?//[^/]*ithome\.com(/\d/\d{3}/\d+\.htm)")


def fetch(url: str, referer: str = "https://www.ithome.com/", data: bytes | None = None,
          timeout: int = 25, retries: int = 2) -> str:
    """取一页。data 非 None 时按站内 ajax（POST 空 body）发。"""
    last = None
    for i in range(retries + 1):
        try:
            headers = {"User-Agent": UA, "Accept-Encoding": "gzip",
                       "Accept-Language": "zh-CN,zh;q=0.9", "Referer": referer}
            if data is not None:
                headers["X-Requested-With"] = "XMLHttpRequest"
                headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
            req = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return raw.decode("utf-8", "ignore")
        except Exception as exc:            # noqa: BLE001
            last = exc
            time.sleep(1.5 + i * 2)
    raise RuntimeError(f"取页失败 {url}：{str(last)[:100]}")


def clean(s: str) -> str:
    s = TAG_RE.sub("", s)
    s = htmllib.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def ts(iso: str) -> int:
    s = re.sub(r"\.\d+", "", iso).replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CN)
    return int(dt.timestamp())


def make_id(url: str) -> str:
    m = re.search(r"/html/([a-z]+)/(\d+)\.htm", url)      # lapin 电商稿
    if m:
        return f"ithome:lapin{m.group(2)}"
    m = re.search(r"/(\d)/(\d{3})/(\d+)\.htm", url)
    if m:
        return "ithome:" + m.group(1) + m.group(2) + m.group(3)
    return ""


# ---------------------------------------------------------------- 列表解析

def parse_list(h: str) -> list[dict]:
    """把列表 HTML 里的条目按出现顺序抽出来。

    两种模板共用 data-ot 打时间戳：
      频道页  <div class="c" data-ot="…"> <h2><a class="title" href=…>标题</a>
      滚动页  <a class="c" data-ot="…">[数码之家]</a> <a class="t" href=…>标题</a> <i>时间</i>
    """
    out = []
    for m in re.finditer(r'data-ot="([^"]+)"', h):
        pub = ts(m.group(1))
        if not pub:
            continue
        blk = h[m.end():m.end() + 3000]
        a = (re.search(r'<a[^>]+class="title"[^>]*href="([^"]+)"[^>]*>([^<]+)<', blk)
             or re.search(r'<a[^>]+href="([^"]+)"[^>]*class="title"[^>]*>([^<]+)<', blk)
             or re.search(r'<a[^>]+class="t"[^>]*href="([^"]+)"[^>]*>([^<]+)<', blk))
        if not a:
            continue
        url, title = a.group(1), clean(a.group(2))
        cid = make_id(url)
        if not cid or not title:
            continue
        cat = ""
        c2 = re.search(r'<a class="c"[^>]*>\[([^\]]*)\]</a>', blk)
        if c2:
            cat = c2.group(1)
        out.append({"cont_id": cid, "title": title,
                    "url": url if url.startswith("http") else "https:" + url,
                    "pub_ts": pub, "author": "",
                    "summary": cat,                 # 滚动页把频道标签先塞这里，入库时清掉
                    "external": "lapin.ithome.com" in url})
    # 去重（同页可能有重复）
    seen, uniq = set(), []
    for it in out:
        if it["cont_id"] in seen:
            continue
        seen.add(it["cont_id"])
        uniq.append(it)
    return uniq


def list_roll(cutoff: int, max_pages: int, delay: float) -> list[dict]:
    items = parse_list(fetch(ROLL_URL, referer="https://www.ithome.com/"))
    page = 1
    while page < max_pages and (not items or min(x["pub_ts"] for x in items) >= cutoff):
        page += 1
        time.sleep(delay)
        d = json.loads(fetch(LISTPAGE.format(page), referer=ROLL_URL, data=b""))
        content = d.get("content") or {}
        if not content.get("count"):
            break
        batch = parse_list(content.get("html") or "")
        if not batch:
            break
        items += batch
        print(f"      滚动 第 {page} 页 +{len(batch)} 条 → "
              f"{datetime.fromtimestamp(batch[-1]['pub_ts'], CN):%m-%d %H:%M}")
        if batch[-1]["pub_ts"] < cutoff:
            break
    out, seen = [], set()
    for it in items:
        if it["cont_id"] in seen:
            continue
        seen.add(it["cont_id"])
        out.append(it)
    return [x for x in out if x["pub_ts"] >= cutoff]


def list_channel(slug: str, url: str, cutoff: int, max_pages: int, delay: float) -> list[dict]:
    items = parse_list(fetch(url, referer="https://www.ithome.com/"))
    page = 1
    while page < max_pages and items and min(x["pub_ts"] for x in items) >= cutoff:
        page += 1
        time.sleep(delay)
        ot = int(min(x["pub_ts"] for x in items) * 1000)
        d = json.loads(fetch(COLLECT.format(slug, ot), referer=url, data=b""))
        batch = parse_list((d.get("content") or {}).get("html") or "")
        if not batch:
            break
        items += batch
        print(f"      {slug} 第 {page} 页 +{len(batch)} 条 → "
              f"{datetime.fromtimestamp(batch[-1]['pub_ts'], CN):%m-%d %H:%M}")
        if batch[-1]["pub_ts"] < cutoff:
            break
    out, seen = [], set()
    for it in items:
        if it["cont_id"] in seen:
            continue
        seen.add(it["cont_id"])
        out.append(it)
    return [x for x in out if x["pub_ts"] >= cutoff]


# ---------------------------------------------------------------- 正文

def _div_block(h: str, start: int) -> str:
    """从 <div 起点做简单配对，取整块。"""
    depth, i, n = 0, start, len(h)
    while i < n:
        m = re.compile(r"<(/?)div\b", re.I).search(h, i)
        if not m:
            return h[start:]
        depth += -1 if m.group(1) else 1
        i = m.end()
        if depth == 0:
            end = h.find(">", i)
            return h[start:end + 1]
    return h[start:]


def parse_body(h: str) -> tuple[str, str]:
    m = re.search(r'<div[^>]*id="paragraph"[^>]*>', h)
    if not m:
        return "", ""
    block = _div_block(h, m.start())
    block = re.sub(r"<div[^>]*class=['\"]tougao-user['\"].*?</div>", "", block, flags=re.S)
    block = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", block, flags=re.S)
    block = re.sub(r"<div[^>]*class=['\"](?:tip|ad|related)[^'\"]*['\"].*?</div>", "",
                   block, flags=re.S)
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


def save_body(conn, it: dict, delay: float, referer: str) -> int:
    if it.get("external"):
        return 0
    try:
        text, summ = parse_body(fetch(it["url"], referer=referer))
    except Exception:                       # noqa: BLE001
        text, summ = "", ""
    conn.execute("UPDATE items SET body=?, body_len=?, summary=?, summary_len=?,"
                 " body_tries=body_tries+1 WHERE cont_id=?",
                 (text or None, len(text), summ or None, len(summ), it["cont_id"]))
    conn.commit()
    time.sleep(delay)
    return len(text)


def fill_bodies(conn, items, delay: float, referer: str) -> None:
    todo = [x for x in items if not x.get("external")]
    for n, it in enumerate(todo, 1):
        row = conn.execute("SELECT body_len FROM items WHERE cont_id=?",
                           (it["cont_id"],)).fetchone()
        if not row or row[0]:
            continue
        size = save_body(conn, it, delay, referer)
        print(f"      正文 {n}/{len(todo)}  {size:>5} 字  {it['title'][:26]}")


# ---------------------------------------------------------------- 主流程

def main():
    ap = argparse.ArgumentParser(description="IT之家抓取")
    ap.add_argument("--db", default=str(tp.DEFAULT_DB))
    ap.add_argument("--only", help="只跑指定源，逗号分隔（roll 或 slug / 名称）")
    ap.add_argument("--hours", type=float, default=26)
    ap.add_argument("--max-pages", type=int, default=20)
    ap.add_argument("--delay", type=float, default=DELAY)
    ap.add_argument("--body-delay", type=float, default=0.5)
    ap.add_argument("--no-body", action="store_true")
    ap.add_argument("--no-roll", action="store_true")
    args = ap.parse_args()

    cutoff = int(time.time()) - int(args.hours * 3600)
    keys = [k.strip() for k in (args.only or "").split(",") if k.strip()]
    picked = [(s, n, u) for s, n, u in CHANNELS
              if not keys or s in keys or any(k in n for k in keys)]
    do_roll = (not keys or "roll" in keys or any("滚动" in k for k in keys)) and not args.no_roll

    conn = tp.open_db(args.db)
    t0 = time.time()
    total = new = 0

    jobs = []
    if do_roll:
        jobs.append(("ithome/roll", "滚动新闻",
                     lambda: list_roll(cutoff, args.max_pages, args.delay), ROLL_URL))
    for slug, name, url in picked:
        jobs.append((f"ithome/{slug}", name,
                     lambda s=slug, u=url: list_channel(s, u, cutoff, args.max_pages, args.delay),
                     url))

    for source, name, loader, referer in jobs:
        try:
            items = loader()                     # 保持站点原始顺序，不排序
            for it in items:
                it["source"] = source
                it["source_name"] = f"IT之家·{name}"
                it["summary"] = None             # 滚动页的频道标签不入库
            if not items:
                print(f"{name:<8}   0 条（24 小时内没有新内容）")
                continue
            got, n_new = tp.save_items(conn, items, want_body=False)
            total += got
            new += n_new
            span = (f"{datetime.fromtimestamp(items[-1]['pub_ts'], CN):%m-%d %H:%M} → "
                    f"{datetime.fromtimestamp(items[0]['pub_ts'], CN):%m-%d %H:%M}")
            print(f"{name:<8} {got:>4} 条  新增 {n_new:>3}  {span}")
            if not args.no_body:
                fill_bodies(conn, items, args.body_delay, referer)
        except Exception as exc:            # noqa: BLE001
            print(f"{name:<8} 失败：{str(exc)[:110]}")
        time.sleep(args.delay)

    conn.execute("DELETE FROM orders WHERE source LIKE 'ithome/%' AND ts <"
                 " (SELECT MAX(o2.ts) FROM orders o2 WHERE o2.source=orders.source)")
    stale = conn.execute("DELETE FROM items WHERE cont_id LIKE 'ithome:%'"
                         " AND cont_id NOT IN (SELECT cont_id FROM orders)").rowcount
    conn.commit()
    n = conn.execute("SELECT COUNT(*) FROM items WHERE cont_id LIKE 'ithome:%'").fetchone()[0]
    conn.close()
    print(f"\n本轮耗时 {time.time() - t0:.1f}s；抓回 {total} 条，新增 {new} 条；"
          f"清掉旧稿 {stale} 条；库内 IT之家 {n} 条")


if __name__ == "__main__":
    sys.exit(main())