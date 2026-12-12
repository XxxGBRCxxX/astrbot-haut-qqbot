"""校园第三方平台（完美校园 / 闪动校园）—— 各自独立的登录。

**和教务助手分家的理由**：这三个都不是学校教务系统，账号体系也各不相同：

| 平台 | 登录要什么 | 能做什么 | 边界 |
|---|---|---|---|
| 完美校园 | **只要学号**（接口不带密码） | `/查房间`、`/查水电 [房间]` | 只查本校（河南工大 customerCode=43） |
| 闪动校园 | 账号 + 密码（需自部署服务） | `/跑步` 看记录/围栏 | **不代跑**（逆向 + 作弊） |

三个平台的登录命令都走同一个入口，靠第一个词区分：

```
/登录 完美校园 2023123456
/登录 闪动校园 13800138003 密码
```

**账号只在私聊输**，收到即撤回；密码只用于当次登录、不落盘、不进日志。
完美校园只记学号（它本来就不需要密码），
"""

import json
import re
import time

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter


def _rest(event, *cmds) -> str:
    """拿「命令之后」的整段文字（保留内部空格）。

    部分 AstrBot 版本里 `GreedyStr` 只给第一个词，`/查水电 1234 图` 会把「图」吃掉。
    """
    raw = str(getattr(event, "message_str", "") or "").strip()
    for name in [c for c in (cmds or ()) if c]:
        for head in ("/" + name, "／" + name):
            if raw.startswith(head):
                rest = raw[len(head):]
                if not rest or rest[0] in " \t\u3000":
                    return rest.strip()
    parts = raw.split(None, 1)
    return parts[1].strip() if len(parts) > 1 else ""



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

import importlib.util
import sys as _sys
from pathlib import Path as _Path

PLUGIN_DIR = _Path(__file__).parent
DATA_ROOT = PLUGIN_DIR.parents[1]
DATA_FILE = PLUGIN_DIR / "data.json"

try:
    import shandong_client as sd
except Exception:
    sd = None

COOKIE_TTL = 2 * 3600


def _load_card():
    """按文件路径加载 haut_card（**不用 import 缓存**）。

    AstrBot 热重载插件时不会清 sys.modules，`import haut_card` 会拿到旧版模块
    （于是出现 `module 'haut_card' has no attribute 'load_mode'`）。
    这里按 mtime 生成唯一模块名，升级后立刻生效。
    """
    import importlib.util as _ilu
    import sys as _sys
    from pathlib import Path as _P
    base = _P(__file__).resolve().parent
    cand = [base / "haut_card.py", base.parent / "astrbot_plugin_haut_jwc" / "haut_card.py"]
    path = next((c for c in cand if c.exists()), None)
    if path is None:
        return None
    try:
        tag = "haut_card_%d" % int(path.stat().st_mtime)
        mod = _sys.modules.get(tag)
        if mod is not None:
            return mod
        spec = _ilu.spec_from_file_location(tag, path)
        mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _sys.modules[tag] = mod
        return mod
    except Exception:
        return None


_JWC_CACHE = {}


def _jwc():
    """按路径加载教务助手的 jwc_client（**不用 import 缓存**）。

    以前是 `from jwc_client import ...` 写在模块顶部：只要那一句在你机器上失败
    （路径/SYS 环境/旧缓存），整个插件就永久 ZfClient=None，表现为「服务器缺 aiohttp 或 jwc_client」。
    现在改成用到时才加载，并把真实异常抛出来。
    """
    import importlib.util as _ilu
    import sys as _sys
    from pathlib import Path as _P
    path = _P(__file__).resolve().parent.parent / "astrbot_plugin_haut_jwc" / "jwc_client.py"
    if not path.exists():
        raise RuntimeError("找不到 jwc_client.py（教务助手插件没装？%s）" % path)
    tag = "jwc_client_%d" % int(path.stat().st_mtime)
    mod = _sys.modules.get(tag)
    if mod is None:
        spec = _ilu.spec_from_file_location(tag, path)
        mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _sys.modules[tag] = mod
    return mod


def mask(text: str) -> str:
    """学号 / 手机号：**只显示前 3 位**。"""
    v = str(text or "").strip()
    if not v:
        return ""
    if len(v) <= 3:
        return v[0] + "**"
    return v[:3] + "***"


def hide_name(text: str) -> str:
    """姓名全隐藏。"""
    return "同学" if str(text or "").strip() else ""


def mask_room(text: str) -> str:
    """房间号：保留楼栋，房号打掉。"""
    v = str(text or "").strip()
    if not v:
        return ""
    for sep in ("_", "-"):
        parts = v.rsplit(sep, 1)
        if len(parts) == 2 and parts[1].isdigit():
            return parts[0] + sep + "****"
    return (v[:6] + "****") if len(v) > 10 else (v[:4] + "****")


