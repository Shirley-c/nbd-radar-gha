#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""经济观察网抓取器（eeo.com.cn）。

站点是传统静态 HTML，列表和正文都能直接拿，不用登录、不用签名、没有付费墙。
文章地址固定是 https://www.eeo.com.cn/YYYY/MMDD/{id}.shtml，列表页从 URL 就能读出日期。

列表（每页约 12~40 条，没有翻页接口，是滚动窗口）：
  首页      https://www.eeo.com.cn/
  快讯      https://www.eeo.com.cn/jg/kuaixun/  + 时政/公司/A股/港股/美股/基金/商品
  科技+     https://www.eeo.com.cn/jg/keji/
  金融      https://www.eeo.com.cn/jg/jinrong/  + 证券/银行/保险
  产业      https://www.eeo.com.cn/jg/chanye/ + 汽车/能源/交通/TMT/城市/大医/教育/消费/农业/文旅
  观察家    https://www.eeo.com.cn/jg/guanchajia/
  ESG       https://www.eeo.com.cn/jg/esg/

列表条目结构：
  <li><div class="article_img"><a href="URL"><img …></a></div>
      <div class="article_text"><h5><a href="URL">标题</a></h5><p>导语</p>
      <div class="tag">…</div></div></li>
  首页轮播是 <a href=URL><div class="focus_text"><h5>标题</h5></div></a> 另一套，统一按锚点扫。

正文：div.xx_boxsing，按 div 深度配对截取，实测深度稿 4000+ 字完整；快讯 200 字左右（本身就是短讯）。
精确发布时间：列表只有日期（来自 URL），正文页里有「2026-12-15 15:17」，抓到正文时顺手覆盖。

cont_id = eeo:<文章 id>。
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
BASE = "https://www.eeo.com.cn"

# (source, 名称, 路径)
# 砍掉的入口：智家（最新 12-11 停更）、文体（12-01 后半月没稿）、低空/时尚（一天 1~2 篇）、
# 推荐栏目整组（现代广告是软文位、论坛活动是空栏目、政策解读/心理观察/文化艺术不日更）、
# 推荐-经济观察报（只是报纸版面索引，稿子和频道重复）。
CHANNELS = [
    ("eeo/home",              "首页信息流",   "/"),
    ("eeo/kuaixun",           "快讯",         "/jg/kuaixun/"),
    ("eeo/kx/shizheng",       "快讯·时政",    "/jg/kuaixun/shizheng/"),
    ("eeo/kx/gongsi",         "快讯·公司",    "/jg/kuaixun/gongsi/"),
    ("eeo/kx/agu",            "快讯·A股",     "/jg/kuaixun/agu/"),
    ("eeo/kx/ganggu",         "快讯·港股",    "/jg/kuaixun/ganggu/"),
    ("eeo/kx/meigu",          "快讯·美股",    "/jg/kuaixun/meigu/"),
    ("eeo/kx/jijin",          "快讯·基金",    "/jg/kuaixun/jijin/"),
    ("eeo/kx/shangpin",       "快讯·商品",    "/jg/kuaixun/shangpin/"),
    ("eeo/keji",              "科技+",        "/jg/keji/"),
    ("eeo/jinrong",           "金融",         "/jg/jinrong/"),
    ("eeo/jr/zhengquan",      "金融·证券",    "/jg/jinrong/zhengquan/"),
    ("eeo/jr/yinxing",        "金融·银行",    "/jg/jinrong/yinxing/"),
    ("eeo/jr/baoxian",        "金融·保险",    "/jg/jinrong/baoxian/"),
    ("eeo/chanye",            "产业",         "/jg/chanye/"),
    ("eeo/cy/qiche",          "产业·汽车",    "/jg/chanye/qiche/"),
    ("eeo/cy/nengyuan",       "产业·能源",    "/jg/chanye/nengyuan/"),
    ("eeo/cy/jiaotong",       "产业·交通",    "/jg/chanye/jiaotong/"),
    ("eeo/cy/tmt",            "产业·TMT",     "/jg/chanye/tmt/"),
    ("eeo/cy/chengshi",       "产业·城市",    "/jg/chanye/chengshi/"),
    ("eeo/cy/dayi",           "产业·大医",    "/jg/chanye/dayi/"),
    ("eeo/cy/jiaoyu",         "产业·教育",    "/jg/chanye/jiaoyu/"),
    ("eeo/cy/xiaofei",        "产业·消费",    "/jg/chanye/xiaofei/"),
    ("eeo/cy/nongye",         "产业·农业",    "/jg/chanye/nongye/"),
    ("eeo/cy/wenlv",          "产业·文旅",    "/jg/chanye/wenlv/"),
    ("eeo/guanchajia",        "观察家",       "/jg/guanchajia/"),
    ("eeo/esg",               "ESG",          "/jg/esg/"),
]

