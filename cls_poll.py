#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""财联社抓取器（cls.cn）。

三个数据源，都是站点自己在用的接口：

  电报    GET /v1/roll/get_roll_list?app=CailianpressWeb&os=web&sv=8.4.6&rn=50&last_time=
          sign = md5(sha1("&".join(k=v 按 k 排序)))
          正文直接就在 roll_data[i].content 里（HTML），不用进详情页。
          限制：rn 最多 50，last_time 服务端忽略 → 翻不回更早，只能靠多跑几轮累积。

  首页    GET https://www.cls.cn/        服务端渲染，文章链接 /detail/<id>（约 63 篇/天）
  频道    GET /v3/depth/home/assembled/<id>     id 与 /depth?id= 一致
          1000 头条 / 1007 环球 / 1111 科创 / 1135 港股 / 1003 A股 / 1032 金融

  正文    文章页 /detail/<id> 的 __NEXT_DATA__ → props.pageProps.articleDetail.content
          同页还有 ctime / brief / author / isFree，一次请求全拿到。

source 记成 cls/roll、cls/home、cls/depth/<id>，工作台按前缀归位。
cont_id 用 cls:t<电报 id> / cls:a<文章 id>，因为两个 id 空间会撞号。
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import thepaper_poll as tp

CN = timezone(timedelta(hours=8))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
BASE = "https://www.cls.cn"
API_BASE = {"app": "CailianpressWeb", "os": "web", "sv": "8.4.6"}

# /depth?id= 后面的数字，就是 /v3/depth/home/assembled/ 后面那段
CHANNELS = [
    ("1000", "头条"),
    ("1007", "环球"),
    ("1111", "科创"),
    ("1135", "港股"),
    ("1003", "A股"),
    ("1032", "金融"),
]

ROLL_RN = 50
DELAY = 0.6


# ---------------------------------------------------------------- 请求

def _sign(params: dict) -> str:
    raw = "&".join(f"{k}={params[k]}" for k in sorted(params))
    return hashlib.md5(hashlib.sha1(raw.encode()).hexdigest().encode()).hexdigest()


def fetch(url: str, referer: str = BASE + "/", timeout: int = 25, retries: int = 2) -> str:
    last = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA, "Accept-Encoding": "gzip",
                "Accept-Language": "zh-CN,zh;q=0.9", "Referer": referer,
            })
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return raw.decode("utf-8", "ignore")
        except Exception as exc:            # noqa: BLE001
            last = exc
            time.sleep(1.2 + i * 2)
    raise RuntimeError(f"取页失败 {url}：{str(last)[:100]}")


def api(path: str, params: dict | None = None, referer: str = BASE + "/") -> dict:
    p = dict(API_BASE)
    p.update(params or {})
    p["sign"] = _sign(p)
    url = f"{BASE}{path}?{urllib.parse.urlencode(p)}"
    data = json.loads(fetch(url, referer=referer))
    if data.get("errno") not in (0, None):
        raise RuntimeError(f"{path} errno={data.get('errno')} {data.get('msg', '')}")
    return data.get("data") or {}


def detail(pid) -> dict:
    """文章页 → {title, ctime, brief, author, content(纯文本), free}"""
    h = fetch(f"{BASE}/detail/{pid}", referer=BASE + "/")
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', h, re.S)
    if not m:
        return {}
    art = (json.loads(m.group(1)).get("props", {}).get("pageProps", {})
           .get("articleDetail") or {})
    if not art:
        return {}
    body = tp.to_text(art.get("content") or "")
    au = art.get("author")
    if isinstance(au, dict):
        au = au.get("name") or au.get("sname") or ""
    return {
        "title": (art.get("title") or "").strip(),
        "ctime": tp.ts_of(art.get("ctime")),
        "brief": (art.get("brief") or "").strip(),
        "author": (au or "").strip() if isinstance(au, str) else "",
        "content": body,
        "free": bool(art.get("isFree", True)),
    }


# ---------------------------------------------------------------- 三个入口

def list_roll(cutoff: int) -> list[dict]:
    """电报：正文已在列表里，一次 50 条（约 1.5~2 小时）。"""
    d = api("/v1/roll/get_roll_list", {"rn": ROLL_RN, "last_time": ""},
            referer=BASE + "/telegraph")
    out = []
    for it in d.get("roll_data") or []:
        rid = it.get("id")
        pub = tp.ts_of(it.get("ctime"))
        if not rid or not pub:
            continue
        body = tp.to_text(it.get("content") or "")
        brief = (it.get("brief") or "").strip() or body[:180]
        out.append({
            "cont_id": f"cls:t{rid}",
            "title": (it.get("title") or brief[:40] or "").strip(),
            "url": f"{BASE}/detail/{rid}",
            "pub_ts": pub,
            "author": "",
            "_body": body,
            "_summ": brief,
        })
    return out


def list_home(cutoff: int, delay: float) -> list[dict]:
    """首页：按页面出现顺序取 /detail/<id>，标题和时间从详情页拿。"""
    h = fetch(BASE + "/", referer=BASE + "/")
    ids, seen = [], set()
    for pid in re.findall(r'href="/detail/(\d+)"', h):
        if pid not in seen:
            seen.add(pid)
            ids.append(pid)
    out = []
    for n, pid in enumerate(ids, 1):
        art = detail(pid)
        time.sleep(delay)
        if not art.get("ctime") or art["ctime"] < cutoff:
            continue
        out.append({
            "cont_id": f"cls:a{pid}",
            "title": art["title"],
            "url": f"{BASE}/detail/{pid}",
            "pub_ts": art["ctime"],
            "author": art["author"],
            "_body": art["content"],
            "_summ": art["brief"][:180],
        })
        print(f"      首页 {n}/{len(ids)}  {len(art['content']):>5} 字  {art['title'][:24]}")
    return out


