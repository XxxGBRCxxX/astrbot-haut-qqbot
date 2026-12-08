"""点歌插件：网易云搜索 / 语音点歌 / mp3 下载 / 发文件转语音 / owner 登录。

命令：
  /点歌 <关键词|链接|歌曲ID>     搜第一首，发语音（失败退文件/链接）
  /点歌列表 <关键词>             列 5 首（带 ID）
  /点歌下载 <关键词|ID>          发 mp3 文件
  /网易云登录 <MUSIC_U=...>       owner：粘贴 cookie
  /网易云登录 <手机号> <密码>      owner：账号密码登录（可能要验证码）
  /网易云状态                     看是否已登录
  直接发一个音频文件              机器人把它转成语音发回来

实现说明：
  · 网易云接口零依赖（aiohttp）；播放地址用 outer/url，VIP/版权歌会失败并如实说；
  · 语音优先走 OneBot `record` 段（base64），失败退 `upload_group_file` 发文件，再失败给链接；
  · 临时文件放 data/music，启动与每次发送后清理 1 天前的。

v1.3.8（2026-11-11）—— 语音发不出去的真正原因在「选连接」这一层，不在 NapCat：
  · aiocqhttp 1.4.4 的 ApiNotAvailable 只有三个抛出点，全是「没选出可用的 WS 连接」；
    对面的真拒绝是 ActionFailed（带 retcode），对面不回话是 NetworkError。异常文本为空
    的一排 ApiNotAvailable 说明调用根本没送到 NapCat。
  · 所以 `_call` 现在**一定带 self_id**：WebSocketReverseApi 在「给了 self_id 但对不上」时
    直接抛 ApiNotAvailable、不会退回按连接数兜底，因此不带 self_id 反而更不稳。
  · 发送顺序改成 OneBot 直发（带 self_id）在前、AstrBot 组件在后（组件走 send_by_session，
    那条路天生没法带 self_id）。
  · 失败会分类（conn / refused / timeout），并写进 data/capability.json：只有真的被
    NapCat 拒绝（refused）才自动改发卡片，连接问题不许冒充「平台不支持」。
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from pathlib import Path

try:
    from astrbot.api import logger
except Exception:  # 本地调试
    import logging
    logger = logging.getLogger("music_request")

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

try:
    from astrbot.api.event import GreedyStr  # type: ignore
except Exception:
    try:
        from astrbot.core.star.filter.command import GreedyStr  # type: ignore
    except Exception:
        GreedyStr = str

try:
    from astrbot.api.event import MessageChain  # type: ignore
except Exception:
    try:
        from astrbot.core.message.message_event_result import MessageChain  # type: ignore
    except Exception:
        MessageChain = None

try:
    from astrbot.api.message_components import Record, File as FileComp, Plain  # type: ignore
except Exception:
    try:
        from astrbot.core.message.components import Record, File as FileComp, Plain  # type: ignore
    except Exception:
        Record = FileComp = Plain = None

def _load_sibling(name: str):
    """按**文件路径**加载同目录模块（不依赖 sys.path / 包结构）。

    `from .netease import ...` 在包结构不可用时会失败，退路 `import netease` 又要 sys.path；
    两条都断就是面板「加载失败：No module named 'netease'」。按路径加载最稳。
    """
    import importlib.util
    import os
    import sys

    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, name + ".py")
    if not os.path.exists(path):
        raise ModuleNotFoundError("同目录没有 %s.py（包不完整？）：%s" % (name, path))
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return mod


try:                                    # 正常包结构
    from .netease import Netease, song_id_of
except Exception:                        # 包结构不可用 → 按路径加载（最稳）
    _ne = _load_sibling("netease")
    Netease, song_id_of = _ne.Netease, _ne.song_id_of

DATA_DIR = Path(__file__).parent / "data"


def _default_music_dir() -> Path:
    """下载/临时音频放哪儿。

    **别放插件目录里**：AstrBot 更新插件要 `copytree` 备份整个目录再删再搬，
    插件目录里堆着几十 MB 的 mp3 时这一步最容易失败（面板上传就报 500），
    而且多份 mp3 还会被一起备份、一起删。系统临时目录随便丢。
    """
    import tempfile

    return Path(tempfile.gettempdir()) / "haut-music"


MUSIC_DIR = _default_music_dir()
VERSION_STR = "v1.3.18"        # 报错/自检里能看到装的是哪一版
MAX_BYTES = 20 * 1024 * 1024
AUDIO_EXT = (".mp3", ".m4a", ".wav", ".flac", ".ogg", ".aac", ".amr", ".silk")
CAP_FILE = DATA_DIR / "capability.json"

# ── 发送失败的三种真相，别混成一句话
#   conn    = aiocqhttp 这边没选出可用的 WS 连接（ApiNotAvailable，文本通常是空串）
#             → 调用根本没送到 NapCat：修调用/连接，不是「平台不支持」
#   refused = 对面收到了但拒绝（ActionFailed，带 retcode）→ 这才是「发不了」
#   timeout = 对面收下但不回包（NetworkError / 等待超时）
ERR_CONN, ERR_REFUSED, ERR_TIMEOUT, ERR_OTHER = "conn", "refused", "timeout", "other"


def classify_send_error(e) -> tuple[str, str]:
    """把一个发送异常翻成 (种类, 人话)。只看类型名与 retcode，不依赖 aiocqhttp 装着。"""
    name = type(e).__name__
    if name == "ApiNotAvailable":
        return ERR_CONN, "没送到 NapCat（ApiNotAvailable：这条调用没选上 OneBot 连接）"
    if name == "ActionFailed":
        rc = getattr(e, "retcode", None)
        res = getattr(e, "result", None) or {}
        msg = ""
        if isinstance(res, dict):
            msg = str(res.get("message") or res.get("wording") or "")
        return ERR_REFUSED, "NapCat 拒收（retcode=%s%s）" % (rc, (" " + msg[:60]) if msg else "")
    if name in ("NetworkError", "TimeoutError", "CancelledError"):
        return ERR_TIMEOUT, "对面没回包（%s）" % name
    return ERR_OTHER, "%s：%s" % (name, (str(e) or "")[:80])


def _fmt_dur(ms: int) -> str:
    s = int((ms or 0) / 1000)
    return "%d:%02d" % (s // 60, s % 60)


def _clean_tmp(days: int = 1) -> int:
    n = 0
    try:
        cutoff = time.time() - days * 86400
        for f in MUSIC_DIR.glob("*"):
            try:
                if f.is_file() and f.stat().st_mtime < cutoff:
                    f.unlink()
                    n += 1
            except Exception:
                pass
    except Exception:
        pass
    return n



FONT_CANDIDATES = [
    str(Path(__file__).parent / "NotoSansSC-Regular.otf"),
    str(Path(__file__).parent.parent / "astrbot_plugin_huyou_daily" / "NotoSansSC-Regular.otf"),
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
]


def _find_font():
    import glob
    cands = list(FONT_CANDIDATES)
    for pat in ("/usr/share/fonts/**/*NotoSansCJK*", "/usr/share/fonts/**/*wqy*",
                "/usr/share/fonts/**/*SourceHanSans*", "C:/Windows/Fonts/*.ttc"):
        cands.extend(glob.glob(pat, recursive=True))
    for f in cands:
        try:
            from PIL import ImageFont
            ImageFont.truetype(f, 20)
            return f
        except Exception:
            continue
    return ""


def _font(size):
    from PIL import ImageFont
    f = _find_font()
    if f:
        try:
            return ImageFont.truetype(f, size)
        except Exception:
            pass
    return ImageFont.load_default()


def _wrap(draw, text, font, width):
    out, line = [], ""
    for ch in str(text):
        if draw.textlength(line + ch, font=font) <= width:
            line += ch
        else:
            out.append(line)
            line = ch
    if line:
        out.append(line)
    return out or [""]


def _song_list_card(title, songs):
    """候选列表图：序号 / 歌名 / 歌手 / 时长 / ID。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    try:
        W, PAD, LH = 900, 26, 46
        f_t, f_b, f_s = _font(30), _font(22), _font(18)
        img = Image.new("RGB", (W, PAD * 2 + 50 + LH * len(songs)), (252, 252, 254))
        d = ImageDraw.Draw(img)
        d.rectangle([0, 0, W, 7], fill=(220, 45, 60))
        d.text((PAD, PAD), title, font=f_t, fill=(30, 30, 40))
        y = PAD + 50
        for i, s in enumerate(songs, 1):
            line = "%d. %s - %s" % (i, s.get("name"), s.get("artist") or "未知")
            d.text((PAD, y), line[:38], font=f_b, fill=(45, 45, 55))
            meta = "%s · ID %s" % (_fmt_dur(s.get("duration")), s.get("id"))
            d.text((W - PAD - d.textlength(meta, font=f_s), y + 4), meta, font=f_s, fill=(150, 120, 60))
            y += LH
        d.text((PAD, y + 4), "复制 ID → /点歌 <ID>", font=f_s, fill=(160, 160, 170))
        MUSIC_DIR.mkdir(parents=True, exist_ok=True)
        out = MUSIC_DIR / ("list-%d.png" % int(time.time() * 1000))
        img.save(out, "PNG")
        return str(out)
    except Exception:
        return None



