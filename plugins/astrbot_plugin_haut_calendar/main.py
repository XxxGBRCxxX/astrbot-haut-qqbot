"""课表（河工大）：WakeUp / 教务系统导入 + 指令增删 + 极简查询。

只做三件事，故意不做第四件：
  1. **导入**：教务系统复制出来的课表、手写一行一门；
  2. **增删**：`/课表添加`、`/课表删除 <编号>`、`/课表清空`；
  3. **查询**：只回答「现在上什么」与「下一节是什么」，不铺整张大表。

不做：代登录教务系统、代抢课、抓别人课表。
「教务系统导入」指的是**你自己复制粘贴**出来的课表内容 —— 机器人不接触学号密码。

节次时间默认按常见作息，`SECTIONS` 改一行即可。
"""

import json
import re
from datetime import datetime
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter

try:
    from astrbot.api.event import GreedyStr  # type: ignore
except Exception:
    try:
        from astrbot.core.star.filter.command import GreedyStr  # type: ignore
    except Exception:
        GreedyStr = str
from astrbot.api.star import Context, Star, register

DATA = Path(__file__).parent / "timetable.json"

WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

# 河南工业大学本科作息（11 节 · 与教务助手同一张表）
SECTIONS = {
    1: ("08:30", "09:15"), 2: ("09:20", "10:05"),
    3: ("10:25", "11:10"), 4: ("11:15", "12:00"),
    5: ("14:30", "15:15"), 6: ("15:20", "16:05"),
    7: ("16:25", "17:10"), 8: ("17:15", "18:00"),
    9: ("19:30", "20:15"), 10: ("20:20", "21:05"),
    11: ("21:20", "22:05"),
}

# 一行一门：周1 1-2 高等数学 A101
LINE_RE = re.compile(
    r"^周\s*([一二三四五六日天1-7])\s*[，,]?\s*第?\s*(\d{1,2})\s*[-~到至]\s*(\d{1,2})\s*节?[\s，,]+(.+)$"
)
# WakeUp 分享文本：课程名@教室@老师（周一 第1-2节） 或 课程名@教室
WAKEUP_LINE_RE = re.compile(
    r"^(?P<name>[^@\n]+?)(?:@(?P<room>[^@\n]*))?(?:@(?P<teacher>[^@\n]*))?"
    r"\s*(?:[（(]\s*(?P<day>周[一二三四五六日天]|星期[一二三四五六日天]|\d)"
    r"\s*[，,]?\s*第?\s*(?P<s>\d{1,2})\s*[-~到至]\s*(?P<e>\d{1,2})\s*节?\s*[)）])?\s*$"
)