def list_depth(tid: str, cutoff: int) -> list[dict]:
    """频道：接口一次给一批（17~41 条），正文进详情页取。"""
    d = api(f"/v3/depth/home/assembled/{tid}", {},
            referer=f"{BASE}/depth?id={tid}")
    out = []
    for it in (d.get("depth_list") or []) + (d.get("top_article") or []):
        pid = it.get("id")
        pub = tp.ts_of(it.get("ctime"))
        if not pid or not pub or pub < cutoff:
            continue
        out.append({
            "cont_id": f"cls:a{pid}",
            "title": (it.get("title") or "").strip(),
            "url": f"{BASE}/detail/{pid}",
            "pub_ts": pub,
            "author": it.get("author") or it.get("source") or "",
            "_summ": (it.get("brief") or "").strip()[:180],
        })
    seen, uniq = set(), []
    for it in out:
        if it["cont_id"] in seen:
            continue
        seen.add(it["cont_id"])
        uniq.append(it)
    return uniq


# ---------------------------------------------------------------- 正文补抓

def fill_bodies(conn, items, delay: float) -> None:
    for n, it in enumerate(items, 1):
        row = conn.execute("SELECT body_len FROM items WHERE cont_id=?",
                           (it["cont_id"],)).fetchone()
        if not row or row[0]:
            continue
        text = it.get("_body")
        summ = it.get("_summ") or ""
        if text is None:                       # 频道条目：正文要单独取
            art = detail(it["cont_id"][5:])
            time.sleep(delay)
            text = art.get("content") or ""
            summ = summ or (art.get("brief") or "")[:180]
        conn.execute("UPDATE items SET body=?, body_len=?, summary=?, summary_len=?,"
                     " body_tries=body_tries+1 WHERE cont_id=?",
                     (text or None, len(text or ""), summ or None, len(summ),
                      it["cont_id"]))
        conn.commit()
        print(f"      正文 {n}/{len(items)}  {len(text or ''):>5} 字  {it['title'][:24]}")


# ---------------------------------------------------------------- 主流程

def main():
    ap = argparse.ArgumentParser(description="财联社抓取")
    ap.add_argument("--db", default=str(tp.DEFAULT_DB))
    ap.add_argument("--only", help="只跑指定源：roll / home / 频道名或 id")
    ap.add_argument("--hours", type=float, default=26)
    ap.add_argument("--delay", type=float, default=DELAY)
    ap.add_argument("--no-body", action="store_true")
    ap.add_argument("--no-roll", action="store_true")
    args = ap.parse_args()

    cutoff = int(time.time()) - int(args.hours * 3600)
    keys = [k.strip() for k in (args.only or "").split(",") if k.strip()]

    def want(*names):
        return not keys or any(k in keys for k in names)

    conn = tp.open_db(args.db)
    t0 = time.time()
    total = new = 0

    jobs = []
    if not args.no_roll and want("roll", "电报"):
        jobs.append(("cls/roll", "电报", lambda: list_roll(cutoff)))
    if want("home", "首页"):
        jobs.append(("cls/home", "首页要闻", lambda: list_home(cutoff, args.delay)))
    for tid, name in CHANNELS:
        if want(tid, name):
            jobs.append((f"cls/depth/{tid}", name, lambda t=tid: list_depth(t, cutoff)))

    for source, name, loader in jobs:
        try:
            items = loader()
            for it in items:
                it["source"] = source
                it["source_name"] = f"财联社·{name}"
            if not items:
                print(f"{name:<8}   0 条（时间窗内没有新内容）")
                continue
            got, n_new = tp.save_items(conn, items, want_body=False)
            total += got
            new += n_new
            span = (f"{datetime.fromtimestamp(max(x['pub_ts'] for x in items), CN):%m-%d %H:%M} → "
                    f"{datetime.fromtimestamp(min(x['pub_ts'] for x in items), CN):%m-%d %H:%M}")
            print(f"{name:<8} {got:>4} 条  新增 {n_new:>3}  {span}")
            if not args.no_body:
                fill_bodies(conn, items, args.delay)
        except Exception as exc:            # noqa: BLE001
            print(f"{name:<8} 失败：{str(exc)[:110]}")
        time.sleep(args.delay)

    # 只保留每个入口最近一批，清掉掉出窗口的旧稿
    conn.execute("DELETE FROM orders WHERE source LIKE 'cls/%' AND ts <"
                 " (SELECT MAX(o2.ts) FROM orders o2 WHERE o2.source=orders.source)")
    stale = conn.execute("DELETE FROM items WHERE cont_id LIKE 'cls:%'"
                         " AND cont_id NOT IN (SELECT cont_id FROM orders)").rowcount
    conn.commit()
    n = conn.execute("SELECT COUNT(*) FROM items WHERE cont_id LIKE 'cls:%'").fetchone()[0]
    solid = conn.execute("SELECT COUNT(*) FROM items WHERE cont_id LIKE 'cls:%'"
                         " AND body_len>0").fetchone()[0]
    conn.close()
    print(f"\n本轮耗时 {time.time() - t0:.1f}s；抓回 {total} 条，新增 {new} 条；"
          f"清掉旧稿 {stale} 条；库内财联社 {n} 条（有正文 {solid} 条）")


if __name__ == "__main__":
    sys.exit(main())