def m_chart():
    """平台插件自带的折线图模块（不再依赖教务助手的 haut_card）。"""
    try:
        import importlib.util as _ilu
        import sys as _sys
        from pathlib import Path as _P
        path = _P(__file__).resolve().parent / "chart.py"
        if not path.exists():
            return None
        tag = "svc_chart_%d" % int(path.stat().st_mtime)
        mod = _sys.modules.get(tag)
        if mod is None:
            spec = _ilu.spec_from_file_location(tag, path)
            mod = _ilu.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _sys.modules[tag] = mod
        return mod
    except Exception:
        return None


def m_card():
    """按路径加载 haut_card（绕开 sys.modules 缓存）。"""
    try:
        import importlib.util as _ilu
        import sys as _sys
        from pathlib import Path as _P
        path = _P(__file__).resolve().parent.parent / "astrbot_plugin_haut_jwc" / "haut_card.py"
        if not path.exists():
            return None
        tag = "haut_card_%d" % int(path.stat().st_mtime)
        mod = _sys.modules.get(tag)
        if mod is None:
            spec = _ilu.spec_from_file_location(tag, path)
            mod = _ilu.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _sys.modules[tag] = mod
        return mod
    except Exception:
        return None


def _nick_of(event) -> str:
    try:
        return str(event.get_sender_name() or "").strip()
    except Exception:
        return ""


def _priv(event) -> bool:
    try:
        return bool(event.is_private_chat())
    except Exception:
        return False


def disp_sid(event, sid: str) -> str:
    """学号：私聊全显示，群里只留前 3 位。"""
    return str(sid or "") if _priv(event) else mask(sid)


def disp_room(event, room: str) -> str:
    """房间号：私聊全显示，群里隐去房号。"""
    return str(room or "") if _priv(event) else mask_room(room)


