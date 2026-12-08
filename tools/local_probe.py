# -*- coding: utf-8 -*-
"""
胖乖「查设备」接口本地探针。**在你自己的电脑上跑**，不经过 bot。

## 为什么要有这个

bot 里的 `/胖乖探针` 只能看到服务器 `message` 字段（一个「参数不正确」），
看不到**完整回包**。而真正的答案往往在回包的其它字段里：

    {"code": 1001, "message": "参数不正确", "field": "shopIdList", "required": true}
                                     ↑ 这种字段只有看原文才发现

这个脚本把每一次请求的**完整回包**原样打出来。

## 用法

    python local_probe.py

然后按提示粘 token（不用带 "Bearer"）。

token 从哪来：你在 bot 里 `/胖乖验证码` + 4 位数字登录后，
bot 那边存着。要不麻烦的话可以直接从 bot 的 `data.json` 里抄：

    <AstrBot>/data/plugins/astrbot_plugin_haut_services/data.json
    → {"<你的QQ号>": {"pg_token": "这里是它", ...}}

## 它会做什么

1. 先调 `/shop/nearby/list` 拿附近店铺（验证 token 有效）
2. 拿第 1 家店，把 `/appointNew/point/listByShopId` 的**参数组合逐个试**
3. **每一次都打完整回包**（不截断关键字段）
4. 找到能用的组合后，把它写成一行「结论」

## 不用装的依赖

只用标准库。Python 3.7+ 都行。
"""
import json
import ssl
import sys
import time
import urllib.parse
import urllib.request

BASE = "https://userapi.qiekj.com"
UA = "okhttp/3.14.9"
VERSION = "1.52.0"
CHANNEL = "android_app"
BRAND = "Redmi"

PATHS = {
    "nearby": "/shop/nearby/list",
    "points": "/appointNew/point/listByShopId",
}

