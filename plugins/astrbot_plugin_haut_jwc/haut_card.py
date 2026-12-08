"""查询结果卡片渲染：圆角头像 + 圆角信息卡。

为什么单独一个模块：教务助手和平台插件都要画，但两边是独立插件目录，
所以放在 jwc 插件里，平台插件按路径 import（它已经在 import jwc_client 了）。

## 设计取舍

- **头像**：`q1.qlogo.cn/g?b=qq&nk=<qq>&s=100`（公开接口，不需要登录）。
  拿不到就画一个首字母圆（不阻塞、不报错、不假装是头像）。
- **圆角**：头像是正圆（QQ 头像的视觉习惯），卡片 16px 圆角，卡片外面不加阴影
  （深色群里阴影看不见，白底反而显脏）。
- **字体**：按平台顺序找中文字体；一个都找不到就**不画字**、返回 None，
  由调用方退回纯文本（宁可没图，也不出一堆方块）。
- **尺寸**：宽 720（手机上一眼能看清），高度按行数算，最多 20 行。
"""

import io
import os
import shutil
import time

try:
    import aiohttp
except Exception:
    aiohttp = None
import re
from pathlib import Path

try:
    from PIL import Image, ImageDraw, ImageFont
    PIL_OK = True
except Exception:
    PIL_OK = False

FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/simhei.ttf",
]

SAFE_MAP = {
    "✅": "", "☑": "", "✔": "", "❎": "×", "❌": "×", "✘": "×", "⛔": "×",
    "⚠️": "！", "⚠": "！", "❗": "！", "❕": "！",
    "🔴": "●", "🟢": "●", "🔵": "●", "⭐": "★", "✨": "",
    "→": "->", "←": "<-", "≤": "<=", "≥": ">=",
}

EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0000FE0F\U0001F1E6-\U0001F1FF]")


def clean(text) -> str:
    """把字体里没有的 emoji 换掉：宁可少一个图标，也不要画成豆腐块。"""
    t = str(text or "")
    for k, v in SAFE_MAP.items():
        t = t.replace(k, v)
    t = EMOJI_RE.sub("", t)
    return " ".join(t.split()) if t.strip() else ""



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


W = 720
PAD = 28
AVATAR = 96
RADIUS = 16
BG = (255, 255, 255)
FG = (32, 33, 36)
SUB = (110, 112, 118)
ACCENT = (10, 132, 255)
LINE_GAP = 34


def _font(size: int):
    for path in FONT_CANDIDATES:
        try:
            if os.path.exists(path):
                return ImageFont.truetype(path, size)
        except Exception:
            continue
    return None


def circular_avatar(data: bytes, size: int = AVATAR):
    """把任意图片裁成圆形；失败回 None。"""
    if not PIL_OK or not data:
        return None
    try:
        im = Image.open(io.BytesIO(data)).convert("RGBA")
        side = min(im.size)
        left = (im.width - side) // 2
        top = (im.height - side) // 2
        im = im.crop((left, top, left + side, top + side)).resize((size, size), Image.LANCZOS)
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, size, size), fill=255)
        out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        out.paste(im, (0, 0), mask)
        return out
    except Exception:
        return None


def fallback_avatar(letter: str, size: int = AVATAR):
    """没网/取不到头像时画一个底色圆 + 首字。"""
    if not PIL_OK:
        return None
    try:
        im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        d.ellipse((0, 0, size, size), fill=(96, 122, 176, 255))
        text = clean(letter)[:1] or "?"
        f = _font(int(size * 0.42))
        if f:
            # anchor="mm" 是文字正中心，比手算 bbox 稳（中日韩字形的 bbox 常带偏移）
            try:
                d.text((size / 2, size / 2), text, font=f, fill=(255, 255, 255), anchor="mm")
            except Exception:
                box = d.textbbox((0, 0), text, font=f)
                d.text(((size - (box[2] - box[0])) / 2 - box[0],
                        (size - (box[3] - box[1])) / 2 - box[1]), text, font=f, fill=(255, 255, 255))
        return im
    except Exception:
        return None