ART_RE = re.compile(
    r'<a[^>]+href="(?:https?:)?//www\.eeo\.com\.cn/(\d{4})/(\d{4})/(\d+)\.s?html"[^>]*>(.*?)</a>',
    re.S)
P_RE = re.compile(r"<p[^>]*>(.*?)</p>", re.S)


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
            time.sleep(0.8 + i * 1.5)
    raise RuntimeError(f"取页失败 {url}：{str(last)[:100]}")


def clean(s: str) -> str:
    s = re.sub(r"<[^>]+>", "", s or "")
    s = (s.replace("&amp;", "&").replace("&nbsp;", " ").replace("&quot;", '"')
         .replace("&ldquo;", "“").replace("&rdquo;", "”").replace("&mdash;", "—")
         .replace("&hellip;", "…").replace("&#39;", "'"))
    return re.sub(r"\s+", " ", s).strip()


def title_of(inner: str, html: str, end: int) -> str:
    """锚点里没字（图片/卡片锚点）时，往后找 h5 里的标题。"""
    t = clean(inner)
    if len(t) >= 6:
        return t
    m = re.search(r"<h5[^>]*>(.*?)</h5>", html[end:end + 600], re.S)
    if m:
        t = clean(m.group(1))
    if len(t) < 4:
        m2 = re.search(r'alt="([^"]{6,80})"', html[max(0, end - 600):end])
        t = clean(m2.group(1)) if m2 else ""
    return t


def parse_list(html: str) -> list[dict]:
    """把一页按锚点顺序扫成条目，同时抓导语；同 id 只留第一次。

    两种卡片形态：
      列表位  <li><div class="article_img"><a href=URL><img></a></div>
              <div class="article_text"><h5><a href=URL>标题</a></h5><p>导语</p>…
      轮播位  <a href=URL><div class="focus_img">…</div>
              <div class="focus_text"><h5>标题</h5><p>导语</p></div></a>
    所以先看锚点内部有没有 h5/导语，没有就往后找到 <li 边界为止。
    """
    out, seen = [], set()
    for m in ART_RE.finditer(html):
        aid = m.group(3)
        if aid in seen:
            continue
        inner, en = m.group(4), m.end()
        hm = re.search(r"<h5[^>]*>(.*?)</h5>", inner, re.S)
        title = clean(hm.group(1)) if hm else clean(inner)   # 快讯标题直接在锚点里
        summary = ""
        pm = P_RE.search(inner)
        if pm:
            summary = clean(pm.group(1))
        if not title or not summary:
            cut = html.find("<li", en)
            if cut < 0 or cut > en + 1600:
                cut = en + 1600
            window = html[en:cut]
            if not title:
                title = title_of("", html, en)
            if not summary:
                pm = P_RE.search(window)
                summary = clean(pm.group(1)) if pm else ""
        if not title:
            continue
        if summary.startswith("http") or len(summary) < 8:
            summary = ""
        y, md = m.group(1), m.group(2)
        try:
            dt = datetime(int(y), int(md[:2]), int(md[2:]), 0, 0, tzinfo=CN)
        except ValueError:
            continue
        # 快讯页是「<ul data-date="2026-12-16"><li><span>14:38</span><h4><a …>」，
        # 顺手把分钟也取到，不必等正文页
        before = html[max(0, m.start() - 600):m.start()]
        hm2 = re.search(r"<span>(\d{1,2}):(\d{2})</span>\s*<h4", before) \
            or re.search(r"<span[^>]*>(\d{1,2}):(\d{2})</span>", before[-160:])
        dm2 = re.search(r'data-date="(\d{4})-(\d{2})-(\d{2})"',
                        html[max(0, m.start() - 4000):m.start()])
        if hm2:
            try:
                base = datetime(int(dm2.group(1)), int(dm2.group(2)), int(dm2.group(3)),
                                tzinfo=CN) if dm2 else dt
                dt = base.replace(hour=int(hm2.group(1)), minute=int(hm2.group(2)))
            except ValueError:
                pass
        seen.add(aid)
        out.append({
            "cont_id": "eeo:" + aid,
            "title": title,
            "url": f"{BASE}/{y}/{md}/{aid}.shtml",
            "pub_ts": int(dt.timestamp()),
            "author": "",
            "_summ": summary,
        })
    return out


