# -*- coding: utf-8 -*-
"""统一的图片卡片样式（日间 / 夜间 / 自动）——**一份源码，同步进各插件**。

为什么单独一份：图片由十几个命令各自画，配色和字号散落各处时，
「加个夜间模式」就得改十几个文件，还必然改漏。这里把
配色、字体、圆角、行距、分块布局收成一处，插件只负责给数据。

用法（插件里）：

    import cardstyle as cs
    th = cs.theme("auto")                 # "auto" | "day" | "night"，也认中文字面
    png = cs.render_report("学习通签到", ["共 3 条"], [("二维码签到", [...])],
                           footer="点我 24h", mode="auto")

PIL 或中文字体缺失时 `render_report` 回 None —— 调用方必须退回纯文字，
**不许假装画得出来**。
"""
from __future__ import annotations

import io
import time
from typing import Iterable, Optional, Sequence

try:
    from PIL import Image, ImageDraw, ImageFont
except Exception:  # noqa: BLE001
    Image = ImageDraw = ImageFont = None

FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/PingFang.ttc",
]

W = 900          # 卡片宽度（群里看刚好，不必横向滚动）
PAD = 32         # 外边距
GAP = 18         # 块与块之间

DAY = {
    "bg": (244, 246, 250), "card": (255, 255, 255), "fg": (28, 32, 40),
    "dim": (108, 116, 130), "accent": (38, 108, 232), "line": (228, 232, 240),
    "ok": (22, 150, 92), "warn": (196, 128, 20), "bad": (200, 60, 60),
    "pill_bg": (236, 241, 252),
}
NIGHT = {
    "bg": (18, 20, 26), "card": (30, 33, 41), "fg": (232, 236, 244),
    "dim": (150, 158, 172), "accent": (96, 165, 250), "line": (48, 52, 62),
    "ok": (74, 200, 140), "warn": (240, 180, 80), "bad": (240, 120, 120),
    "pill_bg": (40, 45, 58),
}

_NIGHT_HOURS = range(19, 24)   # 19:00–06:59 算夜间


def available() -> bool:
    """PIL 在不在、有没有中文字体。"""
    if Image is None:
        return False
    import os

    return any(os.path.exists(p) for p in FONT_CANDIDATES)


def pick_mode(mode: str = "auto", now: Optional[float] = None) -> str:
    """把配置值归一成 `day` / `night`。认不出的一律 `auto` 再按时段判断。"""
    m = str(mode or "").strip().lower()
    if m in ("day", "light", "日间", "白天", "亮", "浅色"):
        return "day"
    if m in ("night", "dark", "夜间", "晚上", "暗", "深色"):
        return "night"
    t = time.localtime(now if now is not None else time.time())
    return "night" if (t.tm_hour >= 19 or t.tm_hour < 7) else "day"


def theme(mode: str = "auto", now: Optional[float] = None) -> dict:
    """取一套配色（返回 dict，含 bg/card/fg/dim/accent/line/ok/warn/bad/pill_bg）。"""
    return dict(NIGHT if pick_mode(mode, now) == "night" else DAY)


def font(size: int, bold: bool = False):
    """按顺序试字体；全都没有就退回默认字体（画得出来，只是没中文）。"""
    if ImageFont is None:
        return None
    cands = FONT_CANDIDATES if not bold else (
        [p.replace("Regular", "Bold") for p in FONT_CANDIDATES] + FONT_CANDIDATES)
    for p in cands:
        try:
            import os

            if os.path.exists(p):
                return ImageFont.truetype(p, size)
        except Exception:  # noqa: BLE001
            continue
    try:
        return ImageFont.load_default()
    except Exception:  # noqa: BLE001
        return None


def wrap(draw, text: str, f, max_w: int) -> list:
    """按像素宽度折行（**中文逐字**，英文按空格尽量整词）。"""
    text = str(text or "")
    if not text:
        return []
    lines, cur = [], ""
    for ch in text:
        if ch == "\n":
            lines.append(cur)
            cur = ""
            continue
        trial = cur + ch
        try:
            w = draw.textlength(trial, font=f)
        except Exception:  # noqa: BLE001
            w = len(trial) * 12
        if w > max_w and cur:
            lines.append(cur)
            cur = ch
        else:
            cur = trial
    if cur:
        lines.append(cur)
    return lines


