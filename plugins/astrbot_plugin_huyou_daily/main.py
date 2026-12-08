"""狐友日报（AstrBot 插件）：今日热门 / 周报推送。

数据来自本机的「狐友运营」Node 面板（huyou-node）：
  GET /api/hot/today?token=…      今日热门帖子（带原帖图片）
  GET /api/weekly/preview?token=… 本周周报正文
  GET /api/weekly/card.png?token= 本周周报卡片（PNG）

指令：
  /狐友热门            发今日热门（最多 5 条 + 原帖图）
  /狐友周报            发本周周报（卡片图 + 正文）
  /狐友播报 开|关       开关每天定点的热门推送（push_umo 必须配）
  /狐友状态            看配置与最近一次推送
"""
import asyncio
import json
import re
import time
from datetime import datetime
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

try:
    from astrbot.api.message_components import Plain
except Exception:
    try:
        from astrbot.core.message.components import Plain  # type: ignore
    except Exception:
        Plain = None

try:
    from astrbot.api.message_components import Image as CImage
except Exception:
    try:
        from astrbot.core.message.components import Image as CImage  # type: ignore
    except Exception:
        CImage = None

try:
    from astrbot.api.event import MessageChain
except Exception:
    try:
        from astrbot.core.message.message_event_result import MessageChain  # type: ignore
    except Exception:
        MessageChain = None

import aiohttp

PLUGIN_DIR = Path(__file__).resolve().parent
TMP_DIR = PLUGIN_DIR / "data" / "tmp"
STATE_FILE = PLUGIN_DIR / "data" / "state.json"


def _load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as e:
        # 半截文件（以前非原子写，进程被杀就会留一个）→ 改名留档再当空处理，
        # 别让「读不出来」变成「今天再推一遍」的唯一原因
        try:
            STATE_FILE.replace(STATE_FILE.with_name(STATE_FILE.name + ".bad-%d" % int(time.time())))
        except Exception:
            pass
        logger.warning("[huyou_daily] 状态文件读不出来（%s: %s），已留档并重新开始" % (type(e).__name__, e))
        return {}


def _save_state(d: dict) -> None:
    """原子写：先写临时文件再 replace。以前直接 write_text，被 kill 就是半个 JSON。"""
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(STATE_FILE)
    except OSError:
        pass


#: 本进程里已经占过的「日期+种类」：同进程多实例 / 多循环共享
_PUSH_DONE = set()
#: 到点之后多久之内还算能补推（重启 / 休眠错过那一小时）
PUSH_LATE_HOURS = 6


def _claim(kind: str) -> bool:
    """同一天同一件事只做一次：内存集合 + 磁盘占位（`open(..., 'x')` 是原子的）。

    以前只有 `self.state["last_hot_day"]`，那是**实例内存里的副本**：插件重载出来的新实例
    读到的还是昨天的值，而旧实例的循环没被取消（这个插件那时没有 terminate）⇒ 一天两份。
    """
    day = datetime.now().strftime("%Y-%m-%d")
    key = kind + ":" + day
    if key in _PUSH_DONE:
        return False
    _PUSH_DONE.add(key)
    lock = STATE_FILE.parent / ("push-%s-%s.lock" % (kind, day))
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "x", encoding="utf-8") as f:
            f.write(str(int(time.time())))
    except FileExistsError:
        logger.info("[huyou_daily] 今天的 %s 已经推过（占位 %s 在）" % (kind, lock.name))
        return False
    except Exception as e:
        # 建不了占位就别推：宁可少一条，也不要每个小时多一条
        logger.warning("[huyou_daily] 建不了占位 %s（%s: %s），这次不推" % (lock.name, type(e).__name__, e))
        return False
    if len(_PUSH_DONE) > 40:
        _PUSH_DONE.clear()
        _PUSH_DONE.add(key)
    return True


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




FONT_CANDIDATES = [
    str(Path(__file__).parent / "NotoSansSC-Regular.otf"),
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
]


_FONT_CACHE = {}


