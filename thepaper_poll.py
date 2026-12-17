#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
澎湃新闻全量抓取器 —— 覆盖 RSSHub /thepaper 命名空间下 9 个入口

  1. sidebar/editorHandpicked         要闻精选   （覆盖约 3 小时，须 1.5h 轮询）
  2. sidebar/hotNews                  澎湃热榜   （覆盖约 21 小时）
  3. sidebar/morningEveningNews       早晚报
  4. sidebar/financialInformationNews 澎湃快讯
  5. featured                         首页头条   （覆盖约 5.5 小时）
  6. channel/<id>                     频道 11 个（另有 2 个已失效）
  7. list/<id>                        栏目 70+（默认只开骨干，--all-lists 全开）
  8. user/<pphId>                     澎湃号（需自己填 pphId）
  9. gov/<pphId>                      政务号（需自己填 pphId）

取数线路（重要，和 RSSHub 原版不同）
- 列表/频道/澎湃号/政务号：走 api.thepaper.cn 的 JSON 接口，不解析页面，最稳
- 侧边栏四个板块：走 cache.thepaper.cn，一次请求拿全部四个板块
- 正文：走 www.thepaper.cn 桌面版 newsDetail_forward_{contId}，手机版被封时它通常还活着
- 首页头条：优先手机版首页，失败降级到桌面版首页，再降级到桌面版要闻频道页

设计要点
- SQLite 单文件入库，cont_id 主键去重；一篇出现在多个入口只存一份，来源记在 sources
- 每个入口有独立最小间隔，没到点自动跳过，避免无意义请求
- 只给"新出现的条目"抓正文，老条目不再重复抓
- 正文与摘要来自同一个详情页，一次请求两者都存（摘要是澎湃编辑写的导语，约 80 字）
- 全局限速 + 403 自动重试 + 单域名熔断（连续被封就本轮跳过该域名，不再硬刚）
- 纯标准库，无需 pip install

实测的限流红线（重要）
- api.thepaper.cn / cache.thepaper.cn：跑了 25 个入口、40 多次请求，没有被拦过
- m.thepaper.cn / www.thepaper.cn 的 HTML 页面：连续 5～8 个请求就会 403，并且封禁持续
  10 分钟以上，越撞越久。所以正文走"慢速 + 熔断 + 断点续抓"：默认 10 秒一条，
  被拦就本轮停止，下次 --repair 接着补，不会重复抓已有正文
- 结论：标题列表可以随便跑；正文一天只有几十条的量，别指望一次抓完 300 条

常用命令
  python thepaper_poll.py                      # 按节流跑一轮（挂计划任务用这个）
  python thepaper_poll.py --force              # 忽略节流，强制全跑
  python thepaper_poll.py --hours 24           # 打印最近 24 小时条目
  python thepaper_poll.py --hours 24 --json today.json
  python thepaper_poll.py --only 要闻精选,热榜,频道·财经,栏目·中国政库
  python thepaper_poll.py --all-lists          # 栏目 70+ 全打开
  python thepaper_poll.py --user 4221423 --gov 63850
  python thepaper_poll.py --delay 1.0          # 放慢节奏（被限流时用）
  python thepaper_poll.py --repair             # 给缺正文/摘要的条目补抓
  python thepaper_poll.py --repair --summary-only --body-budget 40
                                               # 只补摘要，给频道/栏目条目用
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

CN = timezone(timedelta(hours=8))
DEFAULT_DB = Path(__file__).with_name("thepaper.db")

MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
DESKTOP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
NEXT_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)

DELAY = 0.8                 # JSON 接口的请求间隔（api / cache 域名，宽松）
PAGE_DELAY = 10.0           # HTML 页面（m / www）的请求间隔，这两个域名有 WAF
BLOCKED: dict[str, float] = {}   # 域名 -> 熔断到期时间戳
_LOCK = threading.Lock()
_NEXT_SLOT: dict[str, float] = {}
PAGE_HOSTS = {"m.thepaper.cn", "www.thepaper.cn"}


def _throttle(url):
    """按域名分桶限速：接口 0.8s 一个，页面 4s 一个，多线程共用。"""
    host = _host(url)
    gap = PAGE_DELAY if host in PAGE_HOSTS else DELAY
    with _LOCK:
        now = time.time()
        wait = _NEXT_SLOT.get(host, 0.0) - now
        if wait > 0:
            time.sleep(wait)
            now = time.time()
        _NEXT_SLOT[host] = now + gap + random.uniform(0, gap * 0.3)


