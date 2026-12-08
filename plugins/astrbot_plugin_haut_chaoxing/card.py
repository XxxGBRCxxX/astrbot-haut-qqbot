# -*- coding: utf-8 -*-
"""学习通各条命令的**卡片（图片）版**——版式与配色统一交给 `cardstyle`。

为什么单独一层：主程序里只该出现「取数据 → 交给这里排 → 发图」，
配色/字号/夜间模式都别散到命令里（否则加夜间模式必然改漏）。
每个 `build_*` 都是**纯函数**（不碰网络、不碰文件），可以直接单测。
"""
from __future__ import annotations

import time

try:                                    # 正常情况：同目录已在 sys.path / 是包的一部分
    import cardstyle as cs
    import plan
except Exception:                        # 兜底：按文件路径加载（与 main.py 同一套思路）
    import os as _os
    import sys as _sys
    import importlib.util as _iu

    def _load_sibling(name: str):
        here = _os.path.dirname(_os.path.abspath(__file__))
        path = _os.path.join(here, name + ".py")
        if name in _sys.modules:
            return _sys.modules[name]
        spec = _iu.spec_from_file_location(name, path)
        mod = _iu.module_from_spec(spec)
        _sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod

    cs = _load_sibling("cardstyle")
    plan = _load_sibling("plan")


def footer() -> str:
    return "学习通签到 · " + time.strftime("%m-%d %H:%M")


def _dur(secs) -> str:
    try:
        return plan.fm_dur(int(secs)).replace("约 ", "")
    except Exception:  # noqa: BLE001
        return ""


def _row(idx: int, r: dict, n_acc: int, signed: dict) -> str:
    """一条签到：`序号. 签到名　[类型 / 剩余 / id / 已签 x/y]`。"""
    bits = [plan.KIND_LABEL.get(r.get("kind") or "", r.get("kind") or "签到")]
    remain = r.get("remain")
    if isinstance(remain, int) and remain >= 0:
        bits.append(("剩" + _dur(remain)) if remain else "马上结束")
    bits.append("id=" + str(r.get("aid") or ""))
    if n_acc:
        bits.append("已签 %d/%d" % (len((signed or {}).get(r.get("aid")) or {}), n_acc))
    return "%d. %s　[%s]" % (idx, r.get("title") or "（没拿到签到名）", " · ".join(bits))


def _is_qr(k) -> bool:
    """kind 可能是代码（qr）也可能是标签（二维码签到），两种都认。"""
    k = str(k or "")
    return k == plan.KIND_QR or k == plan.KIND_LABEL.get(plan.KIND_QR)


def build_list(rows, n_acc: int, signed: dict) -> tuple:
    """`/签到列表`：按课程分组，同一门课的多条签到收在一块。"""
    groups, order = {}, []
    for r in rows or ():
        c = r.get("course") or "（没拿到课程名）"
        if c not in groups:
            groups[c] = []
            order.append(c)
        groups[c].append(r)
    secs, i = [], 0
    qr = sum(1 for r in (rows or ()) if _is_qr(r.get("kind")))
    for c in order:
        lines = []
        for r in groups[c]:
            i += 1
            lines.append(_row(i, r, n_acc, signed))
        secs.append((c, lines))
    sub = ["共 %d 条签到（二维码 %d 条）%s"
           % (len(rows or ()), qr, "· %d 个账号" % n_acc if n_acc else "")]
    return ("学习通签到", sub, secs)


def build_require(aid: str, course: str, kind: str, info: dict, places=None) -> tuple:
    """`/签到要求`。"""
    info = info or {}
    lines = ["方式：%s（otherId=%s）" % (plan.KIND_LABEL.get(kind, kind or "?"),
                                     info.get("other_id") or "?")]
    if info.get("sign_code"):
        lines.append("签到码：%s" % info["sign_code"])
    if info.get("location"):
        lines.append("位置：%s" % info["location"])
        if info.get("lat") or info.get("lng"):
            lines.append("坐标：%s, %s" % (info.get("lat") or "?", info.get("lng") or "?"))
    secs = [("这次要什么", lines)]
    if kind == plan.KIND_LOCATION:
        names = [str(p.get("label") or "") for p in (places or ())[:8]]
        secs.append(("快捷定位点", names or ["还没有：/签到地点 加 名字 纬度 经度"]))
    if kind == plan.KIND_QR:
        secs.append(("怎么签", ["把老师屏幕上的二维码拍照发到群里，我给每个账号签一次"]))
    elif kind == plan.KIND_CODE:
        secs.append(("怎么签", ["/签到 %s <4位签到码>" % aid]))
    elif kind == plan.KIND_LOCATION:
        secs.append(("怎么签", ["/签到 %s（会用选中的快捷定位点）" % aid]))
    sub = ["活动 %s%s" % (aid, ("· " + course) if course else "")]
    return ("签到要求", sub, secs)


def build_acts(picked, acts_by_course) -> tuple:
    """`/签到活动`：每门课一块，标出哪些像签到。"""
    secs = []
    for cid, clid, name, _t in picked or ():
        acts = (acts_by_course or {}).get(cid) or []
        if isinstance(acts, str):          # 拉取失败时这里放的是原因
            secs.append((name, ["拉活动失败：" + acts]))
            continue
        lines = []
        for a in acts[:8]:
            typ = str(a.get("activeType") or "")
            mark = "签到" if typ in ("2", "") else ("活动" + typ)
            lines.append("· %s　[%s] id=%s" % (a.get("nameOne") or a.get("name") or "（无名）",
                                               mark, a.get("id") or ""))
        secs.append((name, lines or ["这门课现在没有活动"]))
    return ("课程活动", ["共 %d 门课" % len(picked or ())], secs)


def build_accounts(by_owner: dict, total: int) -> tuple:
    """`/签到账号`：按 QQ 归组，手机号打码。"""
    secs = []
    for owner, items in (by_owner or {}).items():
        who = owner if owner == "未知QQ" else ("QQ " + str(owner))
        lines = []
        for a in items:
            lines.append("· %s%s" % (plan.mask_phone(a.get("uname") or ""),
                                     "" if a.get("enabled", True) else "（停用）"))
        secs.append((who, lines))
    return ("学习通账号", ["共 %d 个，挂在 %d 个 QQ 名下" % (total, len(by_owner or {}))], secs)


def build_status(pairs, pend=None) -> tuple:
    """`/签到状态`：一眼看健康度。"""
    secs = [("状态", ["%s：%s" % (k, v) for k, v in (pairs or ())])]
    if pend:
        lines = []
        for aid, it in list(pend.items())[:5]:
            left = int((float(it.get("exp") or 0) - time.time()) / 60)
            lines.append("· %s %s（还能等 %d 分钟）" % (aid, it.get("course") or "", max(0, left)))
        secs.append(("在等图的签到", lines))
    return ("签到状态", [], secs)


def render(title: str, subtitle, sections, mode: str = "auto"):
    """统一入口：返回 PNG 字节；画不出来回 None（调用方退回文字）。"""
    return cs.render_report(title, subtitle, sections, footer(), mode=mode)


def available() -> bool:
    return cs.available()
