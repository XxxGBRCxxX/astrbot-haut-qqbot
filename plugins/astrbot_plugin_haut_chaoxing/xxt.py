"""学习通（超星）协议客户端 —— 端点与参数照搬 `04-haut-assistant` 里验过的那份。

出处（Android 侧同项目，2026-10-23 用真账号验过）：
  · `net/api/XxtApi.kt`        —— 登录 v11 / 课程列表 / 会话 cookie
  · `net/api/XxtSignApi.kt`    —— 预签到、通用签到、签到要求、网盘传图
  · `net/api/XxtActList.kt`    —— 两条活动列表接口的回包形状
  · `net/api/XxtKind.kt`       —— `otherId` → 签到方式（2 扫码 / 4 位置 / 5 签到码）
  · `docs/xxt-protocol-2026-10-23.md`

几条别改的规矩
--------------
1. **所有签到前必须先打 `newsign/preSign`**，跳过它 `stuSignajax` 会回含糊错误。
2. 活动列表两条路：`/v2/apis/active/student/activelist`（原生 UA）不行就换
   `/ppt/activeAPI/taskactivelist`（**要 iOS 那串 UA，逐字抄**）。判据是「有没有拿到活动」。
3. 回包是 HTML 兜底页 ⇒ 当成「没登录/路径变了」，不要当业务结果。
4. 二维码签到必须带 `enc` + `fid`；`enc` 只能从二维码里来（服务端不下发）。
"""
from __future__ import annotations

import json
import re
import time
import uuid
import base64
import urllib.parse
from typing import Optional

try:
    import aiohttp
except Exception:  # 服务器没装 aiohttp 时，命令里会如实报
    aiohttp = None

MOBILE = "https://mobilelearn.chaoxing.com"
COURSE_HOST = "https://mooc1-api.chaoxing.com"
PASSPORT_V11 = "https://passport2-api.chaoxing.com/v11/loginregister"

PATH_PRE_SIGN = "/newsign/preSign"
PATH_STU_SIGN = "/pptSign/stuSignajax"
PATH_ACTIVE_INFO = "/v2/apis/active/getPPTActiveInfo"
PATH_ACTIVE_LIST = "/v2/apis/active/student/activelist"
PATH_ACTIVE_LIST2 = "/ppt/activeAPI/taskactivelist"
PATH_PAN_TOKEN = "https://pan-yz.chaoxing.com/api/token/uservalid"
PATH_PAN_UPLOAD = "https://pan-yz.chaoxing.com/upload"

NATIVE_UA = ("Mozilla/5.0 (Linux; Android 14; wv) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Version/4.0 Chrome/127.0.6533.103 Mobile Safari/537.36 "
             "(schild:c3a2f4e8b1d5a6970e8f2c4b6a9d1e37) (device:Pixel 7) "
             "Language/zh-CN com.ssreader.ChaoXingStudy/ChaoXingStudy_7.0.4_android_phone")

# 活动列表第二条路**只认这一串**（少一段服务端就不回数据），逐字抄，别改成 Android 那串
IOS_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_0_3 like Mac OS X) "
          "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 "
          "(schild:eaf4fb193ec970c0a9775e2a27b0232b) (device:iPhone11,2) Language/zh-Hans "
          "com.ssreader.ChaoXingStudy/ChaoXingStudy_3_6.0.2_ios_phone_202209281930_99 "
          "(@Kalimdor)_1665876591620212942")

BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36")

#: `otherId` → 签到方式（2 扫码 / 4 位置 / 5 签到码，实测样本见 XxtKind.kt）
OTHER_QRCODE = "2"
OTHER_LOCATION = "4"
OTHER_CODE = "5"


#: **登录专用 UA**（逐字抄 App 的 `XxtApi.UA`）。
#: 别换成下面那串带 `schild` 的学习通 App UA —— `/v11/loginregister` 用它会回「账号或密码错误」。
LOGIN_UA = ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36")

DES_KEY = b"u2oh6Vu^"           # 学习通老登录口那把 8 字节 DES key（全站固定）
LOGIN_FANYA = "https://passport2.chaoxing.com/fanyalogin"


