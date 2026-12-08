"""折线图渲染（平台插件自带，不依赖教务助手的 haut_card）。

为什么单独一份：之前 /查水电 图 调的是 `haut_card.render_chart`，
但 haut_card 住在**教务助手**插件里——只升级平台插件时就会报
`module 'haut_card_xxx' has no attribute 'render_chart'`。
图表这种小功能不该跨插件依赖，复制一份（30 行）更稳。
"""

import io
import os
import re
import time
from pathlib import Path

try:
    from PIL import Image, ImageDraw, ImageFont
    PIL_OK = True
except Exception:
    PIL_OK = False

FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]
W = 720
PAD = 28
RADIUS = 16
BG = (255, 255, 255)
SUB = (110, 112, 118)
ACCENT = (10, 132, 255)


def _font(size: int):
    for path in FONT_CANDIDATES:
        try:
            if os.path.exists(path):
                return ImageFont.truetype(path, size)
        except Exception:
            continue
    return None


def clean(text) -> str:
    t = str(text or "")
    t = re.sub("[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0000FE0F]", "", t)
    return " ".join(t.split())


def render_chart(title: str, points, unit: str = "", footer: str = "", nick: str = ""):
    """折线图：points = [(标签, 数值), ...]（最多 12 个点）。

    自绘（不引 matplotlib）：坐标轴 + 网格 + 折线 + 圆点 + 数值标注。
    """
    if not PIL_OK:
        return None
    f_title = _font(26)
    f_body = _font(22)
    f_small = _font(18)
    if not (f_title and f_body):
        return None

    pts = [(str(a), float(b)) for a, b in (points or []) if b is not None][:12]
    if not pts:
        return None

    CH_H = 300
    left, right, top, bottom = 96, W - PAD, 112, 96
    h = top + CH_H + bottom
    img = Image.new("RGBA", (W, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, W - 1, h - 1), radius=RADIUS, fill=BG)

    # 标题
    d.text((PAD, PAD), clean(title)[:26], font=f_title, fill=ACCENT)
    if nick:
        d.text((W - PAD - 150, PAD + 6), clean(nick)[:12], font=f_small, fill=SUB)

    vals = [v for _, v in pts]
    vmax = max(vals) or 1.0
    vmin = min(0.0, min(vals))
    span = (vmax - vmin) or 1.0
    plot_w = right - left
    plot_h = top + CH_H - top

    def xy(i, v):
        x = left + (plot_w * i / max(1, len(pts) - 1))
        y = top + CH_H - (v - vmin) / span * plot_h
        return x, y

    # 网格 + y 轴刻度
    for k in range(5):
        gy = top + CH_H * k / 4
        d.line((left, gy, right, gy), fill=(238, 240, 244), width=1)
        d.text((left - 10, gy), "%.0f" % (vmax - span * k / 4), font=f_small,
               fill=SUB, anchor="rm")
    # 折线
    coords = [xy(i, v) for i, (_, v) in enumerate(pts)]
    if len(coords) > 1:
        d.line(coords, fill=ACCENT, width=3, joint="curve")
    last_x = -999
    for (x, y), (label, v) in zip(coords, pts):
        d.ellipse((x - 4, y - 4, x + 4, y + 4), fill=ACCENT)
        if x - last_x >= 46:                      # 点太密就不标数值，免得叠成一团
            d.text((x, y - 16), ("%g" % v), font=f_small, fill=(32, 33, 36), anchor="mb")
            last_x = x
        short = label if len(label) <= 7 else label[-7:]
        d.text((x, top + CH_H + 10), short, font=f_small, fill=SUB, anchor="ma")

    if unit:
        d.text((PAD, PAD + 38), unit, font=f_small, fill=SUB)
    if footer:
        d.text((PAD, h - PAD - 6), clean(footer)[:52], font=f_small, fill=SUB)

    import tempfile
    out_dir = Path(os.environ.get("HAUT_CARD_DIR") or tempfile.gettempdir()) / "haut_cards"
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        out_dir = Path(tempfile.gettempdir())
    path = out_dir / ("chart-%d-%d.png" % (int(__import__("time").time() * 1000) % 100000, os.getpid()))
    img.convert("RGB").save(path, "PNG")
    return path
