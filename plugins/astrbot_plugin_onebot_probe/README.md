# OneBot 能力探针（astrbot_plugin_onebot_probe v1.0.0）

给「点歌语音发不出去」这类问题一个**能看见的答案**：这条 NapCat 连接到底把哪些
action 送到了、哪些根本没送到。

## 为什么不能靠「日志里报 ApiNotAvailable」下结论

aiocqhttp 1.4.4（AstrBot 用的这个版本）里，`ApiNotAvailable` **只有三个抛出点**：

| 位置 | 条件 |
|---|---|
| `api_impl.py:57` HttpApi | 没有配 `api_root`（AstrBot 用的是反向 WS，所以这条永远成立） |
| `api_impl.py:141` WebSocketReverseApi | `self_id` 对不上、或当前不在事件上下文且连接数 ≠ 1 |
| `api_impl.py:190` UnifiedApi | 上面两条都失败 |

也就是说它是「**没选出一条可用的 WS 连接**」，**不是**「对面不支持这个 action」：

- 对面真拒绝 → `ActionFailed`，带 `retcode` 与 `message`（例如 `不支持的API xxx`）
- 对面收下但不回包 → `NetworkError('WebSocket API call timeout')`

三者的区分用真库跑出来过（`_work/onebot_probe_harness.py`，结果
`_work/onebot_probe_harness.out.txt`）：

```
① 单连接 + 带对 self_id                     OK
② 单连接 + self_id 对不上（机制性短路）        ApiNotAvailable  str=''
③ 两条连接 + 无 self_id + 不在事件上下文      ApiNotAvailable  str=''
④ 两条连接 + 无 self_id + 在事件上下文        OK
⑤ 单连接 + 无 self_id（len==1 兜底）          OK
⑥ 对面明确拒绝（未知/不支持的 action）          ActionFailed retcode=100 message='不支持的API send_group_msg'
⑦ 对面收下但不回包                          NetworkError('WebSocket API call timeout')
```

结论：**异常文本为空的一排 `ApiNotAvailable` = 调用没送到 NapCat**，问题在
self_id / 连接数 / 断线这一层；要改成「默认卡片」得先看到 `ActionFailed`。

## 命令

| 命令 | 作用 |
|---|---|
| `/ob连接` | 只读连接事实：api 客户端几条、各自的 `X-Self-ID` 与角色、本事件 self_id 有没有命中、有没有配 `api_root`、超时几秒 |
| `/ob能力` | 跑 `get_login_info` / `get_version_info` / `get_status` / `can_send_image` / `can_send_record` / `get_group_list`，逐个给 OK / retcode / ApiNotAvailable |
| `/ob能力 发` | 在上一组之外**真发**一次小 txt 文件；配了 `record_file` 再真发一次语音。这是「媒体能不能发」的唯一硬证据 |
| `/ob帮助` | 用法 |

结果落在 `data/onebot_probe.json`，失败行同时进 AstrBot 日志（WARNING）。

## 裁决怎么读

| 裁决 | 含义 | 该做什么 |
|---|---|---|
| `CONN` | 所有 action 都 ApiNotAvailable，一条都没送到 | 查 NapCat 那条反向 WS：角色要是 `universal`/`api`；AstrBot 平台页 6199 要启用 |
| `SELECTOR` | 有连接，但 `self_id` 不在 api 客户端里 | 插件侧所有调用带 `self_id`（点歌 v1.3.8 已改）；连接不用动 |
| `MEDIA_REFUSED` | 文字通、媒体回 `ActionFailed` | 确认是平台限制后再把点歌默认改卡片，语音留可选 |
| `OK` / `MIXED` | 全通 / 部分通 | 逐行看结果 |

## 配置

| 键 | 默认 | 说明 |
|---|---|---|
| `timeout` | 15 | 每个 action 等待秒数 |
| `owner_only` | false | 只允许 `owner_ids` 跑 `/ob能力` |
| `owner_ids` | [] | owner 的 QQ 号 |
| `record_file` | "" | 验证语音用的音频绝对路径；留空则跳过语音那一行 |

## 安装

单包 `astrbot_plugin_onebot_probe.zip` 直接丢进 AstrBot 的插件页安装（zip 根下就是
`main.py` / `metadata.yaml` / `_conf_schema.json`，不要再套一层目录）。装完在群里发
`/ob连接`，再发 `/ob能力`。
