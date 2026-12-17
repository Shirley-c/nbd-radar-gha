#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""央视新闻抓取器（news.cctv.com / tv.cctv.com）。

三种数据源，都是站点自己页面在用的：
  频道  JSONP  https://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/{slug}_{page}.jsonp
        返回 data.list，80 条/页，带 title / brief / focus_date / url / id
  新闻联播 HTML 列表 https://tv.cctv.com/lm/xwlb/ ，一天一期，条目是当天的分条新闻

正文：文章页把正文塞在 `var contentdate = '<p>…</p>'` 里，取出来就是干净的段落。

source 记成 cctv/{slug}，工作台按前缀归位。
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
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
JP_BASE = "https://news.cctv.com/2019/07/gaiban/cmsdatainterface/page/"

# slug, 名称
CHANNELS = [
    ("news", "新闻（首页）"), ("china", "国内"), ("world", "国际"),
    ("society", "社会"), ("law", "法治"), ("ent", "文娱"),
    ("tech", "科技"), ("life", "生活"), ("edu", "教育"),
    ("economy_zixun", "经济"),
]
NAV = {"news": "https://news.cctv.com/", "china": "https://news.cctv.com/china/",
       "world": "https://news.cctv.com/world/", "society": "https://news.cctv.com/society/",
       "law": "https://news.cctv.com/law/", "ent": "https://news.cctv.com/ent/",
       "tech": "https://news.cctv.com/tech/", "life": "https://news.cctv.com/life/",
       "edu": "https://news.cctv.com/edu/", "economy_zixun": "https://jingji.cctv.com/"}

DELAY = 0.8
TAG_RE = re.compile(r"<[^>]+>")


def fetch(url: str, referer: str = "https://news.cctv.com/", timeout: int = 25,
          retries: int = 2) -> str:
    last = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA, "Accept-Encoding": "gzip",
                "Accept-Language": "zh-CN,zh;q=0.9", "Referer": referer})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return raw.decode("utf-8", "ignore")
        except Exception as exc:            # noqa: BLE001
            last = exc
            time.sleep(1.5 + i * 2)
    raise RuntimeError(f"取页失败：{str(last)[:120]}")


def clean(s: str) -> str:
    s = TAG_RE.sub("", s)
    s = htmllib.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def ts(s: str) -> int:
    try:
        return int(datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
                   .replace(tzinfo=CN).timestamp())
    except Exception:                       # noqa: BLE001
        return int(time.time())


# ---------------------------------------------------------------- 列表

def list_channel(slug: str, cutoff: int, max_pages: int, delay: float) -> list[dict]:
    out = []
    for page in range(1, max_pages + 1):
        raw = fetch(f"{JP_BASE}{slug}_{page}.jsonp", referer=NAV.get(slug, "https://news.cctv.com/"))
        body = raw[raw.find("(") + 1:raw.rfind(")")]
        data = json.loads(body).get("data", {})
        lst = data.get("list") or []
        if not lst:
            break
        for a in lst:
            url = a.get("url") or ""
            aid = a.get("id") or ""
            if not url or not a.get("title"):
                continue
            out.append({
                "cont_id": f"cctv:{aid}",
                "title": a["title"].strip(),
                "url": url,
                "pub_ts": ts(a.get("focus_date") or ""),
                "author": "",
                "summary": (a.get("brief") or "")[:180],
                "external": False,
            })
        if min(x["pub_ts"] for x in out) < cutoff:
            break
        if len(lst) < 80:
            break
        time.sleep(delay)
    return [x for x in out if x["pub_ts"] >= cutoff]


def list_xwlb(cutoff: int) -> list[dict]:
    h = fetch("https://tv.cctv.com/lm/xwlb/", referer="https://tv.cctv.com/")
    out = []
    for m in re.finditer(
            r'<li><div class="image"><a href="(https://tv\.cctv\.com/(\d{4})/(\d{2})/(\d{2})/'
            r'(VIDE\w+)\.shtml)"[^>]*alt="([^"]*)"', h):
        url, y, mo, d, vid, title = m.groups()
        dt = datetime(int(y), int(mo), int(d), 19, 0, tzinfo=CN)
        if int(dt.timestamp()) < cutoff:
            continue
        out.append({
            "cont_id": f"cctv:{vid}",
            "title": htmllib.unescape(title).strip(),
            "url": url,
            "pub_ts": int(dt.timestamp()),
            "author": "",
            "summary": "",
            "external": False,
        })
    return out


# ---------------------------------------------------------------- 正文

def _div_block(html: str, start: int) -> str:
    depth = 0
    end = start
    for m in re.finditer(r"<div\b|</div>", html[start:]):
        depth += 1 if m.group(0) == "<div" else -1
        if depth == 0:
            end = start + m.end()
            break
    return html[start:end]


def _flatten(raw: str) -> str:
    raw = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", raw, flags=re.S)
    paras = [clean(p) for p in re.split(r"</p>|<br\s*/?>", raw)]
    return "\n".join(p for p in paras if len(p) > 1)


