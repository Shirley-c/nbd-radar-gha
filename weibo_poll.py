#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""微博抓取器（weibo.com）——主榜 + 5 个分榜。

接口（全部为 GET，JSON）：

  主榜   https://weibo.com/ajax/statuses/hot_band      -> data.band_list(50) + data.hotgov
  社会   https://weibo.com/ajax/statuses/social
  科技   https://weibo.com/ajax/statuses/technology
  生活   https://weibo.com/ajax/statuses/life
  体育   https://weibo.com/ajax/statuses/sport
  ACG    https://weibo.com/ajax/statuses/acg

  —— 文娱 /entertainment、同城 /city 按要求不接。

登录说明（重要）：
  纯匿名（不带任何 cookie）请求这几个接口，返回 200 但 band_list 为空。
  自动走微博「访客」流程拿 SVB/SRT/SRF/SUB/SUBP 之后即可拿到每条榜 50 条，
  **不需要账号登录**。访客 cookie 由 genvisitor2 -> visitor?incarnate 两步获得，
  成功一次后保存在内存里，本轮全部榜单复用。

字段（band_list[i]）：
  word 词条 / word_scheme #话题# / num 热度 / realpos 排名 / rank
  icon_desc 或 label_name 标签：新 / 热 / 爆 / 沸
  category 微博自打分类（财经,互联网 这种逗号串）
  onboard_time 上榜时间（秒，部分榜没有）

微博没有正文：词条点进去是搜索结果页。所以 body 留空，
只存 词条 / 热度 / 标签 / 排名 / 分类，url 指向微博搜索页。

cont_id = weibo:b<词条 md5 前 10 位>，同一词条重新上榜会更新，不会刷重复。
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import http.cookiejar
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

# (source, 名称, 接口, 榜单页 referer)
BOARDS = [
    ("weibo/band",   "微博·热搜主榜", "https://weibo.com/ajax/statuses/hot_band",  "https://weibo.com/hot/search"),
    ("weibo/social", "微博·社会榜",   "https://weibo.com/ajax/statuses/social",     "https://weibo.com/hot/social"),
    ("weibo/tech",   "微博·科技榜",   "https://weibo.com/ajax/statuses/technology", "https://weibo.com/hot/tech"),
    ("weibo/life",   "微博·生活榜",   "https://weibo.com/ajax/statuses/life",       "https://weibo.com/hot/life"),
    ("weibo/sports", "微博·体育榜",   "https://weibo.com/ajax/statuses/sport",      "https://weibo.com/hot/sports"),
    ("weibo/acg",    "微博·ACG榜",    "https://weibo.com/ajax/statuses/acg",        "https://weibo.com/hot/acg"),
]


class Session:
    """带 cookie 的请求器：自动完成微博访客登录，供 6 个榜单复用。"""

    def __init__(self):
        self.cj = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cj))
        self.ready = False

    # ---------------- 底层
    def raw(self, url: str, referer: str = "https://weibo.com/", timeout: int = 25,
            retries: int = 2) -> str:
        last = None
        for i in range(retries + 1):
            try:
                req = urllib.request.Request(url, headers={
                    "User-Agent": UA,
                    "Accept": "application/json, text/plain, */*",
                    "Accept-Encoding": "gzip",
                    "Accept-Language": "zh-CN,zh;q=0.9",
                    "Referer": referer,
                    "X-Requested-With": "XMLHttpRequest",
                })
                with self.op.open(req, timeout=timeout) as r:
                    raw = r.read()
                    if r.headers.get("Content-Encoding") == "gzip":
                        raw = gzip.decompress(raw)
                    return raw.decode("utf-8", "ignore")
            except Exception as exc:        # noqa: BLE001
                last = exc
                time.sleep(1.0 + i * 2)
        raise RuntimeError(f"取页失败 {url}：{str(last)[:100]}")

    # ---------------- 访客 cookie
    def bootstrap(self) -> bool:
        txt = self.raw("https://passport.weibo.com/visitor/genvisitor2"
                       "?cb=visitor_gray_callback&tid=&from=weibo")
        m = re.search(r'"tid":"([^"]+)"', txt or "")
        if not m:
            return False
        tid = m.group(1)
        self.raw("https://passport.weibo.com/visitor/visitor?a=incarnate&t=%s&w=2&c=095"
                 "&gc=&cb=cross_domain&from=weibo&_rand=%d"
                 % (urllib.parse.quote(tid), int(time.time() * 1000)))
        self.ready = any(c.name == "SUB" for c in self.cj)
        return self.ready

    def api(self, url: str, referer: str) -> dict:
        for attempt in range(2):
            if not self.ready:
                self.bootstrap()
            txt = self.raw(url, referer=referer)
            if txt.lstrip().startswith("{"):
                try:
                    j = json.loads(txt)
                except json.JSONDecodeError:
                    j = {}
                data = j.get("data") or {}
                if data.get("band_list") or data.get("hotgov") is not None:
                    return data
            # cookie 失效或返回空壳，重建访客身份再试一次
            self.ready = False
            time.sleep(1.0)
        return {}


