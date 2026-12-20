"""开工自检：看一眼云端今天这份数据有多旧。

用法：
    python check_fresh.py            # 阈值 3 小时
    python check_fresh.py --hours 5  # 自定义阈值
    python check_fresh.py --quiet    # 只输出异常，正常时不说话

设计原则：
    * 永远返回 0，绝不阻塞工作台启动
    * 联网失败就静默跳过
    * 数据太旧时顺手向 Cloudflare Worker 发一次补抓信号（不等待结果）
"""
import argparse
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=8))
REPO = "Shirley-c/nbd-radar-gha"
WORKER = "https://nbd-radar-cron.1928136467.workers.dev"
URLS = [
    "https://raw.githubusercontent.com/{repo}/main/out/{day}.summary.json",
    "https://cdn.jsdelivr.net/gh/{repo}@main/out/{day}.summary.json",
]
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) doubao-healthcheck/1.0"

GREEN, YELLOW, RED, GRAY, RESET = "\033[92m", "\033[93m", "\033[91m", "\033[90m", "\033[0m"


def _enable_ansi():
    if os.name != "nt":
        return
    try:
        import ctypes
        k = ctypes.windll.kernel32
        h = k.GetStdHandle(-11)
        mode = ctypes.c_ulong()
        if k.GetConsoleMode(h, ctypes.byref(mode)):
            k.SetConsoleMode(h, mode.value | 0x0004)
    except Exception:                                   # noqa: BLE001
        pass


def candidate_days():
    """要看哪几份来判断新鲜度。

    现在 sync_today 按自然日取文件，所以「今天这份」过了 20:00 就定稿不再更新，
    继续拿它算新鲜度会在每晚 23 点后误报。20:00 之后把次日那份也纳入，
    取两份里生成时间最新的那个来判定。"""
    now = datetime.now(TZ)
    days = [now.strftime("%Y-%m-%d")]
    if now.hour >= 20:
        days.append((now + timedelta(days=1)).strftime("%Y-%m-%d"))
    return days


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read()


def fetch_summary(day):
    for tpl in URLS:
        url = tpl.format(repo=REPO, day=day)
        try:
            return json.loads(get(url).decode("utf-8")), url
        except Exception:                               # noqa: BLE001
            continue
    return None, ""


def kick():
    """向 Worker 发一次补抓信号；返回 (ok, msg)。"""
    try:
        body = get(WORKER).decode("utf-8", "replace").strip()
    except Exception as exc:                            # noqa: BLE001
        return False, "连不上 Worker（%s）" % str(exc)[:60]
    if body.startswith("OK"):
        return True, "补抓信号已发出"
    return False, "Worker 返回：%s" % body[:80]


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=3.0)
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--no-kick", action="store_true", help="只检查，不自动补抓")
    args = ap.parse_args(argv)

    _enable_ansi()
    now = datetime.now(TZ)

    # 在候选日期里挑「生成时间最新」的那份来判定新鲜度
    day, data, stamp = "", None, ""
    for d in candidate_days():
        got, _ = fetch_summary(d)
        if not got:
            continue
        st = (got.get("generated_at") or "").strip()
        if data is None or st > stamp:
            day, data, stamp = d, got, st

    if data is None:
        print("%s[体检] 跳过：云端还没拿到今天的汇总（可能刚过 20:00，尚未生成）%s"
              % (GRAY, RESET))
        return 0

    try:
        gen = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
    except Exception:                                   # noqa: BLE001
        print("%s[体检] 跳过：汇总里的时间看不懂（%s）%s" % (GRAY, stamp or "空", RESET))
        return 0

    age_h = (now - gen).total_seconds() / 3600.0
    count = data.get("count", 0)
    broken = [k for k, v in (data.get("platforms") or {}).items() if v.get("broken")]

    if age_h < args.hours:
        if not args.quiet:
            tail = "；有平台异常：" + "/".join(broken) if broken else ""
            print("%s[体检] 数据新鲜：%s（%s 这卷）生成，%.1f 小时前，%d 条%s%s"
                  % (GREEN, gen.strftime("%H:%M:%S"), day, age_h, count, tail, RESET))
        return 0

    print("%s[体检] ⚠ 数据偏旧：%s 这卷最后生成于 %s，已经 %.1f 小时没更新了%s"
          % (RED, day, gen.strftime("%m-%d %H:%M:%S"), age_h, RESET))
    if broken:
        print("%s         另：这些平台本轮异常 %s%s" % (YELLOW, "/".join(broken), RESET))

    if args.no_kick:
        print("%s         已发现异常，请手动补一轮：%s%s" % (YELLOW, WORKER, RESET))
        return 0

    ok, msg = kick()
    if ok:
        print("%s         %s，约 6~8 分钟后才有新数据%s" % (YELLOW, msg, RESET))
        print("%s         先用现在这份开工；过一会儿重开本窗口会自动同步到最新%s"
              % (GRAY, RESET))
    else:
        print("%s         补抓没发出去：%s%s" % (RED, msg, RESET))
        print("%s         可以把这行截图给我，多半是 Cloudflare 里的令牌需要换%s"
              % (GRAY, RESET))
    return 0


if __name__ == "__main__":
    sys.exit(main())
