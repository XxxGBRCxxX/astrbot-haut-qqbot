"""chat.haut.edu.cn 的统一认证（CAS）换票客户端。

## 链路（来自真实登录 URL）

```
浏览器 → https://mapp.haut.edu.cn/cas/login
            ?service=https://chat.haut.edu.cn/console/api/auth/cas/callback?current=<base64(quote(目标页))>
      → 输入学号/密码（和教务系统是**同一套 CAS**：密码 {gilight}_ + Base64）
      → CAS 302 到  https://chat.haut.edu.cn/console/api/auth/cas/callback?ticket=ST-xxx&current=...
      → 服务端拿 ticket 换会话，**Set-Cookie**（access_token / session / SITE_TOTAL_ID）
      → 再 302 到前端页面
```

所以我们需要的只是「把这条链跑完，然后把 Cookie 和可能的 access_token 收下来」。

## 和教务登录的关系

同一个 CAS（`mapp.haut.edu.cn`），同一个密码编码（`{gilight}_` + Base64，见 `jwc_client.encode_password`），
同样的表单字段（username / password / lt / execution / _eventId）。
区别只在 `service`：教务是 `jwglxt.haut.edu.cn/sso/jhlogin`，AI 助手是
`chat.haut.edu.cn/console/api/auth/cas/callback`。

## 不敢假设的地方

换票后的 Dify 侧到底把 JWT 放在 **Cookie** 还是 **响应体 JSON**：
插件两种都收（Cookie 名里带 `token` 的、或 JSON 里的 `access_token` / `token` / `data.token`），
**收到哪种用哪种**，一种都没收到就如实报「登录好像通了但没拿到凭据」并带上 Cookie 名列表（不含值）。
"""

import base64
import re
from urllib.parse import quote, urljoin

try:
    import aiohttp
except Exception:
    aiohttp = None

CAS_HOST = "https://mapp.haut.edu.cn"
AI_HOST = "https://chat.haut.edu.cn"
CALLBACK = AI_HOST + "/console/api/auth/cas/callback"
DEFAULT_TARGET = AI_HOST + "/ai-capability-center"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

FORM_ACTION_RE = re.compile(r'<form[^>]+action="([^"]+)"', re.I)
HIDDEN_RE = re.compile(r'<input[^>]+name="([^"]+)"[^>]*value="([^"]*)"', re.I)

# 落点 URL 里可能带 ?ticket=ST-… 或 ?access_token=eyJ…（JWT）。trace 会被写进日志，
# 所以打印前先把这些参数的值抹掉 —— 日志文件是最容易被翻出来的地方（2026-10-29 修）。
_SECRET_PARAM_RE = re.compile(
    r"(?i)\b(access_token|accesstoken|token|jwt|ticket|sig|signature|code|password)=([^&\s#]+)")


def mask_url(url: str, keep: int = 70) -> str:
    """把 URL 里的票据/令牌参数换成 ***，再截断到 keep 个字符。"""
    s = _SECRET_PARAM_RE.sub(lambda m: m.group(1) + "=***", str(url or ""))
    return s[:keep]


def service_url(target: str = DEFAULT_TARGET) -> str:
    """拼 service：current = base64( URL 编码后的目标页 ) —— 与真实链接一致。"""
    # 照真实链接：只编码冒号，斜杠保留 → "https%3A//chat.haut.edu.cn/ai-capability-center"
    cur = base64.b64encode(quote(target, safe="/").encode("utf-8")).decode("ascii")
    return "%s?current=%s" % (CALLBACK, cur)


def cas_login_url(target: str = DEFAULT_TARGET) -> str:
    return "%s/cas/login?service=%s" % (CAS_HOST, quote(service_url(target), safe=""))


def encode_password(plain: str) -> str:
    """与教务同一套：{gilight}_ + Base64(UTF-8 明文)。"""
    return "{gilight}_" + base64.b64encode((plain or "").encode("utf-8")).decode("ascii")


def parse_cas_form(html: str, page_url: str):
    m = FORM_ACTION_RE.search(html or "")
    action = urljoin(page_url, m.group(1).replace("&amp;", "&")) if m else page_url
    hidden = {k: v for k, v in HIDDEN_RE.findall(html or "")}
    return {
        "action": action,
        "lt": hidden.get("lt", ""),
        "execution": hidden.get("execution", "") or "e1s1",
        "eventId": hidden.get("_eventId", "") or "submit",
    }