def _find_cjk_font():
    """找一个能显示中文的字体文件：先常见路径，再扫字体目录（服务器经常只装了 Noto/文泉驿）。"""
    if _FONT_CACHE.get("path"):
        return _FONT_CACHE["path"]
    import glob
    cands = list(FONT_CANDIDATES)
    for pat in ("/usr/share/fonts/**/*NotoSansCJK*", "/usr/share/fonts/**/*NotoSansSC*",
                "/usr/share/fonts/**/*SourceHanSans*", "/usr/share/fonts/**/*wqy*",
                "/usr/share/fonts/**/*DroidSansFallback*", "/usr/share/fonts/**/*uming*",
                "/usr/share/fonts/**/*simhei*", "/usr/share/fonts/**/*msyh*",
                "C:/Windows/Fonts/*.ttc", "C:/Windows/Fonts/*.ttf"):
        cands.extend(glob.glob(pat, recursive=True))
    for p in cands:
        try:
            from PIL import ImageFont
            ImageFont.truetype(p, 20)
            _FONT_CACHE["path"] = p
            return p
        except Exception:
            continue
    return ""


def _font(size):
    from PIL import ImageFont
    p = _find_cjk_font()
    if p:
        try:
            return ImageFont.truetype(p, size)
        except Exception:
            pass
    return ImageFont.load_default()


def _render_hot_card(items):
    """今日热门排行卡：左「名次. 作者：内容」，右「N 浏览 / N 评」，右对齐；不显示日期。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    try:
        W, PAD, LH = 940, 26, 40
        f_title, f_body, f_small = _font(32), _font(22), _font(19)
        img = Image.new("RGB", (W, PAD * 2 + 56 + LH * len(items) + 24), (255, 255, 255))
        d = ImageDraw.Draw(img)
        d.text((PAD, PAD), "狐友今日热门（按浏览）", font=f_title, fill=(35, 35, 45))
        y = PAD + 56
        for i, it in enumerate(items, 1):
            author = str(it.get("author") or "匿名")
            text = (it.get("content") or "").replace("\n", " ")
            stats = "%d 浏览 / %d 评" % (int(it.get("exposure") or 0), int(it.get("comments") or 0))
            right_w = d.textlength(stats, font=f_small) + 16
            left_max = W - PAD * 2 - right_w - 10
            line = "%d. %s：%s" % (i, author, text)
            while line and d.textlength(line, font=f_body) > left_max:
                line = line[:-1]
            if line != "%d. %s：%s" % (i, author, text):
                line = line[:-1] + "…" if len(line) > 2 else line
            d.text((PAD, y), line, font=f_body, fill=(45, 45, 55))
            d.text((W - PAD - d.textlength(stats, font=f_small), y + 3), stats, font=f_small, fill=(150, 120, 60))
            y += LH
        d.text((PAD, y + 8), "狐友 · huyou-node", font=f_small, fill=(165, 165, 175))
        TMP_DIR.mkdir(parents=True, exist_ok=True)
        out = TMP_DIR / ("hot-%d.png" % int(time.time() * 1000))
        img.save(out, "PNG")
        return str(out)
    except Exception:
        return None



def _fmt_time(ts) -> str:
    try:
        from datetime import datetime as _dt
        v = int(ts or 0)
        if v > 10 ** 11:          # 毫秒时间戳
            v = v // 1000
        return _dt.fromtimestamp(v).strftime("%m-%d %H:%M")
    except Exception:
        return ""


def _wrap_text(draw, text, font, width):
    """按像素宽度换行；**先按 \n 切段**（Pillow 的 textlength 量不了多行文本）。"""
    out = []
    for para in str(text).replace("\r", "").split("\n"):
        line = ""
        for ch in para:
            if draw.textlength(line + ch, font=font) <= width:
                line += ch
            else:
                out.append(line)
                line = ch
        out.append(line)
    return out or [""]


def _render_detail_card(d, thumb_path=None, avatar_path=None):
    """单帖详情卡：作者 → 时间/浏览/评论 → 正文 → 帖子图 → 评论。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    try:
        W, PAD = 900, 28
        f_author, f_body, f_small = _font(30), _font(23), _font(19)
        tmp = Image.new("RGB", (10, 10))
        d0 = ImageDraw.Draw(tmp)
        text_w = W - PAD * 2

        author = "作者：%s" % (d.get("author") or "匿名")
        ts = _fmt_time(d.get("time"))
        meta = ("%s · " % ts if ts else "") + "%d 浏览 · %d 评论" % (
            int(d.get("exposure") or 0), int(d.get("commentCount") or 0))
        clines = _wrap_text(d0, d.get("content") or "", f_body, text_w)[:10]
        com_lines = []
        for c in (d.get("comments") or [])[:3]:
            com_lines.extend(_wrap_text(d0, "· %s：%s" % (c.get("nick"), c.get("text")), f_small, text_w)[:2])

        pic = None
        if thumb_path:
            try:
                pic = Image.open(thumb_path).convert("RGB")
                pic.thumbnail((text_w, 460))
            except Exception:
                pic = None

        H = PAD + 44 + 30 + 12 + len(clines) * 32 + (8 if avatar_path else 0)
        if pic:
            H += pic.height + 24
        if com_lines:
            H += 26 + len(com_lines) * 28 + 10
        H += 40
        img = Image.new("RGB", (W, max(H, 320)), (250, 250, 252))
        dr = ImageDraw.Draw(img)
        dr.rectangle([0, 0, W, 8], fill=(230, 90, 110))

        y = PAD
        text_x = PAD
        if avatar_path:
            try:
                av = Image.open(avatar_path).convert("RGB").resize((64, 64))
                mask = Image.new("L", (64, 64), 0)
                ImageDraw.Draw(mask).ellipse((0, 0, 63, 63), fill=255)
                img.paste(av, (PAD, y + 2), mask)
                text_x = PAD + 78
            except Exception:
                text_x = PAD
        dr.text((text_x, y), author, font=f_author, fill=(30, 30, 40)); y += 44
        dr.text((text_x, y), meta, font=f_small, fill=(150, 120, 60)); y += 30 + 12
        for ln in clines:
            dr.text((PAD, y), ln, font=f_body, fill=(60, 60, 70)); y += 32
        if pic:
            img.paste(pic, (PAD, y + 12))
            y += pic.height + 24
            dr.rectangle([PAD, y - 12, W - PAD, y - 11], fill=(235, 235, 240))
        if com_lines:
            dr.text((PAD, y), "评论：", font=f_small, fill=(120, 120, 130)); y += 26
            for ln in com_lines:
                dr.text((PAD, y), ln, font=f_small, fill=(100, 100, 110)); y += 28
        dr.text((PAD, max(y + 8, H - 30)), "狐友 · huyou-node", font=f_small, fill=(165, 165, 175))

        TMP_DIR.mkdir(parents=True, exist_ok=True)
        out = TMP_DIR / ("hot-detail-%d.png" % int(time.time() * 1000))
        img.save(out, "PNG")
        return str(out)
    except Exception:
        return None


