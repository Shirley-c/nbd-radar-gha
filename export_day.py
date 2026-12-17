import json, os, sqlite3, datetime, sys

root = os.path.dirname(os.path.abspath(__file__))
db = os.path.join(root, "once.db")
outdir = os.path.join(root, "out")
os.makedirs(outdir, exist_ok=True)

TZ = datetime.timezone(datetime.timedelta(hours=8))
now = datetime.datetime.now(TZ)
start = now.replace(hour=0, minute=0, second=0, microsecond=0)
# 以 20:00 切日：当前若在 20 点前，则"今天这份"从昨天 20:00 开始
if now.hour < 20:
    start = start - datetime.timedelta(hours=4)

NAME = [("nbd:", "每日经济新闻"), ("yicai:", "第一财经"), ("cctv:", "央视新闻"),
        ("ithome:", "IT之家"), ("cls:", "财联社"), ("jm:", "界面新闻"),
        ("nfzm:", "南方周末"), ("eeo:", "经济观察网"), ("kr:", "36氪"),
        ("weibo:", "微博热搜")]

lines = []
summary = {"window": [start.strftime("%Y-%m-%d %H:%M"), now.strftime("%Y-%m-%d %H:%M")], "platforms": {}}

if not os.path.exists(db):
    msg = "once.db 不存在：本轮没有任何平台成功入库"
    lines.append(msg)
    print(msg)
else:
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "SELECT cont_id,title,url,pub_ts,body_len,summary_len FROM items WHERE pub_ts>=?",
        (start.timestamp(),)).fetchall()
    con.close()

    buckets = {}
    for r in rows:
        cid = r["cont_id"] or ""
        key = "thepaper"
        for p, _ in NAME:
            if cid.startswith(p):
                key = p[:-1]
                break
        buckets.setdefault(key, []).append(r)

    def hm(ts):
        return datetime.datetime.fromtimestamp(ts, TZ).strftime("%H:%M")

    lines.append("窗口 %s -> %s" % (summary["window"][0], summary["window"][1]))
    lines.append("%-14s %6s %8s %8s %8s %8s" % ("platform", "count", "first", "last", "body", "summary"))
    lines.append("-" * 62)
    total = 0
    for key, label in [("thepaper", "澎湃新闻")] + [(p[:-1], n) for p, n in NAME]:
        b = buckets.get(key, [])
        total += len(b)
        if b:
            ts = [x["pub_ts"] for x in b if x["pub_ts"]]
            body = sum(1 for x in b if (x["body_len"] or 0) >= 80)
            summ = sum(1 for x in b if (x["summary_len"] or 0) > 0)
            first = hm(min(ts)) if ts else "-"
            last = hm(max(ts)) if ts else "-"
        else:
            body = summ = 0
            first = last = "-"
        lines.append("%-14s %6d %8s %8s %8d %8d" % (label, len(b), first, last, body, summ))
        summary["platforms"][key] = {"label": label, "count": len(b), "first": first,
                                   "last": last, "body": body, "summary": summ}
    lines.append("-" * 62)
    lines.append("%-14s %6d" % ("TOTAL", total))
    summary["total"] = total

txt = "\n".join(lines)
print(txt)
with open(os.path.join(outdir, "summary.txt"), "w", encoding="utf-8") as f:
    f.write(txt + "\n")
with open(os.path.join(outdir, "summary.json"), "w", encoding="utf-8") as f:
    json.dump(summary, f, ensure_ascii=False, indent=2)
