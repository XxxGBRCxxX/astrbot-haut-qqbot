"""胖乖生活（qiekj）客户端 —— 插件内自带。

抓包/实测结论：
  · 发码接口参数要放 **query**：`/common/sms/sendCode?phone=…&template=reg`；
    放表单/JSON 会回 `mobile is blank`；
  · 登录参数名是 `verify`（不是 code）；
  · 机房/境外出口常被 WAF 回 **HTTP 405 的 HTML 页** —— 这时走「国内转发」：
    香港/机房 bot → 国内 relay → 胖乖（relay 见 09-haut-protocol/relay_v2.py）。

转发配置存插件 data/pangguai_relay.json：
    {"base": "http://152.136.20.68:8900/proxy", "key": "rk_xxx"}
命令 /胖乖转发 <base> <key> 写入；/胖乖转发 关 清除。
"""
from __future__ import annotations

import json
import time
import urllib.parse
from pathlib import Path

try:
    import aiohttp
except Exception:  # 服务器没装 aiohttp，命令里会报
    aiohttp = None

BASE = "https://userapi.qiekj.com"
APP_VERSION = "1.52.0"
CHANNEL = "android_app"
PHONE_BRAND = "Redmi"
USER_AGENT = "okhttp/3.14.9"

# ── 国内转发（与 09-haut-protocol/relay.js v0.4.0-node 同一套协议）
#
#   POST <base><胖乖路径>   参数放 **body**（x-www-form-urlencoded）—— 对面只 parse body，
#                          参数挂 URL 上它会拿到空 form，胖乖就回 `mobile is blank`
#   鉴权    header `X-Relay-Key`（也认 ?key=）；不对回 401
#   登录态  header `X-Pg-Token` → 转发层塞进上游的 `Authorization`
#   回包    {"code":0,...} 成功 / {"code":2,...} 需登录 / 其它 code 业务拒绝 / 502 上游失败
#   自检    GET /health（不鉴权），字段在 data 里
#
# 下面这两个默认值照那台机器抄的（relay.key 里也是这个串），
# 所以「装好就能用」：直连被 WAF 拦时自动切过去，不用手配。
RELAY_DEFAULT_BASE = "http://152.136.20.68:8900/proxy"
RELAY_DEFAULT_KEY = "rk_haut_pangguai_2026"

#: 设备类型组（App 的 MACHINE_TYPE_NAMES，05/06 没名字就不显示）
MACHINE_TYPE_NAMES = {
    "00": "洗衣机", "01": "洗鞋机", "02": "烘干机", "03": "吹风机", "04": "热水/淋浴",
}

PATHS = {
    "send_code": "/common/sms/sendCode",
    "reg": "/user/reg",
    "user_info": "/user/getUserInfo",
    "nearby_shops": "/shop/nearby/list",
    "near_machines": "/appointNew/near/newMachines",
    "shop_points": "/appointNew/point/listByShopId",
    "latest_used": "/goods/latestUsed",
    "shop_list": "/shop/list",
}

CAMPUS = {
    "莲花街": ("34.8385", "113.5601"),
    "嵩山路": ("34.7866", "113.6257"),
}


def mask(phone: str) -> str:
    t = (phone or "").strip()
    return t[:3] + "****" + t[-4:] if len(t) == 11 and t.isdigit() else t


