#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""界面新闻抓取器（jiemian.com）。

界面是全站服务端渲染，列表和正文都能直接拿 HTML，不需要登录、不需要签名。

列表：https://www.jiemian.com/lists/{cid}.html
  每张卡是 <li class="card-list">，里面有
    /article/{id}.html        文章 id
    h3.card-list__title       标题
    .card-list__summary p     导语
    .news-footer__author      作者
    .news-footer__date        「今天 10:49」「12/14 17:50」「昨天 16:44」
    .news-footer__read-num    阅读数（2.5w）

翻页（JSONP，已实现但默认只取首屏，够一天用）：
  https://a.jiemian.com/index.php?m=newLists&a=loadMore
      &cid={cid}&tid={页面里的 data-tid}&page={n}&tpl=full-card&repeat=&list_type=

正文：https://www.jiemian.com/article/{id}.html → div.article-content，实测 6000+ 字完整。
发布时间：列表里就有；列表缺的话再从正文页抓 20xx/xx/xx xx:xx。

cont_id = jm:<文章 id>。
"""

from __future__ import annotations

import argparse
import gzip
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import thepaper_poll as tp

CN = timezone(timedelta(hours=8))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# (source, 名称, cid)
# 没接的三个：
#   首页（cid=21）——编辑手工拼的模块（轮播/大图/分栏），没有统一列表结构，内容全是下面频道的重复。
#   独家（cid=113）——实测最新一篇停在 2026-01-27，已经停更 11 个月。
#   界面时评（cid=22）——最新 12-09，一周一两篇，26 小时窗口里常年 0 条。
CHANNELS = [
    ("jm/4",   "界面·快报",     "4"),
    ("jm/2",   "界面·商业",     "2"),
    ("jm/65",  "界面·科技",     "65"),
    ("jm/9",   "界面·金融",     "9"),
    ("jm/20",  "界面·宏观要闻", "20"),
    ("jm/71",  "界面·中国",     "71"),
]


def fetch(url: str, referer: str = "https://www.jiemian.com/",
          timeout: int = 25, retries: int = 2) -> str:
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
            time.sleep(1.0 + i * 2)
    raise RuntimeError(f"取页失败 {url}：{str(last)[:100]}")


def clean(s: str) -> str:
    s = re.sub(r"<[^>]+>", "", s or "")
    s = s.replace("&amp;", "&").replace("&nbsp;", " ").replace("&quot;", '"')
    return re.sub(r"\s+", " ", s).strip()


def parse_date(txt: str) -> int:
    """「今天 10:49」「昨天 16:44」「12/14 17:50」→ 时间戳。"""
    now = datetime.now(CN)
    t = clean(txt)
    m = re.search(r"(今天|昨天|前天)?\s*(\d{1,2})/(\d{1,2})\s+(\d{1,2}):(\d{2})", t)
    if m:
        mo, d, hh, mi = int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5))
        try:
            dt = datetime(now.year, mo, d, hh, mi, tzinfo=CN)
        except ValueError:
            return int(now.timestamp())
        if dt > now + timedelta(days=1):
            dt = dt.replace(year=now.year - 1)
        return int(dt.timestamp())
    m = re.search(r"(今天|昨天|前天)\s+(\d{1,2}):(\d{2})", t)
    if m:
        back = {"今天": 0, "昨天": 1, "前天": 2}[m.group(1)]
        base = (now - timedelta(days=back)).replace(
            hour=int(m.group(2)), minute=int(m.group(3)), second=0, microsecond=0)
        return int(base.timestamp())
    m = re.search(r"(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2})", t)
    if m:
        try:
            dt = datetime(now.year, int(m.group(1)), int(m.group(2)),
                          int(m.group(3)), int(m.group(4)), tzinfo=CN)
        except ValueError:
            return int(now.timestamp())
        if dt > now + timedelta(days=1):
            dt = dt.replace(year=now.year - 1)
        return int(dt.timestamp())
    return int(now.timestamp())


def read_num(s: str) -> int:
    t = clean(s).lower()
    m = re.search(r"([\d.]+)\s*w", t)
    if m:
        return int(float(m.group(1)) * 10000)
    m = re.search(r"(\d+)", t)
    return int(m.group(1)) if m else 0


def parse_flash(html: str) -> list[dict]:
    """快报（cid=4）：data-time 是秒级时间戳，data-id 就是文章 id。"""
    out = []
    for chunk in html.split("columns-right-center__newsflash-item ")[1:]:
        chunk = chunk.split("</li>")[0]
        im = re.search(r'data-id="(\d+)"', chunk) or re.search(r'/article/(\d+)\.html', chunk)
        if not im:
            continue
        aid = im.group(1)
        tm = re.search(r'class="logStore">([\s\S]*?)</a>', chunk)
        title = clean(tm.group(1)) if tm else ""
        if not title:
            cm = re.search(r'<h4><a[^>]*>([\s\S]*?)</a>', chunk)
            title = clean(cm.group(1)) if cm else ""
        if not title:
            continue
        sm = re.search(r'newsflash-content__summary">([\s\S]*?)</div>', chunk)
        summary = clean(sm.group(1)) if sm else ""
        ts = re.search(r'data-time="(\d{9,11})"', chunk)
        out.append({
            "cont_id": "jm:" + aid,
            "title": title,
            "url": f"https://www.jiemian.com/article/{aid}.html",
            "pub_ts": int(ts.group(1)) if ts else int(time.time()),
            "author": "界面快报",
            "_summ": summary,
            "_hot": 0,
        })
    seen, uniq = set(), []
    for it in out:
        if it["cont_id"] in seen:
            continue
        seen.add(it["cont_id"])
        uniq.append(it)
    return uniq


def parse_list(html: str) -> list[dict]:
    # 快报（cid=4）是另一套模板，先分流
    if "columns-right-center__newsflash-item" in html:
        return parse_flash(html)
    out = []
    for chunk in html.split('<li class="card-list">')[1:]:
        chunk = chunk.split("</li>")[0]
        m = re.search(r'/article/(\d+)\.html', chunk)
        if not m:
            continue
        aid = m.group(1)
        tm = re.search(r'class="card-list__title"[^>]*>(.*?)</h3>', chunk, re.S)
        title = clean(tm.group(1)) if tm else ""
        if not title:
            continue
        sm = re.search(r'class="card-list__summary"[^>]*>([\s\S]*?)</div>', chunk)
        summary = clean(sm.group(1)) if sm else ""
        am = re.search(r'news-footer__author"[^>]*>([\s\S]*?)</span>', chunk)
        author = clean(am.group(1)) if am else ""
        dm = re.search(r'news-footer__date"[^>]*>([^<]*)<', chunk)
        rt = re.search(r'news-footer__read-num"[^>]*>([\s\S]*?)</span>', chunk)
        out.append({
            "cont_id": "jm:" + aid,
            "title": title,
            "url": f"https://www.jiemian.com/article/{aid}.html",
            "pub_ts": parse_date(dm.group(1) if dm else ""),
            "author": author or "界面新闻",
            "_summ": summary,
            "_hot": read_num(rt.group(1)) if rt else 0,
        })
    # 同一篇文章在页面上可能出现两次（大图位 + 列表位），按 id 去重保序
    seen, uniq = set(), []
    for it in out:
        if it["cont_id"] in seen:
            continue
        seen.add(it["cont_id"])
        uniq.append(it)
    return uniq


def body_of(html: str) -> str:
    m = re.search(r'<div class="article-content">([\s\S]*?)</div>\s*<!--', html)
    if not m:
        m = re.search(r'<div class="article-content">([\s\S]*?)</div>\s*<div class="article-footer', html)
    if not m:
        m = re.search(r'<div class="article-content">([\s\S]{200,30000}?)</div>', html)
    if not m:
        return ""
    raw = re.sub(r"<script[\s\S]*?</script>", "", m.group(1))
    raw = re.sub(r"<(p|br|div|h\d|li)[^>]*>", "\n", raw)
    raw = clean_lines(raw)
    return raw


def clean_lines(s: str) -> str:
    s = re.sub(r"<[^>]+>", "", s)
    s = s.replace("&amp;", "&").replace("&nbsp;", " ").replace("&quot;", '"')
    s = s.replace("&ldquo;", "“").replace("&rdquo;", "”").replace("&mdash;", "—")
    lines = [re.sub(r"[ \t]+", " ", x).strip() for x in s.split("\n")]
    out = []
    for x in lines:
        if not x:
            continue
        if x in ("本文为转载内容，授权事宜请联系原著作权人。", "点赞", "收藏"):
            continue
        out.append(x)
    return "\n".join(out).strip()


def main():
    ap = argparse.ArgumentParser(description="界面新闻抓取器")
    ap.add_argument("--db", default=str(tp.DEFAULT_DB))
    ap.add_argument("--hours", type=float, default=26)
    ap.add_argument("--body-budget", type=int, default=45,
                    help="每个入口这一轮最多补多少篇正文")
    ap.add_argument("--workers", type=int, default=5)
    ap.add_argument("--only", default="")
    args = ap.parse_args()

    cutoff = int(time.time()) - int(args.hours * 3600)
    conn = tp.open_db(args.db)
    t0 = time.time()
    total_new = 0

    for source, name, cid in CHANNELS:
        if args.only and args.only != source:
            continue
        try:
            html = fetch(f"https://www.jiemian.com/lists/{cid}.html")
            raw = parse_list(html)
        except Exception as exc:            # noqa: BLE001
            print(f"{source:<8} 失败：{str(exc)[:90]}")
            continue
        items = [x for x in raw if x["pub_ts"] >= cutoff]
        for it in items:
            it["source"] = source
            it["source_name"] = name
        if not items:
            print(f"{source:<8} 空（首屏 {len(raw)} 条都掉出时间窗）")
            continue

        got, n_new = tp.save_items(conn, items, want_body=False)
        for it in items:
            summ = it.get("_summ") or ""
            conn.execute(
                "UPDATE items SET summary=CASE WHEN ?<>'' THEN ? ELSE summary END,"
                " summary_len=CASE WHEN ?<>'' THEN ? ELSE summary_len END,"
                " hot_num=?, peak_hot=MAX(COALESCE(peak_hot,0),?) WHERE cont_id=?",
                (summ, summ, summ, len(summ), it.get("_hot", 0),
                 it.get("_hot", 0), it["cont_id"]))
        conn.commit()

        # 补正文：只补还没正文的，按时间从新到旧
        need = conn.execute(
            "SELECT cont_id,url FROM items WHERE cont_id IN (%s)"
            " AND COALESCE(body_len,0)=0 ORDER BY pub_ts DESC LIMIT ?"
            % ",".join("?" * len(items)),
            [it["cont_id"] for it in items] + [args.body_budget]).fetchall()

        def work(row):
            try:
                b = body_of(fetch(row[1]))
            except Exception:               # noqa: BLE001
                return None
            return (b, row[0]) if len(b) >= 80 else None

        done = 0
        if need:
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                for res in pool.map(work, need):
                    if not res:
                        continue
                    b, cid_ = res
                    conn.execute("UPDATE items SET body=?, body_len=? WHERE cont_id=?",
                                 (b, len(b), cid_))
                    done += 1
            conn.commit()
            time.sleep(0.4)

        conn.execute("DELETE FROM orders WHERE source=? AND ts <"
                     " (SELECT MAX(ts) FROM orders WHERE source=?)", (source, source))
        conn.commit()
        total_new += n_new
        ts = [x["pub_ts"] for x in items]
        nfull = conn.execute(
            "SELECT COUNT(*) FROM items WHERE cont_id IN (%s) AND COALESCE(body_len,0)>0"
            % ",".join("?" * len(items)), [it["cont_id"] for it in items]).fetchone()[0]
        print(f"{source:<8} {len(items):>3} 条  新增 {n_new:>3}  本轮补正文 {done:>2}  有正文 {nfull:>3}  "
              f"{datetime.fromtimestamp(min(ts), CN):%m-%d %H:%M} → "
              f"{datetime.fromtimestamp(max(ts), CN):%m-%d %H:%M}  "
              f"首条 {items[0]['title'][:22]}")

    # 已经下线的入口（比如独家/时评）连订单一起清掉
    keep = [s for s, _, _ in CHANNELS]
    conn.execute("DELETE FROM orders WHERE source LIKE 'jm/%%' AND source NOT IN (%s)"
                 % ",".join("?" * len(keep)), keep)
    stale = conn.execute("DELETE FROM items WHERE cont_id LIKE 'jm:%'"
                         " AND cont_id NOT IN (SELECT cont_id FROM orders)").rowcount
    conn.commit()

    n = conn.execute("SELECT COUNT(*) FROM items WHERE cont_id LIKE 'jm:%'").fetchone()[0]
    per = conn.execute("SELECT source, COUNT(*) FROM orders WHERE source LIKE 'jm/%'"
                       " GROUP BY source ORDER BY source").fetchall()
    nb = conn.execute("SELECT COUNT(*) FROM items WHERE cont_id LIKE 'jm:%'"
                      " AND COALESCE(body_len,0)>0").fetchone()[0]
    conn.close()
    print("\n各入口入库：" + "  ".join(f"{s.split('/')[-1]}={c}" for s, c in per))
    print(f"本轮 {time.time() - t0:.1f}s；新增 {total_new}；库内界面 {n} 条（{nb} 条有正文）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
