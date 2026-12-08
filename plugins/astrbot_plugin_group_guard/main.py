"""群内秩序：防刷屏 + 关键词提醒（不删消息、不踢人，只提醒）。

为什么做这两个：你装的 `QQ群管` 能禁言/踢人，但**没人盯着的时候它不会自己动**；
商店的答疑插件是"问答"，不是"听到某个词就提醒"。这两个补的正是这道缝。

  · **防刷屏**：短时间发太多条、或同一句连刷，就先提醒一次（每人有冷却，
    不刷屏的人一次都不会被提醒）。默认只提醒、不禁言 —— 误伤比漏判更难挽回。
  · **关键词提醒**：管理员登记「词 → 回什么」，谁提到这个词就回一条，
    比如「报错 / 闪退」→ 指向群置顶的报错模板。同一条在群里 5 分钟内只提醒一次。

命令：
  /关键词                看已登记的词
  /关键词 加 <词> <回复>   管理员
  /关键词 删 <词>         管理员
  /防刷                  看当前阈值与开关
  /防刷 开|关             管理员（临时关掉，比如开班会时）

边界：**不删消息、不禁言、不读私聊、不落聊天正文**（只在内存里记"最近几条的时间戳
和最后一句的指纹"，进程重启即清空）。
"""

import json
import os
import re
import time
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

try:  # AstrBot ≥ 4：把「剩下的所有词」拼成一个字符串传进来
    from astrbot.api.event import GreedyStr  # type: ignore
except Exception:
    try:
        from astrbot.core.star.filter.command import GreedyStr  # type: ignore
    except Exception:
        GreedyStr = str  # type: ignore

PLUGIN_DIR = Path(__file__).parent
DATA_ROOT = PLUGIN_DIR.parents[1]
KW_FILE = PLUGIN_DIR / "keywords.json"
PERM_FILE = DATA_ROOT / "haut_perm.json"
STATE_FILE = PLUGIN_DIR / "guard_state.json"


# ── 纯函数（可单测）
def normalize(text: str) -> str:
    """比对"复读"时用：去空白、去标点、小写。"""
    return re.sub(r"[\s\W_]+", "", (text or "").lower())


def hit_rate(times, now: float, window: float, limit: int) -> bool:
    """window 秒内是否超过 limit 条。"""
    recent = [t for t in times if now - t <= window]
    return len(recent) > limit


def prune(times, now: float, window: float):
    return [t for t in times if now - t <= window]


def match_keyword(text: str, rules: dict):
    """返回第一条命中的 (词, 回复)；没有就 None。"""
    low = (text or "").lower()
    for word, reply in rules.items():
        if word and word.lower() in low:
            return word, reply
    return None


def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return default


