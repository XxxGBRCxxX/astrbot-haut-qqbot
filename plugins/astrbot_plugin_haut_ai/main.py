"""河工大 AI 助手（chat.haut.edu.cn，Dify 架构）—— 会话管理 + 文件 + 联登。

## 命令

| 命令 | 说明 |
|---|---|
| `/AI 登录 学号 密码` | 私聊：走学校 CAS 换票（和教务同一套认证） |
| `/AI 登录` | 私聊：改粘贴 JWT |
| `/AI 问题` | 提问（SSE 流式接口，拼成完整回答） |
| `/新对话` | 开新会话（清本地 conversation_id） |
| `/对话` | 列出会话（GET /api/conversations） |
| `/选择对话 <序号或id>` | 切到某个会话继续聊 |
| `/删除对话 <序号或id>` | 删除（DELETE，204） |
| `/重命名对话 <名字>` | 手动命名（POST /name） |
| `/对话文件 <服务器路径> <问题>` | 上传文件后带着它提问 |
| `/AI 下载 <url>` | 用会话凭据取文件，存到插件目录 |
| `/AI 状态` / `/AI 退出` | 状态 / 清凭据 |

## 两条硬规矩（首次使用时提示一次）

1. **这是学校部署的 AI，不是私聊**：问题与上传的文件都会被记录、可能被管理员看到。
2. **不许用它聊违反校规/违法的事**：代写论文、代考、攻击系统、造假证明这类，
   插件不会替你转述，也不会帮你换措辞。

## 时间戳不可信（抓到的那条 bug）

`POST /api/conversations/{id}/name` 的返回里 `updated_at(1792531669) < created_at(1792559557)`。
所以本插件**不用服务端时间戳排序**：会话列表按接口返回顺序展示，本地只记「当前会话 id」。
"""

import json
import re
import time

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter


def _sid_kw(event) -> dict:
    """OneBot 调用带上机器人自己的 QQ 号。

    aiocqhttp 的 WebSocketReverseApi 是 elif 链：给了 self_id 但对不上会**直接**抛
    ApiNotAvailable，不给时则要靠「连接数 == 1」兜底。所以能给就给对的，给不出来就干脆别给。
    """
    try:
        mo = getattr(event, "message_obj", None)
        sid = getattr(mo, "self_id", None) or getattr(event, "self_id", None)
        if sid and str(sid).isdigit():
            return {"self_id": int(sid)}
    except Exception:
        pass
    return {}


from astrbot.api.star import Context, Star, register

try:
    from astrbot.api.event import GreedyStr  # type: ignore
except Exception:
    try:
        from astrbot.core.star.filter.command import GreedyStr  # type: ignore
    except Exception:
        GreedyStr = str

try:
    import aiohttp
except Exception:
    aiohttp = None

try:  # 发文件用（AstrBot 4.x）
    from astrbot.core.message.components import File as FileComp
except Exception:
    try:
        from astrbot.api.message_components import File as FileComp  # type: ignore
    except Exception:
        FileComp = None

try:
    from astrbot.core.message.message_event_result import MessageEventResult as _MResult
except Exception:
    try:
        from astrbot.api.event import MessageChain as _MResult  # type: ignore
    except Exception:
        _MResult = None

import sys as _sys
from pathlib import Path as _Path

PLUGIN_DIR = _Path(__file__).parent
_sys.path.insert(0, str(PLUGIN_DIR))
try:
    import ai_session  # 共享内存注册表（教务插件读同一个）
except Exception:
    class _S:
        _d = {}

        @staticmethod
        def put(uid, jwt="", cookie="", ttl=7200, extra=None):
            item = {"jwt": jwt, "cookie": cookie, "exp": time.time() + ttl, "conv": ""}
            if extra:
                item.update(extra)
            _S._d[str(uid)] = item
            return item

        @staticmethod
        def get(uid):
            item = _S._d.get(str(uid))
            if item and item.get("exp", 0) > time.time():
                return item
            _S._d.pop(str(uid), None)
            return None

        @staticmethod
        def drop(uid):
            return _S._d.pop(str(uid), None) is not None

        @staticmethod
        def count():
            return len(_S._d)
    ai_session = _S()

try:
    from .ai_cas import AiCasClient, AiLogin, cas_login_url
except Exception:
    try:
        from ai_cas import AiCasClient, AiLogin, cas_login_url
    except Exception:
        AiCasClient = None
        AiLogin = None
        cas_login_url = None

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

NOTICE = (
    "⚠️ 先说明两件事：\n"
    "· 这是**学校部署的 AI 助手**（chat.haut.edu.cn），你的问题与上传的文件都会被记录，管理员可能看到。\n"
    "· **不许用它聊违反校规或违法的事**：代写作业/论文、代考、攻击系统、伪造证明等——\n"
    "  这类问题我不转述，也不帮你想措辞。\n"
)

TOKEN_TTL = 2 * 3600

# 聊天模式要跳过的「命令首词」：AstrBot 在群里 @机器人 时有时会把开头的 "/" 去掉，
# 只判 startswith("/") 不够，会把 "/chat on" 本身当成问题发给 AI（实测踩到）。
CHAT_CMDS = {
    "chat", "ai", "help", "帮助", "指令", "状态", "退出", "登录", "联网", "应用", "验证",
    "新对话", "对话", "删除对话", "选择对话", "重命名对话", "对话文件", "下载", "检查",
    "本周", "课表", "课表图", "当前课程", "周次", "成绩", "考试", "校历", "补课", "提醒",
    "提醒列表", "删除提醒", "修改提醒时间", "nickname", "课表隐私", "导入", "wakeup",
    "查房间", "查水电", "学习通", "跑步", "清除", "注销", "显示模式", "平台绑定",
    "平台状态", "平台解绑", "权限", "黑名单", "审计", "关键词", "防刷", "插件列表",
    "指令查", "全部指令", "冲突", "机器人", "插件体检", "插件备份", "插件清单", "插件详情",
    "HAUT", "河工大", "校区", "图书馆", "天气", "新闻", "教务通知", "洗衣房", "教务",
    "课表导入", "课表添加", "课表删除", "课表清空", "下节课",
}