_BR_V1L3 = [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320]
_BR_V2L3 = [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160]
_SR = {3: [44100, 48000, 32000], 2: [22050, 24000, 16000], 0: [11025, 12000, 8000]}


def _mp3_trim(path: str, max_sec: int) -> str:
    """纯 Python 按 MP3 帧裁到 max_sec 秒（不依赖 ffmpeg）。失败回空串。"""
    try:
        raw = open(path, "rb").read()
    except Exception:
        return ""
    i, n = 0, len(raw)
    if raw[:3] == b"ID3" and n > 10:
        size = ((raw[6] & 0x7F) << 21) | ((raw[7] & 0x7F) << 14) | ((raw[8] & 0x7F) << 7) | (raw[9] & 0x7F)
        i = 10 + size
    start, total, end = -1, 0.0, None
    while i + 4 <= n:
        if raw[i] != 0xFF or (raw[i + 1] & 0xE0) != 0xE0:
            i += 1
            continue
        b1, b2 = raw[i + 1], raw[i + 2]
        ver = (b1 >> 3) & 0x03
        layer = (b1 >> 1) & 0x03
        br_idx = (b2 >> 4) & 0x0F
        sr_idx = (b2 >> 2) & 0x03
        pad = (b2 >> 1) & 0x01
        if layer != 1 or ver == 1 or br_idx in (0, 15) or sr_idx == 3:
            i += 1
            continue
        sr = _SR[ver][sr_idx]
        br = (_BR_V1L3 if ver == 3 else _BR_V2L3)[br_idx]
        if ver == 3:
            flen, spf = 144 * br * 1000 // sr + pad, 1152
        else:
            flen, spf = 72 * br * 1000 // sr + pad, 576
        if flen <= 4:
            i += 1
            continue
        if start < 0:
            start = i
        total += spf / sr
        i += flen
        if total >= max_sec:
            end = i
            break
    if start < 0 or end is None or end <= start:
        return ""
    out = str(Path(path).with_name(Path(path).stem + "-cut.mp3"))
    with open(out, "wb") as f:
        f.write(raw[start:end])
    return out if os.path.getsize(out) > 1024 else ""