def load_data() -> dict:
    if DATA_FILE.exists():
        try:
            d = json.loads(DATA_FILE.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:
            pass
    return {}


def save_data(d: dict) -> None:
    DATA_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")


def _uid(event) -> str:
    try:
        return str(event.get_sender_id() or "")
    except Exception:
        return ""


def _private(event) -> bool:
    try:
        return bool(event.is_private_chat())
    except Exception:
        return False


@register("astrbot_plugin_haut_services", "HAUT Vibe Coding Group.",
          "校园第三方平台：完美校园 / 闪动校园（各自登录）", "1.22.3")
class HautServicesPlugin(Star):
    def __init__(self, context: Context, config=None, *args, **kwargs):
        super().__init__(context)
        self.config = config if isinstance(config, dict) else {}
        self.data = load_data()
        self._sd_pending = {}   # uid -> (phone, pwd, ts)：等用户确认「会顶掉手机上登录」
        # 学习通已整体移除：把历史残留的 xxt_* 键清掉
        for rec in self.data.values():
            if isinstance(rec, dict):
                for k in [k for k in rec if str(k).startswith("xxt_")]:
                    rec.pop(k, None)
        logger.info("[haut_services] 已加载 %d 人的平台账号" % len(self.data))

    # ── 小工具
    async def _recall(self, event) -> bool:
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
            logger.info("[haut_services] 撤回失败：%s" % type(e).__name__)
        return False

    def _wanxiao(self, sid: str):
        return _jwc().ZfClient()

    async def _card(self, event, title: str, rows):
        """画查询卡（圆角 QQ 头像）；画不出来回 None，调用方退回文字。"""
        hc = _load_card()
        if hc is None:
            return None
        uid = _uid(event)
        rec = (self.data.get(uid) or {})
        live = ""
        try:
            live = str(getattr(event, "get_sender_name", lambda: "")() or "").strip()
        except Exception:
            live = ""
        if live and rec.get("qq_nick") != live:
            self.data.setdefault(uid, {})["qq_nick"] = live
            save_data(self.data)
        nick = (str(rec.get("custom_nick") or "") or live
                or str(rec.get("qq_nick") or "") or ("同学" + uid[-4:]))
        avatar = b""
        try:
            if aiohttp is not None:
                async with aiohttp.ClientSession() as sess:
                    avatar = await hc.fetch_avatar(sess, uid)
        except Exception:
            avatar = b""
        mode = getattr(hc, "load_mode", lambda: "带头像图片")()
        if mode == getattr(hc, "MODE_TEXT", "纯文字"):
            logger.info("[haut_services] 显示模式=纯文字，跳过画卡")
            return None
        import asyncio
        import time as _t
        t0 = _t.time()
        try:
            path = await asyncio.to_thread(hc.render_card, nick, title, rows, avatar,
                                           True, mode == getattr(hc, "MODE_AVATAR", "带头像图片"))
        except Exception as e:
            logger.info("[haut_services] 画卡失败：%s（%s）" % (e, type(e).__name__))
            return None
        logger.info("[haut_services] 画卡 %s 头像=%s 行=%d 耗时=%dms"
                    % (title[:16], "有" if avatar else "无", len(rows or []),
                       int((_t.time() - t0) * 1000)))
        return path

    def _sd_device(self, uid: str, rec: dict) -> str:
        """闪动的设备号：配置优先；否则**每个 QQ 只随机生成一次**并记住。

        为什么只生成一次：闪动每学期只让账号绑 3 台设备，随机一个就占一个名额，
        反复随机等于把自己的名额烧光。
        """
        import secrets
        fixed = (self.config.get("shandong_device_id") or "").strip()
        if fixed:
            return fixed
        dev = (rec.get("sd_device_id") or "").strip()
        if dev:
            return dev
        dev = secrets.token_hex(16)      # 32 位十六进制
        rec["sd_device_id"] = dev
        save_data(self.data)
        return dev

    # ── 统一登录入口
    @filter.command("平台绑定")
    async def login(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        """只处理这三个平台；教务系统的 /登录 由「教务助手」插件管。"""
        uid = _uid(event)
        self.data = load_data()   # 教务助手也会写这个文件，每次重读
        raw = (getattr(event, "message_str", "") or "").strip()
        body = re.sub(r"^[/／]?\s*(平台)?(登录|绑定)\s*", "", raw).strip() or (arg or "").strip()
        parts = body.split()
        if not parts:
            yield event.plain_result(
                "登录哪个平台？\n"
                "  `/登录 教务系统 学号 密码`（教务助手处理）\n"
                "  `/登录 完美校园 学号`\n"
                "\n"
                "  `/登录 闪动校园 账号 密码`")
            return
        platform = parts[0]
        if platform in ("教务系统", "教务", "jwc"):
            return   # 交给教务助手，那边会回你
        if platform not in ("完美校园", "闪动校园"):
            return

        if not _private(event):
            recalled = await self._recall(event)
            yield event.plain_result(
                ("那条消息我**已尝试撤回**。" if recalled else "⚠️ 撤回失败，请自己删掉那条。")
                + "\n%s 的账号只在**私聊**里发（群里等于公开）。" % platform)
            return
        await self._recall(event)
        rec = self.data.setdefault(uid, {})

        if platform == "完美校园":
            sid = parts[1] if len(parts) > 1 else ""
            if len(parts) > 2:
                yield event.plain_result("完美校园只需要**学号**（它的接口不带密码），不用发密码。")
                return
            if not sid or not sid.isdigit() or len(sid) < 6:
                yield event.plain_result("用法：`/登录 完美校园 学号`（例：`/登录 完美校园 2023123456`）")
                return
            rec["wx_sid"] = sid
            save_data(self.data)
            yield event.plain_result(
                "完美校园已绑定（学号 %s）。\n（只记学号，没要也没存密码）\n\n"
                "接下来：`/查房间` 看绑定房间　`/查水电` 查余额" % mask(sid))
            return

        # 闪动校园
        base = (self.config.get("shandong_service_base") or "").strip()
        if len(parts) < 3:
            yield event.plain_result("用法：`/登录 闪动校园 账号 密码`（需要先配 `shandong_service_base`）")
            return
        rec["sd_account"] = parts[1]
        save_data(self.data)
        if not base:
            yield event.plain_result(
                "账号 %s 先记下了，但**闪动校园还没接上**：\n"
                "它的登录要过滑块人机验证 + AES 签名，得自部署服务（见 README），\n"
                "把服务地址填进 `shandong_service_base` 后才能真拉记录。\n"
                "（不代跑，只读记录/围栏）" % mask(parts[1]))
            return
        yield event.plain_result(
            "账号 %s 已记下。闪动服务在 `%s`，`/跑步` 现在可用。\n"
            "（只读：记录与围栏；不模拟跑步）" % (mask(parts[1]), base))

    # ── 完美校园
    @filter.command("查房间")
    async def rooms(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        uid = _uid(event)
        self.data = load_data()
        rec = self.data.setdefault(uid, {})
        parts = (_rest(event, "查房间") or (arg or "")).strip().split()
        sid = parts[0] if parts and parts[0].isdigit() and len(parts[0]) >= 6 else (rec.get("wx_sid") or "")
        if not sid:
            yield event.plain_result("先用 `/登录 完美校园 学号` 绑一下（或 `/查房间 学号`）。")
            return
        try:
            _jc = _jwc()
        except Exception as e:
            yield event.plain_result("加载教务客户端失败：%s（%s）" % (e, type(e).__name__))
            return
        if aiohttp is None:
            yield event.plain_result("服务器缺 aiohttp。")
            return
        try:
            async with _jc.ZfClient() as c:
                res = await c.wanxiao("getbindroom", sid)
        except Exception as e:
            yield event.plain_result("请求失败：%s（%s）" % (e, type(e).__name__))
            return
        if not res.get("ok"):
            raw = re.sub(r"<[^>]+>", " ", str(res.get("raw") or ""))
            raw = re.sub(r"\s+", " ", raw).strip()[:160]
            msg = str(res.get("message") or "")
            if "无效的参数" in msg or "55" in str(res.get("code") or ""):
                yield event.plain_result(
                    "完美校园回了 `code_ 55 无效的参数` —— 多半是 `customercode` 配错。\n"
                    "插件默认用配置 `wanxiao_customer_code`（河南工大 = 43），可以 `/状态` 看看。")
                return
            yield event.plain_result("接口回了失败：%s\n原始：%s" % (msg or "（没写原因）", raw))
            return
        rooms = _jc.parse_rooms(res.get("inner"))
        found = [r["verify"] for r in rooms]
        logger.info("[haut_services] 查房间 ok=%s 认出 %d 间" % (res.get("ok"), len(found)))
        if not found:
            yield event.plain_result("接口通了但没认出房间。原样：%s"
                                     % json.dumps(res.get("inner"), ensure_ascii=False)[:500])
            return
        rec["wx_sid"] = sid
        rec["wx_rooms"] = found
        rec["wx_roominfo"] = rooms[:6]
        save_data(self.data)
        rows = []
        for i, r in enumerate(rooms[:6], 1):
            label = "%d. %s" % (i, disp_room(event, r["name"]))
            val = ("剩 %s" % r["odd"]) if r["odd"] else ""
            rows.append(("kv", label, val))
        rows.append(("sub", "学号 %s · 完美校园 · 查余额：/查水电" % disp_sid(event, sid)))
        img = await self._card(event, "绑定房间 · %d 间" % len(found), rows)
        if img is not None:
            yield event.image_result(str(img))
            return
        lines = ["【完美校园 · 绑定房间】学号 %s（河南工大 customerCode=%d）" % (disp_sid(event, sid), _jc.HAUT_CUSTOMER_CODE)]
        for i, r in enumerate(found[:12], 1):
            lines.append("  %d. %s" % (i, mask_room(r)))
        lines.append("")
        lines.append("查某一间：`/查水电 房间号`　查第一间：`/查水电`")
        yield event.plain_result("\n".join(lines))

    @filter.command("查水电")
    async def water(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        uid = _uid(event)
        self.data = load_data()
        rec = self.data.setdefault(uid, {})
        parts = (_rest(event, "查水电", "水电") or (arg or "")).strip().split()
        MODES = {"图", "折线", "用电图", "使用图", "月图", "月份", "月度", "充值", "充值图", "余额"}
        mode = parts[-1] if parts and parts[-1] in MODES else ""
        if mode:
            parts = parts[:-1]          # 「图」是模式词，不是房间号
        sid = rec.get("wx_sid") or ""
        room = ""
        if parts:
            if parts[0].isdigit() and len(parts[0]) >= 6:
                sid = parts[0]
                room = parts[1] if len(parts) > 1 else ""
            else:
                room = parts[0]
        if not sid:
            yield event.plain_result("先用 `/登录 完美校园 学号` 绑一下。")
            return
        # 没有房间记录就顺手拉一次（只登录过的用户直接 /查水电 也能出结果）
        info = rec.get("wx_roominfo") or []
        if not info:
            try:
                _jc0 = _jwc()
                async with _jc0.ZfClient() as c:
                    _r = await c.wanxiao("getbindroom", sid)
                if _r.get("ok"):
                    info = _jc0.parse_rooms(_r.get("inner"))
                    if info:
                        rec["wx_rooms"] = [r["verify"] for r in info]
                        rec["wx_roominfo"] = info[:6]
                        rec["wx_sid"] = sid
                        save_data(self.data)
            except Exception as e:
                logger.info("[haut_services] 自动拉房间失败：%s" % type(e).__name__)
        if not info and not room:
            yield event.plain_result(
                "还没有房间记录，而且自动拉取也没成功。先发 `/查房间` 看看接口回什么。")
            return
        if not room:
            if len(info) == 1:
                room = info[0]["verify"]
            elif len(info) > 1:
                lines = ["你有 %d 个房间：" % len(info)]
                for i, r in enumerate(info[:8], 1):
                    lines.append("  %d. %s" % (i, r["name"]))
                lines.append("发 `/查水电 序号` 或 `/查水电 房间名` 查某一间")
                yield event.plain_result("\n".join(lines))
                return
            else:
                yield event.plain_result("还没有房间记录，先 `/查房间`。")
                return
        # 序号 / 名字 / roomverify 统一换成 roomverify
        verify = ""
        if room.isdigit() and info:
            i = int(room) - 1
            if 0 <= i < len(info):
                verify = info[i]["verify"]
        if not verify:
            for r in info:
                if room in r["name"] or room == r["verify"]:
                    verify = r["verify"]
                    break
        if not verify:
            verify = room
        try:
            _jc = _jwc()
        except Exception as e:
            yield event.plain_result("加载教务客户端失败：%s（%s）" % (e, type(e).__name__))
            return
        if aiohttp is None:
            yield event.plain_result("服务器缺 aiohttp。")
            return
        res = {}
        last_err = ""
        for attempt in (1, 2):          # 香港服务器偶发超时，重试一次就够
            try:
                async with _jc.ZfClient() as c:
                    res = await c.wanxiao("getroomstatus", sid, verify)
                if res.get("ok"):
                    break
                last_err = str(res.get("message") or res.get("raw") or "")[:120]
            except Exception as e:
                last_err = "%s（%s）" % (e, type(e).__name__)
            if attempt == 1:
                import asyncio as _aio
                await _aio.sleep(1.2)
        if not res.get("ok"):
            msg = str(res.get("message") or "")
            if "无效的参数" in msg:
                yield event.plain_result(
                    "完美校园挡回了这次查询（`code_ 55`）——接口加了校验，第三方直连查不了。\n"
                    "用完美校园 App 看，或把 App 里的真实请求参数发我，我照着适配。")
                return
            raw = str(res.get("raw") or "")
            extra = ("\n原始：%s" % raw[:140]) if raw else ""
            # 详情失败时退一步：用 getbindroom 的汇总（剩余/累计），别让用户啥都看不到
            fallback = ""
            try:
                async with _jc.ZfClient() as c2:
                    r2 = await c2.wanxiao("getbindroom", sid)
                if r2.get("ok"):
                    rooms2 = _jc.parse_rooms(r2.get("inner"))
                    if rooms2:
                        r0 = rooms2[0]
                        fallback = ("\n\n先用绑定时拿到的汇总：\n  房间 %s\n  剩余 %s · 累计 %s"
                                    % (disp_room(event, r0["name"]), r0["odd"] or "?", r0["use"] or "?"))
            except Exception:
                pass
            yield event.plain_result("接口回了失败：%s%s%s"
                                     % (msg or last_err or "详情接口没回话（可能超时，已重试 1 次）", extra, fallback))
            return
        detail = _jc.parse_water(res.get("inner"))

        # /查水电 图 → 近 7 天用电折线；月图 → 近 6 月；充值 → 累计充值说明
        if mode in ("图", "折线", "用电图", "使用图"):
            hc = m_chart()
            week = detail.get("week") or []
            if hc is not None and week:
                img = hc.render_chart("近 7 天用电", week, unit="单位：度",
                                      footer="完美校园 · 宿舍电控 · 每天用电量",
                                      nick=(_nick_of(event) if _priv(event) else ""))
                if img is not None:
                    yield event.image_result(str(img))
                    return
            yield event.plain_result("近 7 天用电：" + "、".join("%s %s 度" % (d, u) for d, u in week))
            return
        if mode in ("月图", "月份", "月度"):
            import datetime as _dt
            hc = m_chart()
            month = list(detail.get("month") or [])
            now = _dt.datetime.now()
            recent, old_months = [], []
            for label, val in month:
                try:
                    y, m = str(label).split(".")[:2]
                    ym = int(y) * 12 + int(m)
                    if (now.year * 12 + now.month) - ym <= 12:
                        recent.append((label, val))
                    else:
                        old_months.append((label, val))
                except Exception:
                    recent.append((label, val))
            if hc is not None and recent:
                img = hc.render_chart("近 %d 月用电" % len(recent), recent, unit="单位：度",
                                      footer="完美校园 · 月度用电")
                if img is not None:
                    yield event.image_result(str(img))
                    return
            if old_months:
                years = sorted({str(x[0]).split(".")[0] for x in old_months})
                yield event.plain_result(
                    "完美校园返回的月度数据是历史月份（%s 年），不是最近 6 个月：\n%s\n"
                    "这不是插件算错——接口只给这些。"
                    % ("、".join(years),
                       "\n".join("  %s：%s 度" % (d, u) for d, u in old_months)))
                return
            yield event.plain_result("月度用电：" + "、".join("%s %s 度" % (d, u) for d, u in month))
            return
        if mode in ("充值", "充值图", "余额"):
            odd = detail.get("odd")
            sumbuy = detail.get("sumbuy")
            price = detail.get("price") or ""
            lines = ["【充值 / 余额】",
                     "  当前余额：%s 元" % (("%.2f" % odd) if odd is not None else "?"),
                     "  累计充值：%s 元" % (("%.2f" % sumbuy) if sumbuy is not None else "?")]
            if price:
                lines.append("  电价：%s 元/度" % price)
            if odd is not None and price:
                try:
                    lines.append("  按 0.56 元/度估算，还能用约 %.0f 度" % (odd / float(price)))
                except Exception:
                    pass
            lines.append("")
            lines.append("完美校园不提供充值明细（试了 5 个可能的接口名，全被拒），"
                         "只能给累计充值总额。")
            img = await self._card(event, "充值 / 余额", [("sub", ln.strip()) for ln in lines[1:]])
            if img is not None:
                yield event.image_result(str(img))
                return
            yield event.plain_result("\n".join(lines))
            return
        money = _jc.guess_money(res.get("inner"))
        week = "、".join("%s %s" % (d[-5:], u) for d, u in (detail.get("week") or [])[-7:])
        rows = []
        for k, v in money:
            if k == "近 7 天":
                continue
            rows.append(("kv", k, disp_room(event, v) if k == "房间" else v))
        if week:
            rows.append(("sub", "近 7 天：" + week))
        logger.info("[haut_services] 查水电 room=%s ok=%s 字段=%d"
                    % (room, res.get("ok"), len(money)))
        rows.append(("sub", "学号 %s · 完美校园 · 只有你能看" % disp_sid(event, sid)))
        img = await self._card(event, "水电 · %s" % disp_room(event, detail.get("room") or room), rows)
        if img is not None:
            yield event.image_result(str(img))
            return
        lines = ["【水电】学号 %s · 房间 %s" % (mask(sid), room)]
        if money:
            lines += ["  %s：%s" % (k, v) for k, v in money[:10]]
        else:
            lines.append("  字段没认全，原样：" + json.dumps(res.get("inner"), ensure_ascii=False)[:500])
        yield event.plain_result("\n".join(lines))

    @filter.command("跑步")
    async def running(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        """闪动校园：只读查询（登录要滑块，插件收 token）。"""
        uid = _uid(event)
        self.data = load_data()
        rec = self.data.setdefault(uid, {})
        body = (arg or "").strip()
        parts = body.split()
        act = parts[0].lower() if parts else ""

        if sd is None:
            yield event.plain_result("缺 shandong_client.py（插件包不完整）。")
            return

        # /跑步 登录 <token>
        if act in ("登录", "login"):
            if not _private(event):
                await self._recall(event)
                yield event.plain_result("token 只在**私聊**发。")
                return
            if len(parts) < 2:
                yield event.plain_result(
                    "两种都可以：\n"
                    "  `/跑步 登录 <token>`　token 从 App 抓 `Authorization`\n"
                    "  `/跑步 登录 手机号 密码`　插件自己过滑块（需要先配 `shandong_device_id`）")
                return
            await self._recall(event)

            # 手机号 + 密码 → 自己过滑块登录
            # `/跑步 登录 确认` → 真的登（用刚才暂存的手机号/密码）
            if len(parts) >= 2 and parts[1] in ("确认", "确定", "yes", "ok"):
                pend = self._sd_pending.pop(uid, None)
                if not pend:
                    yield event.plain_result("没有待确认的登录。先发 `/跑步 登录 手机号 密码`。")
                    return
                phone0, pwd0, ts0 = pend
                if time.time() - ts0 > 180:
                    yield event.plain_result("确认超时（超过 3 分钟），请重新发一次。")
                    return
                dev = self._sd_device(uid, rec)
                yield event.plain_result("已确认，正在过滑块并登录…")
                ok, data = await sd.login(phone0, pwd0, device_id=dev,
                                          model=(self.config.get("shandong_model") or "").strip())
                pwd0 = None
                if not ok:
                    yield event.plain_result("登录失败：%s" % data)
                    return
                rec["sd_token"] = data.get("token") or rec.get("sd_token") or ""
                rec["sd_satoken"] = data.get("satoken") or ""
                rec["sd_account"] = phone0
                rec["sd_school"] = data.get("schoolCode") or ""
                save_data(self.data)
                yield event.plain_result(
                    "闪动校园登录成功（账号 %s，学校码 %s）。\n说 `/跑步` 看统计。"
                    % (mask(phone0), data.get("schoolCode") or "?"))
                return

            if len(parts) >= 3 and parts[1].isdigit() and len(parts[1]) == 11:
                # 先警告：会顶掉手机上当前的登录
                self._sd_pending[uid] = (parts[1], parts[2], time.time())
                dev = self._sd_device(uid, rec)
                yield event.plain_result(
                    "⚠️ 开始前先说明：**用插件登录会顶掉你手机上当前的闪动校园登录**，\n"
                    "手机 App 那边大概率会被迫重新登录，正在跑的记录也可能中断。\n\n"
                    "本次会用设备号 `%s…`（每个 QQ 只随机一个，占你本学期 3 台设备名额中的 1 个）。\n\n"
                    "确认继续请发：`/跑步 登录 确认`（3 分钟内有效）\n"
                    "不想了就发别的命令，什么都不做。"
                    % dev[:8])
                return

            if len(parts) >= 3 and parts[1].isdigit() and len(parts[1]) == 11:
                dev = self._sd_device(uid, rec)
                first = not rec.get("sd_device_used")
                rec["sd_device_used"] = True
                save_data(self.data)
                if first:
                    yield event.plain_result(
                        "首次登录，已为你固定一个设备号 `%s…`（**每个 QQ 只随机一个**，之后一直用它）。\n"
                        "⚠️ 闪动每学期只让账号绑 3 台设备，这一个名额已经占用。\n"
                        "正在过滑块并登录…" % dev[:8])
                else:
                    yield event.plain_result("正在过滑块并登录（可能要几秒）…")
                ok, data = await sd.login(parts[1], parts[2], device_id=dev,
                                          model=(self.config.get("shandong_model") or "").strip())
                if not ok:
                    yield event.plain_result("登录失败：%s" % data)
                    return
                rec["sd_token"] = data.get("token") or rec.get("sd_token") or ""
                rec["sd_satoken"] = data.get("satoken") or ""
                rec["sd_account"] = parts[1]
                rec["sd_school"] = data.get("schoolCode") or ""
                save_data(self.data)
                yield event.plain_result(
                    "闪动校园登录成功（学号/账号 %s，学校码 %s）。\n说 `/跑步` 看统计。"
                    % (mask(parts[1]), data.get("schoolCode") or "?"))
                return

            # 否则当 token
            rec["sd_token"] = parts[1]
            save_data(self.data)
            ok, data = await sd.query("user", parts[1], rec.get("sd_satoken", ""))
            if ok:
                name = sd.pick(data, "userName", "name", "realName", default="")
                yield event.plain_result("闪动校园 token 已记住%s。说 `/跑步` 看统计。"
                                         % (("（%s）" % name) if name else ""))
            else:
                yield event.plain_result("token 先记下了，但验证失败：%s\n（可能过期了，重新抓一次）" % data)
            return

        token = rec.get("sd_token") or ""
        if not token:
            yield event.plain_result(
                "闪动校园**只读**，且要先给 token：\n"
                "  `/跑步 登录 <token>`（私聊）\n\n"
                "token 来自 https://github.com/windyxyz/shandong_school-8.6.8 的 `login_cli.py`\n"
                "（登录要过 OpenCV 滑块，插件不替你做），或从 App 抓包取 `Authorization`。\n"
                "**不做模拟跑步**（代跑是作弊）。")
            return

        if act in ("", "统计", "summary"):
            ok, data = await sd.query("summary", token, rec.get("sd_satoken", ""))
            if not ok:
                yield event.plain_result("查询失败：%s" % data)
                return
            rows = sd.fmt_summary(data)
            img = await self._card(event, "闪动校园 · 累计", [("kv", k, v) for k, v in rows]
                                   + [("sub", "只读查询，不做模拟跑步")])
            if img is not None:
                yield event.image_result(str(img))
                return
            yield event.plain_result("【闪动校园】\n" + "\n".join("  %s：%s" % kv for kv in rows))
            return

        if act in ("sun", "阳光跑", "free", "自由跑"):
            key = "sun" if act.startswith("sun") or act == "阳光跑" else "free"
            page = 1
            for x in parts[1:]:
                if x.isdigit():
                    page = int(x)
            ok, data = await sd.query(key, token, rec.get("sd_satoken", ""), {"pageNum": page, "pageSize": 10})
            if not ok:
                yield event.plain_result("查询失败：%s" % data)
                return
            lines = sd.fmt_records(data)
            title = ("阳光跑" if key == "sun" else "自由跑") + " · 第 %d 页" % page
            rows = [("sub", ln) for ln in lines[:8]]
            img = await self._card(event, title, rows)
            if img is not None:
                yield event.image_result(str(img))
                return
            yield event.plain_result(title + "\n" + "\n".join("  " + ln for ln in lines))
            return

        if act in ("围栏", "fence", "fences"):
            ok, data = await sd.query("fences", token, rec.get("sd_satoken", ""),
                                  {"schoolCode": rec.get("sd_school", "")})
            if not ok:
                yield event.plain_result("查询失败：%s" % data)
                return
            lines = sd.fmt_fences(data)
            img = await self._card(event, "校园围栏", [("sub", ln) for ln in lines[:8]])
            if img is not None:
                yield event.image_result(str(img))
                return
            yield event.plain_result("【校园围栏】\n" + "\n".join(lines))
            return

        yield event.plain_result("用法：`/跑步` 统计　`/跑步 sun [页]`　`/跑步 free [页]`　"
                                 "`/跑步 围栏`　`/跑步 排行`　`/跑步 登录 <token>`")


    # ── 学习通（只读：登录 / 课程 / 签到活动）
    def _xxt_file(self):
        return PLUGIN_DIR / "data" / "xxt.json"

    def _xxt_cookies(self):
        try:
            import json as _j
            return _j.loads(self._xxt_file().read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _xxt_save(self, cookies: dict):
        try:
            import json as _j
            f = self._xxt_file(); f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(_j.dumps(cookies, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    @filter.command("学习通")
    async def xxt_moved(self, event: AstrMessageEvent):
        """学习通签到已整块搬到 astrbot_plugin_haut_chaoxing（会提醒、能扫码自动签）。

        以前这三个命令（/学习通登录、/学习通课程、/学习通签到）在这个插件里，
        但它们用 GreedyStr 收参数，某些 AstrBot 版本只给第一个词 → 永远回「用法」。
        现在只留一条指引，真正的实现在 chaoxing 插件里，命令名保持兼容。
        """
        yield event.plain_result(
            "学习通签到已经搬到「学习通签到提醒」插件了（会群里 @ 提醒、能扫码自动签）：\n"
            "· /学习通登录 <手机号> <密码>（私聊）\n"
            "· /签到列表　　看所有签到（课程-签到名）\n"
            "· /开始签到　　只列没签到的二维码签到，拍照发群就一个一个试\n"
            "· /结束签到　　停自动抓取\n"
            "若没反应，说明 chaoxing 插件没装：/签到状态 看得到就没问题。")


    @filter.command("平台状态")
    async def status(self, event: AstrMessageEvent):
        uid = _uid(event)
        self.data = load_data()
        rec = self.data.setdefault(uid, {})
        lines = []
        lines.append(("kv", "完美校园", ("✅ 学号 %s · %d 间房" % (disp_sid(event, rec.get("wx_sid", "")),
                                                           len(rec.get("wx_rooms") or [])))
                                       if rec.get("wx_sid") else "未绑定"))
        sd = rec.get("sd_account")
        base = (self.config.get("shandong_service_base") or "").strip()
        lines.append(("kv", "闪动校园", ("✅ " + disp_sid(event, sd)) if sd else "未绑定"))
        lines.append(("sub", "教务系统不在这页：/登录 教务系统 学号 密码（教务助手处理）"))
        if not base:
            lines.append(("sub", "闪动服务未配，/跑步 只记账号"))
        img = await self._card(event, "第三方平台", lines)
        if img is not None:
            yield event.image_result(str(img))
            return
        text = "【第三方平台】\n" + "\n".join(
            ("  %s　%s" % (x[1], x[2])) if x[0] == "kv" else ("  " + x[1]) for x in lines)
        yield event.plain_result(text)

    @filter.command("平台解绑")
    async def unbind(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        uid = _uid(event)
        rec = self.data.setdefault(uid, {})
        act = (arg or "").strip()
        if act not in ("完美校园", "闪动校园"):
            yield event.plain_result("用法：`/平台解绑 完美校园|闪动校园`")
            return
        key_map = {"完美校园": ("wx_sid", "wx_rooms"), 
                   "闪动校园": ("sd_account",)}
        removed = 0
        for k in key_map[act]:
            if rec.pop(k, None) is not None:
                removed += 1
        # 这里原有一句 `self._cookies.pop(uid, None)`，但本插件从来没有 _cookies 这个属性，
        # 于是 `/平台解绑` 每次都 AttributeError（记录已经删了，用户却看到异常）。2026-10-29 删掉。
        save_data(self.data)
        yield event.plain_result("已解绑 %s（清掉 %d 项记录）。" % (act, removed))