class Pangguai:
    def __init__(self, relay_file: str = "", timeout: float = 20.0):
        self.timeout = timeout
        self.relay_file = Path(relay_file) if relay_file else None
        self.relay = self._load_relay()
        self.force_relay = False
        #: 没配转发时是否允许用内置默认地址（`/胖乖转发 关` 之后置 False）
        self.auto_relay = True
        self._last = None

    # ── 转发配置
    def _load_relay(self) -> dict:
        if self.relay_file and self.relay_file.exists():
            try:
                d = json.loads(self.relay_file.read_text(encoding="utf-8"))
                return {"base": str(d.get("base") or ""), "key": str(d.get("key") or "")}
            except Exception:
                pass
        return {"base": "", "key": ""}

    def set_relay(self, base: str, key: str = "") -> None:
        self.relay = {"base": (base or "").rstrip("/"), "key": key or ""}
        self.force_relay = False
        if self.relay_file:
            try:
                self.relay_file.parent.mkdir(parents=True, exist_ok=True)
                self.relay_file.write_text(json.dumps(self.relay, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass

    def relay_base(self) -> str:
        """当前该用的转发地址：配过的优先，没配就用内置默认（除非被关掉）。"""
        b = (self.relay.get("base") or "").rstrip("/")
        if b:
            return b
        return RELAY_DEFAULT_BASE if self.auto_relay else ""

    def relay_key(self) -> str:
        return (self.relay.get("key") or "").strip() or RELAY_DEFAULT_KEY

    def relay_on(self) -> bool:
        return bool(self.relay_base())

    def disable_relay(self) -> None:
        """彻底关掉转发（含内置默认）：以后直连失败就直说失败，不再偷偷绕国内。"""
        self.set_relay("", "")
        self.auto_relay = False

    def _headers(self, token: str = "") -> dict:
        h = {
            "Accept": "*/*",
            "Version": APP_VERSION,
            "channel": CHANNEL,
            "phoneBrand": PHONE_BRAND,
            "Accept-Language": "zh-Hans-CN;q=1.0",
            "Connection": "keep-alive",
            "User-Agent": USER_AGENT,
            "timestamp": str(int(time.time() * 1000)),
        }
        if token:
            h["Authorization"] = token
        return h

    # ── 底层请求
    async def _post_direct(self, path: str, params: dict) -> dict:
        if aiohttp is None:
            return {"ok": False, "code": -1, "msg": "服务器缺 aiohttp（pip install aiohttp）"}
        url = BASE + path
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout)) as s:
                async with s.post(url, headers=self._headers(getattr(self, "token", ""))) as r:
                    text = await r.text()
                    status = r.status
        except Exception as e:
            return {"ok": False, "code": -2, "msg": "连不上胖乖：%s" % type(e).__name__}
        low = text[:200].lower().lstrip()
        # WAF 不只回 405+HTML：也见过 403/429/503 配空体或纯文本，这类同样该走转发
        if low.startswith(("<!doctype", "<html", "<meta")) or (
                status in (403, 405, 429, 503) and not low.startswith("{")):
            return {"ok": False, "code": status, "msg": "服务器回的是网页（HTTP %s，多半被 WAF 拦）" % status,
                    "waf": True}
        try:
            j = json.loads(text)
        except Exception:
            return {"ok": False, "code": status, "msg": "回包不是 JSON（HTTP %s）：%s" % (status, text[:100])}
        code = j.get("code")
        return {"ok": str(code) == "0", "code": code, "msg": j.get("msg") or "", "data": j.get("data")}

    async def _post_relay(self, path: str, params: dict) -> dict:
        """走国内转发（relay.js 的协议）。

        返回里多一个 `tx`：**转发层自己答复了**（哪怕是 401/502）就算 True；
        `tx=False` 才说明「压根没连上 / 对面不是转发层」，这时才有必要回直连再试一次。
        业务层的 code=2（要登录）与业务拒绝都算「转发是通的」，不许当成转发故障。
        """
        if aiohttp is None:
            return {"ok": False, "code": -1, "msg": "服务器缺 aiohttp", "tx": False}
        base = self.relay_base()
        if not base:
            return {"ok": False, "code": -1, "msg": "没配转发地址", "tx": False}
        url = base + path
        form = dict(params or {})
        # 参数同时写进 query：relay.js 只读 body，而自带的 pangguai_relay.py 只读 query，
        # 两边各写一份，真转发与自包含脚本就都能用。
        qs = urllib.parse.urlencode(form)
        if qs:
            url += ("&" if "?" in url else "?") + qs
        h = {
            "X-Relay-Key": self.relay_key(),
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            # App 头：relay.js 自己也有默认值，传过去只是让两边常量不至于分叉
            "X-Pg-Version": APP_VERSION,
            "X-Pg-Channel": CHANNEL,
            "X-Pg-PhoneBrand": PHONE_BRAND,
            "X-Pg-Ua": USER_AGENT,
        }
        if getattr(self, "token", ""):
            h["X-Pg-Token"] = self.token
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout)) as s:
                async with s.post(url, data=form, headers=h) as r:
                    text = await r.text()
                    status = r.status
        except Exception as e:
            return {"ok": False, "code": -2, "tx": False,
                    "msg": "转发层连不上（那台国内机器开着吗？）：%s" % type(e).__name__}
        try:
            j = json.loads(text)
        except Exception:
            return {"ok": False, "code": status, "tx": False,
                    "msg": "转发层回的不是 JSON（HTTP %s）：%s" % (status, text[:100])}
        if not isinstance(j, dict):
            return {"ok": False, "code": status, "tx": False, "msg": "转发层回的不是对象"}
        if status == 401:
            return {"ok": False, "code": 401, "tx": True,
                    "msg": "转发密钥不对（%s）—— 看那台机器的 relay.key，或 /胖乖转发 重填"
                           % (j.get("message") or "缺 X-Relay-Key")}
        if j.get("ok") is False:
            return {"ok": False, "code": status, "tx": True,
                    "msg": "转发失败（HTTP %s）：%s" % (status, str(j.get("message") or "")[:160])}
        code = j.get("code")
        msg = str(j.get("msg") or "")
        if str(code) == "2":
            # relay.js 把 NeedLogin 单独标成 code=2：这是「要登录」，不是「发不出去」
            return {"ok": False, "code": 2, "need_login": True, "tx": True,
                    "msg": msg or "需要先登录胖乖", "data": j.get("data")}
        return {"ok": str(code) == "0", "code": code, "msg": msg, "data": j.get("data"), "tx": True}

    async def relay_health(self) -> dict:
        """试一下转发层活着没（GET /health，不鉴权）—— 配完立刻知道通不通。

        relay.js 回的是 `{"ok":true,"data":{version,runtime,ua,uptime_s,relayed_ok,relayed_fail}}`；
        老的自包含脚本回的是 `{"ok":true,"service":...}`，两种都认。
        """
        if aiohttp is None:
            return {"ok": False, "msg": "服务器缺 aiohttp"}
        base = self.relay_base()
        if not base:
            return {"ok": False, "msg": "还没配转发地址（也没有内置默认）"}
        root = base[:-len("/proxy")] if base.endswith("/proxy") else base
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as s:
                async with s.get(root + "/health") as r:
                    text = await r.text()
                    status = r.status
        except Exception as e:
            return {"ok": False, "msg": "连不上转发层（%s），地址 %s" % (type(e).__name__, root)}
        if status != 200:
            return {"ok": False, "msg": "转发层回 HTTP %s：%s" % (status, text[:80])}
        try:
            j = json.loads(text)
        except Exception:
            return {"ok": False, "msg": "转发层回的不是 JSON：%s" % text[:80]}
        d = j.get("data") if isinstance(j.get("data"), dict) else {}
        if d:
            msg = "v%s / %s / 已转 %s 次 / 失败 %s 次 / 跑了 %ss" % (
                d.get("version") or "?", d.get("runtime") or "?", d.get("relayed_ok"),
                d.get("relayed_fail"), d.get("uptime_s"))
        else:
            msg = str(j.get("service") or "pangguai-relay")
        return {"ok": bool(j.get("ok")), "msg": msg, "base": root, "data": d}
    async def call(self, path: str, params: dict, token: str = "") -> dict:
        """直连优先；被 WAF 拦（405/HTML）且有转发配置时自动走转发。"""
        if self.force_relay and self.relay_on():
            r = await self._post_relay(path, params)
            if r.get("tx"):
                # 转发层自己答复了（成功 / 要登录 / 业务拒绝 / 密钥不对）——都别再打直连
                self._last = r
                return r
            # 连不上 / 对面不是转发层：清掉强制标记，直连再试一次（那台机器会睡过去）
            self.force_relay = False
            d = await self._post_direct(path, params)
            d["msg"] = ("直连：%s（转发不通：%s）" % (d.get("msg") or "", r.get("msg") or ""))[:300]
            self._last = d
            return d
        r = await self._post_direct(path, params)
        if (not r.get("ok")) and r.get("waf") and self.relay_on():
            rr = await self._post_relay(path, params)
            if rr.get("ok") or rr.get("need_login"):
                self.force_relay = True
                where = "转发" if (self.relay.get("base") or "") else "内置默认转发"
                rr["msg"] = (rr.get("msg") or "") + ("（已自动切到%s）" % where)
                self._last = rr
                return rr
            r["msg"] = "直连被 WAF 拦，转发也没通：" + str(rr.get("msg") or "")
        self._last = r
        return r

    # ── 业务
    async def send_code(self, phone: str) -> dict:
        p = (phone or "").strip()
        if len(p) != 11 or not p.isdigit():
            return {"ok": False, "code": 400, "msg": "手机号要 11 位数字"}
        r = await self.call(PATHS["send_code"], {"phone": p, "template": "reg"})
        if r.get("ok"):
            r["msg"] = r.get("msg") or "验证码已发出"
        return r

    async def login(self, phone: str, verify: str) -> dict:
        p, c = (phone or "").strip(), (verify or "").strip()
        if len(p) != 11:
            return {"ok": False, "code": 400, "msg": "手机号要 11 位数字"}
        if not c:
            return {"ok": False, "code": 400, "msg": "验证码不能为空"}
        r = await self.call(PATHS["reg"], {"channel": CHANNEL, "phone": p, "verify": c})
        if r.get("ok"):
            d = r.get("data") or {}
            tok = str((d or {}).get("token") or "")
            if not tok:
                return {"ok": False, "code": 500, "msg": "登录成功但没拿到 token：%s" % str(d)[:100]}
            self.token = tok
            r["token"] = tok
            r["userId"] = str((d or {}).get("userId") or (d or {}).get("uid") or "")
        return r

    async def shops(self, lat: str = "", lng: str = "") -> dict:
        """附近店铺。

        **只发经纬度**（实测这组参数能回全部店铺）。2026-11-11 试过照抓包补
        `type=7 / pageSize / reserve`，结果只回 1 家店 —— 那两个参数是有筛选语义的，
        不适合默认带上，所以回滚。
        """
        form = {"latitude": lat, "longitude": lng} if (lat and lng) else {}
        r = await self.call(PATHS["nearby_shops"], form)
        if r.get("ok"):
            r["list"] = _as_list(r.get("data"), "shopList", "list", "records")
        return r

    async def machines(self, shop_id: str, page_size: int = 200,
                       types: tuple = ("00", "01", "02", "03", "04")) -> dict:
        """店铺里的**设备**（洗衣机/洗鞋机/烘干机/吹风机/热水）。

        照 App 的做法（`PangguaiScreen.openShopAndLoad`）：对 machineTypeId 逐个查
        `appointNew/near/newMachines`，读 `data.items[]`：
          · `goodsName`         设备名（如「001」）
          · `deviceWorkStatus` 10=空闲，20/21/30=使用中，其它=未知
          · `endUseTimeValue`  剩余时间文本（使用中时才有）
        返回 {"ok": True, "groups": {类型名: [设备…]}, "count": N, "free": M}。
        """
        sid = (shop_id or "").strip()
        if not sid:
            return {"ok": False, "code": 400, "msg": "先给我店铺编号"}
        groups, count, free, errs = {}, 0, 0, []
        for mt in types:
            r = await self.call(PATHS["near_machines"],
                                {"goodsPage": 1, "pageSize": int(page_size), "shopId": sid,
                                 "machineTypeId": mt, "orgId": "0"})
            if not r.get("ok"):
                errs.append("类型%s：%s(%s)" % (mt, r.get("code"), r.get("msg") or "?"))
                continue
            data = r.get("data")
            items = []
            if isinstance(data, dict):
                for k in ("items", "list", "records", "rows"):
                    v = data.get(k)
                    if isinstance(v, list):
                        items = v
                        break
            elif isinstance(data, list):
                items = data
            bucket = []
            for it in items or ():
                if not isinstance(it, dict):
                    continue
                name = str(it.get("goodsName") or it.get("machineName")
                           or it.get("name") or "").strip()
                if not name:
                    continue
                try:
                    st = int(it.get("deviceWorkStatus", -1))
                except Exception:  # noqa: BLE001
                    st = -1
                left = str(it.get("endUseTimeValue") or "").strip()
                if left and left[0] in "剩还有约":
                    tail = "（%s）" % left        # 服务端已写成「剩 3 分钟」，别再套一层
                elif left:
                    tail = "（剩 %s）" % left
                else:
                    tail = ""
                state = ("空闲" if st == 10 else
                         ("使用中" + tail if st in (20, 21, 30) else "状态未知"))
                if st == 10:
                    free += 1
                bucket.append({"name": name, "status": st, "state": state})
                count += 1
            if bucket:
                groups[MACHINE_TYPE_NAMES.get(mt, "类型组 " + mt)] = bucket
        out = {"ok": True, "groups": groups, "count": count, "free": free}
        if errs and not groups:
            out = {"ok": False, "code": 1, "msg": "；".join(errs[:3])}
        return out

    async def appoint_points(self, shop_id: str, machine_type_id: str = "00") -> dict:
        """**预约点**列表（不是设备）。以前误把它当设备列表用了。"""
        """店铺下的设备点。

        **必须带 `machineTypeId`**（App 抓包是 `shopId` + `machineTypeId="00"`）——
        只发 shopId 时服务端回「参数不正确（code 1）」，这是我们之前查设备失败的原因。
        """
        sid = (shop_id or "").strip()
        if not sid:
            return {"ok": False, "code": 400, "msg": "先给我店铺编号"}
        r = await self.call(PATHS["shop_points"],
                            {"shopId": sid, "machineTypeId": str(machine_type_id)})
        if r.get("ok"):
            r["list"] = _as_list(r.get("data"), "pointList", "list", "records")
        return r


def _as_list(data, *keys) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in keys:
            v = data.get(k)
            if isinstance(v, list):
                return v
        for v in data.values():
            if isinstance(v, list):
                return v
    return []
