"""把本轮 11 个分片合并进「当天这一份」，并生成人读版与质量报告。

用法：
    python build_day.py --day 2026-12-17 --shards out/shards --outdir out

产出：
    out/2026-12-17.json          全部条目（含正文），按 cont_id 去重
    out/2026-12-17.md            人读版
    out/2026-12-17.summary.json  各家条数与质量指标

合并规则（防低质量覆盖高质量）：
    已有条目 -> 新值只在「旧值为空」时填入；标题/链接非空则永不被覆盖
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


def name_of(src, per_source):
    return ((per_source.get(src) or {}).get("name")) or NAMES.get(src, src)


def load_old(path):
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return {it["cont_id"]: it for it in data.get("items", [])}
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", required=True)
    ap.add_argument("--shards", default="out/shards")
    ap.add_argument("--outdir", default="out")
    args = ap.parse_args()

    if args.day == "auto":
        # 20:00 切日：now + 4h 的日期就是这个「新闻日」
        args.day = (datetime.now(TZ) + timedelta(hours=4)).strftime("%Y-%m-%d")
    os.makedirs(args.outdir, exist_ok=True)
    path = os.path.join(args.outdir, args.day + ".json")
    merged = load_old(path)

    shard_files = sorted(glob.glob(os.path.join(args.shards, "*.json")))
    print("分片 %d 个" % len(shard_files))

    per_source = {}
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
            if not cid:
                continue
            merged[cid] = merge_item(merged.get(cid), it)
        print("  合入 %-8s %4d 条" % (src, len(items)))

    items = sorted(merged.values(), key=lambda x: -(x.get("pub_ts") or 0))
    payload = {
        "day": args.day,
        "window": ["%s 20:00" % (datetime.strptime(args.day, "%Y-%m-%d")
                                 - timedelta(days=1)).strftime("%Y-%m-%d"),
                   "%s 20:00" % args.day],
        "generated_at": datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(items),
        "items": items,
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)

    # 质量报告：按平台统计（用本轮分片 + 全量库里的该平台条目）
    summary = {"day": args.day, "generated_at": payload["generated_at"],
               "total": len(items), "platforms": {}, "broken": []}
    for src in ORDER:
        pool = [x for x in items if x.get("cont_id") and (
            (src == "thepaper" and str(x["cont_id"]).isdigit())
            or str(x["cont_id"]).startswith(src + ":"))]
        q = quality(pool)
        name = name_of(src, per_source)
        q["name"] = name
        if (per_source.get(src) or {}).get("error"):
            q["error"] = per_source[src]["error"]
        summary["platforms"][src] = q
        if q["broken"]:
            summary["broken"].append(src)

    with open(os.path.join(args.outdir, args.day + ".summary.json"), "w",
              encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)

    # 人读版
    lines = ["# %s 新闻汇总" % args.day,
             "",
             "窗口 20:00 切日 · 共 %d 条 · 生成于 %s" % (len(items), payload["generated_at"]),
             ""]
    for src in ORDER:
        pool = [x for x in items if x.get("cont_id") and (
            (src == "thepaper" and str(x["cont_id"]).isdigit())
            or str(x["cont_id"]).startswith(src + ":"))]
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
    with open(os.path.join(args.outdir, args.day + ".md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    print("总 %d 条 -> %s" % (len(items), path))
    if summary["broken"]:
        print("质量异常平台：%s" % ", ".join(summary["broken"]))


if __name__ == "__main__":
    main()
