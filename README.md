# nbd-radar-gha

11 个中文新闻源采集脚本，跑在 GitHub Actions 上。电脑关机也能持续抓取，产出按「新闻日」切分的 JSON，本机只做下载导入。

## 平台

| key | 名称 | 入口 | 正文 |
|---|---|---|---|
| thepaper | 澎湃新闻 | https://www.thepaper.cn/ | 只抓标题（详情页限速 10s/条，不值得） |
| nbd | 每日经济新闻 | https://www.nbd.com.cn/ | ✅ |
| yicai | 第一财经 | https://www.yicai.com/ | ✅ |
| cctv | 央视新闻 | https://news.cctv.com/ | ✅ |
| ithome | IT之家 | https://www.ithome.com/ | ✅ |
| cls | 财联社 | https://www.cls.cn/ | ✅ |
| jm | 界面新闻 | https://www.jiemian.com/ | ✅ |
| nfzm | 南方周末 | https://www.infzm.com/ | ✅（条数少，每天 10~30 条） |
| eeo | 经济观察网 | http://www.eeo.com.cn/ | ✅ |
| kr | 36氪 | https://36kr.com/ | 快讯有全文，文章详情被安全页拦截，只存标题+摘要 |
| weibo | 微博热搜 | https://weibo.com/hot/search | 榜单快照（热度/新热爆/排名） |

## 运行

手动：Actions → `fetch-news` → Run workflow。

定时（UTC，对应北京时间）：

| cron | 北京时间 | 用途 |
|---|---|---|
| `10 */2 * * *` | 00:10 / 02:10 … 22:10 | 每 2 小时一轮，共 12 次 |
| `20 11 * * *` | 19:20 | 出稿主抓 |
| `40 12 * * *` | 20:40 | 补尾巴 |

单轮约 8~10 分钟：matrix 11 个 job 并行，各自 `--hours 24` 写 `once.db`，导出分片后由 `collect` job 合并提交。

## 输出

`out/<新闻日>.json` / `.md` / `.summary.json`，新闻日按 **20:00 切**：`out/2026-12-17.json` = 12-16 20:00 → 12-17 20:00。

结构：

```json
{
  "day": "2026-12-17",
  "generated_at": "2026-12-17 17:51:19",
  "count": 2478,
  "items": [
    {"cont_id": "yicai:xxx", "title": "...", "url": "...", "pub_ts": 1797...,
     "sources": "yicai/1", "body": "...", "body_len": 1200,
     "summary": "...", "hot_num": 0, "band_label": "", "band_pos": 0}
  ]
}
```

> 注：`build_day.py` 写盘前已按 20:00 窗口过滤，文件内不含窗口外条目。`--day auto` 在刚过 20:00 的 90 分钟内会同时重算「刚结束的那一份」，把 20:00 前最后两小时的稿子补进去（否则那份会缺尾巴）。

## 体检

`watchdog` job 在同一轮跑完后检查：连续 N 天 0 条、11 家全 0 条、全 broken（标题非空率 <80% 或链接非空率 <90%）→ 开 Issue（label `watchdog`）。

## 本机同步

```bash
python sync_today.py          # 拉今天这一份，UPSERT 进 thepaper.db（items + orders）
python sync_today.py --check  # 只探测有没有
```

优先 raw.githubusercontent（缓存约 5 分钟），jsDelivr 兜底（缓存最长 12 小时，可能拿到旧版）。失败返回码 3 并打印 `RESULT: MISSING`。

## 依赖

仅 Python 标准库（urllib / sqlite3 / threading），无需 pip install。