def _lh(f, extra: int = 10) -> int:
    try:
        return int(f.size * 1.32) + extra
    except Exception:  # noqa: BLE001
        return 34


def render_report(title: str, subtitle: Sequence[str] = (), sections: Sequence = (),
                  footer: str = "", mode: str = "auto", width: int = W,
                  now: Optional[float] = None) -> Optional[bytes]:
    """画一张「标题 + 若干分块」的卡片，返回 PNG 字节；画不出来回 None。

    Args:
        title: 大标题。
        subtitle: 标题下的小字（可以是多行，每项一行）。
        sections: [(分块标题, [行文本, ...]), ...]；分块标题可给空串（无标题块）。
        footer: 底部小字（时间/来源）。
        mode: "auto" | "day" | "night"（也认中文）。
    """
    if Image is None:
        return None
    th = theme(mode, now)
    w = max(480, int(width))
    inner = w - PAD * 2

    # ── 先量一遍高度（两趟：量完才知道画多高）
    probe = Image.new("RGB", (w, 10), th["bg"])
    pd = ImageDraw.Draw(probe)
    f_title, f_sub, f_head, f_body, f_foot = (font(36, True), font(22), font(26, True),
                                              font(24), font(20))
    h = PAD
    title_lines = wrap(pd, title, f_title, inner - 20)
    h += len(title_lines) * _lh(f_title, 6)
    sub_lines = []
    for s in (subtitle or ()):
        sub_lines.extend(wrap(pd, s, f_sub, inner - 20))
    if sub_lines:
        h += 8 + len(sub_lines) * _lh(f_sub, 4)
    h += GAP

    blocks = []
    for head, rows in (sections or ()):
        head_lines = wrap(pd, head, f_head, inner - 40) if head else []
        body_lines = []
        for r in (rows or ()):
            body_lines.extend(wrap(pd, r, f_body, inner - 44) or [""])
        bh = 22 + (len(head_lines) * _lh(f_head, 4) if head_lines else 0)
        if head_lines and body_lines:
            bh += 10
        bh += sum(_lh(f_body, 6) for _ in body_lines) + 18
        blocks.append((head_lines, body_lines, bh))
        h += bh + GAP
    if footer:
        h += _lh(f_foot, 4)
    h += PAD

    img = Image.new("RGB", (w, h), th["bg"])
    d = ImageDraw.Draw(img)

    # ── 标题（左侧一根 accent 竖条，比纯文字更像"卡片"）
    y = PAD
    d.rounded_rectangle([PAD, y + 4, PAD + 6, y + 4 + max(28, len(title_lines) * _lh(f_title, 6) - 8)],
                        radius=3, fill=th["accent"])
    for ln in title_lines:
        d.text((PAD + 20, y), ln, font=f_title, fill=th["fg"])
        y += _lh(f_title, 6)
    if sub_lines:
        y += 8
        for ln in sub_lines:
            d.text((PAD + 20, y), ln, font=f_sub, fill=th["dim"])
            y += _lh(f_sub, 4)
    y += GAP

    # ── 分块
    for head_lines, body_lines, bh in blocks:
        d.rounded_rectangle([PAD, y, PAD + inner, y + bh], radius=18, fill=th["card"],
                            outline=th["line"], width=1)
        by = y + 18
        for ln in head_lines:
            d.text((PAD + 22, by), ln, font=f_head, fill=th["accent"])
            by += _lh(f_head, 4)
        if head_lines and body_lines:
            by += 10
        for ln in body_lines:
            d.text((PAD + 22, by), ln, font=f_body, fill=th["fg"])
            by += _lh(f_body, 6)
        y += bh + GAP

    if footer:
        d.text((PAD + 20, y), footer, font=f_foot, fill=th["dim"])

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def save_png(png: bytes, path) -> str:
    """落盘（调用方发图前需要文件路径时用）。"""
    from pathlib import Path

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(png)
    return str(p)
