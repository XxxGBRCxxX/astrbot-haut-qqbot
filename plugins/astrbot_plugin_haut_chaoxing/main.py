"""学习通签到提醒（astrbot_plugin_haut_chaoxing）。

功能一句话：**盯着学习通的签到活动，群里 @ 提醒；二维码签到只要有人把码拍进群，
就给每个已登录的学习通账号都签一遍 —— 成功了回一句，失败了不吭声。**

协议与端点照搬 `04-haut-assistant`（隔壁工大小助手）里验过的那份，见 `xxt.py` 文件头。

命令
----
    /签到登录 <手机号> <密码>      私聊或 owner：v11 接口登录，只存 cookie
    /签到登录 cookie <cookie串>    登录被拦时的退路（浏览器 F12 抄 _uid=..; fid=..; ...）
    /签到账号                     看已登录的账号（手机号打码）、会话是否还有效
    /签到删除 <名字>               删一个账号
    /签到课程                     列出课程（确认会话活着）
    /签到活动 [课程名]             列出课程下当前的活动（含是不是签到）
    /签到要求 <活动id>             看这次签到要什么（签到码/位置/otherId）
    /签到 <活动id> [码]        给所有账号签一次（位置签到用配置的坐标）
    /扫码签到 <二维码里的链接>      用文本里的 enc 签（没装解码库时的退路）
    /签到提醒 开|关                自动提醒总开关
    /签到提醒 群 <umo>             加一个提醒目标群（可多次；/签到提醒 群 清 清空）
    /签到提醒 @all|@号,号          提醒时艾特谁（默认 @全体成员）
    /签到测试                      往提醒群发一条测试提醒（验 @ 与连接）
    /签到状态                      账号数 / 在等图的签到 / 解码库 / 上轮时间

产品要求（写在代码里，别改回去）
------------------------------
· **失败不提示**：签不上只记日志；只有「至少一个账号签上了」才回一句（`plan.notice`）。
· **不编事实**：认不出签到方式就说普通签到；认不出剩余时间就不写。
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

    logger = logging.getLogger("haut_chaoxing")

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

try:
    from astrbot.api.event import GreedyStr  # type: ignore
except Exception:
    try:
        from astrbot.core.star.filter.command import GreedyStr  # type: ignore
    except Exception:
        GreedyStr = str  # type: ignore

try:
    from astrbot.api.message_components import At, Image, Plain  # type: ignore
except Exception:
    try:
        from astrbot.core.message.components import At, Image, Plain  # type: ignore
    except Exception:
        At = Image = Plain = None

def _load_sibling(name: str):
    """按**文件路径**加载同目录模块（不依赖 `sys.path`，也不依赖包结构）。

    AstrBot 各版本加载插件的方式不一样：`from . import plan` 与 `import plan` 都踩过
    `No module named 'plan'`（表现就是面板「加载失败」）。文件就在旁边，按路径加载最稳。
    加载后登记到 `sys.modules[name]`，这样模块之间 `import plan` 也能成。
    """
    import importlib.util
    import os
    import sys

    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, name + ".py")
    if not os.path.exists(path):
        raise ModuleNotFoundError("同目录没有 %s.py（包不完整？）：%s" % (name, path))
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return mod


try:                                   # 正常包结构（AstrBot 装了包名时走这条）
    from . import card, plan, qr
    from .xxt import XxtClient, XxtError, cookie_uid_fid
except Exception:                      # 包结构不可用时按路径加载（最稳，永不依赖 sys.path）
    plan = _load_sibling("plan")
    qr = _load_sibling("qr")
    card = _load_sibling("card")
    _xxt = _load_sibling("xxt")
    XxtClient, XxtError, cookie_uid_fid = _xxt.XxtClient, _xxt.XxtError, _xxt.cookie_uid_fid
DATA = Path(__file__).parent / "data"
STATE_FILE = DATA / "chaoxing.json"
#: 二维码待签保留多久（老师那张码一般 10~15 分钟内有效）
QR_TTL = 900
#: 已提醒记录保留几天（跨天同一个活动号可以再提醒）
SEEN_TTL_DAYS = 3
#: 解码库缺失时的提示节流（秒）——同一个群里别一直念
WARN_GAP = 1800


def _rest(event, *cmds) -> str:
    """拿「命令之后」的整段文字（保留内部空格）。

    **必须用它，不要用 `message_str.replace("/某个命令名", "")`**：
    别名（`/学习通登录` → `签到登录` 的实现）进来时那个 replace 匹配不上，
    参数就会整体错位一位 —— 这正是「登录一直提示账号或密码错误」的真因。
    GreedyStr 也不能用：部分 AstrBot 版本只给第一个词。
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


def _now() -> float:
    return time.time()


def act_duration(act) -> float:
    """活动时长（秒）：各版本字段名不同，认不出回 0（→ 剩余时间干脆不写，不编）。"""
    for k in ("endTime", "duration", "activeTime", "timeLong"):
        v = (act or {}).get(k) if isinstance(act, dict) else None
        try:
            if v not in (None, ""):
                return float(v)
        except Exception:
            continue
    return 0.0


def _load() -> dict:
    try:
        d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            d.setdefault("accounts", [])
            d.setdefault("seen", {})
            d.setdefault("pending", {})
            d.setdefault("done", {})
            d.setdefault("last_ok", {})
            d.setdefault("signed", {})      # {活动id: {手机号: 时间}} —— 谁签上了
            d.setdefault("kinds", {})       # {活动id: 签到方式} —— 省得每次重问
            d.setdefault("grab_on", True)
            d.setdefault("places", [])      # 快捷定位点（label/lat/lng/note/at）
            d.setdefault("place", "")       # 当前选中的点（空 = 用配置里的坐标）   # 是否自动抓取二维码（/开始签到 开、/结束签到 关）
            d.setdefault("watch", {})
            d.setdefault("enabled", True)
            return d
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.warning("[haut_chaoxing] 状态文件读不出来（%s），按空状态起" % type(e).__name__)
    return {"accounts": [], "seen": {}, "pending": {}, "watch": {}, "enabled": True}


def _save(d: dict) -> None:
    """原子写：先 tmp 再 replace（半截 JSON 会让所有账号凭空消失）。"""
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(STATE_FILE)
    except Exception as e:
        logger.warning("[haut_chaoxing] 状态存不下来：%s" % e)


def _mask(s: str) -> str:
    s = str(s or "")
    return s[:3] + "****" + s[-4:] if len(s) >= 8 else s


def _self_id_of(event) -> str:
    """机器人自己的 QQ 号（OneBot 调用带它才选得准连接）。"""
    try:
        mo = getattr(event, "message_obj", None)
        sid = getattr(mo, "self_id", None) or getattr(event, "self_id", None)
        if sid:
            s = str(sid).strip()
            if s.isdigit():
                return s
    except Exception:
        pass
    return ""


@register("astrbot_plugin_haut_chaoxing", "HAUT Vibe Coding Group.",
          "学习通签到提醒：各种签到群内 @ 提醒；二维码签到发图即给所有账号自动签（只报成功）。",
          "1.3.1")
class ChaoxingPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        # 初始化全程兜底：这里抛异常会让 AstrBot 的 load() 失败 → 面板 500 + 回滚到旧版
        self.config = config or {}
        self.state = {"accounts": [], "seen": {}, "pending": {}, "done": {},
                      "last_ok": {}, "signed": {}, "kinds": {}, "places": [],
                      "place": "", "grab_on": True, "watch": {}, "enabled": True}
        self._task = None
        self._last_round = 0.0
        self._last_err = ""
        self._warn_at = 0.0
        self._grab_queue = []          # 「开始签到」排的队（活动 id，按扫出来的顺序）
        try:
            self.state = _load()
        except Exception as e:                     # 状态文件坏了也照常起，别让插件挂
            logger.warning("[haut_chaoxing] 读状态失败（%s），按空状态起" % e)
        try:
            DATA.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.warning("[haut_chaoxing] 建不了数据目录（%s）：%s" % (DATA, e))
        try:
            self._task = asyncio.get_event_loop().create_task(self._watch_loop())
        except Exception as e:
            logger.warning("[haut_chaoxing] 监听循环没起来：%s" % e)

    async def terminate(self):
        t = getattr(self, "_task", None)
        if t is None or t.done():
            return
        t.cancel()
        try:
            await t
        except Exception:
            pass
        logger.info("[haut_chaoxing] 签到监听已停")

    # ── 配置
    def _poll_sec(self) -> int:
        try:
            return max(30, int(self.config.get("poll_sec") or 60))
        except Exception:
            return 60

    def _auto_sign(self) -> bool:
        return bool(self.config.get("auto_sign", True))

    def _position(self, name: str = "") -> tuple:
        """位置签到用的 (纬度, 经度, 地址/备注)。

        优先级：本次临时指定的点 → 当前选中的点 → 配置里的 position。
        坐标一律按**字符串**存与发（浮点会带出 113.54999999999999 这种尾巴）。
        """
        places = self.state.get("places") or []
        for key in (name, str(self.state.get("place") or "")):
            p = plan.find_place(places, key)
            if p:
                return (str(p.get("lat") or ""), str(p.get("lng") or ""),
                        str(p.get("note") or p.get("label") or ""))
        p = self.config.get("position") or {}
        if isinstance(p, dict):
            return (str(p.get("lat") or ""), str(p.get("lng") or ""), str(p.get("address") or ""))
        return ("", "", "")

    def _targets(self) -> list:
        w = self.state.get("watch") or {}
        raw = w.get("groups") or []
        if isinstance(raw, str):
            raw = [x for x in raw.replace("，", ",").split(",")]
        return [str(x).strip() for x in raw if str(x).strip()]

    def _at_seg(self):
        """提醒里要艾特谁：默认 @全体，可配具体 QQ 号。"""
        w = self.state.get("watch") or {}
        qq = plan.parse_at_list(w.get("at") or self.config.get("at_qq") or [])
        seg = []
        if At is None:
            return seg, ("@全体成员 " if not qq else " ".join("@" + q for q in qq) + " ")
        if qq:
            for q in qq:
                try:
                    seg.append(At(qq=q))
                except Exception:
                    seg.append(At(qq=str(q)))
            return seg, ""
        try:
            seg.append(At(qq="all"))
        except Exception:
            pass
        return seg, ""

    # ── 账号
    def _accounts(self, only_enabled: bool = True) -> list:
        out = []
        for a in self.state.get("accounts") or []:
            if not isinstance(a, dict):
                continue
            if only_enabled and not a.get("enabled", True):
                continue
            if not a.get("jar"):
                continue
            out.append(a)
        return out

    def _client(self, acc: dict) -> XxtClient:
        return XxtClient(jar=dict(acc.get("jar") or {}), uid=str(acc.get("uid") or ""),
                         fid=str(acc.get("fid") or "0"))

    # ── 发消息
    async def _send(self, umo: str, text: str, with_at: bool = False) -> bool:
        """往群里发一条（可带 @）。走 AstrBot 的组件，失败只记日志。"""
        if not umo:
            return False
        try:
            from astrbot.api.message_components import MessageChain  # type: ignore
        except Exception:
            try:
                from astrbot.core.message.message_event_result import MessageChain  # type: ignore
            except Exception:
                MessageChain = None
        segs = []
        prefix = ""
        if with_at:
            segs, prefix = self._at_seg()
        body = prefix + text
        if MessageChain is None or Plain is None:
            logger.info("[haut_chaoxing] 这个 AstrBot 没有 MessageChain/Plain，发不了：%s" % body[:40])
            return False
        try:
            chain = list(segs) + [Plain(text=body)]
            ok = await self.context.send_message(umo, MessageChain(chain=chain))
            return bool(ok)
        except Exception as e:
            logger.info("[haut_chaoxing] 组件发送失败（%s）：%s" % (type(e).__name__, e))
            return False

    async def _broadcast(self, text: str, with_at: bool = False) -> int:
        n = 0
        for umo in self._targets():
            if await self._send(umo, text, with_at=with_at):
                n += 1
        return n

    # ── 监听循环
    async def _watch_loop(self):
        await asyncio.sleep(10)
        while True:
            try:
                if self.state.get("enabled", True) and self._accounts():
                    await self._round()
            except asyncio.CancelledError:
                logger.info("[haut_chaoxing] 签到监听循环已取消")
                return
            except Exception as e:
                self._last_err = "%s: %s" % (type(e).__name__, e)
                logger.warning("[haut_chaoxing] 这一轮出错：%s" % self._last_err)
            await asyncio.sleep(self._poll_sec())

    async def _round(self) -> None:
        """拉一遍所有课程的活动，新出现的签到 → 提醒（+ 能自动签的就自动签）。"""
        accounts = self._accounts()
        if not accounts:
            return
        now = _now()
        seen = self.state.get("seen") or {}
        # 清掉过期记录
        for k in [k for k, v in seen.items() if not isinstance(v, dict) or now - float(v.get("at") or 0) > SEEN_TTL_DAYS * 86400]:
            seen.pop(k, None)

        courses = []
        last_err = ""
        for acc in accounts[:3]:  # 课程列表按账号拉，最多试三个，避免一个坏账号拖死
            try:
                courses = await self._client(acc).courses()
                if courses:
                    break
            except XxtError as e:
                last_err = str(e)
                continue
        if not courses:
            if last_err:
                self._last_err = last_err
            self._last_round = now
            return

        client = self._client(accounts[0])
        new_count = 0
        pending_msgs = []      # 一轮里的新签到，最后合并成一条提醒
        for course_id, class_id, name, _teacher in courses:
            try:
                acts = await client.active_list(course_id, class_id)
            except XxtError as e:
                logger.info("[haut_chaoxing] 课程「%s」活动列表失败：%s" % (name, e))
                continue
            for act in acts:
                aid = str(act.get("id") or act.get("activeId") or act.get("activePrimaryId") or "").strip()
                if not aid:
                    continue
                atype = act.get("activeType")
                if atype not in (None, "", 2, "2"):
                    continue                      # 只要签到类活动
                key = plan.dedupe_key(aid)
                if key in seen:
                    continue
                # 新活动：取「签到要求」才知道是哪种签到
                try:
                    info = await client.active_info(aid)
                except XxtError as e:
                    logger.info("[haut_chaoxing] 活动 %s 取要求失败：%s" % (aid, e))
                    continue
                kind = plan.kind_of(info.get("other_id"), info.get("sign_code"))
                remain = plan.remaining_minutes(act.get("startTime"), act.get("endTime") or act.get("duration"), now)
                seen[key] = {"at": now, "kind": kind, "course": name, "aid": aid}
                new_count += 1
                if kind == plan.KIND_QR:
                    self.state.setdefault("pending", {})[aid] = {
                        "course": name, "course_id": course_id, "class_id": class_id,
                        "at": now, "exp": now + QR_TTL, "title": str(act.get("nameOne") or "")}
                if remain == 0:
                    logger.info("[haut_chaoxing] 活动 %s 已结束，不提醒" % aid)
                    break
                pending_msgs.append((name, kind, remain, aid))
                if kind != plan.KIND_QR and self._auto_sign():
                    results = await self._sign_all(name, aid, course_id, class_id, info, kind)
                    msg = plan.report_text(name, kind, results)
                    if msg and self._targets():
                        await self._broadcast(msg)
                break  # 一门课一轮最多处理一个新活动，避免刷屏
            if new_count >= 3:
                break
        self.state["seen"] = seen
        self._prune_pending()
        if pending_msgs:
            text = plan.merge_reminders(pending_msgs)
            if self._targets():
                await self._broadcast(text, with_at=True)
            else:
                logger.info("[haut_chaoxing] 有 %d 条新签到但没配提醒群：%s"
                            % (len(pending_msgs), text.replace("\n", " / ")))
        _save(self.state)
        self._last_round = _now()

    async def _scan_signs(self, only_qr: bool = False, only_unsigned: bool = False) -> list:
        """扫一遍所有课程的签到活动。

        返回 [{aid, course, title, kind, remain}]；`title` 就是「xx签到」那个名字。
        `only_qr` 只留二维码；`only_unsigned` 只留「还有账号没签上」的。
        """
        accs = self._accounts()
        if not accs:
            return []
        cl = self._client(accs[0])
        try:
            courses = await cl.courses()
        except XxtError as e:
            self._last_err = str(e)
            return []
        kinds = self.state.setdefault("kinds", {})
        signed = self.state.get("signed") or {}
        need = len(accs)
        now = _now()
        rows = []
        for cid, clid, cname, _t in courses[:20]:
            try:
                acts = await cl.active_list(cid, clid)
            except XxtError:
                continue
            for a in acts:
                aid = str(a.get("id") or "").strip()
                if not aid:
                    continue
                if str(a.get("activeType") or "") not in ("", "2"):
                    continue
                kind = kinds.get(aid)
                if kind is None:
                    try:
                        info = await cl.active_info(aid)
                        kind = plan.kind_of(info.get("other_id"), info.get("sign_code"))
                    except XxtError:
                        kind = ""
                    if kind:
                        kinds[aid] = kind
                if only_qr and kind != plan.KIND_QR:
                    continue
                if only_unsigned and len(signed.get(aid) or {}) >= need:
                    continue
                rows.append({
                    "aid": aid,
                    "course": cname,
                    "title": str(a.get("nameOne") or a.get("name") or ""),
                    "kind": kind or "",
                    "remain": plan.remaining_minutes(a.get("startTime"),
                                                     act_duration(a), now),
                    "course_id": cid, "class_id": clid,
                })
        self.state["kinds"] = kinds
        _save(self.state)
        return rows

    # ── 卡片（图片）──────────────────────────────────────────────
    def _card_style(self) -> str:
        """日间/夜间：状态里存的值优先，其次配置，最后自动。"""
        return str(self.state.get("card_style")
                   or self.config.get("card_style") or "auto")

    def _want_text(self, event) -> bool:
        """`-t` 后缀 = 只看文字（老用户习惯）。"""
        msg = str(getattr(event, "message_str", "") or "")
        return " -t" in msg or msg.strip().endswith("-t")

    def _card(self, event, built):
        """画一张卡片并落盘；画不出来回空串（调用方退回文字）。"""
        if self._want_text(event):
            return ""
        title, sub, secs = built
        var = card.render(title, sub, secs, mode=self._card_style())
        if not var:
            return ""
        try:
            out = DATA / ("card-%d.png" % int(time.time() * 1000))
            out.write_bytes(var)
            self._prune_cards()
            return str(out)
        except Exception as e:                     # 落盘失败也别把命令搞挂
            logger.warning("[haut_chaoxing] 卡片落盘失败：%s" % e)
            return ""

    def _prune_cards(self) -> None:
        """卡片图只留最近 40 张（它们只是发完就没用的临时文件）。"""
        try:
            files = sorted(DATA.glob("card-*.png"), key=lambda p: p.stat().st_mtime)
            for p in files[:-40]:
                p.unlink(missing_ok=True)
        except Exception:
            pass

    def _prune_pending(self) -> None:
        pend = self.state.get("pending") or {}
        now = _now()
        for k in [k for k, v in pend.items() if not isinstance(v, dict) or now > float(v.get("exp") or 0)]:
            pend.pop(k, None)
        self.state["pending"] = pend
        # done / last_ok 只留 3 天：状态文件别无限长
        for name in ("done", "last_ok"):
            d = self.state.get(name) or {}
            for k in [k for k, v in d.items() if now - float(v or 0) > SEEN_TTL_DAYS * 86400]:
                d.pop(k, None)
            self.state[name] = d

    # ── 签到
    async def _sign_all(self, course_name: str, active_id: str, course_id: str, class_id: str,
                        info: dict, kind: str, enc: str = "", image: bytes = b"",
                        place: str = "") -> list:
        """给每个账号签一次；返回 [(账号名, 成功?, 原话)]。**不抛异常**，失败只记日志。"""
        lat, lng, addr = self._position(place)
        if kind == plan.KIND_LOCATION:
            lat = str(info.get("lat") or lat)
            lng = str(info.get("lng") or lng)
            addr = str(info.get("location") or addr)
        results = []
        for acc in self._accounts():
            name = plan.mask_phone(str(acc.get("uname") or acc.get("name") or ""))
            cl = self._client(acc)
            # 「没有这门课」：这个账号的课程表里没这门课，签也是白签 —— 单独列出来
            if course_id and not await self._has_course(cl, course_id):
                results.append((name, False, "没有这门课", True))
                continue
            try:
                await cl.pre_sign(course_id, class_id, active_id)
            except XxtError as e:
                results.append((name, False, "预签到：%s" % e, False))
                continue
            try:
                object_id = ""
                if kind == plan.KIND_NORMAL and image:
                    object_id = await cl.upload_photo(image)   # 拍照签到要传图
                ok, text = await cl.sign(active_id, enc=enc,
                                         address=addr if kind == plan.KIND_LOCATION else "",
                                         latitude=lat if kind == plan.KIND_LOCATION else "",
                                         longitude=lng if kind == plan.KIND_LOCATION else "",
                                         object_id=object_id)
                results.append((name, ok, text, False))
            except XxtError as e:
                results.append((name, False, str(e), False))
        # 拍照签到兜底：手里有图、刚才又没签上 → 传网盘拿 objectId 再试一次
        if image:
            for i, r in enumerate(results):
                if r[1] or r[3]:
                    continue
                acc_name = str(r[0])
                acc = next((a for a in self._accounts()
                            if plan.mask_phone(str(a.get("uname") or "")) == acc_name), None)
                if acc is None:
                    continue
                cl = self._client(acc)
                try:
                    oid = await cl.upload_photo(image)
                    ok2, text2 = await cl.sign(active_id, object_id=oid)
                except XxtError as e:
                    logger.info("[haut_chaoxing] %s 传图后重试失败：%s" % (acc_name, e))
                    continue
                if ok2:
                    results[i] = (acc_name, True, text2, False)
                    logger.info("[haut_chaoxing] %s 带图片重试签上了" % acc_name)
        okn = sum(1 for r in results if r[1])
        signed = self.state.setdefault("signed", {})
        got = signed.setdefault(str(active_id), {})
        for r in results:
            if r[1]:
                acc_uname = ""
                for a in self._accounts():
                    if plan.mask_phone(str(a.get("uname") or "")) == r[0]:
                        acc_uname = str(a.get("uname") or "")
                        break
                got[acc_uname or r[0]] = _now()
        if got:
            self.state["signed"] = signed
        logger.info("[haut_chaoxing] %s（%s）签到：%d/%d 成功" % (course_name or active_id, kind, okn, len(results)))
        for r in results:
            if not r[1]:
                logger.info("[haut_chaoxing] %s 没签上：%s%s" % (r[0], r[2], "（没有该课程）" if r[3] else ""))
        return results

    async def _has_course(self, client, course_id: str) -> bool:
        """这个账号的课程表里有没有这门课（认不出就当有，别误判成「没课程」）。"""
        try:
            cs = await client.courses()
        except XxtError:
            return True
        if not cs:
            return True
        return any(str(c[0]) == str(course_id) for c in cs)

    # ── 图片 → 二维码 → 给所有账号签
    def _image_bytes(self, event) -> bytes:
        comps = []
        try:
            comps = list(getattr(getattr(event, "message_obj", None), "message", None) or [])
        except Exception:
            return b""
        for c in comps:
            if c.__class__.__name__.lower() != "image":
                continue
            for attr in ("path", "file"):
                p = getattr(c, attr, "")
                if isinstance(p, str) and p and Path(p).is_file():
                    try:
                        return Path(p).read_bytes()
                    except Exception:
                        pass
            url = str(getattr(c, "url", "") or "")
            if url.startswith("http"):
                return url  # 交给上层下载
        return b""

    async def _download(self, url: str) -> bytes:
        try:
            import aiohttp
        except Exception:
            return b""
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
                async with s.get(url, headers={"User-Agent": "Mozilla/5.0"}) as r:
                    if r.status != 200:
                        return b""
                    return await r.read()
        except Exception:
            return b""

    async def _first_xxt_image(self, event) -> bytes:
        """逐张解消息里的图，返回**第一张真的是学习通签到码**的原图字节。

        「一条消息发了好几张」「先发错一张又补一张」都能处理；不是学习通签到码的图
        只是被跳过，不签、不回话。
        """
        comps = []
        try:
            comps = list(getattr(getattr(event, "message_obj", None), "message", None) or [])
        except Exception:
            return b""
        for c in comps:
            if c.__class__.__name__.lower() != "image":
                continue
            data = await self._bytes_of_component(c)
            if not data or self._img_dup(data):
                continue
            if not qr.decoder_name():
                return data           # 没有解码库：交给上层给一次提示
            text = qr.decode_image(data)
            if text and plan.is_xxt_sign_text(text):
                return data
        return b""

    async def _bytes_of_component(self, c) -> bytes:
        """Image 组件 → 字节：本地路径优先，其次 url，最后 base64://。"""
        for attr in ("path", "file"):
            p = getattr(c, attr, "")
            if isinstance(p, str) and p and Path(p).is_file():
                try:
                    return Path(p).read_bytes()
                except Exception:
                    pass
        url = str(getattr(c, "url", "") or "")
        if url.startswith("http"):
            got = await self._download(url)
            if got:
                return got
        b64 = str(getattr(c, "base64", "") or "")
        if b64.startswith("base64://"):
            import base64 as _b64
            try:
                return _b64.b64decode(b64.split("://", 1)[1])
            except Exception:
                return b""
        return b""

    def _img_dup(self, data: bytes) -> bool:
        """同一张图 5 分钟内只处理一次（转发一次签一遍会把服务端打烦）。"""
        k = plan.image_key(data)
        if not k:
            return True
        seen = self.__dict__.setdefault("_img_seen", {})
        now = _now()
        for old in [x for x, t in seen.items() if now - t > 300]:
            seen.pop(old, None)
        if k in seen:
            return True
        seen[k] = now
        return False

    async def _resolve_course(self, client, active_id: str) -> tuple:
        """按活动号反查 (courseId, classId)：pending 过期/重启丢了也能签。"""
        try:
            courses = await client.courses()
        except XxtError:
            return ("", "")
        for cid, clid, _name, _t in courses[:20]:
            try:
                acts = await client.active_list(cid, clid)
            except XxtError:
                continue
            for a in acts:
                if str(a.get("id") or "") == str(active_id):
                    return (cid, clid)
        return ("", "")

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_any_message(self, event: AstrMessageEvent):
        """群里有人发图：如果正有二维码签到在等图，就给所有账号签一遍。"""
        pend = {k: v for k, v in (self.state.get("pending") or {}).items()
                if isinstance(v, dict) and _now() <= float(v.get("exp") or 0)}
        if not self.state.get("grab_on", True):
            return                      # /结束签到 之后不再自动抓取
        if not pend and not (self._grab_queue or []):
            return
        targets = self._targets()
        gid = str(getattr(getattr(event, "message_obj", None), "group_id", "") or "")
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not gid:
            # 私聊也认（只给 owner/管理员）：群里没发、私聊发了照样能签
            if not self._is_admin(event):
                return
        elif targets and umo not in targets and gid not in " ".join(targets):
            return
        data = await self._first_xxt_image(event)
        if not data:
            return
        if not qr.decoder_name():
            if _now() - self._warn_at > WARN_GAP:
                self._warn_at = _now()
                yield event.plain_result(
                    "收到图了，但服务器没装二维码解码库，解不出 enc。\n"
                    "装一个就好：`pip install opencv-python-headless`（或 pyzbar + libzbar0）。\n"
                    "临时办法：把二维码里的链接发 ` /扫码签到 <链接>`。")
            return
        text = qr.decode_image(data)
        if not text:
            logger.info("[haut_chaoxing] 这张图没解出二维码")
            return
        # **只认学习通签到码**：别的二维码（微信、群链接、支付码）一律不理会、不回话
        if not plan.is_xxt_sign_text(text):
            logger.info("[haut_chaoxing] 不是学习通签到码，忽略（%r）" % (text or "")[:60])
            return
        enc = qr.extract_enc(text) or plan.extract_enc(text)
        done = self.state.get("done") or {}
        got_aid = qr.extract_active_id(text)
        # 「开始签到」建过队列 → 优先按队列「一个一个试」
        for aid in [a for a in (self._grab_queue or []) if a not in done]:
            item = pend.get(aid) or {}
            course_id = str(item.get("course_id") or "")
            class_id = str(item.get("class_id") or "")
            if not (course_id and class_id):
                accs = self._accounts()
                if accs:
                    course_id, class_id = await self._resolve_course(self._client(accs[0]), aid)
            results = await self._sign_all(str(item.get("course") or ""), aid, course_id, class_id,
                                           {"other_id": "2"}, plan.KIND_QR, enc=enc)
            msg = plan.report_text(str(item.get("course") or ""), plan.KIND_QR, results)
            if msg:
                done[aid] = _now()
                self.state["done"] = done
                self.state.setdefault("last_ok", {})[aid] = _now()
                self.state.setdefault("pending", {}).pop(aid, None)
                try:
                    self._grab_queue.remove(aid)
                except ValueError:
                    pass
                _save(self.state)
                left = len([a for a in (self._grab_queue or []) if a not in done])
                yield event.plain_result(msg + ("\n\n还剩 %d 条待试，继续发码就行。" % left if left else ""))
                return
        if got_aid in pend:
            queue = [got_aid]
        elif len(pend) == 1:
            queue = list(pend.keys())
        else:
            # 图里没带活动号、又有多个在等：按时间从新到旧逐个试（服务端会拒错的，不会乱签）
            queue = sorted(pend.keys(), key=lambda k: float((pend.get(k) or {}).get("at") or 0),
                           reverse=True)
        queue = [a for a in queue if a not in done]
        if not queue:
            logger.info("[haut_chaoxing] 二维码对应的活动都签成过了，这张图不再识别")
            return
        for aid in queue:
            item = pend.get(aid) or {}
            course_id = str(item.get("course_id") or "")
            class_id = str(item.get("class_id") or "")
            if not (course_id and class_id):
                accs = self._accounts()
                if accs:
                    course_id, class_id = await self._resolve_course(self._client(accs[0]), aid)
            results = await self._sign_all(str(item.get("course") or ""), aid, course_id, class_id,
                                           {"other_id": "2"}, plan.KIND_QR, enc=enc)
            msg = plan.report_text(str(item.get("course") or ""), plan.KIND_QR, results)
            if msg:
                # **签到成功就结束识别**
                done[aid] = _now()
                self.state["done"] = done
                self.state.setdefault("last_ok", {})[aid] = _now()
                self.state.setdefault("pending", {}).pop(aid, None)
                _save(self.state)
                yield event.plain_result(msg)
                return
        logger.info("[haut_chaoxing] 这张图对应的 %d 个活动都没签上（失败只记日志）" % len(queue))

    # ── 命令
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
        return not owners

    @filter.command("签到登录")
    async def login(self, event: AstrMessageEvent, arg: str = ""):
        """私聊或 owner：/签到登录 手机号 密码；或用 cookie 登录。"""
        if not self._is_admin(event):
            yield event.plain_result("登录要管理员来（私聊里发，别在群里发密码）。")
            return
        raw = _rest(event, "签到登录", "学习通登录") or str(arg or "").strip()
        parts = raw.split()
        if not parts:
            yield event.plain_result("用法：/签到登录 <手机号> <密码>\n"
                                     "或：/签到登录 cookie <_uid=..; fid=..; ...>\n"
                                     "排查：/签到登录 诊断 <手机号> <密码>（打出两条路的原始回包）")
            return
        if parts[0] in ("诊断", "排查", "debug"):
            if len(parts) < 3:
                yield event.plain_result("用法：/签到登录 诊断 <手机号> <密码>\n"
                                         "（把两条路的原始回包打出来，不含密码本身）")
                return
            try:
                rows = await XxtClient.login_probe(parts[1], parts[2], timeout=25)
            except XxtError as e:
                yield event.plain_result("诊断跑不了：%s" % e)
                return
            lines = ["学习通登录诊断（不含密码）："]
            for r in rows:
                lines.append("· %s → HTTP %s，Set-Cookie %d 条\n    %s"
                             % (r["path"], r["status"], r.get("cookies") or 0, r.get("body") or "（空）"))
            lines.append("")
            lines.append("看回包判定：\n"
                         "· 「账号或密码错误」→ 账号/密码本身不对（试手机号+学习通密码，别用教务密码）\n"
                         "· 「参数为空」→ 请求没被解析（把这段发我）\n"
                         "· 「验证码」/「频繁」/ status 里带 need → 风控，先在手机上登一次\n"
                         "· 200 且 status:true 却报没 _uid → 新设备验证")
            yield event.plain_result("\n".join(lines))
            return
        if parts[0].lower() == "cookie":
            ck = " ".join(parts[1:]).strip()
            if not ck:
                yield event.plain_result("cookie 后面要跟浏览器里那串（含 _uid 和 fid）。")
                return
            jar = {}
            for kv in ck.split(";"):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    jar[k.strip()] = v.strip()
            uid, fid = cookie_uid_fid(jar)
            if not uid:
                yield event.plain_result("这串里没有 _uid，签到签不了。")
                return
            self._upsert_account(name=uid, uname=uid, jar=jar, uid=uid, fid=fid or "0",
                                 owner=str(event.get_sender_id() or ""))
            yield event.plain_result("✅ 已保存 cookie 账号：%s" % plan.mask_phone(uid))
            return
        if len(parts) < 2:
            yield event.plain_result("要手机号和密码两个参数（在私聊里发）。")
            return
        uname, pwd = parts[0], parts[1]
        try:
            cl = await XxtClient.login(uname, pwd, timeout=25)
        except XxtError as e:
            yield event.plain_result(
                "❌ 登录失败\n%s\n\n"
                "可以先核对：\n"
                "① 账号是学习通的**手机号**，密码是**学习通密码**（不是教务/学号）；\n"
                "② 密码分大小写，逐字发（前后空格会被去掉）；\n"
                "③ 有的账号要先在手机上用验证码登录一次「激活」，再来这里；\n"
                "④ 实在不行：/签到登录 cookie <_uid=…; fid=…; _d=…>（浏览器 F12 里抄）。"
                % str(e))
            return
        self._upsert_account(name=uname, uname=uname, jar=cl.jar, uid=cl.uid, fid=cl.fid,
                             owner=str(event.get_sender_id() or ""))
        # 登录接口说成功不代表会话能用：顺手拉一次课程验一下（失败也照样记下账号，只是如实提醒）
        verify = ""
        try:
            courses = await cl.courses()
            verify = "\n· 课程列表：拿到 %d 门（会话可用）" % len(courses)
        except XxtError as e:
            verify = "\n· ⚠️ 课程列表拉不到：%s（登录是成功的，可能是 cookie 没带全，先 /签到课程 再试）" % e
        yield event.plain_result("✅ 已登录学习通：%s（fid=%s）%s\n"
                                 "同一个人可以继续登录别的号，都记在这个 QQ 名下。建议撤掉这条消息。"
                                 % (plan.mask_phone(uname), cl.fid, verify))

    def _upsert_account(self, name: str, uname: str, jar: dict, uid: str, fid: str,
                        owner: str = "") -> None:
        """同名账号就更新 cookie（换登录不会多出一条），否则新增。

        `owner` 是登录这个账号的 QQ：**一个人可以挂多个学习通账号**，报告里按手机号区分。
        """
        accs = self.state.setdefault("accounts", [])
        for a in accs:
            if isinstance(a, dict) and str(a.get("uname") or "") == str(uname):
                a.update({"jar": jar, "uid": uid, "fid": fid, "at": _now(), "enabled": True})
                if owner:
                    a["owner"] = owner
                _save(self.state)
                return
        accs.append({"name": name, "uname": uname, "jar": jar, "uid": uid, "fid": fid,
                     "owner": owner, "at": _now(), "enabled": True})
        _save(self.state)

    @filter.command("签到账号")
    async def accounts_cmd(self, event: AstrMessageEvent):
        """看已登录的学习通账号。"""
        accs = self.state.get("accounts") or []
        if not accs:
            yield event.plain_result("还没有学习通账号：/签到登录 <手机号> <密码>（私聊）。")
            return
        by_owner = {}
        for a in accs:
            by_owner.setdefault(str(a.get("owner") or "未知QQ"), []).append(a)
        img = self._card(event, card.build_accounts(by_owner, len(accs)))
        if img:
            yield event.image_result(img)
            return
        lines = ["学习通账号 %d 个，挂在 %d 个 QQ 名下：" % (len(accs), len(by_owner))]
        for owner, items in by_owner.items():
            who = owner if owner == "未知QQ" else ("QQ " + owner)
            masks = ["%s%s" % (plan.mask_phone(a.get("uname") or ""),
                               "" if a.get("enabled", True) else "（停用）") for a in items]
            lines.append("· %s：%s" % (who, "、".join(masks)))
        lines.append("同一个人可继续 /签到登录 别的号；要删 /签到删除 手机号。")
        yield event.plain_result("\n".join(lines))

    @filter.command("签到删除")
    async def delete_cmd(self, event: AstrMessageEvent, arg: str = ""):
        """删除一个账号。"""
        kw = (str(arg or "").strip() or (getattr(event, "message_str", "") or "").replace("/签到删除", "", 1).strip())
        if not kw:
            yield event.plain_result("用法：/签到删除 <手机号或末尾四位>")
            return
        accs = self.state.get("accounts") or []
        keep, hit = [], []
        for a in accs:
            u = str(a.get("uname") or "")
            if u == kw or u.endswith(kw):
                hit.append(u)
            else:
                keep.append(a)
        if not hit:
            yield event.plain_result("没找到这个账号。")
            return
        self.state["accounts"] = keep
        _save(self.state)
        yield event.plain_result("已删除：%s" % "、".join(_mask(x) for x in hit))

    @filter.command("签到课程")
    async def courses_cmd(self, event: AstrMessageEvent):
        """列出课程（确认会话还活着）。"""
        accs = self._accounts()
        if not accs:
            yield event.plain_result("先登录一个账号。")
            return
        try:
            cs = await self._client(accs[0]).courses(force=True)
        except XxtError as e:
            yield event.plain_result("拉课程失败：%s（可能是会话过期，重登一次）" % e)
            return
        if not cs:
            yield event.plain_result("这个账号名下没有课程。")
            return
        lines = ["课程 %d 门：" % len(cs)]
        for _cid, _clid, name, teacher in cs[:20]:
            lines.append("· %s%s" % (name or "(无名)", ("（%s）" % teacher) if teacher else ""))
        yield event.plain_result("\n".join(lines))

    @filter.command("签到活动")
    async def acts_cmd(self, event: AstrMessageEvent, arg: str = ""):
        """列出课程下当前的活动。"""
        accs = self._accounts()
        if not accs:
            yield event.plain_result("先登录一个账号。")
            return
        kw = str(arg or "").strip()
        cl = self._client(accs[0])
        try:
            cs = await cl.courses()
        except XxtError as e:
            yield event.plain_result("拉课程失败：%s" % e)
            return
        picked = [c for c in cs if kw and kw in (c[2] or "")] if kw else cs
        if not picked:
            yield event.plain_result("没匹配的课程（发 /签到课程 看列表）。")
            return
        lines, n = [], 0
        for cid, clid, name, _t in picked[:6]:
            try:
                acts = await cl.active_list(cid, clid)
            except XxtError as e:
                lines.append("· %s：拉活动失败（%s）" % (name, e))
                continue
            signs = [a for a in acts if str(a.get("activeType") or "2") in ("2", "")]
            lines.append("· %s：%d 个活动，其中 %d 个像签到" % (name, len(acts), len(signs)))
            for a in signs[:3]:
                lines.append("    - id=%s %s" % (a.get("id"), a.get("nameOne") or ""))
            n += len(signs)
        lines.append("\n共 %d 个签到活动（要签：/签到 <id>）" % n)
        yield event.plain_result("\n".join(lines))

    @filter.command("签到要求")
    async def info_cmd(self, event: AstrMessageEvent, arg: str = ""):
        """看这次签到要什么。"""
        aid = (str(arg or "").strip().split() or [""])[0]
        if not aid.isdigit():
            yield event.plain_result("用法：/签到要求 <活动id>")
            return
        accs = self._accounts()
        if not accs:
            yield event.plain_result("先登录一个账号。")
            return
        try:
            info = await self._client(accs[0]).active_info(aid)
        except XxtError as e:
            yield event.plain_result("取签到要求失败：%s" % e)
            return
        kind = plan.kind_of(info.get("other_id"), info.get("sign_code"))
        img = self._card(event, card.build_require(aid, "", kind, info,
                                                   self.state.get("places") or []))
        if img:
            yield event.image_result(img)
            return
        lines = ["活动 %s 的要求：" % aid, "· 方式：%s（otherId=%s）" % (plan.KIND_LABEL.get(kind), info.get("other_id") or "?"),
                 "· 签到码：%s" % (info.get("sign_code") or "（没下发）")]
        if info.get("location"):
            lines.append("· 位置：%s（%s,%s）" % (info["location"], info.get("lat") or "?", info.get("lng") or "?"))
        places = self.state.get("places") or []
        if kind == plan.KIND_LOCATION:
            lines.append("· 可选的快捷定位点：%s"
                         % ("、".join(str(p.get("label") or "") for p in places[:6]) or "还没有（/签到地点 加 名字 纬度 经度）"))
        yield event.plain_result("\n".join(lines))

    @filter.command("签到")
    async def sign_cmd(self, event: AstrMessageEvent, arg: str = ""):
        """给所有账号签一次（能自动的就自动）。"""
        parts = str(arg or "").split()
        if not parts or not parts[0].isdigit():
            yield event.plain_result("用法：/签到 <活动id> [签到码/手势]\n先 /签到活动 找 id。")
            return
        aid = parts[0]
        code = parts[1] if len(parts) > 1 else ""
        place = code if (code and not any(ch.isdigit() for ch in code)) else ""
        if place:
            code = ""          # 不是码，是地点名
        accs = self._accounts()
        if not accs:
            yield event.plain_result("先登录一个账号。")
            return
        cl = self._client(accs[0])
        try:
            info = await cl.active_info(aid)
        except XxtError as e:
            yield event.plain_result("取签到要求失败：%s" % e)
            return
        pending = (self.state.get("pending") or {}).get(aid) or {}
        course_id, class_id = str(pending.get("course_id") or ""), str(pending.get("class_id") or "")
        if not (course_id and class_id):
            try:
                cs = await cl.courses()
            except XxtError:
                cs = []
            if cs:
                course_id, class_id = cs[0][0], cs[0][1]
        kind = plan.kind_of(info.get("other_id"), info.get("sign_code") or code)
        if kind == plan.KIND_QR and not code:
            yield event.plain_result("这条是二维码签到：把二维码拍照发到群里，或 /扫码签到 <链接>。")
            return
        results = await self._sign_all(aid, aid, course_id, class_id, info, kind,
                                       enc=code if kind == plan.KIND_QR else "", place=place)
        msg = plan.notice(results, kind)
        if msg:
            yield event.plain_result(msg)
        else:
            yield event.plain_result("这次没有一个账号签上（失败详情只写日志）。")

    @filter.command("扫码签到")
    async def scan_cmd(self, event: AstrMessageEvent, arg: str = ""):
        """用文本里的 enc 给所有账号签（没有解码库时的退路）。"""
        text = (str(arg or "").strip()
                or (getattr(event, "message_str", "") or "").replace("/扫码签到", "", 1).strip())
        enc = qr.extract_enc(text)
        if not enc:
            yield event.plain_result("这段里没认出 enc。二维码内容通常是 …&enc=… 的地址；"
                                     "也可以直接把图发到群里（要装解码库）。")
            return
        aid = qr.extract_active_id(text)
        pend = self.state.get("pending") or {}
        if aid not in pend:
            aid = sorted(pend.keys(), key=lambda k: float((pend[k] or {}).get("at") or 0))[-1] if pend else ""
        item = pend.get(aid) or {}
        if not aid:
            aid = str(item.get("aid") or "")
        if not aid:
            yield event.plain_result("没找到对应的活动号：请在链接里带上 id=… 或 activeId=…。")
            return
        course_id, class_id = str(item.get("course_id") or ""), str(item.get("class_id") or "")
        if not (course_id and class_id):
            accs = self._accounts()
            try:
                cs = await self._client(accs[0]).courses() if accs else []
            except XxtError:
                cs = []
            if cs:
                course_id, class_id = cs[0][0], cs[0][1]
        results = await self._sign_all(str(item.get("course") or ""), aid, course_id, class_id,
                                       {"other_id": "2"}, plan.KIND_QR, enc=enc)
        msg = plan.notice(results, plan.KIND_QR)
        if msg:
            self.state.setdefault("pending", {}).pop(aid, None)
            _save(self.state)
            yield event.plain_result(msg)
        else:
            yield event.plain_result("这次没有一个账号签上（失败详情只写日志）。")

    @filter.command("签到提醒")
    async def watch_cmd(self, event: AstrMessageEvent, arg: str = ""):
        """开/关提醒，设置提醒群与 @ 对象。"""
        a = (str(arg or "").strip()
             or (getattr(event, "message_str", "") or "").replace("/签到提醒", "", 1).strip())
        w = self.state.setdefault("watch", {})
        if a in ("开", "on", "打开"):
            self.state["enabled"] = True
            _save(self.state)
            yield event.plain_result("✅ 自动提醒已开。（每 %d 秒看一次）" % self._poll_sec())
            return
        if a in ("关", "off", "关闭"):
            self.state["enabled"] = False
            _save(self.state)
            yield event.plain_result("自动提醒已关（手动命令还能用）。")
            return
        if a.startswith("群"):
            val = a[1:].strip()
            if val in ("清", "清空", "clear", ""):
                w["groups"] = []
                _save(self.state)
                yield event.plain_result("提醒群已清空（现在不主动推）。")
                return
            if ":" not in val:
                yield event.plain_result("群目标要用 umo，形如 aiocqhttp:GroupMessage:123456。")
                return
            groups = [g for g in (w.get("groups") or []) if g != val]
            groups.append(val)
            w["groups"] = groups
            _save(self.state)
            yield event.plain_result("✅ 已加提醒群：%s（共 %d 个）" % (val, len(groups)))
            return
        if a.startswith("@"):
            val = a[1:].strip()
            if val.lower() in ("all", "全体", ""):
                w["at"] = "all"
                _save(self.state)
                yield event.plain_result("✅ 提醒时 @全体成员。")
                return
            qq = plan.parse_at_list(val)
            if not qq:
                yield event.plain_result("QQ 号要数字，用逗号分隔。")
                return
            w["at"] = qq
            _save(self.state)
            yield event.plain_result("✅ 提醒时 @：%s" % "、".join(qq))
            return
        groups = w.get("groups") or []
        yield event.plain_result(
            "当前：%s；提醒群 %d 个；@%s\n"
            "用法：/签到提醒 开|关；/签到提醒 群 aiocqhttp:GroupMessage:123；"
            "/签到提醒 @all 或 @123456,789012"
            % ("开" if self.state.get("enabled", True) else "关",
               len(groups), "全体" if (w.get("at") or "all") == "all" else "、".join(plan.parse_at_list(w.get("at") or []))))

    @filter.command("签到地点")
    async def place_cmd(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        """快捷定位点：列 / 加 / 删 / 用（工大小助手那套，坐标按字符串存）。"""
        if not self._is_admin(event):
            yield event.plain_result("这个要管理员来。")
            return
        raw = _rest(event, "签到地点") or str(arg or "").strip()
        parts = raw.split()
        places = self.state.setdefault("places", [])
        cur = str(self.state.get("place") or "")
        if not parts:
            if not places:
                yield event.plain_result(plan.place_help())
                return
            lines = ["快捷定位点（%d 个，最多 30）：" % len(places)]
            for i, p in enumerate(places, 1):
                lines.append(plan.place_row(i, p, cur))
            lines.append("\n选用 /签到地点 用 名字；不清就用「用 清」。")
            yield event.plain_result("\n".join(lines))
            return
        op = parts[0]
        if op in ("加", "add"):
            if len(parts) < 4 or not parts[2].replace(".", "").isdigit() or not parts[3].replace(".", "").isdigit():
                yield event.plain_result("用法：/签到地点 加 名字 纬度 经度 [备注]\n例：/签到地点 加 莲4号教学楼 34.8300 113.5500 305教室")
                return
            label, lat, lng = parts[1], parts[2], parts[3]
            note = " ".join(parts[4:])[:40]
            old = plan.find_place(places, label)
            if old:
                old.update({"lat": lat, "lng": lng, "note": note, "at": _now()})
            else:
                places.insert(0, {"label": label, "lat": lat, "lng": lng, "note": note, "at": _now()})
            del places[30:]
            _save(self.state)
            yield event.plain_result("✅ 已保存「%s」：%s, %s%s\n签位置签到：/签到 <活动id> %s"
                                     % (label, lat, lng, ("（" + note + "）") if note else "", label))
            return
        if op in ("删", "del"):
            if len(parts) < 2:
                yield event.plain_result("用法：/签到地点 删 名字")
                return
            p = plan.find_place(places, parts[1])
            if not p:
                yield event.plain_result("没找到这个点（/签到地点 看列表）。")
                return
            places.remove(p)
            if str(self.state.get("place") or "") == str(p.get("label") or ""):
                self.state["place"] = ""
            _save(self.state)
            yield event.plain_result("已删除「%s」。" % (p.get("label") or ""))
            return
        if op in ("用", "use"):
            name = " ".join(parts[1:]).strip()
            if name in ("", "清", "无"):
                self.state["place"] = ""
                _save(self.state)
                yield event.plain_result("已取消选点，位置签到将用配置里的坐标。")
                return
            p = plan.find_place(places, name)
            if not p:
                yield event.plain_result("没找到「%s」（/签到地点 看列表）。" % name)
                return
            self.state["place"] = str(p.get("label") or "")
            _save(self.state)
            yield event.plain_result("✅ 位置签到默认用「%s」：%s, %s"
                                     % (p.get("label"), p.get("lat"), p.get("lng")))
            return
        yield event.plain_result(plan.place_help())

    @filter.command("签到列表")
    async def list_cmd(self, event: AstrMessageEvent):
        """列出所有签到（格式：课程-签到名）。"""
        rows = await self._scan_signs()
        if not rows:
            yield event.plain_result("现在没有任何签到活动（或课程列表拉不到：%s）。"
                                     % (self._last_err or "未知原因"))
            return
        accs = self._accounts()
        signed = self.state.get("signed") or {}
        img = self._card(event, card.build_list(rows, len(accs), signed))
        if img:
            yield event.image_result(img)
            return
        lines = ["学习通签到（共 %d 条）：" % len(rows)]
        for i, r in enumerate(rows, 1):
            lines.append(plan.sign_line(i, r["course"], r["title"], r["kind"], r["remain"], r["aid"]))
            got = len(signed.get(r["aid"]) or {})
            if accs:
                lines.append("    已签 %d/%d" % (got, len(accs)))
        lines.append("\n签某一条：/签到 <id>；抓二维码：/开始签到")
        yield event.plain_result("\n".join(lines))

    @filter.command("开始签到")
    async def start_cmd(self, event: AstrMessageEvent):
        """开始抓取二维码签到：只列没签到的，排队一个一个试。"""
        if not self._is_admin(event):
            yield event.plain_result("这个要管理员来。")
            return
        rows = await self._scan_signs(only_qr=True, only_unsigned=True)
        self.state["grab_on"] = True
        self._grab_queue = [r["aid"] for r in rows]
        # 顺手把它们放进 pending，这样发图时能直接签
        pend = self.state.setdefault("pending", {})
        for r in rows:
            pend.setdefault(r["aid"], {"course": r["course"], "course_id": r["course_id"],
                                       "class_id": r["class_id"], "at": _now(),
                                       "exp": _now() + QR_TTL, "title": r["title"]})
        _save(self.state)
        lines = [plan.sign_line(i, r["course"], r["title"], r["kind"], r["remain"], r["aid"])
                 for i, r in enumerate(rows, 1)]
        yield event.plain_result(plan.queue_text(lines))

    @filter.command("结束签到")
    async def stop_cmd(self, event: AstrMessageEvent):
        """结束自动抓取二维码签到。"""
        if not self._is_admin(event):
            yield event.plain_result("这个要管理员来。")
            return
        self.state["grab_on"] = False
        self._grab_queue = []
        _save(self.state)
        yield event.plain_result("已结束扫码签到：不再自动抓取二维码。\n"
                                 "手动还能用：/签到 <活动id>、/扫码签到 <链接>；重新开：/开始签到。")

    # ── 兼容旧命令名（services 里那三条已下架，这里只留一份实现）──
    @filter.command("学习通登录")
    async def alias_login(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        """旧名字：等同 /签到登录（v11 接口登录，只存 cookie）。"""
        async for r in self.login(event, arg):
            yield r

    @filter.command("学习通课程")
    async def alias_courses(self, event: AstrMessageEvent):
        """旧名字：等同 /签到课程。"""
        async for r in self.courses_cmd(event):
            yield r

    @filter.command("学习通签到")
    async def alias_sign(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        """旧名字：带活动 id 就是去签，不带就是列出来。"""
        raw = _rest(event, "学习通签到", "签到") or str(arg or "").strip()
        first = raw.split()[0] if raw.split() else ""
        if first.isdigit():
            async for r in self.sign_cmd(event, raw):
                yield r
        else:
            async for r in self.list_cmd(event):
                yield r

    @filter.command("签到样式")
    async def style_cmd(self, event: AstrMessageEvent, arg: str = ""):
        """签到类命令的图片样式：日间 / 夜间 / 自动（自动 = 19:00–07:00 用夜间）。"""
        a = _rest(event, "签到样式") or str(arg or "").strip()
        a = a.strip().lower()
        names = {"日": "day", "白天": "day", "日间": "day", "浅色": "day", "亮": "day",
                 "夜": "night", "夜间": "night", "晚上": "night", "深色": "night", "暗": "night",
                 "自动": "auto", "automatic": "auto", "auto": "auto",
                 "day": "day", "light": "day", "night": "night", "dark": "night"}
        if a in names:
            self.state["card_style"] = names[a]
            _save(self.state)
            label = {"day": "日间", "night": "夜间", "auto": "自动（19:00–07:00 夜间）"}[names[a]]
            yield event.plain_result("✅ 图片样式：%s" % label)
            return
        cur = self._card_style()
        label = {"day": "日间", "night": "夜间"}.get(cur, "自动（19:00–07:00 夜间）")
        yield event.plain_result(
            "现在的图片样式：%s\n改：/签到样式 日|夜|自动\n"
            "（单条命令想看纯文字：加 `-t`，例如 /签到列表 -t）\n"
            "画不出图时（服务器没装 Pillow 或没有中文字体）会自动退回纯文字。"
            % label)

    @filter.command("签到测试")
    async def test_cmd(self, event: AstrMessageEvent):
        """往提醒群发一条测试提醒（验 @ 与连接）。"""
        if not self._is_admin(event):
            yield event.plain_result("这个要管理员来。")
            return
        if not self._targets():
            yield event.plain_result("还没设提醒群：/签到提醒 群 aiocqhttp:GroupMessage:123456")
            return
        n = await self._broadcast("【学习通】提醒测试：@ 与推送链路正常。", with_at=True)
        yield event.plain_result("发了 %d/%d 个群（失败只写日志）。" % (n, len(self._targets())))

    @filter.command("签到状态")
    async def status_cmd(self, event: AstrMessageEvent):
        """一眼看健康度。"""
        accs = self.state.get("accounts") or []
        pend = self.state.get("pending") or {}
        last = self._last_round
        pairs = [
            ("学习通签到", "开" if self.state.get("enabled", True) else "关"),
        ]
        lines = [
            "学习通签到：%s" % ("开" if self.state.get("enabled", True) else "关"),
            "· 账号：%d 个（启用 %d）" % (len(accs), len(self._accounts())),
            "· 扫码签到：%s%s" % ("抓取中" if self.state.get("grab_on", True) else "已结束",
                              ("（队列 %d 条）" % len(self._grab_queue)) if self._grab_queue else ""),
            "· 提醒群：%d 个；@%s" % (len(self._targets()),
                                   "全体" if (self.state.get("watch", {}).get("at") or "all") == "all" else "指定号"),
            "· 在等图的二维码签到：%d 个（已签成 %d 个，不再识别）"
            % (len(pend), len(self.state.get("done") or {})),
            "· 二维码解码：%s" % (qr.decoder_name() or "没装（pip install opencv-python-headless）"),
            "· 上轮检查：%s" % (time.strftime("%H:%M:%S", time.localtime(last)) if last else "还没跑过"),
        ]
        if pend:
            lines.append("· 在等图的：")
            for aid, it in list(pend.items())[:5]:
                left = int((float(it.get("exp") or 0) - _now()) / 60)
                lines.append("    %s %s（还能等 %d 分钟）" % (aid, it.get("course") or "", max(0, left)))
        # 卡片版：把上面那些「· 键：值」折成 (键, 值) 交给 card
        img = ""
        try:
            for ln in lines[1:]:
                if ln.startswith("· ") and "：" in ln:
                    k, v = ln[2:].split("：", 1)
                    pairs.append((k.strip(), v.strip()))
            img = self._card(event, card.build_status(pairs, pend if pend else None))
        except Exception as e:
            logger.info("[haut_chaoxing] 状态卡片没画成：%s" % e)
        if img:
            yield event.image_result(img)
            return
        last_ok = self.state.get("last_ok") or {}
        if last_ok:
            aid, ts = sorted(last_ok.items(), key=lambda kv: float(kv[1] or 0))[-1]
            lines.append("· 上次签成：%s（%s）"
                         % (aid, time.strftime("%m-%d %H:%M", time.localtime(float(ts)))))
        if self._last_err:
            lines.append("· 最近一次出错：%s" % self._last_err[:120])
        yield event.plain_result("\n".join(lines))