def _load() -> dict:
    if DATA.exists():
        try:
            return json.loads(DATA.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def _save(data: dict) -> None:
    DATA.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _day_index(raw: str):
    raw = (raw or "").strip()
    table = {
        "一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6,
        "1": 0, "2": 1, "3": 2, "4": 3, "5": 4, "6": 5, "7": 6,
    }
    for ch in raw:
        if ch in table:
            return table[ch]
    return None


def _span(start: int, end: int) -> str:
    s = SECTIONS.get(start, ("?", "?"))[0]
    e = SECTIONS.get(end, ("?", "?"))[1]
    return "%s-%s" % (s, e)


def parse_lines(text: str):
    """解析多行课表 → (课程列表, 认不出来的行)。"""
    courses, bad = [], []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        line = re.sub(r"星期([一二三四五六日天])", r"周\1", line)
        line = line.replace("，", ",").replace("　", " ")

        m = LINE_RE.match(line)
        if m:
            day = _day_index(m.group(1))
            name_part = m.group(4).strip()
            room = ""
            tokens = name_part.split()
            if len(tokens) >= 2 and re.fullmatch(r"[A-Za-z]?\d{1,4}(?:[-#]\d+)?", tokens[-1]):
                room = tokens[-1]
                name_part = " ".join(tokens[:-1])
            if day is not None and name_part:
                courses.append({"day": day, "start": int(m.group(2)), "end": int(m.group(3)),
                                "name": name_part, "room": room, "weeks": ""})
                continue

        m2 = WAKEUP_LINE_RE.match(line)
        if m2 and m2.group("day"):
            day = _day_index(m2.group("day"))
            if day is not None:
                courses.append({"day": day, "start": int(m2.group("s")), "end": int(m2.group("e")),
                                "name": m2.group("name").strip(),
                                "room": (m2.group("room") or "").strip(), "weeks": ""})
                continue

        bad.append(line)
    return courses, bad


def parse_wakeup_json(text: str):
    """JSON 格式的课表（字段名各版本不同，按常见的几种认）。"""
    try:
        data = json.loads(text)
    except Exception:
        return []
    arr = data if isinstance(data, list) else (
        data.get("courses") or data.get("data") or data.get("timetable") or []
    )
    if not isinstance(arr, list):
        return []

    out = []
    for item in arr:
        if not isinstance(item, dict):
            continue
        name = item.get("name") or item.get("courseName") or item.get("course") or ""
        room = item.get("room") or item.get("place") or item.get("classroom") or ""
        day_raw = item.get("day") or item.get("weekday") or item.get("dayOfWeek")
        start = item.get("start") or item.get("startSection") or item.get("node")
        end = item.get("end") or item.get("endSection") or item.get("nodeEnd")
        if not name or day_raw is None or start is None:
            continue
        day = _day_index(str(day_raw))
        if day is None:
            continue
        try:
            s, e = int(start), int(end or start)
        except Exception:
            continue
        out.append({"day": day, "start": s, "end": e, "name": str(name).strip(),
                    "room": str(room).strip(), "weeks": ""})
    return out


def _courses(data: dict, uid: str):
    return list((data.get(str(uid)) or {}).get("courses") or [])


def _now_minutes() -> int:
    n = datetime.now()
    return n.hour * 60 + n.minute


def _section_minutes(i: int, which: int = 0) -> int:
    t = SECTIONS.get(i, ("00:00", "00:00"))[which]
    h, m = map(int, t.split(":"))
    return h * 60 + m


def current_course(courses):
    idx = datetime.now().weekday()
    now = _now_minutes()
    for c in courses:
        if c["day"] != idx:
            continue
        if _section_minutes(c["start"]) <= now <= _section_minutes(c["end"], 1):
            return c
    return None


def next_course(courses):
    """(课程, 还有几分钟)；跨天时分钟数返回 -1。"""
    idx = datetime.now().weekday()
    now = _now_minutes()
    today = sorted([c for c in courses if c["day"] == idx], key=lambda c: c["start"])
    for c in today:
        start = _section_minutes(c["start"])
        if now < start:
            return c, start - now
    for offset in range(1, 8):
        d = (idx + offset) % 7
        later = sorted([c for c in courses if c["day"] == d], key=lambda c: c["start"])
        if later:
            return later[0], -1
    return None


def describe_now(courses) -> str:
    """只答「现在」与「下一节」。"""
    if not courses:
        return "还没有课表。发 `/课表导入` 把课表贴进来（WakeUp 分享文本、教务系统复制的都行）。"

    lines = []
    cur = current_course(courses)
    if cur:
        left = _section_minutes(cur["end"], 1) - _now_minutes()
        span = ("%d" % cur["start"]) if cur["start"] == cur["end"] else ("%d-%d" % (cur["start"], cur["end"]))
        lines.append("现在在上：%s（%s 节，%s）%s" % (
            cur["name"], span, _span(cur["start"], cur["end"]),
            "　@ " + cur["room"] if cur["room"] else ""))
        lines.append("还有 %d 分钟下课。" % max(0, left))
    else:
        lines.append("现在没课。")

    nxt = next_course(courses)
    if nxt:
        c, mins = nxt
        if mins >= 0:
            lines.append("下一节：%s（%s 开始，%d 分钟后）%s" % (
                c["name"], _span(c["start"], c["end"]).split("-")[0], mins,
                "　@ " + c["room"] if c["room"] else ""))
        else:
            lines.append("下一节：%s %d-%d 节 %s%s" % (
                WEEKDAYS[c["day"]], c["start"], c["end"], c["name"],
                "　@ " + c["room"] if c["room"] else ""))
    else:
        lines.append("课表里没有后续课程了。")
    return "\n".join(lines)


@register("astrbot_plugin_haut_calendar", "HAUT Vibe Coding Group.", "课表（WakeUp/教务系统导入）", "2.1.0")
class HautCalendarPlugin(Star):
    def __init__(self, context: Context, config=None, *args, **kwargs):
        super().__init__(context)
        self.data = _load()
        logger.info("[haut_calendar] 已加载 %d 人的课表" % len(self.data))

    @filter.command("课表导入")
    async def import_table(self, event: AstrMessageEvent, text: GreedyStr = ""):
        uid = str(event.get_sender_id()) if hasattr(event, "get_sender_id") else "unknown"
        body = (text or "").strip()
        if not body and getattr(event, "message_str", None):
            body = re.sub(r"^\s*/?课表导入\s*", "", event.message_str).strip()
        if not body:
            yield event.plain_result(
                "把课表贴进来就行，三种都认：\n"
                "① 教务系统课表页复制出来的行\n"
                "② 教务系统复制出来的：周1 1-2 高等数学 A101\n"
                "③ 手写：周1 1-2 高等数学 A101\n\n"
                "例子：\n/课表导入\n周1 1-2 高等数学 A101\n周3 3-4 大学物理 B203"
            )
            return

        if body.lstrip().startswith(("{", "[")):
            courses, bad, source = parse_wakeup_json(body), [], "WakeUp JSON"
        else:
            courses, bad = parse_lines(body)
            source = "文本/教务系统"

        if not courses:
            yield event.plain_result("一行都没认出来。看一下 /课表导入 的例子，或者把原始内容发我帮你调格式。")
            return

        self.data[uid] = {"courses": courses, "updated": datetime.now().isoformat(timespec="seconds"),
                          "source": source}
        _save(self.data)
        msg = "已导入 %d 门课（来源：%s）。" % (len(courses), source)
        if bad:
            msg += "\n有 %d 行没认出来：%s" % (len(bad), "；".join(bad[:3]))
        msg += "\n发 /课表 看现在上什么。"
        yield event.plain_result(msg)

    @filter.command("课表添加")
    async def add_course(self, event: AstrMessageEvent, text: GreedyStr = ""):
        uid = str(event.get_sender_id()) if hasattr(event, "get_sender_id") else "unknown"
        body = (text or "").strip() or re.sub(r"^\s*/?课表添加\s*", "",
                                              getattr(event, "message_str", "") or "").strip()
        courses, bad = parse_lines(body)
        if not courses:
            yield event.plain_result("格式：/课表添加 周2 3-4 线性代数 B102（地点可省）")
            return
        mine = _courses(self.data, uid)
        mine.extend(courses)
        self.data[uid] = {"courses": mine, "updated": datetime.now().isoformat(timespec="seconds"),
                          "source": (self.data.get(uid) or {}).get("source", "手动")}
        _save(self.data)
        yield event.plain_result("已加 %d 门，现在共 %d 门。%s" % (
            len(courses), len(mine), ("没认出来：" + "；".join(bad[:2])) if bad else ""))

    @filter.command("课表删除")
    async def remove_course(self, event: AstrMessageEvent, index: str = ""):
        uid = str(event.get_sender_id()) if hasattr(event, "get_sender_id") else "unknown"
        mine = _courses(self.data, uid)
        if not mine:
            yield event.plain_result("还没有课表。")
            return
        try:
            i = int((index or "").strip())
        except ValueError:
            lines = ["/课表删除 <编号>，编号来自下面这张列表："]
            for n, c in enumerate(mine, 1):
                lines.append("  %d. %s %d-%d %s" % (n, WEEKDAYS[c["day"]], c["start"], c["end"], c["name"]))
            yield event.plain_result("\n".join(lines))
            return
        if not (1 <= i <= len(mine)):
            yield event.plain_result("编号超范围了（1-%d）。" % len(mine))
            return
        gone = mine.pop(i - 1)
        self.data[uid]["courses"] = mine
        self.data[uid]["updated"] = datetime.now().isoformat(timespec="seconds")
        _save(self.data)
        yield event.plain_result("已删除：%s %s。现在共 %d 门。" % (
            WEEKDAYS[gone["day"]], gone["name"], len(mine)))

    @filter.command("课表清空")
    async def clear_course(self, event: AstrMessageEvent):
        uid = str(event.get_sender_id()) if hasattr(event, "get_sender_id") else "unknown"
        if uid in self.data:
            self.data.pop(uid)
            _save(self.data)
            yield event.plain_result("已清空你的课表（只清你自己的）。")
        else:
            yield event.plain_result("你还没有导入过课表。")

    @filter.command("课表")
    async def now(self, event: AstrMessageEvent):
        uid = str(event.get_sender_id()) if hasattr(event, "get_sender_id") else "unknown"
        yield event.plain_result(describe_now(_courses(self.data, uid)))

    @filter.command("下节课")
    async def next_one(self, event: AstrMessageEvent):
        uid = str(event.get_sender_id()) if hasattr(event, "get_sender_id") else "unknown"
        courses = _courses(self.data, uid)
        nxt = next_course(courses)
        if not nxt:
            yield event.plain_result("课表里没有后续课程。" if courses else "还没有课表，先 /课表导入。")
            return
        c, mins = nxt
        if mins >= 0:
            yield event.plain_result("下一节：%s（%s 开始，%d 分钟后）%s" % (
                c["name"], _span(c["start"], c["end"]).split("-")[0], mins,
                "　@ " + c["room"] if c["room"] else ""))
        else:
            yield event.plain_result("下一节：%s %d-%d 节 %s" % (
                WEEKDAYS[c["day"]], c["start"], c["end"], c["name"]))