# ---------------------------------------------------------------- HTTP 底座

def _host(url):
    m = re.match(r"https?://([^/]+)", url)
    return m.group(1) if m else url


def _once(url, data, timeout, mobile):
    if _host(url) in BLOCKED:
        if time.time() < BLOCKED[_host(url)]:
            raise RuntimeError(f"{_host(url)} 本轮已熔断，跳过")
        del BLOCKED[_host(url)]
    headers = {
        "User-Agent": MOBILE_UA if mobile else DESKTOP_UA,
        "Referer": "https://m.thepaper.cn/" if mobile else "https://www.thepaper.cn/",
        "Accept": "*/*",
    }
    if mobile:
        headers["Cookie"] = "blackAndWhiteMode=0; redTops=0;"
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json;charset=UTF-8"
        headers["Origin"] = "https://m.thepaper.cn" if mobile else "https://www.thepaper.cn"
    _throttle(url)
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def fetch(url, data=None, timeout=25, mobile=True, retries=2):
    """带重试与熔断的请求：403/超时重试一次，仍失败则本域名熔断 10 分钟。"""
    last = None
    for attempt in range(retries + 1):
        try:
            return _once(url, data, timeout, mobile)
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code in (403, 429):
                if attempt >= retries:
                    BLOCKED[_host(url)] = time.time() + 600
                    raise RuntimeError(f"{exc.code} 被限流，本域名暂停 10 分钟") from exc
                time.sleep(4 * (attempt + 1))
            elif exc.code >= 500:
                time.sleep(2)
            else:
                raise
        except (urllib.error.URLError, TimeoutError) as exc:
            last = exc
            if attempt >= retries:
                raise RuntimeError(f"连接失败：{exc}") from exc
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(str(last))


def get_json(url, **kw):
    return json.loads(fetch(url, **kw))


def post_json(url, payload, **kw):
    return json.loads(fetch(url, data=payload, **kw))


def get_html(url, **kw):
    return fetch(url, **kw)


def next_data(html):
    m = NEXT_RE.search(html)
    if not m:
        raise RuntimeError("页面里没有 __NEXT_DATA__（改版或被拦）")
    return json.loads(m.group(1))


def to_text(html):
    if not html:
        return ""
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S)
    s = re.sub(r"<br\s*/?>|</p>|</div>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = (s.replace("&nbsp;", " ").replace("&amp;", "&").replace("&quot;", '"')
          .replace("&lt;", "<").replace("&gt;", ">").replace("&#39;", "'"))
    s = re.sub(r"[ \t\u3000]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n", s).strip()


def ts_of(value):
    if value in (None, ""):
        return None
    try:
        n = int(float(value))
    except (TypeError, ValueError):
        return None
    if n > 10 ** 11:
        n //= 1000
    return n if n > 10 ** 9 else None


def fmt(ts):
    return datetime.fromtimestamp(ts, CN).strftime("%Y-%m-%d %H:%M") if ts else "-"


# ---------------------------------------------------------------- 归一化

def norm(item, source, source_name):
    author = ""
    ai = item.get("authorInfo") or item.get("author") or {}
    if isinstance(ai, dict):
        author = ai.get("sname") or ai.get("name") or ""
    elif isinstance(ai, str):
        author = ai
    cid = str(item.get("contId") or "").strip()
    link = (item.get("link") or "").strip()
    return {
        "cont_id": cid,
        "title": (item.get("name") or item.get("title") or "").strip(),
        "url": link or f"https://www.thepaper.cn/newsDetail_forward_{cid}",
        "external": bool(link),
        "pub_ts": ts_of(item.get("pubTimeLong") or item.get("pubTime") or item.get("publishTime")),
        "author": author,
        "source": source,
        "source_name": source_name,
    }


# ---------------------------------------------------------------- 各入口

def fetch_sidebar(sec, label, cache={}):
    """一次请求拿到四个板块，同轮内复用。"""
    if "data" not in cache:
        cache["data"] = get_json("https://cache.thepaper.cn/contentapi/wwwIndex/rightSidebar")
    lst = (cache["data"].get("data") or {}).get(sec) or []
    return [norm(i, f"sidebar/{sec}", label) for i in lst if i.get("contId")]


FEED_URL = "https://api.thepaper.cn/contentapi/nodeCont/getByChannelId"
SEED_URL = "https://api.thepaper.cn/contentapi/wwwIndex/recommendNews"
META_URL = "https://api.thepaper.cn/contentapi/cont/detail/{cid}"