def _des_ecb_b64(text: str, key: bytes = DES_KEY) -> str:
    """DES/ECB/PKCS7 + Base64（fanyalogin 的 `password` 参数就是它）。

    cryptography 把「单 key TripleDES」标成弃用了，这里用 `key*3`：
    K1=K2=K3 的三重 DES 与单 DES 完全等价（已用 FIPS 81 向量
    key=0123456789ABCDEF / 明文 "Now is t" → 3fa40e8a984d4815 验过）。
    """
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, modes
        try:
            from cryptography.hazmat.decrepit.ciphers.algorithms import TripleDES
        except Exception:
            from cryptography.hazmat.primitives.ciphers.algorithms import TripleDES
    except Exception:
        raise XxtError("服务器缺 cryptography，老登录口用不了（pip install cryptography）")
    data = str(text or "").encode("utf-8")
    pad = 8 - len(data) % 8
    data += bytes([pad]) * pad
    enc = Cipher(TripleDES(key * 3), modes.ECB()).encryptor()
    return base64.b64encode(enc.update(data) + enc.finalize()).decode("ascii")


def _enc_login(s) -> str:
    """照 Java 的 `URLEncoder.encode(s, "UTF-8")`：空格 → `+`，`*` 不编码，`-._` 不编码。

    App 就是这么编码登录参数的；`quote(safe="")` 会把空格变成 `%20`，密码里带空格就登不上。
    """
    return urllib.parse.quote_plus(str(s or ""), safe="*")


def _q(s) -> str:
    return urllib.parse.quote(str(s or "").strip(), safe="")


def looks_like_html(text: str) -> bool:
    t = (text or "").lstrip()[:200].lower()
    return t.startswith("<!doctype") or t.startswith("<html") or t.startswith("<meta")


def parse_cookies(set_cookie_lines) -> dict:
    """从 Set-Cookie 里挑我们要的那几个（`_uid` / `_d` / `fid` / `vc3` / `uf`）。"""
    out = {}
    for line in set_cookie_lines or []:
        try:
            head = str(line).split(";", 1)[0]
            if "=" not in head:
                continue
            k, v = head.split("=", 1)
            k, v = k.strip(), v.strip()
            if k:
                out[k] = v
        except Exception:
            continue
    return out


def cookie_header(jar: dict) -> str:
    return "; ".join("%s=%s" % (k, v) for k, v in (jar or {}).items() if v)


def cookie_uid_fid(jar: dict) -> tuple:
    jar = jar or {}
    uid = str(jar.get("_uid") or jar.get("UID") or "")
    fid = str(jar.get("fid") or "")
    return uid, fid


def count_activities(root) -> int:
    """活动列表回包里到底有几条 —— 结构认不出就算 0（照 XxtActList.kt）。"""
    if not isinstance(root, dict):
        return 0
    for key in ("data",):
        d = root.get(key)
        if isinstance(d, list):
            return len(d)
        if isinstance(d, dict):
            for k in ("activeList", "list"):
                if isinstance(d.get(k), list):
                    return len(d[k])
    for k in ("activeList", "list"):
        if isinstance(root.get(k), list):
            return len(root[k])
    return 0


def activities_of(root) -> list:
    """把活动列表摊平成一个数组（结构不确定性交给这里）。"""
    if not isinstance(root, dict):
        return []
    d = root.get("data")
    if isinstance(d, list):
        return [x for x in d if isinstance(x, dict)]
    if isinstance(d, dict):
        for k in ("activeList", "list"):
            if isinstance(d.get(k), list):
                return [x for x in d[k] if isinstance(x, dict)]
    for k in ("activeList", "list"):
        if isinstance(root.get(k), list):
            return [x for x in root[k] if isinstance(x, dict)]
    return []


def parse_sign_result(text: str) -> bool:
    """签到回包判成功。**认不出就算失败**，不硬说成功（与 Kotlin 侧一致）。"""
    t = (text or "").strip()
    if not t:
        return False
    low = t.lower()
    return ("签到成功" in t) or ("success" in low) or ('"status":true' in low.replace(" ", "")) or t == "1"