def save_json(path: Path, data):
    """原子写：tmp + os.replace。写到一半断电会留下半个 JSON，下次读就静默回默认值。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def is_admin(event, extra) -> bool:
    uid = ""
    fn = getattr(event, "get_sender_id", None)
    if callable(fn):
        try:
            uid = str(fn() or "")
        except Exception:
            uid = ""
    if uid and uid in [str(x) for x in (extra or [])]:
        return True
    try:
        if PERM_FILE.exists():
            d = json.loads(PERM_FILE.read_text(encoding="utf-8"))
            if uid and uid in [str(x) for x in (d.get("owners") or [])]:
                return True
            gid = ""
            fn3 = getattr(event, "get_group_id", None)
            if callable(fn3):
                try:
                    gid = str(fn3() or "")
                except Exception:
                    gid = ""
            admins = (d.get("admins") or {}).get(gid) or []
            if uid and uid in [str(x) for x in admins]:
                return True
    except Exception:
        pass
    sender = getattr(getattr(event, "message_obj", None), "sender", None)
    if str(getattr(sender, "role", "") or "").lower() in ("admin", "owner"):
        return True
    fn2 = getattr(event, "is_admin", None)
    if callable(fn2):
        try:
            return bool(fn2())
        except Exception:
            return False
    return False


def _gid(event) -> str:
    fn = getattr(event, "get_group_id", None)
    if callable(fn):
        try:
            return str(fn() or "")
        except Exception:
            return ""
    return ""


def _uid(event) -> str:
    fn = getattr(event, "get_sender_id", None)
    if callable(fn):
        try:
            return str(fn() or "")
        except Exception:
            return ""
    return ""


@register("astrbot_plugin_group_guard", "HAUT Vibe Coding Group.", "防刷屏 + 关键词提醒", "1.0.1")
class GroupGuard(Star):
    def __init__(self, context: Context, config=None, *args, **kwargs):
        super().__init__(context)
        self.config = config if isinstance(config, dict) else {}
        self.admins = self.config.get("admin_qq") or []
        g = self.config.get("guard") or {}
        self.window = int(g.get("window_seconds", 10))
        self.limit = int(g.get("messages_per_window", 8))
        self.repeat = int(g.get("repeat_times", 4))
        self.warn_cooldown = int(g.get("warn_cooldown_seconds", 120))
        self.kw_cooldown = int(g.get("keyword_cooldown_seconds", 300))

        self.enabled = True
        try:
            self.rules = load_json(KW_FILE, {})
            if not isinstance(self.rules, dict):
                self.rules = {}
        except Exception as e:  # 关键词文件读坏也不能让插件装不上
            logger.warning("[group_guard] 关键词文件读坏，先当空的：%s" % e)
            self.rules = {}
        state = load_json(STATE_FILE, {})
        if state.get("enabled") is False:
            self.enabled = False

        self._hits = {}        # (gid,uid) -> [ts...]
        self._last = {}        # (gid,uid) -> (norm_text, streak)
        self._warned = {}      # (gid,uid) -> ts
        self._kw_sent = {}     # (gid,word) -> ts
        self._seen_msgs = 0    # 用来触发内存表清理（每 500 条一次）
        logger.info("[group_guard] 关键词 %d 条；防刷 %s（%d 条/%d 秒，复读 %d 次）"
                    % (len(self.rules), "开" if self.enabled else "关",
                       self.limit, self.window, self.repeat))

    # ── 关键词管理
    @filter.command("关键词")
    async def keyword(self, event: AstrMessageEvent, action: str = "", rest: GreedyStr = ""):
        act = (action or "").strip()
        if not act:
            if not self.rules:
                yield event.plain_result(
                    "还没有登记关键词。\n用法：/关键词 加 报错 把报错截图和版本号发群里，别只发「用不了」"
                )
                return
            lines = ["【关键词提醒】%d 条：" % len(self.rules)]
            for w, r in list(self.rules.items())[:15]:
                lines.append("  %s → %s" % (w, r[:40]))
            yield event.plain_result("\n".join(lines))
            return

        if act in ("加", "添加", "add"):
            if not is_admin(event, self.admins):
                yield event.plain_result("只有管理员能加关键词。")
                return
            body = (rest or "").strip()
            if not body:
                yield event.plain_result("用法：/关键词 加 报错 把报错截图和版本号发群里")
                return
            parts = body.split(None, 1)
            word = parts[0]
            reply = parts[1].strip() if len(parts) > 1 else ""
            if len(word) < 2:
                yield event.plain_result("关键词至少两个字，不然满屏误触发。")
                return
            if not reply:
                yield event.plain_result("再给一句回复：/关键词 加 %s <要回的话>" % word)
                return
            self.rules[word] = reply[:200]
            save_json(KW_FILE, self.rules)
            yield event.plain_result("已登记：%s → %s（提到就回，5 分钟内同一词只回一次）" % (word, reply[:40]))
            return

        if act in ("删", "删除", "del"):
            if not is_admin(event, self.admins):
                yield event.plain_result("只有管理员能删关键词。")
                return
            word = (rest or "").strip()
            if word in self.rules:
                self.rules.pop(word)
                save_json(KW_FILE, self.rules)
                yield event.plain_result("已删除：%s" % word)
            else:
                yield event.plain_result("没有这个关键词：%s" % word)
            return

        yield event.plain_result("用法：/关键词 [加 词 回复 | 删 词]")

    @filter.command("防刷")
    async def guard_cmd(self, event: AstrMessageEvent, action: str = ""):
        act = (action or "").strip()
        if act in ("开", "on", "启用", "关", "off", "停用"):
            if not is_admin(event, self.admins):
                yield event.plain_result("只有管理员能改防刷开关。")
                return
            self.enabled = act in ("开", "on", "启用")
            save_json(STATE_FILE, {"enabled": self.enabled})
            yield event.plain_result("防刷已%s。" % ("开启" if self.enabled else "关闭（开会/活动时用）"))
            return
        yield event.plain_result(
            "【防刷】%s\n"
            "阈值：%d 秒内超过 %d 条 → 提醒；同一句连发 %d 次 → 提醒\n"
            "每人 %d 秒内最多被提醒一次；不刷屏的人不会被提醒\n"
            "（只提醒，不禁言、不删消息；改阈值去插件配置）"
            % ("开启" if self.enabled else "关闭", self.window, self.limit, self.repeat, self.warn_cooldown)
        )

    # ── 每条消息都过一遍
    @filter.event_message_type(filter.EventMessageType.ALL)
    async def watch(self, event: AstrMessageEvent):
        gid, uid = _gid(event), _uid(event)
        if not gid or not uid:
            return
        text = (getattr(event, "message_str", "") or "").strip()
        if not text or text.startswith("/"):
            return
        now = time.time()

        # 内存表兜底清理：常驻几个月后 (gid,uid) 只会越攒越多。
        # 每 500 条消息扫一次，把「最近的记录都已经过期」的键删掉，上限 20000 个键。
        self._seen_msgs = getattr(self, "_seen_msgs", 0) + 1
        if self._seen_msgs % 500 == 0 or len(self._hits) > 20000:
            cutoff = now - max(self.window, self.warn_cooldown, self.kw_cooldown) * 2
            for key in list(self._hits.keys()):
                if not self._hits.get(key) or max(self._hits[key]) < cutoff:
                    self._hits.pop(key, None)
                    self._last.pop(key, None)
                    self._warned.pop(key, None)
            for key in list(self._warned.keys()):
                if self._warned[key] < cutoff:
                    self._warned.pop(key, None)
            for key in list(self._kw_sent.keys()):
                if self._kw_sent[key] < cutoff:
                    self._kw_sent.pop(key, None)

        # 关键词提醒（管理员自己发的也算，方便演示）
        hit = match_keyword(text, self.rules)
        if hit:
            word, reply = hit
            last = self._kw_sent.get((gid, word), 0)
            if now - last >= self.kw_cooldown:
                self._kw_sent[(gid, word)] = now
                yield event.plain_result(reply)
                return

        if not self.enabled:
            return

        # 防刷：频率
        key = (gid, uid)
        times = prune(self._hits.get(key, []), now, self.window)
        times.append(now)
        self._hits[key] = times
        over = len(times) > self.limit

        # 防刷：复读
        norm = normalize(text)
        last_text, streak = self._last.get(key, ("", 0))
        streak = streak + 1 if norm and norm == last_text else 1
        self._last[key] = (norm, streak)
        repeat_over = streak >= self.repeat

        if not (over or repeat_over):
            return
        if now - self._warned.get(key, 0) < self.warn_cooldown:
            return
        self._warned[key] = now
        self._hits[key] = []
        self._last[key] = (norm, 0)

        name = ""
        fn = getattr(event, "get_sender_name", None)
        if callable(fn):
            try:
                name = str(fn() or "")
            except Exception:
                name = ""
        why = "同一句连发了好几次" if repeat_over else "这会儿发得有点密"
        yield event.plain_result(
            "%s %s，先缓缓 —— 有事说清一句就行，刷屏会把别人的问题顶上去。" % (name or "这位同学", why)
        )