def _seed():
    """首页 recommendNews：一次请求拿到焦点区素材，也是推荐流的入参种子。"""
    r = post_json(SEED_URL, {})
    return r.get("data") or {}


def fetch_focus(label, seed=None):
    """首页焦点区：recommendTxt（头条大图 + 两行文字链）+ listRecommendIds（右侧四条）。
    外链稿（link 非空）跳过，因为正文拿不到。"""
    d = seed or _seed()
    out, ids = [], []
    for row in d.get("recommendTxt") or []:
        for it in (row if isinstance(row, list) else [row]):
            if not isinstance(it, dict):
                continue
            n = norm(it, "focus", label)
            if n["cont_id"] and n["title"]:
                out.append(n)
    ids += [str(x) for x in (d.get("listRecommendIds") or [])]
    # 右侧四条只给了 id，补一次元数据换标题
    for cid in ids:
        try:
            m = get_json(META_URL.format(cid=cid)).get("data") or {}
            cd = m.get("contentDetail") or m
            if not cd.get("name"):
                continue
            out.append(norm({"contId": cid, "name": cd.get("name"),
                             "pubTime": cd.get("publishTime") or cd.get("pubTime"),
                             "pubTimeLong": cd.get("pubTimeLong"),
                             "author": {"name": cd.get("author") or ""}}, "focus", label))
        except Exception:               # noqa: BLE001
            continue
        time.sleep(0.3)
    if not out:
        raise RuntimeError("焦点区为空")
    return out


def fetch_featured(label, max_pages=14, hours=26, seed=None):
    """首页「推荐」信息流（= 要闻）：
    POST nodeCont/getByChannelId，channelId 留空 + 种子里的 excludeContIds/listRecommendIds，
    翻页靠上一页返回的 startTime + 递增 pageNum。按 pubTime 到点即停。"""
    d = seed or _seed()
    excl = d.get("excludeContIds") or []
    rec = d.get("listRecommendIds") or []
    cutoff = int(time.time()) - hours * 3600
    out, seen, start = [], set(), ""
    for page in range(1, max_pages + 1):
        body = {"channelId": "", "excludeContIds": excl, "listRecommendIds": rec,
                "pageSize": 20, "startTime": start}
        if page > 1:
            body["pageNum"] = page
        r = post_json(FEED_URL, body)
        dd = r.get("data") or {}
        lst = dd.get("list") or []
        if not lst:
            break
        oldest = None
        for it in lst:
            n = norm(it, "featured", label)
            if not n["cont_id"] or not n["title"]:
                continue
            if n["pub_ts"] and (oldest is None or n["pub_ts"] < oldest):
                oldest = n["pub_ts"]
            if n["cont_id"] not in seen:
                seen.add(n["cont_id"])
                out.append(n)
        start = str(dd.get("startTime") or "")
        if not dd.get("hasNext") or not start:
            break
        if oldest and oldest < cutoff:
            break
        time.sleep(0.8)
    if not out:
        raise RuntimeError("推荐流为空")
    return out


def fetch_channel(cid, label):
    r = post_json("https://api.thepaper.cn/contentapi/nodeCont/getByChannelId",
                  {"channelId": str(cid)})
    lst = (r.get("data") or {}).get("list") or []
    if not lst:
        raise RuntimeError(f"频道 {cid} 无数据（{r.get('desc') or r.get('code')}）")
    return [norm(i, f"channel/{cid}", label) for i in lst if i.get("contId")]


def fetch_list(nid, label):
    """栏目：走 API getByNodeIdPortal，不解析页面。要闻 25949 会返回 code 10000。"""
    r = post_json("https://api.thepaper.cn/contentapi/nodeCont/getByNodeIdPortal",
                  {"nodeId": str(nid), "pageNum": 1, "pageSize": 20})
    if r.get("code") not in (200, 0, None):
        raise RuntimeError(f"接口 {r.get('code')} {r.get('desc') or ''}".strip())
    lst = (r.get("data") or {}).get("list") or []
    if not lst:
        raise RuntimeError("列表为空（nodeId 可能已失效）")
    return [norm(i, f"list/{nid}", label) for i in lst if i.get("contId")]


def fetch_pph(pph_id, kind, label):
    api = "gov" if kind == "gov" else "user"
    payload = ({"pageNum": 1, "pageSize": 20, "pphId": str(pph_id)} if kind == "gov"
               else {"pageSize": 20, "pageNum": 1, "contType": 0,
                     "excludeContIds": [], "pphId": str(pph_id), "startTime": 0})
    r = post_json(f"https://api.thepaper.cn/contentapi/cont/pph/{api}", payload)
    lst = (r.get("data") or {}).get("list") or []
    if not lst:
        raise RuntimeError(f"{label} 无数据（pphId 可能不对）")
    return [norm(i, f"{kind}/{pph_id}", label) for i in lst if i.get("contId")]


