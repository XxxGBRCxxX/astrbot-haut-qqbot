"""网易云客户端。

两条路：
  1) 直连 music.163.com（cloudsearch 搜索、outer/url 下载）；
  2) 公共 API（默认 https://msapi.awup.cn，兼容 NeteaseCloudMusicApi）
     —— 搜索兜底、VIP 歌曲取 url、二维码登录（qrimg 直接是 base64）。

登录：cookie（MUSIC_U）优先；二维码走公共 API 的 /login/qr/*。
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from pathlib import Path

try:
    import aiohttp
except Exception:
    aiohttp = None

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
BASE = "https://music.163.com"
DEFAULT_API = "https://msapi.awup.cn"
#: 直连的「播放地址」接口（不需要第三方 API，带 cookie 就能拿到）；
#: 与 `/song/url/v1` 的区别是它不问第三方站、少一层人质。
ENHANCE_API = BASE + "/api/song/enhance/player/url"
#: 嗅探取多大就够判断「是不是音频」——太小会把 m4a 头切掉，太大白下载。
SNIFF_BYTES = 4096


def _deep(v, depth: int = 3):
    for _ in range(depth):
        if isinstance(v, str):
            t = v.lstrip("\ufeff").strip()
            if not (t.startswith("{") or t.startswith("[")):
                return v
            try:
                v = json.loads(t)
                continue
            except Exception:
                return v
        break
    return v


def _json_of(text: str):
    t = (text or "").lstrip("\ufeff").strip()
    try:
        v = json.loads(t)
    except Exception:
        return None
    v = _deep(v)
    return v if isinstance(v, dict) else None


def _headers(cookie: str = "", referer: str = "") -> dict:
    h = {"User-Agent": UA, "Referer": referer or (BASE + "/"), "Accept": "*/*",
         "Accept-Language": "zh-CN,zh;q=0.9"}
    if cookie:
        h["Cookie"] = cookie
    return h


def looks_like_html(data: bytes) -> bool:
    """开头是网页就说明没拿到音频（登录页 / 404 / 风控页）。"""
    head = (data or b"")[:200].lstrip().lower()
    return head.startswith(b"<!doctype") or head.startswith(b"<html") or head.startswith(b"<")


def try_seconds_of(url: str) -> int:
    """enhance/url 里试听会在 url 上带 `endTime`/`duration`，能读出来就告诉用户。"""
    import re as _re
    m = _re.search(r"[?&](?:endTime|duration)=(\d{1,4})", url or "")
    try:
        return int(m.group(1)) if m else 0
    except Exception:
        return 0


def _is_audio(data: bytes) -> bool:
    if len(data) < 512:
        return False
    head = data[:32]
    return (head.startswith(b"ID3") or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")
            or head.startswith(b"fLaC") or head.startswith(b"OggS") or head.startswith(b"RIFF")
            or head.startswith(b"\xff\xf1") or head.startswith(b"\xff\xf9")
            or head.startswith(b"#!AMR") or b"#!SILK" in head[:8]
            or (len(head) >= 8 and head[4:8] == b"ftyp"))


def _map_songs(songs) -> list:
    out = []
    for x in songs or []:
        if not isinstance(x, dict):
            continue
        ar = x.get("artists") or x.get("ar") or []
        artists = "、".join(str(a.get("name") or "") for a in ar if isinstance(a, dict))
        al = x.get("album") if isinstance(x.get("album"), dict) else (x.get("al") or {})
        dur = x.get("duration") or x.get("dt") or 0
        out.append({
            "id": str(x.get("id")),
            "name": str(x.get("name") or ""),
            "artist": artists,
            "album": str((al or {}).get("name") or ""),
            "duration": int(dur or 0),
        })
    return out


class Netease:
    def _bases(self) -> list:
        """公共 API 候选：配的 api_base → 上次成功的那台 → api_backup 里的。"""
        out = []
        for b in [self.api_base, getattr(self, "_good_api", "")] + list(getattr(self, "api_backup", [])):
            b = str(b or "").strip().rstrip("/")
            if b and b not in out:
                out.append(b)
        return out

    def __init__(self, cookie: str = "", data_dir: str = "", api_base: str = "", api_backup=None):
        self.cookie = (cookie or "").strip()
        self.data_dir = Path(data_dir) if data_dir else None
        self.api_base = (api_base or DEFAULT_API).rstrip("/")
        self.api_backup = [str(x).strip().rstrip("/") for x in (api_backup or []) if str(x or "").strip()]
        self._good_api = ""
        self.timeout = 20

    # ── cookie
    def load_cookie(self) -> str:
        if self.cookie:
            return self.cookie
        if self.data_dir:
            try:
                d = json.loads((self.data_dir / "netease.json").read_text(encoding="utf-8"))
                self.cookie = str(d.get("cookie") or "")
            except Exception:
                pass
        return self.cookie

    def save_cookie(self, cookie: str) -> None:
        self.cookie = cookie.strip()
        if self.data_dir:
            try:
                self.data_dir.mkdir(parents=True, exist_ok=True)
                (self.data_dir / "netease.json").write_text(
                    json.dumps({"cookie": self.cookie, "at": int(time.time())}, ensure_ascii=False),
                    encoding="utf-8")
            except Exception:
                pass

    async def _sniff_audio(self, url: str, cookie: str = "", referer: str = "") -> dict:
        """只下前 4KB 判断这条 url 到底是不是音频（挡 404 页 / 登录页 / 试听占位）。"""
        if aiohttp is None:
            return {"ok": False, "msg": "服务器缺 aiohttp"}
        h = _headers(cookie, referer)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout)) as s:
                async with s.get(url, headers=h, allow_redirects=True) as r:
                    head = await r.content.read(SNIFF_BYTES)
                    status = r.status
                    final = str(r.url)
        except Exception as e:
            return {"ok": False, "msg": "连不上：%s" % type(e).__name__}
        if status != 200:
            return {"ok": False, "msg": "HTTP %s" % status}
        head = head or b""
        if looks_like_html(head):
            return {"ok": False, "msg": "回的是网页（多半要登录/被拦）"}
        if len(head) >= 512 and _is_audio(head):
            return {"ok": True, "url": final, "status": status}
        return {"ok": False, "msg": "开头不是音频（%s）" % head[:8].hex()}

    async def _enhance_url(self, song_id: str, cookie: str) -> str:
        """直连 `/api/song/enhance/player/url`（不经过第三方 API）。拿不到回空串。"""
        if aiohttp is None:
            return ""
        url = (ENHANCE_API + "?ids=[%s]&br=320000" % song_id)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout)) as s:
                async with s.get(url, headers=_headers(cookie)) as r:
                    j = _json_of(await r.text()) or {}
        except Exception:
            return ""
        data = j.get("data") if isinstance(j, dict) else None
        if isinstance(data, list) and data and isinstance(data[0], dict):
            return str(data[0].get("url") or "")
        return ""

    async def resolve(self, song_id: str) -> dict:
        """多路取「能下的播放地址」。返回 {ok, url, source, msg, trial}。

        顺序（每一路都记下失败原因，最后如实报，不合并成一句）：
          1. `outer/url`           —— 老版本就是这条路，最省事；
          2. 直连 enhance/player/url —— 不需要第三方 API，有 cookie 就够；
          3. 公共 API `/song/url/v1`  —— 配了 api_base 时；
          4. 公共 API `/song/url`（老接口）—— 上面那条 404 时兜底。
        """
        ck = self.load_cookie()
        tries = []
        cands = [
            ("outer", BASE + "/song/media/outer/url?id=%s.mp3" % song_id),
        ]
        enh = await self._enhance_url(song_id, ck)
        if enh:
            cands.append(("enhance", enh))
        else:
            tries.append("enhance：没给 url（可能要登录，或这首歌没版权）")
        for path in ("/song/url/v1", "/song/url"):
            j = await self._api_get(path, {"id": song_id, "level": "standard",
                                           **({"cookie": ck} if ck else {})})
            arr = (j.get("data") or []) if isinstance(j, dict) else []
            u = str((arr[0] if arr and isinstance(arr[0], dict) else {}).get("url") or "")
            if u:
                cands.append(("api" + path, u))
            else:
                tries.append("api%s：%s" % (path, (j.get("msg") if isinstance(j, dict) else "") or "没给 url"))
        for source, url in cands:
            r = await self._sniff_audio(url, ck)
            if r.get("ok"):
                final = r.get("url") or url
                # 试听时长要从**我们请求的那条** url 读：302 跳到 CDN 之后 endTime 常常没了
                trial = try_seconds_of(url) or try_seconds_of(final)
                return {"ok": True, "url": final, "source": source,
                        "msg": "地址来自 " + source + ("（%d 秒试听）" % trial if trial and trial < 60 else ""),
                        "trial": trial}
            tries.append("%s：%s" % (source, r.get("msg")))
        return {"ok": False, "msg": "四条路都没给到音频：" + "；".join(t[:60] for t in tries[-4:])}

    # ── 公共 API 通用请求
    async def _api_get(self, path: str, params: dict = None) -> dict:
        """公共 API 请求：**一台挂了换下一台**（api_base → 上次成功 → api_backup）。"""
        if aiohttp is None:
            return {}
        last_err = None
        for base in self._bases():
            url = base + path
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout)) as s:
                    async with s.get(url, params=params or {}, headers={"User-Agent": UA}) as r:
                        if r.status != 200:
                            last_err = "HTTP %s @ %s" % (r.status, base)
                            continue
                        j = _json_of(await r.text()) or {}
                if isinstance(j, dict) and j:
                    self._good_api = base
                    return j
                last_err = "空回包 @ %s" % base
            except Exception as e:
                last_err = "%s @ %s" % (type(e).__name__, base)
                continue
        if last_err:
            self.last_api_error = last_err
        return {}

    # ── 登录（账号密码，直连；多为 401 ENC）
    async def login_cellphone(self, phone: str, password: str) -> dict:
        if aiohttp is None:
            return {"ok": False, "msg": "服务器缺 aiohttp"}
        pwd = hashlib.md5(password.encode("utf-8")).hexdigest()
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout)) as s:
                async with s.get(BASE + "/api/login/cellphone",
                                 params={"phone": phone.strip(), "password": pwd, "countrycode": "86"},
                                 headers=_headers()) as r:
                    text = await r.text()
                    cookies = {c.key: c.value for c in s.cookie_jar}
        except Exception as e:
            return {"ok": False, "msg": "连不上网易云：%s" % type(e).__name__}
        j = _json_of(text)
        if not isinstance(j, dict):
            return {"ok": False, "msg": "登录回包不是 JSON（可能被风控）"}
        if j.get("code") != 200:
            return {"ok": False, "msg": "登录失败：%s（%s）" % (j.get("message") or j.get("msg") or "", j.get("code"))}
        ck = "; ".join("%s=%s" % (k, v) for k, v in cookies.items() if k in ("MUSIC_U", "MUSIC_A", "__csrf", "NMTID"))
        if "MUSIC_U=" not in ck:
            return {"ok": False, "msg": "登录成功但没拿到 MUSIC_U（可能要验证码）"}
        self.save_cookie(ck)
        return {"ok": True, "msg": "登录成功", "cookie": ck}

    # ── 二维码（走公共 API，qrimg 直接 base64）
    async def qr_create(self, out_dir: Path = None) -> dict:
        k = await self._api_get("/login/qr/key")
        key = str(((k.get("data") or {}).get("unikey")) or "")
        if not key:
            # 退回直连拿 unikey
            j = {}
            if aiohttp is not None:
                try:
                    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout)) as s2:
                        async with s2.get(BASE + "/api/login/qrcode/unikey", params={"type": 1},
                                          headers=_headers()) as r2:
                            j = _json_of(await r2.text()) or {}
                except Exception:
                    j = {}
            key = str(j.get("unikey") or "")
        if not key:
            return {"ok": False, "msg": "公共 API 和直连都没给 unikey：%s" % str(k)[:100]}
        c = await self._api_get("/login/qr/create", {"key": key, "qrimg": "true"})
        data = c.get("data") or {}
        qrimg = str(data.get("qrimg") or "")
        img_path = ""
        if not qrimg and out_dir:
            try:
                import qrcode
                out_dir.mkdir(parents=True, exist_ok=True)
                f = out_dir / ("qr-%d.png" % int(time.time() * 1000))
                qrcode.make(BASE + "/login?codekey=" + key).save(f)
                img_path = str(f)
            except Exception:
                img_path = ""
        if qrimg and out_dir:
            try:
                b64 = qrimg.split(",", 1)[-1]
                out_dir.mkdir(parents=True, exist_ok=True)
                f = out_dir / ("qr-%d.png" % int(time.time() * 1000))
                f.write_bytes(base64.b64decode(b64))
                img_path = str(f)
            except Exception:
                img_path = ""
        return {"ok": True, "key": key, "img": img_path,
                "url": data.get("qrurl") or (BASE + "/login?codekey=" + key)}

    async def qr_check(self, key: str) -> dict:
        j = await self._api_get("/login/qr/check", {"key": key})
        if not isinstance(j, dict) or not j.get("code"):
            # 公共 API 挂了吗 —— 直连网易云自己的扫码轮询（不需要第三方站）
            j2 = {}
            if aiohttp is not None:
                try:
                    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout)) as s:
                        async with s.get(BASE + "/api/login/qrcode/client/login",
                                         params={"key": key, "type": 1}, headers=_headers()) as r:
                            j2 = _json_of(await r.text()) or {}
                except Exception:
                    j2 = {}
            if isinstance(j2, dict) and j2.get("code"):
                j = j2
                if j2.get("cookie"):
                    j["cookie"] = j2.get("cookie")
        code = j.get("code") if isinstance(j, dict) else None
        if code == 803:
            ck = str(j.get("cookie") or "")
            if "MUSIC_U=" not in ck:
                return {"ok": False, "code": 803, "msg": "扫码成功但没拿到 MUSIC_U，稍后再试"}
            self.save_cookie(ck)
            return {"ok": True, "code": 803, "msg": "扫码登录成功"}
        msg = {800: "二维码过期了，重新 /网易云二维码", 801: "还没扫",
               802: "已扫码，请在手机上确认"}.get(code, str(j.get("message") or j.get("msg") or code))
        return {"ok": False, "code": code, "msg": msg, "wait": code in (801, 802)}

    # ── 搜索
    async def search(self, kw: str, limit: int = 10) -> dict:
        if aiohttp is None:
            return {"ok": False, "msg": "服务器缺 aiohttp"}
        attempts = []
        q = {"keywords": kw, "s": kw, "type": 1, "limit": limit, "offset": 0}

        async def _direct(kind, url, params, post=False):
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout)) as s:
                    hdr = _headers(self.load_cookie(), referer=BASE + "/search/")
                    if post:
                        async with s.post(url, data=params, headers=hdr) as r:
                            text, status = await r.text(), r.status
                    else:
                        async with s.get(url, params=params, headers=hdr) as r:
                            text, status = await r.text(), r.status
            except Exception as e:
                attempts.append({"kind": kind, "err": type(e).__name__})
                return []
            j = _json_of(text)
            songs = []
            if isinstance(j, dict):
                res = _deep(j.get("result"))
                if isinstance(res, dict):
                    songs = _deep(res.get("songs") or []) or []
            attempts.append({"kind": kind, "http": status, "code": (j or {}).get("code"),
                             "n": len(songs) if isinstance(songs, list) else 0,
                             "head": text[:150].replace("\n", " ")})
            return songs if isinstance(songs, list) else []

        songs = await _direct("cloudsearch", BASE + "/api/cloudsearch/pc", q, post=True)
        if not songs:
            songs = await _direct("web", BASE + "/api/search/get/web", q)

        if not songs:
            j = await self._api_get("/cloudsearch", {"keywords": kw, "type": 1, "limit": limit, "offset": 0})
            songs = ((j.get("result") or {}).get("songs")) or []
            attempts.append({"kind": "msapi", "http": 200, "code": j.get("code"),
                             "n": len(songs), "head": str(j)[:150]})
        if not songs:
            return {"ok": False, "msg": "没搜到", "code": attempts[-1].get("code") if attempts else None,
                    "attempts": attempts,
                    "detail": " | ".join("%s:http%s/code%s/n%s" % (a.get("kind"), a.get("http"), a.get("code"), a.get("n")) for a in attempts)}

        out = _map_songs(songs)
        return {"ok": True, "songs": out, "attempts": attempts}

    async def playlist_tracks(self, playlist_id: str, limit: int = 2000) -> dict:
        """拉歌单全部歌曲：/playlist/track/all 分页（500/页）直到拉满或没有更多。"""
        songs, offset, name = [], 0, "歌单"
        while offset < limit:
            j = await self._api_get("/playlist/track/all",
                                    {"id": playlist_id, "limit": 500, "offset": offset})
            part = _deep(j.get("songs")) or []
            if not isinstance(part, list) or not part:
                break
            songs.extend(part)
            offset += len(part)
            if len(part) < 500:
                break
        if not songs:
            d = await self._api_get("/playlist/detail", {"id": playlist_id})
            pl = (d.get("playlist") or {})
            songs = _deep(pl.get("tracks")) or []
            name = str(pl.get("name") or name)
            if songs:
                return {"ok": True, "name": name, "songs": _map_songs(songs)}
            return {"ok": False, "msg": "歌单没取到（可能是私密歌单/需要登录）"}
        try:
            d = await self._api_get("/playlist/detail", {"id": playlist_id})
            pl = (d.get("playlist") or {})
            name = str(pl.get("name") or name)
            total = int(pl.get("trackCount") or 0)
            if total and len(songs) > total:
                songs = songs[:total]
        except Exception:
            pass
        return {"ok": True, "name": name, "songs": _map_songs(songs)}

    async def detail(self, song_id: str) -> dict:
        j = await self._api_get("/song/detail", {"ids": song_id})
        songs = _deep(j.get("songs")) or []
        if not isinstance(songs, list) or not songs:
            if aiohttp is None:
                return {"ok": False, "msg": "服务器缺 aiohttp"}
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout)) as s:
                    async with s.get(BASE + "/api/song/detail", params={"ids": "[%s]" % song_id},
                                     headers=_headers(self.load_cookie())) as r:
                        j = _json_of(await r.text()) or {}
            except Exception as e:
                return {"ok": False, "msg": "查详情失败：%s" % type(e).__name__}
            songs = _deep(j.get("songs")) or []
        if not isinstance(songs, list) or not songs:
            return {"ok": False, "msg": "没这首歌（%s）" % str(j)[:80]}
        return {"ok": True, "song": _map_songs(songs)[0]}

    async def lyric(self, song_id: str) -> str:
        j = await self._api_get("/lyric", {"id": song_id})
        return str(((j.get("lrc") or {}).get("lyric")) or "")

    # ── 下载
    async def download(self, song_id: str, out_dir: Path) -> dict:
        if aiohttp is None:
            return {"ok": False, "msg": "服务器缺 aiohttp"}
        out_dir.mkdir(parents=True, exist_ok=True)
        ck = self.load_cookie()

        async def _fetch(url: str, headers: dict) -> dict:
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
                    async with s.get(url, headers=headers, allow_redirects=True) as r:
                        if r.status != 200:
                            return {"ok": False, "msg": "HTTP %s" % r.status}
                        data = await r.read()
            except Exception as e:
                return {"ok": False, "msg": "下载失败：%s" % type(e).__name__}
            if len(data) < 8 * 1024:   # 真正的判据是 _is_audio；体积只用来挡错误页
                return {"ok": False, "msg": "文件太小（%d 字节）" % len(data), "invalid": True}
            if not _is_audio(data):
                return {"ok": False, "msg": "下到的不是音频（可能是错误页/试听占位）", "invalid": True}
            f = out_dir / ("%s-%d.mp3" % (song_id, int(time.time())))
            f.write_bytes(data)
            return {"ok": True, "path": str(f), "bytes": len(data)}

        # 先多路拿到「能下的地址」，再整条下回来（4KB 嗅探已经在 resolve 里做过）
        got = await self.resolve(song_id)
        if not got.get("ok"):
            return {"ok": False, "msg": got.get("msg") or "拿不到播放地址"}
        r = await _fetch(got["url"], _headers(ck))
        if r.get("ok"):
            r["source"] = got.get("source")
            r["trial"] = got.get("trial")
            return r
        return {"ok": False, "msg": "%s（来源 %s）" % (r.get("msg"), got.get("source"))}


def song_id_of(text: str) -> str:
    t = (text or "").strip()
    m = re.search(r"[?&]id=(\d{4,})", t)
    if m:
        return m.group(1)
    m = re.search(r"/song/(\d{4,})", t)
    if m:
        return m.group(1)
    m = re.fullmatch(r"(\d{5,})", t)
    return m.group(1) if m else ""