def looks_like_cas_form(html: str) -> bool:
    """真正的 CAS 登录表单（比 looks_like_cas 严：不看 "/cas/login" 字样）。"""
    low = (html or "").lower()
    return 'id="fm1"' in low or ('name="password"' in low and 'name="username"' in low)


def looks_like_cas(html: str) -> bool:
    low = (html or "").lower()
    return 'id="fm1"' in low or "/cas/login" in low or (
        'name="password"' in low and 'name="username"' in low)


def cas_error(html: str) -> str:
    text = re.sub(r"<[^>]+>", " ", html or "")
    text = re.sub(r"\s+", " ", text)
    m = re.search(r"(用户名|密码|账号|账户|学号|验证码)[^。！？]{0,24}(错误|不正确|无效|锁定|过期|必填)", text)
    return m.group(0)[:60] if m else ""


def pick_token(cookies: dict, payload=None):
    """从 Cookie 或 JSON 里挑 HTTP 凭据：返回 (bearer_token, cookie_string)。"""
    bearer = ""
    lower = {str(k).lower(): v for k, v in (cookies or {}).items()}
    for name in ("access_token", "accesstoken", "token", "jwt", "authorization"):
        if lower.get(name):
            bearer = str(lower[name])
            break
    if not bearer and isinstance(payload, dict):
        for path in (("access_token",), ("token",), ("data", "access_token"), ("data", "token")):
            cur = payload
            ok = True
            for key in path:
                if isinstance(cur, dict) and key in cur:
                    cur = cur[key]
                else:
                    ok = False
                    break
            if ok and isinstance(cur, str) and cur:
                bearer = cur
                break
    cookie_str = "; ".join("%s=%s" % (k, v) for k, v in (cookies or {}).items())
    return bearer, cookie_str


def force_https(url: str) -> str:
    """学校那条链会 302 到 http://，统一升 https（本机回环除外，便于自测/代理）。"""
    low = (url or "").lower()
    if not low.startswith("http://"):
        return url
    if "127.0.0.1" in low or "localhost" in low:
        return url
    return "https://" + url[len("http://"):]


class AiCasClient:
    """跑完 CAS → callback 的整条链，收下 Cookie 与 token。"""

    def __init__(self, timeout: int = 25):
        self.timeout = timeout
        self.session = None

    async def __aenter__(self):
        if aiohttp is None:
            raise RuntimeError("服务器缺 aiohttp")
        self.session = aiohttp.ClientSession(
            headers={"User-Agent": UA, "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
                     "Accept-Language": "zh-CN,zh;q=0.9"},
            cookie_jar=aiohttp.CookieJar(unsafe=True),
        )
        return self

    async def __aexit__(self, *exc):
        if self.session:
            await self.session.close()

    def _cookies_all(self):
        out = {}
        try:
            for c in self.session.cookie_jar:
                out[c.key] = c.value
        except Exception:
            pass
        return out

    def _cookies(self, host: str = ""):
        """按域过滤：只收 chat.haut.edu.cn 的 Cookie。

        CAS 自己也会种 JSESSIONID —— 把它当「登录成功」是错的（2026-10 实测踩到）。
        """
        out = {}
        try:
            for c in self.session.cookie_jar:
                dom = ""
                try:
                    dom = c.get("domain") or ""
                except Exception:
                    dom = ""
                if host and dom and host not in dom:
                    continue
                out[c.key] = c.value
        except Exception:
            pass
        return out

    async def _follow(self, url, method="GET", data=None, hops=10):
        """手动跟跳（CAS 会 302 到 http://，统一升 https），一路收集 Cookie。"""
        url = force_https(url)
        self.last_chain = [url]
        last_body, last_status, last_url, last_json = "", 0, url, None
        for _ in range(hops):
            kw = {"allow_redirects": False, "timeout": aiohttp.ClientTimeout(total=self.timeout),
                  "headers": {"Referer": last_url}}
            if method == "POST":
                async with self.session.post(url, data=data, **kw) as r:
                    last_body = await r.text(errors="ignore")
                    last_status, last_url = r.status, str(r.url)
                    loc = r.headers.get("Location")
                    ctype = r.headers.get("Content-Type", "")
                    if "json" in ctype:
                        try:
                            last_json = await r.json(content_type=None)
                        except Exception:
                            last_json = None
            else:
                async with self.session.get(url, **kw) as r:
                    last_body = await r.text(errors="ignore")
                    last_status, last_url = r.status, str(r.url)
                    loc = r.headers.get("Location")
                    ctype = r.headers.get("Content-Type", "")
                    if "json" in ctype:
                        try:
                            last_json = await r.json(content_type=None)
                        except Exception:
                            last_json = None
            if last_status in (301, 302, 303, 307, 308) and loc:
                nxt = force_https(urljoin(url, loc))
                self.last_chain.append(nxt)
                url, method, data = nxt, "GET", None
                continue
            return last_status, last_body, last_url, last_json
        return last_status, last_body, last_url, last_json


