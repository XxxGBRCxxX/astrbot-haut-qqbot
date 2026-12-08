"""闪动校园（api.huachenjie.com）只读客户端。

## 来源

协议来自 https://github.com/windyxyz/shandong_school-8.6.8（8.6.8 / Build 26082519）：
  · 签名：`sha256(json)` 十六进制**首尾 8 位互换** → AES-256-CBC(KEY, IV) → Base64
  · 公共参数：modelName / appVersion / buildVersion / channel / appCode / deviceId /
              systemVersion / platform / timestamp
  · 头：`sign`、`Content-Type: application/json`、`Authorization`（登录后拿到的 token）
  · KEY = `F44B0282BEA83557`，IV = `01234ABCDEF56789`，密钥不足 32 字节补 \\x00

**加密库**：原项目用 pycryptodome；这里改用 AstrBot 自带的 `cryptography`，
两套实现产出**逐字节相同**（已用同一输入对照验证过），少装一个依赖。

## 边界（重要）

- 只做**只读查询**：用户信息、累计统计、阳光跑/自由跑记录、校园围栏、排行榜。
- **不实现** `run_cli.py` 那套「模拟跑步打卡」——那属于代跑，明确不做。
- 登录需要 **OpenCV 滑块人机验证**，插件里不做；请用仓库的 `login_cli.py` 跑一次，
  或从 App 抓包拿到 `Authorization`，再用 `/跑步 登录 <token>` 交给插件。
"""

from __future__ import annotations

import base64
import hashlib
import json
import time

try:
    from cryptography.hazmat.primitives import padding as _padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    CRYPTO_OK = True
except Exception:
    CRYPTO_OK = False

try:
    import aiohttp
except Exception:
    aiohttp = None

BASE = "https://api.huachenjie.com"
KEY = "F44B0282BEA83557"
KEY_CAPTCHA = "Ukp3hmSe7BmMcgbE"
IV = "01234ABCDEF56789"
APP_VER = "8.6.8"
BUILD_VER = "26082519"
APP_CODE = "SD001"
DEVICE_ID = "7a3f91c2d8e64b5fa104ce7392bd6e81"
MODEL = "SM|SM-A5460"
SYS_VER = "15"

ERR_HINTS = {
    1537: "这台设备的指纹被学校拉黑了（仓库默认 deviceId 已被全校用烂）。"
          "要么在配置里填你自己手机的 deviceId，要么直接用 App 抓 Authorization 发 token。",
    1006: "提交太快被风控挡了（手速太快）。等 1~2 分钟再试，别连续点。",
    1002: "账号或密码不对。",
    1101: "滑块没过（再试一次；手机震动/屏幕缩放会影响识别）。",
}

PATHS = {
    "user": "/run-front/account/queryCommonUserInfo",
    "summary": "/run-front/run/queryRunRecordCount",
    "sun": "/run-front/run/pageSunRunRecord",
    "free": "/run-front/run/pageFreeRunRecordList",
    "fences": "/run-front/school/querySchoolFences",
    "school": "/run-front/api/school/details",
    "rank_distance": "/run-front/rank/distance",
    "rank_progress": "/run-front/rank/runProgress",
    "credits": "/run-front/creditBook/notes",
    "semesters": "/run-front/attend/semesterSelector",
    "ai_categories": "/run-front/ai/getAICategory",
    "ai_records": "/run-front/ai/pageRecordList",
}


def _key_bytes() -> bytes:
    b = KEY.encode("utf-8")
    return b if len(b) == 32 else b.ljust(32, b"\x00")[:32]


def _reorder_sha256(text: str) -> str:
    """Java h58.c：sha256 十六进制，首 8 位与末 8 位互换。"""
    h = hashlib.sha256((text or "").encode("utf-8")).hexdigest().lower()
    if len(h) < 16:
        return h
    return h[-8:] + h[8:-8] + h[:8]


def compute_sign(payload_json: str) -> str:
    """HTTP 头 `sign`。与 pycryptodome 实现逐字节一致（已对照）。"""
    if not CRYPTO_OK:
        return ""
    raw = _reorder_sha256(payload_json).encode("utf-8")
    padder = _padding.PKCS7(128).padder()
    data = padder.update(raw) + padder.finalize()
    enc = Cipher(algorithms.AES(_key_bytes()), modes.CBC(IV.encode("utf-8"))).encryptor()
    return base64.b64encode(enc.update(data) + enc.finalize()).decode("ascii")


def common_params() -> dict:
    return {
        "modelName": MODEL,
        "appVersion": APP_VER,
        "buildVersion": BUILD_VER,
        "channel": "other",
        "appCode": APP_CODE,
        "deviceId": DEVICE_ID,
        "systemVersion": SYS_VER,
        "platform": "2",
        "timestamp": str(int(time.time() * 1000)),
    }


def build_request(path_key: str, token: str = "", extra: dict | None = None):
    """返回 (url, headers, body_str)。"""
    path = PATHS.get(path_key, path_key)
    payload = common_params()
    if extra:
        payload.update(extra)
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "ShanDong/%s (lge;Android %s)" % (APP_VER, SYS_VER),
        "sign": compute_sign(body),
        "Connection": "Keep-Alive",
    }
    if token:
        headers["Authorization"] = token
    return BASE + path, headers, body


