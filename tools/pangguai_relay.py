#!/usr/bin/env python3
"""胖乖转发（自包含版）—— 跑在**国内**机器上，给境外/机房 IP 的 bot 用。

为什么需要：`userapi.qiekj.com` 对境外/机房出口回 HTTP 405 的阿里云 WAF 页；
国内宽带同一请求回 `{"code":0,"msg":"成功"}`。这是 IP 归属地问题，改代码没用。

## 起

    python pangguai_relay.py --port 8900 --key rk_xxx
    # 有公网 IP 直接连；没有就用 frp / cloudflared 把 8900 露出去
    # 自定义上游（默认 https://userapi.qiekj.com）：--base https://...

## bot 侧

    /胖乖转发 http://<国内IP>:8900/proxy rk_xxx
    # 配完会立刻打一次 /health，当场知道通没通

之后直连被 WAF 拦时会自动走这里；`/胖乖诊断` 能看到「已自动切到国内转发」。

## 协议

    POST /proxy/<胖乖路径>?<query>
    Header: X-Relay-Key: <key>            （可选 X-Pg-Token: <token>）
            可选 X-Pg-Version / X-Pg-Channel / X-Pg-PhoneBrand / X-Pg-Ua
            —— 带上就用 bot 那边的值，不带就用本文件的默认值。
               两边各写一份常量迟早会对不上（胖乖改版后一边改一边忘），所以让 bot 传。

    转发层把 query 原样拼到 https://userapi.qiekj.com/<路径> 上再 POST，回包原样返回；
    失败回 {"ok":false,"message":"…"}；上游回网页（WAF）时额外带 "waf": true 与
    "upstream_status"，bot 那边据此判断「该切转发」还是「对面真报错」。

    GET /health → {"ok":true,"service":"pangguai-relay","version":…,"base":…,"key_required":…}
"""
from __future__ import annotations

import argparse
import hmac
import json
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RELAY_VERSION = "1.1"
BASE = "https://userapi.qiekj.com"
KEY = ""

# 上游要的「像手机 App」的头；bot 传了 X-Pg-* 就用 bot 的
DEFAULT_HEADERS = {
    "Accept": "*/*",
    "Version": "1.52.0",
    "channel": "android_app",
    "phoneBrand": "Redmi",
    "User-Agent": "okhttp/3.14.9",
}
HDR_MAP = {
    "X-Pg-Version": "Version",
    "X-Pg-Channel": "channel",
    "X-Pg-PhoneBrand": "phoneBrand",
    "X-Pg-Ua": "User-Agent",
}

CTX = ssl.create_default_context()
WAF_STATUS = (403, 405, 429, 503)
STARTED = time.time()
COUNTER = {"ok": 0, "fail": 0}


class Handler(BaseHTTPRequestHandler):
    server_version = "pg-relay-self/" + RELAY_VERSION
    protocol_version = "HTTP/1.1"

    def _send(self, code: int, obj) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):  # 别把每条请求都刷到 stderr 里
        return

    def do_GET(self) -> None:
        p = self.path.split("?")[0].rstrip("/")
        if p in ("", "/health"):
            self._send(200, {
                "ok": True,
                "service": "pangguai-relay",
                "version": RELAY_VERSION,
                "base": BASE,
                "key_required": bool(KEY),
                # data 段与 relay.js 同形：插件读的是 data.version / data.relayed_ok
                "data": {
                    "version": RELAY_VERSION,
                    "runtime": "python " + sys.version.split()[0],
                    "ua": DEFAULT_HEADERS["User-Agent"],
                    "uptime_s": int(time.time() - STARTED),
                    "relayed_ok": COUNTER["ok"],
                    "relayed_fail": COUNTER["fail"],
                },
            })
            return
        self._send(404, {"ok": False, "message": "only POST /proxy/<path>, GET /health"})

    def do_POST(self) -> None:
        raw_path = self.path
        if not raw_path.startswith("/proxy/"):
            self._send(404, {"ok": False, "message": "path must be /proxy/<path>"})
            return
        if KEY:
            given = self.headers.get("X-Relay-Key", "")
            if not hmac.compare_digest(str(given), str(KEY)):
                # 401 而不是 403：与 relay.js v0.4.0-node 一致，插件按状态码给「密钥不对」
                self._send(401, {"ok": False, "message": "缺 X-Relay-Key，或者密钥不对"})
                return

        target = raw_path[len("/proxy"):]  # /common/sms/sendCode?phone=...
        if not target.startswith("/"):
            target = "/" + target
        url = BASE.rstrip("/") + target

        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)  # 丢弃 body：参数都在 query 上（放表单会回 mobile is blank）

        h = dict(DEFAULT_HEADERS)
        for src, dst in HDR_MAP.items():
            v = self.headers.get(src, "")
            if v:
                h[dst] = v
        h["Connection"] = "close"
        tok = self.headers.get("X-Pg-Token", "")
        if tok:
            h["Authorization"] = tok

        req = urllib.request.Request(url, data=b"", method="POST", headers=h)
        try:
            with urllib.request.urlopen(req, timeout=20, context=CTX) as r:
                raw = r.read()
                code = r.status
        except urllib.error.HTTPError as e:
            raw = e.read() if e.fp else b""
            code = e.code
        except Exception as e:
            self._send(502, {"ok": False, "message": "upstream error: %s" % e})
            return

        text = raw.decode("utf-8", "replace")
        try:
            j = json.loads(text)
        except Exception:
            self._send(200, {
                "ok": False,
                "waf": code in WAF_STATUS or text[:200].lstrip().lower().startswith(("<!doctype", "<html")),
                "upstream_status": code,
                "message": "upstream not json (HTTP %s): %s" % (code, text[:120]),
            })
            return
        self._send(200, j)


def main() -> None:
    global KEY, BASE
    ap = argparse.ArgumentParser(description="胖乖转发（自包含）")
    ap.add_argument("--port", type=int, default=8900)
    ap.add_argument("--key", default="", help="转发密钥，留空则不校验")
    ap.add_argument("--base", default=BASE, help="上游地址，默认 https://userapi.qiekj.com")
    a = ap.parse_args()
    KEY = a.key
    BASE = a.base.rstrip("/")
    srv = ThreadingHTTPServer(("0.0.0.0", a.port), Handler)
    print("胖乖转发 v%s 已启动：http://0.0.0.0:%d/proxy  上游=%s  key=%s"
          % (RELAY_VERSION, a.port, BASE, "(不校验)" if not KEY else "已设置"))
    print("自检：curl -s http://127.0.0.1:%d/health" % a.port)
    srv.serve_forever()


if __name__ == "__main__":
    main()
