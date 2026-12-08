"""OneBot 能力探针：把「这条 NapCat 连接到底能干什么」量出来，不靠猜。

为什么需要它
------------
`aiocqhttp.exceptions.ApiNotAvailable` 在 aiocqhttp 1.4.4 里只有三个抛出点
（`api_impl.py`）：HttpApi 没有 api_root、WebSocketReverseApi 选不出可用的 WS
连接、UnifiedApi 两条路都失败。它**不是**「对面不支持这个 action」——
对面真拒绝时抛的是 `ActionFailed`（带 retcode 与 message），对面不回话时是
`NetworkError('WebSocket API call timeout')`。所以：

  · 一堆 ApiNotAvailable（尤其是异常文本为空） ⇒ 调用根本没送到 NapCat，
    问题在「选哪条连接」这一层（self_id 对不上 / 连接数不是 1 / 断线）；
  · 文字能通、record/file 回 ActionFailed          ⇒ 才是 NapCat 拒收媒体。

命令
----
  /ob连接          只看连接事实：几条 api 客户端、X-Self-ID 各是什么、本事件
                   self_id 命中没有、有没有配 HTTP api_root、超时多少。
  /ob能力          跑一组只读 action（get_login_info / get_status / can_send_* …），
                   逐个报告 OK / ActionFailed(retcode) / ApiNotAvailable / 超时。
  /ob能力 发       额外真的发一次文件（小 txt）与一次语音（需配 record_file），
                   这是判定「媒体能不能发」的唯一硬证据。

输出同时写进 `data/onebot_probe.json`，失败行也进日志（WARNING），方便截图。
作者：HAUT Vibe Coding Group.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

try:
    from astrbot.api import logger
except Exception:  # 本地调试
    import logging

    logger = logging.getLogger("onebot_probe")

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

DATA = Path(__file__).parent / "data"
RESULT_FILE = DATA / "onebot_probe.json"

# 只读、无副作用的 action；can_send_* 有些实现没有，会回 ActionFailed，属于正常
READ_ACTIONS = (
    "get_login_info",
    "get_version_info",
    "get_status",
    "can_send_image",
    "can_send_record",
    "get_group_list",
)


def _clip(data, limit: int = 120) -> str:
    try:
        s = json.dumps(data, ensure_ascii=False, sort_keys=True)
    except Exception:
        s = str(data)
    return s if len(s) <= limit else s[:limit] + "…"


def _self_id_of(event) -> str:
    """尽力从事件里取机器人自己的 QQ 号（字符串形式）。"""
    cands = []
    mo = getattr(event, "message_obj", None)
    if mo is not None:
        cands.append(getattr(mo, "self_id", None))
    for name in ("self_id", "get_self_id"):
        obj = getattr(event, name, None)
        try:
            if callable(obj):
                obj = obj()
        except Exception:
            obj = None
        cands.append(obj)
    for c in cands:
        if c:
            s = str(c).strip()
            if s and s != "None":
                return s
    return ""


def _client_of(event):
    """拿到 aiocqhttp 的 CQHttp 对象（有 call_action 的那个）。"""
    cands = []
    for name in ("bot", "client", "platform"):
        obj = getattr(event, name, None)
        if obj is not None:
            cands.append(obj)
            inner = getattr(obj, "api", None)
            if inner is not None:
                cands.append(inner)
    for c in cands:
        if callable(getattr(c, "call_action", None)):
            return c
    return None


def _headers_of(ws) -> dict:
    out = {}
    try:
        h = ws.headers
    except Exception:
        return out
    for key in ("X-Self-ID", "X-Client-Role", "User-Agent"):
        try:
            v = h.get(key)
        except Exception:
            v = None
        if v:
            out[key] = str(v)
    return out


def _conn_facts(event, client) -> dict:
    """连接事实：只读属性，不碰网络。"""
    facts = {
        "self_id": _self_id_of(event),
        "api_clients": [],
        "event_clients": 0,
        "api_root": "",
        "timeout": None,
        "aiocqhttp": "",
        "client_found": bool(client),
    }
    api = getattr(client, "_api", None) or getattr(client, "api", None)
    wsr = getattr(api, "_wsr_api", None)
    http = getattr(api, "_http_api", None)
    if wsr is not None:
        clients = getattr(wsr, "_api_clients", None) or {}
        try:
            for sid, ws in dict(clients).items():
                facts["api_clients"].append({"key": str(sid), "headers": _headers_of(ws)})
        except Exception:
            pass
        try:
            facts["event_clients"] = len(getattr(wsr, "_event_clients", None) or ())
        except Exception:
            pass
        facts["timeout"] = getattr(wsr, "_timeout_sec", None)
    if http is not None:
        facts["api_root"] = str(getattr(http, "_api_root", "") or "")
    facts["self_id_hit"] = bool(facts["self_id"]) and any(
        c["key"] == facts["self_id"] for c in facts["api_clients"]
    )
    try:
        import aiocqhttp  # noqa: F401

        facts["aiocqhttp"] = str(getattr(aiocqhttp, "__version__", "") or "已装")
    except Exception:
        facts["aiocqhttp"] = "（导入不到，可能不是 aiocqhttp 连接）"
    return facts


def _err_line(r: dict) -> str:
    if r.get("ok"):
        return "OK（%sms）%s" % (r.get("ms"), (r.get("data") or ""))
    kind = r.get("err") or "?"
    if kind == "ApiNotAvailable":
        return "ApiNotAvailable —— 没送到 NapCat（异常文本 %r）" % (r.get("str") or "")
    if kind == "ActionFailed":
        return "ActionFailed retcode=%s %s" % (r.get("retcode"), (r.get("message") or "")[:80])
    if kind in ("NetworkError", "TimeoutError", "CancelledError"):
        return "%s —— 对面没回包（%sms）" % (kind, r.get("ms"))
    if kind == "TypeError":
        return "TypeError —— 调用签名不对：%s" % (r.get("str") or "")[:60]
    return "%s：%s" % (kind, (r.get("str") or "")[:80])


def judge(facts: dict, results: list) -> tuple:
    """把「连接事实 + 逐个 action 的结果」压成一句裁决。"""
    if not results:
        return ("EMPTY", "一条都没测到（客户端没拿到），先看 /ob连接。")
    errs = [r for r in results if not r.get("ok")]
    na = [r for r in errs if r.get("err") == "ApiNotAvailable"]
    if len(na) == len(results):
        return (
            "CONN",
            "全部 ApiNotAvailable：这些调用一条都没送到 NapCat。修连接/修调用，不是改卡片。",
        )
    if not facts.get("self_id_hit") and not facts.get("api_root"):
        return (
            "SELECTOR",
            "本事件 self_id=%s，但 api 客户端只有 %s：不带 self_id 的调用会被直接判 ApiNotAvailable。"
            % (facts.get("self_id") or "（空）",
               [c["key"] for c in facts.get("api_clients") or []] or "（空）"),
        )
    read_ok = any(r.get("ok") for r in results if r.get("kind") == "read")
    media = [r for r in results if r.get("kind") == "send" and r.get("action") in ("record", "file")]
    if media and all(r.get("err") == "ActionFailed" for r in media) and read_ok:
        return (
            "MEDIA_REFUSED",
            "文字能通、媒体被 NapCat 明确拒绝（ActionFailed）：这条连接确实发不了语音/文件 → 默认改卡片。",
        )
    if all(r.get("ok") for r in results):
        return ("OK", "列出来的 action 全部可用。")
    return ("MIXED", "部分可用，逐行看上面的结果。")


@register("astrbot_plugin_onebot_probe", "HAUT Vibe Coding Group.",
          "OneBot 能力探针：量出这条 NapCat 连接开放了哪些 action，区分「没送到」与「被拒绝」。",
          "1.0.0")
class OneBotProbePlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config = config or {}
        try:
            DATA.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass

    # ── 工具
    def _timeout(self) -> float:
        try:
            return max(3.0, float(self.config.get("timeout") or 15))
        except Exception:
            return 15.0

    def _is_admin(self, event) -> bool:
        owners = [str(x).strip() for x in (self.config.get("owner_ids") or []) if str(x).strip()]
        try:
            uid = str(event.get_sender_id())
        except Exception:
            uid = ""
        if uid and uid in owners:
            return True
        for m in ("is_admin", "is_owner"):
            fn = getattr(event, m, None)
            try:
                if callable(fn) and fn():
                    return True
            except Exception:
                pass
        return not owners and not self.config.get("owner_only")

    def _target(self, event):
        gid = ""
        try:
            gid = str(getattr(getattr(event, "message_obj", None), "group_id", "") or "")
        except Exception:
            gid = ""
        if gid:
            return ("group", gid)
        try:
            return ("private", str(event.get_sender_id()))
        except Exception:
            return ("private", "")

    async def _probe(self, client, action: str, params: dict, kind: str = "read",
                     with_self_id: str = "") -> dict:
        p = dict(params or {})
        if with_self_id:
            p["self_id"] = int(with_self_id) if with_self_id.isdigit() else with_self_id
        t0 = time.time()
        row = {"action": action, "kind": kind, "ok": False, "ms": 0,
               "err": "", "str": "", "retcode": None, "message": "", "data": ""}
        try:
            data = await asyncio.wait_for(client.call_action(action, **p), timeout=self._timeout())
            row["ok"] = True
            row["data"] = _clip(data)
        except Exception as e:  # noqa: BLE001
            row["err"] = type(e).__name__
            row["str"] = str(e) or ""
            row["retcode"] = getattr(e, "retcode", None)
            res = getattr(e, "result", None)
            if isinstance(res, dict):
                row["message"] = str(res.get("message") or res.get("wording") or "")
        row["ms"] = int((time.time() - t0) * 1000)
        if not row["ok"]:
            logger.warning("[onebot_probe] %s -> %s msg=%r" % (action, _err_line(row), row["str"]))
        return row

    def _save(self, payload: dict) -> None:
        try:
            DATA.mkdir(parents=True, exist_ok=True)
            tmp = RESULT_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(RESULT_FILE)
        except Exception as e:
            logger.info("[onebot_probe] 写结果失败：%s" % e)

    def _facts_text(self, facts: dict) -> str:
        lines = ["连接事实"]
        clients = facts.get("api_clients") or []
        if clients:
            bits = []
            for c in clients:
                h = c.get("headers") or {}
                bits.append("%s(role=%s)" % (c.get("key"), h.get("X-Client-Role", "?")))
            lines.append("· api 客户端 %d 条：%s" % (len(clients), "、".join(bits)))
        else:
            lines.append("· api 客户端 0 条（NapCat 那条反向 WS 不是 api/universal 角色，或者根本没连上）")
        lines.append("· event 客户端：%s 条" % facts.get("event_clients"))
        lines.append("· HTTP api_root：%s" % (facts.get("api_root") or "未配置（AstrBot 只走反向 WS）"))
        lines.append("· 本事件 self_id：%s → %s" % (
            facts.get("self_id") or "（取不到）",
            "命中某条 api 客户端" if facts.get("self_id_hit") else "**没命中任何 api 客户端**"))
        lines.append("· api 超时：%s 秒；aiocqhttp：%s" % (facts.get("timeout"), facts.get("aiocqhttp")))
        n = len(clients)
        if n > 1:
            lines.append("· 注意：客户端 %d 条 ⇒ 不带 self_id 的调用（比如适配器 send_by_session 那条路）会直接 ApiNotAvailable。" % n)
        elif n == 0:
            lines.append("· 注意：0 条 ⇒ 所有 call_action 都会 ApiNotAvailable，文字也发不出去。")
        return "\n".join(lines)

    # ── 命令
    @filter.command("ob连接")
    async def conn(self, event: AstrMessageEvent):
        """/ob连接：只看连接事实（几条 api 客户端、X-Self-ID、本事件 self_id 命中没）。"""
        client = _client_of(event)
        facts = _conn_facts(event, client)
        self._save({"at": time.time(), "kind": "conn", "facts": facts})
        yield event.plain_result(self._facts_text(facts))

    @filter.command("ob能力")
    async def capability(self, event: AstrMessageEvent, arg: str = ""):
        """/ob能力：跑一组只读 action；后面加「发」会真发一次文件（配了 record_file 再发语音）。"""
        client = _client_of(event)
        if client is None:
            yield event.plain_result("拿不到 OneBot 客户端：这条消息不是 aiocqhttp 平台来的，或者 event.bot 被换掉了。")
            return
        facts = _conn_facts(event, client)
        sid = facts.get("self_id") or ""
        results = []
        for action in READ_ACTIONS:
            results.append(await self._probe(client, action, {}, kind="read", with_self_id=sid))

        # 不带 self_id 再打一次最轻的一个：区分「只是 self_id 不匹配」与「真的没连接」
        no_sid = await self._probe(client, "get_login_info", {}, kind="read", with_self_id="")
        results.append(dict(no_sid, action="get_login_info(不带 self_id)"))

        do_send = "发" in str(arg or "")
        if do_send:
            if not self._is_admin(event):
                yield event.plain_result("发媒体这步要管理员来，先看只读结果。")
                do_send = False
        if do_send:
            kind, tid = self._target(event)
            probe_txt = DATA / "onebot_probe_ping.txt"
            try:
                probe_txt.write_bytes(b"onebot probe\n")
            except Exception:
                probe_txt = None
            if probe_txt is not None:
                if kind == "group":
                    results.append(await self._probe(
                        client, "upload_group_file", {"group_id": int(tid), "file": "file://" + str(probe_txt),
                                                      "name": "onebot_probe.txt"}, kind="send", with_self_id=sid))
                else:
                    results.append(await self._probe(
                        client, "upload_private_file", {"user_id": int(tid), "file": "file://" + str(probe_txt),
                                                       "name": "onebot_probe.txt"}, kind="send", with_self_id=sid))
            rec = str(self.config.get("record_file") or "").strip()
            if rec and Path(rec).is_file():
                import base64

                b64 = "base64://" + base64.b64encode(Path(rec).read_bytes()).decode("ascii")
                seg = [{"type": "record", "data": {"file": b64}}]
                if kind == "group":
                    results.append(await self._probe(
                        client, "send_group_msg", {"group_id": int(tid), "message": seg},
                        kind="send", with_self_id=sid))
                else:
                    results.append(await self._probe(
                        client, "send_private_msg", {"user_id": int(tid), "message": seg},
                        kind="send", with_self_id=sid))
            else:
                results.append({"action": "record", "kind": "send", "ok": False, "ms": 0,
                                "err": "Skipped", "str": "没配 record_file（要判定语音，先在一个音频路径上配好再跑 /ob能力 发）",
                                "retcode": None, "message": "", "data": ""})

        verdict, why = judge(facts, results)
        out = [self._facts_text(facts), "", "逐个 action"]
        for r in results:
            out.append("· %s：%s" % (r["action"], _err_line(r)))
        out += ["", "裁决：%s —— %s" % (verdict, why)]
        if verdict == "CONN":
            out.append("下一步：在 NapCat 的网络配置里确认那条反向 WS 是 universal/api 角色；AstrBot 平台页确认 6199 已启用。")
        elif verdict == "SELECTOR":
            out.append("下一步：插件这边所有 OneBot 调用都要带 self_id（点歌 v1.3.8 已经这么做）；连接不用动。")
        elif verdict == "MEDIA_REFUSED":
            out.append("下一步：点歌默认改卡片，语音只作可选（回 /点歌 1 卡片 也能单次指定）。")
        self._save({"at": time.time(), "kind": "capability", "facts": facts,
                    "results": results, "verdict": verdict})
        yield event.plain_result("\n".join(out))

    @filter.command("ob帮助")
    async def help_cmd(self, event: AstrMessageEvent):
        """/ob帮助：探针用法（连接事实 / 只读能力 / 真发一次）。"""
        yield event.plain_result(
            "OneBot 探针\n"
            "/ob连接 —— 看连接事实（几条 api 客户端、self_id 命中没）\n"
            "/ob能力 —— 跑一组只读 action\n"
            "/ob能力 发 —— 额外真发一次文件（+ 配了 record_file 时发一次语音）\n"
            "结果落盘：data/onebot_probe.json")
