"""把本轮 11 个分片合并进「新闻日」文件，并生成人读版与质量报告。

用法：
    python build_day.py --day auto --shards out/shards --outdir out
    python build_day.py --day 2026-12-17 --shards out/shards --outdir out

新闻日按 20:00 切：`2026-12-17` = 12-16 20:00 → 12-17 20:00（左闭右开）。

`--day auto` 会同时输出两份：
    当前份（now+4h 的日期）
    前一份（仅在刚过 20:00 的 90 分钟内才算，用来把「最后两小时」补进刚结束的那份）

产出：
    out/<day>.json          该窗口内的全部条目（含正文），按 cont_id 去重
    out/<day>.md            人读版
    out/<day>.summary.json  各家条数与质量指标

合并规则（防低质量覆盖高质量）：
    已有条目 -> 新值只在「旧值为空」时填入；标题/链接非空则永不被覆盖。
    写盘前统一按 pub_ts 过滤，窗口外的条目不会留在文件里。
"""
import argparse
import glob
import json
import os
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=8))
ORDER = ["thepaper", "nbd", "yicai", "cctv", "ithome", "cls",
         "jm", "nfzm", "eeo", "kr", "weibo"]

NAMES = {"thepaper": "澎湃新闻", "nbd": "每日经济新闻", "yicai": "第一财经",
         "cctv": "央视新闻", "ithome": "IT之家", "cls": "财联社",
         "jm": "界面新闻", "nfzm": "南方周末", "eeo": "经济观察网",
         "kr": "36氪", "weibo": "微博热搜"}

CUT_HOUR = 20


def name_of(src, per_source):
    return ((per_source.get(src) or {}).get("name")) or NAMES.get(src, src)


def window_of(day):
    """day='2026-12-17' -> (start_ts, end_ts)，[12-16 20:00, 12-17 20:00)"""
    d = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=TZ)
    end = d.replace(hour=CUT_HOUR, minute=0, second=0)
    start = end - timedelta(days=1)
    return int(start.timestamp()), int(end.timestamp())


def load_old(path):
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return {it["cont_id"]: it for it in data.get("items", []) if it.get("cont_id")}
    except Exception as exc:                      # noqa: BLE001
        print("旧文件读取失败，按空处理：%s" % exc)
        return {}


def merge_item(old, new):
    """旧值优先（旧的是完整版本），new 只填空缺。"""
    if not old:
        return new
    out = dict(old)
    for k in ("body", "summary", "author", "sources", "band_label"):
        if not (out.get(k) or "").strip() and (new.get(k) or "").strip():
            out[k] = new[k]
    for k in ("body_len", "summary_len", "hot_num", "band_pos"):
        if not out.get(k) and new.get(k):
            out[k] = new[k]
    if not out.get("pub_ts") and new.get("pub_ts"):
        out["pub_ts"] = new["pub_ts"]
        out["pub_time"] = new.get("pub_time", "")
    if not out.get("url") and new.get("url"):
        out["url"] = new["url"]
    if not out.get("title") and new.get("title"):
        out["title"] = new["title"]
    return out


def quality(items):
    n = len(items)
    if n == 0:
        return {"count": 0, "title_ok": 0.0, "url_ok": 0.0, "body": 0, "broken": False}
    t_ok = sum(1 for x in items if (x.get("title") or "").strip())
    u_ok = sum(1 for x in items if (x.get("url") or "").strip())
    body = sum(1 for x in items if (x.get("body_len") or 0) >= 80)
    tr, ur = t_ok / n, u_ok / n
    return {"count": n, "title_ok": round(tr, 3), "url_ok": round(ur, 3),
            "body": body, "broken": (tr < 0.8 or ur < 0.9)}


def pool_of(items, src):
    return [x for x in items if x.get("cont_id") and (
        (src == "thepaper" and str(x["cont_id"]).isdigit())
        or str(x["cont_id"]).startswith(src + ":"))]