MODE_TEXT = "纯文字"
MODE_PLAIN = "纯文本图片"
MODE_AVATAR = "带头像图片"
MODES = (MODE_TEXT, MODE_PLAIN, MODE_AVATAR)
DEFAULT_MODE = MODE_AVATAR

SETTINGS_FILE = Path(__file__).resolve().parent.parent.parent / "haut_display.json"


def load_mode() -> str:
    """全局显示模式（owner 设置一次，所有勾图的地方都跟着变）。"""
    try:
        import json
        d = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        m = str(d.get("mode") or "")
        return m if m in MODES else DEFAULT_MODE
    except Exception:
        return DEFAULT_MODE


def save_mode(mode: str) -> bool:
    if mode not in MODES:
        return False
    try:
        import json
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps({"mode": mode}, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
        return True
    except Exception:
        return False


def _wrap(d, text, font, max_w, max_lines=2):
    """按像素宽度断行：中文按字断，最多 max_lines 行，超出加「…」。"""
    text = clean(text)
    if not text:
        return [""]
    try:
        width = d.textlength
    except Exception:
        def width(t, font=None):
            box = d.textbbox((0, 0), t, font=font)
            return box[2] - box[0]
    lines, cur = [], ""
    for ch in text:
        trial = cur + ch
        if width(trial, font=font) <= max_w:
            cur = trial
        else:
            lines.append(cur)
            cur = ch
            if len(lines) >= max_lines:
                break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    used = sum(len(x) for x in lines)
    if used < len(text) and lines:
        lines[-1] = lines[-1][:-1] + "…"
    return lines or [""]


DISK_MIN_MB = 20
KEEP_TMP = 40


def _disk_ok(path) -> bool:
    try:
        return shutil.disk_usage(str(path)).free / (1024 * 1024) >= DISK_MIN_MB
    except Exception:
        return True


def _prune(out_dir, keep=KEEP_TMP):
    try:
        files = sorted(out_dir.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        for f in files[keep:]:
            f.unlink(missing_ok=True)
    except Exception:
        pass


def _write_png(img, out_dir, name):
    """落盘 + 清缓存；磁盘满时回 None（调用方退文字），绝不抛 ENOSPC 把整条链打挂。"""
    if not _disk_ok(out_dir):
        return None
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / name
        img.convert("RGB").save(path, "PNG")
        _prune(out_dir)
        return path
    except OSError:
        return None


def render_card(nick: str, title: str, lines, avatar: bytes = b"", accent_first: bool = True,
                with_avatar: bool = True):
    """画一张卡：头像 + 昵称 + 标题 + 若干行（长文本自动换行）。

    行元素：字符串 / ("h", 分组) / ("cmd", 命令) / ("sub", 说明) / ("sub2", 缩进说明) / ("kv", 键, 值)
    画不出来（没 Pillow / 没中文字体）返回 None，调用方退回纯文本。
    """
    _apply_theme()   # 日间/夜间配色在每次画图前重新应用
    if not PIL_OK:
        return None
    f_nick = _font(30)
    f_title = _font(26)
    f_body = _font(24)
    f_small = _font(20)
    if not (f_nick and f_body):
        return None

    rows = list(lines or [])[:220] or ["（无内容）"]
    draw_nick = bool(clean(nick))
    header_h = (AVATAR + 18) if with_avatar else \
        ((36 if draw_nick else 0) + (30 if title else 0) + 14)
    text_x = PAD + (AVATAR + 18 if with_avatar else 0)
    text_w = W - PAD - text_x
    body_w = W - PAD * 2

    # 先量一遍：算出每行要几行文字、总高
    probe = Image.new("RGBA", (8, 8))
    pd = ImageDraw.Draw(probe)
    plan = []
    for item in rows:
        if isinstance(item, (tuple, list)) and item:
            kind = item[0]
            if kind == "h":
                plan.append(("h", _wrap(pd, item[1], f_title, text_w, 2)))
            elif kind == "cmd":
                plan.append(("cmd", _wrap(pd, item[1], f_body, body_w - 14, 2)))
            elif kind in ("sub", "sub2"):
                plan.append((kind, _wrap(pd, item[1], f_small, body_w - (26 if kind == "sub2" else 0), 2)))
            elif kind == "kv" and len(item) >= 3:
                plan.append(("kv", (clean(item[1])[:20], _wrap(pd, item[2], f_body, text_w - 130, 2))))
            else:
                plan.append(("body", _wrap(pd, item[0] if isinstance(item, (tuple, list)) else item,
                                           f_body, body_w, 2)))
        else:
            plan.append(("body", _wrap(pd, item, f_body, body_w, 2)))

    total = PAD + header_h + 10 + PAD
    for kind, payload in plan:
        if kind == "h":
            total += 34 * max(1, len(payload)) + 8
        elif kind == "kv":
            total += LINE_GAP * max(1, len(payload[1]))
        else:
            total += LINE_GAP * max(1, len(payload))
    img = Image.new("RGBA", (W, total), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, W - 1, total - 1), radius=RADIUS, fill=BG)

    # 头像
    if with_avatar:
        av = circular_avatar(avatar) or fallback_avatar(nick or "?")
        if av is not None:
            img.paste(av, (PAD, PAD), av)
            d.ellipse((PAD - 1, PAD - 1, PAD + AVATAR, PAD + AVATAR),
                      outline=(228, 231, 236), width=1)

    # 昵称 / 标题
    y = PAD + 6 if with_avatar else PAD
    if with_avatar or draw_nick:
        d.text((text_x, y), clean(nick) or "同学", font=f_nick, fill=FG)
        y += 36
    if title:
        d.text((text_x, y), clean(title)[:26], font=f_title, fill=ACCENT)
        y += 30

    # 正文
    y = PAD + header_h
    for kind, payload in plan:
        if kind == "h":
            y += 8
            d.rounded_rectangle((PAD, y + 4, PAD + 5, y + 26), radius=2, fill=ACCENT)
            for ln in payload:
                d.text((PAD + 14, y), ln, font=f_title, fill=ACCENT)
                y += 34
            continue
        if kind == "kv":
            key, vals = payload
            d.text((PAD, y), key, font=f_body, fill=SUB)
            for ln in vals:
                box = d.textbbox((0, 0), ln, font=f_body)
                d.text((W - PAD - (box[2] - box[0]), y), ln, font=f_body, fill=FG)
                y += LINE_GAP
            continue
        if kind == "cmd":
            for i, ln in enumerate(payload):
                d.text((PAD + 14, y), ln, font=f_body, fill=(20, 20, 22))
                if i == len(payload) - 1:
                    box = d.textbbox((0, 0), ln, font=f_body)
                    d.line((PAD + 14, y + 30, PAD + 14 + (box[2] - box[0]), y + 30),
                           fill=(228, 231, 236), width=1)
                y += LINE_GAP
            continue
        if kind == "sub2":
            for ln in payload:
                d.text((PAD + 26, y), ln, font=f_small, fill=SUB)
                y += LINE_GAP
            continue
        if kind == "sub":
            for ln in payload:
                d.text((PAD, y), ln, font=f_small, fill=SUB)
                y += LINE_GAP
            continue
        for ln in payload:
            d.text((PAD, y), ln, font=f_body, fill=FG)
            y += LINE_GAP

    import tempfile
    out_dir = Path(os.environ.get("HAUT_CARD_DIR") or tempfile.gettempdir()) / "haut_cards"
    return _write_png(img, out_dir, "card-%d-%d.png" % (int(__import__("time").time() * 1000) % 100000, os.getpid()))


def render_sections(title: str, sections, nick: str = "", with_avatar: bool = False,
                    footer: str = ""):
    """把 [(分组名, [(命令, 说明), ...])] 画成一张「文字图片」。

    命令占一行、说明缩进一行 —— 和 QQ 里的排版一致，窄屏也不会错位。
    """
    _apply_theme()   # 日间/夜间配色在每次画图前重新应用
    rows = []
    dropped = 0
    for name, items in sections:
        if dropped:
            dropped += 2 * len(items)
            continue
        rows.append(("h", name))
        for c, d in items:
            if len(rows) >= 70:          # 一张图最多 70 行，再多就提示用分组看
                dropped += 1
                continue
            rows.append(("cmd", c))
            if str(d or "").strip():
                rows.append(("sub2", d))
    if dropped:
        rows.append(("sub", "…还有 %d 条，用 /HAUT <分组> 看对应分组。" % dropped))
    if footer:
        rows.append(("sub", footer))
    return render_card(nick, title, rows, b"", True, with_avatar)

def render_chart(title: str, points, unit: str = "", footer: str = "", nick: str = ""):
    """折线图：points = [(标签, 数值), ...]（最多 12 个点）。

    自绘（不引 matplotlib）：坐标轴 + 网格 + 折线 + 圆点 + 数值标注。
    """
    _apply_theme()   # 日间/夜间配色在每次画图前重新应用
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
    left, right, top, bottom = 62, W - PAD, 104, 96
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
        d.text((PAD - 6, gy - 10), "%.0f" % (vmax - span * k / 4), font=f_small,
               fill=SUB, anchor="ra")
    # 折线
    coords = [xy(i, v) for i, (_, v) in enumerate(pts)]
    if len(coords) > 1:
        d.line(coords, fill=ACCENT, width=3, joint="curve")
    for (x, y), (label, v) in zip(coords, pts):
        d.ellipse((x - 4, y - 4, x + 4, y + 4), fill=ACCENT)
        d.text((x, y - 16), ("%g" % v), font=f_small, fill=(32, 33, 36), anchor="mb")
        d.text((x, top + CH_H + 10), label[-5:], font=f_small, fill=SUB, anchor="ma")

    if unit:
        d.text((left, top - 30), unit, font=f_small, fill=SUB)
    if footer:
        d.text((PAD, h - PAD - 6), clean(footer)[:52], font=f_small, fill=SUB)

    import tempfile
    out_dir = Path(os.environ.get("HAUT_CARD_DIR") or tempfile.gettempdir()) / "haut_cards"
    return _write_png(img, out_dir, "chart-%d-%d.png" % (int(__import__("time").time() * 1000) % 100000, os.getpid()))

AVATAR_DIR = Path(os.environ.get("HAUT_AVATAR_DIR") or (Path(__file__).resolve().parent / "data" / "avatars"))
AVATAR_URLS = (
    "https://q1.qlogo.cn/g?b=qq&nk=%s&s=160",
    "https://q2.qlogo.cn/g?b=qq&nk=%s&s=160",
    "https://q.qlogo.cn/headimg_dl?dst_uin=%s&spec=160&img_type=jpg",
    "https://q4.qlogo.cn/g?b=qq&nk=%s&s=160",
)


async def fetch_avatar(session, qq: str, timeout: int = 6) -> bytes:
    """取 QQ 头像：先读磁盘缓存（7 天），再依次试 4 个域名。

    以前这里是空的（只有注释），调用方 `hc.fetch_avatar(...)` 抛异常被吞掉 → 头像永远是首字母圆。
    现在：多域名兜底 + 落盘缓存，取到一次能顶 7 天。
    """
    qq = str(qq or "").strip()
    if not qq.isdigit() or session is None:
        return b""
    cache = AVATAR_DIR / ("%s.img" % qq)
    try:
        if cache.exists() and (time.time() - cache.stat().st_mtime) < 7 * 86400:
            data = cache.read_bytes()
            if len(data) > 600:
                return data
    except Exception:
        pass
    for tpl in AVATAR_URLS:
        try:
            async with session.get(tpl % qq, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                if r.status == 200:
                    data = await r.read()
                    if data and len(data) > 600:
                        try:
                            AVATAR_DIR.mkdir(parents=True, exist_ok=True)
                            cache.write_bytes(data)
                        except OSError:
                            pass  # 头像缓存写不进就不缓存，不影响这一次
                        except Exception:
                            pass
                        return data
        except Exception:
            continue
    return b""