def cut_div(html: str, start: int) -> str:
    """从 start 处的 <div 起按深度配对到闭合。"""
    depth = 0
    for m in re.finditer(r"<div\b|</div>", html[start:]):
        if m.group(0) == "</div>":
            depth -= 1
            if depth == 0:
                return html[start:start + m.end()]
        else:
            depth += 1
    return html[start:start + 40000]


def body_of(html: str) -> tuple[str, int, str]:
    """返回 (正文, 精确时间戳或 0, 作者)。"""
    m = re.search(r'<div[^>]*class="[^"]*xx_boxsing[^"]*"[^>]*>', html)
    raw = ""
    if m:
        seg = cut_div(html, m.start())
        seg = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", "", seg)
        seg = re.sub(r"<span[^>]*class=['\"]article_middle_ad['\"][\s\S]*?</span>", "", seg)
        seg = re.sub(r"<(p|br|div|h\d|li|tr)[^>]*>", "\n", seg)
        lines = []
        for x in re.sub(r"<[^>]+>", "", seg).split("\n"):
            x = clean(x)
            if not x or x in ("点赞", "收藏", "分享", "关闭"):
                continue
            lines.append(x)
        raw = "\n".join(lines).strip()

    ts = 0
    mt = re.search(r'class="[^"]*(?:time|date)[^"]*"[^>]*>\s*(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})', html)
    if not mt:
        mt = re.search(r"(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})", html)
    if mt:
        try:
            ts = int(datetime(int(mt.group(1)), int(mt.group(2)), int(mt.group(3)),
                              int(mt.group(4)), int(mt.group(5)), tzinfo=CN).timestamp())
        except ValueError:
            ts = 0

    author = ""
    ma = re.search(r"[（(]作者[：: ]*([^）)]{2,20})[）)]", raw)
    if ma:
        author = clean(ma.group(1))
    return raw, ts, author


def fetch_body(url: str) -> tuple[str, int, str]:
    html = fetch(url)
    return body_of(html)