def _console_token_from_url(url: str) -> str:
    """从 CAS 落地 URL 里抠 Console 票：?access_token=eyJ…"""
    m = re.search(r"[?&]access_token=([A-Za-z0-9_\-.]+)", url or "")
    return m.group(1) if m else ""


class AiLogin:
    """一次完整登录：CAS（先 webvpn 后 chat）→ Console 票 → 应用列表 → Web 票。

    2026-10-21 真实抓包：浏览器不是直接对 chat 的 CAS service 提交密码，而是
      ① 先登录 webvpn 的 CAS（service=.../rump_frontend/loginFromCas/）
         这一步才会种 my_client_ticket@.haut.edu.cn 这个域级 Cookie
      ② 再凭 CAS 的 TGC 直接要 chat 的票（不重复提交密码）
    旧实现跳过了 ①，网关容易判成未登录 → 回 /rump_frontend/login/。
    """

    def __init__(self, timeout: int = 30, base: str = "", webvpn_service: str = ""):
        self.timeout = timeout
        self.session = None
        self.trace = []
        self.ai_host = (base or AI_HOST).rstrip("/")
        self.callback = self.ai_host + "/console/api/auth/cas/callback"
        self.cas_host = CAS_HOST
        self.webvpn_service = (webvpn_service
                               or "https://webvpn.haut.edu.cn/rump_frontend/loginFromCas/")

    async def __aenter__(self):
        if aiohttp is None:
            raise RuntimeError("服务器缺 aiohttp")
        self.session = aiohttp.ClientSession(
            headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
            cookie_jar=aiohttp.CookieJar(unsafe=True),
        )
        return self

    async def __aexit__(self, *exc):
        if self.session:
            await self.session.close()

    def _cookies_all(self):
        out = {}
        try:
            for c in self.session.cookie_jar:
                out[c.key] = c.value
        except Exception:
            pass
        return out

    async def _get(self, url, headers=None, params=None, redirects=True):
        async with self.session.get(url, headers=headers, params=params,
                                    allow_redirects=redirects,
                                    timeout=aiohttp.ClientTimeout(total=self.timeout)) as r:
            text = await r.text(errors="ignore")
            return r.status, text, str(r.url)

    async def _post(self, url, data=None, headers=None):
        async with self.session.post(url, data=data, headers=headers, allow_redirects=True,
                                     timeout=aiohttp.ClientTimeout(total=self.timeout)) as r:
            text = await r.text(errors="ignore")
            return r.status, text, str(r.url)

    async def _cas_post_creds(self, sid, password, service, label=""):
        cas_url = "%s/cas/login?service=%s" % (self.cas_host, quote(service, safe=""))
        st, html, landed = await self._get(cas_url)
        self.trace.append("%s GET CAS → HTTP %s" % (label, st))
        if not looks_like_cas(html):
            return False, "打开统一认证页失败（HTTP %s）" % st
        form = parse_cas_form(html, landed)
        action = re.sub(r";jsessionid=[^?]*", "", form["action"])
        payload = {"username": (sid or "").strip(), "password": encode_password(password),
                   "execution": form["execution"], "_eventId": form["eventId"]}
        if form["lt"]:
            payload["lt"] = form["lt"]
        st2, html2, landed2 = await self._post(action, data=payload)
        payload["password"] = None
        self.trace.append("%s POST → HTTP %s，落点 %s" % (label, st2, mask_url(landed2, 80)))
        self.trace.append("%s Cookie: %s" % (label, "、".join(sorted(self._cookies_all().keys())) or "无"))
        why = cas_error(html2)
        if why:
            return False, why
        return True, landed2

    async def _ticket_for(self, target):
        cur = base64.b64encode(quote(target, safe="/").encode("utf-8")).decode("ascii")
        service = "%s?current=%s" % (self.callback, cur)
        st, html, landed = await self._get(
            "%s/cas/login?service=%s" % (self.cas_host, quote(service, safe="")))
        self.trace.append("凭 TGC 要票 → HTTP %s，落点 %s" % (st, mask_url(landed, 80)))
        return landed

    async def login(self, sid: str, password: str, target: str = DEFAULT_TARGET):
        self.trace = []
        try:
            await self._get(self.ai_host + "/")
            self.trace.append("预访问站点 ok")
        except Exception as e:
            self.trace.append("预访问失败 %s" % type(e).__name__)

        ok, landed = await self._cas_post_creds(sid, password, self.webvpn_service, "A:webvpn")
        if not ok:
            return {"ok": False, "message": landed, "trace": self.trace}

        landed3 = await self._ticket_for(target)
        console = _console_token_from_url(landed3)
        if console:
            self.trace.append("拿到 Console 票（%d 字符）" % len(console))

        if not console:
            self.trace.append("没拿到票 → 兜底：直接对 chat 提交凭据")
            chat_service = "%s?current=%s" % (
                self.callback,
                base64.b64encode(quote(target, safe="/").encode("utf-8")).decode("ascii"))
            ok2, landed4 = await self._cas_post_creds(sid, password, chat_service, "B:chat")
            console = _console_token_from_url(landed4) if ok2 else ""

        if not console:
            return {"ok": False, "trace": self.trace,
                    "message": "CAS 没把 Console 票带回来（落点 %s）" % mask_url(landed3, 70)}

        H = {"Authorization": "Bearer %s" % console, "Accept": "application/json",
             "Referer": self.ai_host + "/"}
        st, body, _ = await self._get(self.ai_host + "/console/api/account/profile", headers=H)
        user_id = ""
        try:
            import json as _json
            user_id = str(_json.loads(body).get("id") or "")
        except Exception:
            pass
        if not user_id:
            return {"ok": False, "trace": self.trace,
                    "message": "拿不到用户 id（HTTP %s）" % st}
        self.trace.append("user_id=%s" % user_id[:8])

        apps = []
        st, body, _ = await self._get(self.ai_host + "/console/api/apps?page=1&limit=30", headers=H)
        try:
            import json as _json
            apps = _json.loads(body).get("data") or []
        except Exception:
            apps = []
        self.trace.append("应用 %d 个" % len(apps))

        return {"ok": True, "message": "登录成功", "console": console, "user_id": user_id,
                "apps": apps,
                "cookie": "; ".join("%s=%s" % (k, v) for k, v in self._cookies_all().items()),
                "trace": self.trace}

    async def app_code(self, console: str, app_id: str):
        H = {"Authorization": "Bearer %s" % console, "Accept": "application/json"}
        st, body, _ = await self._get(self.ai_host + "/console/api/apps/%s" % app_id, headers=H)
        try:
            import json as _json
            site = (_json.loads(body) or {}).get("site") or {}
            return str(site.get("code") or site.get("access_token") or "")
        except Exception:
            return ""

    async def web_token(self, console: str, user_id: str, app_code: str):
        st, body, _ = await self._get(
            self.ai_host + "/api/passport",
            params={"access_token": console, "user_id": user_id},
            headers={"X-App-Code": app_code or "", "Accept": "application/json"})
        try:
            import json as _json
            data = _json.loads(body) or {}
            return str(data.get("access_token") or ""), data.get("console_access_token") or ""
        except Exception:
            return "", ""

    async def site_info(self, console: str, web: str, app_code: str):
        H = {"Authorization": "Bearer %s" % console, "authorizationother": "Bearer %s" % web,
             "X-App-Code": app_code, "Accept": "application/json", "Referer": self.ai_host + "/"}
        out = {"title": "", "inputs": []}
        try:
            st, body, _ = await self._get(self.ai_host + "/api/site", headers=H)
            import json as _json
            out["title"] = str((_json.loads(body or "{}").get("site") or {}).get("title") or "")
        except Exception:
            pass
        try:
            st, body, _ = await self._get(self.ai_host + "/api/parameters", headers=H)
            import json as _json
            form = (_json.loads(body or "{}").get("user_input_form") or [])
            for item in form:
                for kind, spec in item.items():
                    if isinstance(spec, dict) and spec.get("variable"):
                        out["inputs"].append({"variable": spec["variable"], "type": kind,
                                              "required": bool(spec.get("required")),
                                              "options": spec.get("options") or [],
                                              "label": spec.get("label") or ""})
        except Exception:
            pass
        return out