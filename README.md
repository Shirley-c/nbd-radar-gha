# nbd-radar-gha

11 个中文新闻源采集脚本，跑在 GitHub Actions 上。电脑关机也能持续抓取，产出按「新闻日」切分的 JSON，本机只做下载导入。

> 定时器**不在 GitHub 里**。GitHub 只看单一通道：由 Cloudflare Worker 每 2 小时调用一次 `workflow_dispatch`。原因见文末「设计约束」。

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
| weibo | 微博热搜 | https://weibo.com/hot/search | 榜单快照（热度 / 新热爆 / 排名），多轮累积 |

## 定时

**唯一入口：Cloudflare Worker `nbd-radar-cron`** → `POST .../actions/workflows/fetch.yml/dispatches`。

| Cron（UTC） | 北京时间 | 用途 |
|---|---|---|
| `7 */2 * * *` | 08:07 / 10:07 / 12:07 / 14:07 / 16:07 / 18:07 / 20:07 / 22:07 / 00:07 / 02:07 / 04:07 / 06:07 | 每 2 小时一轮，共 12 次 |
| `25 12 * * *` | 20:25 | 出稿兜底（20:07 那轮出问题时补一次） |

需要手动跑一次时，浏览器直接打开 Worker 地址即可（返回 `OK: dispatch accepted` 表示已触发）。

单轮约 **6~8 分钟**：matrix 11 个 job 并行，各自 `--hours 24` 写 `once.db`，导出分片后由 `collect` job 合并提交。

## 触发方式

`fetch.yml` 里**没有 `on.schedule`**，只声明 `workflow_dispatch`。

`workflow_dispatch` 在 GitHub 的术语里叫「手动触发」，容易误会成"要人点按钮"。实际链路是全自动的：

```
Cloudflare Cron（每 2 小时）
      ↓ scheduled 事件
Worker nbd-radar-cron
      ↓ POST .../actions/workflows/fetch.yml/dispatches
GitHub Actions 启动 fetch-news
```

之所以用 `workflow_dispatch` 而不是 `on.schedule`：GitHub 的调度器对这个账号长时间静默不触发（详见「设计约束」），所以把定时权交给 Cloudflare，GitHub 只负责"被点名就干活"。

真正需要手动跑一次的场景只有两种：

- Actions 页面 → `fetch-news` → Run workflow
- 浏览器打开 Worker 地址（返回 `OK: dispatch accepted` 即已触发）

⚠️ 注释掉的 cron 不要随手恢复，见「设计约束」第一条。

### 提交这个环节做了容错

`collect-and-commit` 的推送是带恢复的重试，不是简单重试：

1. `git push` 失败 → 备份本轮生成的 `out/`
2. `git reset --hard origin/main` 取回远端最新
3. 把本轮 `out/` 放回去，**重跑 `build_day.py`**，让本轮分片与远端已有条目重新合并
4. 重新提交再推，最多 3 轮

这样即使两轮意外重叠，也不会出现「11 家全抓成功、数据一条没进仓库」的情况。

## 输出

`out/<新闻日>.json` / `.md` / `.summary.json`，新闻日按 **20:00 切**：
`out/2026-12-18.json` = 12-17 20:00 → 12-18 20:00。

```json
{
  "day": "2026-12-18",
  "generated_at": "2026-12-18 18:13:58",
  "count": 4053,
  "items": [
    {"cont_id": "yicai:xxx", "title": "...", "url": "...", "pub_ts": 1797...,
     "sources": "yicai/1", "body": "...", "body_len": 1200,
     "summary": "...", "hot_num": 0, "band_label": "", "band_pos": 0}
  ]
}
```

`summary.json` 是质量报告，逐平台给出 `count`、`title_ok`、`url_ok`、`body`、`broken`，日常判断数据好不好看这个就够。

> 注：`build_day.py` 写盘前已按 20:00 窗口过滤，文件内不含窗口外条目。`--day auto` 在刚过 20:00 的 90 分钟内会同时重算「刚结束的那一份」，把 20:00 前最后两小时的稿子补进去（否则那份会缺尾巴）。

## 体检（watchdog）

`watchdog` job 在同一轮跑完后检查：连续 N 天 0 条、11 家全 0 条、全 broken（标题非空率 <80% 或链接非空率 <90%）→ 开 Issue（label `watchdog`）。

**它有一个结构性盲区**：watchdog 是 workflow 里的一个 job，**只有 workflow 被触发才会运行**。如果上游定时器失效（例如 Worker 的 token 过期导致 dispatch 401），workflow 根本不会启动，watchdog 也就无从检查——最该报警的场景恰好看不见。

这个盲区目前靠**本机开工自检**兜底：每晚打开工作台时检查 `summary.json` 的 `generated_at` 是否新鲜，超过 3 小时就报警并补触发一次。

## 本机同步

```bash
python sync_today.py          # 拉今天这一份，UPSERT 进 thepaper.db（items + orders）
python sync_today.py --check  # 只探测有没有
```

优先 raw.githubusercontent（缓存约 5 分钟），jsDelivr 兜底（缓存最长 12 小时，可能拿到旧版）。失败返回码 3 并打印 `RESULT: MISSING`。

## 凭证

worker 侧用一个 fine-grained PAT（仅 `Actions: Read and write`），存放在 Cloudflare Worker 的 Secret 里，不落在仓库。

**仓库内不含任何 Secret**：workflow 提交数据用的是 GitHub 自动注入的 `secrets.GITHUB_TOKEN`，运行结束即失效。

更换凭据的操作规程见项目私有文档，原则只有一条：**任何凭据一旦在聊天、命令、截图里出现过，就当作已泄露，立刻轮换。**

## 设计约束（都踩过）

| 约束 | 为什么 |
|---|---|
| **GitHub 原生 `schedule` 和 Cloudflare cron 只能开一个** | 该账号的 schedule 曾长期静默失效（1.5 小时 9 个点 0 次运行），后又自行恢复。恢复后与 Cloudflare 同在 07 分触发，两轮并发提交撞车，导致整轮数据丢失 |
| 新闻日按 20:00 切 | 出稿节奏是晚上 20:00，跨零点的新闻归到同一份里更符合剪辑习惯 |
| 每 2 小时抓一次，不能降到每天 2 次 | 微博热搜是实时榜，间隔太长会丢大量瞬时条目；财联社 / 央视 / IT之家的滚动列表一页条数有限，间隔长了翻不全 |
| 质量判断不看条数阈值 | 平台日更量差异巨大（南方周末 4~30 条、微博热搜上千条），只看 `title_ok` / `url_ok` 比例 |
| 澎湃不抓正文 | 详情页限速 10s/条，11 家并行也没意义 |

## 依赖

仅 Python 标准库（urllib / sqlite3 / threading），无需 `pip install`。