def main():
    ap = argparse.ArgumentParser(description="经济观察网抓取器")
    ap.add_argument("--db", default=str(tp.DEFAULT_DB))
    ap.add_argument("--hours", type=float, default=30)
    ap.add_argument("--body-budget", type=int, default=60,
                    help="每个入口这一轮最多补多少篇正文")
    ap.add_argument("--workers", type=int, default=5)
    ap.add_argument("--only", default="")
    args = ap.parse_args()

    # 列表只有日期粒度：按「日」划窗口，避免当天 00:00 的稿被小时窗口切掉
    now = datetime.now(CN)
    day_floor = int((now - timedelta(hours=args.hours)).replace(
        hour=0, minute=0, second=0, microsecond=0).timestamp())
    conn = tp.open_db(args.db)
    t0 = time.time()
    total_new = 0

    for source, name, path in CHANNELS:
        if args.only and args.only != source:
            continue
        try:
            html = fetch(BASE + path)
            raw = parse_list(html)
        except Exception as exc:            # noqa: BLE001
            print(f"{source:<18} 失败：{str(exc)[:90]}")
            continue
        items = [x for x in raw if x["pub_ts"] >= day_floor]
        for it in items:
            it["source"] = source
            it["source_name"] = name
        if not items:
            print(f"{source:<18} 空（首屏 {len(raw)} 条都掉出时间窗）")
            continue

        got, n_new = tp.save_items(conn, items, want_body=False)
        for it in items:
            summ = it.get("_summ") or ""
            if summ:
                conn.execute("UPDATE items SET summary=?, summary_len=?"
                             " WHERE cont_id=? AND COALESCE(summary_len,0)=0",
                             (summ, len(summ), it["cont_id"]))
        conn.commit()

        # 补正文：只补还没正文的，新稿优先
        need = conn.execute(
            "SELECT cont_id,url FROM items WHERE cont_id IN (%s)"
            " AND COALESCE(body_len,0)=0 ORDER BY pub_ts DESC LIMIT ?"
            % ",".join("?" * len(items)),
            [it["cont_id"] for it in items] + [args.body_budget]).fetchall()

        done = 0

        def work(row):
            try:
                b, ts, au = fetch_body(row[1])
            except Exception:               # noqa: BLE001
                return None
            return (b, ts, au, row[0]) if len(b) >= 30 else None

        if need:
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                for res in pool.map(work, need):
                    if not res:
                        continue
                    b, ts, au, cid_ = res
                    if ts:
                        conn.execute("UPDATE items SET body=?, body_len=?, pub_ts=?,"
                                     " author=CASE WHEN ?<>'' THEN ? ELSE author END"
                                     " WHERE cont_id=?",
                                     (b, len(b), ts, au, au, cid_))
                    else:
                        conn.execute("UPDATE items SET body=?, body_len=?,"
                                     " author=CASE WHEN ?<>'' THEN ? ELSE author END"
                                     " WHERE cont_id=?", (b, len(b), au, au, cid_))
                    done += 1
            conn.commit()
            time.sleep(0.3)

        conn.execute("DELETE FROM orders WHERE source=? AND ts <"
                     " (SELECT MAX(ts) FROM orders WHERE source=?)", (source, source))
        conn.commit()
        total_new += n_new
        ts_list = [x["pub_ts"] for x in items]
        nfull = conn.execute(
            "SELECT COUNT(*) FROM items WHERE cont_id IN (%s) AND COALESCE(body_len,0)>0"
            % ",".join("?" * len(items)), [it["cont_id"] for it in items]).fetchone()[0]
        print(f"{source:<18} {len(items):>3} 条  新增 {n_new:>3}  本轮补正文 {done:>2}  "
              f"有正文 {nfull:>3}  {datetime.fromtimestamp(min(ts_list), CN):%m-%d} → "
              f"{datetime.fromtimestamp(max(ts_list), CN):%m-%d}  "
              f"首条 {items[0]['title'][:22]}")

    # 已下线入口的残留一并清掉
    keep = [s for s, _, _ in CHANNELS]
    conn.execute("DELETE FROM orders WHERE source LIKE 'eeo/%%' AND source NOT IN (%s)"
                 % ",".join("?" * len(keep)), keep)
    conn.execute("DELETE FROM items WHERE cont_id LIKE 'eeo:%'"
                 " AND cont_id NOT IN (SELECT cont_id FROM orders)")
    conn.commit()

    n = conn.execute("SELECT COUNT(*) FROM items WHERE cont_id LIKE 'eeo:%'").fetchone()[0]
    nb = conn.execute("SELECT COUNT(*) FROM items WHERE cont_id LIKE 'eeo:%'"
                      " AND COALESCE(body_len,0)>0").fetchone()[0]
    per = conn.execute("SELECT source, COUNT(*) FROM orders WHERE source LIKE 'eeo/%'"
                       " GROUP BY source ORDER BY source").fetchall()
    conn.close()
    print("\n各入口入库：" + "  ".join(f"{s.split('/')[-1]}={c}" for s, c in per))
    print(f"本轮 {time.time() - t0:.1f}s；新增 {total_new}；库内经济观察网 {n} 条（{nb} 条有正文）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
