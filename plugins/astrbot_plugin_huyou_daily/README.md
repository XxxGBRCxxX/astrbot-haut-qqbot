# 狐友日报（astrbot_plugin_huyou_daily）

把本机「狐友运营」（huyou-node）的数据搬到 QQ：

| 指令 | 作用 |
|---|---|
| `/狐友热门` | 今日热门帖子（最多 5 条 + 原帖图） |
| `/狐友周报` | 本周周报（PNG 卡片 + 正文） |
| `/狐友播报 开/关` | 每天定点推送热门（需要配 `push_umo`） |
| `/狐友状态` | 看配置与最近一次推送 |

## 配置

| 键 | 说明 |
|---|---|
| `base_url` | 面板地址，默认 `http://127.0.0.1:8899` |
| `token` | 面板令牌（`config/settings.json` → `security.token`） |
| `push_umo` | 推送目标，例如 `aiocqhttp:GroupMessage:123456789`；不填只能手动指令 |
| `push_hour` | 每天几点推热门（默认 8） |
| `weekly_push` | 周日是否自动推周报（默认开） |

## 依赖的面板接口

- `GET /api/hot/today` —— 今日热门（带原帖图）
- `GET /api/weekly/preview` —— 周报正文
- `GET /api/weekly/card.png` —— 周报卡片

## 清理

临时图落在插件 `data/tmp/`，启动与每轮推送会清掉 1 天前的文件。


## 字体

插件自带 `NotoSansSC-Regular.otf`（Noto Sans SC，SIL Open Font License），用于把热门/详情画成图片；服务器没有中文字体也能出图。