def parse_sse(text: str):
    events, cur_event, cur_data = [], "", []
    for raw in (text or "").splitlines():
        line = raw.rstrip()
        if not line:
            if cur_data:
                payload = "\n".join(cur_data)
                try:
                    events.append((cur_event or "message", json.loads(payload)))
                except Exception:
                    events.append((cur_event or "message", {"raw": payload}))
            cur_event, cur_data = "", []
            continue
        if line.startswith("event:"):
            cur_event = line[6:].strip()
        elif line.startswith("data:"):
            cur_data.append(line[5:].strip())
    if cur_data:
        try:
            events.append((cur_event or "message", json.loads("\n".join(cur_data))))
        except Exception:
            pass
    return events


def extract_answer(events):
    parts, conv_id, usage, flows = [], "", {}, []
    for name, data in events:
        if not isinstance(data, dict):
            continue
        if name == "message" or data.get("event") == "message":
            piece = data.get("answer") or ""
            if not piece and isinstance(data.get("agent_message"), dict):
                piece = data["agent_message"].get("answer") or ""
            if piece:
                parts.append(piece)
        elif "conversation_id" in data and not conv_id:
            conv_id = str(data.get("conversation_id"))
        if isinstance(data.get("metadata"), dict) and data["metadata"].get("usage"):
            usage = data["metadata"]["usage"]
        if data.get("event") in ("node_started", "node_finished") and isinstance(data.get("data"), dict):
            t = data["data"].get("title") or data["data"].get("node_type") or ""
            if t:
                flows.append(t)
        if data.get("event") == "error":
            err = str(data.get("message") or "运行失败")
            if err not in parts:
                parts.append("")
            return ("\n".join(p for p in parts if p).strip(), conv_id, usage, flows[:12], err)
        if data.get("event") == "workflow_finished" and isinstance(data.get("data"), dict):
            outs = data["data"].get("outputs") or {}
            if isinstance(outs, dict) and outs and not parts:
                if isinstance(outs.get("answer"), str) and outs["answer"].strip():
                    return (outs["answer"].strip(), conv_id, usage, flows[:12], "")
                for v in outs.values():
                    if isinstance(v, str) and v.strip() and not v.startswith("http"):
                        parts.append(v)
                    elif isinstance(v, (int, float)):
                        parts.append(str(v))
                if not any(parts):
                    emsg = str(data["data"].get("error") or "")
                    if emsg:
                        return ("", conv_id, usage, flows[:12], emsg)
    return "".join(parts).strip(), conv_id, usage, flows[:12], ""