@register("astrbot_plugin_huyou_daily", "HAUT Vibe Coding Group.", "狐友日报：今日热门 / 周报推送", "1.0.1")
class HuyouDailyPlugin(Star):
    def __init__(self, context: Context, config=None, *args, **kwargs):
        super().__init__(context)
        self.config = config if isinstance(config, dict) else {}
        self.base = str(self.config.get("base_url") or "http://127.0.0.1:8899").rstrip("/")
        self.token = str(self.config.get("token") or "")
        self.push_umo = str(self.config.get("push_umo") or "")
        self.push_hour = int(self.config.get("push_hour") or 8)
        self.weekly_push = bool(self.config.get("weekly_push", True))
        self.state = _load_state()
        _clean_tmp(1)
        self._task = None
        try:
            old = getattr(self, "_task", None)
            if old is not None and not old.done():
                old.cancel()
            self._task = asyncio.get_event_loop().create_task(self._push_loop())
        except Exception as e:
            logger.warning("[huyou_daily] 定时任务没起来：%s" % e)

    async def terminate(self):
        """插件卸载 / 热重载时把推送循环取消掉。

        以前没有这个方法：每重载一次就多一个 `while True`，各自到点各推一份 ——
        与校园助手「同一天 2–4 份播报」是同一个病。
        """
        task = getattr(self, "_task", None)
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.info("[huyou_daily] 停推送循环时出了点小状况：%s: %s" % (type(e).__name__, e))
        logger.info("[huyou_daily] 推送循环已停")

    def _bases(self):
        """配置的地址优先；连不上再试本机 127.0.0.1:8787（同一台机器时最稳）。"""
        out = [self.base]
        local = "http://127.0.0.1:8899"
        if local not in out:
            out.append(local)
        good = getattr(self, "_good_base", "")
        if good in out:
            out.remove(good)
            out.insert(0, good)
        return out

    async def _fetch(self, path: str, timeout: int = 30):
        last = None
        for base in self._bases():
            url = base + path + (("&" if "?" in path else "?") + "token=" + self.token if self.token else "")
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
                    async with s.get(url) as r:
                        if r.status != 200:
                            raise RuntimeError("HTTP %s" % r.status)
                        self._good_base = base
                        if path.endswith(".png"):
                            return await r.read()
                        return await r.json()
            except Exception as e:
                last = "%s -> %s" % (base, e)
                continue
        raise RuntimeError("面板连不上（试过 %s）：%s\n检查：① 面板实际端口（settings.server.port，默认 8899）② 云安全组是否放行 ③ 两台机器时 127.0.0.1 不可用，base_url 要写公网 IP" % ("、".join(self._bases()), last))

    async def _post_json(self, path: str, body: dict):
        last = None
        for base in self._bases():
            url = base + path + ("?token=" + self.token if self.token else "")
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
                    async with s.post(url, json=body) as r:
                        if r.status != 200:
                            raise RuntimeError("HTTP %s" % r.status)
                        self._good_base = base
                        return await r.json()
            except Exception as e:
                last = e
        raise RuntimeError(str(last))

    async def _get_json(self, path: str):
        return await self._fetch(path, 30)

    async def _get_bytes(self, path: str):
        return await self._fetch(path, 60)

    async def _save_url(self, url: str, name: str):
        try:
            TMP_DIR.mkdir(parents=True, exist_ok=True)
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
                async with s.get(url) as r:
                    if r.status != 200:
                        return None
                    data = await r.read()
            p = TMP_DIR / name
            p.write_bytes(data)
            return str(p) if len(data) > 1024 else None
        except Exception as e:
            logger.info("[huyou_daily] 下图失败：%s" % e)
            return None

    @staticmethod
    def _fmt_ts(ts) -> str:
        try:
            from datetime import datetime as _dt
            v = int(ts or 0)
            if v > 10 ** 11:
                v = v // 1000
            return _dt.fromtimestamp(v).strftime("%m-%d %H:%M")
        except Exception:
            return ""

    @classmethod
    def _hot_line(cls, i, it) -> str:
        return "%d. %s：%s（%d 浏览 / %d 评）" % (
            i, it.get("author") or "匿名",
            (it.get("content") or "").replace("\n", " ")[:70],
            int(it.get("exposure") or 0), int(it.get("comments") or 0))

    @staticmethod
    def _hot_text(items) -> str:
        lines = ["狐友今日热门（按浏览）"]
        for i, it in enumerate(items, 1):
            lines.append(HuyouDailyPlugin._hot_line(i, it))
        return "\n".join(lines)

    @filter.command("狐友热门")
    async def hot_cmd(self, event: AstrMessageEvent, arg: str = ""):
        try:
            d = await self._get_json("/api/hot/today")
        except Exception as e:
            yield event.plain_result("拿不到狐友热门：%s（检查 base_url / token / 面板是否在跑）" % e)
            return
        items = (d.get("items") or [])[:10]
        self._last_hot = items
        # /狐友热门 3 → 看第 3 条详情
        key = (arg or "").strip()
        if key.isdigit():
            idx = int(key) - 1
            if not (0 <= idx < len(items)):
                yield event.plain_result("只有 %d 条，序号 1–%d。" % (len(items), len(items)))
                return
            fid = str(items[idx].get("feedId") or "")
            try:
                det = await self._get_json("/api/hot/item?feedId=" + fid)
            except Exception as e:
                yield event.plain_result("查详情失败：%s" % e)
                return
            if not det.get("ok"):
                yield event.plain_result("查详情失败：%s" % (det.get("error") or "接口没回数据"))
                return
            thumb = None
            for u in (det.get("images") or [])[:1]:
                thumb = await self._save_url(u, "detail-%d.jpg" % int(time.time()))
                break
            av = None
            if det.get("avatar"):
                av = await self._save_url(det.get("avatar"), "avatar-%d.jpg" % int(time.time()))
            card = _render_detail_card(det, thumb, av)
            if card:
                yield event.image_result(card)
            else:
                _ts = self._fmt_ts(det.get("time"))
                lines = ["【%s】%s" % (det.get("author"), det.get("content")),
                         ("%s · " % _ts if _ts else "") + "%d 浏览 · %d 评论" % (int(det.get("exposure") or 0), int(det.get("commentCount") or 0))]
                for c in (det.get("comments") or [])[:3]:
                    lines.append("· %s：%s" % (c.get("nick"), c.get("text")))
                yield event.plain_result("\n".join(lines))
            return
        if not items:
            yield event.plain_result("今天还没抓到热门（面板那边可能没启动调度）。")
            return
        # 只发一张排行图片卡（不再逐条发 10 条消息）
        card = _render_hot_card(items)
        if card:
            yield event.image_result(card)
            return
        # 没 Pillow / 没中文字体：整段文字一次发完，也是一条消息
        lines = ["狐友今日热门（按浏览）"]
        for i, it in enumerate(items, 1):
            lines.append(self._hot_line(i, it))
        yield event.plain_result("\n".join(lines))

    @filter.command("狐友周报")
    async def weekly_cmd(self, event: AstrMessageEvent):
        try:
            d = await self._get_json("/api/weekly/preview?refresh=1")
        except Exception as e:
            yield event.plain_result("拿不到周报：%s" % e)
            return
        try:
            png = await self._get_bytes("/api/weekly/card.png")
            TMP_DIR.mkdir(parents=True, exist_ok=True)
            p = TMP_DIR / ("weekly-%d.png" % int(time.time()))
            p.write_bytes(png)
            if len(png) > 1024:
                yield event.image_result(str(p))
        except Exception as e:
            logger.info("[huyou_daily] 周报图没发出去：%s" % e)
        head = d.get("header") or ""
        name = str(self.config.get("account_name") or "").strip()
        if name and head:
            head = "账号：" + name + ("（" + str((d.get("account") or {}).get("userId") or "") + "）" if (d.get("account") or {}).get("userId") else "")
        yield event.plain_result(((head + "\n\n") if head else "") + (d.get("text") or "（周报是空的）"))

    @filter.command("表情包")
    async def sticker_cmd(self, event: AstrMessageEvent, arg: str = ""):
        """从本地表情库挑一张发出来：/表情包 [关键词]（关键词只影响挑图，不影响内容）"""
        try:
            kw = (arg or "").strip()
            png = await self._get_bytes("/api/stickers/pick.png?text=" + kw)
            TMP_DIR.mkdir(parents=True, exist_ok=True)
            p = TMP_DIR / ("sticker-%d.jpg" % int(time.time() * 1000))
            p.write_bytes(png)
            if len(png) > 1024:
                yield event.image_result(str(p))
            else:
                yield event.plain_result("挑到的图是空的，可能表情库有问题。")
        except Exception as e:
            yield event.plain_result("没拿到表情包：%s" % e)

    @filter.command("狐友播报")
    async def toggle_cmd(self, event: AstrMessageEvent, arg: str = ""):
        on = (arg or "").strip() in ("开", "on", "1", "true")
        self.state["push_enabled"] = on
        _save_state(self.state)
        tip = "已开启" if on else "已关闭"
        extra = "" if self.push_umo else "\n（还没配 push_umo，开了也不会自动发；可以先用 /狐友热门 手动看）"
        yield event.plain_result("每日热门播报%s。%s" % (tip, extra))

    @filter.command("狐友状态")
    async def status_cmd(self, event: AstrMessageEvent):
        lines = []
        for base in self._bases():
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as s:
                    async with s.get(base + "/api/ping") as r:
                        j = await r.json()
                lines.append("连通：%s OK（host %s port %s）" % (base, j.get("host"), j.get("port")))
            except Exception as e:
                lines.append("不通：%s （%s）" % (base, e))
        lines.append("")
        lines.extend([
            "面板：%s" % self.base,
            "令牌：%s" % ("已配" if self.token else "没配"),
            "推送目标：%s" % (self.push_umo or "没配（只能手动指令）"),
            "每天 %d 点推热门；周日推周报：%s" % (self.push_hour, "开" if self.weekly_push else "关"),
            "最近热门推送：%s" % (self.state.get("last_hot_day") or "—"),
            "最近周报推送：%s" % (self.state.get("last_weekly_day") or "—"),
        ])
        yield event.plain_result("\n".join(lines))

    async def _send_to(self, umo: str, text: str, image_paths=None) -> bool:
        if not MessageChain:
            return False
        try:
            comps = []
            if Plain is not None:
                comps.append(Plain(text))
            for p in (image_paths or []):
                if CImage is None:
                    continue
                try:
                    comps.append(CImage.fromFileSystem(p))
                except Exception:
                    try:
                        comps.append(CImage(file=p))
                    except Exception:
                        pass
            chain = MessageChain(chain=comps) if comps else MessageChain().message(text)
            return bool(await self.context.send_message(umo, chain))
        except Exception as e:
            logger.warning("[huyou_daily] 发送失败：%s" % e)
            return False

    async def _send(self, text: str, image_paths=None) -> bool:
        if not MessageChain:
            return False
        try:
            comps = []
            if Plain is not None:
                comps.append(Plain(text))
            for p in (image_paths or []):
                if CImage is None:
                    continue
                try:
                    comps.append(CImage.fromFileSystem(p))
                except Exception:
                    try:
                        comps.append(CImage(file=p))
                    except Exception:
                        pass
            chain = MessageChain(chain=comps) if comps else MessageChain().message(text)
            return bool(await self.context.send_message(self.push_umo, chain))
        except Exception as e:
            logger.warning("[huyou_daily] 发送失败：%s" % e)
            return False

    async def _push_hot(self) -> bool:
        try:
            d = await self._get_json("/api/hot/today")
            items = (d.get("items") or [])[:10]
            if not items:
                return False
            imgs = []
            card = _render_hot_card(items)
            if card:
                imgs.append(card)
            for i, it in enumerate(items):
                if len(imgs) >= 3:
                    break
                for u in (it.get("images") or [])[:1]:
                    p = await self._save_url(u, "push-%d-%d.jpg" % (int(time.time()), i))
                    if p:
                        imgs.append(p)
                    break
            return await self._send("狐友今日热门（10 条，详见图片）" if card else self._hot_text(items), imgs)
        except Exception as e:
            logger.warning("[huyou_daily] 推热门失败：%s" % e)
            return False

    async def _push_weekly(self) -> bool:
        try:
            d = await self._get_json("/api/weekly/preview?refresh=1")
            png = await self._get_bytes("/api/weekly/card.png")
            TMP_DIR.mkdir(parents=True, exist_ok=True)
            p = TMP_DIR / ("push-weekly-%d.png" % int(time.time()))
            p.write_bytes(png)
            head = d.get("header") or ""
            nm = str(self.config.get("account_name") or "").strip()
            if nm:
                uid = str((d.get("account") or {}).get("userId") or "")
                head = "账号：" + nm + (("（" + uid + "）") if uid else "")
            body = ((head + "\n\n") if head else "") + (d.get("text") or "本周周报")
            return await self._send(body, [str(p)] if len(png) > 1024 else [])
        except Exception as e:
            logger.warning("[huyou_daily] 推周报失败：%s" % e)
            return False

    async def _push_loop(self):
        await asyncio.sleep(20)
        while True:
            try:
                now = datetime.now()
                day = now.strftime("%Y-%m-%d")
                # 每次先读一遍磁盘状态：别的实例/上一次运行刚推过的，这里立刻能看到
                disk = _load_state()
                if disk:
                    self.state = disk
                if self.state.get("push_enabled", True) and self.push_umo:
                    # 「到点后 PUSH_LATE_HOURS 小时内」都算窗口：重启/休眠错过那一小时也补一次
                    late = (now.hour - self.push_hour) % 24
                    in_window = now.hour >= self.push_hour and late <= PUSH_LATE_HOURS
                    if (in_window and self.state.get("last_hot_day") != day
                            and _claim("hot") and await self._push_hot()):
                        self.state["last_hot_day"] = day
                        _save_state(self.state)
                    if (self.weekly_push and now.weekday() == 6 and in_window
                            and self.state.get("last_weekly_day") != day
                            and _claim("weekly") and await self._push_weekly()):
                        self.state["last_weekly_day"] = day
                        _save_state(self.state)
                _clean_tmp(1)
            except Exception as e:
                logger.warning("[huyou_daily] 推送循环出错：%s" % e)
            await asyncio.sleep(300)
