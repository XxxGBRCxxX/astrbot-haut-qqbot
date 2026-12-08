"""狐友查信息（AstrBot 插件）：/狐友查信息 <userId|链接>

数据来自本机 huyou-node 面板的 GET /api/user/info?uid=…：
  userId / 昵称 / 性别 / 地区 / 头像 / 简介 / 标签 / 注册时间 / 粉丝 / 关注 / 访客 / 徽章数

没有参数 = 查面板当前绑定的账号（自己）。
"""
import asyncio
import base64
import re
import time
from urllib.parse import quote, unquote
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

try:
    from astrbot.api.event import GreedyStr  # type: ignore
except Exception:
    try:
        from astrbot.core.star.filter.command import GreedyStr  # type: ignore
    except Exception:
        GreedyStr = str

import aiohttp

PLUGIN_DIR = Path(__file__).resolve().parent
TMP_DIR = PLUGIN_DIR / "data" / "tmp"

USAGE = (
    "用法：\n"
    "/狐友查信息 <userId|昵称|主页链接|h5分享链接>  查资料（出图）\n"
    "/狐友查信息 <id> 头像            只要头像图\n"
    "/狐友查信息                          查面板绑定的账号（自己）\n"
    "例：/狐友查信息 XxxGBRCxxX    /狐友查信息 1489887875880401664\n"
    "（也可以写 /狐友信息）"
)

UID_RE = re.compile(r"(\d{6,})")


FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
]


def _rest(event, *cmds) -> str:
    """拿「命令之后」的整段文字（保留内部空格）。

    部分 AstrBot 版本里 `GreedyStr` 只给第一个词，`/狐友查信息 <ID> 头像` 会把「头像」吃掉。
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



def _font(size):
    from PIL import ImageFont
    for p in FONT_CANDIDATES:
        try:
            return ImageFont.truetype(p, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _wrap(d, text, font, max_w):
    out, line = [], ""
    for ch in str(text):
        if d.textlength(line + ch, font=font) <= max_w:
            line += ch
        else:
            out.append(line)
            line = ch
    if line:
        out.append(line)
    return out


def _render_card(title, rows, avatar_path=None):
    """把资料画成一张 PNG；没 Pillow / 没字体就回 None（调用方退文字）。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    try:
        W, PAD = 720, 24
        f_title, f_body, f_small = _font(32), _font(24), _font(20)
        tmp = Image.new("RGB", (10, 10))
        dd = ImageDraw.Draw(tmp)
        lines = []
        for r in rows:
            lines.extend(_wrap(dd, r, f_body, W - PAD * 2))
        H = PAD * 2 + 44 + len(lines) * 34
        img = Image.new("RGB", (W, max(H, 200)), (250, 250, 252))
        d = ImageDraw.Draw(img)
        d.rectangle([0, 0, W, 6], fill=(230, 90, 110))
        x = PAD
        if avatar_path:
            try:
                av = Image.open(avatar_path).convert("RGB").resize((96, 96))
                img.paste(av, (PAD, PAD + 34))
                x = PAD + 116
            except Exception:
                x = PAD
        d.text((x, PAD), title, font=f_title, fill=(30, 30, 40))
        y = PAD + 44 + (96 if avatar_path else 0)
        for ln in lines:
            d.text((PAD, y), ln, font=f_body, fill=(60, 60, 70))
            y += 34
        d.text((PAD, max(y + 6, H - 30)), "狐友 · huyou-node", font=f_small, fill=(150, 150, 160))
        TMP_DIR.mkdir(parents=True, exist_ok=True)
        out = TMP_DIR / ("info-%d.png" % int(time.time() * 1000))
        img.save(out, "PNG")
        return str(out)
    except Exception:
        return None



B64_RE = re.compile(r"(?:/profile/|[?&]uid=)([A-Za-z0-9_=%\-]+)")


def _b64_uid(v: str) -> str:
    """狐友 h5 分享链接里的 uid 是 base64（如 MTQ2...--），解出来才是数字 ID。"""
    s2 = unquote(v or "").strip().rstrip("-").replace("-", "+").replace("_", "/")
    s2 += "=" * (-len(s2) % 4)
    try:
        raw = base64.b64decode(s2).decode("utf-8", "ignore")
    except Exception:
        return ""
    return raw if re.fullmatch(r"\d{6,}", raw) else ""


def _uid_of(text: str) -> str:
    t = (text or "").strip()
    if not t:
        return ""
    if re.fullmatch(r"\d{6,}", t):
        return t
    m = B64_RE.search(t)
    if m:
        u = _b64_uid(m.group(1))
        if u:
            return u
    m = UID_RE.search(t)
    return m.group(1) if m else ""


def _clean_tmp(days: int = 1) -> int:
    n = 0
    if not TMP_DIR.is_dir():
        return 0
    cutoff = time.time() - days * 86400
    for f in TMP_DIR.glob("*"):
        try:
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink()
                n += 1
        except Exception:
            pass
    return n


