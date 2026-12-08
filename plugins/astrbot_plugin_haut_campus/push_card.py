# -*- coding: utf-8 -*-
"""
每日推送的图片渲染：天气一张、新闻一张。

## 为什么拆成两张图

原来是一条长文字：新闻标题 + 两个校区天气 + 穿衣建议全挤在一起。
拆开的好处：

- **天气**是每天要看的，扫一眼就够 —— 做成卡片，两个校区左右并排
- **新闻**是「有空再看」的 —— 标题列表，一屏放得下五条
- 两条消息各自能转发/引用，不用连带另一块

## 布局

天气卡（宽 760）：

    ┌────────────────────────────────────┐
    │ 河工大天气          10月23日 周五   │
    │                                     │
    │ ┌─────────────┬─────────────────┐  │
    │ │ 莲花街校区   │ 嵩山路校区       │  │
    │ │  18°         │  19°             │  │
    │ │  多云        │  晴              │  │
    │ │  12° ~ 22°   │  13° ~ 23°       │  │
    │ │  湿度 62%    │  湿度 58%        │  │
    │ │  风 12km/h   │  风 9km/h        │  │
    │ └─────────────┴─────────────────┘  │
    │                                     │
    │ 穿衣：早晚凉，加件外套              │
    │ 数据：open-meteo 公开接口           │
    └────────────────────────────────────┘

新闻卡：

    ┌────────────────────────────────────┐
    │ 河工大新闻          10月23日 周五   │
    │                                     │
    │ 1. 学校召开2026年秋季学期工作会议    │
    │ 2. 关于开展2026年秋季学期期中教学... │
    │ 3. 我校学子在全国大学生数学建模竞赛.. │
    │ ...                                 │
    │                                     │
    │ 只列标题，链接发 /新闻 看           │
    └────────────────────────────────────┘

## 失败怎么画

**不画「暂无数据」**。抓不到就在卡片里写清是哪一类失败（连不上 / 对面拒绝 / 回了网页），
和文字版一个口径 —— 图只是换了个壳，说法不能变。

## 依赖

PIL。没有就返回 None，调用方退回文字（和 `device_card` 一个约定）。
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

try:
    from PIL import Image, ImageDraw, ImageFont
except Exception:                       # noqa: BLE001
    Image = None


#: 当前配色模式（由调用方 `set_mode()` 设置；画每张卡前都会重新应用一次）
_MODE = "auto"


def set_mode(mode: str = "auto") -> None:
    """设置日间/夜间（"auto" | "day" | "night"，也认中文）；下次画图时生效。"""
    global _MODE
    _MODE = str(mode or "auto")


def _apply_theme() -> None:
    """按 cardstyle 的配色重绑本模块的颜色常量；cardstyle 不在就保持原样（不报错）。"""
    try:
        import cardstyle as cs
        th = cs.theme(_MODE)
    except Exception:  # noqa: BLE001
        return
    mapping = {
        "BG": th["bg"], "CARD": th["card"], "FG": th["fg"], "INK": th["fg"],
        "DIM": th["dim"], "SUB": th["dim"], "ACCENT": th["accent"],
        "LINE": th["line"], "GREEN": th["ok"], "RED": th["bad"],
        "WARN": th["warn"], "PILL": th["pill_bg"],
    }
    g = globals()
    for k, v in mapping.items():
        if k in g:
            g[k] = v


_FONTS = (
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
)

BG = (247, 249, 252)
CARD = (255, 255, 255)
INK = (32, 36, 44)
INK2 = (110, 118, 132)
LINE = (228, 232, 240)
ACCENT = (46, 118, 232)
WARN = (200, 90, 60)

_cache: dict = {}


def _font(size: int):
    """按字号取字体。

    **强制用 BASIC 排版引擎** —— 服务器上 Pillow 编译时带了 Raqm，
    默认会走 `raqm_layout()`。那是给阿拉伯/印度语系用的复杂文字排版，
    中文混着全角标点、`|`、`（）` 时会直接抛 `raqm_layout() failed.`，
    整张卡画不出来（2026-10-23 服务器实测）。

    BASIC 就是「一个字符挨一个字符排」，中英文都对，也不需要 Raqm。
    """
    if size in _cache:
        return _cache[size]
    f = None
    for p in _FONTS:
        if os.path.exists(p):
            try:
                try:
                    f = ImageFont.truetype(
                        p, size, layout_engine=ImageFont.Layout.BASIC
                    )
                except (AttributeError, TypeError, ValueError):
                    # 老版本 Pillow 没有 Layout 枚举，退普通调用
                    f = ImageFont.truetype(p, size)
                break
            except Exception:           # noqa: BLE001
                continue
    _cache[size] = f
    return f

def available() -> bool:
    if Image is None:
        return False
    return _font(20) is not None


#: 「看起来是空白、但不是普通空格」的字符。
#:
#: 它们都不在任何中文/西文字体的字形表里，PIL 会画成方框（`☒`）。
#: `\x00-\x1f` 那个范围管不到它们 —— 它们在 Unicode 的更高区段。
_INVISIBLE = (
    "\u200b"   # 零宽空格
    "\u200c"   # 零宽非连接符
    "\u200d"   # 零宽连接符
    "\u200e"   # 从左到右标记
    "\u200f"   # 从右到左标记
    "\u2060"   # 词连接符
    "\ufeff"   # BOM / 零宽不换行空格
    "\u00a0"   # 不换行空格（NBSP）
    "\u3000"   # 全角空格（换成普通空格更省宽度）
)


def sanitize(text) -> str:
    """清掉会让 PIL 画方框的字符。

    顺序很重要：**先替换成普通空格，再清控制符** ——
    全角空格要先变成 ASCII 空格，不然会被后面的 `strip()` 一起带走却没留出空隙。
    """
    s = str(text or "")
    # 零宽类：直接删（它们本来就不占位）
    for ch in ("\u200b", "\u200c", "\u200d", "\u200e", "\u200f", "\u2060", "\ufeff"):
        s = s.replace(ch, "")
    # 空白类：换成普通空格
    s = s.replace("\u00a0", " ").replace("\u3000", " ")
    # 控制字符
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s)
    # 连续空格压成一个
    s = re.sub(r" {2,}", " ", s)
    return s.strip()


#: 标题尾部常见的日期。官网列表页常把日期写在同一个 `<a>` 里。
_DATE_TAIL = (
    re.compile(r"\s*\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?\s*$"),
    re.compile(r"\s*\d{4}-\d{2}-\d{2}\s*$"),
    re.compile(r"\s*\d{1,2}-\d{1,2}\s*$"),
    re.compile(r"\s*\d{4}年\s*$"),
)


def strip_date(title: str) -> str:
    """把标题尾部的日期剔掉。

    **只在剔完还剩 ≥6 个字时才剔** —— 万一真有个标题叫「2026年10月21日」，
    剔完就空了，那不如留着。这里跟 `main.py` 的 `_title_clean` 同一套规则，
    两处都做是为了「谁先拿到标题谁负责清」。
    """
    s = sanitize(title)
    if not s:
        return s
    for pat in _DATE_TAIL:
        t2 = pat.sub("", s).strip()
        if t2 != s and len(t2) >= 6:
            return t2
    return s


def _tw(draw, text, font):
    """量文字宽度。

    **优先用 `textlength()`** —— 它在 PIL 8.0+ 一直有，返回的就是渲染宽度。

    原来的写法是 `textbbox(...)` 优先、`textsize(...)` 兜底，但 **PIL 10.0 把
    `textsize` 删了**，而 `textbbox` 在某些字体/空串组合下也会抛 —— 两个都挂，
    异常直接冒到调用方，表现就是「画卡失败」（2026-10-23 服务器上实测）。

    这里三层兜底，最后一层回 0：**量不出宽度不该让整张卡画不出来**。
    """
    s = "" if text is None else str(text)
    if not s:
        return 0
    if draw is None:
        return 0
    try:
        return int(draw.textlength(s, font=font))
    except Exception:                   # noqa: BLE001
        pass
    try:
        box = draw.textbbox((0, 0), s, font=font)
        return int(box[2] - box[0])
    except Exception:                   # noqa: BLE001
        pass
    try:
        return int(draw.textsize(s, font=font)[0])   # 老 PIL 才有
    except Exception:                   # noqa: BLE001
        return 0

def _wrap(draw, text, font, max_w):
    """按像素宽度折行。中文没有空格，只能一个字一个字量。"""
    out, cur = [], ""
    for ch in sanitize(text):
        if _tw(draw, cur + ch, font) <= max_w:
            cur += ch
        else:
            if cur:
                out.append(cur)
            cur = ch
    if cur:
        out.append(cur)
    return out or [""]


def _save(img, out_dir, prefix):
    base = out_dir or os.path.join(os.path.dirname(os.path.abspath(__file__)), "img")
    try:
        Path(base).mkdir(parents=True, exist_ok=True)
        path = os.path.join(base, "%s_%d.png" % (prefix, int(time.time() * 1000)))
        img.save(path, "PNG")
        return path
    except Exception:                   # noqa: BLE001
        return None


def render_weather_card(day_text: str, campuses: list, advice: str,
                        travel: str = "", festivals: list = None,
                        footer: str = "", out_dir: str = ""):
    """画天气卡。

    @param campuses `[(校区名, 温度, 天气描述, 区间, 湿度, 风速), ...]`，
                    某一项是 `None` 表示那个校区没拿到，第二项放失败原因
    @return 图片路径；画不出来回 None
    """
    _apply_theme()   # 日间/夜间配色在每次画图前重新应用
    if not available():
        return None

    W = 760
    PAD = 24
    f_title = _font(28)
    f_day = _font(20)
    f_name = _font(21)
    f_temp = _font(52)
    f_desc = _font(22)
    f_meta = _font(18)
    f_foot = _font(17)

    n = max(1, len(campuses))
    col_w = (W - PAD * 2 - 16 * (n - 1)) // n
    box_h = 232

    festivals = festivals or []
    extra_h = 0
    if festivals:
        extra_h += 34
    if advice:
        extra_h += 28
    if travel:
        extra_h += 28
    H = PAD + 72 + box_h + 24 + extra_h + (44 if footer else 0) + PAD
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)

    # 头
    d.text((PAD, PAD), "河工大天气", font=f_title, fill=INK)
    dw = _tw(d, sanitize(day_text), f_day)
    d.text((W - PAD - dw, PAD + 10), sanitize(day_text)[:24], font=f_day, fill=INK2)

    # 各校区
    y = PAD + 72
    for i, c in enumerate(campuses):
        x = PAD + i * (col_w + 16)
        d.rounded_rectangle([x, y, x + col_w, y + box_h],
                            radius=14, fill=CARD, outline=LINE, width=1)
        name = c[0] if isinstance(c, (list, tuple)) else str(c)
        d.text((x + 14, y + 12), sanitize(name)[:12], font=f_name, fill=INK)

        if len(c) < 3 or c[1] is None:
            # 没拿到 —— **写清原因，不写「暂无数据」**
            reason = c[2] if len(c) > 2 else "没拿到"
            lines = _wrap(d, sanitize(reason), f_meta, col_w - 28)
            yy = y + 50
            for ln in lines[:5]:
                d.text((x + 14, yy), ln, font=f_meta, fill=WARN)
                yy += 22
            continue

        _, temp, desc, rng, hum, wind = (list(c) + [None] * 6)[:6]
        d.text((x + 14, y + 44), sanitize(str(temp)), font=f_temp, fill=ACCENT)
        d.text((x + 14, y + 108), sanitize(str(desc))[:10], font=f_desc, fill=INK)
        if rng:
            d.text((x + 14, y + 144), sanitize(str(rng))[:16], font=f_meta, fill=INK2)
        if hum:
            d.text((x + 14, y + 170), "湿度 " + sanitize(str(hum))[:8], font=f_meta, fill=INK2)
        if wind:
            d.text((x + 14, y + 192), "风 " + sanitize(str(wind))[:10], font=f_meta, fill=INK2)

    # 节日 / 穿衣 / 出行
    y2 = PAD + 72 + box_h + 14

    if festivals:
        # 节日单独一行、用主色 —— 这是「今天是什么日子」，比天气更该被看见
        txt = "今天是 " + "、".join(sanitize(x) for x in festivals[:3])
        d.text((PAD, y2), txt, font=f_name, fill=ACCENT)
        y2 += 34

    if advice:
        d.text((PAD, y2), "穿衣", font=f_meta, fill=INK2)
        for i, ln in enumerate(_wrap(d, sanitize(advice), f_meta, W - PAD * 2 - 44)[:2]):
            d.text((PAD + 44, y2 + i * 22), ln, font=f_meta, fill=INK)
        y2 += 28

    if travel:
        d.text((PAD, y2), "出行", font=f_meta, fill=INK2)
        for i, ln in enumerate(_wrap(d, sanitize(travel), f_meta, W - PAD * 2 - 44)[:2]):
            d.text((PAD + 44, y2 + i * 22), ln, font=f_meta, fill=INK)

    if footer:
        fy = H - PAD - 24
        for i, ln in enumerate(_wrap(d, sanitize(footer), f_foot, W - PAD * 2)[:2]):
            d.text((PAD, fy + i * 20), ln, font=f_foot, fill=INK2)

    return _save(img, out_dir, "weather")


def render_news_card(day_text: str, titles: list, err: str = "",
                     footer: str = "", out_dir: str = ""):
    """画新闻卡（只列标题）。

    @param titles 标题列表
    @param err 抓取失败时放原因（有 err 就忽略 titles）
    """
    _apply_theme()   # 日间/夜间配色在每次画图前重新应用
    if not available():
        return None

    W = 760
    PAD = 24
    f_title = _font(28)
    f_day = _font(20)
    f_item = _font(21)
    f_foot = _font(17)

    show = titles[:6] if not err else []
    H = PAD + 72 + (len(show) * 46 if show else 70) + (56 if footer or err else 0) + PAD
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)

    d.text((PAD, PAD), "河工大新闻", font=f_title, fill=INK)
    dw = _tw(d, sanitize(day_text), f_day)
    d.text((W - PAD - dw, PAD + 10), sanitize(day_text)[:24], font=f_day, fill=INK2)

    y = PAD + 72
    if err:
        for i, ln in enumerate(_wrap(d, "这次没抓到 —— " + sanitize(err), f_item, W - PAD * 2)[:3]):
            d.text((PAD, y + i * 26), ln, font=f_item, fill=WARN)
    elif not show:
        d.text((PAD, y), "这次没抓到标题。", font=f_item, fill=WARN)
    else:
        for i, t in enumerate(show, 1):
            clean = strip_date(t)
            txt = "%d. %s" % (i, clean)
            # 折行按**序号之后的宽度**算：`4. ` 占的那几个字不再参与
            prefix = "%d. " % i
            pw = _tw(d, prefix, f_item)
            body_lines = _wrap(d, clean, f_item, W - PAD * 2 - pw)
            d.text((PAD, y), prefix, font=f_item, fill=INK)
            d.text((PAD + pw, y), body_lines[0], font=f_item, fill=INK)
            # 第二行从序号之后对齐 —— 和第一行的正文起点在同一竖线
            if len(body_lines) > 1:
                d.text((PAD + pw, y + 26), body_lines[1], font=f_item, fill=INK)
            y += 46 if len(body_lines) == 1 else 64

    if footer:
        fy = H - PAD - 22
        d.text((PAD, fy), sanitize(footer)[:60], font=f_foot, fill=INK2)

    return _save(img, out_dir, "news")