def parse_body(html: str) -> tuple[str, str]:
    raw = ""
    m = re.search(r"var\s+contentdate\s*=\s*'(.*?)'\s*</?script", html, re.S)
    if m:
        raw = m.group(1)
        if "\\" in raw:                       # 少量页面里引号被转义
            raw = raw.replace("\\'", "'").replace('\\"', '"')
    if not raw:                               # 另一套模板：正文写在 div.text_area / div#content_area
        for pat in (r'<div[^>]*class="[^"]*\btext_area\b[^"]*"[^>]*>',
                    r'<div[^>]*id="content_area"[^>]*>'):
            mm = re.search(pat, html)
            if not mm:
                continue
            block = _div_block(html, mm.start())
            txt = _flatten(block)
            if len(txt) >= 20:
                raw = block
                break
    if not raw:
        return "", ""
    raw = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", raw, flags=re.S)
    paras = [clean(p) for p in re.split(r"</p>|<br\s*/?>", raw)]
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
    try:
        text, summ = parse_body(fetch(it["url"], referer=referer))
    except Exception:                        # noqa: BLE001
        text, summ = "", ""
    if not text:
        return 0
    conn.execute("UPDATE items SET body=?, body_len=?, summary=?, summary_len=?,"
                 " body_tries=body_tries+1 WHERE cont_id=?",
                 (text, len(text), summ or it.get("summary") or None,
                  len(summ), it["cont_id"]))
    conn.commit()
    time.sleep(delay)
    return len(text)


def fill_bodies(conn, items, delay: float, referer: str) -> None:
    for n, it in enumerate(items, 1):
        row = conn.execute("SELECT body_len FROM items WHERE cont_id=?",
                           (it["cont_id"],)).fetchone()
        if not row or row[0]:
            continue
        size = save_body(conn, it, delay, referer)
        print(f"      正文 {n}/{len(items)}  {size:>5} 字  {it['title'][:26]}")


# ---------------------------------------------------------------- 主流程

def main():
    ap = argparse.ArgumentParser(description="央视新闻抓取")
    ap.add_argument("--db", default=str(tp.DEFAULT_DB))
    ap.add_argument("--only", help="只跑指定源，逗号分隔（slug 或名称）")
    ap.add_argument("--hours", type=float, default=26)
    ap.add_argument("--max-pages", type=int, default=6)
    ap.add_argument("--delay", type=float, default=DELAY)
    ap.add_argument("--body-delay", type=float, default=0.6)
    ap.add_argument("--no-body", action="store_true")
    args = ap.parse_args()

    cutoff = int(time.time()) - int(args.hours * 3600)
    keys = [k.strip() for k in (args.only or "").split(",") if k.strip()]
    picked = [(s, n) for s, n in CHANNELS
              if not keys or s in keys or any(k in n for k in keys)]
    do_xwlb = not keys or "xwlb" in keys or any("新闻联播" in k for k in keys)

    conn = tp.open_db(args.db)
    t0 = time.time()
    total = new = 0

    jobs = [(f"cctv/{s}", n, lambda s=s: list_channel(s, cutoff, args.max_pages, args.delay),
             NAV.get(s, "https://news.cctv.com/")) for s, n in picked]
    if do_xwlb:
        jobs.append(("cctv/xwlb", "新闻联播", lambda: list_xwlb(cutoff), "https://tv.cctv.com/"))

    for source, name, loader, referer in jobs:
        try:
            items = loader()
            items.sort(key=lambda x: x["pub_ts"], reverse=True)
            for it in items:
                it["source"] = source
                it["source_name"] = f"央视·{name}"
            if not items:
                print(f"{name:<10}   0 条（24 小时内没有新内容）")
                continue
            got, n_new = tp.save_items(conn, items, want_body=False)
            total += got
            new += n_new
            span = (f"{datetime.fromtimestamp(items[-1]['pub_ts'], CN):%m-%d %H:%M} → "
                    f"{datetime.fromtimestamp(items[0]['pub_ts'], CN):%m-%d %H:%M}")
            print(f"{name:<10} {got:>4} 条  新增 {n_new:>3}  {span}")
            if not args.no_body:
                fill_bodies(conn, items, args.body_delay, referer)
        except Exception as exc:            # noqa: BLE001
            print(f"{name:<10} 失败：{str(exc)[:100]}")
        time.sleep(args.delay)

    conn.execute("DELETE FROM orders WHERE source LIKE 'cctv/%' AND ts <"
                 " (SELECT MAX(o2.ts) FROM orders o2 WHERE o2.source=orders.source)")
    stale = conn.execute("DELETE FROM items WHERE cont_id LIKE 'cctv:%'"
                         " AND cont_id NOT IN (SELECT cont_id FROM orders)").rowcount
    conn.commit()
    n = conn.execute("SELECT COUNT(*) FROM items WHERE cont_id LIKE 'cctv:%'").fetchone()[0]
    conn.close()
    print(f"\n本轮耗时 {time.time() - t0:.1f}s；抓回 {total} 条，新增 {new} 条；"
          f"清掉旧稿 {stale} 条；库内央视 {n} 条")


if __name__ == "__main__":
    sys.exit(main())