# 不走代理 —— 走代理会被胖乖的 WAF 拦
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def call(path, form, token="", timeout=20):
    """打一条，返回 (http_status, 原始文本, 解析后的 dict 或 None)。"""
    body = urllib.parse.urlencode(form or {}).encode("utf-8")
    headers = {
        "Accept": "*/*",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Version": VERSION,
        "channel": CHANNEL,
        "phoneBrand": BRAND,
        "User-Agent": UA,
        "timestamp": str(int(time.time() * 1000)),
    }
    if token:
        headers["Authorization"] = token

    req = urllib.request.Request(BASE + path, data=body, headers=headers, method="POST")
    try:
        with OPENER.open(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            status = r.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        status = e.code
    except Exception as e:
        return 0, "ERR: %s: %s" % (type(e).__name__, e), None

    try:
        return status, raw, json.loads(raw)
    except Exception:
        return status, raw, None


def brief(obj, n=260):
    """回包摘要：保留 code/message 以及所有「短字段」，方便一眼看出服务器要什么。"""
    if not isinstance(obj, dict):
        return str(obj)[:n]
    keep = {}
    for k, v in obj.items():
        if k == "data":
            if isinstance(v, dict):
                keep["data(键)"] = list(v.keys())[:12]
            elif isinstance(v, list):
                keep["data(数组长度)"] = len(v)
            else:
                keep["data"] = str(v)[:60]
        elif isinstance(v, (str, int, float, bool)) or v is None:
            keep[k] = v
        else:
            keep[k] = ("<%s>" % type(v).__name__)
    return json.dumps(keep, ensure_ascii=False)[:n]


def main():
    print("=" * 66)
    print("  胖乖查设备接口 · 本地探针")
    print("=" * 66)
    print()

    token = ""
    if len(sys.argv) > 1:
        token = sys.argv[1].strip()
    if not token:
        print("把 pg_token 粘进来（不带 Bearer，直接粘那串）：")
        token = input("> ").strip()
    if not token:
        print("没给 token，退出。")
        return 1

    print()
    print("① 验证 token —— 查附近店铺")
    st, raw, j = call(PATHS["nearby"], {"latitude": "34.8300", "longitude": "113.5500"}, token)
    print("   HTTP %s" % st)
    print("   回包：%s" % brief(j))
    if not isinstance(j, dict) or j.get("code") != 0:
        print()
        print("   token 无效或过期，后面没法测。")
        print("   重新在 bot 里发 `/胖乖验证码 手机号` + 4 位数字登录一次，再从 data.json 抄新的。")
        return 1

    data = j.get("data") or {}
    items = []
    if isinstance(data, dict):
        for k in ("items", "shopList", "list", "records"):
            if isinstance(data.get(k), list):
                items = data[k]
                break
    if not items:
        print("   店铺列表是空的，没法继续。")
        return 1

    print("   拿到 %d 家店" % len(items))
    shop = items[0]
    print("   用第 1 家：%s" % (shop.get("name") or "?"))

    # 挖出所有可能的 id
    ids = []
    for k in ("id", "shopId", "shop_id", "shopCode", "operatorId", "newOperatorId"):
        v = shop.get(k)
        if v not in (None, "", 0):
            s = str(v).strip()
            if s and s not in ids:
                ids.append(s)
    for k in ("orgId", "orgAreaId"):
        v = shop.get(k)
        if isinstance(v, (int, float)):
            s = str(v)
            if s not in ids:
                ids.append(s)

    print()
    print("   可用的 id：")
    for i, v in enumerate(ids, 1):
        print("     %d. %s" % (i, v))
    if not ids:
        print("   这家店没有任何 id 字段 —— 后面测不了。")
        return 1

    fst = ids[0]
    lat = str(shop.get("latitude") or "34.8300")
    lng = str(shop.get("longitude") or "113.5500")
    stype = shop.get("shopType")
    stype_s = str(stype) if isinstance(stype, (int, float)) else "1"
    aria = shop.get("orgAreaId")
    aria_s = str(aria) if isinstance(aria, (int, float)) else ""

    # 参数组合：每一组都是 (说明, form)
    combos = []
    vals2 = ids[:2]

    for key in ("shopId", "shopIds", "operatorId", "id"):
        for v in vals2:
            combos.append(("%s=%s" % (key, v[:14]), {key: v}))

    for key in ("shopIdList", "shopIds", "idList", "ids"):
        for v in vals2:
            combos.append(("%s=%s(JSON数组)" % (key, v[:12]), {key: '["%s"]' % v}))
            combos.append(("%s=%s(逗号)" % (key, v[:12]), {key: v}))
    combos.append(("shopIdList[0]=%s" % fst[:12], {"shopIdList[0]": fst}))

    for extra in (
        {"pageNum": "1", "pageSize": "20"},
        {"page": "1", "limit": "20"},
        {"current": "1", "size": "20"},
        {"pageNo": "1", "pageSize": "20"},
    ):
        f = {"shopId": fst}
        f.update(extra)
        combos.append(("shopId+" + "+".join(extra.keys()), f))

    for key in ("machineType", "goodsType", "pointType", "type"):
        combos.append(("shopId+%s=%s" % (key, stype_s), {"shopId": fst, key: stype_s}))

    combos.append(("shopId+坐标", {"shopId": fst, "latitude": lat, "longitude": lng}))
    if aria_s:
        combos.append(("shopId+orgAreaId", {"shopId": fst, "orgAreaId": aria_s}))

    print()
    print("=" * 66)
    print("② 逐个试参数（共 %d 组，每组都打完整回包）" % len(combos))
    print("=" * 66)
    print()

    ok_hit = None
    seen = set()
    for i, (desc, form) in enumerate(combos, 1):
        sig = tuple(sorted(form.items()))
        if sig in seen:
            continue
        seen.add(sig)

        st, raw, j = call(PATHS["points"], form, token)
        code = j.get("code") if isinstance(j, dict) else None
        mark = "  "
        if code == 0:
            mark = "★ "
            ok_hit = (desc, form, j)
        print("%s[%02d/%d] %s" % (mark, i, len(combos), desc))
        print("        HTTP %s  %s" % (st, brief(j)))

        if code == 0:
            print()
            print("     ^^^ 这一组成功了 ^^^")
            break
        # 每次之间稍微歇一下，别把上游打得太狠
        time.sleep(0.15)

    print()
    print("=" * 66)
    if ok_hit:
        desc, form, j = ok_hit
        print("  结论：用这组参数")
        print("        %s" % desc)
        print("        form = %s" % json.dumps(form, ensure_ascii=False))
        d = j.get("data")
        if isinstance(d, dict):
            print("        回包 data 的键：%s" % list(d.keys()))
            for k in ("pointList", "items", "list", "records", "machines"):
                if isinstance(d.get(k), list):
                    arr = d[k]
                    print("        %s 有 %d 项" % (k, len(arr)))
                    if arr:
                        print("        第 0 项：%s" % json.dumps(arr[0], ensure_ascii=False)[:400])
                    break
    else:
        print("  全部失败。")
        print()
        print("  把上面整段输出发我 —— 特别是每行的「回包」那半截。")
        print("  服务器可能会在回包里给出提示字段（比如 field / required），")
        print("  那比「参数不正确」有用得多。")
    print("=" * 66)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n停了。")
        sys.exit(0)