def kind_label(other_id: str, sign_code: str = "") -> str:
    """`otherId` → 人话。认不出但有签到码 → 当签到码签到（码是实打实的证据）。"""
    o = str(other_id or "").strip()
    if o == OTHER_QRCODE:
        return "二维码签到"
    if o == OTHER_LOCATION:
        return "位置签到"
    if o == OTHER_CODE:
        return "签到码签到"
    if str(sign_code or "").strip():
        return "签到码/手势签到"
    return "普通签到"


def is_qr(other_id: str) -> bool:
    return str(other_id or "").strip() == OTHER_QRCODE


class XxtError(Exception):
    pass


class XxtClient:
    """一个学习通账号的会话。`jar` 是 {name: value} 的 cookie 字典。"""

    def __init__(self, jar: Optional[dict] = None, uid: str = "", fid: str = "0", timeout: float = 20.0):
        self.jar = dict(jar or {})
        self.uid = str(uid or "")
        self.fid = str(fid or "0")
        self.timeout = timeout
        self._courses_cache = None
        self._courses_at = 0.0

    # ── 底层
    def _cookie(self) -> str:
        return cookie_header(self.jar)

    async def _get(self, url: str, ua: str = NATIVE_UA, referer: str = "", allow_html: bool = False):
        if aiohttp is None:
            raise XxtError("服务器缺 aiohttp（pip install aiohttp）")
        headers = {"User-Agent": ua, "Accept": "*/*"}
        if self._cookie():
            headers["Cookie"] = self._cookie()
        if referer:
            headers["Referer"] = referer
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout)) as s:
                async with s.get(url, headers=headers, allow_redirects=True) as r:
                    text = await r.text()
                    status = r.status
                    cookies = list(r.cookies.values()) if r.cookies else []
        except Exception as e:
            raise XxtError("连不上学习通：%s" % type(e).__name__)
        if status == 401 or status == 403:
            raise XxtError("学习通说没登录（HTTP %s），重新 /学习通登录" % status)
        if looks_like_html(text) and not allow_html:
            raise XxtError("服务器回了网页而不是数据（多半是没登录，或接口路径变了）")
        for c in cookies:  # 顺手把新下发的 cookie 收下（vc3 之类会刷）
            try:
                name = getattr(c, "key", "") or getattr(c, "name", "")
                if name and getattr(c, "value", ""):
                    self.jar[name] = c.value
            except Exception:
                pass
        return text

    async def _get_json(self, url: str, ua: str = NATIVE_UA, referer: str = ""):
        text = await self._get(url, ua=ua, referer=referer)
        try:
            return json.loads(text)
        except Exception:
            raise XxtError("回包不是 JSON：%s" % (text or "")[:120])

    # ── 登录
    @classmethod
    async def login(cls, uname: str, password: str, timeout: float = 20.0) -> "XxtClient":
        """登录：**先 v11，再老登录口 fanyalogin**；两条都不行时把两边的原因都报出来。

        两条路都不是摆设：
          · v11（`/v11/loginregister?code=密码`）是 App 2026-10 验过的主路；
          · fanyalogin（`password`=DES/ECB+Base64）是唯一「服务器真去解析」的老口子，
            风控或账号状态下 v11 回「账号或密码错误」时它反而能过。
        只报一句「登录失败」，用户根本没法判断是密码错还是被拦。
        """
        uname = str(uname or "").strip()
        reasons = []
        try:
            return await cls._login_v11(uname, password, timeout)
        except XxtError as e:
            reasons.append("v11：%s" % e)
        try:
            return await cls._login_fanya(uname, password, timeout)
        except XxtError as e:
            reasons.append("fanyalogin：%s" % e)
        raise XxtError("两条路都被拒了\n· " + "\n· ".join(reasons))

    @classmethod
    async def _login_v11(cls, uname: str, password: str, timeout: float) -> "XxtClient":
        """v11 接口：`code=` 明文密码（真账号验过：`{"mes":"验证通过","status":true}`）。"""
        if aiohttp is None:
            raise XxtError("服务器缺 aiohttp（pip install aiohttp）")
        url = (PASSPORT_V11 + "?code=" + _enc_login(password) + "&cx_xxt_passport=json&uname="
               + _enc_login(uname) + "&loginType=1&roleSelect=true")
        headers = {"User-Agent": LOGIN_UA, "Referer": "https://passport2.chaoxing.com/login"}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
                async with s.get(url, headers=headers) as r:
                    text = await r.text()
                    status = r.status
                    raw_cookies = r.headers.getall("Set-Cookie", []) if r.headers else []
        except Exception as e:
            raise XxtError("连不上学习通的服务器：%s" % type(e).__name__)
        try:
            j = json.loads(text)
        except Exception:
            raise XxtError("回包不是 JSON（可能被网络门户拦了）：%s" % (text or "")[:120])
        ok = j.get("status") is True or str(j.get("status")).lower() == "true"
        if not ok:
            raise XxtError("HTTP %s · %s" % (status, j.get("mes") or j.get("msg") or "没写原因"))
        jar = parse_cookies(raw_cookies)
        uid, fid = cookie_uid_fid(jar)
        if not uid:
            raise XxtError("HTTP %s · 说通过了但没下发 _uid（可能是新设备验证）" % status)
        return cls(jar=jar, uid=uid, fid=fid or "0", timeout=timeout)

    @classmethod
    async def login_probe(cls, uname: str, password: str, timeout: float = 20.0) -> list:
        """把两条登录路的**原始回包**取回来（排查用）。

        返回 [{"path": "v11", "status": 200, "body": "…", "cookies": 2}, …]。
        **不回显密码**；body 截断到 300 字。
        """
        if aiohttp is None:
            raise XxtError("服务器缺 aiohttp")
        rows = []
        url = (PASSPORT_V11 + "?code=" + _enc_login(password) + "&cx_xxt_passport=json&uname="
               + _enc_login(uname) + "&loginType=1&roleSelect=true")
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
                async with s.get(url, headers={"User-Agent": LOGIN_UA,
                                               "Referer": "https://passport2.chaoxing.com/login"}) as r:
                    rows.append({"path": "v11", "status": r.status,
                                 "body": (await r.text())[:300],
                                 "cookies": len(r.headers.getall("Set-Cookie", []) if r.headers else [])})
        except Exception as e:
            rows.append({"path": "v11", "status": "ERR", "body": "%s: %s" % (type(e).__name__, e), "cookies": 0})

        form = {"fid": "-1", "uname": uname,                  # 原始值：aiohttp 自己编码
                "password": _des_ecb_b64(password),
                "refer": "https://i.chaoxing.com", "t": "true",
                "forbidotherlogin": "0", "validate": "", "doubleFactorLogin": "0",
                "independentId": "0"}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
                async with s.post(LOGIN_FANYA, data=form, headers={
                        "User-Agent": LOGIN_UA,
                        "X-Requested-With": "XMLHttpRequest",
                        "Referer": "https://passport2.chaoxing.com/login?fid=&refer=http://i.chaoxing.com"}) as r:
                    rows.append({"path": "fanyalogin", "status": r.status,
                                 "body": (await r.text())[:300],
                                 "cookies": len(r.headers.getall("Set-Cookie", []) if r.headers else [])})
        except Exception as e:
            rows.append({"path": "fanyalogin", "status": "ERR",
                         "body": "%s: %s" % (type(e).__name__, e), "cookies": 0})
        return rows

    @classmethod
    async def _login_fanya(cls, uname: str, password: str, timeout: float) -> "XxtClient":
        """老登录口：POST 表单，`password` 是 DES/ECB/PKCS7 + Base64。"""
        if aiohttp is None:
            raise XxtError("服务器缺 aiohttp")
        cipher_pwd = _des_ecb_b64(password)
        form = {
            # 注意：data=dict 时 aiohttp 会自己做 urlencode（空格→+）。这里必须是**原始值**，
            # 预先 _enc_login 一遍就成了双重编码（base64 里的 + 会变 %2B）。
            "fid": "-1",
            "uname": uname,
            "password": cipher_pwd,
            "refer": "https://i.chaoxing.com",
            "t": "true",
            "forbidotherlogin": "0",
            "validate": "",
            "doubleFactorLogin": "0",
            "independentId": "0",
        }
        headers = {
            "User-Agent": LOGIN_UA,
            "X-Requested-With": "XMLHttpRequest",
            "Referer": "https://passport2.chaoxing.com/login?fid=&refer=http://i.chaoxing.com",
        }
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
                async with s.post(LOGIN_FANYA, data=form, headers=headers) as r:
                    text = await r.text()
                    raw_cookies = r.headers.getall("Set-Cookie", []) if r.headers else []
        except Exception as e:
            raise XxtError("连不上：%s" % type(e).__name__)
        try:
            j = json.loads(text)
        except Exception:
            raise XxtError("回包不是 JSON：%s" % (text or "")[:120])
        ok = (j.get("status") is True or j.get("result") is True
              or str(j.get("status")).lower() == "true")
        if not ok:
            # 老口子的字段是 msg2（实测：{"msg2":"用户名或密码错误","status":false}）
            raise XxtError(str(j.get("mes") or j.get("msg2") or j.get("msg") or "没写原因"))
        jar = parse_cookies(raw_cookies)
        uid = str(j.get("uid") or "") or cookie_uid_fid(jar)[0]
        fid = str(j.get("fid") or "") or cookie_uid_fid(jar)[1]
        if not uid:
            raise XxtError("看起来成功了，但服务器没给 uid")
        return cls(jar=jar, uid=uid, fid=fid or "0", timeout=timeout)

    # ── 课程
    async def courses(self, force: bool = False) -> list:
        """[(courseId, classId, name, teacher)]，缓存 10 分钟。"""
        if not force and self._courses_cache is not None and time.time() - self._courses_at < 600:
            return self._courses_cache
        text = await self._get(COURSE_HOST + "/mycourse/backclazzdata?view=json&rss=1",
                               ua=BROWSER_UA, referer="https://mooc1.chaoxing.com/")
        try:
            root = json.loads(text)
        except Exception:
            raise XxtError("课程列表回的不是 JSON")
        if int(root.get("result", 1) or 0) == 0 and not isinstance(root.get("channelList"), list):
            raise XxtError("会话过期了：%s" % (root.get("msg") or "请先登录"))
        out = []
        for ch in (root.get("channelList") or []):
            if not isinstance(ch, dict):
                continue
            c = ch.get("content")
            if not isinstance(c, dict):
                continue
            data = ((c.get("course") or {}).get("data") or []) if isinstance(c.get("course"), dict) else []
            first = data[0] if data and isinstance(data[0], dict) else {}
            course_id = str(first.get("id") or "")
            class_id = str(c.get("id") or "")
            name = str(first.get("name") or c.get("name") or "")
            teacher = str(first.get("teacherfactor") or "")
            if course_id and class_id:
                out.append((course_id, class_id, name, teacher))
        self._courses_cache, self._courses_at = out, time.time()
        return out

    # ── 活动
    async def active_list(self, course_id: str, class_id: str) -> list:
        """课程下的活动；两条路都试（判据是「有没有拿到活动」）。"""
        stamp = int(time.time() * 1000)
        urls = [
            ("%s%s?fid=0&courseId=%s&classId=%s&showNotStartedActive=0&_=%d"
             % (MOBILE, PATH_ACTIVE_LIST, _q(course_id), _q(class_id), stamp), NATIVE_UA),
            ("%s%s?courseId=%s&classId=%s&_=%d"
             % (MOBILE, PATH_ACTIVE_LIST2, _q(course_id), _q(class_id), stamp), IOS_UA),
        ]
        last_err = None
        for url, ua in urls:
            try:
                root = await self._get_json(url, ua=ua, referer="https://mooc1.chaoxing.com/")
            except XxtError as e:
                last_err = e
                continue
            acts = activities_of(root)
            if acts:
                return acts
            last_err = XxtError("活动列表回包结构里没有活动（接口可能变了）")
        if last_err:
            raise last_err
        return []

    async def active_info(self, active_id: str) -> dict:
        """签到要求：`signcode` / `otherId`（← 这才是哪种签到的判据）/ 位置。"""
        text = await self._get(MOBILE + PATH_ACTIVE_INFO + "?activeId=" + _q(active_id),
                               referer="https://mooc1.chaoxing.com/")
        try:
            root = json.loads(text)
        except Exception:
            raise XxtError("签到要求回的不是 JSON：%s" % (text or "")[:100])
        data = root.get("data") if isinstance(root.get("data"), dict) else root

        def pick(*keys):
            for k in keys:
                v = data.get(k)
                if v not in (None, ""):
                    return str(v)
            return ""

        return {
            "sign_code": pick("signcode", "signCode", "code"),
            "other_id": pick("otherId", "otherid"),
            "location": pick("locationText", "locationtext", "address", "location"),
            "lat": pick("locationLatitude", "locationlatitude", "latitude", "lat"),
            "lng": pick("locationLongitude", "locationlongitude", "longitude", "lng", "lon"),
            "raw": data,
        }

    # ── 签到
    async def pre_sign(self, course_id: str, class_id: str, active_id: str) -> str:
        """所有签到前必须先打这一条。回包是文本，认得出「没登录」就说清楚。"""
        url = (MOBILE + PATH_PRE_SIGN + "?courseId=" + _q(course_id) + "&classId=" + _q(class_id)
               + "&activePrimaryId=" + _q(active_id) + "&general=1&sys=1&ls=1&appType=15&tid=&uid="
               + _q(self.uid) + "&ut=s")
        text = (await self._get(url, referer="https://mooc1.chaoxing.com/")) or ""
        t = text.strip()
        if t and len(t) < 200 and re.search(r"未登录|请登录|重新登录", t):
            raise XxtError("预签到说没登录（服务器原话：「%s」）" % t[:80])
        return t

    async def sign(self, active_id: str, enc: str = "", address: str = "",
                   latitude: str = "", longitude: str = "", object_id: str = "") -> tuple:
        """通用签到（七种方式里五种走这里，只是参数不同）。返回 (成功?, 服务器原话)。"""
        url = MOBILE + PATH_STU_SIGN + "?activeId=" + _q(active_id)
        if enc:
            url += "&enc=" + _q(enc) + "&fid=" + _q(self.fid or "0")
        if object_id:
            url += "&objectId=" + _q(object_id)
        if address or latitude or longitude:
            url += ("&address=" + _q(address) + "&latitude=" + _q(latitude)
                    + "&longitude=" + _q(longitude) + "&fid=" + _q(self.fid or "0")
                    + "&appType=15&ifTiJiao=1")
        text = (await self._get(url, referer="https://mooc1.chaoxing.com/")) or ""
        return parse_sign_result(text), text.strip()

    # ── 网盘传图（提交图片的拍照签到专用）
    async def upload_photo(self, data: bytes, filename: str = "sign.jpg") -> str:
        if aiohttp is None:
            raise XxtError("服务器缺 aiohttp")
        token_text = await self._get(PATH_PAN_TOKEN, referer="https://mooc1.chaoxing.com/")
        token = ""
        t = (token_text or "").strip()
        if t.startswith("{"):
            try:
                j = json.loads(t)
                token = str(j.get("token") or j.get("_token") or "")
            except Exception:
                token = ""
        else:
            token = t if t and "<" not in t else ""
        if not token:
            raise XxtError("网盘没给 token（需要先登录学习通）：%s" % t[:100])
        boundary = "----XxtBoundary" + uuid.uuid4().hex[:12]
        parts = []
        for name, value in (("puid", self.uid), ("_token", token)):
            parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                          % (boundary, name, value)).encode())
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"%s\"\r\n"
                      "Content-Type: image/jpeg\r\n\r\n" % (boundary, filename)).encode())
        parts.append(data)
        parts.append(("\r\n--%s--\r\n" % boundary).encode())
        body = b"".join(parts)
        headers = {"User-Agent": NATIVE_UA, "Cookie": self._cookie(),
                   "Content-Type": "multipart/form-data; boundary=" + boundary}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
                async with s.post(PATH_PAN_UPLOAD, data=body, headers=headers) as r:
                    text = await r.text()
        except Exception as e:
            raise XxtError("上传图片时连不上：%s" % type(e).__name__)
        try:
            j = json.loads(text)
        except Exception:
            raise XxtError("上传回的不是 JSON：%s" % (text or "")[:120])
        oid = str(j.get("objectId") or j.get("objectid") or ((j.get("data") or {}) if isinstance(j.get("data"), dict) else {}).get("objectId") or "")
        if not oid:
            raise XxtError("上传没拿到 objectId：%s" % (text or "")[:120])
        return oid