def _song_card(song, note=""):
    """单曲信息图：歌名 / 歌手 / 专辑 / 时长 / ID。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    try:
        W, PAD = 820, 28
        f_t, f_b, f_s = _font(34), _font(22), _font(18)
        lines = [
            "歌手：%s" % (song.get("artist") or "未知"),
            "专辑：%s" % (song.get("album") or "未知"),
            "时长：%s" % _fmt_dur(song.get("duration")),
            "网易云 ID：%s" % song.get("id"),
        ]
        if note:
            lines.append(note)
        tmp = Image.new("RGB", (10, 10))
        d0 = ImageDraw.Draw(tmp)
        wrapped = []
        for ln in lines:
            wrapped.extend(_wrap(d0, ln, f_b, W - PAD * 2))
        H = PAD * 2 + 50 + len(wrapped) * 34 + 20
        img = Image.new("RGB", (W, H), (252, 252, 254))
        d = ImageDraw.Draw(img)
        d.rectangle([0, 0, W, 7], fill=(220, 45, 60))
        d.text((PAD, PAD), song.get("name") or "歌曲", font=f_t, fill=(30, 30, 40))
        y = PAD + 50
        for ln in wrapped:
            d.text((PAD, y), ln, font=f_b, fill=(60, 60, 70))
            y += 34
        MUSIC_DIR.mkdir(parents=True, exist_ok=True)
        out = MUSIC_DIR / ("song-%d.png" % int(time.time() * 1000))
        img.save(out, "PNG")
        return str(out)
    except Exception:
        return None


@register("astrbot_plugin_music_request", "HAUT Vibe Coding Group.",
          "点歌：网易云搜索 / 语音 / mp3 / 文件转语音", "1.3.18")
class MusicRequestPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config = config or {}
        # 允许用配置 music_dir 指定下载目录（留空 = 系统临时目录）
        global MUSIC_DIR
        want = str((self.config or {}).get("music_dir") or "").strip()
        if want:
            try:
                MUSIC_DIR = Path(want)
            except Exception:
                pass
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.warning("[music_request] 建不了数据目录（%s）：%s" % (DATA_DIR, e))
        try:
            MUSIC_DIR.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.warning("[music_request] 下载目录不可用（%s）：%s" % (MUSIC_DIR, e))
        _clean_tmp(1)
        # 老版本把 mp3 存在插件目录里：顺手报一下，方便用户自己清（不替他删）
        try:
            legacy = Path(__file__).parent / "data" / "music"
            if legacy.is_dir():
                n = sum(1 for p in legacy.glob("*") if p.is_file())
                if n:
                    logger.warning("[music_request] 插件目录里还留着 %d 个旧音频（%s）——"
                                   "新版已经改存到 %s，这些可以手动删掉，省得跟着插件一起备份"
                                   % (n, legacy, MUSIC_DIR))
        except Exception:
            pass
        self.api = Netease(cookie=str(self.config.get("cookie") or ""), data_dir=str(DATA_DIR),
                           api_base=str(self.config.get("api_base") or ""),
                           api_backup=self.config.get("api_backup") or [])
        self.owners = [str(x).strip() for x in (self.config.get("owner_ids") or []) if str(x).strip()]
        # /本地点歌 之后 5 分钟内，这个人发的音频才转语音
        self._pending = {}
        self._pick = {}          # uid -> {"songs": [...], "exp": ts}
        self._pending_audio = {}   # uid -> {"path":..., "exp": ts}
        self._plist = {}         # uid -> {"songs": [...], "page": 0, "name": "", "exp": ts}
        self._loop_started = False
        self._cleanup_task = None
        try:
            import asyncio
            self._cleanup_task = asyncio.get_event_loop().create_task(self._cleanup_loop())
            self._loop_started = True
        except Exception:
            pass

    async def terminate(self):
        """插件卸载 / 热重载时把后台任务都停掉（清理循环 + 扫码轮询）。"""
        import asyncio as _a
        tasks = []
        for name in ("_cleanup_task", "_qr_task"):
            tk = getattr(self, name, None)
            if tk is not None and not tk.done():
                tk.cancel()
                tasks.append(tk)
        for tk in tasks:
            try:
                await tk
            except _a.CancelledError:
                pass
            except Exception:
                pass

    # ── 自动清理
    async def _cleanup_loop(self):
        """每 6 小时清一次：音频临时文件超过 1 天就删。"""
        import asyncio
        while True:
            try:
                n = _clean_tmp(1)
                if n:
                    logger.info("[music_request] 自动清理 %d 个临时音频" % n)
            except Exception as e:
                logger.info("[music_request] 清理失败：%s" % e)
            await asyncio.sleep(6 * 3600)

    def _mark_pending(self, event) -> str:
        try:
            uid = str(event.get_sender_id())
        except Exception:
            uid = ""
        if uid:
            self._pending[uid] = time.time() + 300
        return uid

    def _peek_pending(self, event) -> str:
        try:
            uid = str(event.get_sender_id())
        except Exception:
            return ""
        exp = self._pending.get(uid, 0)
        if exp and exp > time.time():
            return uid
        if exp:
            self._pending.pop(uid, None)
        return ""

    def _consume_pending(self, uid: str) -> None:
        if uid:
            self._pending.pop(uid, None)

    # ── 权限
    def _is_owner(self, event: AstrMessageEvent) -> bool:
        try:
            uid = str(event.get_sender_id())
        except Exception:
            uid = ""
        if uid and uid in self.owners:
            return True
        for m in ("is_admin", "is_owner"):
            fn = getattr(event, m, None)
            try:
                if callable(fn) and fn():
                    return True
            except Exception:
                pass
        return not self.owners  # 没配 owner 时不锁死，方便先跑起来

    async def _reply(self, event, text: str) -> bool:
        """保留接口：现在只返回 False，由调用方 yield event.plain_result（最稳）。"""
        return False

    # ── 发送
    def _target(self, event: AstrMessageEvent):
        gid = ""
        try:
            gid = str(getattr(getattr(event, "message_obj", None), "group_id", "") or "")
        except Exception:
            gid = ""
        return ("group", gid) if gid else ("private", "")

    def _self_id_of(self, event) -> str:
        """机器人自己的 QQ 号。aiocqhttp 选连接靠它，缺了就可能被判 ApiNotAvailable。"""
        cands = []
        mo = getattr(event, "message_obj", None)
        if mo is not None:
            cands.append(getattr(mo, "self_id", None))
        for name in ("self_id", "get_self_id"):
            obj = getattr(event, name, None)
            try:
                if callable(obj):
                    obj = obj()
            except Exception:
                obj = None
            cands.append(obj)
        for c in cands:
            if c:
                s = str(c).strip()
                if s and s != "None":
                    return s
        return ""

    async def _call(self, event, action: str, **params):
        """直接调 OneBot。**一定带 self_id**。

        aiocqhttp 的 WebSocketReverseApi.call_action 是 elif 链：给了 self_id 但对不上，
        直接抛 ApiNotAvailable，**不会**再退回「连接数 == 1」那条兜底。所以不带 self_id
        反而更不稳（多条连接时必挂），带上就稳。
        """
        sid = self._self_id_of(event)
        if sid and "self_id" not in params and sid.isdigit():
            params = dict(params)
            params["self_id"] = int(sid)
        bot = getattr(event, "bot", None)
        last = None
        for obj in (bot, getattr(bot, "api", None)):
            if obj is None:
                continue
            for meth in ("call_action", "call_api"):
                fn = getattr(obj, meth, None)
                if not fn:
                    continue
                for style in ("kwargs", "dict"):
                    try:
                        return await (fn(action, **params) if style == "kwargs" else fn(action, params))
                    except TypeError as e:
                        last = e
                        continue
                    except Exception as e:
                        if type(e).__name__ != "ApiNotAvailable":
                            raise
                        # 连接可能正在重连：等半秒再试一次，仍失败就往上抛（调用方按种类兜底）
                        await asyncio.sleep(0.5)
                        return await (fn(action, **params) if style == "kwargs" else fn(action, params))
        raise RuntimeError(str(last or "当前平台不支持 " + action))

    # ── 能力备忘：这条连接对语音/文件是什么态度（只认硬证据）
    def _cap_load(self) -> dict:
        try:
            d = json.loads(CAP_FILE.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _cap_note(self, media: str, verdict: str, why: str = "") -> None:
        d = self._cap_load()
        d[media] = {"verdict": verdict, "why": str(why)[:120], "at": time.time()}
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            tmp = CAP_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
            tmp.replace(CAP_FILE)
        except Exception:
            pass

    def _cap(self, media: str, ttl: float = 6 * 3600) -> dict:
        r = self._cap_load().get(media) or {}
        try:
            if r and (time.time() - float(r.get("at") or 0)) <= ttl:
                return r
        except Exception:
            pass
        return {}

    async def _can_send_record(self, event, gid: str):
        """问 OneBot 能不能发语音：True/False 是明确答复，None 是问不出来（老实现没这 action）。"""
        params = {}
        if gid:
            params["group_id"] = int(gid)
        else:
            try:
                params["user_id"] = int(event.get_sender_id())
            except Exception:
                return None
        try:
            r = await asyncio.wait_for(self._call(event, "can_send_record", **params), timeout=8)
        except Exception:
            return None
        return bool(r.get("yes")) if isinstance(r, dict) and "yes" in r else None

    def _truncate_audio(self, path: str, max_sec: int = 0, max_bytes: int = 0) -> tuple[str, str]:
        """超过时长/大小上限就截断；返回 (新路径, 说明)。没 ffmpeg 时截不了。"""
        import shutil, subprocess
        note = ""
        if not shutil.which("ffmpeg"):
            out0 = path
            note0 = ""
            if max_sec and str(path).lower().endswith(".mp3"):
                cut = _mp3_trim(path, max_sec)
                if cut:
                    out0, note0 = cut, "已截断到 %d 秒（纯 Python 裁帧）" % max_sec
            sz = os.path.getsize(out0) if os.path.isfile(out0) else 0
            if max_bytes and sz > max_bytes:
                if str(out0).lower().endswith(".mp3"):
                    # 继续降时长直到塞进上限
                    sec = max(5, max_sec or 60)
                    while sec > 5 and os.path.getsize(out0) > max_bytes:
                        sec = int(sec * 0.8)
                        c2 = _mp3_trim(path, sec)
                        if not c2:
                            break
                        out0 = c2
                        note0 = "已截断到 %d 秒（纯 Python 裁帧）" % sec
                if os.path.getsize(out0) > max_bytes:
                    return out0, (note0 + "；") if note0 else "文件超过上限，且无法截断"
            return out0, note0
        out = path
        try:
            if max_sec:
                dur = 0.0
                if shutil.which("ffprobe"):
                    try:
                        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                            "-of", "default=nw=1:nk=1", path],
                                           capture_output=True, text=True, timeout=30)
                        dur = float((r.stdout or "0").strip() or 0)
                    except Exception:
                        dur = 0.0
                if dur > max_sec + 1:
                    trimmed = str(Path(path).with_name(Path(path).stem + "-trim.mp3"))
                    subprocess.run(["ffmpeg", "-y", "-t", str(max_sec), "-i", path,
                                    "-vn", "-ar", "44100", "-ac", "2", "-b:a", "96k", trimmed],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180)
                    if os.path.isfile(trimmed) and os.path.getsize(trimmed) > 1024:
                        out = trimmed
                        note = "已截断到 %d 秒" % max_sec
            if max_bytes and os.path.getsize(out) > max_bytes:
                # 再压一次码率
                small = str(Path(out).with_name(Path(out).stem + "-small.mp3"))
                subprocess.run(["ffmpeg", "-y", "-i", out, "-vn", "-b:a", "64k", small],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180)
                if os.path.isfile(small) and os.path.getsize(small) > 1024:
                    out = small
                    note = (note + "；" if note else "") + "已压缩到 %.1fMB 以内" % (max_bytes / 1024 / 1024)
        except Exception:
            pass
        return out, note

    async def _send_record(self, event: AstrMessageEvent, path: str) -> tuple[bool, str]:
        """发语音，返回 (成功, 失败原因)。

        顺序：① OneBot `record` 段（**带 self_id**，最可控）→ ② AstrBot 的 Record 组件
        （走 send_by_session，那条路天生带不了 self_id）→ 失败时把种类说清楚。
        v1.3.8 之前是反过来的：先走组件，组件在「连接数 ≠ 1」时必 ApiNotAvailable，
        于是四条路一起失败、还都只报空异常。
        """
        try:
            data = Path(path).read_bytes()
        except Exception as e:
            return False, "读不到文件：%s" % e
        if len(data) > MAX_BYTES:
            return False, "文件太大（%.1f MB）" % (len(data) / 1024 / 1024)
        kind, gid = self._target(event)
        # 能问就先问一句：明确不能发就别白等 60 秒（问不出来不影响后面）
        can = await self._can_send_record(event, gid if kind == "group" else "")
        if can is False:
            self._cap_note("record", "refused", "can_send_record=false")
            return False, "NapCat 明确说这个会话不能发语音（can_send_record=false）"
        b64 = "base64://" + base64.b64encode(data).decode("ascii")
        last_why = ""
        try:
            if kind == "group":
                await asyncio.wait_for(
                    self._call(event, "send_group_msg", group_id=int(gid),
                               message=[{"type": "record", "data": {"file": b64}}]), timeout=60)
            else:
                uid = str(event.get_sender_id())
                await asyncio.wait_for(
                    self._call(event, "send_private_msg", user_id=int(uid),
                               message=[{"type": "record", "data": {"file": b64}}]), timeout=60)
            self._cap_note("record", "ok", "")
            return True, ""
        except Exception as e:
            ek, last_why = classify_send_error(e)
            logger.info("[music_request] OneBot record 失败（%s）：%s" % (ek, last_why))
            if ek == ERR_REFUSED:
                self._cap_note("record", "refused", last_why)
        # ② 退到 AstrBot 的 Record 组件（适配器负责上传，但它这条路上没有 self_id）
        if Record is not None and MessageChain is not None:
            try:
                umo = getattr(event, "unified_msg_origin", "") or ""
                if umo:
                    chain = MessageChain(chain=[Record(file=path)])
                    ok = await asyncio.wait_for(self.context.send_message(umo, chain), timeout=45)
                    if ok:
                        self._cap_note("record", "ok", "组件")
                        return True, ""
            except Exception as e:
                ek2, why2 = classify_send_error(e)
                logger.info("[music_request] Record 组件失败（%s）：%s" % (ek2, why2))
                last_why = last_why or why2
        return False, last_why or "语音发送失败"

    async def _send_file(self, event: AstrMessageEvent, path: str, name: str = "") -> tuple[bool, str]:
        kind, gid = self._target(event)
        path, _n2 = self._truncate_audio(path, max_bytes=MAX_BYTES)
        p = Path(path)
        name = name or p.name
        try:
            data = p.read_bytes()
        except Exception as e:
            return False, "读不到文件：%s" % e
        # ① AstrBot 的 File 组件（适配器自己上传）
        if FileComp is not None and MessageChain is not None:
            try:
                umo = getattr(event, "unified_msg_origin", "") or ""
                if umo:
                    chain = MessageChain(chain=[FileComp(file=str(p), name=name)])
                    ok = await self.context.send_message(umo, chain)
                    if ok:
                        return True, ""
            except Exception as e:
                logger.info("[music_request] File 组件发送失败：%s" % e)
        b64 = "base64://" + base64.b64encode(data).decode("ascii")
        tries = []
        # ① 直接发 file 段（base64），NapCat/LLOneBot 都认
        try:
            if kind == "group":
                await self._call(event, "send_group_msg", group_id=int(gid),
                                 message=[{"type": "file", "data": {"file": b64, "name": name}}])
            else:
                await self._call(event, "send_private_msg", user_id=int(event.get_sender_id()),
                                 message=[{"type": "file", "data": {"file": b64, "name": name}}])
            self._cap_note("file", "ok", "")
            return True, ""
        except Exception as e:
            ek, w = classify_send_error(e)
            tries.append("file段：" + w)
            if ek == ERR_REFUSED:
                self._cap_note("file", "refused", w)
        # ② upload_*_file，路径用 file:// 前缀
        try:
            if kind == "group":
                await self._call(event, "upload_group_file", group_id=int(gid), file="file://" + str(p), name=name)
            else:
                await self._call(event, "upload_private_file", user_id=int(event.get_sender_id()),
                                 file="file://" + str(p), name=name)
            self._cap_note("file", "ok", "upload")
            return True, ""
        except Exception as e:
            ek, w = classify_send_error(e)
            tries.append("upload：" + w)
            if ek == ERR_REFUSED:
                self._cap_note("file", "refused", w)
        return False, "；".join(tries)[:200]

    async def _send_music_card(self, event: AstrMessageEvent, song_id: str) -> tuple[bool, str]:
        """QQ 音乐分享卡片（163）。"""
        kind, gid = self._target(event)
        seg = [{"type": "music", "data": {"type": "163", "id": str(song_id)}}]
        try:
            if kind == "group":
                await self._call(event, "send_group_msg", group_id=int(gid), message=seg)
            else:
                await self._call(event, "send_private_msg", user_id=int(event.get_sender_id()), message=seg)
            return True, ""
        except Exception as e:
            return False, "卡片发送失败：%s" % e

    # ── 命令
    async def _play_song(self, event, song, mode: str = "voice") -> None:
        """下载 + 发单曲图 + 发语音/文件。"""
        # 只有「NapCat 真拒绝过」才自动降级；连接问题（conn）不许冒充平台限制
        if mode == "voice":
            cap = self._cap("record")
            if cap.get("verdict") == "refused":
                yield event.plain_result("上次这条连接明确拒收了语音（%s），这次直接发卡片；要硬试就发 /点歌 1。"
                                         % (cap.get("why") or "retcode"))
                mode = "card"
        dl = await self.api.download(song["id"], MUSIC_DIR)
        title = "《%s》 - %s（%s）" % (song["name"], song["artist"], _fmt_dur(song["duration"]))
        if not dl.get("ok"):
            yield event.plain_result("搜到 %s，但拿不到音频：%s" % (title, dl.get("msg")))
            return
        if mode == "card":
            ok0, why0 = await self._send_music_card(event, song["id"])
            if ok0:
                yield event.plain_result("🎵 %s（卡片）" % title)
                return
            yield event.plain_result("卡片发不了（%s），改发语音" % why0)
            mode = "voice"
        # 没登录时 VIP/版权歌只给 30 秒试听（约 100 KB），这是网易云的规矩、不是 bug：
        # 以前照发不说，用户听 30 秒就以为坏了。这里如实提示一句。
        trial_hint = ""
        if not self.api.load_cookie() and int(dl.get("bytes") or 0) < 150 * 1024:
            trial_hint = "（没登录网易云，VIP/版权歌只有 30 秒试听；/网易云二维码 登录后才是整首）"
        card = _song_card(song, "已下载：%.1f MB" % (dl["bytes"] / 1024 / 1024))
        if card:
            yield event.image_result(card)
        if trial_hint:
            yield event.plain_result(trial_hint)
        ok, why = await self._send_record(event, dl["path"])
        if ok:
            if not card:
                yield event.plain_result("🎵 %s" % title)
            _clean_tmp(1)
            return
        ok2, why2 = await self._send_file(event, dl["path"], "%s - %s.mp3" % (song["name"], song["artist"]))
        if ok2:
            yield event.plain_result("🎵 %s（语音发不了，改发文件：%s）" % (title, why))
            return
        lines = ["🎵 %s" % title, "语音：%s" % why, "文件：%s" % why2,
                 "原链接：https://music.163.com/song?id=%s" % song["id"]]
        both = "%s；%s" % (why, why2)
        if "ApiNotAvailable" in both:
            lines.append("提示：这是「调用没送到 NapCat」，不是平台不让发；管理员发 /ob能力 看卡在哪一层。")
        elif "retcode" in both:
            lines.append("提示：NapCat 明确拒收，这条连接发不了媒体；之后点歌会直接发卡片。")
        yield event.plain_result("\n".join(lines))

    @filter.command("点歌")
    async def sing(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        kw = self._msg_rest(event, arg).strip()
        if not kw:
            yield event.plain_result("用法：/点歌 歌名（会列出全部结果，回序号选）\n或 /点歌 <网易云链接/歌曲ID>")
            return
        sid = song_id_of(kw)
        if sid:
            try:
                d = await self.api.detail(sid)
            except Exception as e:
                yield event.plain_result("查详情出错：%s" % type(e).__name__)
                return
            song = d.get("song") if d.get("ok") else None
            if not song:
                yield event.plain_result("没这首歌：%s" % (d.get("msg") or sid))
                return
            mode = "card" if any(w in kw for w in ("卡片", "音乐卡")) else "voice"
            async for r in self._play_song(event, song, mode):
                yield r
            return

        try:
            d = await self.api.search(kw, 10)
        except Exception as e:
            yield event.plain_result("搜索出错了（%s），稍后再试或直接发 /点歌 <歌曲ID>" % type(e).__name__)
            return
        songs = d.get("songs") or []
        if not songs:
            yield event.plain_result("没搜到：%s\ncode=%s\n尝试：%s\n排查：/诊断点歌 %s" % (
                d.get("msg") or "换首歌名试试", d.get("code"),
                (d.get("detail") or d.get("head") or "（空）")[:300], kw))
            return
        try:
            uid = str(event.get_sender_id())
        except Exception:
            uid = ""
        if uid:
            self._pick[uid] = {"songs": songs, "exp": time.time() + 300}
        card = _song_list_card("搜索：%s（共 %d 条，回序号选择）" % (kw, len(songs)), songs)
        yield event.plain_result("搜到 %d 条，5 分钟内回复序号（1-%d）点歌。" % (len(songs), len(songs)))
        if card:
            yield event.image_result(card)

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_playlist_link(self, event: AstrMessageEvent):
        """直接分享歌单链接（含「分享歌单: xxx https://music.163.com/m/playlist?id=…」）→ 出歌单列表。"""
        try:
            text = str(getattr(event, "message_str", "") or "")
        except Exception:
            return
        if "歌单点歌" in text or "点歌" in text:
            return
        import re as _re
        m = _re.search(r"music\.163\.com/(?:m/)?playlist[^\s]*?[?&]id=(\d+)", text)
        if not m:
            return
        pid = m.group(1)
        d = await self.api.playlist_tracks(pid, 2000)
        if not d.get("ok"):
            yield event.plain_result("取歌单失败：%s" % d.get("msg"))
            return
        songs = d.get("songs") or []
        if not songs:
            yield event.plain_result("这个歌单是空的（或私密歌单）。")
            return
        uid = str(event.get_sender_id())
        self._plist[uid] = {"songs": songs, "all_songs": songs, "page": 0,
                            "name": d.get("name"), "exp": time.time() + 600}
        yield event.plain_result("🎵 歌单「%s」共 %d 首，回复 1-10 选歌，/下一页 翻页" % (d.get("name") or pid, len(songs)))
        async for r in self._send_plist_page(event, uid):
            yield r

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_netease_link(self, event: AstrMessageEvent):
        """直接分享网易云链接（不带 /点歌）→ 自动搜/取详情并发语音。"""
        try:
            text = str(getattr(event, "message_str", "") or "")
        except Exception:
            return
        if "/点歌" in text or "/复读" in text:
            return
        import re as _re
        mm = _re.search(r"(?:music\.163\.com|y\.music\.163\.com)[^\s]*?[?&]id=(\d{4,})", text)
        if not mm:
            mm = _re.search(r"网易云音乐[^\n]{0,40}?(\d{6,})", text)
        if not mm:
            return
        sid = mm.group(1)
        try:
            d = await self.api.detail(sid)
        except Exception:
            return
        song = d.get("song") if d.get("ok") else None
        if not song:
            return
        async for r in self._play_song(event, song, "voice"):
            yield r

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_pick_number(self, event: AstrMessageEvent):
        """用户回一个纯数字 → 选中刚才列表里的第 N 首。"""
        try:
            uid = str(event.get_sender_id())
            text = str(getattr(event, "message_str", "") or "").strip()
        except Exception:
            return
        if not uid:
            return
        parts = text.split()
        if not parts or not parts[0].isdigit():
            return
        mode = "voice"
        for w in parts[1:]:
            if w in ("卡片", "音乐卡", "card"):
                mode = "card"
            elif w in ("语音", "voice", "音频"):
                mode = "voice"
        # 歌单优先
        st = self._plist.get(uid)
        if st and st.get("exp", 0) > time.time():
            idx = int(parts[0]) - 1
            start = st["page"] * 10
            chunk = st["songs"][start:start + 10]
            if 0 <= idx < len(chunk):
                st["exp"] = time.time() + 600
                async for r in self._play_song(event, chunk[idx], mode):
                    yield r
                return
        item = self._pick.get(uid)
        if not item or item.get("exp", 0) < time.time():
            self._pick.pop(uid, None)
            return
        idx = int(parts[0]) - 1
        songs = item.get("songs") or []
        if not (0 <= idx < len(songs)):
            return
        self._pick.pop(uid, None)
        async for r in self._play_song(event, songs[idx], mode):
            yield r

    @filter.command("本地点歌")
    async def local_sing(self, event: AstrMessageEvent):
        """发完这条后 5 分钟内，发一个音频文件，机器人把它转成语音。"""
        self._mark_pending(event)
        yield event.plain_result(
            "🎧 现在 5 分钟内发一个音频文件（mp3/m4a/wav/flac/ogg/amr/silk），我把它转成语音发回来。\n"
            "   · 直接发文件、或以「群文件」形式发都行（带 .mp3 等后缀）\n"
            "   · 只认你发的下一条音频，过期作废；转了会回执「收到…正在转语音」")

    async def _diag_text(self, event, kw: str) -> str:
        try:
            d = await self.api.search(kw, 3)
        except Exception as e:
            return "诊断失败：%s（%s）" % (type(e).__name__, str(e)[:120])
        lines = ["搜索诊断：%s" % kw,
                 "ok=%s code=%s msg=%s" % (d.get("ok"), d.get("code"), d.get("msg"))]
        for a in (d.get("attempts") or []):
            lines.append("- %s http=%s code=%s n=%s" % (a.get("kind"), a.get("http"), a.get("code"), a.get("n")))
            h = (a.get("head") or a.get("err") or "")[:90]
            if h:
                lines.append("  head: %s" % h)
        if d.get("songs"):
            lines.append("结果：" + "；".join("%s - %s" % (x["name"], x["artist"]) for x in d["songs"][:3]))
        lines.append("已登录：%s" % ("是" if self.api.load_cookie() else "否"))
        return "\n".join(lines)

    @filter.command("诊断点歌")
    async def diag_new(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        kw = self._msg_rest(event, arg).strip() or "稻香"
        yield event.plain_result(await self._diag_text(event, kw))

    @filter.command("点歌诊断")
    async def diag_alias(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        kw = self._msg_rest(event, arg).strip() or "稻香"
        yield event.plain_result(await self._diag_text(event, kw))

    def _plist_page(self, uid: str):
        st = self._plist.get(uid)
        if not st:
            return None
        songs = st["songs"]
        start = st["page"] * 10
        chunk = songs[start:start + 10]
        return st, chunk, start

    async def _send_plist_page(self, event, uid: str):
        got = self._plist_page(uid)
        if not got:
            await self._reply(event, "没有正在看的歌单，先 /歌单点歌 <id/链接>")
            return
        st, chunk, start = got
        total = len(st["songs"])
        pages = max(1, (total + 9) // 10)
        title = "%s（第 %d/%d 页，共 %d 首）回复 1-%d 选歌，/下一页 翻页" % (
            st.get("name") or "歌单", st["page"] + 1, pages, total, len(chunk))
        card = _song_list_card(title, chunk)
        if card:
            yield event.image_result(card)
        else:
            lines = [title]
            for i, x in enumerate(chunk, 1):
                lines.append("%d. %s - %s" % (i, x["name"], x["artist"]))
            await self._reply(event, "\n".join(lines))

    @filter.command("歌单点歌")
    async def playlist_sing(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        a = self._msg_rest(event, arg).strip()
        uid0 = str(event.get_sender_id())
        st0 = self._plist.get(uid0)
        # 纯数字 + 已有歌单 → 按全歌单序号点歌（第 N 首）
        if a.isdigit() and st0 and st0.get("exp", 0) > time.time():
            idx = int(a) - 1
            songs0 = st0["songs"]
            if 0 <= idx < len(songs0):
                st0["exp"] = time.time() + 600
                async for r in self._play_song(event, songs0[idx], "voice"):
                    yield r
                return
            yield event.plain_result("序号超范围（1-%d）。" % len(songs0))
            return
        if not a:
            yield event.plain_result("用法：\n/歌单点歌 <歌单ID或链接>\n/歌单点歌 <序号>（已在歌单里时）\n/歌单搜索 关键词\n/页数 N")
            return
        import re as _re
        m = _re.search(r"[?&]id=(\d+)", a) or _re.search(r"(\d{4,})", a)
        if not m:
            yield event.plain_result("没看出歌单 ID。发歌单链接或纯数字 ID。")
            return
        pid = m.group(1)
        d = await self.api.playlist_tracks(pid, 2000)
        if not d.get("ok"):
            yield event.plain_result("取歌单失败：%s" % d.get("msg"))
            return
        songs = d.get("songs") or []
        if not songs:
            yield event.plain_result("歌单是空的。")
            return
        uid = str(event.get_sender_id())
        self._plist[uid] = {"songs": songs, "all_songs": songs, "page": 0,
                            "name": d.get("name"), "exp": time.time() + 600}
        async for r in self._send_plist_page(event, uid):
            yield r

    @filter.command("歌单搜索")
    async def playlist_search(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        kw = self._msg_rest(event, arg).strip()
        uid = str(event.get_sender_id())
        st = self._plist.get(uid)
        if not st:
            yield event.plain_result("先 /歌单点歌 <歌单ID/链接> 载入一个歌单。")
            return
        if not kw:
            yield event.plain_result("用法：/歌单搜索 关键词（在刚才的歌单里搜）")
            return
        base = st.get("all_songs") or st["songs"]
        hits = [x for x in base if kw.lower() in (x.get("name") or "").lower()
                or kw.lower() in (x.get("artist") or "").lower()]
        if not hits:
            yield event.plain_result("歌单里没搜到「%s」。" % kw)
            return
        self._plist[uid] = {"songs": hits, "all_songs": base, "page": 0,
                            "name": "%s · 搜索「%s」" % (st.get("name") or "歌单", kw),
                            "exp": time.time() + 600}
        async for r in self._send_plist_page(event, uid):
            yield r

    @filter.command("页数")
    async def playlist_page_alias(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        async for r in self.playlist_goto(event, arg):
            yield r

    @filter.command("下一页")
    async def playlist_next(self, event: AstrMessageEvent):
        uid = str(event.get_sender_id())
        st = self._plist.get(uid)
        if not st:
            await self._reply(event, "没有正在看的歌单。")
            return
        pages = max(1, (len(st["songs"]) + 9) // 10)
        st["page"] = min(pages - 1, st["page"] + 1)
        st["exp"] = time.time() + 600
        async for r in self._send_plist_page(event, uid):
            yield r

    @filter.command("歌单页")
    async def playlist_goto(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        a = self._msg_rest(event, arg).strip()
        uid = str(event.get_sender_id())
        st = self._plist.get(uid)
        if not st:
            await self._reply(event, "没有正在看的歌单。")
            return
        if not a.isdigit():
            await self._reply(event, "用法：/歌单页 3")
            return
        pages = max(1, (len(st["songs"]) + 9) // 10)
        st["page"] = max(0, min(pages - 1, int(a) - 1))
        st["exp"] = time.time() + 600
        async for r in self._send_plist_page(event, uid):
            yield r

    @filter.command("上一页")
    async def playlist_prev(self, event: AstrMessageEvent):
        uid = str(event.get_sender_id())
        st = self._plist.get(uid)
        if not st:
            await self._reply(event, "没有正在看的歌单。")
            return
        st["page"] = max(0, st["page"] - 1)
        st["exp"] = time.time() + 600
        async for r in self._send_plist_page(event, uid):
            yield r

    @filter.command("点歌列表")
    async def pick_list(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        kw = self._msg_rest(event, arg).strip()
        if not kw:
            yield event.plain_result("用法：/点歌列表 歌名")
            return
        d = await self.api.search(kw, 5)
        if not d.get("ok") or not d.get("songs"):
            yield event.plain_result("没搜到：%s" % (d.get("msg") or "换个关键词"))
            return
        card = _song_list_card("网易云搜索：%s" % kw, d["songs"])
        if card:
            yield event.image_result(card)
            return
        lines = ["搜索结果（复制 ID 用 /点歌 <ID>）："]
        for i, s2 in enumerate(d["songs"], 1):
            lines.append("%d. %s - %s（%s）ID %s" % (i, s2["name"], s2["artist"], _fmt_dur(s2["duration"]), s2["id"]))
        yield event.plain_result("\n".join(lines))

    @filter.command("点歌下载")
    async def download(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        kw = self._msg_rest(event, arg).strip()
        if not kw:
            yield event.plain_result("用法：/点歌下载 歌名 或 ID")
            return
        sid = song_id_of(kw)
        if sid:
            d = await self.api.detail(sid)
        else:
            d = await self.api.search(kw, 1)
        song = d.get("song") if d.get("ok") else None
        if not song and d.get("ok") and d.get("songs"):
            song = d["songs"][0]
        if not song:
            yield event.plain_result("没搜到：%s" % (d.get("msg") or "换个关键词"))
            return
        dl = await self.api.download(song["id"], MUSIC_DIR)
        title = "%s - %s" % (song["name"], song["artist"])
        if not dl.get("ok"):
            yield event.plain_result("《%s》拿不到 mp3：%s" % (title, dl.get("msg")))
            return
        ok, why = await self._send_file(event, dl["path"], "%s.mp3" % title)
        if ok:
            yield event.plain_result("🎵 %s（%.1f MB）" % (title, dl["bytes"] / 1024 / 1024))
        else:
            yield event.plain_result("《%s》下好了但发不出去：%s\n直链：https://music.163.com/song?id=%s" % (
                title, why, song["id"]))

    def _msg_rest(self, event, arg: str) -> str:
        """AstrBot 有些版本 GreedyStr 只给第一个词；这里直接从原消息里取命令后的全部内容。"""
        a = str(arg or "").strip()
        try:
            raw = str(getattr(event, "message_str", "") or "").strip()
        except Exception:
            raw = ""
        if not raw:
            return a
        body = raw
        if body.startswith("/"):
            body = body[1:]
        parts = body.split(None, 1)
        rest = parts[1].strip() if len(parts) > 1 else ""
        return rest or a

    @filter.command("网易云登录")
    async def login(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        if not self._is_owner(event):
            yield event.plain_result("只有 owner 能登录网易云。")
            return
        a = self._msg_rest(event, arg)
        a = a.replace("\u3000", " ").replace("，", " ").strip()
        if not a:
            yield event.plain_result("用法：/网易云登录 手机号 密码\n"
                                     "cookie 登录请用：/网易云cookie MUSIC_U=...\n"
                                     "扫码登录：/网易云二维码")
            return
        if "MUSIC_U=" in a:
            yield event.plain_result("这是 cookie，请用 /网易云cookie <cookie> 登录。")
            return
        import re as _re
        mm = _re.search(r"(\d{11})", a)
        if not mm:
            yield event.plain_result("没看到 11 位手机号。用法：/网易云登录 手机号 密码")
            return
        phone = mm.group(1)
        pwd = (a[:mm.start()] + " " + a[mm.end():]).strip()
        if not pwd:
            yield event.plain_result("还差密码：/网易云登录 %s <密码>" % phone)
            return
        try:
            r = await self.api.login_cellphone(phone, pwd)
        except Exception as e:
            r = {"ok": False, "msg": "登录异常：%s" % type(e).__name__}
        msg = str(r.get("msg") or "")
        if (not r.get("ok")) and ("ENC" in msg or "401" in msg):
            yield event.plain_result(
                "❌ 网易云拒绝了账号密码登录（401 ENC：这版接口要设备指纹/加密参数）。\n"
                "用扫码登录即可：/网易云二维码 → 手机网易云扫 → /网易云扫码")
            return
        yield event.plain_result(("✅ " if r.get("ok") else "❌ ") + msg)

    # ── 网易云扫码登录（2026-11-11 补回：这两条以前根本没注册，`/网易云二维码` 一直发不出图）
    def _qr_poll_start(self, umo: str, key: str) -> None:
        """后台轮询扫码结果：803 存 cookie 并报成功，800 报过期；最多 3 分钟。"""
        import asyncio as _a

        async def _poll():
            for _ in range(60):          # 3 秒 × 60 = 180 秒
                await _a.sleep(3)
                try:
                    r = await self.api.qr_check(key)
                except Exception as e:
                    logger.info("[music_request] 扫码轮询出错：%s" % type(e).__name__)
                    continue
                code = r.get("code")
                if code == 803 and r.get("ok"):
                    await self._qr_notify(umo, "✅ 网易云登录成功（二维码扫码），现在可以点 VIP 歌了。")
                    return
                if code == 800:
                    await self._qr_notify(umo, "二维码过期了，重新发 /网易云二维码。")
                    return
            await self._qr_notify(umo, "二维码 3 分钟没扫，已停止等；要用就重新 /网易云二维码。")

        try:
            old = getattr(self, "_qr_task", None)
            if old is not None and not old.done():
                old.cancel()
            self._qr_task = _a.get_event_loop().create_task(_poll())
        except Exception as e:
            logger.info("[music_request] 扫码轮询没起来：%s" % e)

    async def _qr_notify(self, umo: str, text: str) -> None:
        """后台推一条（不在事件里，只能走 context）。"""
        try:
            if MessageChain is not None and Plain is not None and umo:
                await self.context.send_message(umo, MessageChain(chain=[Plain(text=text)]))
                return
        except Exception as e:
            logger.info("[music_request] 扫码结果没推出去：%s" % type(e).__name__)
        logger.info("[music_request] 扫码结果：%s" % text)

    @filter.command("网易云二维码")
    async def qr_login(self, event: AstrMessageEvent):
        """扫码登录：出二维码图（或链接），扫完自动等结果。"""
        if not self._is_owner(event):
            yield event.plain_result("扫码登录让号主来（owner_ids 里配自己）。")
            return
        try:
            res = await self.api.qr_create(MUSIC_DIR)
        except Exception as e:
            yield event.plain_result("生成二维码出错：%s: %s" % (type(e).__name__, e))
            return
        if not res.get("ok"):
            why = res.get("msg") or "没写原因"
            yield event.plain_result(
                "拿不到二维码：%s\n"
                "三个办法（任选）：\n"
                "① 配置里加 `api_backup`（另一台 NeteaseCloudMusicApi 的地址，逗号分隔/列表），会自动挨个试；\n"
                "② 直接发 /网易云cookie MUSIC_U=… （浏览器 F12 里抄）；\n"
                "③ 装个解码/渲染库没用 —— 这一步卡在「拿不到 unikey」，是公共 API 的问题。"
                % why)
            return
        img = str(res.get("img") or "")
        url = str(res.get("url") or "")
        key = str(res.get("key") or "")
        self._qr_key = key
        self._qr_last = {"key": key, "at": time.time()}
        if img and Path(img).is_file():
            yield event.image_result(img)
            yield event.plain_result("用手机网易云扫上面的码；扫完我会自动回你结果（3 分钟内）。")
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            if key and umo:
                self._qr_poll_start(umo, key)
            return
        # 没图（公共 API 没给 qrimg、本地也没装 qrcode）→ 给链接，别装死
        yield event.plain_result(
            "二维码图片没生成出来（服务器可能没装 qrcode：`pip install qrcode pillow`）。\n"
            "可以先把这条链接在浏览器打开，用手机网易云扫页面上的码：\n%s\n"
            "扫完发 /网易云扫码 让我去查结果（或用 /网易云cookie MUSIC_U=... 直接登）。" % url)

    @filter.command("网易云扫码")
    async def qr_check_cmd(self, event: AstrMessageEvent):
        """查一次扫码结果（不想等自动轮询时手动用）。"""
        key = str(getattr(self, "_qr_key", "") or "")
        if not key:
            # 没有缓存 key 时，用刚生成的那张图对应的 key
            key = str((getattr(self, "_qr_last", {}) or {}).get("key") or "")
        if not key:
            yield event.plain_result("先发 /网易云二维码 生成一张，再发这条查结果。")
            return
        r = await self.api.qr_check(key)
        if r.get("code") == 803 and r.get("ok"):
            yield event.plain_result("✅ 网易云登录成功（扫码），现在可以点 VIP 歌了。")
        else:
            yield event.plain_result("查结果：%s" % (r.get("msg") or "还没扫"))

    @filter.command("网易云cookie")
    async def login_cookie(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        if not self._is_owner(event):
            yield event.plain_result("只有 owner 能登录网易云。")
            return
        a = self._msg_rest(event, arg).strip()
        if "MUSIC_U=" not in a:
            yield event.plain_result("用法：/网易云cookie MUSIC_U=...; __csrf=...")
            return
        self.api.save_cookie(a)
        yield event.plain_result("✅ cookie 已保存（…%s）" % a[-10:])

    @filter.command("网易云自检")
    async def selfcheck_cmd(self, event: AstrMessageEvent):
        """一条命令报出：版本、二维码命令在不在、cookie、取地址四路各自的真实结果。"""
        lines = ["网易云自检"]

        # 1) 版本与命令注册（能收到这条命令本身就说明插件加载了）
        lines.append("· 插件：%s" % (VERSION_STR or "?"))
        lines.append("· 二维码命令：%s" % ("已注册（/网易云二维码、/网易云扫码）"
                                        if hasattr(self, "qr_login") else "**没注册**"))

        # 2) 登录状态
        ck = self.api.load_cookie()
        lines.append("· 登录：%s" % ("已登录（MUSIC_U 已存）" if "MUSIC_U" in (ck or "") else "未登录（VIP 歌只有 30 秒试听）"))

        # 3) 取地址：用一首固定歌做探针，四路各自的结果
        probe = "186016"      # 网易云「晴天」的 id，长期有效
        try:
            got = await self.api.resolve(probe)
        except Exception as e:
            got = {"ok": False, "msg": "resolve 抛异常：%s" % type(e).__name__}
        if got.get("ok"):
            lines.append("· 取地址：✅ %s（来源 %s）" % (got.get("msg") or "拿到", got.get("source")))
        else:
            lines.append("· 取地址：❌ %s" % (got.get("msg") or "拿不到"))

        # 4) 二维码：能不能拿到 key（只建 key，不落图、不刷屏）
        try:
            q = await self.api.qr_create(None)
        except Exception as e:
            q = {"ok": False, "msg": "qr_create 抛异常：%s" % type(e).__name__}
        if q.get("ok"):
            lines.append("· 二维码：能拿到 key（%s…），出图时再看服务器有没有装 qrcode" % str(q.get("key"))[:8])
        else:
            lines.append("· 二维码：拿不到 —— %s" % (q.get("msg") or "没写原因"))

        yield event.plain_result("\n".join(lines))

    @filter.command("网易云状态")
    async def status(self, event: AstrMessageEvent):
        ck = self.api.load_cookie()
        tail = ck[-12:] if ck else ""
        yield event.plain_result("网易云：%s\n临时目录：%s（%d 个文件）" % (
            ("已登录（…%s）" % tail) if ck else "未登录（VIP/版权歌会失败）",
            MUSIC_DIR, len(list(MUSIC_DIR.glob("*")))))

    # ── 直接发音频文件 → 转语音
    @filter.command("发送语音")
    async def resend_audio(self, event: AstrMessageEvent):
        uid = str(event.get_sender_id())
        item = self._pending_audio.get(uid)
        if not item or item.get("exp", 0) < time.time():
            yield event.plain_result("没有待发送的语音。先 /本地点歌 发一个音频文件。")
            return
        path = item["path"]
        ok, why = await self._send_record(event, path)
        if ok:
            self._pending_audio.pop(uid, None)
            return
        ok2, why2 = await self._send_file(event, self._to_mp3(path),
                                          Path(self._to_mp3(path)).name)
        if ok2:
            self._pending_audio.pop(uid, None)
            yield event.plain_result("语音发不了（%s），已发文件。" % why)
            return
        yield event.plain_result("语音/文件都发不了：%s；%s" % (why, why2))

    @filter.command("转文件")
    async def voice_to_file(self, event: AstrMessageEvent):
        """引用一条语音后发 /转文件：把 QQ 语音存成音频文件发回来。"""
        reply_id = None
        try:
            for seg in (getattr(getattr(event, "message_obj", None), "message", None) or []):
                if seg.__class__.__name__ in ("Reply", "ReplyMessage", "Quote"):
                    reply_id = (getattr(seg, "id", None) or getattr(seg, "message_id", None)
                                or getattr(seg, "reply_id", None))
                    break
        except Exception:
            reply_id = None
        if not reply_id:
            yield event.plain_result("用法：引用一条语音消息，再发 /转文件")
            return
        try:
            data = await self._call(event, "get_msg", message_id=int(reply_id))
        except Exception as e:
            yield event.plain_result("取语音失败：%s" % e)
            return
        segs = (data or {}).get("message") if isinstance(data, dict) else None
        if isinstance(segs, str):
            yield event.plain_result("这条消息不是语音（是文本）。")
            return
        rec = None
        for seg in (segs or []):
            if isinstance(seg, dict) and seg.get("type") == "record":
                rec = seg.get("data") or {}
                break
        if not rec:
            yield event.plain_result("这条消息里没有语音（record）段。")
            return
        url = str(rec.get("url") or rec.get("file") or "")
        if not url.startswith("http"):
            yield event.plain_result("语音没有下载地址，可能已过期。")
            return
        try:
            import aiohttp
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as sess:
                async with sess.get(url) as r:
                    if r.status != 200:
                        yield event.plain_result("下载语音失败：HTTP %s" % r.status)
                        return
                    raw = await r.read()
        except Exception as e:
            yield event.plain_result("下载语音失败：%s" % type(e).__name__)
            return
        if len(raw) < 512:
            yield event.plain_result("语音文件太小（%d 字节），可能已失效。" % len(raw))
            return
        # 按文件头判断真实格式
        head = raw[:16]
        if head.startswith(b"#!SILK") or head[1:7] == b"#!SILK":
            ext = "silk"
        elif head.startswith(b"#!AMR"):
            ext = "amr"
        elif head.startswith(b"ID3") or head[:2] in (b"\xff\xfb", b"\xff\xf3"):
            ext = "mp3"
        elif head.startswith(b"OggS"):
            ext = "ogg"
        else:
            ext = "bin"
        MUSIC_DIR.mkdir(parents=True, exist_ok=True)
        stamp = int(time.time())
        out = MUSIC_DIR / ("voice-%d.%s" % (stamp, ext))
        out.write_bytes(raw)
        send_path, send_name, tip = str(out), "语音-%d.%s" % (stamp, ext), ""
        # amr（以及 silk/ogg）先转 mp3 再发：QQ 语音常见 amr，很多播放器直接开不了
        if ext in ("amr", "silk", "ogg"):
            mp3 = self._to_mp3(str(out))
            if mp3 and mp3 != str(out) and Path(mp3).is_file() and Path(mp3).stat().st_size > 1024:
                send_path, send_name = mp3, "语音-%d.mp3" % stamp
                tip = "（%s → mp3）" % ext
            else:
                import shutil as _sh
                tip = ("（服务器没装 ffmpeg，%s 原样发；`apt install ffmpeg` 之后会自动转 mp3）"
                       % ext) if not _sh.which("ffmpeg") else ("（%s 转 mp3 失败，原样发）" % ext)
        ok, why = await self._send_file(event, send_path, send_name)
        if ok:
            yield event.plain_result("📎 已转成文件：%.1f KB（%s）%s"
                                     % (Path(send_path).stat().st_size / 1024,
                                        Path(send_path).suffix.lstrip(".") or ext, tip))
        else:
            yield event.plain_result("转好了但发不出去：%s" % why)

    @filter.command("转直链")
    async def file_link_help(self, event: AstrMessageEvent):
        """**回复一条文件消息**再发这条，才输出直链（不再见文件就自动回）。"""
        segs = await self._quoted_segments(event)
        comp = None
        note = ""
        if segs is not None:                        # 有引用：只看被引用的那条
            fseg = next((s for s in segs if isinstance(s, dict) and s.get("type") == "file"), None)
            if fseg is None:
                yield event.plain_result("被引用的那条消息里没有文件（引用一条文件/群文件消息再发 /转直链）。")
                return
            comp = self._FileSeg(fseg.get("data") or {})
        else:
            comp = self._recent_file(event)         # 没引用：用这个会话里最近发过的文件
            if comp is None:
                yield event.plain_result(
                    "📎 用法：**回复**一条文件消息，再发 /转直链。\n"
                    "   · 或者直接发文件，紧接着发 /转直链（我记着最近那个）\n"
                    "   · 直链是 OneBot 端给的临时地址，过一段时间会失效")
                return
            note = "（用的是这个会话最近发的那份文件）"
        name = str(getattr(comp, "name", "") or getattr(comp, "file", "") or "文件")
        size = getattr(comp, "size", 0) or 0
        url = await self._file_url(event, comp)
        if not url:
            yield event.plain_result("📎「%s」没拿到下载地址（OneBot 可能不支持取文件链接）。" % name)
            return
        sz = self._human_size(size)
        yield event.plain_result("📎 %s%s%s\n直链（临时）：\n%s"
                                 % (name, ("（%s）" % sz) if sz else "", note, url))

    def _human_size(self, n) -> str:
        try:
            n = int(n)
        except Exception:
            return ""
        if not n:
            return ""
        for unit in ("B", "KB", "MB", "GB"):
            if n < 1024 or unit == "GB":
                return ("%d B" % n) if unit == "B" else ("%.1f %s" % (n, unit))
            n /= 1024.0
        return ""

    def _recent_file(self, event):
        """记住「这个会话最近发过的文件」，供不带引用的 /转直链 用（10 分钟）。"""
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        item = getattr(self, "_last_file", {}).get(umo)
        if not item:
            return None
        comp, at = item
        if time.time() - at > 600:
            return None
        return comp

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_file_link(self, event: AstrMessageEvent):
        """任何文件（群文件/私聊文件）→ 回下载直链。"""
        if self._peek_pending(event):
            return          # 正在等音频转语音，交给 on_audio_file
        try:
            comps = list(getattr(getattr(event, "message_obj", None), "message", None) or [])
        except Exception:
            return
        target = None
        for c in comps:
            if c.__class__.__name__.lower() in ("file",):
                target = c
                break
        if target is None:
            return
        # 先把「最近发的文件」记住：/转直链 不带引用时要用
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        self.__dict__.setdefault("_last_file", {})[umo] = (target, time.time())
        if not self.config.get("file_link_auto", False):
            # 默认不主动回：用户要求「回复文件消息 + /转直链」之后才输出
            return
        name = str(getattr(target, "name", "") or getattr(target, "file", "") or "文件")
        size = getattr(target, "size", None) or getattr(target, "file_size", None) or 0
        url = await self._file_url(event, target)
        if not url:
            yield event.plain_result("📎「%s」没拿到下载地址（OneBot 可能不支持取文件链接）。" % name)
            return

        def _human(n):
            try:
                n = int(n)
            except Exception:
                return ""
            if not n:
                return ""
            for unit in ("B", "KB", "MB", "GB"):
                if n < 1024 or unit == "GB":
                    return "%.1f %s" % (n, unit) if unit != "B" else "%d B" % n
                n /= 1024.0
            return ""

        sz = _human(size)
        yield event.plain_result("📎 %s%s\n直链（临时）：\n%s" % (name, ("（%s）" % sz) if sz else "", url))

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_audio_file(self, event: AstrMessageEvent):
        uid = self._peek_pending(event)
        if not uid:
            return          # 没发 /本地点歌 就不理，避免把群里的音频全转一遍
        try:
            comps = list(getattr(getattr(event, "message_obj", None), "message", None) or [])
        except Exception:
            return
        target = None
        for c in comps:
            name = c.__class__.__name__.lower()
            if name not in ("file", "record"):
                continue
            fname = str(getattr(c, "name", "") or getattr(c, "file", "") or "")
            if name == "record" or fname.lower().endswith(AUDIO_EXT):
                target = (c, fname)
                break
        if target is None:
            return          # 还没发音频（可能只是聊天），保持 pending
        c, fname = target
        url = await self._file_url(event, c)
        path = ""
        if url:
            path = await self._download_url(url, fname or "audio.mp3")
        if not path:
            p = getattr(c, "file", "")
            if isinstance(p, str) and os.path.isfile(p):
                path = p
        if not path:
            raw2 = await self._file_bytes_via_api(event, c)
            if raw2 and len(raw2) > 1024:
                MUSIC_DIR.mkdir(parents=True, exist_ok=True)
                p3 = MUSIC_DIR / ("api-%d-%s" % (int(time.time()), fname or "audio.bin"))
                p3.write_bytes(raw2)
                path = str(p3)
        if not path:
            yield event.plain_result("收到文件了，但下载地址没拿到（%s）。可以改用「文件 → 发送给机器人」重试，或直接 /点歌。" % (fname or "未知文件"))
            return
        # 校验是不是真音频（群文件地址有时给的是网页）
        head = b""
        try:
            head = open(path, "rb").read(4096)
        except Exception:
            pass
        try:
            from .netease import _is_audio  # type: ignore
        except Exception:
            try:
                from netease import _is_audio  # type: ignore
            except Exception:
                _is_audio = lambda x: True
        if not _is_audio(head):
            _sz = os.path.getsize(path) if os.path.isfile(path) else len(head)
            yield event.plain_result("这个文件下下来不是音频（%d 字节，开头 %s）。多半是群文件链接要登录/已过期；可以：\n"
                                     "① 把文件私聊直接发给机器人（不是群文件）\n② 或重新上传一次群文件再试" % (
                                         _sz, head[:8].hex()))
            return
        self._consume_pending(uid)
        yield event.plain_result("🎧 收到「%s」（%.1f MB），正在转语音…" % (
            fname or "音频", os.path.getsize(path) / 1024 / 1024))
        import asyncio as _a
        try:
            ok, why = await _a.wait_for(self._send_record(event, path), timeout=90)
        except _a.TimeoutError:
            ok, why = False, "转换超时（90 秒）"
        if not ok:
            logger.info("[music_request] 语音没发出去（%s），改发文件" % why)
            send_path = self._to_mp3(path)
            ok2, why2 = await self._send_file(event, send_path, Path(send_path).name)
            if ok2:
                yield event.plain_result("语音发不了（%s），已直接发原音频文件。" % why)
            elif "ApiNotAvailable" in "%s；%s" % (why, why2):
                # 只是没选上连接 —— 音频留着，等连接恢复再试，别把锅甩给 NapCat
                self._pending_audio[str(event.get_sender_id())] = {"path": path, "exp": time.time() + 600}
                yield event.plain_result(
                    "语音/文件都没送到 NapCat（%s；%s）。\n音频已存着，发 /发送语音 再试一次；"
                    "一直这样的话让管理员发 /ob能力 看是 self_id 还是连接。" % (why, why2))
            else:
                yield event.plain_result(
                    "语音/文件都发不了（%s；%s）。\n这条连接发不了媒体：可以 /点歌 <歌名> 1 卡片，"
                    "或让管理员发 /ob能力 发 确认是不是平台限制。" % (why, why2))
            return
        _clean_tmp(1)

    def _to_mp3(self, path: str) -> str:
        """有 ffmpeg 就把 silk/amr/ogg 转成 mp3；没有就原样返回。"""
        import shutil, subprocess
        ext = Path(path).suffix.lower()
        if ext == ".mp3":
            return path
        if not shutil.which("ffmpeg"):
            return path
        out = str(Path(path).with_suffix(".mp3"))
        try:
            subprocess.run(["ffmpeg", "-y", "-i", path, "-vn", "-ar", "44100", "-ac", "2", out],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
            if os.path.isfile(out) and os.path.getsize(out) > 1024:
                return out
        except Exception:
            pass
        return path

    class _FileSeg:
        """把 `get_msg` 回来的文件段（dict）包成 `_file_url` 认得的样子。"""

        def __init__(self, data: dict):
            data = data if isinstance(data, dict) else {}
            self.url = str(data.get("url") or "")
            self.file_url = str(data.get("file_url") or "")
            self.file = str(data.get("file") or "")
            self.file_id = str(data.get("file_id") or data.get("fid") or "")
            self.name = str(data.get("name") or data.get("file") or "文件")
            self.size = data.get("file_size") or data.get("size") or 0
            self.busid = data.get("busid")

    async def _quoted_segments(self, event):
        """取「被回复的那条消息」的段列表（原始 dict）；没引用就回 None。"""
        reply_id = None
        try:
            for seg in (getattr(getattr(event, "message_obj", None), "message", None) or []):
                if seg.__class__.__name__ in ("Reply", "ReplyMessage", "Quote"):
                    reply_id = (getattr(seg, "id", None) or getattr(seg, "message_id", None)
                                or getattr(seg, "reply_id", None))
                    break
        except Exception:
            reply_id = None
        if not reply_id:
            return None
        try:
            data = await self._call(event, "get_msg", message_id=int(reply_id))
        except Exception as e:
            logger.info("[music_request] get_msg 失败：%s" % e)
            return []
        segs = (data or {}).get("message") if isinstance(data, dict) else None
        return segs if isinstance(segs, list) else []

    async def _file_url(self, event, comp) -> str:
        """拿文件下载地址：先看 url/file，再调 OneBot 的 get_*_file_url（带 busid）。"""
        for attr in ("url", "file_url"):
            v = getattr(comp, attr, None)
            if isinstance(v, str) and v.startswith("http"):
                return v
        fid = ""
        for attr in ("file_id", "id", "file", "fid"):
            v = getattr(comp, attr, None)
            if isinstance(v, str) and v:
                fid = v
                break
        if not fid:
            return ""
        busid = getattr(comp, "busid", None)
        kind, gid = self._target(event)
        params = {"file_id": fid}
        try:
            if busid is not None:
                params["busid"] = int(busid)
        except Exception:
            pass
        for action in (("get_group_file_url", "get_file") if kind == "group" else ("get_private_file_url", "get_file")):
            try:
                if kind == "group":
                    r = await self._call(event, action, group_id=int(gid), **params)
                else:
                    r = await self._call(event, action, user_id=int(event.get_sender_id()), **params)
            except Exception as e:
                logger.info("[music_request] %s 失败：%s" % (action, e))
                continue
            url = ""
            if isinstance(r, dict):
                url = str(r.get("url") or (r.get("data") or {}).get("url") or "")
            logger.info("[music_request] %s -> %s" % (action, (url or str(r))[:160]))
            if url.startswith("http"):
                return url
        return ""

    async def _file_bytes_via_api(self, event, comp) -> bytes:
        """兜底：OneBot get_file 直接拿 base64/本地路径。"""
        fid = ""
        for attr in ("file_id", "id", "file", "fid"):
            v = getattr(comp, attr, None)
            if isinstance(v, str) and v:
                fid = v
                break
        if not fid:
            return b""
        kind, gid = self._target(event)
        try:
            if kind == "group":
                r = await self._call(event, "get_file", group_id=int(gid), file_id=fid)
            else:
                r = await self._call(event, "get_file", user_id=int(event.get_sender_id()), file_id=fid)
        except Exception as e:
            logger.info("[music_request] get_file 失败：%s" % e)
            return b""
        data = r.get("data") if isinstance(r, dict) and isinstance(r.get("data"), dict) else r
        if not isinstance(data, dict):
            return b""
        raw = str(data.get("base64") or data.get("file") or "")
        if raw.startswith("base64://"):
            raw = raw[len("base64://"):]
        try:
            import base64 as _b
            return _b.b64decode(raw)
        except Exception:
            return b""

    async def _download_url(self, url: str, name: str) -> str:
        try:
            import aiohttp
            MUSIC_DIR.mkdir(parents=True, exist_ok=True)
            out = MUSIC_DIR / ("upload-%d-%s" % (int(time.time()), Path(name).name))
            hdr = {"User-Agent": "Mozilla/5.0", "Referer": "https://qun.qq.com/"}
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
                async with s.get(url, headers=hdr) as r:
                    ctype = (r.headers.get("Content-Type") or "").lower()
                    if r.status != 200:
                        logger.info("[music_request] 下载文件 HTTP %s" % r.status)
                        return ""
                    data = await r.read()
                    if "text/html" in ctype or data[:200].lstrip().lower().startswith((b"<!doctype", b"<html")):
                        logger.info("[music_request] 下载到网页（%s，%d 字节）" % (ctype, len(data)))
                        return ""
            if len(data) > MAX_BYTES or len(data) < 1024:
                return ""
            out.write_bytes(data)
            return str(out)
        except Exception:
            return ""
