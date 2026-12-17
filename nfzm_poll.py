#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""南方周末抓取器（infzm.com）。

全站服务端渲染（HTML 直出），没有 JSON 接口、不需要登录、不需要签名。
但正文有付费墙：匿名访问时 div.nfzm-content__fulltext 里的文字在任意位置被切断，
后面紧跟「登录后获取更多权限」。所以本抓取器对每篇正文都判定是否被截断：
  - 快讯（nfzm/995）通常整条给完，正文完整；
  - 大稿只给开头片段，抓回来会追加一行【付费墙】说明，字数照实记。

列表：https://www.infzm.com/topics/{t}.html?page={n}
  <ul class="nfzm-list"> → <li> → <a href="/contents/{id}?source=…">
  标题在 .nfzm-content-item__title 里（h3/h5/header）
  时间在卡片文案里：「12分钟前」「3小时前」「今天 10:00」「12-14」
正文：https://www.jiemian…（不，是）https://www.infzm.com/contents/{id}
  正文页里有精确时间「2026-12-16 10:00:00」，抓到后用它的时间覆盖列表里的相对时间。

cont_id = nfzm:<文章 id>。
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

PAYWALL = "\n\n【付费墙】以上为公开可见部分，全文需登录 / 会员，请点标题跳原站阅读。"

# (source, 名称, topic id)
# 只留这两个：快讯是唯一能拿到完整正文的入口，推荐是首页聚合（补深度/观点/人文的选题）。
# 深度(202)/观点(239)/人文(240)/对话(217)/专题(206)/智库(219)/视频(225)/动静(1012)/特稿(1006)
# 全部已按要求去掉。
# 付费墙的处理：被截断的稿子不存片段正文，只留标题 + 摘要 + 链接，工作台标「仅摘要」。
CHANNELS = [
    ("nfzm/995", "南周·快讯", "995"),
    ("nfzm/998", "南周·推荐", "998"),
]