# ---------------------------------------------------------------- 正文

def fetch_body(cont_id):
    """返回 (正文, 摘要, 是否视频, 是否有 AI 语音, 语音地址)。
    摘要和正文在同一个详情页里，一次请求两者都拿，不额外花钱。"""
    html, err = None, None
    for mobile in (False, True):
        try:
            base = "https://m.thepaper.cn" if mobile else "https://www.thepaper.cn"
            html = get_html(f"{base}/newsDetail_forward_{cont_id}", mobile=mobile)
            break
        except Exception as exc:        # noqa: BLE001
            err = exc
    if html is None:
        raise RuntimeError(str(err)[:120])

    dd = next_data(html)["props"]["pageProps"].get("detailData") or {}
    cd = dd.get("contentDetail") or dd.get("liveDetail") or {}
    summary = cd.get("summary") or cd.get("desc") or ""
    desc = cd.get("content") or summary
    if cd.get("videos") or dd.get("contType") in (3, "3"):
        desc += cd.get("summary") or ""      # 视频稿正文只有 <video>，补摘要
    voice = cd.get("voiceInfo") or {}
    return (to_text(desc), to_text(summary), bool(cd.get("videos")),
            bool(voice.get("isHaveVoice")), voice.get("voiceUrl") or "")


# ---------------------------------------------------------------- 入口清单

# 侧边栏：(板块 id, 名称, 间隔小时)。间隔 ≈ 单次覆盖时长的一半。
SIDEBAR_SECTIONS = [
    # 澎湃热榜：cache 接口一次拿全，覆盖约 21 小时，6 小时轮询足够
    ("hotNews", "澎湃热榜", 6),
]

# 频道：对齐客户端首页前九个频道（m.thepaper.cn 的 appProps.menu.channelList）
# 要闻 25949 的频道接口返回"频道不存在"，改由 featured 提供
CHANNELS = [
    (143064, "精选", 3), (122908, "国际", 3), (25950, "时事", 2),
    (25951, "财经", 2), (168156, "地球", 6), (25952, "思想", 6),
    (-21, "体育", 6), (119908, "科技", 3),
]

# 骨干栏目：更新快、和"24 小时发生了什么"直接相关
LIST_CORE = [
    (25462, "中国政库", 4), (25428, "直击现场", 4), (25427, "澎湃人物", 6),
    (25422, "浦江头条", 6), (25426, "法治中国", 6), (25429, "澎湃国际", 6),
    (25635, "美数课", 12), (25444, "社论", 12), (27224, "澎湃评论", 12),
]

# 已知失效：25990 澎湃联播（接口返回 10000 请求无效）、25949 要闻（接口返回 10000）

