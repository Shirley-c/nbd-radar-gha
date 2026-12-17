# nbd-radar-gha

11 个中文新闻源采集脚本，跑在 GitHub Actions 上。用于验证「电脑关机时能否靠 GitHub 定时抓取」。

## 平台

| key | 名称 | 入口 |
|---|---|---|
| thepaper | 澎湃新闻 | https://www.thepaper.cn/ |
| nbd | 每日经济新闻 | https://www.nbd.com.cn/ |
| yicai | 第一财经 | https://www.yicai.com/ |
| cctv | 央视新闻 | https://news.cctv.com/ |
| ithome | IT之家 | https://www.ithome.com/ |
| cls | 财联社 | https://www.cls.cn/ |
| jm | 界面新闻 | https://www.jiemian.com/ |
| nfzm | 南方周末 | https://www.infzm.com/ |
| eeo | 经济观察网 | http://www.eeo.com.cn/ |
| kr | 36氪 | https://36kr.com/ |
| weibo | 微博热搜 | https://weibo.com/hot/search |

## 运行

手动：Actions → fetch-11-sources → Run workflow（可填回溯小时数）。

定时：每天 UTC 02:00 / 11:20 / 16:10，对应北京时间 10:00 / 19:20 / 00:10。

## 输出

- 运行日志里每个平台有 START/END 标记，失败会打印 `!! xxx FAILED`
- 结束后打印统计表（条数 / 最早 / 最晚 / 有正文 / 有摘要）
- artifact `once-db` 里有 `once.db` 和 `out/summary.json`

## 依赖

仅 Python 标准库（urllib / sqlite3 / threading），无需 pip install。
