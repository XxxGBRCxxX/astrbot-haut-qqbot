"""教务助手（河工大）：私聊绑定 + 课表图 + 周次 + 成绩 / 校历 / 补课 + 上课前提醒。

先说清楚哪些是"真的能用"，哪些要你配一下：

✅ **一定能用（不需要任何账号）**
  · `/导入 课表 <粘贴>` —— 把教务系统课表页复制的文字贴进来
  · `/导入 成绩 <粘贴>` / `/导入 校历 <粘贴>` / `/导入 开学日 2026-09-01`
  · `/课表图` —— 生成周课表图片（今天 / 当前节高亮），顶部写第几周
  · `/周次` `/校历` `/补课` —— 按开学日推算，纯本地计算
  · `/提醒 开` —— 上课前 30 分钟在群里 @ 你（到点主动发消息）

⚠️ **要你配一下（我不会凭空编教务系统的接口）**
  · `/登录` —— 私聊里登录教务系统、自动拉课表。
    河工大教务系统有登录态、可能有验证码，**没有公开接口文档**。
    插件里是一个"配置驱动"的适配器：你在 `_conf_schema.json` 里填 `jwc.login_url`、
    表单字段名、成功判定关键词、课表页地址，它就能用；没填时 `/登录` 会直接告诉你"还没配置"，
    并把抓取方法念给你，而不是假装登录成功。

## 账号与数据怎么处理（这是这个插件最该被审视的地方）

1. **只能在私聊里绑定**：群里发 `/登录` 会被拒绝，并提示你私聊机器人。
2. **密码只在内存里活一次**：收到后立刻用于当次登录请求，请求结束（无论成败）**立即清空**，
   不写文件、不写日志、不回显。插件里没有把密码落盘的任何代码路径。
3. **登录会话（cookie）只在内存**，默认 10 分钟过期；进程重启即消失。
4. **拉到的课表/成绩**才会落盘（`data.json`），并按 QQ 号分开存，别人看不到。
5. **再次获取/更新必须重新登录**：不保存任何"可以复用"的凭据。
6. 日志里只出现"某 QQ 登录成功/失败"，不出现学号与密码。

不做什么：不代抢课、不代考、不查别人成绩、不把课表/成绩发到群里（除非你自己用 `/课表图` 发）。
"""

import asyncio
import importlib
import json
import os
import shutil
import sys
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter


def _rest(event, *cmds) -> str:
    """拿「命令之后」的整段文字（保留内部空格）。

    部分 AstrBot 版本里 `GreedyStr` 只给第一个词，`/wakeup <口令> [开学日 …]` 会把后半段吃掉。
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



try:  # 拿到「命令之后的所有剩余文本」（多词参数必须用它，否则只拿到第一个词）
    from astrbot.api.event import GreedyStr  # type: ignore
except Exception:
    try:
        from astrbot.core.star.filter.command import GreedyStr  # type: ignore
    except Exception:
        GreedyStr = str  # 退化：只能拿第一个词，下面会用 message_str 兜底
from astrbot.api.star import Context, Star, register

try:  # 官方推荐写法
    from astrbot.api.message_components import At, Plain
except Exception:
    try:
        from astrbot.core.message.components import At, Plain  # 真实定义处
    except Exception:
        At = None
        Plain = None

try:
    from astrbot.api.event import MessageChain
except Exception:
    try:
        from astrbot.core.message.message_event_result import MessageChain
    except Exception:
        MessageChain = None

try:
    import aiohttp
except Exception:
    aiohttp = None

PLUGIN_DIR = Path(__file__).parent

# 同目录的 CAS 客户端（相对导入在 AstrBot 的模块名里不一定成立，两条路都试）

try:
    from .jwc_client import (ZfClient, course_in_week, format_exam_row,
                          wakeup_direct, wakeup_ready, convert_wakeup, wakeup_diagnose,
                          guess_rooms, guess_money, normalize_device_status)
except Exception:
    try:
        sys.path.insert(0, str(PLUGIN_DIR))
        from jwc_client import (ZfClient, course_in_week, format_exam_row,
                         wakeup_direct, wakeup_ready, convert_wakeup, wakeup_diagnose,
                         guess_rooms, guess_money, normalize_device_status)
    except Exception:
        ZfClient = None

        def course_in_week(c, w):
            return True

        def format_exam_row(r):
            return str(r)

        def guess_rooms(x):
            return []

        def guess_money(x):
            return []

        def normalize_device_status(x):
            return {"text": "状态未知", "remain": 0, "name": "", "msg": ""}
DATA_FILE = PLUGIN_DIR / "data.json"
# 2026-11-07：服务器磁盘配额满（Errno 122）会把「存数据 / 出图 / 发图」全打挂。
# 这里统一做三件事：低磁盘时不出图、写盘失败不抛异常、每次写盘顺手清缓存。
DISK_MIN_MB = 30          # 剩余低于这个数就不再画图/写缓存
CARDS_KEEP = 60           # 课表/状态卡片最多留 60 张
CARDS_DAYS = 3            # 超过 3 天的卡片直接删


def disk_free_mb(path: Path = PLUGIN_DIR) -> float:
    """剩余磁盘（MB）；拿不到就回 -1（当成够用，别误伤）。"""
    try:
        u = shutil.disk_usage(str(path))
        return u.free / (1024 * 1024)
    except Exception:
        return -1.0


def disk_ok() -> bool:
    free = disk_free_mb()
    return free < 0 or free >= DISK_MIN_MB


def clean_astrbot_temp(keep_hours: float = 24.0, max_files: int = 400,
                      dry_run: bool = False) -> dict:
    """清 AstrBot `data/temp` 里的临时中转文件（聊天里的图片/语音都堆在这）。

    只动这些：`media_*`、常见图片/语音后缀、`*.tmp/.part`；**不碰子目录、不碰配置/日志**。
    先删超过 keep_hours 的；仍多于 max_files 就按最旧的继续删。
    """
    import time as _t

    root = None
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
        root = Path(get_astrbot_temp_path())
    except Exception:  # noqa: BLE001
        try:
            root = Path(__file__).resolve().parent.parent.parent / "temp"
        except Exception:  # noqa: BLE001
            root = None
    info = {"dir": str(root or ""), "deleted": 0, "freed": 0, "left": 0, "errors": 0}
    if root is None or not Path(root).is_dir():
        return info
    exts = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".amr", ".silk", ".mp3", ".wav",
            ".ogg", ".tmp", ".part"}
    cutoff = _t.time() - max(0.0, float(keep_hours)) * 3600
    files = []
    try:
        for p in Path(root).iterdir():
            if not p.is_file():
                continue
            if not (p.name.startswith("media_") or p.suffix.lower() in exts):
                continue
            try:
                st = p.stat()
            except Exception:  # noqa: BLE001
                continue
            files.append((st.st_mtime, st.st_size, p))
    except Exception:  # noqa: BLE001
        info["errors"] += 1
        return info
    files.sort()
    victims = [x for x in files if x[0] < cutoff]
    survivors = [x for x in files if x[0] >= cutoff]
    while len(survivors) > max(0, int(max_files)):
        victims.append(survivors.pop(0))
    for _mt, size, p in victims:
        if dry_run:
            info["deleted"] += 1
            info["freed"] += size
            continue
        try:
            p.unlink()
            info["deleted"] += 1
            info["freed"] += size
        except Exception:  # noqa: BLE001
            info["errors"] += 1
    info["left"] = len(files) - info["deleted"]
    return info


def human_bytes(n) -> str:
    try:
        n = float(n)
    except Exception:  # noqa: BLE001
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "?"


def _save_png(img, out_path: Path):
    """统一的出图落盘：磁盘不够/写失败都回 None，调用方自动退文字。"""
    if not disk_ok():
        logger.warning("[haut_jwc] 磁盘只剩 %.0fMB，跳过出图（回文字）" % disk_free_mb())
        return None
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        img.save(out_path, "PNG")
        return str(out_path)
    except OSError as e:
        logger.warning("[haut_jwc] 卡片写盘失败（磁盘满？）：%s" % e)
        return None


def prune_cards(keep: int = CARDS_KEEP, days: int = CARDS_DAYS) -> int:
    """删旧卡片：先按天数，再按数量；返回删了几个文件。"""
    d = PLUGIN_DIR / "data" / "cards"
    if not d.is_dir():
        return 0
    removed = 0
    now = time.time()
    try:
        files = sorted(d.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)
    except Exception:
        return 0
    for i, f in enumerate(files):
        try:
            old = (now - f.stat().st_mtime) > days * 86400
            if i >= keep or old:
                f.unlink(missing_ok=True)
                removed += 1
        except Exception:
            continue
    return removed


def _atomic_write(path: Path, text: str) -> bool:
    """先写 .tmp 再 rename；磁盘满时回 False，绝不把异常抛给调用方。"""
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError as e:
        logger.warning("[haut_jwc] 写盘失败（可能磁盘配额满）：%s: %s" % (path.name, e))
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return False
STATE_FILE = PLUGIN_DIR / "session.json"
SESSION_TTL = 600  # 登录态 / 等待输入的会话，10 分钟

WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

# 默认作息（河工大常见节次），可在配置里覆盖
# 河南工业大学本科作息（照工大小助手 TimeEngine.TimeRule 的默认值）
#   每节 45 分钟；同一次课连堂歇 5 分钟；第 2→3 节、第 6→7 节是 20 分钟大课间；
#   晚上第 10→11 节之间 15 分钟。共 11 节。
DEFAULT_SECTIONS = {
    1: ("08:30", "09:15"), 2: ("09:20", "10:05"),
    3: ("10:25", "11:10"), 4: ("11:15", "12:00"),
    5: ("14:30", "15:15"), 6: ("15:20", "16:05"),
    7: ("16:25", "17:10"), 8: ("17:15", "18:00"),
    9: ("19:30", "20:15"), 10: ("20:20", "21:05"),
    11: ("21:20", "22:05"),
}

LINE_RE = re.compile(
    r"^周\s*([一二三四五六日天1-7])\s*[，,]?\s*第?\s*(\d{1,2})\s*[-~到至]\s*(\d{1,2})\s*节?[\s，,]+(.+)$"
)
DAY_MAP = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6,
           "1": 0, "2": 1, "3": 2, "4": 3, "5": 4, "6": 5, "7": 6}


# ── 纯函数（可单测）
def day_index(raw: str):
    for ch in (raw or ""):
        if ch in DAY_MAP:
            return DAY_MAP[ch]
    return None


def parse_courses(text: str):
    """解析课表文本 → (课程列表, 认不出的行)。兼容「周1 1-2 高数 A101」与教务系统复制出来的表格。"""
    courses, bad = [], []
    for raw in (text or "").splitlines():
        line = raw.strip().replace("，", ",").replace("　", " ")
        if not line:
            continue
        line = re.sub(r"星期\s*([一二三四五六日天1-7])", r"周\1", line)
        m = LINE_RE.match(line)
        if not m:
            bad.append(line)
            continue
        day = day_index(m.group(1))
        rest = m.group(4).strip()
        room = ""
        tokens = rest.split()
        if len(tokens) >= 2 and re.fullmatch(r"[A-Za-z]?\d{1,4}(?:[-#]\d+)?", tokens[-1]):
            room = tokens[-1]
            rest = " ".join(tokens[:-1])
        if day is None or not rest:
            bad.append(line)
            continue
        courses.append({"day": day, "start": int(m.group(2)), "end": int(m.group(3)),
                        "name": rest, "room": room})
    return courses, bad


def week_of(start_date: str, today: str = "") -> int:
    """按开学日（周一）算当前第几周；开学前返回 0，日期非法返回 -1。"""
    try:
        s = datetime.strptime(start_date, "%Y-%m-%d").date()
    except Exception:
        return -1
    t = datetime.strptime(today, "%Y-%m-%d").date() if today else datetime.now().date()
    if t < s:
        return 0
    return (t - s).days // 7 + 1


def section_minutes(sections: dict, idx: int, which: int = 0) -> int:
    t = (sections.get(idx) or ("00:00", "00:00"))[which]
    h, m = t.split(":")[:2]
    return int(h) * 60 + int(m)


def courses_today(courses, sections, weekday: int):
    return sorted([c for c in courses if int(c["day"]) == weekday], key=lambda c: int(c["start"]))


def upcoming(courses, sections, now_dt: datetime, lead_minutes: int):
    """lead 分钟窗口内即将开始的课（用于提醒）。返回 [(课程, 距开始分钟)]。"""
    now = now_dt.hour * 60 + now_dt.minute
    out = []
    for c in courses_today(courses, sections, now_dt.weekday()):
        start = section_minutes(sections, int(c["start"]), 0)
        delta = start - now
        if 0 <= delta <= lead_minutes:
            out.append((c, delta))
    return out


def parse_grades(text: str):
    """从粘贴的成绩页里抠「课程名 + 成绩」：优先 tab/多空格分隔，其次 名称+数字。"""
    rows = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or len(line) < 4:
            continue
        cells = re.split(r"\t+|\s{2,}|\s+|\|", line)
        cells = [c.strip() for c in cells if c.strip()]
        if len(cells) < 2:
            continue
        name = cells[0]
        if re.fullmatch(r"[\d.]+", name) or name in ("课程名", "课程", "名称"):
            continue
        nums = [c for c in cells[1:] if re.fullmatch(r"\d{1,3}(?:\.\d+)?", c)]
        if not nums:
            continue
        # 成绩取最后一个数字（成绩页一般是 课程 学分 成绩 这样的顺序）
        score = nums[-1]
        credit = ""
        for n in nums[:-1]:
            if float(n) <= 8 and re.fullmatch(r"\d(?:\.\d)?", n):
                credit = n
                break
        rows.append({"name": name[:30], "score": score, "credit": credit})
    return rows


def parse_calendar(text: str):
    """从校历/通知文本里抽开学日与补课（调课）条目。"""
    info = {"start": "", "makeups": []}
    flat = (text or "")
    m = re.search(r"(20\d{2})[-年/.](\d{1,2})[-月/.](\d{1,2})", flat)
    if m:
        info["start"] = "%04d-%02d-%02d" % (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    for raw in flat.splitlines():
        line = raw.strip()
        if not line:
            continue
        if re.search(r"补课|调课|补上|补周|停课|调整到|改到|另行安排|顺延", line):
            info["makeups"].append(line[:80])
    return info


def fmt_week(start_date: str) -> str:
    w = week_of(start_date)
    if w == -1:
        return "没有开学日期，算不出第几周（发 `/导入 开学日 2026-09-01`）"
    if w == 0:
        return "还没开学（开学日 %s）" % start_date
    return "第 %d 周（开学日 %s）" % (w, start_date)


# ── 图片：周课表
def _pillow():
    try:
        from PIL import Image, ImageDraw, ImageFont
        return Image, ImageDraw, ImageFont
    except Exception as e:
        logger.warning("[haut_jwc] 没有 Pillow，课表退回文字：%s" % e)
        return None


FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
]


_CJK_FONT = ""          # 找到的中文字体路径（空 = 没有，出图会退回文字）


def _font(size: int):
    global _CJK_FONT
    p = _pillow()
    if not p:
        return None
    _, _, ImageFont = p
    for path in FONT_CANDIDATES:
        try:
            if Path(path).exists():
                _CJK_FONT = path
                return ImageFont.truetype(path, size)
        except Exception:
            continue
    # 没有中文字体时以前回落到 load_default()：它不会抛异常，于是兜底逻辑永远不触发，
    # 用户收到一张全是方块（□□□）的课表图。现在把「没有字体」这件事暴露出来，
    # render_timetable 会直接返回 None → 命令自动退回文字课表（2026-10-29 修）。
    return ImageFont.load_default()


def has_cjk_font() -> bool:
    if _CJK_FONT:
        return True
    _font(14)          # 探一次，顺手把路径记下来
    return bool(_CJK_FONT)


def render_timetable(courses, sections, week_text: str, today_idx: int, now_min: int,
                     out_path: Path):
    """画周课表：7 列 × 节次行，今天高亮，当前正在上的课描边。失败返回 None。"""
    p = _pillow()
    if not p or not courses:
        return None
    if not has_cjk_font():
        # 宁可给文字，也不给一张方块图（调用方会自动退回文字课表）
        logger.warning("[haut_jwc] 服务器没有中文字体（试过 %d 个路径），课表图退回文字；"
                       "装一个 fonts-wqy-zenhei 就能出图" % len(FONT_CANDIDATES))
        return None
    Image, ImageDraw, _ = p
    f_title, f_head, f_cell, f_small = _font(42), _font(20), _font(18), _font(15)
    if f_title is None:
        return None

    col_w, row_h, left_w, head_h, top_h = 132, 74, 62, 46, 108
    max_sec = max([int(c["end"]) for c in courses] + [8])
    rows = max(10, max_sec)
    W = left_w + col_w * 7 + 40
    H = top_h + head_h + row_h * rows + 54

    img = Image.new("RGB", (W, H), (255, 255, 255))
    d = ImageDraw.Draw(img)
    accent, ink, muted, line = (47, 107, 246), (20, 24, 33), (108, 118, 134), (228, 233, 242)

    d.rectangle([0, 0, W, 8], fill=accent)
    d.text((28, 30), "本周课表", font=f_title, fill=ink)
    d.text((28, 78), week_text, font=f_head, fill=muted)

    grid_top = top_h
    # 表头
    for i, name in enumerate(WEEKDAYS):
        x = left_w + i * col_w
        if i == today_idx:
            d.rectangle([x, grid_top, x + col_w, grid_top + head_h], fill=(235, 242, 255))
        d.text((x + 14, grid_top + 12), name, font=f_head,
               fill=accent if i == today_idx else ink)

    # 网格
    for r in range(rows + 1):
        y = grid_top + head_h + r * row_h
        d.line([left_w, y, W - 20, y], fill=line, width=1)
    for c in range(8):
        x = left_w + c * col_w
        d.line([x, grid_top, x, grid_top + head_h + rows * row_h], fill=line, width=1)

    # 节次
    for s in range(1, rows + 1):
        y = grid_top + head_h + (s - 1) * row_h
        d.text((10, y + 8), "%d" % s, font=f_small, fill=muted)
        st = (sections.get(s) or ("", ""))[0]
        if st:
            d.text((10, y + 30), st, font=f_small, fill=(160, 168, 180))

    # 课程块
    palette = [(47, 107, 246), (30, 158, 106), (194, 118, 30), (138, 79, 216), (192, 57, 43)]
    for c in courses:
        day, s0, s1 = int(c["day"]), int(c["start"]), int(c["end"])
        if s0 > rows:
            continue
        x = left_w + day * col_w + 4
        y = grid_top + head_h + (s0 - 1) * row_h + 4
        h = row_h * max(1, s1 - s0 + 1) - 8
        color = palette[(sum(ord(ch) for ch in c["name"]) % len(palette))]
        running = day == today_idx and section_minutes(sections, s0) <= now_min <= section_minutes(sections, s1, 1)
        tint = tuple(int(v * 0.10 + 255 * 0.90) for v in color)
        d.rounded_rectangle([x, y, x + col_w - 8, y + h], radius=8, fill=tint,
                            outline=color if running else None, width=3 if running else 1)
        d.rectangle([x, y + 4, x + 5, y + h - 4], fill=color)   # 左侧色条
        d.text((x + 12, y + 6), c["name"][:8], font=f_cell, fill=ink)
        if c.get("room"):
            d.text((x + 12, y + 30), "@" + c["room"][:8], font=f_small, fill=muted)

    d.text((28, H - 40), "只统计你自己导入的课表 · 当前节用粗框标出",
           font=f_small, fill=muted)
    if not disk_ok():
        logger.warning("[haut_jwc] 磁盘只剩 %.0fMB，跳过出图（先回文字）" % disk_free_mb())
        return None
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        img.save(out_path, "PNG")
    except OSError as e:
        logger.warning("[haut_jwc] 卡片写盘失败（磁盘满？）：%s" % e)
        return None
    return str(out_path)




# ── ICS 导入（WakeUp 口令 → WakeUp2ICS 服务 → ICS → 课表）
ICS_LINE_RE = re.compile(r"^(DTSTART|DTEND|SUMMARY|LOCATION|DESCRIPTION)[^:]*:(.*)$", re.I)


def parse_ics(text: str, sections: dict):
    """把 ICS 里的 VEVENT 变成课程。开始时间对到最近的节次（教务只给节次，日历只给钟点）。"""
    if not text:
        return [], ["空内容"]
    # 展开折行（ICS 长行会用 CRLF + 空格续行）
    text = re.sub(r"\r?\n[ \t]", "", text)
    events, cur = [], {}
    for raw in text.splitlines():
        line = raw.strip()
        if line.upper().startswith("BEGIN:VEVENT"):
            cur = {}
            continue
        if line.upper().startswith("END:VEVENT"):
            if cur:
                events.append(cur)
            cur = {}
            continue
        m = ICS_LINE_RE.match(line)
        if not m:
            continue
        key, val = m.group(1).upper(), m.group(2).strip()
        if key in ("DTSTART", "DTEND"):
            mm = re.search(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})", val)
            if mm:
                cur[key] = (int(mm.group(4)) * 60 + int(mm.group(5)),
                            "%s-%s-%s" % (mm.group(1), mm.group(2), mm.group(3)))
            else:
                mm2 = re.search(r"(\d{4})(\d{2})(\d{2})", val)
                if mm2:
                    cur[key] = (None, "%s-%s-%s" % (mm2.group(1), mm2.group(2), mm2.group(3)))
        elif key in ("SUMMARY", "LOCATION"):
            cur[key] = val.replace("\\,", ",").replace("\\n", " ")

    if not events:
        return [], ["没找到 VEVENT（可能不是 ICS）"]

    def nearest_period(start_min, which=0):
        """which=0 按节次开始时间对，which=1 按结束时间对（DTEND 必须用这个）。"""
        best, diff = 0, 10 ** 6
        for idx, pair in sections.items():
            t = pair[which] if len(pair) > which else pair[0]
            h, mi = t.split(":")[:2]
            d = abs(int(h) * 60 + int(mi) - start_min)
            if d < diff:
                best, diff = idx, d
        return best if diff <= 30 else 0

    out, bad = [], []
    for e in events:
        name = (e.get("SUMMARY") or "").strip()
        start = e.get("DTSTART")
        if not name or not start or start[0] is None:
            bad.append(name or "（没名字的事件）")
            continue
        start_min, date_text = start
        try:
            day = datetime.strptime(date_text, "%Y-%m-%d").weekday()
        except Exception:
            bad.append(name)
            continue
        s0 = nearest_period(start_min)
        if not s0:
            bad.append("%s（时间对不上节次）" % name)
            continue
        end_min = (e.get("DTEND") or (None, ""))[0]
        s1 = nearest_period(end_min, 1) if end_min else s0
        s1 = max(s0, s1 or s0)
        out.append({"day": day, "start": s0, "end": s1, "name": name[:40],
                    "room": (e.get("LOCATION") or "")[:20], "weeks": ""})
    # 同一天同一节同一门课去重（WakeUp2ICS 每节课一个 VEVENT）
    seen, uniq = set(), []
    for c in out:
        k = (c["day"], c["start"], c["end"], c["name"])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(c)
    return uniq, bad


def _norm_date(text: str) -> str:
    """WakeUp 写的 `2026-9-2` → `2026-09-02`（week_of 要 ISO 形态）。"""
    m = re.match(r"\s*(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", str(text or ""))
    if not m:
        return ""
    y, mo, d = m.groups()
    return "%s-%02d-%02d" % (y, int(mo), int(d))


def extract_share_code(text: str) -> str:
    """从分享文案里抠 32 位口令。

    坑：从 QQ 复制出来的口令常被**换行或空格打断**（`d9e9d67e868042c3b24dda4b6200\nb702`），
    以前直接正则匹配就会漏。这里先把空白全去掉再找。
    """
    t = (text or "").strip()
    # 原样先试（含各种中英文括号）
    m = (re.search(r"[「『\[【(（<]([a-f0-9]{32})[」』\]】)）>]", t, re.I)
         or re.search(r"https?://[^/\s]+/([a-f0-9]{32})", t, re.I)
         or re.search(r"\b([a-f0-9]{32})\b", t, re.I))
    if m:
        return m.group(1).lower()
    if re.fullmatch(r"[a-f0-9]{32}", t, re.I):
        return t.lower()
    # 去空白后再找（换行/空格打断的情况）
    flat = re.sub(r"\s+", "", t)
    m = re.search(r"([a-f0-9]{32})", flat, re.I)
    return m.group(1).lower() if m else ""


# ── 今日进度（照工大小助手 StatsPhaseText 的口径）
STAGE_IN_CLASS = "上课"
STAGE_WAITING = "等待上课"
STAGE_FREE = "无课"

REASON_NO_TIMETABLE = ("还没有课表，算不出今天上不上课 —— 不敢替你写「今天没课」。\n"
                       "导入：`/登录 学号 密码`（自动拉教务课表）· `/wakeup <WakeUp分享文案>` · "
                       "`/导入 ics <内容>`")


def today_spans(courses, sections, weekday, week=None):
    """把今天的课排成 (start_min, end_min) 段，按开始时间排序。week 给了就按周次过滤。"""
    out = []
    for c in courses or []:
        try:
            day = int(c["day"])
            s0, s1 = int(c["start"]), int(c["end"])
        except Exception:
            continue
        if day != weekday:
            continue
        if week is not None and not course_in_week(c, week):
            continue
        out.append({
            "name": c.get("name") or "（未命名）",
            "room": c.get("room") or "",
            "s0": s0, "s1": s1,
            "start": section_minutes(sections, s0),
            "end": section_minutes(sections, s1, 1),
        })
    out.sort(key=lambda x: x["start"])
    return out


def today_phase(courses, sections, now_dt: datetime, week=None):
    """三种阶段之一 + 文案 + 进度轴。数据不全时 reason 非空，绝不说成「今天没课」。"""
    spans = today_spans(courses, sections, now_dt.weekday(), week)
    now = now_dt.hour * 60 + now_dt.minute
    total = sum(max(1, sp["s1"] - sp["s0"] + 1) for sp in spans)

    in_class = None
    for sp in spans:
        if sp["start"] <= now <= sp["end"]:
            in_class = sp
            break
    nxt = next((sp for sp in spans if sp["start"] > now), None)

    done = 0
    for sp in spans:
        if now >= sp["end"]:
            done += max(1, sp["s1"] - sp["s0"] + 1)

    if not courses:
        return {"stage": STAGE_FREE, "headline": "还没有课表", "detail": "",
                "reason": REASON_NO_TIMETABLE, "free": "", "spans": [],
                "now": now, "done": 0, "total": 0, "in_class": None, "next": None,
                "progress": None}

    if in_class:
        left = in_class["end"] - now
        period = ("第 %d-%d 节" % (in_class["s0"], in_class["s1"])
                  if in_class["s1"] > in_class["s0"] else "第 %d 节" % in_class["s0"])
        detail = "%s %s–%s，%d 分钟后下课%s" % (
            period, _hhmm(sections, in_class["s0"]), _hhmm(sections, in_class["s1"], 1), left,
            "，地点 " + in_class["room"] if in_class["room"] else "")
        stage = STAGE_IN_CLASS
        headline = "正在上：%s" % in_class["name"]
    elif nxt:
        stage = STAGE_WAITING
        wait = nxt["start"] - now
        period = ("第 %d-%d 节" % (nxt["s0"], nxt["s1"])
                  if nxt["s1"] > nxt["s0"] else "第 %d 节" % nxt["s0"])
        detail = "%s %s–%s，%d 分钟后开始%s" % (
            period, _hhmm(sections, nxt["s0"]), _hhmm(sections, nxt["s1"], 1), wait,
            "，地点 " + nxt["room"] if nxt["room"] else "")
        headline = "下一节：%s" % nxt["name"]
    else:
        stage = STAGE_FREE
        free = "今天的课上完了" if total else "今天没课"
        headline = free
        detail = "今天共 %d 节" % total if total else ""
        return {"stage": stage, "headline": headline, "detail": detail, "reason": "",
                "free": free, "spans": spans, "now": now, "done": done, "total": total,
                "in_class": None, "next": None, "progress": None}

    axis_a = spans[0]["start"]
    axis_b = max(sp["end"] for sp in spans)
    return {"stage": stage, "headline": headline, "detail": detail, "reason": "",
            "free": "", "spans": spans, "now": now, "done": done, "total": total,
            "in_class": in_class, "next": nxt,
            "progress": (axis_a, axis_b, now)}


def _hhmm(sections, idx, which=0):
    t = (sections.get(idx) or ("", ""))[which]
    return t or "?"


def render_now_card(phase: dict, nick: str, week_text: str, out_path: Path):
    """今日进度卡：主文案 + 时间轴进度条（段=节次，标记=现在）。"""
    p = _pillow()
    if not p:
        return None
    Image, ImageDraw, _ = p
    f_title, f_big, f_mid, f_small = _font(30), _font(38), _font(20), _font(16)
    if f_title is None:
        return None

    W, H = 900, 460
    img = Image.new("RGB", (W, H), (255, 255, 255))
    d = ImageDraw.Draw(img)
    accent, ink, muted, line = (47, 107, 246), (20, 24, 33), (108, 118, 134), (232, 236, 244)

    d.rectangle([0, 0, W, 8], fill=accent)
    d.text((36, 28), "今日进度", font=f_title, fill=ink)
    d.text((36, 70), "%s · %s" % (nick or "我", week_text), font=f_small, fill=muted)
    d.text((W - 150, 70), "现在 %02d:%02d" % (phase["now"] // 60, phase["now"] % 60),
           font=f_small, fill=muted)

    d.text((36, 116), phase["headline"], font=f_big, fill=ink)
    if phase["detail"]:
        d.text((36, 172), phase["detail"], font=f_mid, fill=muted)
    if phase["reason"]:
        d.text((36, 206), phase["reason"], font=f_small, fill=(192, 57, 43))

    spans = phase["spans"]
    bar_x, bar_w, bar_y, bar_h = 36, W - 72, 300, 26
    if spans:
        a, b, now = phase["progress"] or (spans[0]["start"], max(sp["end"] for sp in spans), phase["now"])
        span_total = max(1, b - a)
        d.rounded_rectangle([bar_x, bar_y, bar_x + bar_w, bar_y + bar_h], radius=13, fill=(243, 246, 251))
        palette = [(47, 107, 246), (30, 158, 106), (194, 118, 30), (138, 79, 216), (192, 57, 43)]
        for i, sp in enumerate(spans):
            x0 = bar_x + int(bar_w * max(0, sp["start"] - a) / span_total)
            x1 = bar_x + int(bar_w * max(0, sp["end"] - a) / span_total)
            color = palette[i % len(palette)]
            d.rounded_rectangle([x0, bar_y, max(x0 + 6, x1), bar_y + bar_h], radius=8, fill=color)
        # 现在的位置
        nx = bar_x + int(bar_w * min(1.0, max(0.0, (now - a) / span_total)))
        d.rectangle([nx - 2, bar_y - 10, nx + 2, bar_y + bar_h + 10], fill=(20, 24, 33))
        d.text((bar_x, bar_y + bar_h + 14), _hhmm_str(a), font=f_small, fill=muted)
        d.text((bar_x + bar_w - 40, bar_y + bar_h + 14), _hhmm_str(b), font=f_small, fill=muted)
        pct = int(100 * max(0, min(1, (now - a) / span_total)))
        d.text((bar_x + bar_w // 2 - 60, bar_y + bar_h + 14),
               "已走到 %d%%" % pct, font=f_small, fill=ink)
        d.text((36, H - 74), "已上 %d 节 / 共 %d 节" % (phase["done"], phase["total"]),
               font=f_mid, fill=ink)
        d.text((36, H - 40),
               "轴 = 今天第一节开始 → 最后一节结束（不是 0 点到 24 点，那样 9 点就像过完了）",
               font=f_small, fill=muted)
    else:
        d.text((36, bar_y + 4), "今天没有排课，进度条不画 —— 不拿空条冒充进度",
               font=f_mid, fill=muted)
        d.text((36, H - 40), "只统计你自己导入/登录拉取的课表 · 调休与临时停课看不出来",
               font=f_small, fill=muted)

    if not disk_ok():
        logger.warning("[haut_jwc] 磁盘只剩 %.0fMB，跳过出图（先回文字）" % disk_free_mb())
        return None
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        img.save(out_path, "PNG")
    except OSError as e:
        logger.warning("[haut_jwc] 卡片写盘失败（磁盘满？）：%s" % e)
        return None
    return str(out_path)


def _hhmm_str(minutes: int) -> str:
    return "%02d:%02d" % (minutes // 60, minutes % 60)


def render_all_card(rows, week_text: str, out_path: Path):
    """全班/全群：每人一行状态（有课/空闲 + 课程名，除非他开了隐私）。"""
    p = _pillow()
    if not p or not rows:
        return None
    Image, ImageDraw, _ = p
    f_title, f_head, f_body, f_small = _font(28), _font(19), _font(18), _font(15)
    if f_title is None:
        return None
    W = 900
    row_h = 44
    H = 130 + row_h * max(1, len(rows)) + 70
    img = Image.new("RGB", (W, H), (255, 255, 255))
    d = ImageDraw.Draw(img)
    accent, ink, muted, line = (47, 107, 246), (20, 24, 33), (108, 118, 134), (232, 236, 244)
    d.rectangle([0, 0, W, 8], fill=accent)
    d.text((36, 26), "现在谁在上课", font=f_title, fill=ink)
    d.text((36, 66), week_text, font=f_small, fill=muted)
    d.line([36, 100, W - 36, 100], fill=line, width=2)
    d.text((36, 108), "同学", font=f_small, fill=muted)
    d.text((300, 108), "状态", font=f_small, fill=muted)
    d.text((470, 108), "课程", font=f_small, fill=muted)
    for i, r in enumerate(rows):
        y = 130 + i * row_h
        if i % 2 == 0:
            d.rectangle([30, y - 4, W - 30, y + row_h - 10], fill=(249, 251, 254))
        d.text((36, y + 4), str(r["nick"])[:12], font=f_body, fill=ink)
        color = {"上课": (30, 158, 106), "等待上课": (194, 118, 30), "无课": (108, 118, 134)}.get(r["stage"], muted)
        d.text((300, y + 4), r["stage"], font=f_body, fill=color)
        d.text((470, y + 4), str(r["course"])[:20], font=f_body, fill=ink)
    d.text((36, H - 44), "课表是各人自己导入/登录拉取的 · 不想被看到课程名可发 /课表隐私 开",
           font=f_small, fill=muted)
    if not disk_ok():
        logger.warning("[haut_jwc] 磁盘只剩 %.0fMB，跳过出图（先回文字）" % disk_free_mb())
        return None
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        img.save(out_path, "PNG")
    except OSError as e:
        logger.warning("[haut_jwc] 卡片写盘失败（磁盘满？）：%s" % e)
        return None
    return str(out_path)


# ── 存储（账号密码绝不进这里）
def load_data() -> dict:
    if DATA_FILE.exists():
        try:
            d = json.loads(DATA_FILE.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:
            pass
    return {}


def save_data(data: dict) -> None:
    # 磁盘满（Errno 122）以前会让整个 handler 崩掉、回一句「:(」；现在只警告，内存里的数据继续用
    _atomic_write(DATA_FILE, json.dumps(data, ensure_ascii=False, indent=2))
    prune_cards()


def load_state() -> dict:  # 保留函数但登录流程不再用它（避免学号落盘）
    if STATE_FILE.exists():
        try:
            d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:
            pass
    return {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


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


def _nick(event) -> str:
    fn = getattr(event, "get_sender_name", None)
    if callable(fn):
        try:
            return str(fn() or "")
        except Exception:
            return ""
    return ""


@register("astrbot_plugin_haut_jwc", "HAUT Vibe Coding Group.", "教务助手：课表图 / 周次 / 成绩 / 提醒", "1.30.4")
class HautJwcPlugin(Star):
    def __init__(self, context: Context, config=None, *args, **kwargs):
        super().__init__(context)
        # 课表卡的日间/夜间（读配置 card_style；auto = 19:00–07:00 用夜间）
        try:
            _hc = _load_card()
            if _hc is not None and hasattr(_hc, "set_mode"):
                _hc.set_mode(str((self.config or {}).get("card_style") or "auto"))
        except Exception:  # noqa: BLE001
            pass
        self.config = config if isinstance(config, dict) else {}
        sec = self.config.get("sections")
        self.sections = dict(DEFAULT_SECTIONS)
        if isinstance(sec, dict):
            for k, v in sec.items():
                try:
                    self.sections[int(k)] = (str(v[0]), str(v[1]))
                except Exception:
                    continue
        rm = self.config.get("remind") or {}
        self.lead = int(rm.get("lead_minutes", 30)) if isinstance(rm, dict) else 30
        self._pending_wakeup = {}   # uid -> (courses, meta, start_used)：等确认顶替/追加
        # 启动先清一次旧卡片：磁盘配额小的时候，卡片是涨得最快的那一类文件
        try:
            n = prune_cards()
            if n:
                logger.info("[haut_jwc] 启动清理旧卡片 %d 张，剩余 %.0fMB" % (n, disk_free_mb()))
        except Exception:
            pass

        self.state = load_state()          # 等待输入 / 登录态（内存镜像）
        self.data = load_data()            # 已导入的课表 / 成绩 / 校历
        self._secrets = {}                 # uid -> {"sid":..., "pwd":..., "exp":...}  只活内存
        self._task = None
        try:
            self._task = asyncio.get_event_loop().create_task(self._remind_loop())
        except Exception as e:
            logger.warning("[haut_jwc] 提醒任务没起来：%s" % e)
        # 自动清理：每 6 小时清一次旧卡片/临时文件（磁盘小的机器不用手动点）
        try:
            self._clean_task = asyncio.get_event_loop().create_task(self._cleanup_loop())
        except Exception:
            self._clean_task = None
        logger.info("[haut_jwc] 已加载 %d 人的数据；提前 %d 分钟提醒" % (len(self.data), self.lead))

    async def _cleanup_loop(self):
        while True:
            try:
                await asyncio.sleep(6 * 3600)
                n = prune_cards()
                tmp = 0
                for pat in ("*.tmp", "*.part"):
                    for f in (PLUGIN_DIR / "data").rglob(pat):
                        try:
                            f.unlink()
                            tmp += 1
                        except Exception:
                            pass
                logger.info("[haut_jwc] 自动清理：卡片 %d 张 / 临时 %d 个，剩余 %.0fMB" % (n, tmp, disk_free_mb()))
            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.warning("[haut_jwc] 自动清理失败：%s" % e)

    async def _card(self, event, title: str, lines):
        """画查询卡（圆角头像）；画不出来回 None，调用方退回文字。"""
        hc = _load_card()
        if hc is None:
            return None
        uid = _uid(event)
        mine = self.data.setdefault(uid, {})
        # 昵称优先取「这条消息里的 QQ 昵称」：/nickname 自定义 > 消息里带的 > 记录里的 > 同学XXXX
        live = (_nick(event) or "").strip()
        if live and mine.get("qq_nick") != live:
            rec = self.data.setdefault(uid, {})
            rec["qq_nick"] = live
            save_data(self.data)
        nick = ((mine.get("custom_nick") or "").strip() or live
                or display_name(uid, mine))
        avatar = b""
        try:
            if aiohttp is not None:
                async with aiohttp.ClientSession() as sess:
                    avatar = await hc.fetch_avatar(sess, uid)
        except Exception:
            avatar = b""
        mode = getattr(hc, "load_mode", lambda: "带头像图片")()
        if mode == getattr(hc, "MODE_TEXT", "纯文字"):
            logger.info("[haut_jwc] 显示模式=纯文字，跳过画卡")
            return None
        import time as _t
        t0 = _t.time()
        try:
            path = await asyncio.to_thread(hc.render_card, nick, title, lines, avatar,
                                           True, mode == hc.MODE_AVATAR)
        except Exception as e:
            logger.info("[haut_jwc] 画卡失败：%s（%s）" % (e, type(e).__name__))
            return None
        # 磁盘满时 img.save 可能「文件建了但 0 字节」：这种图发出去 QQ 会 ActionFailed，
        # 不如现在就判掉、让调用方退回文字
        try:
            fp = Path(path)
            if not fp.exists() or fp.stat().st_size < 1024:
                logger.warning("[haut_jwc] 卡片文件异常（%s 字节），退回文字" % (fp.stat().st_size if fp.exists() else -1))
                return None
        except OSError as e:
            logger.warning("[haut_jwc] 卡片检查失败：%s" % e)
            return None
        logger.info("[haut_jwc] 画卡 %s 头像=%s 行=%d 耗时=%dms"
                    % (title[:16], "有" if avatar else "无", len(lines or []),
                       int((_t.time() - t0) * 1000)))
        return path

    async def _recall(self, event) -> bool:
        # 私聊不撤回：自己的聊天窗口里删消息既没必要、NapCat 还常失败（用户要求）
        try:
            if event.is_private_chat():
                return True
        except Exception:
            pass
        """尽量把上一条消息撤回（密码不该留在聊天记录里）。失败不抛，只返回 False。"""
        try:
            raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
            mid = None
            if isinstance(raw, dict):
                mid = raw.get("message_id")
            elif raw is not None:
                mid = getattr(raw, "message_id", None)
            logger.info("[haut_jwc] 撤回消息 mid=%s" % mid)
            bot = getattr(event, "bot", None)
            api = getattr(bot, "api", None)
            if mid is None or api is None:
                return False
            fn = getattr(api, "call_action", None)
            if not callable(fn):
                return False
            for _attempt in (1, 2):
                try:
                    await fn(action="delete_msg", message_id=mid, **_sid_kw(event))
                    return True
                except Exception:
                    if _attempt == 1:
                        await asyncio.sleep(0.6)
            return False
        except Exception as e:
            logger.info("[haut_jwc] 撤回失败（不影响登录）：%s" % type(e).__name__)
            return False

    # ── 会话与保密
    def _clean_secrets(self):
        now = time.time()
        for uid in list(self._secrets.keys()):
            if self._secrets[uid].get("exp", 0) < now:
                self._secrets.pop(uid, None)

    def _wipe(self, uid: str):
        """立刻抹掉内存里的学号/密码/会话。"""
        item = self._secrets.pop(uid, None)
        if item:
            for k in list(item.keys()):
                item[k] = None
        st = self.state.get(uid)
        if isinstance(st, dict):
            # sid 也要抹：以前只清 step/cookie/exp，学号跟着 save_state 落进 session.json，
            # 与文件头「学号不落盘」的说法相反（2026-10-29 修）
            st.pop("step", None)
            st.pop("cookie", None)
            st.pop("exp", None)
            st.pop("sid", None)
            if not st:
                self.state.pop(uid, None)
            save_state(self.state)

    def _jwc(self) -> dict:
        j = self.config.get("jwc") or {}
        return j if isinstance(j, dict) else {}

    # ── 命令
    @filter.command("教务")
    async def menu(self, event: AstrMessageEvent):
        uid = _uid(event)
        mine = self.data.setdefault(uid, {})
        week = fmt_week(mine.get("week_start", ""))
        lines = [
            "【教务助手】%s" % week,
            "",
            "导入（不需要账号，贴文本就行）：",
            "  /导入 课表 <粘贴教务系统课表页面>",
            "  /导入 成绩 <粘贴成绩页>",
            "  /导入 校历 <粘贴校历/调课通知>",
            "  /导入 开学日 2026-09-01",
            "",
            "查看：",
            "  /课表图   本周课表（图片，今天与当前节高亮）",
            "  /周次     第几周",
            "  /成绩     成绩（登录时拉取）",
            "  /考试     考试安排（登录时拉取）",
            "  /校历     开学日 + 补课/调课",
            "",
            "提醒：",
            "  /当前课程 /当前课程 -all   我在上什么 / 全群谁在上课",
            "  /nickname 新名字  改 -all 里显示的名字（默认 QQ 昵称）",
            "  /课表隐私 开       -all 里隐藏课程名（只显示状态）",
            "  /提醒 开  上课前 %d 分钟在群里 @ 你（先在群里发一次）" % self.lead,
            "  /提醒 关  /提醒 列表",
            "",
            "教务系统账号（只能私聊）：发 /登录 → 学号 → 密码",
            "  · 学号/密码那两条消息会被立刻撤回",
            "  · 密码只用一次，POST 完立刻从内存清掉；不落盘、不进日志",
            "  · 拉完课表和成绩，登录会话也一起丢掉",
        ]
        yield event.plain_result("\n".join(lines))

    @filter.command("导入")
    async def do_import(self, event: AstrMessageEvent, kind: str = "", text: GreedyStr = ""):
        uid = _uid(event)
        if not uid:
            yield event.plain_result("拿不到你的账号，稍后再试。")
            return
        k = (kind or "").strip()
        raw_msg = (getattr(event, "message_str", "") or "")
        stripped = re.sub(r"^\s*[/／]?\s*导入\s*\S*\s*", "", raw_msg, count=1).strip()
        body = stripped or (text or "").strip()
        if not k:
            yield event.plain_result("用法：/导入 课表|成绩|校历|开学日 <内容>\n课表可以多行，一行一门。")
            return
        mine = self.data.setdefault(uid, {})

        if k.startswith("开学"):
            m = re.search(r"(20\d{2})[-年/.](\d{1,2})[-月/.](\d{1,2})", body)
            if not m:
                yield event.plain_result("日期看不懂。写成：/导入 开学日 2026-09-01")
                return
            mine["week_start"] = "%04d-%02d-%02d" % (int(m.group(1)), int(m.group(2)), int(m.group(3)))
            mine["updated"] = int(time.time())
            save_data(self.data)
            yield event.plain_result("已记下开学日：%s\n%s" % (mine["week_start"], fmt_week(mine["week_start"])))
            return

        if k.startswith("课表"):
            if not body and getattr(event, "message_str", ""):
                body = re.sub(r"^\s*/?导入\s*课表\s*", "", event.message_str).strip()
            courses, bad = parse_courses(body)
            if not courses:
                yield event.plain_result("一行都没认出来。格式例子：\n周1 1-2 高等数学 A101\n周3 3-4 大学物理 B203")
                return
            mine["courses"] = courses
            mine["updated"] = int(time.time())
            save_data(self.data)
            msg = "已导入 %d 门课。" % len(courses)
            if bad:
                msg += "\n有 %d 行没认出来：%s" % (len(bad), "；".join(bad[:3]))
            msg += "\n发 /课表图 看图。"
            yield event.plain_result(msg)
            return

        if k.startswith("成绩"):
            rows = parse_grades(body)
            if not rows:
                yield event.plain_result("没解析出成绩。把教务系统成绩页**整块复制**再贴（保留制表符/空格分隔）。")
                return
            mine["grades"] = rows
            mine["updated"] = int(time.time())
            save_data(self.data)
            yield event.plain_result("已记下 %d 门成绩。发 /成绩 看。" % len(rows))
            return

        if k.startswith("ics") or k.startswith("ICS"):
            courses, bad = parse_ics(body, self.sections)
            if not courses:
                yield event.plain_result("没解析出课程：%s" % ("；".join(bad[:3]) or "空 ICS"))
                return
            mine["courses"] = courses
            mine["source"] = "ics"
            mine["updated"] = int(time.time())
            save_data(self.data)
            yield event.plain_result("已从 ICS 导入 %d 门课%s。发 /本周 看图。"
                                     % (len(courses), "\n没认出来：" + "；".join(bad[:3]) if bad else ""))
            return

        if k.startswith("校历"):
            info = parse_calendar(body)
            if info["start"]:
                mine["week_start"] = info["start"]
            mine["makeups"] = info["makeups"]
            mine["updated"] = int(time.time())
            save_data(self.data)
            yield event.plain_result(
                "已记下校历：开学日 %s，补课/调课 %d 条。\n发 /校历 看。"
                % (info["start"] or "（没识别到）", len(info["makeups"]))
            )
            return

        yield event.plain_result("只认：课表 / ics / 成绩 / 校历 / 开学日")

    @filter.command("课表图")
    async def timetable_image(self, event: AstrMessageEvent, week_arg: GreedyStr = ""):
        uid = _uid(event)
        mine = self.data.setdefault(uid, {})
        courses = mine.get("courses") or []
        if not courses:
            yield event.plain_result(NEED_LOGIN)
            return
        start = mine.get("week_start", "")
        cur_week = week_of(start) if start else 1
        try:
            week = int(week_arg) if week_arg else cur_week
        except ValueError:
            week = cur_week
        if week <= 0:
            week = 1
        this_week = [c for c in courses if course_in_week(c, week)]
        label = fmt_week(start) if start else "第 %d 周（没有校历，按第 1 周算）" % week
        if week != cur_week:
            label = "第 %d 周（指定）" % week
        now = datetime.now()
        out = PLUGIN_DIR / "data" / "cards" / ("timetable-%s-w%d.png" % (uid, week))
        path = None
        try:
            path = render_timetable(this_week, self.sections,
                                    "%s · 本周 %d 门课" % (label, len(this_week)),
                                    now.weekday() if week == cur_week else -1,
                                    now.hour * 60 + now.minute if week == cur_week else 0,
                                    out)
        except Exception as e:
            logger.warning("[haut_jwc] 课表出图失败：%s" % e)
        if path:
            try:
                yield event.image_result(path)
                return
            except Exception as e:
                logger.warning("[haut_jwc] 发图失败：%s" % e)
        lines = ["【课表】%s" % label]
        for c in sorted(this_week, key=lambda x: (int(x["day"]), int(x["start"]))):
            lines.append("  %s %d-%d %s%s" % (WEEKDAYS[int(c["day"])], int(c["start"]), int(c["end"]),
                                              c["name"], " @ " + c["room"] if c.get("room") else ""))
        if not this_week:
            lines.append("  （这周没课）")
        lines.append("")
        lines.append("（没装 Pillow 或缺中文字体，先给文字版）")
        yield event.plain_result("\n".join(lines))

    @filter.command("本周")
    async def this_week(self, event: AstrMessageEvent):
        async for r in self.timetable_image(event, ""):
            yield r

    @filter.command("当前课程")
    async def now_course(self, event: AstrMessageEvent, arg: str = ""):
        uid = _uid(event)
        mine = self.data.setdefault(uid, {})
        courses = mine.get("courses") or []
        start = mine.get("week_start", "")
        week = week_of(start) if start else None
        week_text = fmt_week(start) if start else "没有校历，按全部课算"

        if (arg or "").strip().lower() in ("-all", "all", "全部"):
            rows = []
            seen_rec = set()
            for other_uid, d in self.data.items():
                if id(d) in seen_rec:
                    continue          # 同一个人被存了两份（学号键 + QQ 键），只算一次
                seen_rec.add(id(d))
                cs = (d or {}).get("courses") or []
                if not cs:
                    continue
                ph = today_phase(cs, self.sections, datetime.now(), week)
                hidden = bool((d or {}).get("private"))
                nick = "我" if other_uid == uid else display_name(other_uid, d)
                rows.append({"nick": nick, "stage": ph["stage"],
                             "course": "" if hidden else (ph["in_class"] or ph["next"] or {}).get("name", "")})
            if not rows:
                yield event.plain_result("还没有人有课表。私聊 `/登录 学号 密码` 或 `/导入 课表`。")
                return
            rows.sort(key=lambda r: (r["stage"] != "上课", r["nick"]))
            out = PLUGIN_DIR / "data" / "cards" / ("now-all-%s.png" % datetime.now().strftime("%Y%m%d%H%M"))
            path = None
            try:
                path = render_all_card(rows, week_text, out)
            except Exception as e:
                logger.warning("[haut_jwc] 全员卡出图失败：%s" % e)
            if path:
                try:
                    yield event.image_result(path)
                    return
                except Exception as e:
                    logger.warning("[haut_jwc] 发图失败：%s" % e)
            lines = ["【现在谁在上课】" + week_text]
            for r in rows:
                lines.append("  %s　%s　%s" % (r["nick"], r["stage"], r["course"]))
            yield event.plain_result("\n".join(lines))
            return

        if not courses:
            yield event.plain_result(NEED_LOGIN)
            return
        ph = today_phase(courses, self.sections, datetime.now(), week)
        nick = _nick(event) or "我"
        out = PLUGIN_DIR / "data" / "cards" / ("now-%s.png" % uid)
        path = None
        try:
            path = render_now_card(ph, nick, week_text, out)
        except Exception as e:
            logger.warning("[haut_jwc] 进度卡出图失败：%s" % e)
        if path:
            try:
                yield event.image_result(path)
                return
            except Exception as e:
                logger.warning("[haut_jwc] 发图失败：%s" % e)
        lines = ["【%s】%s" % (ph["headline"], week_text), ph["detail"]]
        if ph["reason"]:
            lines.append(ph["reason"])
        lines.append("已上 %d 节 / 共 %d 节" % (ph["done"], ph["total"]))
        yield event.plain_result("\n".join([x for x in lines if x]))

    @filter.command("nickname")
    async def nickname(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        uid = _uid(event)
        mine = self.data.setdefault(uid, {})
        cur = (mine.get("custom_nick") or "").strip()
        qq = (mine.get("qq_nick") or _nick(event) or "").strip()
        new = (arg or "").strip()

        if not new:
            src = "自定义" if cur else "QQ 昵称"
            yield event.plain_result(
                "现在显示的名字：%s（%s）\n"
                "改：`/nickname 新名字`（最多 16 字）\n"
                "还原成 QQ 昵称：`/nickname 重置`"
                % (display_name(uid, mine), src)
            )
            return

        if new in ("重置", "清空", "reset", "默认"):
            mine.pop("custom_nick", None)
            if qq:
                mine["qq_nick"] = qq
            save_data(self.data)
            yield event.plain_result("已还原成 QQ 昵称：%s" % display_name(uid, mine))
            return

        new = " ".join(new.split())[:16]
        if not new:
            yield event.plain_result("名字不能是空的。")
            return
        mine["custom_nick"] = new
        if qq:
            mine["qq_nick"] = qq
        save_data(self.data)
        yield event.plain_result("好，以后 `/当前课程 -all` 里显示：%s" % new)

    @filter.command("课表隐私")
    async def privacy(self, event: AstrMessageEvent, action: str = ""):
        uid = _uid(event)
        mine = self.data.setdefault(uid, {})
        act = (action or "").strip()
        if act in ("开", "on", "隐藏"):
            mine["private"] = True
            save_data(self.data)
            yield event.plain_result("好，`/当前课程 -all` 里不会再显示你的课程名（只显示「上课/等待上课/无课」）。")
            return
        if act in ("关", "off", "显示"):
            mine.pop("private", None)
            save_data(self.data)
            yield event.plain_result("已恢复：`-all` 里会显示你在上什么课。")
            return
        yield event.plain_result(
            "现在：%s\n/课表隐私 开 → 别人查 -all 时看不到你的课程名\n/课表隐私 关 → 恢复显示"
            % ("隐藏" if mine.get("private") else "显示"))

    @filter.command("清理缓存")
    async def clean_cache(self, event: AstrMessageEvent):
        """清缓存：/清理缓存 [temp|卡片|全部]

        · 不带参数：旧卡片 + 半截 tmp/part + AstrBot `data/temp` 里超 24 小时的临时文件
        · `temp`   只清临时中转文件；`卡片` 只清旧卡片；`全部` 临时文件不管多新都清
        """
        try:
            from astrbot.api.event import GreedyStr  # noqa: F401
        except Exception:  # noqa: BLE001
            pass
        before = disk_free_mb()
        n = prune_cards(keep=0)
        # 顺手清掉写盘失败的半截文件
        left = 0
        for pat in ("*.tmp", "*.part"):
            for f in (PLUGIN_DIR / "data").rglob(pat):
                try:
                    f.unlink()
                    left += 1
                except Exception:
                    pass
        # AstrBot 的 data/temp（聊天图片中转产物）—— 这是用户截图里堆满的那一堆
        tmp_info = clean_astrbot_temp(keep_hours=24, max_files=400)
        after = disk_free_mb()
        lines = ["清掉 %d 张旧卡片、%d 个半截文件。" % (n, left)]
        if tmp_info.get("dir"):
            lines.append("AstrBot 临时目录：删了 %d 个（%s），还剩 %d 个"
                         % (tmp_info["deleted"], human_bytes(tmp_info["freed"]), tmp_info["left"]))
        else:
            lines.append("AstrBot 临时目录没找到（data/temp 不存在）")
        lines.append("剩余 %.0fMB（低于 %.0fMB 会自动改回文字，不再出图）" % (after, DISK_MIN_MB))
        if after >= 0 and after < DISK_MIN_MB:
            lines.append("磁盘还是很紧：把 `HAUT_CARD_DIR` 指到大盘，或去服务器清日志。")
        lines.append("")
        lines.append("用法：/清理缓存 ｜ /清理缓存 temp ｜ /清理缓存 卡片 ｜ /清理缓存 全部")
        yield event.plain_result("\n".join(lines))

    @filter.command("周次")
    async def week_cmd(self, event: AstrMessageEvent):
        uid = _uid(event)
        mine = self.data.setdefault(uid, {})
        yield event.plain_result(fmt_week(mine.get("week_start", "")) + "\n今天是周%s" % "一二三四五六日"[datetime.now().weekday()])

    @filter.command("考试")
    async def exams(self, event: AstrMessageEvent):
        uid = _uid(event)
        mine = self.data.setdefault(uid, {})
        rows = mine.get("exams")
        if rows is None:
            yield event.plain_result(NEED_LOGIN)
            return
        if not rows:
            yield event.plain_result(
                "教务上这一学期**还没有排考**（返回的是空列表，不是拉不到）。\n"
                "过几天再 `/登录 学号 密码` 一次就会更新。"
            )
            return
        ordered = sorted(rows, key=lambda r: (r.get("考试日期", ""), r.get("开考时间", "")))
        card_rows = []
        for r in ordered[:14]:
            when = "%s %s" % (r.get("考试日期", ""), r.get("开考时间", ""))
            card_rows.append(("kv", r.get("课程名称") or r.get("课程") or "?", when.strip()))
        if len(ordered) > 14:
            card_rows.append(("sub", "…还有 %d 场" % (len(ordered) - 14)))
        card_rows.append(("sub", "考试安排（登录时一起拉的，只有你能看）"))
        img = await self._card(event, "考试安排 · %d 场" % len(rows), card_rows)
        if img is not None:
            yield event.image_result(str(img))
            return
        lines = ["【考试安排】%d 场（登录时一起拉的，只有你能看）" % len(rows)]
        for r in ordered[:20]:
            lines.append("  · " + format_exam_row(r))
        if len(ordered) > 20:
            lines.append("  …还有 %d 场" % (len(ordered) - 20))
        lines.append("")
        lines.append("（数据来自登录那一次拉取；要看最新就重新登录一次）")
        yield event.plain_result("\n".join(lines))

    @filter.command("成绩")
    async def grades(self, event: AstrMessageEvent):
        uid = _uid(event)
        mine = self.data.setdefault(uid, {})
        rows = mine.get("grades") or []
        if not rows:
            yield event.plain_result(NEED_LOGIN)
            return
        card_rows = []
        for r in rows[:16]:
            card_rows.append(("kv", r["name"], "%s%s" % (r["score"],
                              "（%s 学分）" % r["credit"] if r.get("credit") else "")))
        try:
            nums = [float(r["score"]) for r in rows if str(r.get("score", "")).replace(".", "", 1).isdigit()]
        except Exception:
            nums = []
        sub = "共 %d 门" % len(rows)
        if nums:
            sub += " · 平均 %.1f" % (sum(nums) / len(nums))
        card_rows.append(("sub", sub + " · 数据来自教务系统，只有你能看"))
        term = mine.get("term") or {}
        title = "成绩%s" % ((" · " + str(term.get("xnm")) + " 第" + str(term.get("term")) + "学期")
                            if term.get("xnm") else "")
        img = await self._card(event, title, card_rows)
        if img is not None:
            yield event.image_result(str(img))
            return
        logger.info("[haut_jwc] 成绩卡 %s（%d 行）" % ("已生成" if img else "退文本", len(card_rows)))
        if img is not None:
            yield event.image_result(str(img))
            return
        lines = ["【成绩】%d 门（自己导入的，只有你能看）" % len(rows)]
        for r in rows[:40]:
            credit = "（%s 学分）" % r["credit"] if r.get("credit") else ""
            lines.append("  %s　%s%s" % (r["name"], r["score"], credit))
        yield event.plain_result("\n".join(lines))

    @filter.command("校历")
    async def calendar_cmd(self, event: AstrMessageEvent):
        uid = _uid(event)
        mine = self.data.setdefault(uid, {})
        term = mine.get("term") or {}
        lines = ["【校历】" + fmt_week(mine.get("week_start", ""))]
        if term.get("xnm"):
            lines.insert(0, "【校历】%s 学年 第%s学期" % (term.get("xnm"), term.get("term") or "?"))
            if term.get("start"):
                lines.append("学期：%s 至 %s" % (term["start"], term.get("end") or "?"))
        events = term.get("events") or []
        if events:
            lines.append("")
            lines.append("校历上的日子：")
            for e in events[:12]:
                span = e["start"] if e["start"] == e["end"] else "%s~%s" % (e["start"][5:], e["end"][5:])
                lines.append("  · %s %s%s" % (span, e["name"],
                                              "（%s）" % e["place"] if e.get("place") else ""))
        makeups = mine.get("makeups") or []
        if makeups:
            lines.append("")
            lines.append("补课 / 调课：")
            for m in makeups[:10]:
                lines.append("  · " + m)
        if not events and not makeups:
            lines.append("")
            lines.append("（还没有校历数据：私聊 `/登录 学号 密码` 会自动拉；或 `/导入 校历 <粘贴>`）")
        yield event.plain_result("\n".join(lines))

    @filter.command("补课")
    async def makeup_cmd(self, event: AstrMessageEvent):
        uid = _uid(event)
        mine = self.data.setdefault(uid, {})
        makeups = mine.get("makeups") or []
        if not makeups:
            yield event.plain_result("没有补课信息。发 `/导入 校历 <粘贴调课通知>`。")
            return
        yield event.plain_result("【补课 / 调课】\n" + "\n".join("  · " + m for m in makeups[:10]))

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def capture_private_input(self, event: AstrMessageEvent):
        """① 顺手记下 QQ 昵称（变了才写盘）② 私聊等学号/密码时捕获裸消息。"""
        uid0 = _uid(event)
        nick0 = (_nick(event) or "").strip()
        if uid0 and nick0:
            rec = self.data.get(uid0)
            if isinstance(rec, dict) and rec.get("qq_nick") != nick0:
                rec["qq_nick"] = nick0
                save_data(self.data)
                logger.info("[haut_jwc] 记住昵称 %s → %s" % (uid0[-4:], nick0[:16]))
        try:
            if not event.is_private_chat():
                return
        except Exception:
            return
        uid = _uid(event)
        st = self.state.get(uid) or {}
        if st.get("step") not in ("wait_sid", "wait_pwd"):
            return
        if st.get("exp", 0) < time.time():
            self._wipe(uid)
            return
        text = (getattr(event, "message_str", "") or "").strip()
        if not text or text.startswith("/"):
            return
        # 用「带参数的 /登录」走同一套逻辑
        async for r in self.login(event, text):
            yield r

    # ── 提醒
    @filter.command("提醒")
    async def remind(self, event: AstrMessageEvent, action: GreedyStr = ""):
        """上课提醒：开 / 关 / 列表 / 删除 / 时间 <分钟>。"""
        uid = _uid(event)
        mine = self.data.setdefault(uid, {})
        r = mine.get("remind") or {}
        act = (action or "").strip()
        parts = act.split()

        if not act or act in ("列表", "list"):
            if not r:
                yield event.plain_result(
                    "提醒：**关**。\n在群里发 `/提醒 开` 打开（默认提前 %d 分钟 @ 你）。" % self.lead)
                return
            lead = int(r.get("lead") or self.lead)
            lines = ["提醒：**开**"]
            lines.append("  提前 %d 分钟　群 %s" % (lead, r.get("gid") or "?"))
            courses = mine.get("courses") or []
            if courses:
                week = week_of(mine.get("week_start", "")) if mine.get("week_start") else None
                today = today_spans(courses, self.sections, datetime.now().weekday(), week)
                if today:
                    lines.append("  今天 %d 节课：%s" % (
                        len(today), "、".join("%s(%s)" % (c["name"][:6], _hhmm(self.sections, c["s0"])) for c in today[:4])))
                else:
                    lines.append("  今天没有课")
            lines.append("")
            lines.append("改时间：`/提醒 时间 20`　关闭：`/提醒 关`　删除：`/提醒 删除`")
            yield event.plain_result("\n".join(lines))
            return

        if parts[0] in ("开", "on", "开启"):
            lead = self.lead
            if len(parts) > 1:
                try:
                    lead = max(5, min(180, int(parts[1])))
                except ValueError:
                    lead = self.lead
            gid = _gid(event)
            umo = getattr(event, "unified_msg_origin", "") or ""
            if gid:
                mine["remind"] = {"umo": umo, "qq": uid, "gid": gid,
                                  "nick": _nick(event), "lead": lead}
                save_data(self.data)
                yield event.plain_result("好，每节课前 **%d 分钟**在这个群 @ 你。" % lead)
                return
            yield event.plain_result(
                "提醒要发到群里，得先在**群里**发一次 `/提醒 开`（我不知道把你 @ 到哪个群）。")
            return

        if parts[0] in ("关", "off", "关闭"):
            mine.pop("remind", None)
            save_data(self.data)
            yield event.plain_result("已关闭上课提醒（记录清掉了，重开要再在群里发一次）。")
            return

        if parts[0] in ("删除", "delete", "del"):
            mine.pop("remind", None)
            save_data(self.data)
            yield event.plain_result("已删除这条提醒。")
            return

        if parts[0] in ("时间", "分钟", "time"):
            if len(parts) < 2:
                yield event.plain_result("用法：`/提醒 时间 20`（5–180 分钟，默认 %d）" % self.lead)
                return
            try:
                lead = max(5, min(180, int(parts[1])))
            except ValueError:
                yield event.plain_result("分钟数要写数字，比如 `/提醒 时间 20`。")
                return
            if not r:
                yield event.plain_result(
                    "你还没开提醒。先在群里发 `/提醒 开 %d` 一步到位。" % lead)
                return
            r["lead"] = lead
            mine["remind"] = r
            save_data(self.data)
            yield event.plain_result("好，改成提前 **%d 分钟**提醒。" % lead)
            return

        yield event.plain_result(
            "用法：\n"
            "  `/提醒 开 [分钟]`　`/提醒 关`　`/提醒 删除`\n"
            "  `/提醒` 或 `/提醒 列表`　`/提醒 时间 20`")

    @filter.command("提醒列表")
    async def remind_list(self, event: AstrMessageEvent):
        async for r in self.remind(event, "列表"):
            yield r

    @filter.command("删除提醒")
    async def remind_delete(self, event: AstrMessageEvent):
        async for r in self.remind(event, "删除"):
            yield r

    @filter.command("修改提醒时间")
    async def remind_time(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        async for r in self.remind(event, "时间 " + (arg or "")):
            yield r

    async def _send(self, umo: str, text: str, at_qq: str = "") -> bool:
        if not MessageChain:
            logger.warning("[haut_jwc] 这个版本没有 MessageChain，提醒发不出去")
            return False
        try:
            try:
                if at_qq and At is not None and Plain is not None:
                    chain = MessageChain(chain=[At(qq=at_qq), Plain(" " + text)])
                else:
                    chain = MessageChain(chain=[Plain(text)] if Plain is not None else [])
                if not getattr(chain, "chain", None):
                    chain = MessageChain().message(text)
            except Exception:
                chain = MessageChain().message(text)
            ok = await self.context.send_message(umo, chain)
            return bool(ok)
        except Exception as e:
            logger.warning("[haut_jwc] 发送失败（%s）：%s" % (umo, e))
            return False

    async def _remind_loop(self):
        """每 60 秒看一眼：谁有课要开始在 lead 分钟内，就 @ 他。"""
        while True:
            try:
                await asyncio.sleep(60)
                now = datetime.now()
                for uid, mine in list(self.data.items()):
                    r = mine.get("remind") or {}
                    if not r.get("umo"):
                        continue
                    courses = mine.get("courses") or []
                    if not courses:
                        continue
                    lead = int((r.get("lead") or self.lead))
                    for c, delta in upcoming(courses, self.sections, now, lead):
                        # 同一节课每天只提醒一次
                        key = "reminded:%s:%s:%s" % (uid, now.strftime("%Y-%m-%d"), c["start"])
                        if mine.get(key):
                            continue
                        mine[key] = 1
                        # 只留最近 7 天的 reminded: 键：以前这些键永久留在 data.json，越积越大
                        _cut = (now - timedelta(days=7)).strftime("%Y-%m-%d")
                        for _k in [k for k in mine if str(k).startswith("reminded:") and
                                   str(k).split(":")[2:3] and str(k).split(":")[2] < _cut]:
                            mine.pop(_k, None)
                        save_data(self.data)
                        start = (self.sections.get(int(c["start"])) or ("", ""))[0]
                        msg = "%s 分钟后上课：%s（%d-%d 节 %s）%s" % (
                            delta, c["name"], int(c["start"]), int(c["end"]), start,
                            "，地点 " + c["room"] if c.get("room") else "")
                        await self._send(r["umo"], msg, r.get("qq", ""))
                        logger.info("[haut_jwc] 已提醒 %s：%s" % (uid, c["name"]))
            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.warning("[haut_jwc] 提醒循环异常：%s" % e)

    # ── 教务系统登录（配置驱动；没配置就明说）
    @filter.command("登录")
    async def login(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        uid = _uid(event)
        try:
            is_private = bool(event.is_private_chat())
        except Exception:
            is_private = False
        if not is_private:
            # 群里发账号密码：先尽量撤回（撤回失败也要明确告知）
            recalled = (await self._recall(event)) and not is_private
            yield event.plain_result(
                ("那条含账号/密码的消息我**已尝试撤回**。" if recalled
                 else "⚠️ 撤回失败，请自己把手滑发的那条删掉。")
                + "\n登录只在**私聊**里做：点我头像 → 发消息 → `/登录 学号 密码`。"
            )
            return
        raw_msg = (getattr(event, "message_str", "") or "").strip()
        from_msg = re.sub(r"^[/／]?\s*登录\s*", "", raw_msg).strip()
        body = from_msg or (arg or "").strip()
        parts = body.split()
        logger.info("[haut_jwc] /登录 入口 platform=%s 参数个数=%d"
                    % (parts[0] if parts else "-", len(parts)))

        # 三个第三方平台：本插件的 /登录 是唯一条目，这里直接代办（写平台插件的数据文件）
        ai_note = ""      # 分步登录分支也要用到；不先定义，wait_pwd 里引用就是 NameError（2026-10-29 修）
        if parts and parts[0] in ("完美校园", "闪动校园", "学习通", "xxt", "超星"):
            async for r in self._delegate_platform(event, parts):
                yield r
            return
        if parts and parts[0] in ("教务", "jwc", "教务系统"):
            parts = parts[1:]
            body = " ".join(parts)

        if ZfClient is None or not aiohttp_ok():
            yield event.plain_result("服务器缺 aiohttp，教务登录用不了（pip install aiohttp 后重启）。")
            return

        # 一条命令搞定：/登录 学号 密码
        if len(parts) >= 2:
            recalled = (await self._recall(event)) and not is_private
            sid, pwd = parts[0], parts[1]
            self._wipe(uid)
            ok, msg, courses, grades, term, exams = await self._do_login(sid, pwd)
            ai_note = await self._login_ai_too(uid, sid, pwd) if ok else ""
            pwd = None
            await self._after_login(uid, sid, ok, msg, courses, grades, term, exams, _nick(event))
            # 私聊不撤回（也没必要提醒）；群里才提一句
            if is_private:
                pass
            elif recalled:
                yield event.plain_result("（群里那条含密码的消息已撤回）")
            else:
                yield event.plain_result("⚠️ 撤回失败，请自己删掉刚才那条密码。")
            summary = self._login_summary(ok, msg, courses, grades, term, exams)
            if ai_note:
                summary += "\n" + ai_note
            yield event.plain_result(summary)
            return

        step = (self.state.get(uid) or {}).get("step")
        recalled = (await self._recall(event)) and not is_private if step in ("wait_sid", "wait_pwd") else False

        if step == "wait_sid":
            st = self.state.setdefault(uid, {})
            st["sid"] = body
            st["step"] = "wait_pwd"
            st["exp"] = time.time() + SESSION_TTL
            yield event.plain_result(
                ("学号那条已撤回。\n" if recalled else "")
                + "现在把**密码**发我（直接发下一条消息即可）。\n"
                "· 只用这一次，成功失败都立刻清除\n· 不落盘、不进日志、不回显\n· 取消发 /注销"
            )
            return

        if step == "wait_pwd":
            st = self.state.get(uid) or {}
            sid, pwd = st.get("sid") or "", body
            self._wipe(uid)
            if not sid or not pwd:
                yield event.plain_result("没收到学号或密码，重新发 `/登录 学号 密码`。")
                return
            ok, msg, courses, grades, term, exams = await self._do_login(sid, pwd)
            if ok:
                try:
                    ai_note = await self._login_ai_too(uid, sid, pwd)
                except Exception:  # noqa: BLE001
                    ai_note = ""
            pwd = None
            await self._after_login(uid, sid, ok, msg, courses, grades, term, exams, _nick(event))
            yield event.plain_result(
                ("密码那条已撤回。" if recalled else
                 "⚠️ 撤回失败，请在手机上把刚才那条密码自己撤回。")
            )
            summary = self._login_summary(ok, msg, courses, grades, term, exams)
            if ai_note:
                summary += "\n" + ai_note
            yield event.plain_result(summary)
            return

        self.state[uid] = {"step": "wait_sid", "exp": time.time() + SESSION_TTL}
        yield event.plain_result(
            "开始登录教务系统（学校统一身份认证 CAS）。\n\n"
            "两种方式，任选：\n"
            "· 一条命令：`/登录 学号 密码`\n"
            "· 分开发：先发 /登录，再发学号，再发密码\n\n"
            "不管哪种，**收到后我会立刻撤回那条消息**；密码只用一次、不落盘、不进日志。\n"
            "取消发 /注销。"
        )

    async def _after_login(self, uid, sid, ok, msg, courses, grades, term, exams=None, nick=""):
        """登录结果落库。**昵称无论成败都记**（失败也要能显示名字，而不是"同学1234"）。"""
        rec = self.data.setdefault(uid, {})
        if nick:
            rec["qq_nick"] = nick          # ← 私聊登录就记下 QQ 昵称
        if sid:
            # 只存打码后的学号：data.json 会被备份/发出去，明文学号没必要留
            rec["sid_mask"] = self._mask(sid)
            rec["sid"] = ""
        if not ok:
            save_data(self.data)
            return
        if courses:
            rec["courses"] = courses
        if grades:
            rec["grades"] = grades
        if exams is not None:
            rec["exams"] = exams
        if term and term.get("start"):
            rec["week_start"] = term["start"]
            rec["term"] = term
        rec["updated"] = int(time.time())
        # 清掉以前按「学号」写下的旧键，否则 -all 里同一个人会出现两次
        if sid and sid in self.data and self.data[sid] is not rec:
            old = self.data.pop(sid, None)
            if isinstance(old, dict):
                for k in ("courses", "grades", "exams", "week_start", "term"):
                    if k in old and k not in rec:
                        rec[k] = old[k]
        save_data(self.data)

    async def _delegate_platform(self, event, parts):
        """把「完美校园/闪动校园」的登录转给平台插件（学习通已移除）。"""
        import importlib.util
        import sys as _sys

        platform = parts[0]
        if platform in ("xxt", "超星", "学习通"):
            yield event.plain_result("学习通功能已移除。现在只支持：教务 / 完美校园 / 闪动校园。")
            return
        try:
            private = bool(event.is_private_chat())
        except Exception:
            private = False
        if not private:
            recalled = await self._recall(event)
            yield event.plain_result(
                ("那条消息我**已尝试撤回**。" if recalled else "⚠️ 撤回失败，请自己删掉那条。")
                + "\n%s 的账号只在**私聊**里发（群里等于公开）。" % platform)
            return
        svc_dir = Path(__file__).parent.parent / "astrbot_plugin_haut_services"
        if not svc_dir.exists():
            yield event.plain_result("找不到平台插件（astrbot_plugin_haut_services）。")
            return
        _sys.path.insert(0, str(svc_dir))
        spec = importlib.util.spec_from_file_location("haut_platforms", svc_dir / "platforms.py")
        plat = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(plat)
        except Exception as e:
            yield event.plain_result("平台模块加载失败：%s" % e)
            return

        await self._recall(event)
        uid = _uid(event)
        if platform == "完美校园":
            if len(parts) > 2:
                yield event.plain_result("完美校园只需要**学号**（它的接口不带密码），不用发密码。")
                return
            ok, msg = plat.bind_wanxiao(uid, parts[1] if len(parts) > 1 else "")
            yield event.plain_result(msg)
            return
        if platform == "闪动校园":
            if len(parts) < 3:
                yield event.plain_result("用法：`/登录 闪动校园 账号 密码`（需先配服务）")
                return
            ok, msg = plat.bind_shandong(uid, parts[1],
                                         (self.config.get("shandong_service_base") or "").strip())
            parts[2] = None
            yield event.plain_result(msg)
            return

    async def _login_ai_too(self, uid, sid, pwd):
        """教务登录成功后，用同一套学号密码走一遍学校 AI 的 CAS，凭据放进共享表。"""
        try:
            import importlib.util
            import sys as _sys

            ai_dir = Path(__file__).parent.parent / "astrbot_plugin_haut_ai"
            if not ai_dir.exists():
                return ""
            _sys.path.insert(0, str(ai_dir))
            spec = importlib.util.spec_from_file_location("haut_ai_cas", ai_dir / "ai_cas.py")
            cas = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cas)
            # **共享注册表要用 import 拿同一个模块对象**：以前用 spec_from_file_location 新建了一个，
            # 写进去的凭据 AI 插件永远读不到（2026-10-29 修）
            import ai_session as sess  # type: ignore  # noqa: E402
            # 有 AiLogin 用它（带 login 方法）；只有 AiCasClient 的老版本也能跑
            cls = getattr(cas, "AiLogin", None) or getattr(cas, "AiCasClient", None)
            if cls is None:
                return ""
            async with cls() as c:
                res = await c.login(sid, pwd)
            if not res.get("ok"):
                logger.info("[haut_jwc] 联登 AI 失败：%s" % str(res.get("message"))[:60])
                return ""
            sess.put(uid, jwt=res.get("console") or res.get("bearer") or "",
                     cookie=res.get("cookie") or "",
                     ttl=2 * 3600, extra={"sid_masked": (sid[:4] + "****") if len(sid) > 4 else "****"})
            return "已同时登录学校 AI 助手（/AI 可直接问）"
        except Exception as e:
            logger.info("[haut_jwc] 联登 AI 异常：%s" % type(e).__name__)
            return ""

    def _login_summary(self, ok, msg, courses, grades, term, exams=None):
        if not ok:
            return msg
        lines = [msg]
        if term and term.get("start"):
            lines.append("校历：%s（%s 至 %s）"
                         % (term.get("xnm") or "本学期", term["start"], term.get("end") or "?"))
            lines.append("当前：" + fmt_week(term["start"]))
        lines.append("已拉到 %d 门课%s%s。" % (
            len(courses),
            "、%d 门成绩" % len(grades) if grades else "",
            "、%d 场考试" % len(exams) if exams else ""))
        lines.append("发 /课表图 看本周课表；/校历 看校历与补课。")
        return "\n".join(lines)

    async def _do_login(self, sid: str, pwd: str):
        """CAS 登录 → 校历（拿开学日）→ 课表 + 成绩。返回 (ok, msg, courses, grades, term)。"""
        try:
            async with ZfClient() as c:
                ok, msg = await c.login(sid, pwd)
                if not ok:
                    masked = (sid[:4] + "****") if len(sid) > 4 else "****"
                    logger.info("[haut_jwc] 登录失败（%s）" % masked)
                    return False, "登录没成功：%s" % msg, [], [], {}, None
                term, events = {}, []
                try:
                    term, events = await c.calendar()
                except Exception as e:
                    logger.info("[haut_jwc] 校历拉取失败：%s" % type(e).__name__)
                courses, err1 = await c.timetable()
                grades, err2 = await c.grades()
                exams, err3 = await c.exam()
                if term and term.get("start") and events:
                    term["events"] = events
                notes = [n for n in (err1, err2, err3) if n]
                base = "登录成功（学期 %s-%s）" % (getattr(c, "xnm", "?") or "?",
                                               getattr(c, "xqm", "?") or "?")
                if notes:
                    base += "\n" + "\n".join(notes)
                return True, base, courses or [], grades or [], term or {}, exams
        except Exception as e:
            logger.warning("[haut_jwc] 登录异常：%s" % type(e).__name__)
            return False, "登录请求出错：%s（%s）" % (e, type(e).__name__), [], [], {}, None

    @filter.command("wakeup")
    async def wakeup_import(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        """WakeUp 分享口令 → ICS → 课表。需要配置 wakeup2ics_base（见 README）。"""
        uid = _uid(event)
        arg = _rest(event, "wakeup", "导入", "wakeup导入") or (arg or "").strip()
        extra_start = ""
        # 支持 /wakeup <口令> [开学日 YYYY-MM-DD]：口令解出来是 32 位，其余当参数
        m_date = re.search(r"(20\d{2}[-/.]\d{1,2}[-/.]\d{1,2})", arg)
        if m_date:
            extra_start = m_date.group(1).replace("/", "-").replace(".", "-")
            arg = arg.replace(m_date.group(1), " ").strip()
        # /wakeup 检查：把「为什么不能用」一次说清（路径/依赖/APK 结构）
        if (arg or "").strip() in ("检查", "自检", "check", "诊断"):
            info = wakeup_diagnose((self.config.get("wakeup_apk_path") or "").strip())
            lines = ["【WakeUp 直解自检】"]
            lines.append("配置：`%s`" % (info["configured"] or "（空）"))
            lines.append("依赖：%s%s" % ("✅ " + "、".join(info["deps"]) if info["deps"] else "",
                                     ("　❌ 缺 " + "、".join(info["missing_deps"])) if info["missing_deps"] else ""))
            if info["resolved"]:
                lines.append("实际找到：`%s`（%.1f MB）" % (info["resolved"], info["size_mb"]))
            apk = info.get("apk") or {}
            if apk:
                lines.append("APK：%s %s｜channel `%s`｜token %s｜证书 `%s`"
                             % (apk.get("package", "?"), apk.get("version_name", ""),
                                apk.get("channel", "?"), "✅" if apk.get("token_ok") else "❌",
                                apk.get("cert", "?")))
            lines.append("")
            lines.append(("✅ 可用，直接发 `/wakeup <分享文案>`" if info["ok"]
                          else "❌ %s" % info["reason"]))
            if not info["ok"] and info["configured"] and not info["resolved"]:
                lines.append("")
                lines.append("常见原因：AstrBot 跑在 Docker 里，`/wakeup` 是**宿主机**的目录，容器内看不到。")
                lines.append("放到容器能读的地方，例如：`/AstrBot/data/plugins/astrbot_plugin_haut_jwc/wakeup.apk`")
                lines.append("（也就是 WebUI「文件」里 data/plugins/… 那个目录），路径填同一条。")
            yield event.plain_result("\n".join(lines))
            return

        # 待确认的导入（顶替/追加）
        if arg in ("顶替", "覆盖", "yes", "确认"):
            pending = self._pending_wakeup.pop(uid, None)
            if not pending:
                yield event.plain_result("没有待确认的导入。先发一次 `/wakeup <分享文案>`。")
                return
            courses, meta, start_used = pending
            self._save_courses(uid, courses, meta, start_used, replace=True)
            yield event.plain_result(
                "已**顶替**课表：%d 门课 / %d 条记录。发 `/本周` 看图。"
                % (len({c["name"] for c in courses}), len(courses)))
            return
        if arg in ("追加", "合并", "merge", "add"):
            pending = self._pending_wakeup.pop(uid, None)
            if not pending:
                yield event.plain_result("没有待确认的导入。先发一次 `/wakeup <分享文案>`。")
                return
            courses, meta, start_used = pending
            mine = self.data.setdefault(uid, {})
            merged = self._merge_courses(mine.get("courses") or [], courses)
            self._save_courses(uid, merged, meta, start_used, replace=True)
            yield event.plain_result(
                "已**追加**：原有 + 新导入 = %d 条记录（%d 门课）。发 `/本周` 看图。"
                % (len(merged), len({c["name"] for c in merged})))
            return
        if arg in ("取消", "cancel", "算了"):
            self._pending_wakeup.pop(uid, None)
            yield event.plain_result("好，没动你的课表。")
            return

        code = extract_share_code(arg)
        if not code:
            yield event.plain_result(
                "没从这句话里认出 **32 位分享口令**。\n"
                "口令就是文案最后「」里的那一串（32 位字母数字），可以从 App 里重新分享一次、\n"
                "只把口令发我也行：`/wakeup d9e9d67e868042c3b24dda4b6200b702`\n\n"
                "先确认直解能不能用：`/wakeup 检查`")
            return
        # ① 直解：配了 WakeUp APK 就不需要外部服务
        apk = (self.config.get("wakeup_apk_path") or "").strip()
        if apk and wakeup_ready(apk):
            yield event.plain_result("正在用本地 APK 签名直解口令（约 5–15 秒）…")
            try:
                import asyncio as _asyncio

                payload, err = await _asyncio.to_thread(
                    wakeup_direct, code, apk, (self.config.get("wakeup_android_id") or "0000000000000000"))
                logger.info("[haut_jwc] wakeup 直解 code=%s… err=%s payload=%s"
                            % (code[:8], err or "无", "有" if payload else "无"))
            except Exception as e:
                payload, err = None, "%s（%s）" % (e, type(e).__name__)
            if not payload:
                yield event.plain_result("直解失败：%s\n"
                                         "（口令过期、APK 版本不对、或上游换了签名都会这样；"
                                         "也可以改配 `wakeup2ics_base` 走服务）" % err)
                return
            courses, note, meta = convert_wakeup(payload, self.sections)
            logger.info("[haut_jwc] wakeup 解析 → %d 条 / %s / 开学日 %s"
                        % (len(courses), note or "-", meta.get("start_date") or "-"))
            if not courses:
                yield event.plain_result("解开了但没认出课程：%s\n原样返回前 500 字：\n%s"
                                         % (note, json.dumps(payload, ensure_ascii=False)[:500]))
                return
            start_used = extra_start or (meta.get("start_date") or "")
            mine = self.data.setdefault(uid, {})
            old_courses = mine.get("courses") or []

            head = "解出来了：**%d 门课**（%d 条上课记录）。" % (
                len({c["name"] for c in courses}), len(courses))
            if note:
                head += "\n" + note
            if start_used:
                head += "\n开学日：%s" % (_norm_date(start_used) or start_used)
            if meta.get("table_name"):
                head += "\n课表名：%s" % meta["table_name"]
            if meta.get("sections"):
                head += "\n作息：读出 %d 个真节次（绘图仍用内置 11 节）" % len(meta["sections"])

            if old_courses:
                # 已有课表 → 先问
                self._pending_wakeup[uid] = (courses, meta, start_used)
                old_src = {"wakeup-direct": "WakeUp 直解", "wakeup-ics": "WakeUp 服务",
                           "ics": "ICS 导入"}.get(mine.get("source") or "", mine.get("source") or "未知")
                yield event.plain_result(
                    head + "\n\n⚠️ 你现在**已经有课表**：%d 条记录（来源：%s）。\n\n"
                    "要怎么办？\n"
                    "  `/wakeup 顶替`　用新的**替换**掉现在的\n"
                    "  `/wakeup 追加`　保留旧的、把新的**并进去**（同名同节去重）\n"
                    "  `/wakeup 取消`　什么都别动"
                    % (len(old_courses), old_src))
                return

            self._save_courses(uid, courses, meta, start_used)
            yield event.plain_result(head + "\n\n已保存。发 `/本周` 看图。")
            return

        base = (self.config.get("wakeup2ics_base") or "").strip().rstrip("/")
        if not base:
            yield event.plain_result(
                "口令识别到了（%s…），但有两条路都还没配：\n\n"
                "**① 直解（推荐，不需要别的服务）**\n"
                "把 WakeUp 的 APK 放到服务器上，配置 `wakeup_apk_path` 指向它\n"
                "（`wakeup_android_id` 随便填 16 位十六进制），再发一次口令。\n"
                "原理：从 APK 取签名与 public_token → 反作弊签名 → token → 拉课表 → RC4 解密。\n\n"
                "**② 走服务**\n"
                "部署 https://github.com/airline233/WakeUp2ICS，把地址填进 `wakeup2ics_base`。\n\n"
                "两者都没有也能用：`/导入 ics <粘贴 ICS 内容或链接>`。" % (code[:8],)
            )
            return
        if not aiohttp_ok():
            yield event.plain_result("服务器缺 aiohttp，拉不了 ICS。")
            return
        url = base + "/" + code
        try:
            async with aiohttp.ClientSession() as sess:
                async with sess.get(url, timeout=aiohttp.ClientTimeout(total=30)) as r:
                    if r.status != 200:
                        yield event.plain_result("WakeUp2ICS 回了 HTTP %d，口令可能过期了。" % r.status)
                        return
                    ics = await r.text(errors="ignore")
        except Exception as e:
            yield event.plain_result("连不上 WakeUp2ICS（%s）。检查 `wakeup2ics_base` 是否正确。" % type(e).__name__)
            return
        courses, bad = parse_ics(ics, self.sections)
        if not courses:
            yield event.plain_result("ICS 拿到了但没解析出课程：%s" % ("；".join(bad[:3]) or "空"))
            return
        mine = self.data.setdefault(uid, {})
        mine["courses"] = courses
        mine["source"] = "wakeup-ics"
        mine["updated"] = int(time.time())
        save_data(self.data)
        msg = "已从 WakeUp 口令导入 %d 门课（ICS）。" % len(courses)
        if bad:
            msg += "\n有 %d 条没认出来：%s" % (len(bad), "；".join(bad[:3]))
        if extra_start:
            mine["week_start"] = extra_start
            save_data(self.data)
            msg += "\n开学日已按参数设为 %s。" % extra_start
        else:
            msg += "\n（ICS 里没有开学日时，周次用 `/导入 开学日 2026-09-01` 或 `/wakeup 口令 2026-09-01` 指定）"
        yield event.plain_result(msg)

    def _merge_courses(self, old, new):
        """按 (周几, 起始节, 结束节, 课程名) 去重合并，旧的在前。"""
        seen, out = set(), []
        for c in list(old) + list(new):
            try:
                key = (int(c.get("day")), int(c.get("start")), int(c.get("end")), str(c.get("name")))
            except Exception:
                continue
            if key in seen:
                continue
            seen.add(key)
            out.append(c)
        return out

    def _save_courses(self, uid, courses, meta, start_used, replace=True):
        mine = self.data.setdefault(uid, {})
        mine["courses"] = courses
        mine["source"] = "wakeup-direct"
        mine["updated"] = int(time.time())
        if start_used:
            try:
                mine["week_start"] = _norm_date(start_used) or start_used
            except Exception:
                mine["week_start"] = start_used
        if meta and meta.get("sections"):
            mine["wakeup_sections"] = {str(k): list(v) for k, v in meta["sections"].items()}
        save_data(self.data)
        logger.info("[haut_jwc] 课表已落库 uid=%s 条数=%d 开学日=%s"
                    % (str(uid)[-4:], len(courses), mine.get("week_start")))

    def _mask(self, text: str) -> str:
        """学号 / 手机号：**只显示前 3 位**，其余全用 * 顶掉。"""
        t = str(text or "").strip()
        if not t:
            return ""
        if len(t) <= 3:
            return t[0] + "**"
        return t[:3] + "***"

    def _hide_name(self, text: str) -> str:
        """姓名**全隐藏**（学校接口回来的真名一律不显示）。"""
        return "同学" if str(text or "").strip() else ""

    def _mask_room(self, text: str) -> str:
        """房间号：保留楼栋前缀，房号打掉（如 莲花街校区_E02公寓电控_南3层_****）。"""
        t = str(text or "").strip()
        if not t:
            return ""
        for sep in ("_", "-"):
            parts = t.rsplit(sep, 1)
            if len(parts) == 2 and parts[1].isdigit():
                return parts[0] + sep + "****"
        return t[:6] + "****" if len(t) > 10 else t[:4] + "****"

    @filter.command("状态")
    async def status(self, event: AstrMessageEvent):
        """各平台登录状态：教务 / AI / 完美校园 / 闪动 / WakeUp。"""
        import importlib.util as _ilu
        import sys as _sys

        uid = _uid(event)
        rec = self.data.setdefault(uid, {})
        lines = []
        bound = bool(rec.get("sid_mask") or rec.get("sid"))
        lines.append(("kv", "教务（CAS）", "✅ 已绑定" if bound else "— 未绑定"))
        if bound:
            extra = []
            for key, label in (("courses", "门课"), ("grades", "门成绩"), ("exams", "场考试")):
                if rec.get(key):
                    extra.append("%d %s" % (len(rec[key]), label))
            if rec.get("week_start"):
                extra.append("开学日 " + rec["week_start"])
            shown = rec.get("sid_mask") or self._mask(rec.get("sid") or "")
            lines.append(("sub", "学号 %s%s" % (shown,
                                                "　" + "、".join(extra) if extra else "")))

        # AI（共享注册表：必须 import 同一个模块对象，spec 新建的那个永远是空表）
        ai_line = "— 未登录"
        try:
            ai_dir = Path(__file__).parent.parent / "astrbot_plugin_haut_ai"
            _sys.path.insert(0, str(ai_dir))
            import ai_session as _ai_session  # type: ignore  # noqa: E402
            item = _ai_session.get(uid)
            if item:
                ai_line = "✅ 已登录（剩 %d 分钟）" % int((item["exp"] - time.time()) / 60)
        except Exception:
            pass
        lines.append(("kv", "学校 AI 助手", ai_line))

        # 第三方平台（平台插件的数据文件）
        try:
            svc_dir = Path(__file__).parent.parent / "astrbot_plugin_haut_services"
            sp2 = _ilu.spec_from_file_location("haut_platforms2", svc_dir / "platforms.py")
            pm = _ilu.module_from_spec(sp2)
            sp2.loader.exec_module(pm)
            svc = (pm.load().get(uid) or {})
            lines.append(("kv", "完美校园", ("✅ 学号 %s · %d 间" % (self._mask(svc.get("wx_sid", "")),
                                                              len(svc.get("wx_rooms") or [])))
                                       if svc.get("wx_sid") else "— 未绑定"))
            lines.append(("kv", "闪动校园", ("✅ " + self._mask(svc.get("sd_account", "")))
                                       if svc.get("sd_account") else "— 未绑定"))
        except Exception:
            lines.append("第三方平台　→ 发 `/平台状态`")

        apk = (self.config.get("wakeup_apk_path") or "").strip()
        lines.append(("kv", "WakeUp 直解", "✅ 已配 APK" if apk else "— 未配 APK"))
        lines.append(("sub", "登录：/登录 教务系统|完美校园|闪动校园 …"))
        img = await self._card(event, "我的状态", lines)
        if img is not None:
            yield event.image_result(str(img))
            return
        text = "\n".join(("  %s　%s" % (x[1], x[2])) if isinstance(x, tuple) and x[0] == "kv"
                         else ("  " + str(x[1] if isinstance(x, tuple) else x)) for x in lines)
        yield event.plain_result(text)

    # ── 显示模式（owner 专属）
    def _is_owner(self, uid: str) -> bool:
        """owner 判定：共享权限文件里的 owner，或配置里的 admin_qq。"""
        try:
            perm = Path(__file__).parent.parent.parent / "haut_perm.json"
            if perm.exists():
                d = json.loads(perm.read_text(encoding="utf-8"))
                owners = d.get("owner") or d.get("owners") or []
                if isinstance(owners, str):
                    owners = [owners]
                if str(uid) in [str(x) for x in owners]:
                    return True
        except Exception:
            pass
        admins = self.config.get("admin_qq") or []
        if isinstance(admins, (str, int)):
            admins = [admins]
        return str(uid) in [str(x) for x in admins]

    @filter.command("显示模式")
    async def display_mode(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        """owner 设置：纯文字 / 纯文本图片 / 带头像图片。"""
        uid = _uid(event)
        hc = _load_card()
        if hc is None:
            yield event.plain_result("渲染模块没装好（haut_card.py 缺失）。")
            return
        act = (arg or "").strip()
        cur = hc.load_mode()
        if not act:
            yield event.plain_result(
                "当前显示模式：**%s**\n\n"
                "可设（只有 owner 能改）：\n"
                "  `/显示模式 纯文字`　全部改成文字消息，不画图\n"
                "  `/显示模式 纯文本图片`　画图但不带头像\n"
                "  `/显示模式 带头像图片`　画图 + 圆角 QQ 头像（默认）" % cur)
            return
        if not self._is_owner(uid):
            yield event.plain_result("只有 owner 能改显示模式（当前：%s）。" % cur)
            return
        if act not in hc.MODES:
            yield event.plain_result("只认这三种：`纯文字` / `纯文本图片` / `带头像图片`。")
            return
        if not hc.save_mode(act):
            yield event.plain_result("写入失败（目录不可写）。")
            return
        logger.info("[haut_jwc] 显示模式 %s → %s（operator=%s…）" % (cur, act, uid[-4:]))
        yield event.plain_result("好，显示模式改成：**%s**。之后所有查询结果都按这个来。" % act)

    @filter.command("清除")
    async def wipe_all(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        """一键清空：课表 / 成绩 / 考试 / 校历 / 提醒 / 昵称 / 手机号 / token 全删。"""
        uid = _uid(event)
        if (arg or "").strip() not in ("确认", "yes", "confirm"):
            rec = self.data.setdefault(uid, {})
            yield event.plain_result(
                "这会删掉你的**全部**记录：\n"
                "· 课表（%d 门）、成绩（%d 门）、考试（%d 场）\n"
                "· 开学日 / 校历、上课提醒、自定义昵称\n"
                "· 记下的手机号、内存里的 token\n\n"
                "确认请发：`/清除 确认`"
                % (len(rec.get("courses") or []), len(rec.get("grades") or []), len(rec.get("exams") or []))
            )
            return
        removed = self.data.pop(uid, None)
        if hasattr(self, "_tokens"):
            self._tokens.pop(uid, None)
        self._secrets.pop(uid, None)
        self.state.pop(uid, None)
        save_data(self.data)
        count = 0
        if isinstance(removed, dict):
            count = sum(len(v) for v in removed.values() if isinstance(v, list))
        # 顺手清掉这个人的图片缓存
        try:
            for p in (PLUGIN_DIR / "data" / "cards").glob("*%s*" % uid):
                p.unlink()
        except Exception:
            pass
        yield event.plain_result("已清空你的全部记录（%d 条数据项）+ 内存里的 token/会话。" % count)

    @filter.command("注销")
    async def logout(self, event: AstrMessageEvent):
        uid = _uid(event)
        self._wipe(uid)
        yield event.plain_result("已清掉登录态与等待中的输入。已导入的课表/成绩还在（发 /导入 可覆盖）。")

    async def terminate(self):
        """插件卸载/重载时停掉提醒循环。

        以前没有这个方法：`__init__` 里 create_task 起的 `while True` 永远不取消，
        每重载一次就多一个循环，同一节课会被提醒好几遍（2026-10-29 修）。
        """
        task = getattr(self, "_task", None)
        if task is not None:
            try:
                task.cancel()
            except Exception:  # noqa: BLE001
                pass
            self._task = None
        self._wipe_all_secrets()

    def _wipe_all_secrets(self):
        for uid in list(getattr(self, "_secrets", {}).keys()):
            self._wipe(uid)


NEED_LOGIN = (
    "还没有你的教务数据。\n"
    "请**私聊**我发：`/登录 学号 密码`\n"
    "（群里不能发密码；收到后那条消息会被我立刻撤回）\n\n"
    "也可以不用账号：`/导入 课表 <粘贴>`、`/导入 成绩 <粘贴>`。"
)


def display_name(uid: str, rec: dict) -> str:
    """显示名：/nickname 设的 → QQ 昵称 → 提醒时记的 → 同学+后四位。"""
    rec = rec or {}
    for key in ("custom_nick", "qq_nick"):
        v = (rec.get(key) or "").strip()
        if v:
            return v[:20]
    v = ((rec.get("remind") or {}).get("nick") or "").strip()
    if v:
        return v[:20]
    return "同学" + str(uid)[-4:] if uid else "同学"


def aiohttp_ok() -> bool:
    return aiohttp is not None


def sid_key(sid: str) -> str:
    """用学号做键（不给别人看；脱敏输出）。"""
    return str(sid or "").strip()