# 其余栏目：--all-lists 时一起打开
LIST_REST = [
    (26912, "上直播", 24), (26913, "七环视频", 24), (26965, "温度计", 24),
    (26908, "一级视场", 24), (27260, "World 湃", 24), (26907, "湃客科技", 24),
    (33168, "纪录湃", 24), (26911, "围观", 24), (26918, "@所有人", 24),
    (26906, "大都会", 24), (26909, "追光灯", 24), (26910, "运动装", 24),
    (26914, "健寻记", 24), (82188, "AI 播报", 24), (89035, "眼界", 24),
    (92278, "关键帧", 24), (90069, "战疫", 24), (25488, "中南海", 24),
    (97924, "初心之路", 24), (25489, "舆论场", 24), (25490, "打虎记", 24),
    (25423, "人事风向", 24), (25424, "一号专案", 24), (25463, "港台来信", 24),
    (25491, "长三角政商", 24), (68750, "公益湃", 24), (27604, "暖闻", 24),
    (25464, "澎湃质量报告", 24), (25425, "绿政公署", 24), (25481, "外交学人", 24),
    (25430, "澎湃防务", 24), (25678, "唐人街", 24), (25487, "教育家", 24),
    (25634, "全景现场", 24), (25600, "快看", 24), (25434, "10% 公司", 24),
    (25436, "能见度", 24), (25433, "地产界", 24), (25438, "财经上下游", 24),
    (25435, "金改实验室", 24), (25437, "牛市点线面", 24), (119963, "IPO 最前线", 24),
    (25485, "澎湃商学院", 24), (25432, "自贸区连线", 24), (37978, "进博会在线", 24),
    (27392, "政务", 24), (77286, "媒体", 24), (27234, "科学湃", 24),
    (119445, "生命科学", 24), (119447, "未来 2%", 24), (119446, "元宇宙观察", 24),
    (119448, "科创 101", 24), (119449, "科学城邦", 24), (26525, "思想湃", 24),
    (26878, "上海书评", 24), (25483, "思想市场", 24), (25457, "私家历史", 24),
    (25574, "翻书党", 24), (25455, "艺术评论", 24), (26937, "古代艺术", 24),
    (25450, "文化课", 24), (25482, "逝者", 24), (25536, "专栏", 24),
    (26506, "异次元", 24), (97313, "海平面", 24), (103076, "一问三知", 24),
    (25445, "澎湃研究所", 24), (25446, "全球智库", 24), (26915, "城市漫步", 24),
    (25456, "市政厅", 24), (104191, "世界会客厅", 24), (25448, "有戏", 24),
    (26609, "文艺范", 24), (25942, "身体", 24), (26015, "私・奔", 24),
    (25599, "运动家", 24), (25842, "私家地理", 24), (80623, "非常品", 24),
    (26862, "楼市", 24), (25769, "生活方式", 24), (26173, "视界", 24),
    (26202, "亲子学堂", 24), (26404, "赢家", 24), (26490, "汽车圈", 24),
    (115327, "IP SH", 24), (117340, "酒业", 24),
]


def build_jobs(args):
    jobs = []
    # 首页三块：焦点区 + 推荐流共用一次 recommendNews 种子
    seed_cache = {}

    def seed():
        if "v" not in seed_cache:
            seed_cache["v"] = _seed()
        return seed_cache["v"]

    jobs.append(("focus", "焦点区", 1.5, lambda: fetch_focus("焦点区", seed())))
    jobs.append(("featured", "要闻·推荐流", 1.5, lambda: fetch_featured("要闻·推荐流", seed=seed())))
    for sec, label, gap in SIDEBAR_SECTIONS:
        jobs.append((f"sidebar/{sec}", label, gap,
                     lambda s=sec, l=label: fetch_sidebar(s, l)))
    for cid, name, gap in CHANNELS:
        jobs.append((f"channel/{cid}", f"频道·{name}", gap,
                     lambda c=cid, n=name: fetch_channel(c, f"频道·{n}")))
    for nid, name, gap in LIST_CORE + (LIST_REST if args.all_lists else []):
        jobs.append((f"list/{nid}", f"栏目·{name}", gap,
                     lambda i=nid, n=name: fetch_list(i, f"栏目·{n}")))
    for pph in args.user or []:
        jobs.append((f"user/{pph}", f"澎湃号·{pph}", args.pph_gap,
                     lambda p=pph: fetch_pph(p, "user", f"澎湃号·{p}")))
    for pph in args.gov or []:
        jobs.append((f"gov/{pph}", f"政务号·{pph}", args.pph_gap,
                     lambda p=pph: fetch_pph(p, "gov", f"政务号·{p}")))
    return jobs


# ---------------------------------------------------------------- 存储

SCHEMA = """
CREATE TABLE IF NOT EXISTS items(
    cont_id    TEXT PRIMARY KEY,
    title      TEXT,
    url        TEXT,
    pub_ts     INTEGER,
    author     TEXT,
    sources    TEXT,
    body       TEXT,
    body_len   INTEGER DEFAULT 0,
    summary    TEXT,
    summary_len INTEGER DEFAULT 0,
    is_video   INTEGER DEFAULT 0,
    has_voice  INTEGER DEFAULT 0,
    voice_url  TEXT,
    body_tries INTEGER DEFAULT 0,
    first_seen INTEGER,
    last_seen  INTEGER,
    is_external INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_pub ON items(pub_ts DESC);
CREATE TABLE IF NOT EXISTS state(
    key      TEXT PRIMARY KEY,
    last_run INTEGER,
    last_got INTEGER,
    last_new INTEGER,
    last_err TEXT
);
CREATE TABLE IF NOT EXISTS runs(
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    key    TEXT, label TEXT, ts INTEGER,
    got    INTEGER, new INTEGER, ok INTEGER, err TEXT
);
-- 记录每个入口"原始返回顺序"，用于和浏览器页面逐条对齐
CREATE TABLE IF NOT EXISTS orders(
    cont_id TEXT,
    source  TEXT,
    seq     INTEGER,
    ts      INTEGER,
    PRIMARY KEY(cont_id, source)
);
"""