async def query(path_key: str, token: str, satoken: str = "", extra: dict | None = None,
                timeout: int = 20):
    """POST 一个接口；返回 (ok, data_or_error)。

    ⚠️ 只带 `Authorization` 会回 `code 1516 请登录后操作！`——
       实测**必须**再带 `satoken` 头（Cookie 里放没用）。
    """
    if aiohttp is None:
        return False, "服务器缺 aiohttp"
    if not CRYPTO_OK:
        return False, "服务器缺 cryptography（算不了签名）"
    url, headers, body = build_request(path_key, token, extra)
    if satoken:
        headers["satoken"] = satoken
    try:
        async with aiohttp.ClientSession() as sess:
            async with sess.post(url, data=body.encode("utf-8"), headers=headers,
                                 timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                text = await r.text(errors="ignore")
    except Exception as e:
        return False, "请求失败：%s（%s）" % (e, type(e).__name__)
    try:
        data = json.loads(text)
    except Exception:
        return False, "HTTP %s｜%s" % (getattr(r, "status", "?"), text[:160])
    if str(data.get("code")) not in ("0", "200", "None") and data.get("success") is not True:
        msg = data.get("msg") or data.get("message") or ""
        if not msg and str(data.get("code")) in ("401", "-1"):
            msg = "token 失效或没登录"
        return False, msg or ("接口回了 code=%s" % data.get("code"))
    return True, data


def pick(data, *keys, default=None):
    """从返回里按常见位置取值（data / data.data / data.rows…）。"""
    if not isinstance(data, dict):
        return default
    layers = [data]
    for k in ("data", "result", "rows"):
        v = layers[-1].get(k) if isinstance(layers[-1], dict) else None
        if isinstance(v, dict):
            layers.append(v)
    for layer in layers:
        if not isinstance(layer, dict):
            continue
        for k in keys:
            if k in layer and layer[k] not in (None, ""):
                return layer[k]
    return default


def fmt_distance(meters) -> str:
    try:
        v = float(meters)
        return "%.2f 公里" % (v / 1000.0)
    except Exception:
        return str(meters)


def fmt_pace(sec_per_km) -> str:
    """326 → 5'26\"/km"""
    try:
        v = int(float(sec_per_km))
        return "%d'%02d\"/公里" % (v // 60, v % 60)
    except Exception:
        return ""


def decrypt_field(cipher_b64: str) -> str:
    """服务端会把姓名/学号/手机号 AES 加密回来（KEY 与签名同一把）。"""
    if not CRYPTO_OK or not cipher_b64:
        return ""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes as _m
        dec = Cipher(algorithms.AES(_key_bytes()), _m.CBC(IV.encode("utf-8"))).decryptor()
        raw = dec.update(base64.b64decode(cipher_b64)) + dec.finalize()
        pad = raw[-1]
        if 1 <= pad <= 16:
            raw = raw[:-pad]
        return raw.decode("utf-8", errors="ignore")
    except Exception:
        return ""


def fmt_summary(data) -> list:
    """累计统计（真实字段：totalDistance 米 / totalDuration 秒 / checkDays / bestPace 秒每公里）。"""
    d = data.get("data") if isinstance(data, dict) else None
    if not isinstance(d, dict):
        d = {}
    rows = []
    if d.get("totalDistance") is not None:
        rows.append(("累计里程", fmt_distance(d["totalDistance"])))
    if d.get("checkDays") is not None:
        rows.append(("打卡天数", "%s 天" % d["checkDays"]))
    if d.get("totalDuration") is not None:
        try:
            rows.append(("累计时长", "%d 分钟" % (int(float(d["totalDuration"])) // 60)))
        except Exception:
            pass
    if d.get("bestPace"):
        rows.append(("最好配速", fmt_pace(d["bestPace"])))
    if d.get("totalCalorie") is not None:
        try:
            rows.append(("消耗", "%.0f 千卡" % (float(d["totalCalorie"]) / 1000.0)))
        except Exception:
            pass
    if not rows:
        rows.append(("原始返回", json.dumps(data, ensure_ascii=False)[:200]))
    return rows


def _ms_to_date(ms) -> str:
    try:
        import datetime
        return datetime.datetime.fromtimestamp(float(ms) / 1000.0).strftime("%m-%d %H:%M")
    except Exception:
        return str(ms)


def fmt_records(data, limit: int = 8) -> list:
    """阳光跑/自由跑：data.list[]，字段 distance(米) / pace(秒每公里) / startTime(毫秒) / status。"""
    rows = None
    if isinstance(data, dict):
        d = data.get("data")
        if isinstance(d, dict):
            rows = d.get("list")
        elif isinstance(d, list):
            rows = d
    if not isinstance(rows, list):
        return ["原始返回：" + json.dumps(data, ensure_ascii=False)[:200]]
    out = []
    for r in rows[:limit]:
        if not isinstance(r, dict):
            continue
        line = "%s　%s" % (_ms_to_date(r.get("startTime")), fmt_distance(r.get("distance")))
        if r.get("pace"):
            line += "　配速 " + fmt_pace(r["pace"])
        if r.get("duration"):
            line += "　%d 分钟" % (int(float(r["duration"])) // 60)
        st = r.get("status")
        if st not in (None, ""):
            line += "　状态%s" % st
        out.append(line.strip())
    return out or ["（这一页没有记录）"]


def fmt_fences(data) -> list:
    rows = data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return ["原始返回：" + json.dumps(data, ensure_ascii=False)[:200]]
    out = []
    for f in rows[:8]:
        if not isinstance(f, dict):
            continue
        name = f.get("fenceName") or "围栏"
        sub = f.get("subSchoolName") or ""
        out.append("· %s%s（%s）" % (name, (" @" + sub) if sub else "", f.get("fenceCode") or ""))
    return out or ["（没有围栏数据）"]