@register("astrbot_plugin_huyou_info", "HAUT Vibe Coding Group.", "狐友查信息：ID/地区/标签/头像/简介", "1.0.0")
class HuyouInfoPlugin(Star):
    def __init__(self, context: Context, config=None, *args, **kwargs):
        super().__init__(context)
        self.config = config if isinstance(config, dict) else {}
        self.base = str(self.config.get("base_url") or "http://127.0.0.1:8899").rstrip("/")
        self.token = str(self.config.get("token") or "")
        _clean_tmp(1)

    def _bases(self):
        """配置地址优先；连不上再试本机 8899（同一台机器时最稳）。"""
        out = [self.base]
        local = "http://127.0.0.1:8899"
        if local not in out:
            out.append(local)
        good = getattr(self, "_good_base", "")
        if good in out:
            out.remove(good)
            out.insert(0, good)
        return out

    async def _get(self, path: str):
        last = None
        for base in self._bases():
            url = base + path + (("&" if "?" in path else "?") + "token=" + self.token if self.token else "")
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
                    async with s.get(url) as r:
                        if r.status != 200:
                            raise RuntimeError("HTTP %s" % r.status)
                        self._good_base = base
                        if "/avatar" in path:
                            return await r.read()
                        return await r.json()
            except Exception as e:
                last = "%s -> %s" % (base, e)
        raise RuntimeError("面板连不上（试过 %s）：%s\n检查：① 面板实际端口（settings.server.port，默认 8899）② 云安全组 ③ 两台机器时 127.0.0.1 不可用" % ("、".join(self._bases()), last))

    async def _avatar(self, url: str):
        if not url:
            return None
        try:
            TMP_DIR.mkdir(parents=True, exist_ok=True)
            p = TMP_DIR / ("avatar-%d.jpg" % int(time.time() * 1000))
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
                async with s.get(url) as r:
                    if r.status != 200:
                        return None
                    data = await r.read()
            p.write_bytes(data)
            return str(p) if len(data) > 1024 else None
        except Exception as e:
            logger.info("[huyou_info] 头像下载失败：%s" % e)
            return None

    def _lines(self, d: dict) -> str:
        sex = {1: "男", 2: "女"}.get(int(d.get("sex") or 0), "未设置")
        rows = [
            "狐友资料 · %s" % (d.get("userName") or "（没名字）"),
            "ID：%s" % d.get("userId", ""),
            "地区：%s" % (d.get("region") or "未公开"),
            "性别：%s" % sex,
            "标签：%s" % ("、".join(d.get("tags") or []) or "没有标签"),
            "简介：%s" % ((d.get("description") or "").strip() or "（空）"),
            "注册：%s" % (d.get("registration") or "未知"),
            "粉丝 %d · 关注 %d · 访客 %d" % (int(d.get("followers") or 0), int(d.get("follows") or 0), int(d.get("visitors") or 0)),
        ]
        if d.get("badges"):
            rows.append("徽章：%d 枚" % int(d.get("badges")))
        if d.get("authenticated"):
            rows.append("校园认证：已认证")
        return "\n".join(rows)

    @filter.command("狐友查信息")
    async def info_cmd(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        """狐友查信息 <userId|链接>；不带参数查自己"""
        text = _rest(event, "狐友查信息", "狐友信息") or str(arg or "").strip()
        if text in ("帮助", "help", "?", "？"):
            yield event.plain_result(USAGE)
            return
        # 「头像」模式：只要头像图
        want_avatar = text.endswith("头像")
        if want_avatar:
            text = text[:-2].strip()
        uid = _uid_of(text)
        # 不是 ID / 链接 → 当昵称找人
        if text and not uid:
            try:
                f = await self._get("/api/user/find?name=" + quote(text))
            except Exception as e:
                yield event.plain_result("查昵称失败：%s" % e)
                return
            if not f.get("ok"):
                yield event.plain_result("查昵称失败：%s" % (f.get("error") or "接口没回数据"))
                return
            items = f.get("items") or []
            if not items:
                yield event.plain_result("没找到「%s」：%s\n（可以直接发 ID 或主页链接，例：/狐友查信息 1489887875880401664）" % (text, f.get("note") or "最近扫过的圈子和评论里没有这个名字"))
                return
            if len(items) == 1:
                uid = items[0]["userId"]
            else:
                lines = ["找到 %d 个「%s」：" % (len(items), text)]
                for i, it in enumerate(items[:10], 1):
                    lines.append("%d. %s（%s）· %s" % (i, it.get("userName"), it.get("userId"), it.get("source") or ""))
                lines.append("")
                lines.append("再看详细：/狐友查信息 <上面对应的 ID>")
                yield event.plain_result("\n".join(lines))
                return
        try:
            d = await self._get("/api/user/info" + (("?uid=" + uid) if uid else ""))
        except Exception as e:
            yield event.plain_result("查不到：%s（检查面板 base_url/token 是否正确、huyou-node 是否在跑）" % e)
            return
        if not d.get("ok"):
            yield event.plain_result("查不到这个人：%s" % (d.get("error") or "接口没回数据"))
            return
        if want_avatar:
            try:
                png = await self._get("/api/user/avatar" + (("?uid=" + uid) if uid else ""))
                TMP_DIR.mkdir(parents=True, exist_ok=True)
                p = TMP_DIR / ("avatar-only-%d.jpg" % int(time.time() * 1000))
                p.write_bytes(png) if isinstance(png, (bytes, bytearray)) else None
                if p.exists() and p.stat().st_size > 1024:
                    yield event.image_result(str(p))
                else:
                    yield event.plain_result("没拿到头像。")
            except Exception as e:
                yield event.plain_result("没拿到头像：%s" % e)
            return
        avatar_path = await self._avatar(d.get("avatarHd") or d.get("avatar"))
        card = _render_card(d.get("userName") or "狐友资料", self._lines(d).split("\n")[1:], avatar_path)
        if card:
            yield event.image_result(card)
            return
        yield event.plain_result(self._lines(d))
        if avatar_path:
            yield event.image_result(avatar_path)

    @filter.command("狐友信息")
    async def info_alias(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        async for r in self.info_cmd(event, arg):
            yield r