def open_db(path):
    conn = sqlite3.connect(str(path), timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    # 老库/新库统一升级：补 summary 与榜单指标列（幂等，缺什么补什么）
    # 说明：jm / kr 的 UPDATE 语句直接用 hot_num、peak_hot，此前只靠主库已有列，
    #       换到任何干净数据库（云函数、CI、新机器）都会报 no such column。
    cols = {r[1] for r in conn.execute("PRAGMA table_info(items)")}
    for col, ddl in (
        ("summary", "TEXT"),
        ("summary_len", "INTEGER DEFAULT 0"),
        ("is_external", "INTEGER DEFAULT 0"),
        ("hot_num", "INTEGER DEFAULT 0"),
        ("band_label", "TEXT DEFAULT ''"),
        ("band_pos", "INTEGER DEFAULT 0"),
        ("peak_hot", "INTEGER DEFAULT 0"),
        ("first_board_ts", "INTEGER DEFAULT 0"),
    ):
        if col not in cols:
            conn.execute(f"ALTER TABLE items ADD COLUMN {col} {ddl}")
    conn.commit()
    return conn


def last_run(conn, key):
    row = conn.execute("SELECT last_run FROM state WHERE key=?", (key,)).fetchone()
    return row[0] if row and row[0] else 0


def save_items(conn, items, workers=4, want_body=True, body_budget=None):
    now = int(time.time())
    new_ids = []
    for seq, it in enumerate(items):
        if not it["cont_id"]:
            continue
        conn.execute(
            "INSERT INTO orders(cont_id,source,seq,ts) VALUES(?,?,?,?)"
            " ON CONFLICT(cont_id,source) DO UPDATE SET seq=excluded.seq, ts=excluded.ts",
            (it["cont_id"], it["source"], seq, now))
        row = conn.execute("SELECT sources FROM items WHERE cont_id=?",
                           (it["cont_id"],)).fetchone()
        if row:
            srcs = set((row[0] or "").split(",")) - {""}
            srcs.add(it["source"])
            conn.execute("UPDATE items SET sources=?, last_seen=? WHERE cont_id=?",
                         (",".join(sorted(srcs)), now, it["cont_id"]))
        else:
            conn.execute(
                "INSERT INTO items(cont_id,title,url,pub_ts,author,sources,first_seen,"
                "last_seen,is_external) VALUES(?,?,?,?,?,?,?,?,?)",
                (it["cont_id"], it["title"], it["url"], it["pub_ts"], it["author"],
                 it["source"], now, now, 1 if it.get("external") else 0))
            if not it.get("external"):
                new_ids.append(it["cont_id"])
    conn.commit()

    if want_body and new_ids:
        todo = new_ids[:body_budget] if body_budget else new_ids

        def work(cid):
            try:
                txt, summ, vid, voice, vurl = fetch_body(cid)
                return cid, txt, summ, vid, voice, vurl, None
            except Exception as exc:            # noqa: BLE001
                return cid, "", "", False, False, "", str(exc)[:120]

        with ThreadPoolExecutor(max_workers=workers) as ex:
            for cid, txt, summ, vid, voice, vurl, err in ex.map(work, todo):
                conn.execute(
                    "UPDATE items SET body=?, body_len=?, summary=?, summary_len=?,"
                    " is_video=?, has_voice=?, voice_url=?, body_tries=body_tries+1"
                    " WHERE cont_id=?",
                    (txt or None, len(txt or ""), summ or None, len(summ or ""),
                     int(vid), int(voice), vurl or None, cid))
        conn.commit()
    return len(items), len(new_ids)


# ---------------------------------------------------------------- 主流程

def need_body(key, args):
    """正文只给"要紧"的入口抓：侧边栏四板块、首页头条、澎湃号、政务号。
    频道和栏目默认只存标题（一天两百条，正文抓不起），需要时加 --body-all。"""
    if args.no_body:
        return False
    if args.body_all:
        return True
    return key.startswith(("sidebar/", "user/", "gov/")) or key == "featured"


def run_once(args):
    conn = open_db(args.db)
    jobs = build_jobs(args)
    if args.only:
        keep = [s.strip() for s in args.only.split(",") if s.strip()]
        jobs = [j for j in jobs if any(k in j[0] or k in j[1] for k in keep)]
    now = time.time()
    rows, t0 = [], time.time()

    for key, label, gap, fn in jobs:
        if not args.force and now - last_run(conn, key) < gap * 3600:
            rows.append((label, "-", "-", "未到间隔，跳过"))
            continue
        try:
            items = fn()
            got, new = save_items(conn, items, workers=args.workers,
                                  want_body=need_body(key, args),
                                  body_budget=args.body_budget)
            conn.execute(
                "INSERT INTO state(key,last_run,last_got,last_new,last_err)"
                " VALUES(?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET"
                " last_run=?,last_got=?,last_new=?,last_err=''",
                (key, int(now), got, new, "", int(now), got, new))
            conn.execute("INSERT INTO runs(key,label,ts,got,new,ok,err) VALUES(?,?,?,?,?,1,'')",
                         (key, label, int(now), got, new))
            conn.commit()
            span = [i["pub_ts"] for i in items if i["pub_ts"]]
            note = f"{fmt(min(span))} → {fmt(max(span))}" if span else "无时间"
            rows.append((label, got, new, note))
        except Exception as exc:                # noqa: BLE001
            msg = str(exc)[:150]
            conn.execute("INSERT INTO runs(key,label,ts,got,new,ok,err) VALUES(?,?,?,?,?,0,?)",
                         (key, label, int(now), 0, 0, msg))
            conn.execute(
                "INSERT INTO state(key,last_run,last_got,last_new,last_err) VALUES(?,?,?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET last_err=?",
                (key, int(now), 0, 0, msg, msg))
            conn.commit()
            rows.append((label, 0, 0, f"失败：{msg[:70]}"))

    total = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    print(f"本轮 {len(jobs)} 个入口，耗时 {time.time() - t0:.1f}s，库内共 {total} 条")
    print(f"{'入口':<26}{'条数':>5}{'新增':>5}  状态 / 时间跨度")
    print("-" * 80)
    for label, got, new, note in rows:
        print(f"{label:<26}{str(got):>5}{str(new):>5}  {note}")
    if BLOCKED:
        print("\n熔断中的域名：" + "、".join(f"{h}（{int(t - time.time())}s）" for h, t in BLOCKED.items()))
    conn.close()


def show(args):
    conn = open_db(args.db)
    since = int((datetime.now(CN) - timedelta(hours=args.hours)).timestamp())
    rows = conn.execute(
        "SELECT cont_id,title,pub_ts,author,sources,body_len,summary_len FROM items"
        " WHERE pub_ts>=? ORDER BY pub_ts DESC", (since,)).fetchall()
    total = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    with_body = conn.execute("SELECT COUNT(*) FROM items WHERE body_len>0").fetchone()[0]
    with_sum = conn.execute("SELECT COUNT(*) FROM items WHERE summary_len>0").fetchone()[0]
    print(f"最近 {args.hours:g} 小时：{len(rows)} 条｜库内共 {total} 条"
          f"（{with_body} 条有正文，{with_sum} 条有摘要）")
    print("-" * 80)
    for cid, title, ts, author, srcs, blen, slen in rows:
        print(f"{fmt(ts)}  {(title or '')[:34]:<36}正文{blen or 0:>5} 摘要{slen or 0:>4}"
              f"  {cid}  [{srcs}]")
    if args.json:
        payload = [{"cont_id": c, "title": t, "pub_time": fmt(s), "author": a,
                    "sources": (src or "").split(","),
                    "body_len": b, "summary_len": sl}
                   for c, t, s, a, src, b, sl in rows]
        Path(args.json).write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
        print(f"\n已导出 {args.json}")
    conn.close()


def export_body(args):
    """把带正文的条目导出成可直接读的 JSON，供写稿用。"""
    conn = open_db(args.db)
    since = int((datetime.now(CN) - timedelta(hours=args.hours)).timestamp())
    rows = conn.execute(
        "SELECT cont_id,title,url,pub_ts,author,sources,body,summary,has_voice,voice_url"
        " FROM items WHERE pub_ts>=? AND (body IS NOT NULL OR summary IS NOT NULL)"
        " ORDER BY pub_ts DESC", (since,)).fetchall()
    payload = [{"cont_id": c, "title": t, "url": u, "pub_time": fmt(ts), "author": a,
                "sources": (src or "").split(","),
                "summary": sm, "body": b,
                "has_voice": bool(hv), "voice_url": vu}
               for c, t, u, ts, a, src, b, sm, hv, vu in rows]
    Path(args.export).write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
    print(f"已导出 {len(payload)} 条带正文的稿件 → {args.export}")
    conn.close()


def repair_bodies(args):
    """补数据：默认补正文+摘要；加 --summary-only 只补摘要（给频道/栏目的条目用）。"""
    conn = open_db(args.db)
    if args.summary_only:
        cond = "summary IS NULL"
    else:
        cond = "(body IS NULL OR body_len=0) OR summary IS NULL"
    rows = conn.execute(
        f"SELECT cont_id,title FROM items WHERE ({cond}) AND body_tries<?"
        " AND COALESCE(is_external,0)=0"
        " ORDER BY pub_ts DESC LIMIT ?", (args.max_tries, args.body_budget)).fetchall()
    if not rows:
        print("没有需要补的条目")
        return
    mode = "摘要" if args.summary_only else "正文+摘要"
    print(f"待补{mode} {len(rows)} 条，页面间隔 {PAGE_DELAY}s …")
    ok = fail = 0
    for i, (cid, title) in enumerate(rows, 1):
        try:
            txt, summ, vid, voice, vurl = fetch_body(cid)
            conn.execute(
                "UPDATE items SET body=?, body_len=?, summary=?, summary_len=?,"
                " is_video=?, has_voice=?, voice_url=?, body_tries=body_tries+1"
                " WHERE cont_id=?",
                (txt or None, len(txt or ""), summ or None, len(summ or ""),
                 int(vid), int(voice), vurl or None, cid))
            ok += 1
            status = f"正文{len(txt)}字 / 摘要{len(summ)}字"
        except Exception as exc:            # noqa: BLE001
            fail += 1
            conn.execute("UPDATE items SET body_tries=body_tries+1 WHERE cont_id=?", (cid,))
            status = f"失败 {str(exc)[:50]}"
            if "熔断" in str(exc) or "限流" in str(exc):
                print(f"  [{i}/{len(rows)}] 被限流，先停下，稍后再跑")
                break
        conn.commit()
        print(f"  [{i}/{len(rows)}] {status:<26} {(title or '')[:30]}")
    conn.close()
    print(f"完成：成功 {ok}，失败 {fail}")


def main():
    ap = argparse.ArgumentParser(description="澎湃新闻全量抓取")
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--force", action="store_true", help="忽略节流，全部重跑")
    ap.add_argument("--only", help="只跑指定入口，逗号分隔（支持部分匹配），如 要闻,频道·财经")
    ap.add_argument("--report", action="store_true", help="（默认就会打印）")
    ap.add_argument("--hours", type=float, default=24, help="查询/导出用的小时窗口，默认 24")
    ap.add_argument("--list", action="store_true", help="只打印时间窗内的条目，不抓取")
    ap.add_argument("--json", help="配合 --list 导出标题清单")
    ap.add_argument("--export", help="导出带正文的 JSON，如 today_body.json")
    ap.add_argument("--repair", action="store_true", help="给缺正文/摘要的旧条目补抓")
    ap.add_argument("--summary-only", action="store_true",
                    help="配合 --repair：只补摘要，不挑正文（给频道/栏目用，量大时分段跑）")
    ap.add_argument("--max-tries", type=int, default=3, help="补正文最多试几次，默认 3")
    ap.add_argument("--no-body", action="store_true", help="只存标题，不抓正文（快）")
    ap.add_argument("--body-all", action="store_true",
                    help="频道/栏目也抓正文（一天两百条，容易被限流，慎用）")
    ap.add_argument("--body-budget", type=int, default=150, help="单轮最多抓多少条正文，默认 150")
    ap.add_argument("--workers", type=int, default=2, help="抓正文并发，默认 2（页面 4s 一个，再多也没用）")
    ap.add_argument("--delay", type=float, default=0.8, help="JSON 接口的请求间隔秒数，默认 0.8")
    ap.add_argument("--page-delay", type=float, default=10.0,
                    help="HTML 页面的请求间隔秒数，默认 10（m/www 有 WAF，调小会封）")
    ap.add_argument("--all-lists", action="store_true", help="栏目全开（80+ 次请求）")
    ap.add_argument("--user", action="append", help="澎湃号 pphId，可重复")
    ap.add_argument("--gov", action="append", help="政务号 pphId，可重复")
    ap.add_argument("--pph-gap", type=float, default=4, help="澎湃号/政务号间隔(小时)")
    args = ap.parse_args()

    global DELAY, PAGE_DELAY
    DELAY = args.delay
    PAGE_DELAY = args.page_delay

    if args.export:
        export_body(args)
    elif args.repair:
        repair_bodies(args)
    elif args.list or args.json:
        show(args)
    else:
        run_once(args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)