def build_for(day, fresh, outdir, per_source):
    """fresh: {cont_id: item} 本轮抓到的；与旧文件合并后按窗口过滤再写盘。"""
    start, end = window_of(day)
    path = os.path.join(outdir, day + ".json")
    merged = load_old(path)
    for cid, it in fresh.items():
        merged[cid] = merge_item(merged.get(cid), it)

    items = [x for x in merged.values() if start <= (x.get("pub_ts") or 0) < end]
    items.sort(key=lambda x: -(x.get("pub_ts") or 0))
    if not items:
        print("  %s 窗口内 0 条，不覆盖已有文件" % day)
        return

    gen = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    payload = {
        "day": day,
        "window": [(datetime.strptime(day, "%Y-%m-%d")
                    - timedelta(days=1)).strftime("%Y-%m-%d") + " 20:00",
                   day + " 20:00"],
        "generated_at": gen,
        "count": len(items),
        "items": items,
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)

    summary = {"day": day, "generated_at": gen, "count": len(items),
               "total": len(items), "platforms": {}, "broken": []}
    for src in ORDER:
        q = quality(pool_of(items, src))
        q["name"] = name_of(src, per_source)
        if (per_source.get(src) or {}).get("error"):
            q["error"] = per_source[src]["error"]
        summary["platforms"][src] = q
        if q["broken"]:
            summary["broken"].append(src)

    with open(os.path.join(outdir, day + ".summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)

    lines = ["# %s 新闻汇总" % day, "",
             "窗口 %s 20:00 → %s 20:00 · 共 %d 条 · 生成于 %s"
             % (payload["window"][0][:10], day, len(items), gen), ""]
    for src in ORDER:
        pool = pool_of(items, src)
        if not pool:
            continue
        lines.append("## %s（%d 条）" % (name_of(src, per_source), len(pool)))
        lines.append("")
        for it in pool:
            body_mark = " 📄" if (it.get("body_len") or 0) >= 80 else ""
            lines.append("- `%s` [%s](%s)%s" % (it.get("pub_time", ""),
                                               (it.get("title") or "").strip(),
                                               it.get("url", ""), body_mark))
        lines.append("")
    with open(os.path.join(outdir, day + ".md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    print("  %s 窗口内 %d 条 -> %s" % (day, len(items), path))
    if summary["broken"]:
        print("  质量异常平台：%s" % ", ".join(summary["broken"]))


def days_to_build(day_arg):
    now = datetime.now(TZ)
    if day_arg != "auto":
        return [day_arg]
    cur = (now + timedelta(hours=24 - CUT_HOUR)).strftime("%Y-%m-%d")
    out = [cur]
    # 刚过 20:00 的头 90 分钟里，把「最后两小时」补进刚结束的那一份
    cur_start, _ = window_of(cur)
    if 0 <= (now.timestamp() - cur_start) < 90 * 60:
        prev = (datetime.strptime(cur, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        out.append(prev)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", required=True)
    ap.add_argument("--shards", default="out/shards")
    ap.add_argument("--outdir", default="out")
    args = ap.parse_args()

    os.makedirs(args.outdir, exist_ok=True)

    shard_files = sorted(glob.glob(os.path.join(args.shards, "*.json")))
    print("分片 %d 个" % len(shard_files))

    per_source, fresh = {}, {}
    for sf in shard_files:
        try:
            with open(sf, encoding="utf-8") as f:
                shard = json.load(f)
        except Exception as exc:                  # noqa: BLE001
            print("跳过坏分片 %s：%s" % (sf, exc))
            continue
        src = shard.get("source", os.path.basename(sf)[:-5])
        items = shard.get("items") or []
        per_source[src] = {"name": shard.get("name", src), "items": items,
                           "error": shard.get("error", "")}
        for it in items:
            cid = it.get("cont_id")
            if cid:
                fresh[cid] = it
        print("  合入 %-8s %4d 条" % (src, len(items)))

    for day in days_to_build(args.day):
        build_for(day, fresh, args.outdir, per_source)


if __name__ == "__main__":
    main()
