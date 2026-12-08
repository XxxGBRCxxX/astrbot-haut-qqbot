"""机器人权限管理（分级 + 黑名单 + 审计）。

AstrBot 自己只有「平台管理员」这一个概念；多人共管一个群时不够用：
有人只该看点数据、有人能改关键词、有人能备份插件，还有人得被挡在外面。
这个插件把这些分清楚，并且**只写一个共享文件** `data/haut_perm.json` ——
我们自己的其它插件（插件体检、防刷屏）读的是同一份，所以权限是**一套**，不是各管各的。

角色（从高到低）
  owner    整机最高。能改任何人的角色、能初始化、能看审计。
  admin    本群管理员。能改关键词、开防刷、跑插件体检/备份这类「会动数据」的命令。
  trusted  可信群友。能用查询类命令（课表导入、看新闻），但不碰管理命令。
  user     普通群友。公开命令照用。
  banned   被限制。机器人**不回应**他的消息（群管权限仍然生效，我们只挡 bot 这一层）。

命令
  /权限                    我是谁 + 各角色人数
  /权限 列表                列出 owner / 本群管理员 / 可信 / 黑名单
  /权限 授权 @某人 [管理员|可信]   owner
  /权限 收回 @某人            owner
  /权限 初始化               首次部署：把自己设为 owner（仅在还没有 owner 时）
  /黑名单 列表 | 加 @某人 [原因] | 删 @某人   owner 或 admin
  /审计 [条数]               最近的管理操作流水

边界：**不动 QQ 群权限**（不禁言、不踢人）、不读私聊内容、审计只记「谁在哪个群用了哪条命令」，
不记消息正文。
"""

import json
import os
import time
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

try:  # AstrBot ≥ 4 认这个类型：它会把「剩下的所有词」拼成一个字符串传进来
    from astrbot.api.event import GreedyStr  # type: ignore
except Exception:  # 老版本没有导出，就从内部模块拿
    try:
        from astrbot.core.star.filter.command import GreedyStr  # type: ignore
    except Exception:  # 再没有就退化成普通 str（至少不会 import 失败）
        GreedyStr = str  # type: ignore

PLUGIN_DIR = Path(__file__).parent
DATA_ROOT = PLUGIN_DIR.parents[1]
PERM_FILE = DATA_ROOT / "haut_perm.json"

AUDIT_MAX = 500
ROLE_NAMES = {"owner": "owner（整机最高）", "admin": "管理员（本群）",
              "trusted": "可信群友", "user": "普通群友", "banned": "已被限制"}


# ── 纯函数（可单测）
def blank_perm() -> dict:
    return {"owners": [], "admins": {}, "trusted": [], "banned": [], "audit": []}


def normalize_perm(data: dict) -> dict:
    """把外部文件补成完整结构（老文件只有 owners/admins 也能读）。"""
    d = blank_perm()
    if isinstance(data, dict):
        for k in ("owners", "trusted"):
            v = data.get(k)
            if isinstance(v, list):
                d[k] = [str(x) for x in v]
        adm = data.get("admins")
        if isinstance(adm, dict):
            d["admins"] = {str(g): [str(x) for x in (v or [])] for g, v in adm.items() if isinstance(v, list)}
        ban = data.get("banned")
        if isinstance(ban, list):
            d["banned"] = [x if isinstance(x, dict) else {"qq": str(x), "why": "", "ts": 0} for x in ban]
        aud = data.get("audit")
        if isinstance(aud, list):
            d["audit"] = aud[-AUDIT_MAX:]
    return d


def role_of(perm: dict, uid: str, gid: str = "") -> str:
    uid, gid = str(uid or ""), str(gid or "")
    if not uid:
        return "user"
    if uid in perm["owners"]:
        return "owner"
    if any(str(b.get("qq")) == uid for b in perm["banned"]):
        return "banned"
    if gid and uid in [str(x) for x in (perm["admins"].get(gid) or [])]:
        return "admin"
    if uid in perm["trusted"]:
        return "trusted"
    return "user"


def can_manage(perm: dict, uid: str, gid: str = "") -> bool:
    return role_of(perm, uid, gid) in ("owner", "admin")


def audit(perm: dict, who: str, what: str, gid: str = "", result: str = "") -> dict:
    perm["audit"].append({"ts": int(time.time()), "qq": str(who), "gid": str(gid),
                          "what": what, "result": result})
    perm["audit"] = perm["audit"][-AUDIT_MAX:]
    return perm


