# 点歌（网易云）`astrbot_plugin_music_request`

## 命令

| 指令 | 作用 |
|---|---|
| `/点歌 <歌名>` | 搜第一首，**发语音**（失败退 mp3 文件，再失败给链接） |
| `/点歌 <网易云链接/歌曲ID>` | 直接按 ID 点 |
| `/点歌列表 <歌名>` | 列 5 首（带 ID），复制 ID 再 `/点歌 <ID>` |
| `/点歌下载 <歌名/ID>` | 只要 mp3 文件（走群文件/私聊文件） |
| `/网易云登录 MUSIC_U=...; __csrf=...` | owner：粘贴 cookie |
| `/网易云登录 手机号 密码` | owner：账号密码登录（可能要验证码，失败就用 cookie） |
| `/网易云状态` | 看是否已登录、临时目录多少文件 |
| `/本地点歌` | 之后 5 分钟内发一个音频文件，机器人把它转成**语音**发回来（mp3/m4a/wav/flac/ogg/amr/silk） |

## 配置

| 键 | 说明 |
|---|---|
| `owner_ids` | 允许登录的 QQ 号列表；留空=不限制（建议跑通后填上） |
| `cookie` | 网易云 cookie（`MUSIC_U=...`），也可用 `/网易云登录` 写入 |

cookie 存在 `data/netease.json`，不会进日志。

## 实现要点

- 搜索：`https://music.163.com/api/search/get/web`（`s`、`type=1`、`limit`）；
- 详情/歌词：`/api/song/detail`、`/api/song/lyric`；
- 下载：`/song/media/outer/url?id=<id>.mp3`（302 到 CDN；VIP/版权歌会 404/占位，插件会如实说）；
- 语音：OneBot `record` 段，`file=base64://...`（NapCat / LLOneBot 都认）；失败退 `upload_group_file` 发文件；
- 临时文件在 `data/music`：每次发送后清 1 天前的，另有后台循环每 6 小时自动清一次。

## 边界

- 不破解 VIP：cookie 没有权限的歌就是拿不到，插件不装成功；
- 只下 mp3，不做转码；平台要求 silk 时由 OneBot 端自己处理；
- 单个文件上限 20 MB。

## 公共 API（搜索兜底 / VIP 取 url / 扫码）

配置 `api_base`，默认 `https://msapi.awup.cn`（兼容 NeteaseCloudMusicApi，参考 `TH911/NeteaseCloudMusicApi`）：

| 用途 | 接口 |
|---|---|
| 搜索兜底 | `GET /cloudsearch?keywords=&limit=` |
| 详情 | `GET /song/detail?ids=` |
| 播放地址 | `GET /song/url/v1?id=&level=standard[&cookie=]` |
| 二维码 | `GET /login/qr/key` → `/login/qr/create?key=&qrimg=true` → `/login/qr/check?key=` |

直连 music.163.com 失败/被风控时自动走它；二维码图直接由它返回 base64，不依赖 qrcode 库。

## 两种播放模式

- `1` 或 `1 语音`：发语音（OneBot record；失败自动退 mp3 文件，再失败给链接）；
- `1 卡片`：发 QQ 音乐分享卡片（`music` 段，type=163），点开即播，最省流量。

## 文件转直链

- 直接把群文件/私聊文件发给机器人 → 回下载直链（`get_group_file_url` / `get_private_file_url` 取地址）；
- `/转直链` 看用法；直链是 OneBot 端给的临时地址，会过期；
- 正在等 `/本地点歌` 的音频时不会误触发直链。

## 语音转文件

- 引用一条 QQ 语音 → 发 `/转文件`：下载后按文件头识别 silk/amr/mp3/ogg，存成文件发回来；
- 只认被引用的那条语音；过期语音会提示「没有下载地址」。

## 歌单点歌

- `/歌单点歌 <歌单ID/链接>`：拉歌单（公共 API `/playlist/track/all`），每页 10 首的图片列表；
- 回 `1-10` 选当前页的歌；`/下一页`、`/上一页` 翻页；状态保留 10 分钟。

## 直接分享歌单

把「分享歌单: … https://music.163.com/m/playlist?id=…」原文发到群里，机器人自动拉歌单并出第一页列表，
之后回 1-10 选歌、/下一页 翻页（10 分钟有效）。

## 歌单分页

- 歌单一次拉全（`/playlist/track/all` 每页 500，循环到拉满，最多 2000 首；实测 893 首完整）；
- 每页 10 首：`/下一页`、`/上一页`、`/歌单页 37` 直接跳页；回 1-10 选歌。

## 歌单内操作

| 指令 | 作用 |
|---|---|
| `/歌单点歌 12` | 直接点当前歌单第 12 首（全歌单序号） |
| `/歌单搜索 关键词` | 在当前歌单里按歌名/歌手过滤，结果再分页 |
| `/页数 37`（同 `/歌单页 37`） | 跳到第 37 页 |
| `/下一页`、`/上一页` | 翻页 |
| 回复 `1-10` | 选当前页第 N 首 |

## 语音发不出去时

- 文件事件里的媒体发送在部分 OneBot 连接上不可用（ApiNotAvailable）；失败会把音频存起来，
  回「发 /发送语音 再试一次」，用命令上下文的连接重发；
- 仍失败会退回发文件；再失败就给原因。
