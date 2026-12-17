"""看门狗：检查最近几天各家是否长期 0 条，异常时开 GitHub Issue。

判定原则（不用条数阈值，避免误报）：
    1. 同一家连续 N 天 0 条 —— 默认 2 天，低频源（南方周末）4 天
    2. 当天 11 家全部 0 条 —— 必然异常
    3. 当天所有平台都 broken（解析全废）

用法：
    python watchdog.py --outdir out --repo owner/repo
环境变量：GITHUB_TOKEN（Actions 自动提供）
"""
import argparse
import glob
import json
import os
import urllib.parse
import urllib.request

SLOW_SOURCES = {"nfzm": 4}      # 低频源放宽
DEFAULT_DAYS = 2


def load_summaries(outdir, limit=10):
    files = sorted(glob.glob(os.path.join(outdir, "*.summary.json")))[-limit:]
    out = []
    for p in files:
        try:
            with open(p, encoding="utf-8") as f:
                out.append(json.load(f))
        except Exception:                       # noqa: BLE001
            continue
    return out


def create_issue(token, repo, title, body):
    base = "https://api.github.com/repos/" + repo + "/issues"
    headers = {"Authorization": "token " + token,
               "User-Agent": "watchdog",
               "Accept": "application/vnd.github+json"}

    # 已有同名开着的 issue 就不重复开
    try:
        q = urllib.parse.urlencode({"state": "open", "per_page": 30})
        req = urllib.request.Request(base + "?" + q, headers=headers)
        with urllib.request.urlopen(req, timeout=20) as r:
            for it in json.load(r):
                if it.get("title") == title:
                    print("已有同类 issue，跳过：" + title)
                    return False
    except Exception as exc:                    # noqa: BLE001
        print("查询 issue 失败（继续尝试创建）：%s" % exc)

    data = json.dumps({"title": title, "body": body,
                       "labels": ["watchdog"]}).encode("utf-8")
    req = urllib.request.Request(base, data=data, method="POST",
                                 headers=dict(headers, **{"Content-Type": "application/json"}))
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            print("已创建 issue：%s" % title)
            return True
    except Exception as exc:                    # noqa: BLE001
        print("创建 issue 失败：%s" % exc)
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--outdir", default="out")
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    ap.add_argument("--dry", action="store_true")
    args = ap.parse_args()

    token = os.environ.get("GITHUB_TOKEN", "")
    sums = load_summaries(args.outdir)
    if not sums:
        print("没有 summary 文件，跳过")
        return 0

    latest = sums[-1]
    day = latest.get("day", "?")
    problems = []

    if latest.get("total", 0) == 0:
        problems.append("当天 11 家全部 0 条（日期 %s）" % day)

    all_broken = latest.get("platforms") and all(
        v.get("broken") for v in latest["platforms"].values() if v.get("count", 0) > 0)
    if all_broken:
        problems.append("当天所有平台解析异常（标题/链接缺失率过高）")

    # 连续 N 天为 0
    for src, meta in (latest.get("platforms") or {}).items():
        need = SLOW_SOURCES.get(src, DEFAULT_DAYS)
        tail = sums[-need:]
        if len(tail) < need:
            continue
        if all((s.get("platforms", {}).get(src, {}).get("count", 0) == 0) for s in tail):
            problems.append("%s（%s）连续 %d 天 0 条"
                            % (meta.get("name", src), src, need))

    if not problems:
        print("看门狗：一切正常（%s，%d 条）" % (day, latest.get("total", 0)))
        return 0

    title = "数据异常 %s：%s" % (day, problems[0][:40])
    body = "自动检查发现以下问题：\n\n" + "\n".join("- " + p for p in problems)
    body += "\n\n---\n由 watchdog.py 自动生成。"
    print("发现 %d 个问题：" % len(problems))
    for p in problems:
        print("  - " + p)
    if args.dry or not token or not args.repo:
        print("（dry-run 或缺 token/repo，不创建 issue）")
        return 0
    create_issue(token, args.repo, title, body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