def fetch(url: str, referer: str = "https://www.infzm.com/",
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
    s = (s.replace("&amp;", "&").replace("&nbsp;", " ").replace("&quot;", '"')
          .replace("&ldquo;", "“").replace("&rdquo;", "”").replace("&mdash;", "—")
          .replace("&#39;", "'").replace("&lt;", "<").replace("&gt;", ">"))
    return re.sub(r"\s+", " ", s).strip()


def parse_rel_time(txt: str) -> int:
    """「12分钟前」「3小时前」「今天 10:00」「昨天 14:30」「12-14」「12-14 15:00」→ 时间戳。"""
    now = datetime.now(CN)
    t = clean(txt)
    m = re.search(r"(\d+)\s*分钟前", t)
    if m:
        return int((now - timedelta(minutes=int(m.group(1)))).timestamp())
    m = re.search(r"(\d+)\s*小时前", t)
    if m:
        return int((now - timedelta(hours=int(m.group(1)))).timestamp())
    m = re.search(r"(\d+)\s*天前", t)
    if m:
        return int((now - timedelta(days=int(m.group(1)))).timestamp())
    m = re.search(r"(今天|昨天|前天)\s*(\d{1,2}):(\d{2})", t)
    if m:
        back = {"今天": 0, "昨天": 1, "前天": 2}[m.group(1)]
        base = (now - timedelta(days=back)).replace(
            hour=int(m.group(2)), minute=int(m.group(3)), second=0, microsecond=0)
        return int(base.timestamp())
    m = re.search(r"(\d{1,2})-(\d{1,2})(?:\s+(\d{1,2}):(\d{2}))?", t)
    if m:
        hh = int(m.group(3)) if m.group(3) else 12
        mi = int(m.group(4)) if m.group(4) else 0
        try:
            dt = datetime(now.year, int(m.group(1)), int(m.group(2)), hh, mi, tzinfo=CN)
        except ValueError:
            return int(now.timestamp())
        if dt > now + timedelta(days=1):
            dt = dt.replace(year=now.year - 1)
        return int(dt.timestamp())
    return int(now.timestamp())


def parse_list(html: str, topic: str) -> list[dict]:
    out = []
    for chunk in re.split(r"<li[ >]", html)[1:]:
        chunk = chunk.split("</li>")[0]
        m = re.search(r'/contents/(\d+)', chunk)
        if not m:
            continue
        aid = m.group(1)
        tm = re.search(r'nfzm-content-item__title[^>]*>([\s\S]*?)</(?:h\d|header|div)>', chunk)
        if not tm:
            tm = re.search(r"<h\d[^>]*>([\s\S]*?)</h\d>", chunk)
        title = clean(tm.group(1)) if tm else ""
        if not title or len(title) < 4:
            continue
        raw_time = ""
        for pat in [r"(\d+\s*分钟前)", r"(\d+\s*小时前)", r"(\d+\s*天前)",
                    r"(今天\s*\d{1,2}:\d{2})", r"(昨天\s*\d{1,2}:\d{2})",
                    r"(\d{1,2}-\d{1,2}(?:\s+\d{1,2}:\d{2})?)"]:
            dm = re.search(pat, chunk)
            if dm:
                raw_time = dm.group(1)
                break
        sm = re.search(r'nfzm-content-item__summary[^>]*>([\s\S]*?)</div>', chunk)
        summary = clean(sm.group(1)) if sm else ""
        auth = re.search(r'nfzm-content-item__(?:author|source)[^>]*>([\s\S]*?)<', chunk)
        out.append({
            "cont_id": "nfzm:" + aid,
            "title": title,
            "url": f"https://www.infzm.com/contents/{aid}",
            "pub_ts": parse_rel_time(raw_time),
            "author": clean(auth.group(1)) if auth else "南方周末",
            "_summ": summary,
            "_hot": 0,
            "_topic": topic,
        })
    seen, uniq = set(), []
    for it in out:
        if it["cont_id"] in seen:
            continue
        seen.add(it["cont_id"])
        uniq.append(it)
    return uniq


def detail_of(html: str) -> tuple[str, int, bool, str]:
    """返回 (正文, 精确时间戳或 0, 是否被付费墙截断, 导语)"""
    ts = 0
    abst = ""
    am = re.search(r'<meta[^>]+name="description"[^>]+content="([^"]{10,300})"', html)
    if am:
        abst = clean(am.group(1))
    dm = re.search(r"(20\d{2})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})", html)
    if dm:
        try:
            ts = int(datetime(*[int(x) for x in dm.groups()], tzinfo=CN).timestamp())
        except ValueError:
            ts = 0
    m = re.search(r'class="nfzm-content__fulltext[^"]*"[^>]*>([\s\S]*?)<!--fulltext end-->', html)
    if not m:
        return "", ts, False, abst
    raw = re.sub(r"<script[\s\S]*?</script>", "", m.group(1))
    raw = re.sub(r"<style[\s\S]*?</style>", "", raw)
    raw = re.sub(r"<(p|br|div|h\d|li)[^>]*>", "\n", raw)
    txt = clean(raw)
    txt = re.sub(r"\n{3,}", "\n\n", txt).strip()
    paywalled = ("登录后获取更多权限" in html[m.end():m.end() + 1200]) or \
                (not re.search(r"[。！？”」]$", txt))
    return txt, ts, paywalled, abst


def main():
    ap = argparse.ArgumentParser(description="南方周末抓取器")
    ap.add_argument("--db", default=str(tp.DEFAULT_DB))
    ap.add_argument("--hours", type=float, default=26)
    ap.add_argument("--pages", type=int, default=3, help="每个栏目翻几页（一页 10 条）")
    ap.add_argument("--body-budget", type=int, default=40,
                    help="每个入口这一轮最多补多少篇正文")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--only", default="")
    args = ap.parse_args()

    cutoff = int(time.time()) - int(args.hours * 3600)
    conn = tp.open_db(args.db)
    t0 = time.time()
    total_new = 0

    # 早先存下的付费墙残段清掉（新规则：截断的不存正文，只留摘要）
    conn.execute("UPDATE items SET body='', body_len=0"
                 " WHERE cont_id LIKE 'nfzm:%' AND COALESCE(body,'') LIKE '%【付费墙】%'")
    conn.commit()

    for source, name, topic in CHANNELS:
        if args.only and args.only != source:
            continue
        raw = []
        try:
            for pg in range(1, args.pages + 1):
                url = (f"https://www.infzm.com/topics/t{topic}.html"
                       + (f"?page={pg}" if pg > 1 else ""))
                raw += parse_list(fetch(url), topic)
                time.sleep(0.6)
        except Exception as exc:            # noqa: BLE001
            print(f"{source:<9} 失败：{str(exc)[:90]}")
            continue
        seen = set()
        raw = [x for x in raw if not (x["cont_id"] in seen or seen.add(x["cont_id"]))]
        items = [x for x in raw if x["pub_ts"] >= cutoff]
        for it in items:
            it["source"] = source
            it["source_name"] = name
        if not items:
            print(f"{source:<9} 空（{len(raw)} 条都掉出时间窗，最新 "
                  f"{datetime.fromtimestamp(max(x['pub_ts'] for x in raw), CN):%m-%d %H:%M}"
                  if raw else f"{source:<9} 空（解析 0 条）")
            continue

        got, n_new = tp.save_items(conn, items, want_body=False)
        for it in items:
            summ = it.get("_summ") or ""
            if summ:
                conn.execute("UPDATE items SET summary=?, summary_len=? WHERE cont_id=?",
                             (summ, len(summ), it["cont_id"]))
        conn.commit()

        need = conn.execute(
            "SELECT cont_id,url FROM items WHERE cont_id IN (%s)"
            " AND COALESCE(body_len,0)=0 AND COALESCE(body_tries,0)=0"
            " ORDER BY pub_ts DESC LIMIT ?"
            % ",".join("?" * len(items)),
            [it["cont_id"] for it in items] + [args.body_budget]).fetchall()

        def work(row):
            try:
                txt, ts, pay, abst = detail_of(fetch(row[1]))
            except Exception:               # noqa: BLE001
                return None
            if pay:
                # 付费墙：不存残段，只回传时间 + 导语，正文留空 → 工作台显示「仅摘要」
                return ("", ts, True, row[0], abst)
            if len(txt) < 30:
                return None
            return (txt, ts, False, row[0], abst)

        done = full = 0
        if need:
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                for res in pool.map(work, need):
                    if not res:
                        continue
                    txt, ts, pay, cid_, abst = res
                    if txt:
                        conn.execute("UPDATE items SET body=?, body_len=? WHERE cont_id=?",
                                     (txt, len(txt), cid_))
                    if ts:
                        conn.execute("UPDATE items SET pub_ts=? WHERE cont_id=?", (ts, cid_))
                    if abst:
                        conn.execute("UPDATE items SET summary=?, summary_len=?"
                                     " WHERE cont_id=? AND COALESCE(summary_len,0)=0",
                                     (abst, len(abst), cid_))
                    if pay:
                        # 记一次尝试，之后不再重复抓这篇（正文拿不到是付费墙造成的）
                        conn.execute("UPDATE items SET body_tries=1 WHERE cont_id=?", (cid_,))
                    done += 1
                    full += 0 if pay else 1
            conn.commit()
            time.sleep(0.4)

        conn.execute("DELETE FROM orders WHERE source=? AND ts <"
                     " (SELECT MAX(ts) FROM orders WHERE source=?)", (source, source))
        conn.commit()
        total_new += n_new
        ts_all = [x["pub_ts"] for x in items]
        print(f"{source:<9} {len(items):>3} 条  新增 {n_new:>3}  本轮补正文 {done:>2}"
              f"（完整 {full}）  {datetime.fromtimestamp(min(ts_all), CN):%m-%d %H:%M} → "
              f"{datetime.fromtimestamp(max(ts_all), CN):%m-%d %H:%M}  "
              f"首条 {items[0]['title'][:20]}")

    keep = [s for s, _, _ in CHANNELS]
    conn.execute("DELETE FROM orders WHERE source LIKE 'nfzm/%%' AND source NOT IN (%s)"
                 % ",".join("?" * len(keep)), keep)
    conn.execute("DELETE FROM items WHERE cont_id LIKE 'nfzm:%'"
                 " AND cont_id NOT IN (SELECT cont_id FROM orders)")
    conn.commit()

    n = conn.execute("SELECT COUNT(*) FROM items WHERE cont_id LIKE 'nfzm:%'").fetchone()[0]
    per = conn.execute("SELECT source, COUNT(*) FROM orders WHERE source LIKE 'nfzm/%'"
                       " GROUP BY source ORDER BY source").fetchall()
    nb = conn.execute("SELECT COUNT(*) FROM items WHERE cont_id LIKE 'nfzm:%'"
                      " AND COALESCE(body_len,0)>0").fetchone()[0]
    conn.close()
    print("\n各入口入库：" + "  ".join(f"{s.split('/')[-1]}={c}" for s, c in per))
    print(f"本轮 {time.time() - t0:.1f}s；新增 {total_new}；库内南周 {n} 条（{nb} 条有正文）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
