"""单个平台的分片导出器：从 once.db 导出该平台当轮抓到的条目为 JSON。

用法：
    python export_items.py --db once.db --source nbd --out out/shards/nbd.json --hours 24
"""
import argparse
import json
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=8))

SOURCES = {
    "nbd":      ("nbd:",    "每日经济新闻"),
    "yicai":    ("yicai:",  "第一财经"),
    "cctv":     ("cctv:",   "央视新闻"),
    "ithome":   ("ithome:", "IT之家"),
    "cls":      ("cls:",    "财联社"),
    "jm":       ("jm:",     "界面新闻"),
    "nfzm":     ("nfzm:",   "南方周末"),
    "eeo":      ("eeo:",    "经济观察网"),
    "kr":       ("kr:",     "36氪"),
    "weibo":    ("weibo:",  "微博热搜"),
    "thepaper": (None,      "澎湃新闻"),   # cont_id 为纯数字
}

COLS = ("cont_id,title,url,pub_ts,author,sources,body,body_len,"
        "summary,summary_len,hot_num,band_label,band_pos")


def fmt(ts):
    if not ts:
        return ""
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="once.db")
    ap.add_argument("--source", required=True)
    ap.add_argument("--out", default="")
    ap.add_argument("--hours", type=float, default=24)
    args = ap.parse_args()

    if args.source not in SOURCES:
        raise SystemExit("unknown source: " + args.source)
    pref, name = SOURCES[args.source]
    since = int(time.time() - args.hours * 3600)

    if not os.path.exists(args.db):
        print("db 不存在: " + args.db)
        payload = {"source": args.source, "name": name, "count": 0, "items": [],
                   "error": "db_missing"}
    else:
        con = sqlite3.connect(args.db)
        con.row_factory = sqlite3.Row
        if pref is None:
            q = ("SELECT %s FROM items WHERE pub_ts>=? "
                 "AND cont_id GLOB '[0-9]*' ORDER BY pub_ts DESC" % COLS)
            rows = con.execute(q, (since,)).fetchall()
        else:
            q = ("SELECT %s FROM items WHERE pub_ts>=? AND cont_id LIKE ? "
                 "ORDER BY pub_ts DESC" % COLS)
            rows = con.execute(q, (since, pref + "%")).fetchall()
        con.close()

        items = []
        for r in rows:
            items.append({
                "cont_id": r["cont_id"],
                "title": r["title"] or "",
                "url": r["url"] or "",
                "pub_ts": r["pub_ts"] or 0,
                "pub_time": fmt(r["pub_ts"]),
                "author": r["author"] or "",
                "sources": r["sources"] or "",
                "summary": r["summary"] or "",
                "body": r["body"] or "",
                "body_len": r["body_len"] or 0,
                "hot_num": r["hot_num"] or 0,
                "band_label": r["band_label"] or "",
                "band_pos": r["band_pos"] or 0,
            })
        payload = {"source": args.source, "name": name, "count": len(items),
                   "items": items}

    out = args.out or ("out/shards/%s.json" % args.source)
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    print("%s -> %s : %d 条" % (args.source, out, payload.get("count", 0)))


if __name__ == "__main__":
    main()