def looks_like_jwt(text: str) -> bool:
    t = (text or "").strip()
    if t.lower().startswith("bearer "):
        t = t[7:].strip()
    return bool(re.fullmatch(r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+", t))


def strip_bearer(text: str) -> str:
    t = (text or "").strip()
    return t[7:].strip() if t.lower().startswith("bearer ") else t


def links_in(text: str):
    return re.findall(r"https?://[^\s)\]，。\"']+", text or "")[:5]


def jwt_payload(token: str) -> dict:
    """解 JWT 的 payload（不校验签名，只用来分清是哪种票）。"""
    try:
        part = str(token).split(".")[1]
        part += "=" * (-len(part) % 4)
        import base64
        import json as _json
        return _json.loads(base64.urlsafe_b64decode(part.encode("ascii")))
    except Exception:
        return {}


def parse_curl(text: str) -> dict:
    """从浏览器「Copy as cURL」里抠出要用的东西。

    实测（2026-10，chat.haut.edu.cn）发现 **两套票**：
      authorization:      Bearer <JWT, sub=Console API Passport>
      authorizationother: Bearer <JWT, sub=Web API Passport>   ← app 接口认的是这个
    另外 Cookie 里 SITE_TOTAL_ID / session 也要带；referer 里的 app_code 来自 Web 票。
    """
    import re as _re
    t = str(text or "")
    out = {"console": "", "web": "", "cookie": "", "app_code": "", "user_id": "", "ref": ""}

    def _grab(name):
        m = _re.search(r'-H\s+["\']?%s:\s*([^"\']+)["\']?' % name, t, _re.I)
        if not m:
            m = _re.search(r'\b%s:\s*([^\s"\']+)' % name, t, _re.I)
        return (m.group(1) if m else "").strip()

    for name in ("authorizationother", "authorization"):
        val = _grab(name)
        tok = strip_bearer(val)
        if not looks_like_jwt(tok):
            continue
        payload = jwt_payload(tok)
        sub = str(payload.get("sub") or "")
        if "web api" in sub.lower() or payload.get("app_code") or name == "authorizationother":
            out["web"] = out["web"] or tok
        else:
            out["console"] = out["console"] or tok

    # Cookie 既可能在 -H "cookie: ..."，也可能在 -b "..."（浏览器 Copy as cURL 用 -b）
    cookie = _grab("cookie")
    if not cookie:
        mc = _re.search(r'(?:-b|--cookie)\s+["\']([^"\']+)["\']', t, _re.I)
        cookie = mc.group(1) if mc else ""
    if cookie:
        out["cookie"] = cookie.strip().strip("`").strip()

    m = _re.search(r"referer:\s*https?://[^/]+/chat/([A-Za-z0-9_-]+)", t, _re.I)
    if m:
        out["app_code"] = m.group(1)
    if out["web"]:
        payload = jwt_payload(out["web"])
        out["app_code"] = out["app_code"] or str(payload.get("app_code") or "")
        out["user_id"] = str(payload.get("end_user_id") or "")
    if out["console"] and not out["user_id"]:
        out["user_id"] = str(jwt_payload(out["console"]).get("user_id") or "")
    return out


class AiClient:
    input_form = None

    def __init__(self, base: str, jwt: str, cookie: str = "", timeout: int = 60,
                 jwt_web: str = "", app_code: str = "", input_form=None):
        self.base = base.rstrip("/")
        self.jwt = strip_bearer(jwt)
        self.jwt_web = strip_bearer(jwt_web or "")
        self.app_code = (app_code or "").strip()
        self.cookie = cookie or ""
        self.input_form = input_form or []
        self.timeout = timeout
        self.session = None

    def _headers(self):
        h = {"User-Agent": UA, "Origin": self.base, "Accept": "*/*",
             "Accept-Language": "zh-CN,zh;q=0.9"}
        if self.jwt:
            h["Authorization"] = "Bearer %s" % self.jwt
        if self.jwt_web:
            # app 接口认这一个（Web API Passport）
            h["authorizationother"] = "Bearer %s" % self.jwt_web
        ref = self.base + "/"
        if self.app_code:
            ref = "%s/chat/%s" % (self.base, self.app_code)
        h["Referer"] = ref
        if self.app_code:
            h["X-App-Code"] = self.app_code
        if self.cookie:
            h["Cookie"] = self.cookie
        return h

    async def __aenter__(self):
        if aiohttp is None:
            raise RuntimeError("服务器缺 aiohttp")
        self.session = aiohttp.ClientSession(headers=self._headers())
        return self

    async def __aexit__(self, *exc):
        if self.session:
            await self.session.close()

    async def chat(self, query, conversation_id="", inputs=None, files=None):
        if inputs is None:
            inputs = {}
            for spec in (self.input_form or []):
                var = spec.get("variable")
                if not var:
                    continue
                opts = spec.get("options") or []
                inputs[var] = (opts[-1] if opts else "否") if spec.get("type") == "select" else query
            inputs.setdefault("online", "否")
        body = {"response_mode": "streaming", "conversation_id": conversation_id or "",
                "query": query, "inputs": inputs}
        if files:
            body["files"] = files
        async with self.session.post(self.base + "/api/chat-messages", json=body,
                                     timeout=aiohttp.ClientTimeout(total=self.timeout)) as r:
            if r.status == 401:
                return {"ok": False, "error": "JWT/会话失效（401），重新登录", "status": 401}
            if "text/event-stream" not in r.headers.get("Content-Type", ""):
                text = await r.text(errors="ignore")
                # 这个站的 app 普遍要求 inputs.text；缺了会 400，补上再试一次
                if r.status == 400 and "must be a file" in text:
                    return {"ok": False, "status": 400,
                            "error": "这个应用把 text 当**文件**输入（文件翻译类），"
                                     "请用 `/对话文件 <服务器路径> <问题>` 上传后提问"}
                if r.status == 400 and "text is required" in text and (inputs or {}).get("text") != query:
                    retry = dict(body)
                    retry["inputs"] = {"text": query}
                    async with self.session.post(self.base + "/api/chat-messages", json=retry,
                                                 timeout=aiohttp.ClientTimeout(total=self.timeout)) as r2:
                        if "text/event-stream" in r2.headers.get("Content-Type", ""):
                            chunks = []
                            async for raw in r2.content:
                                chunks.append(raw.decode("utf-8", "ignore"))
                            events = parse_sse("".join(chunks))
                            answer, conv, usage, flows, err_msg = extract_answer(events)
                            return {"ok": bool(answer), "answer": answer,
                                    "conversation_id": conv or conversation_id, "usage": usage,
                                    "flows": flows, "events": len(events),
                                    "error": "" if answer else "SSE 里没解析出回答"}
                        text = await r2.text(errors="ignore")
                return {"ok": False, "error": "HTTP %d：%s" % (r.status, text[:200]), "status": r.status}
            chunks = []
            async for raw in r.content:
                chunks.append(raw.decode("utf-8", "ignore"))
        events = parse_sse("".join(chunks))
        logger.info("[haut_ai] chat 回包 %d 字节 → %d 个 SSE 事件" % (len("".join(chunks)), len(events)))
        answer, conv, usage, flows, err_msg = extract_answer(events)
        if err_msg and not answer:
            return {"ok": False, "error": err_msg, "status": 500, "events": len(events),
                    "conversation_id": conv or conversation_id}
        return {"ok": bool(answer), "answer": answer, "conversation_id": conv or conversation_id,
                "usage": usage, "flows": flows, "events": len(events),
                "error": "" if answer else "SSE 里没解析出回答"}

    async def conversations(self, limit=20):
        async with self.session.get(self.base + "/api/conversations",
                                    params={"limit": str(limit), "pinned": "false"},
                                    timeout=aiohttp.ClientTimeout(total=20)) as r:
            if r.status != 200:
                return None, "HTTP %d" % r.status
            data = await r.json(content_type=None)
        items = data.get("data") if isinstance(data, dict) else data
        return (items if isinstance(items, list) else []), ""

    async def rename(self, conv_id, name=""):
        body = {"name": name} if name else {"auto_generate": True}
        async with self.session.post("%s/api/conversations/%s/name" % (self.base, conv_id), json=body,
                                     timeout=aiohttp.ClientTimeout(total=20)) as r:
            return r.status, (await r.text(errors="ignore"))[:200]

    async def delete(self, conv_id):
        async with self.session.delete("%s/api/conversations/%s" % (self.base, conv_id),
                                       timeout=aiohttp.ClientTimeout(total=20)) as r:
            return r.status

    async def upload(self, path):
        p = _Path(path)
        if not p.exists():
            return None, "文件不存在"
        form = aiohttp.FormData()
        form.add_field("file", p.read_bytes(), filename=p.name, content_type="application/octet-stream")
        async with self.session.post(self.base + "/api/files/upload", data=form,
                                     timeout=aiohttp.ClientTimeout(total=120)) as r:
            if r.status not in (200, 201):
                return None, "上传回了 HTTP %d" % r.status
            data = await r.json(content_type=None)
        return (data or {}).get("id"), ""

    async def download(self, url):
        async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=60)) as r:
            if r.status != 200:
                return None, "HTTP %d" % r.status
            return await r.read(), r.headers.get("Content-Disposition", "")


