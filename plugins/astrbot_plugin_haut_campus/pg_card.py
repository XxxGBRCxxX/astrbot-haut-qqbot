# -*- coding: utf-8 -*-
"""胖乖生活（洗衣机/吹风机）的图片卡：店铺列表 / 设备列表 / 诊断。

版式与配色统一走 `cardstyle`（日间/夜间/自动），这里只负责把接口数据排成块。
纯函数，不碰网络，可直接单测。
"""
from __future__ import annotations

import time


def _cs():
    """取 cardstyle（顶层不 import：它一失败会把整个插件的相对导入带崩）。

    先按普通 import，失败就按文件路径加载同目录的 cardstyle.py。
    """
    try:
        import cardstyle  # noqa: F401
        return cardstyle
    except Exception:  # noqa: BLE001
        import importlib.util
        import os
        import sys

        name = "cardstyle"
        if name in sys.modules:
            return sys.modules[name]
        here = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(here, "cardstyle.py")
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod


def _num(v, default=None):
    try:
        return int(float(v))
    except Exception:  # noqa: BLE001
        return default


def _shop_name(s: dict) -> str:
    return str(s.get("shopName") or s.get("name") or "（没名字）")


def _shop_id(s: dict) -> str:
    return str(s.get("shopId") or s.get("id") or "")


def _shop_extra(s: dict) -> str:
    bits = []
    free = _num(s.get("freeCount"))
    total = _num(s.get("totalCount")) or _num(s.get("deviceCount"))
    if total is not None:
        bits.append("空闲 %s/%s" % (free if free is not None else "?", total))
    elif free is not None:
        bits.append("空闲 %s" % free)
    dist = _num(s.get("distance"))
    if dist:
        bits.append("%d m" % dist if dist < 1000 else "%.1f km" % (dist / 1000.0))
    addr = str(s.get("address") or s.get("shopAddress") or "").strip()
    if addr:
        bits.append(addr)
    return " · ".join(bits)


def build_shops(shops, campus: str = "", page: int = 1, size: int = 10) -> tuple:
    """`/胖乖店铺` 的卡：序号 + 名字 + 空闲/距离/地址。"""
    lines = []
    for i, s in enumerate(shops or (), 1):
        extra = _shop_extra(s or {})
        lines.append("%d. %s%s" % (i, _shop_name(s or {}), ("　" + extra) if extra else ""))
    secs = [("附近的洗衣机/吹风机", lines or ["这一页没有店铺"]),
            ("怎么用", ["看设备：/胖乖设备 <序号>（例如 /胖乖设备 1）",
                        "换位置：/胖乖店铺 嵩山路 ｜ /胖乖店铺 纬度 经度"])]
    head = ("%s · " % campus) if campus else ""
    sub = [head + "第 %d 页（每页 %d 家）" % (page, size)]
    return ("胖乖生活 · 附近店铺", sub, secs)


def _point_line(i: int, p: dict) -> str:
    name = str(p.get("pointName") or p.get("name") or p.get("deviceName")
               or p.get("machineName") or ("设备 %d" % i))
    state = p.get("status", p.get("workingState", p.get("pointStatus", p.get("state"))))
    label = ""
    if isinstance(state, str) and state.strip():
        label = state.strip()
    elif isinstance(state, int):
        label = {0: "空闲", 1: "使用中", 2: "离线"}.get(state, "状态 %d" % state)
    if not label:
        for k in ("free", "isFree", "idle"):
            if k in p:
                label = "空闲" if str(p.get(k)).lower() in ("true", "1") else "使用中"
                break
    money = p.get("price", p.get("cost", p.get("unitPrice")))
    bits = [label or "状态未知"]
    if money not in (None, ""):
        bits.append("价格 %s" % money)
    return "%d. %s　[%s]" % (i, name, " · ".join(bits))


def build_points(shop: dict, groups, count: int = 0, free: int = 0) -> tuple:
    """`/胖乖设备` 的卡：**按设备类型分组**（洗衣机/烘干机/吹风机…）。

    Args:
        groups: {类型名: [{"name": "001", "state": "空闲"|"使用中（剩 3 分钟）"|"状态未知"}]}
        count: 设备总数；free: 空闲数。
    """
    secs = []
    for tname, items in (groups or {}).items():
        lines = []
        for i, d in enumerate(items, 1):
            state = str(d.get("state") or "状态未知")
            lines.append("%d. %s　[%s]" % (i, d.get("name") or "设备", state))
        if lines:
            secs.append((str(tname), lines))
    if not secs:
        secs = [("设备", ["这家店没查到设备（可能是别的机型组，或设备没接入）"])]
    total = count or sum(len(v or ()) for v in (groups or {}).values())
    head = "设备 %d 台" % total
    if groups:
        head += "，空闲 %d 台" % (free if free is not None else 0)
    secs.append(("怎么用", ["设备上的二维码就是胖乖签到用的；这里只查状态，不代操作"]))
    return ("胖乖生活 · 店铺设备", [head, "店铺编号：" + str(shop.get("id") or "")], secs)


def build_diag(pairs) -> tuple:
    secs = [("诊断", ["%s：%s" % (k, v) for k, v in (pairs or ())])]
    return ("胖乖生活 · 诊断", [], secs)


def render(title, subtitle, sections, mode: str = "auto"):
    """统一出口：PNG 字节；画不出来回 None（调用方退回文字）。"""
    try:
        cs = _cs()
    except Exception:  # noqa: BLE001
        return None
    return cs.render_report(title, subtitle, sections,
                            footer="胖乖生活 · " + time.strftime("%m-%d %H:%M"), mode=mode)


def available() -> bool:
    try:
        return bool(_cs().available())
    except Exception:  # noqa: BLE001
        return False