SNAP_SCHEMA = """
CREATE TABLE IF NOT EXISTS wb_snapshots(
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  cont_id TEXT NOT NULL,
  source  TEXT NOT NULL,
  ts      INTEGER NOT NULL,
  hot     INTEGER DEFAULT 0,
  label   TEXT DEFAULT '',
  pos     INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_wbsnap ON wb_snapshots(cont_id, ts);
"""


def migrate(conn) -> None:
    """items 上补 4 个榜单指标列 + 建快照表（幂等）。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(items)")}
    for col, ddl in [
        ("hot_num", "INTEGER DEFAULT 0"),      # 当前热度
        ("band_label", "TEXT DEFAULT ''"),     # 新 / 热 / 爆 / 沸
        ("band_pos", "INTEGER DEFAULT 0"),     # 当前排名
        ("peak_hot", "INTEGER DEFAULT 0"),     # 历史最高热度
        ("first_board_ts", "INTEGER DEFAULT 0"),  # 首次上榜时间
    ]:
        if col not in cols:
            conn.execute(f"ALTER TABLE items ADD COLUMN {col} {ddl}")
    # orders 上补「本榜的排名/热度/标签」——同一词条可能在多个榜排名不同
    ocols = {r[1] for r in conn.execute("PRAGMA table_info(orders)")}
    for col, ddl in [("pos", "INTEGER DEFAULT 0"), ("hot", "INTEGER DEFAULT 0"),
                     ("label", "TEXT DEFAULT ''")]:
        if col not in ocols:
            conn.execute(f"ALTER TABLE orders ADD COLUMN {col} {ddl}")
    conn.executescript(SNAP_SCHEMA)
    conn.commit()


def _num(v) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def word_id(word: str) -> str:
    return "weibo:b" + hashlib.md5(word.encode("utf-8")).hexdigest()[:10]


def search_url(word_scheme: str, word: str) -> str:
    q = word_scheme or f"#{word}#"
    return "https://s.weibo.com/weibo?q=" + urllib.parse.quote(q)


def parse(data: dict) -> list[dict]:
    """把 band_list + hotgov 转成入库条目，严格保持榜单原始顺序。"""
    out = []
    gov = data.get("hotgov") or {}
    if isinstance(gov, dict) and gov.get("word"):
        w = gov["word"].strip("#")
        out.append({
            "cont_id": word_id("GOV" + w),
            "title": w,
            "url": search_url(gov.get("word"), w),
            "pub_ts": tp.ts_of(gov.get("stime")) or int(time.time()),
            "author": "置顶要闻",
            "_summ": "官方置顶",
            "hot": 0, "label": "置顶", "pos": 0,
        })

    for it in data.get("band_list") or []:
        word = (it.get("word") or "").strip()
        if not word:
            continue
        hot = _num(it.get("num") or it.get("hot_num"))
        label = (it.get("label_name") or it.get("icon_desc") or it.get("small_icon_desc") or "").strip()
        cat = (it.get("category") or it.get("m_category") or "").strip()
        pos = it.get("realpos") or it.get("rank") or 0
        bits = []
        if hot:
            bits.append(f"热度 {hot:,}")
        if label:
            bits.append(label)
        if pos:
            bits.append(f"第 {_num(pos)} 位")
        out.append({
            "cont_id": word_id(word),
            "title": word,
            "url": search_url(it.get("word_scheme") or "", word),
            "pub_ts": tp.ts_of(it.get("onboard_time")) or int(time.time()),
            "author": cat or "热搜",
            "_summ": " · ".join(bits),
            "hot": hot, "label": label, "pos": _num(pos),
        })
    return out


def run_board(conn, sess: Session, source: str, source_name: str, url: str,
              referer: str, cutoff: int) -> tuple[int, int, list[dict]]:
    data = sess.api(url, referer)
    raw = parse(data)
    items = [x for x in raw if x["pub_ts"] >= cutoff]
    for it in items:
        it["source"] = source
        it["source_name"] = source_name
    if not items:
        return 0, 0, [], 0

    got, n_new = tp.save_items(conn, items, want_body=False)
    now = int(time.time())
    snap_n = 0
    for it in items:
        # items 上只留「此刻 + 峰值 + 首次上榜」
        conn.execute(
            "UPDATE items SET summary=?, summary_len=?, hot_num=?, band_label=?,"
            " band_pos=?, peak_hot=MAX(COALESCE(peak_hot,0),?),"
            " first_board_ts=CASE WHEN COALESCE(first_board_ts,0)=0 THEN ?"
            "   ELSE MIN(first_board_ts,?) END"
            " WHERE cont_id=?",
            (it["_summ"], len(it["_summ"]), it.get("hot", 0), it.get("label", ""),
             it.get("pos", 0), it.get("hot", 0), now, now, it["cont_id"]))
        # 本榜的排名/热度/标签单独记在 orders 上（同词条跨榜时各榜不同）
        conn.execute("UPDATE orders SET pos=?, hot=?, label=? WHERE cont_id=? AND source=?",
                     (it.get("pos", 0), it.get("hot", 0), it.get("label", ""),
                      it["cont_id"], source))
        # 快照：只有热度/标签/排名真的变了才写一行，避免一分钟一条把库撑爆
        last = conn.execute(
            "SELECT hot, label, pos FROM wb_snapshots WHERE cont_id=? AND source=?"
            " ORDER BY ts DESC LIMIT 1", (it["cont_id"], source)).fetchone()
        cur = (it.get("hot", 0), it.get("label", ""), it.get("pos", 0))
        if (not last) or tuple(last) != cur:
            conn.execute(
                "INSERT INTO wb_snapshots(cont_id,source,ts,hot,label,pos)"
                " VALUES(?,?,?,?,?,?)",
                (it["cont_id"], source, now, cur[0], cur[1], cur[2]))
            snap_n += 1
    conn.commit()

    # 只保留本榜最近一批顺序
    conn.execute("DELETE FROM orders WHERE source=? AND ts <"
                 " (SELECT MAX(ts) FROM orders WHERE source=?)", (source, source))
    conn.commit()
    return got, n_new, items, snap_n


def main():
    ap = argparse.ArgumentParser(description="微博热搜主榜 + 5 个分榜")
    ap.add_argument("--db", default=str(tp.DEFAULT_DB))
    ap.add_argument("--hours", type=float, default=26)
    ap.add_argument("--only", default="", help="只跑某个 source，如 weibo/social")
    ap.add_argument("--only-hours", default="",
                    help="只在指定的北京时间整点跑（逗号分隔，如 12,18）；"
                         "其他时刻直接跳过，用于把每 2 小时一次降到一天两次")
    args = ap.parse_args()

    if args.only_hours:
        allow = {int(x) for x in args.only_hours.split(",") if x.strip().isdigit()}
        hour_now = datetime.now(CN).hour
        if allow and hour_now not in allow:
            print(f"当前北京时间 {hour_now:02d} 点，不在允许时段 {sorted(allow)}，本轮跳过微博")
            return 0

    cutoff = int(time.time()) - int(args.hours * 3600)
    conn = tp.open_db(args.db)
    migrate(conn)
    sess = Session()
    t0 = time.time()
    total_new = 0

    boards = [b for b in BOARDS if not args.only or b[0] == args.only]
    for source, name, url, referer in boards:
        try:
            got, n_new, items, snap_n = run_board(conn, sess, source, name, url, referer, cutoff)
        except Exception as exc:            # noqa: BLE001
            print(f"{source:<13} 失败：{str(exc)[:90]}")
            continue
        total_new += n_new
        if not items:
            print(f"{source:<13} 空（可能被拦或该榜暂无内容）")
            continue
        ts = [x["pub_ts"] for x in items]
        print(f"{source:<13} {got:>3} 条  新增 {n_new:>3}  快照 {snap_n:>2}  "
              f"{datetime.fromtimestamp(min(ts), CN):%m-%d %H:%M} → "
              f"{datetime.fromtimestamp(max(ts), CN):%m-%d %H:%M}  首条 {items[0]['title'][:26]}")
        time.sleep(0.6)

    # 清掉已掉出所有榜的孤儿词条
    stale = conn.execute(
        "DELETE FROM items WHERE cont_id LIKE 'weibo:%'"
        " AND cont_id NOT IN (SELECT cont_id FROM orders)").rowcount
    # 快照只留 30 天，避免长期跑把库撑大
    snap_cut = int(time.time()) - 30 * 86400
    conn.execute("DELETE FROM wb_snapshots WHERE ts < ?", (snap_cut,))
    conn.commit()
    n = conn.execute("SELECT COUNT(*) FROM items WHERE cont_id LIKE 'weibo:%'").fetchone()[0]
    per = conn.execute("SELECT source, COUNT(*) FROM orders WHERE source LIKE 'weibo/%'"
                       " GROUP BY source ORDER BY source").fetchall()
    conn.close()

    print("\n各榜入库：" + "  ".join(f"{s.split('/')[-1]}={c}" for s, c in per))
    print(f"本轮 {time.time() - t0:.1f}s；新增 {total_new}；清掉旧词条 {stale}；库内微博 {n} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