async def attachment_path(event):
    """从这条消息里取第一个文件/图片的本地路径（平台会先下到临时目录）。"""
    try:
        comps = getattr(getattr(event, "message_obj", None), "message", None) or []
    except Exception:
        comps = []
    for comp in comps:
        name = type(comp).__name__.lower()
        # 认文件/图片/语音/视频；也兼容「别的类名但确实带 get_file」的实现
        has_getter = callable(getattr(comp, "get_file", None))
        if name not in ("file", "image", "record", "video") and not has_getter:
            continue
        if name in ("reply", "at", "atall", "plain", "face", "json"):
            continue
        try:
            path = await comp.get_file()
        except Exception:
            path = ""
        if path:
            return path, name
    return "", ""


def file_result(path: str, name: str = ""):
    """把服务器上的文件作为 QQ 文件发出去。拿不到组件就返回 None。"""
    if FileComp is None or _MResult is None:
        return None
    try:
        import os
        return _MResult(chain=[FileComp(name=name or os.path.basename(path), file=path)])
    except Exception:
        return None


@register("astrbot_plugin_haut_ai", "HAUT Vibe Coding Group.", "河工大 AI 助手（Dify 接入 + 会话管理）", "2.7.2")
class HautAiPlugin(Star):
    def __init__(self, context: Context, config=None, *args, **kwargs):
        super().__init__(context)
        self.config = config if isinstance(config, dict) else {}
        self.base = (self.config.get("ai_base") or "https://chat.haut.edu.cn").strip()
        # 工大DeepSeek 是学校发布的通用助手（人人同一个 app_code，像一条网址）
        self.default_app_code = (self.config.get("ai_app_code") or "8CwKb6wDWZvP5NzQ").strip()
        self._wait = {}
        self._noticed = set()
        self.chatting = set()   # uid 集合：这些人开着聊天模式
        self._trace = {}        # uid -> 上次登录轨迹（只写日志，不再对外提供）
        logger.info("[haut_ai] 接入 %s" % self.base)

    def _notice_once(self, uid) -> str:
        if uid in self._noticed:
            return ""
        self._noticed.add(uid)
        return NOTICE + "\n"

    async def _recall(self, event):
        # 私聊不撤回：自己的聊天窗口里删消息既没必要、NapCat 还常失败（用户要求）
        try:
            if event.is_private_chat():
                return True
        except Exception:
            pass
        try:
            raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
            mid = raw.get("message_id") if isinstance(raw, dict) else getattr(raw, "message_id", None)
            fn = getattr(getattr(getattr(event, "bot", None), "api", None), "call_action", None)
            if mid is not None and callable(fn):
                # 撤一次不成就再试一次（NapCat 偶发超时；第二条命令式消息通常能撤掉）
                import asyncio as _a
                for attempt in (1, 2):
                    try:
                        await fn(action="delete_msg", message_id=mid, **_sid_kw(event))
                        return True
                    except Exception:
                        if attempt == 1:
                            await _a.sleep(0.6)
        except Exception as e:
            logger.info("[haut_ai] 撤回失败：%s" % type(e).__name__)
        return False

    def _client(self, auth):
        return AiClient(self.base, auth.get("jwt", ""), auth.get("cookie", ""),
                        jwt_web=auth.get("jwt_web", ""), app_code=auth.get("app_code", ""),
                        input_form=auth.get("input_form") or [])

    @staticmethod
    def _uid(event) -> str:
        try:
            return str(event.get_sender_id() or "")
        except Exception:
            return ""

    # ── 主命令
    @filter.command("AI")
    async def ai(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        uid = self._uid(event)
        raw = (getattr(event, "message_str", "") or "").strip()
        body = re.sub(r"^[/／]?\s*AI\s*", "", raw, flags=re.I).strip() or (arg or "").strip()
        try:
            private = bool(event.is_private_chat())
        except Exception:
            private = False
        auth = ai_session.get(uid)

        KNOWN_CMDS = ("状态", "status",
                      "应用", "apps", "联网", "online", "退出", "logout", "新对话", "对话",
                      "登录", "login", "help")
        is_cmd = (body in KNOWN_CMDS or body == "" or body.startswith((
            "应用 ", "联网 ", "删除对话 ", "选择对话 ", "重命名对话 ", "登录 ")))
        if is_cmd and self._wait.get(uid):
            self._wait.pop(uid, None)      # 打字打到一半又想用命令 → 退出粘贴态

        if (not is_cmd) and self._wait.get(uid, 0) > time.time() - 300:
            self._wait.pop(uid, None)
            if not private:
                yield event.plain_result("凭据只能在私聊里发。")
                return
            recalled = (await self._recall(event)) and private
            jwt = strip_bearer(body) if looks_like_jwt(body) else ""
            if not jwt:
                m = re.search(r"(eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+)", body)
                jwt = m.group(1) if m else ""
            # 优先当「Copy as cURL」解析（两套票 + Cookie + app_code 一次拿全）
            if "curl" in body.lower() or "authorization" in body.lower():
                parsed = parse_curl(body)
                if parsed.get("web") or parsed.get("console") or parsed.get("cookie"):
                    ai_session.put(uid, jwt=parsed.get("console", ""), cookie=parsed.get("cookie", ""),
                                   ttl=TOKEN_TTL, extra={"jwt_web": parsed.get("web", ""),
                                                         "app_code": parsed.get("app_code", "")})
                    kinds = []
                    if parsed.get("console"):
                        kinds.append("Console 票")
                    if parsed.get("web"):
                        kinds.append("Web 票")
                    if parsed.get("cookie"):
                        kinds.append("Cookie")
                    yield event.plain_result(
                        ("凭据那条已撤回。\n" if recalled else "（撤回失败，请手动撤回）\n")
                        + "从 cURL 里收到：%s%s"
                        % ("、".join(kinds) or "（空）",
                           "，app_code=%s" % parsed["app_code"] if parsed.get("app_code") else ""))
                    return

            rest = body[len(jwt):].strip() if jwt else body
            cookie = ""
            m2 = re.search(r"cookie\s*[:：]\s*(.+)", rest, re.I)
            cookie = (m2.group(1) if m2 else rest).strip().strip("`").strip()
            if cookie and "=" not in cookie:
                cookie = ""
            if not jwt and not cookie:
                yield event.plain_result(
                    "没认出凭据。两种都行：\n"
                    "· JWT：`eyJ…` 开头的三段\n"
                    "· Cookie：`session=…; SITE_TOTAL_ID=…`（F12 → 请求头里的 Cookie 整行）")
                return
            payload = jwt_payload(jwt) if jwt else {}
            sub = str(payload.get("sub") or "").lower()
            extra = {}
            jwt_main = jwt
            if "web api" in sub or payload.get("app_code"):
                # 粘的是 Web 票：它要放 authorizationother
                jwt_main = ""
                extra["jwt_web"] = jwt
                extra["app_code"] = str(payload.get("app_code") or "")
            ai_session.put(uid, jwt=jwt_main, cookie=cookie, ttl=TOKEN_TTL, extra=extra)
            kind = "JWT" + (" + Cookie" if cookie else "") if jwt else "只有 Cookie"
            yield event.plain_result(
                ("凭据那条已撤回。\n" if recalled else "（撤回失败，请手动撤回）\n")
                + "已记住凭据（%s，内存 2 小时）。直接 `/AI 问题` 就行。"
                % kind)
            return

        if body in ("登录", "login"):
            if not private:
                yield event.plain_result("登录在**私聊**里做（群里我不能收凭据）。点我头像 → `/AI 登录`。")
                return
            self._wait[uid] = time.time()
            yield event.plain_result(
                "**① 教务直登（先试这个）**　`/AI 登录 学号 密码`\n"
                "   走学校 CAS；我已经补了三处：先访问站点拿 Cookie、票被拒时**重打一次回调**、\n"
                "\n"
                "**② 不行再粘 cURL**（一次拿全两套票 + Cookie）\n"
                "1. 浏览器打开 chat.haut.edu.cn 并登录\n"
                "2. F12 → Network → 随便发一句让页面发请求 → 找 `chat-messages` 那条\n"
                "3. 右键 **Copy as cURL** → 私聊发给我\n\n"
                "为什么要整条 cURL：这个站有**两套票**——\n"
                "  `authorization`（Console）和 `authorizationother`（Web API），\n"
                "  而 app 接口只认**后面那个**，单发 Authorization 一定 401。\n\n"
                "也支持：只发 `Authorization` + `Cookie` 两行（我会自动按 JWT 的 sub 分票）。\n"
                "`/AI 登录 学号 密码` 那条 CAS 自动换票**已被实测证明走不通**（票被拒）。"
            )
            return

        if body.startswith("登录 ") and len(body.split()) >= 3:
            if not private:
                recalled = (await self._recall(event)) and private
                yield event.plain_result(
                    ("那条消息我**已尝试撤回**。" if recalled else "⚠️ 撤回失败，请自己删掉那条。")
                    + "\n登录只在**私聊**里做：点我头像 → `/AI 登录 学号 密码`。")
                return
            if AiLogin is None:
                yield event.plain_result("缺 ai_cas 模块，装包不完整。")
                return
            await self._recall(event)
            parts = body.split()
            sid, pwd = parts[1], parts[2]
            console = web = code = ""
            app = None
            apps = []
            try:
                async with AiLogin(base=self.base) as lg:
                    res = await lg.login(sid, pwd)
                    apps = res.get("apps") or []
                    if res.get("ok"):
                        console0 = res.get("console") or ""
                        uid0 = res.get("user_id") or ""
                        code = self.default_app_code
                        pick_name = self.config.get("ai_app_name") or ""
                        if pick_name and apps:
                            hit = next((a for a in apps if pick_name in (a.get("name") or "")), None)
                            if hit:
                                code = await lg.app_code(console0, hit.get("id")) or code
                        web, _ = await lg.web_token(console0, uid0, code)
                        if web:
                            info = await lg.site_info(console0, web, code)
                            app = {"name": info.get("title") or code, "id": ""}
                            site_inputs = info.get("inputs") or []
            except Exception as e:
                yield event.plain_result("登录出错：%s（%s）" % (e, type(e).__name__))
                return
            pwd = None
            self._trace[uid] = res.get("trace") or []
            logger.info("[haut_ai] 教务直登 ok=%s 应用=%d web票=%s 轨迹=%s"
                        % (res.get("ok"), len(apps), "有" if web else "无",
                           " | ".join((res.get("trace") or [])[-4:])))
            if not res.get("ok"):
                yield event.plain_result(
                    "登录没成功：%s" % res.get("message"))
                return
            if not web:
                yield event.plain_result(
                    "CAS 登录成功（拿到 Console 票），但换不到 Web 票 —— "
                    "app 接口只认 Web 票。\n轨迹：%s"
                    % "；".join((res.get("trace") or [])[-3:]))
                return
            masked = (sid[:3] + "***") if len(sid) > 3 else "***"
            ai_session.put(uid, jwt=res.get("console") or "", cookie=res.get("cookie") or "",
                           ttl=TOKEN_TTL,
                           extra={"jwt_web": web, "app_code": code,
                                  "app_name": (app or {}).get("name") or "",
                                  "app_id": (app or {}).get("id") or "",
                                  "user_id": res.get("user_id") or "",
                                  "apps": [(a.get("id"), a.get("name"), a.get("mode")) for a in apps],
                                  "input_form": site_inputs,
                                  "sid_masked": masked})
            yield event.plain_result(
                self._notice_once(uid)
                + "登录成功：账号 %s\n应用：%s（app_code %s）\n票：Console + Web 都拿到了（内存 2 小时）\n\n"
                "输入项：%s\n\n直接问：`/AI 你好`　换应用：`/AI 应用`"
                % (masked, (app or {}).get("name") or "?", code or "-",
                   "、".join("%s=%s" % (i.get("variable"), i.get("options") or "?")
                             for i in site_inputs) or "（无）"))
            return

        if body in ("联网", "online") or body.startswith("联网 "):
            if not auth:
                yield event.plain_result("先 `/AI 登录 学号 密码`。")
                return
            cur = auth.get("online") or "否"
            arg2 = body[2:].strip() if body.startswith("联网") else ""
            if not arg2:
                yield event.plain_result("联网搜索：**%s**\n切换：`/AI 联网 是` 或 `/AI 联网 否`" % cur)
                return
            amap = {"on": "是", "off": "否", "enable": "是", "disable": "否",
                    "true": "是", "false": "否", "1": "是", "0": "否",
                    "是": "是", "否": "否"}
            val = amap.get(arg2.lower(), "")
            if not val:
                yield event.plain_result("只认：`on` / `off`（也接受 是 / 否）。")
                return
            auth["online"] = val
            yield event.plain_result(
                "联网搜索：**%s**（%s）" % (val, "on" if val == "是" else "off"))
            return

        if body in ("应用", "apps") or body.startswith("应用 "):
            if not auth:
                yield event.plain_result("先 `/AI 登录 学号 密码`。")
                return
            apps = auth.get("apps") or []
            arg2 = body[2:].strip() if body.startswith("应用") else ""
            if not arg2:
                if not apps:
                    yield event.plain_result("没有应用列表（重新登录一次就有了）。")
                    return
                cur = auth.get("app_name") or ""
                lines = ["【AI 应用】共 %d 个（当前：%s）" % (len(apps), cur or "-")]
                for i, (aid, name, mode) in enumerate(apps[:15], 1):
                    lines.append("  %d. %s%s  [%s]" % (i, name, "　← 当前" if name == cur else "", mode))
                lines.append("")
                lines.append("切换：`/AI 应用 3` 或 `/AI 应用 中英文翻译助手`")
                yield event.plain_result("\n".join(lines))
                return
            pick = None
            if arg2.isdigit():
                i = int(arg2) - 1
                if 0 <= i < len(apps):
                    pick = apps[i]
            else:
                pick = next((a for a in apps if arg2 in (a[1] or "")), None)
            if not pick:
                yield event.plain_result("没找到这个应用。发 `/AI 应用` 看列表（用序号）。")
                return
            try:
                async with AiLogin(base=self.base) as lg:
                    code = await lg.app_code(auth.get("jwt", ""), pick[0])
                    web, _ = await lg.web_token(auth.get("jwt", ""), auth.get("user_id", ""), code)
            except Exception as e:
                yield event.plain_result("切换出错：%s" % type(e).__name__)
                return
            if not web:
                yield event.plain_result("换 Web 票失败（app_code=%s）。" % (code or "-"))
                return
            auth["jwt_web"] = web
            auth["app_code"] = code
            auth["app_name"] = pick[1]
            auth["app_id"] = pick[0]
            auth["conv"] = ""
            logger.info("[haut_ai] 切应用 → %s（%s）" % (pick[1], code))
            yield event.plain_result("已切到应用：**%s**（app_code %s），会话已重置。"
                                     % (pick[1], code))
            return

        if body in ("状态", "status", ""):
            if not auth and not private:
                yield event.plain_result(
                    "AI 助手还没登录。**先加机器人好友**，在私聊里发 `/AI 登录 学号 密码`。\n"
                    "（群里不便输密码；登录一次之后，群里也能直接 `/AI 问题`）")
                return
            if not auth:
                yield event.plain_result("AI 助手：**未登录**。私聊 `/AI 登录 学号 密码`。")
                return
            left = int((auth["exp"] - time.time()) / 60)
            have = []
            if auth.get("jwt"):
                have.append("Console 票")
            if auth.get("jwt_web"):
                have.append("Web 票")
            if auth.get("cookie"):
                have.append("Cookie")
            if auth.get("app_name"):
                have.append("应用 " + str(auth.get("app_name")))
            if auth.get("online"):
                have.append("联网 " + str(auth.get("online")))
            yield event.plain_result(
                "AI 助手：**已登录**（剩 %d 分钟）\n凭据：%s%s\n当前会话：%s\n\n"
                "`/新对话` `/对话` `/删除对话` `/AI 问题`"
                % (left, "、".join(have) or "（空）",
                   "，app_code=%s" % auth["app_code"] if auth.get("app_code") else "",
                   auth.get("conv") or "（新对话）"))
            return

        if body in ("退出", "logout"):
            ai_session.drop(uid)
            self._wait.pop(uid, None)
            yield event.plain_result("已清除内存里的 AI 凭据与会话。")
            return

        if body.startswith("下载 "):
            if not auth:
                yield event.plain_result("先登录。")
                return
            url = body.split(None, 1)[1].strip()
            if not url.startswith("http"):
                yield event.plain_result("给一个完整链接（http/https）。")
                return
            try:
                async with self._client(auth) as c:
                    data, disposition = await c.download(url)
            except Exception as e:
                yield event.plain_result("下载失败：%s" % e)
                return
            if not data:
                yield event.plain_result("下载失败：%s" % disposition)
                return
            out_dir = PLUGIN_DIR / "data" / "files"
            out_dir.mkdir(parents=True, exist_ok=True)
            m = re.search(r'filename="?([^";]+)"?', disposition or "")
            fname = (m.group(1) if m else "download-%d.bin" % int(time.time()))[:60]
            path = out_dir / ("%s-%s" % (uid[-4:], fname))
            path.write_bytes(data)
            res = file_result(str(path), fname)
            if res is not None:
                yield event.plain_result("已取到文件（%d 字节），下面发给你：" % len(data))
                yield res
                return
            yield event.plain_result("已下载 %d 字节 → %s\n（这个 AstrBot 版本没有 File 组件，只能给路径）"
                                     % (len(data), path))
            return

        if not auth:
            yield event.plain_result("AI 助手：**未登录**。私聊 `/AI 登录 学号 密码`。")
            return
        if not body:
            yield event.plain_result("用法：`/AI 你的问题`　`/新对话`　`/对话`")
            return
        notice = self._notice_once(uid)
        inputs = None
        if auth.get("online"):
            inputs = {"online": auth["online"]}
        try:
            async with self._client(auth) as c:
                res = await c.chat(body, auth.get("conv", ""), inputs=inputs)
        except Exception as e:
            yield event.plain_result("请求出错：%s（%s）" % (e, type(e).__name__))
            return
        if not res.get("ok"):
            logger.info("[haut_ai] 提问失败 status=%s err=%s"
                        % (res.get("status"), (res.get("error") or "")[:80]))
            if res.get("status") == 401:
                ai_session.drop(uid)
            yield event.plain_result(notice + "AI 回答失败：%s" % res.get("error"))
            return
        if res.get("conversation_id"):
            auth["conv"] = res["conversation_id"]
        answer = res["answer"]
        if len(answer) > 1500:
            answer = answer[:1500] + "\n…（截断，完整内容请在网页看）"
        tail = ""
        usage = res.get("usage") or {}
        if usage:
            tail += "\n\n— tokens in %s / out %s" % (usage.get("prompt_tokens", "?"),
                                                     usage.get("completion_tokens", "?"))
        urls = links_in(answer)
        if urls:
            tail += "\n\n链接：" + " ".join(urls[:3])
        yield event.plain_result(notice + answer + tail)

    # ── 聊天模式：/chat on|off|status
    @filter.command("chat")
    async def chat_mode(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        uid = self._uid(event)
        act = (arg or "").strip().lower()
        auth = ai_session.get(uid)
        if act in ("on", "开", "开启"):
            if not auth:
                yield event.plain_result(
                    "**先加机器人好友**，私聊发 `/AI 登录 学号 密码` 登录一次，再开聊天模式。\n"
                    "（或者教务 `/登录 学号 密码`，会顺手把 AI 也登上）")
                return
            self.chatting.add(uid)
            logger.info("[haut_ai] 聊天模式开（%d 人在用）" % len(self.chatting))
            yield event.plain_result(
                "聊天模式：**开**。接下来这个会话里的普通消息我都会转给学校 AI。\n"
                "关掉发 `/chat off`。（提醒：这是学校部署的 AI，内容会被记录；不许聊违规违法内容）")
            return
        if act in ("off", "关", "关闭"):
            self.chatting.discard(uid)
            yield event.plain_result("聊天模式：**关**。要用再发 `/chat on`。")
            return
        if act in ("状态", "status", ""):
            on = uid in self.chatting
            yield event.plain_result("聊天模式：%s%s" % ("**开**" if on else "**关**",
                                                     "" if auth else "（还没登录 AI）"))
            return
        yield event.plain_result("用法：`/chat on` 开　`/chat off` 关　`/chat` 看状态")

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def auto_chat(self, event: AstrMessageEvent):
        """聊天模式开着时，把普通消息转给 AI。"""
        uid = self._uid(event)
        if uid not in self.chatting:
            return
        # 这条事件本身是不是「命令」——是就绝不能再转给 AI
        try:
            if bool(getattr(event, "is_at_or_wake_command", False)):
                return
        except Exception:
            pass
        text = (getattr(event, "message_str", "") or "").strip()
        if not text or text.startswith("/") or text.startswith("／"):
            return
        # 去掉所有 @某人 前缀、再剥掉斜杠，看首词是不是命令
        probe = text
        m_at = re.match(r"^(?:@\S+\s*)+", probe)
        if m_at:
            probe = probe[m_at.end():]
        probe = probe.lstrip("/／ ").strip()
        first = re.split(r"[\s,，:：]+", probe, maxsplit=1)[0].lower() if probe else ""
        if first in CHAT_CMDS or first in ("on", "off", "开", "关"):
            return
        auth = ai_session.get(uid)
        if not auth:
            self.chatting.discard(uid)
            yield event.plain_result("AI 凭据过期了，聊天模式自动关闭。私聊 `/AI 登录 学号 密码` 重新登录。")
            return
        try:
            async with self._client(auth) as c:
                res = await c.chat(text, auth.get("conv", ""))
        except Exception as e:
            yield event.plain_result("AI 出错：%s" % type(e).__name__)
            return
        if not res.get("ok"):
            yield event.plain_result("AI 没答上来：%s" % res.get("error"))
            return
        if res.get("conversation_id"):
            auth["conv"] = res["conversation_id"]
        answer = res["answer"]
        if len(answer) > 1500:
            answer = answer[:1500] + "\n…（截断）"
        yield event.plain_result(answer)

    # ── 会话管理
    @filter.command("新对话")
    async def new_conv(self, event: AstrMessageEvent):
        uid = self._uid(event)
        auth = ai_session.get(uid)
        if not auth:
            yield event.plain_result("还没登录。私聊 `/AI 登录 学号 密码`。")
            return
        auth["conv"] = ""
        yield event.plain_result("已开新对话（本地上下文清空）。下一条 `/AI 问题` 会建新会话。")

    async def _list(self, auth, limit=20):
        async with self._client(auth) as c:
            return await c.conversations(limit)

    @filter.command("对话")
    async def list_conv(self, event: AstrMessageEvent):
        uid = self._uid(event)
        auth = ai_session.get(uid)
        if not auth:
            yield event.plain_result("还没登录。")
            return
        try:
            items, err = await self._list(auth)
        except Exception as e:
            yield event.plain_result("拉会话失败：%s" % e)
            return
        if items is None:
            yield event.plain_result("拉会话失败：%s" % err)
            return
        logger.info("[haut_ai] 会话列表 %d 条" % len(items))
        if not items:
            yield event.plain_result("还没有会话。发 `/AI 问题` 建第一个。")
            return
        cur = auth.get("conv") or ""
        lines = ["【会话】%d 个（按接口返回顺序；不用时间戳排序——那个字段有 bug）" % len(items)]
        for i, it in enumerate(items[:15], 1):
            cid = str(it.get("id") or "")
            lines.append("  %d. %s%s" % (i, str(it.get("name") or "（未命名）")[:24],
                                         "　← 当前" if cid == cur else ""))
        lines.append("")
        lines.append("切换：`/选择对话 2`　删除：`/删除对话 2`　重命名：`/重命名对话 新名字`")
        yield event.plain_result("\n".join(lines))

    async def _resolve_conv(self, auth, token: str):
        token = (token or "").strip()
        if not token:
            return auth.get("conv") or ""
        if token.isdigit():
            items, _ = await self._list(auth, 50)
            if not items:
                return ""
            i = int(token) - 1
            if 0 <= i < len(items):
                return str(items[i].get("id") or "")
            return ""
        return token

    @filter.command("选择对话")
    async def select_conv(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        uid = self._uid(event)
        auth = ai_session.get(uid)
        if not auth:
            yield event.plain_result("还没登录。")
            return
        cid = await self._resolve_conv(auth, arg)
        if not cid:
            yield event.plain_result("没找到那个会话。先 `/对话` 看列表（用序号）。")
            return
        auth["conv"] = cid
        yield event.plain_result("已切到会话 %s…（之后 `/AI 问题` 接着这里聊）" % cid[:8])

    @filter.command("删除对话")
    async def delete_conv(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        uid = self._uid(event)
        auth = ai_session.get(uid)
        if not auth:
            yield event.plain_result("还没登录。")
            return
        cid = await self._resolve_conv(auth, arg)
        if not cid:
            yield event.plain_result("要删哪个？`/删除对话 2`（序号来自 `/对话`）")
            return
        try:
            async with self._client(auth) as c:
                status = await c.delete(cid)
        except Exception as e:
            yield event.plain_result("删除失败：%s" % e)
            return
        if status not in (200, 204):
            yield event.plain_result("删除失败：HTTP %d" % status)
            return
        logger.info("[haut_ai] 删除会话 %s → HTTP %d" % (cid[:8], status))
        if status not in (200, 204):
            yield event.plain_result("删除失败：HTTP %d" % status)
            return
        if auth.get("conv") == cid:
            auth["conv"] = ""
        yield event.plain_result("已删除会话 %s…（HTTP %d，上下文彻底没了，不可恢复）" % (cid[:8], status))

    def _body_rest(self, event) -> str:
        """「命令之后」那整段（读 message_str，防 GreedyStr 只给第一个词）。"""
        raw = str(getattr(event, "message_str", "") or "").strip()
        if not raw:
            return ""
        return re.sub(r"^[/／]?\s*\S+\s*", "", raw, count=1).strip()

    @filter.command("重命名对话")
    async def rename_conv(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        uid = self._uid(event)
        auth = ai_session.get(uid)
        if not auth:
            yield event.plain_result("还没登录。")
            return
        conv = auth.get("conv") or ""
        if not conv:
            yield event.plain_result("当前没有会话。先 `/AI 问题` 建一个。")
            return
        name = self._body_rest(event) or (arg or "").strip()
        try:
            async with self._client(auth) as c:
                status, body_text = await c.rename(conv, name)
        except Exception as e:
            yield event.plain_result("重命名失败：%s" % e)
            return
        if status != 200:
            yield event.plain_result("重命名失败：HTTP %d %s" % (status, body_text[:100]))
            return
        yield event.plain_result("已重命名为：%s" % (name or "（自动生成）"))

    @filter.command("对话文件")
    async def chat_with_file(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        uid = self._uid(event)
        auth = ai_session.get(uid)
        if not auth:
            yield event.plain_result("还没登录。")
            return
        attached, kind = await attachment_path(event)
        parts = (self._body_rest(event) or (arg or "").strip()).split(None, 1)
        if attached:
            path = attached
            question = (arg or "").strip() or "这份文件讲了什么？"
        elif len(parts) >= 2:
            path, question = parts[0], parts[1]
        else:
            yield event.plain_result(
                "两种用法：\n"
                "① 直接把文件发给我（可附一句话说明），我上传后提问\n"
                "② `/对话文件 <服务器上的路径> <你的问题>`（给运维/自用）\n"
                "（QQ 里的图片能读，但要先落在服务器上才能上传给 AI）")
            return
        notice = self._notice_once(uid)
        try:
            async with self._client(auth) as c:
                fid, err = await c.upload(path)
                logger.info("[haut_ai] 上传 %s → file_id=%s %s"
                            % (str(path)[-28:], fid or "无", err or ""))
                if not fid:
                    yield event.plain_result("上传失败：%s" % err)
                    return
                res = await c.chat(question, auth.get("conv", ""),
                                   files=[{"type": "document", "transfer_method": "local_file", "url": fid}])
        except Exception as e:
            yield event.plain_result("出错：%s（%s）" % (e, type(e).__name__))
            return
        if not res.get("ok"):
            yield event.plain_result(notice + "回答失败：%s" % res.get("error"))
            return
        if res.get("conversation_id"):
            auth["conv"] = res["conversation_id"]
        answer = res["answer"]
        if len(answer) > 1200:
            answer = answer[:1200] + "\n…（截断）"
        yield event.plain_result(notice + "已带上文件提问。\n\n" + answer)
