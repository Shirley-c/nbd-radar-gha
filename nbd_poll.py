#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日经济新闻抓取器。

每经没有公开 JSON 列表接口，栏目页是服务端渲染的 HTML：
    https://www.nbd.com.cn/columns/{id}/
文章链接形如 /articles/2026-12-09/4673600.html，日期就写在 URL 里，
所以时间不用猜，直接取 URL 里的日期 + 列表里紧跟的时刻。

产物写进同一个 thepaper.db，source 记成 nbd/{id}，工作台按这个前缀归位。
"""

from __future__ import annotations

import argparse
import gzip
import html as htmllib
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import thepaper_poll as tp

CN = timezone(timedelta(hours=8))
BASE = "https://www.nbd.com.cn"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

# (栏目 id, 名称, 间隔小时, 最少保留条数)
# 只接实测还在更新的五个栏目。其余栏目要么停更（1161/118/2126/2380/587/103），
# 要么页面本身没有文章列表（20/21/22），要么条数太少（每经热评、商讯推荐），已去掉。
COLUMNS = [
    (1, "要闻（首页）", 2, 0),   # 首页信息流
    (2, "头条", 2, 0),
    (3, "要闻", 2, 0),           # 独立要闻栏目，日更好几十条
    (332, "重磅原创", 3, 0),
    (375, "每经 AI 快讯", 1, 0),  # 更新最快，适合整点刷
]

DELAY = 1.2
ART_RE = re.compile(r'/articles/(\d{4})-(\d{2})-(\d{2})/(\d+)\.html')
TIME_RE = re.compile(r'(\d{2}):(\d{2}):(\d{2})')
TAG_RE = re.compile(r"<[^>]+>")


def fetch(url: str, timeout: int = 25, retries: int = 2) -> str:
    last = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Accept-Encoding": "gzip",
                "Referer": BASE + "/",
            })
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return raw.decode("utf-8", "ignore")
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code in (403, 429):
                time.sleep(3 + i * 4)      # 被拦就退避，别硬撞
            else:
                time.sleep(1)
        except Exception as exc:            # noqa: BLE001
            last = exc
            time.sleep(1.5)
    raise RuntimeError(f"取页失败：{str(last)[:120]}")


def clean(s: str) -> str:
    s = TAG_RE.sub("", s)
    s = htmllib.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


# ---------------------------------------------------------------- 正文

BODY_OPEN_RE = re.compile(r'<div[^>]*class="g-articl-text"[^>]*>')


def _div_block(html: str, start: int) -> str:
    """从 <div class="g-articl-text"> 的开头位置起，按 div 配对切出整块。"""
    depth, i = 0, start
    for m in re.finditer(r"<div\b|</div>", html[start:]):
        depth += 1 if m.group(0) == "<div" else -1
        if depth == 0:
            i = start + m.end()
            break
    return html[start:i]


def parse_body(html: str) -> tuple[str, str]:
    """返回 (正文, 首段摘要)。正文容器是 div.g-articl-text，逐段取 <p>。"""
    m = BODY_OPEN_RE.search(html)
    if not m:
        return "", ""
    block = _div_block(html, m.start())
    block = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", block, flags=re.S)
    paras = []
    for p in re.split(r"</p>|<br\s*/?>", block):
        t = clean(p)
        if t and len(t) > 1:
            paras.append(t)
    text = "\n".join(paras)
    # 摘要跳过署名行（"每经记者｜… 每经编辑｜…"），取第一段真正的内容
    summ = ""
    for p in paras:
        if len(p) >= 30 and not re.match(r"^每经(记者|编辑)", p):
            summ = p
            break
    if not summ and paras:
        summ = paras[0]
    return text, summ[:180]


def save_body(conn, cont_id: str, url: str, delay: float = 0.8) -> int:
    """抓一篇正文并立刻写库，返回正文字数（失败返回 0）。"""
    try:
        text, summ = parse_body(fetch(url))
    except Exception:                       # noqa: BLE001
        return 0
    conn.execute(
        "UPDATE items SET body=?, body_len=?, summary=?, summary_len=?, body_tries=body_tries+1"
        " WHERE cont_id=?", (text or None, len(text), summ or None, len(summ), cont_id))
    conn.commit()
    time.sleep(delay)
    return len(text)


LIST_CLASSES = ("u-news-list|live-list|news-list|hong-list|normal-list"
                "|u-special-img-list|m-columnnews-list")
FULL_TS_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})\s+(\d{2}):(\d{2})(?::(\d{2}))?")

# 1 号（首页）整页混着焦点图、每经热榜、微观天下等板块，只有 news-list 才是那条主信息流，
# 其它板块没有时刻，混进来会造出一堆"12:00"的假时间。
ONLY_CLASS = {1: "news-list"}

# 首页顶部那排分类 tab，全部走 <ul class="m-columnnews-list">：
# 子域名站的 /columns/{id}/ 与 www 的路径镜像页（/dawanqu/ 之类），正文列表容器都是它。
# 直接取 u-news-list 会撞上全站共享的侧栏块（同一批"四川"稿、时间被抹成 12:00）。
# 其余频道内容太薄（每天个位数）或已停更，用户只留「公司」「基金」两个。
SITES = [
    ("nbd/area/company", "公司", "https://industry.nbd.com.cn/columns/338/"),
    ("nbd/area/fund", "基金", "https://money.nbd.com.cn/columns/347/"),
]


def parse_column(html: str, source: str):
    """路径镜像页里的频道列表：标题在 a.f-title，时间在 p.f-source 的 span 里。"""
    out, seen = [], set()
    m = re.search(r'<ul[^>]*class="m-columnnews-list"[^>]*>(.*?)</ul>', html, re.S)
    if not m:
        return out
    for chunk in re.split(r"<li\b", m.group(1)):
        art = ART_RE.search(chunk)
        if not art:
            continue
        y, mo, d, aid = art.groups()
        if aid in seen:
            continue
        t = re.search(r'<a\b[^>]*class="f-title"[^>]*>(.*?)</a>', chunk, re.S)
        if not t:
            continue
        title = clean(t.group(1))
        if len(title) < 4:
            continue
        fm = FULL_TS_RE.search(chunk)
        if fm:
            dt = datetime(int(fm.group(1)), int(fm.group(2)), int(fm.group(3)),
                          int(fm.group(4)), int(fm.group(5)), int(fm.group(6) or 0), tzinfo=CN)
        else:
            dt = datetime(int(y), int(mo), int(d), 12, 0, 0, tzinfo=CN)
        seen.add(aid)
        out.append({
            "cont_id": f"nbd:{aid}", "title": title,
            "url": f"{BASE}/articles/{y}-{mo}-{d}/{aid}.html",
            "pub_ts": int(dt.timestamp()), "author": "",
            "source": source, "source_name": "",
        })
    return out


def parse(html: str, cid: int):
    """只在正文列表容器里取，避开页脚那个隐藏的「最新资讯」块（全站同一份，是 SEO 填充）。"""
    out, seen = [], set()
    pattern = r'<ul[^>]*class="(?:%s)"[^>]*>(.*?)</ul>' % ONLY_CLASS.get(cid, LIST_CLASSES)
    blocks = re.findall(pattern, html, re.S)
    for block in blocks:
        for chunk in re.split(r"<li\b", block):
            m = ART_RE.search(chunk)
            if not m:
                continue
            y, mo, d, aid = m.groups()
            if aid in seen:
                continue

            # 标题：优先 <a title="">（首页/图片版式），其次 h1（快讯），最后取有文字的 <a>
            title = ""
            tattr = re.search(r'<a\b[^>]*\btitle="([^"]{6,})"', chunk)
            if tattr:
                title = clean(tattr.group(1))
            if not title:
                h1 = re.search(r"<h1[^>]*>(.*?)</h1>", chunk, re.S)
                if h1:
                    title = clean(h1.group(1))
            if not title:
                for a in re.finditer(r"<a\b[^>]*>(.*?)</a>", chunk, re.S):
                    txt = clean(a.group(1))
                    if len(txt) >= 6:
                        title = txt
                        break
            if not title:
                continue

            # 时间：优先完整 "YYYY-MM-DD HH:MM:SS"（首页版式），否则列表里的 HH:MM:SS
            dt = None
            fm = FULL_TS_RE.search(chunk)
            if fm:
                dt = datetime(int(fm.group(1)), int(fm.group(2)), int(fm.group(3)),
                              int(fm.group(4)), int(fm.group(5)),
                              int(fm.group(6) or 0), tzinfo=CN)
            else:
                hm = None
                tm = TIME_RE.search(chunk)
                if tm:
                    hm = (int(tm.group(1)), int(tm.group(2)), int(tm.group(3)))
                dt = datetime(int(y), int(mo), int(d),
                              hm[0] if hm else 12, hm[1] if hm else 0,
                              hm[2] if hm else 0, tzinfo=CN)

            seen.add(aid)
            out.append({
                "cont_id": f"nbd:{aid}",
                "title": title,
                "url": f"{BASE}/articles/{y}-{mo}-{d}/{aid}.html",
                "pub_ts": int(dt.timestamp()),
                "author": "",
                "source": f"nbd/{cid}",
                "source_name": "",
            })
    return out


def fill_bodies(conn, items, delay: float = 0.8) -> tuple[int, int]:
    """列表入库后顺着列表往下走，一条一条补正文；已经有正文的跳过。"""
    todo = []
    for it in items:
        row = conn.execute("SELECT body_len FROM items WHERE cont_id=?",
                           (it["cont_id"],)).fetchone()
        if row and not row[0]:
            todo.append(it)
    ok = 0
    for n, it in enumerate(todo, 1):
        n_char = save_body(conn, it["cont_id"], it["url"], delay)
        if n_char:
            ok += 1
        print(f"      正文 {n:>3}/{len(todo)}  待补 {len(todo) - n:>3}  "
              f"{n_char:>5} 字  {it['title'][:26]}")
    return ok, len(todo)


def main():
    ap = argparse.ArgumentParser(description="每日经济新闻抓取")
    ap.add_argument("--db", default=str(tp.DEFAULT_DB))
    ap.add_argument("--only", help="只跑指定栏目，逗号分隔（匹配名称或 id）")
    ap.add_argument("--hours", type=float, default=26, help="只存这个时间窗内的稿，默认 26 小时")
    ap.add_argument("--no-body", action="store_true", help="只抓列表，不抓正文")
    ap.add_argument("--body-delay", type=float, default=0.8, help="正文请求间隔秒数")
    ap.add_argument("--delay", type=float, default=DELAY)
    ap.add_argument("--dry", action="store_true", help="只打印，不入库")
    args = ap.parse_args()

    cutoff = int(time.time()) - int(args.hours * 3600)
    args.keys = [k.strip() for k in args.only.split(",") if k.strip()] if args.only else []
    picked = COLUMNS
    if args.keys:
        picked = [c for c in COLUMNS if str(c[0]) in args.keys or any(k in c[1] for k in args.keys)]
        if not picked and not any(True for s in SITES if any(k in s[0] or k in s[1] for k in args.keys)):
            print("没有匹配的栏目")
            return

    conn = tp.open_db(args.db)
    total_new = total_got = 0
    t0 = time.time()
    rows = []

    for cid, name, _gap, keep in picked:
        url = f"{BASE}/columns/{cid}/"
        try:
            html = fetch(url)
            allitems = parse(html, cid)
            items = [it for it in allitems if it["pub_ts"] >= cutoff]
            if keep and len(items) < keep:      # 冷栏目：不足就按时间补最新几篇
                newest = sorted(allitems, key=lambda x: x["pub_ts"], reverse=True)[:keep]
                ids = {it["cont_id"] for it in newest}
                items = [it for it in allitems
                         if it["pub_ts"] >= cutoff or it["cont_id"] in ids]
            for it in items:
                it["source_name"] = f"每经·{name}"
            if args.dry:
                rows.append((name, len(items), items[:3]))
                print(f"{name:<12} {len(items):>3} 条")
                for it in items[:3]:
                    print("     ", time.strftime("%m-%d %H:%M", time.localtime(it["pub_ts"])), it["title"][:40])
            else:
                got, new = tp.save_items(conn, items, want_body=False)
                total_got += got
                total_new += new
                span = ""
                if items:
                    ts = [i["pub_ts"] for i in items]
                    span = (f"{datetime.fromtimestamp(min(ts), CN):%m-%d %H:%M} → "
                            f"{datetime.fromtimestamp(max(ts), CN):%m-%d %H:%M}")
                print(f"{name:<12} {got:>4} 条  新增 {new:>3}  {span}")
                if not args.no_body:
                    fill_bodies(conn, items, args.body_delay)
        except Exception as exc:            # noqa: BLE001
            print(f"{name:<12} 失败：{str(exc)[:100]}")
        time.sleep(args.delay)

    # 首页那排分类 tab（宏观 / 公司 / 大湾区 …）
    sites = SITES
    if args.only:
        sites = [s for s in SITES if any(k in s[0] or k in s[1] for k in args.keys)]
    for source, name, url in sites:
        try:
            html = fetch(url)
            items = parse_column(html, source)   # 整版 23 条原样收下，不做时间窗过滤
            for it in items:
                it["source_name"] = f"每经·{name}"
            if args.dry:
                print(f"{name:<12} {len(items):>3} 条（tab）")
                for it in items[:2]:
                    print("     ", time.strftime("%m-%d %H:%M", time.localtime(it["pub_ts"])),
                          it["title"][:40])
            else:
                got, new = tp.save_items(conn, items, want_body=False)
                total_got += got
                total_new += new
                span = ""
                if items:
                    ts = [i["pub_ts"] for i in items]
                    span = (f"{datetime.fromtimestamp(min(ts), CN):%m-%d %H:%M} → "
                            f"{datetime.fromtimestamp(max(ts), CN):%m-%d %H:%M}")
                print(f"{name:<12} {got:>4} 条  新增 {new:>3}  {span}（tab）")
                if not args.no_body:
                    fill_bodies(conn, items, args.body_delay)
        except Exception as exc:            # noqa: BLE001
            print(f"{name:<12} 失败：{str(exc)[:100]}")
        time.sleep(max(args.delay, 2.0))    # 子站比主站敏感，慢一点

    if not args.dry:
        # 只保留每个栏目最近一次抓到的这一批：轮换出列表的老稿顺手清掉，
        # 否则工作台左栏计数会把两轮结果加在一起，和右侧列表对不上。
        conn.execute("DELETE FROM orders WHERE source LIKE 'nbd/%' AND ts <"
                     " (SELECT MAX(o2.ts) FROM orders o2 WHERE o2.source=orders.source)")
        stale = conn.execute("DELETE FROM items WHERE cont_id LIKE 'nbd:%'"
                             " AND cont_id NOT IN (SELECT cont_id FROM orders)").rowcount
        conn.commit()
        n = conn.execute("SELECT COUNT(*) FROM items WHERE cont_id LIKE 'nbd:%'").fetchone()[0]
        conn.close()
        print(f"\n本轮 {len(picked)} 个栏目，耗时 {time.time() - t0:.1f}s；"
              f"抓回 {total_got} 条，新增 {total_new} 条；清掉出榜旧稿 {stale} 条；"
              f"库内每经总计 {n} 条")


if __name__ == "__main__":
    sys.exit(main())