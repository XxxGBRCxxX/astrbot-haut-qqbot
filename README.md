# 工大 QQ 机器人

> AstrBot 插件组：11 个插件、156 条命令

![platform](https://img.shields.io/badge/platform-Windows-0ea5e9) ![platform](https://img.shields.io/badge/platform-Linux-64748b) ![stack](https://img.shields.io/badge/stack-Python-94a3b8) ![stack](https://img.shields.io/badge/stack-AstrBot-94a3b8) ![stack](https://img.shields.io/badge/stack-OneBot%20v11-94a3b8)

![工大 QQ 机器人](docs/screenshots/01.png)

## 简介

河南工业大学圈子的答疑与校园机器人，形态是一组 AstrBot 插件（Python）而不是独立服务：一套分级权限被四个插件共用，课表只回「现在上什么 / 下一节」，教务走 CAS 私聊登录后出课表图与成绩，校园 AI 用 SSE 流式对话，另配插件体检与群统计。命令总表从源码生成，打包脚本一次出 11 个单包 + 合集。

**要点**

- 权限只有一份文件，坏了先改名留档再重建
- 只提醒不执法：不禁言、不删消息、不落聊天正文
- 认不出的错误照抄原文，不编「网络不好」
- 能离线自检的就不联网，能本地渲染的不外传

## 功能

### 1. 一套权限，四个插件共用

/权限 初始化 把自己设成 owner；owner › 群管理员 › 可信 › 普通 › 黑名单 五级。权限文件只有一份，bot_perm、group_guard、plugin_doctor、haut_campus 一起生效。

### 2. 课表只答「现在上什么」

整张课表多行粘贴即可导入，支持增删清空；问「现在上什么 / 下一节」直接给一节，不把整周念一遍。

### 3. 教务：CAS 登录后出课表图

私聊登录拿会话，课表图本地渲染；周次、成绩、考试、校历、上课提醒各有命令，成绩按学期列。

### 4. 校园 AI 走 SSE 流式

chat.haut.edu.cn / Dify 两条通道，CAS 登录态、流式增量回包，会话可续，支持带文件提问。

### 5. 群守卫只提醒不禁言

短时间刷屏或复读先提醒（每人有冷却），管理员登记「词 → 回复」；不删消息、不读私聊、不落聊天正文。

### 6. 插件体检与命令总表

/插件体检 查命令重名、依赖缺失、metadata 与体积异常；/全部指令 列出所有插件命令并标重名。总表由 tools/gen-commands.py 从源码生成，过期会被 --check 拦下。

### 7. 生活服务聚合

完美校园查水电、闪动账号绑定与状态、图书馆与校园新闻、天气，一个插件里按子命令分派。

### 8. 离线自检与单包交付

tools/selftest_offline.py 40 项不装 AstrBot、不联网也能跑；pack-plugins.py 出 11 个单包（根下直接是 main.py）+ 合集，附 MANIFEST 的字节数与 SHA256。

## 截图

<details>
<summary>展开全部 3 张</summary>

![截图 2](docs/screenshots/02.png)

![截图 3](docs/screenshots/03.png)

</details>

## 技术栈

`Python` `AstrBot` `OneBot v11`

## 直接下载

本仓库自带可运行成品：

```
https://github.com/XxxGBRCxxX/astrbot-haut-qqbot/raw/main/dist/haut-qqbot-26.1.2.zip
```

[点此直接下载](https://github.com/XxxGBRCxxX/astrbot-haut-qqbot/raw/main/dist/haut-qqbot-26.1.2.zip)（12,627,461 字节 / 12.0 MB）—— 也可以到仓库 dist/ 目录自己取。

```
SHA256  d062741cafd097ddadb566b02a642acfb3fde57b98a06c44fcb6e4c4be6421b1
```

更新于 2026-12-08（文件在仓库里最后一次变化的时间）。

打不开 GitHub 时把下载地址套一层镜像：`https://gh-proxy.com/` + 原地址（服务器直出）。

解压到 AstrBot 的 data/plugins 下即可加载（plugins / shared / deploy / kb 都在包里）。

## 快速开始

**环境**

Python 3.10+ 与一个跑着的 AstrBot（插件宿主）；接 QQ 用 NapCat / OneBot v11 实现。

**装插件**

把 `plugins/astrbot_plugin_*` 整个目录丢进 AstrBot 的 `data/plugins/`，重启或热重载即可。

**第一次部署**

在群里发 `/权限 初始化` 把自己设成 owner（只在还没有 owner 时生效），再 `/插件体检` 看有没有重名与依赖缺失。

**离线自检**

```
python tools/selftest_offline.py     # 40 项，不装 AstrBot、不联网
python tools/gen-commands.py --check  # 命令总表过期就返回 1
```

## 参考项目

本项目在设计与实现过程中参考了以下开源项目与技术资料：

- [AstrBot](https://github.com/AstrBotDevs/AstrBot) — 多平台聊天机器人框架，插件宿主
- [NapCatQQ](https://github.com/NapNeko/NapCatQQ) — OneBot v11 实现，接 QQ
- [OneBot v11 标准](https://github.com/botuniverse/onebot-11)
- [MetaQiu/xxtSignApi](https://github.com/MetaQiu/xxtSignApi) — 学习通签到签名接口（签到提醒插件协议参考）
- [airline233/WakeUp2ICS](https://github.com/airline233/WakeUp2ICS) — 课表导出 ICS 的字段格式参考
- [Alpaca4610/nonebot_plugin_penguin_life](https://github.com/Alpaca4610/nonebot_plugin_penguin_life) — 生活服务类插件的信息组织参考

感谢原作者的公开工作。

## 引用的资源与接口

- AstrBot 插件协议：@filter.command 装饰器 + Star 基类，命令名即触发词
- 学校 AI：chat.haut.edu.cn（CAS 登录 + SSE 流式）与 Dify 兼容接口
- 教务系统：jwgl.haut.edu.cn（CAS 登录后取课表 / 成绩 / 考试）
- 完美校园水电与闪动校园接口见「全平台协议文档库」项目

## 关于 Vibe Coding

需求来自真在群里跑的问题：谁在刷屏、这节课上什么、成绩出了没。AI 成批写插件骨架与命令实现，人负责定权限模型、卡住「不许禁言不许删消息」这类边界，并逐条在群里试；认不出的回包一律照抄原文，不用「网络不好」糊过去。

> 本项目的开发方式属于 Vibe Coding：由人确定方向、结构与验收标准，AI 承担大量具体编码与排查，人负责逐项核对、跑通、改口径。代码按"能跑通、说得清"的标准交付，不假装是流水线工程。

## 现状与已知不足

v26.1.2 已在 AstrBot 上跑通；11 个插件 / 156 条命令，分级权限与群守卫按群配置。

## 交流

QQ 群：**1131347924**

<img src="assets/qq-group.png" width="240" alt="QQ 群二维码">

## 声明

- 本项目为个人学习与自用工具，代码仅供交流参考，请自行评估在你所在环境中的合规性。
- 仓库内不含任何真实账号、密钥、题库或他人隐私数据；示例配置中的凭据均为占位符。
- 与项目无关的第三方平台、商标、接口归各自所有者。


<!-- kit:limits:begin -->

## 已知限制

- 需要自己部署 NapCat / OneBot 11 实现，插件本身不带协议端。
- 涉及教务、课表的指令依赖登录态，掉线后要重新扫码，不会自动重登。
- 群管理类指令要求机器人在群内有管理员权限，没有时只回复「权限不足」。

<!-- kit:limits:end -->

<!-- kit:footer -->

---

## 许可证

本仓库以 **MIT** 许可发布，见 [LICENSE](LICENSE)。转载、二次开发请保留版权声明。

## 反馈

- 问题与建议：本仓库 Issues
- 交流群：QQ 群 **1131347924**（[一键加群](https://qm.qq.com/q/6AIIn87Luo)）