# 河工大 AI 助手接入（chat.haut.edu.cn / Dify）

## 登录的隐私规则（2026-10-21 起）

- **私聊全显示，群聊打码**：私聊里学号/房间号原样显示；群里只留学号前 3 位（`261***`）、房间号隐去房号（`E02公寓电控-****`）。
- **姓名全隐藏**：学校接口返回的真名一律不显示。
- 密码永不显示、不落盘、收到即撤回（群里发会被撤回）。
- **登录只在私聊**：`/登录 学号 密码`、`/登录 完美校园/闪动校园 …`、`/AI 登录 …` 全部如此。
- **群里发账号密码会被撤回**：机器人会立刻尝试删掉那条消息，并提示去私聊。
- **私聊不撤回**：自己的窗口里不再尝试删消息（NapCat 常失败，也没必要）。

## 真实链路（2026-10-21 用真实账号逐跳抓的，代码里就是这套）

> **2026-10-21 修正（重要）**：浏览器不是直接对 chat 的 CAS service 提交密码，而是**两步**：
> ① 先登录 webvpn 的 CAS（service = `https://webvpn.haut.edu.cn/rump_frontend/loginFromCas/`）
>    —— 这一步才会种下 `my_client_ticket@.haut.edu.cn` 这个**域级 Cookie**；
> ② 再凭 CAS 的 **TGC** 直接要 chat 的票（不重复提交密码）。
> 旧实现跳过了 ①，网关容易判成未登录 → 跳到 `/rump_frontend/login/`（就是那句
> 「CAS 没把 Console 票带回来」）。`/AI 诊断` 的轨迹里现在能看到 `A:webvpn` / `凭 TGC 要票` 两步。


```
① GET  /ai-capability-center                 → 种 SITE_TOTAL_ID
② GET  mapp.haut.edu.cn/cas/login?service=<callback?current=…>
   POST 学号 / 密码（{gilight}_ + Base64，与教务同一套）
   302 → /console/api/auth/cas/callback?…&ticket=ST-…
   302 → /ai-capability-center?access_token=<Console JWT>   ← 票在 URL 里
        同时 Set-Cookie: session=…
③ GET  /console/api/account/profile   (Bearer <console>)   → user_id
④ GET  /console/api/apps?page=1&limit=30                    → 应用列表
⑤ GET  /console/api/apps/<app_id>                           → site.code（= app_code）
⑥ GET  /api/passport?access_token=<console>&user_id=<uid>
       头必须带 X-App-Code: <app_code>                      → Web API Passport 票
⑦ POST /api/chat-messages
       头：Authorization: Bearer <console> + authorizationother: Bearer <web>
       body：{response_mode: streaming, conversation_id, files: [],
              query, inputs: {text: query}}                  → SSE
```

**为什么以前 401**：这个站有**两套票**，`/api/*` 只认 `authorizationother`（Web API Passport）；
只有 `Authorization`（Console 票）一律 401。而且 Web 票要靠 `/api/passport` + `X-App-Code` 换，换不出来。

## 命令

| 命令 | 说明 |
|---|---|
| `/AI 登录 学号 密码` | **教务直登**：走完 ①~⑥，自动挑一个应用换好两套票（内存 2 小时） |
| `/AI 应用` / `/AI 应用 3` | 列应用 / 切应用（切完自动换票、会话重置） |
| `/AI 问题` | 提问（SSE；自动补 inputs.text） |
| `/新对话` `/对话` `/选择对话 N` `/删除对话 N` `/重命名对话 名字` | 会话管理 |
| `/chat on` / `/chat off` | 聊天模式 |
| `/对话文件 <服务器路径> <问题>` | 带文件提问（文件翻译类应用必须走这条） |

## 服务器在境外（香港）怎么办

学校 WAF 对境外 IP 很可能把 CAS 回调**强制跳回登录页**，表现就是：

```
登录没成功：CAS 没把 Console 票带回来（落点 …/rump_frontend/login/?next=…）
```

`/AI 诊断` 现在会先报**出口 IP 与国家**（例如 `101.x.x.x（HK …）`），一眼能判断是不是这个原因。

三种解法，按可靠性排序：

| 做法 | 说明 |
|---|---|
| **粘一次 cURL** | 最稳，和服务器在哪无关。浏览器（国内网络）登录后 Copy as cURL，私聊粘过来 |
| **走 WebVPN** | 把 `ai_base` 改成 WebVPN 上那个 chat 地址（浏览器开着 WebVPN 时的地址栏整条），登录/换票/对话都会走 VPN |
| 换国内服务器 | 治本，但成本最高 |

## 2026-10-21 追加：找到了真正能用的应用

`/api/site` 里查到应用 **「工大DeepSeek」**（app_code `8CwKb6wDWZvP5NzQ`，站点标题就叫这个），
它是学校发布的通用助手，**模型是活的**：

```
/AI 登录 202600000000 密码
→ 应用：工大DeepSeek（app_code 8CwKb6wDWZvP5NzQ）｜输入项：online=['是','否']
/AI 你好
→ 你好！我是河南工业大学通用型AI助手。很高兴为您服务！
   请问今天有什么我可以帮您的吗？…
   — tokens in 640 / out 45
```

补充两个接口（都已写进插件）：
- `GET /api/site` → 应用标题（用来确认选中了哪个）
- `GET /api/parameters` → `user_input_form`（要哪些输入变量，如 `online` 选 是/否）

答案两条来源都兼容：`message` 事件的 `answer` 分片，或 `workflow_finished.data.outputs.answer`。
`message_end.metadata.retriever_resources` 里还有 RAG 引用（如「电子邮件」知识库 0.53 分）。

**注意**：默认 app_code 已内置「工大DeepSeek」；`ai_app_name` 可以改成别的应用名覆盖。

## 已知问题（其他应用模型被禁用）

**所有应用的模型都被学校侧禁用了**，所以能登录、能建会话，但问不出答案：

```
中英文翻译助手 → Run failed: Model deepseek-r1 is disabled.
财务制度助手   → Run failed: Model deepseek_v3.1 is disabled.
李旭洋文件翻译 → text in input form must be a file（文件翻译类，要传文件）
```

这不是插件问题：换浏览器、换账号、换时间都是同一句。等学校把模型重新启用，插件立刻可用
（链路每一环都已验证通过）。