def fmt_time(ts: int) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ts or 0))


def load_perm() -> dict:
    """读权限文件。

    解析失败**先把坏文件改名留档**（`.bad-<时间戳>`）再返回空结构 ——
    以前是静默返回空、紧接着 `__init__` 把空结构写回去，等于「文件里多一个逗号就把
    owner/黑名单/审计全清空」，而且没有 owner 时任何人都能 `/权限 初始化` 抢 owner。
    """
    if PERM_FILE.exists():
        try:
            return normalize_perm(json.loads(PERM_FILE.read_text(encoding="utf-8")))
        except Exception as e:  # noqa: BLE001
            bad = PERM_FILE.with_name(PERM_FILE.name + ".bad-%d" % int(time.time()))
            try:
                PERM_FILE.rename(bad)
                logger.warning("[bot_perm] 权限文件解析失败（%s），已改名留档：%s" % (e, bad.name))
            except Exception as e2:  # noqa: BLE001
                logger.warning("[bot_perm] 权限文件解析失败（%s），改名也失败：%s" % (e, e2))
    return blank_perm()


def save_perm(perm: dict) -> None:
    """原子写：先写 .tmp 再 os.replace，断电不会留下半个 JSON。"""
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    tmp = PERM_FILE.with_name(PERM_FILE.name + ".tmp")
    tmp.write_text(json.dumps(perm, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, PERM_FILE)


def _uid(event) -> str:
    fn = getattr(event, "get_sender_id", None)
    if callable(fn):
        try:
            return str(fn() or "")
        except Exception:
            return ""
    return ""


def _gid(event) -> str:
    fn = getattr(event, "get_group_id", None)
    if callable(fn):
        try:
            return str(fn() or "")
        except Exception:
            return ""
    return ""


def _at(event):
    msg = getattr(getattr(event, "message_obj", None), "message", None)
    if isinstance(msg, list):
        for comp in msg:
            if type(comp).__name__.lower() == "at":
                qq = getattr(comp, "qq", None)
                nm = getattr(comp, "name", "") or ""
                if qq and str(qq) not in ("all", "everyone"):
                    return str(qq), str(nm)
    return None, None


@register("astrbot_plugin_bot_perm", "HAUT Vibe Coding Group.", "机器人权限管理（分级 + 黑名单 + 审计）", "1.0.1")
class BotPermPlugin(Star):
    def __init__(self, context: Context, config=None, *args, **kwargs):
        super().__init__(context)
        self.config = config if isinstance(config, dict) else {}
        try:  # 权限文件读坏也不许影响加载
            perm = load_perm()
        except Exception as e:
            logger.warning("[bot_perm] 读权限文件失败，先用空权限：%s" % e)
            perm = blank_perm()
        for qq in self.config.get("owner_qq") or []:
            if str(qq) and str(qq) not in perm["owners"]:
                perm["owners"].append(str(qq))
        try:
            save_perm(perm)
        except Exception as e:
            logger.warning("[bot_perm] 写权限文件失败（只读环境？）：%s" % e)
        logger.info("[bot_perm] owners=%d admins=%d trusted=%d banned=%d"
                    % (len(perm["owners"]), len(perm["admins"]), len(perm["trusted"]), len(perm["banned"])))

    # ── 自己是谁
    @filter.command("权限")
    async def perm(self, event: AstrMessageEvent, action: str = "", rest: GreedyStr = ""):
        uid, gid = _uid(event), _gid(event)
        p = load_perm()
        act = (action or "").strip()

        if not act:
            role = role_of(p, uid, gid)
            lines = ["你的身份：%s" % ROLE_NAMES[role]]
            lines.append("owner %d 人 · 本群管理员 %d 人 · 可信 %d 人 · 黑名单 %d 人"
                         % (len(p["owners"]), len(p["admins"].get(gid) or []), len(p["trusted"]), len(p["banned"])))
            if not p["owners"]:
                lines.append("")
                lines.append("还没有 owner —— 发 /权限 初始化 把自己设为 owner。")
            lines.append("")
            lines.append("/权限 列表 看全部；管理员命令见 /帮助 权限")
            yield event.plain_result("\n".join(lines))
            return

        if act == "初始化":
            if p["owners"]:
                yield event.plain_result("已经有 owner 了（%d 人）。要加人请让 owner 用 /权限 授权。" % len(p["owners"]))
                return
            if not uid:
                yield event.plain_result("拿不到你的账号，没法初始化。")
                return
            p["owners"].append(uid)
            audit(p, uid, "初始化 owner", gid, uid)
            save_perm(p)
            yield event.plain_result("已把 %s 设为 owner。之后用 /权限 授权 @某人 加管理员。" % uid)
            return

        if act == "列表":
            lines = ["【权限】"]
            lines.append("owner：%s" % ("、".join(p["owners"]) or "（还没设置）"))
            admins = p["admins"].get(gid) or []
            lines.append("本群管理员：%s" % ("、".join(str(a) for a in admins) or "（无）"))
            lines.append("可信群友：%s" % ("、".join(p["trusted"]) or "（无）"))
            if p["banned"]:
                lines.append("黑名单：")
                for b in p["banned"][:10]:
                    lines.append("  %s　%s　%s" % (b.get("qq"), b.get("why") or "未写原因", fmt_time(b.get("ts"))))
            else:
                lines.append("黑名单：（空）")
            lines.append("")
            lines.append("权限文件：%s（data 目录，备份它等于备份权限）" % PERM_FILE)
            yield event.plain_result("\n".join(lines))
            return

        if act in ("授权", "授予", "收回"):
            if role_of(p, uid, gid) != "owner":
                yield event.plain_result("只有 owner 能改角色。")
                return
            target, tname = _at(event)
            if not target:
                target = (rest or "").strip().split()[0] if (rest or "").strip() else ""
            if not target or not target.isdigit():
                yield event.plain_result("用法：/权限 授权 @某人 [管理员|可信]")
                return
            role_word = ""
            _tokens = (rest or "").strip().split()
            for _t in reversed(_tokens):
                if _t in ("管理员", "admin", "可信", "trusted", "owner", "所有者"):
                    role_word = _t
                    break
            if not role_word and _tokens:
                role_word = _tokens[-1]
            if act == "收回":
                changed = []
                if target in p["owners"]:
                    p["owners"].remove(target)
                    changed.append("owner")
                for g in list(p["admins"].keys()):
                    if target in p["admins"][g]:
                        p["admins"][g].remove(target)
                        changed.append("管理员(%s)" % g)
                if target in p["trusted"]:
                    p["trusted"].remove(target)
                    changed.append("可信")
                audit(p, uid, "收回角色", gid, "%s %s" % (target, "、".join(changed) or "无变化"))
                save_perm(p)
                yield event.plain_result(
                    "已收回 %s 的 %s。" % (tname or target, "、".join(changed)) if changed
                    else "%s 本来就没有特殊角色。" % (tname or target)
                )
                return

            # 授权
            if role_word in ("管理员", "admin"):
                if not gid:
                    yield event.plain_result("管理员是按群算的，要在群里 @ 他。")
                    return
                bucket = p["admins"].setdefault(gid, [])
                if target in bucket:
                    yield event.plain_result("%s 已经是本群管理员。" % (tname or target))
                    return
                bucket.append(target)
                audit(p, uid, "设为管理员", gid, target)
                save_perm(p)
                yield event.plain_result("已把 %s 设为本群管理员。" % (tname or target))
                return
            if role_word in ("可信", "trusted"):
                if target in p["trusted"]:
                    yield event.plain_result("%s 已经是可信群友。" % (tname or target))
                    return
                p["trusted"].append(target)
                audit(p, uid, "设为可信", gid, target)
                save_perm(p)
                yield event.plain_result("已把 %s 设为可信群友。" % (tname or target))
                return
            if role_word in ("owner", "所有者"):
                if target in p["owners"]:
                    yield event.plain_result("%s 已经是 owner。" % target)
                    return
                p["owners"].append(target)
                audit(p, uid, "设为 owner", gid, target)
                save_perm(p)
                yield event.plain_result("已把 %s 设为 owner（请确认你信任他）。" % target)
                return
            yield event.plain_result("角色只认：管理员 / 可信 / owner。例：/权限 授权 @小明 管理员")

    # ── 黑名单
    @filter.command("黑名单")
    async def blacklist(self, event: AstrMessageEvent, action: str = "", rest: GreedyStr = ""):
        uid, gid = _uid(event), _gid(event)
        p = load_perm()
        act = (action or "").strip()

        if not act or act == "列表":
            if not p["banned"]:
                yield event.plain_result("黑名单是空的。")
                return
            lines = ["【黑名单】%d 人（机器人不回应他们的消息）" % len(p["banned"])]
            for b in p["banned"][:15]:
                lines.append("  %s　%s　%s" % (b.get("qq"), b.get("why") or "未写原因", fmt_time(b.get("ts"))))
            yield event.plain_result("\n".join(lines))
            return

        if not can_manage(p, uid, gid):
            yield event.plain_result("这个只有 owner 或本群管理员能用。")
            return

        target, tname = _at(event)
        if not target:
            target = (rest or "").strip().split()[0] if (rest or "").strip() else ""
        if not target or not target.isdigit():
            yield event.plain_result("用法：/黑名单 加 @某人 原因 / /黑名单 删 @某人")
            return
        if target in p["owners"]:
            yield event.plain_result("不能动 owner。")
            return

        if act in ("加", "添加"):
            why = re_sub_at(rest)
            if any(str(b.get("qq")) == target for b in p["banned"]):
                yield event.plain_result("%s 已经在黑名单里。" % (tname or target))
                return
            p["banned"].append({"qq": target, "why": why[:60], "ts": int(time.time()), "by": uid})
            audit(p, uid, "加入黑名单", gid, "%s %s" % (target, why))
            save_perm(p)
            yield event.plain_result("已把 %s 加入黑名单%s。他发消息机器人不会回。"
                                     % (tname or target, "（%s）" % why if why else ""))
            return

        if act in ("删", "删除", "移除"):
            before = len(p["banned"])
            p["banned"] = [b for b in p["banned"] if str(b.get("qq")) != target]
            audit(p, uid, "移出黑名单", gid, target)
            save_perm(p)
            yield event.plain_result(
                "已把 %s 移出黑名单。" % (tname or target) if len(p["banned"]) < before
                else "%s 不在黑名单里。" % (tname or target)
            )
            return

        yield event.plain_result("用法：/黑名单 [列表 | 加 @某人 原因 | 删 @某人]")

    # ── 审计
    @filter.command("审计")
    async def audit_log(self, event: AstrMessageEvent, count: str = ""):
        uid, gid = _uid(event), _gid(event)
        p = load_perm()
        if role_of(p, uid, gid) not in ("owner", "admin"):
            yield event.plain_result("这个只有 owner 或本群管理员能看。")
            return
        try:
            n = max(1, min(30, int(count)))
        except ValueError:
            n = 10
        if not p["audit"]:
            yield event.plain_result("还没有管理操作流水。")
            return
        lines = ["【审计】最近 %d 条（谁 / 做了什么 / 什么时候）" % n]
        for a in p["audit"][-n:][::-1]:
            lines.append("  %s %s　%s%s" % (
                fmt_time(a.get("ts", 0)), a.get("qq", "?"), a.get("what", "?"),
                "　" + a["result"] if a.get("result") else ""))
        lines.append("")
        lines.append("（只记「谁在哪个群用了哪条命令」，不记消息正文）")
        yield event.plain_result("\n".join(lines))

    # ── 拦截黑名单
    @filter.event_message_type(filter.EventMessageType.ALL)
    async def guard_banned(self, event: AstrMessageEvent):
        uid, gid = _uid(event), _gid(event)
        if not uid:
            return
        p = load_perm()
        if role_of(p, uid, gid) != "banned":
            return
        # 能停就停（不同 AstrBot 版本方法名不同，都试一遍，失败也不抛）
        for name in ("stop_event", "stop", "set_result"):
            fn = getattr(event, name, None)
            if callable(fn):
                try:
                    fn() if name != "set_result" else fn("")
                    break
                except Exception:
                    continue
        try:
            yield event.plain_result("你已被限制使用本机器人。有问题请在群里找管理员。")
        except Exception:
            pass


def re_sub_at(text: str) -> str:
    """从「加 @某人 原因」里抠出原因（去掉 @ 组件与角色词）。"""
    import re

    t = re.sub(r"\[CQ:at,[^\]]*\]", "", text or "")
    t = re.sub(r"@\S+", "", t)
    t = re.sub(r"^\s*(加|添加|删|删除|移除)\s*", "", t)
    return t.strip()
