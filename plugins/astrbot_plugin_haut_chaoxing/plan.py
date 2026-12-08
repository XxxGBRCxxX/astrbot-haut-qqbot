"""纯逻辑：二维码真伪判定、提醒文案、签到报告。**不 import aiohttp / astrbot，可单测。**

2026-11-11 的产品口径（用户定的，别改回去）：
  1. **只认学习通签到码**：解出来的文本必须同时有 `enc` 和学习通的特征（chaoxing 域名 /
     `/widget/sign` / `/pptSign/` / 整串就是那段值）—— 别的二维码（微信、群链接、支付码）一律不当签到；
  2. **签到成功就结束识别**：某个活动只要有人签上了，就不再看图、不再重试；
  3. 一个人可以登录**多个**学习通账号；
  4. 报告分三块：**签上了 / 没签上 / 没有这门课**；号码一律 `前三位****后两位`。
"""
from __future__ import annotations

import re
from datetime import datetime

KIND_QR = "qr"
KIND_LOCATION = "location"
KIND_CODE = "code"
KIND_NORMAL = "normal"

KIND_LABEL = {
    KIND_QR: "二维码签到",
    KIND_LOCATION: "位置签到",
    KIND_CODE: "签到码签到",
    KIND_NORMAL: "普通签到",
}

# 学习通签到码的特征：域名 / 路径 / 参数名。
# 加得很克制：只认这几个，宁可漏也不要把别人的二维码当签到去签。
XXT_MARKERS = (
    "chaoxing.com",
    "mobilelearn",
    "/widget/sign",
    "/pptsign/",
    "pptsign",
    "stusignajax",
    "activeid=",
)

_RE_ENC_QUERY = re.compile(r"[?&]enc=([A-Za-z0-9%._-]{8,64})")
_RE_ENC_JSON = re.compile(r'"enc"\s*:\s*"([A-Za-z0-9+/=._-]{8,64})"')
_RE_ENC_PLAIN = re.compile(r"^[A-Za-z0-9+/=_-]{16,64}$")
_RE_ENC_PATH = re.compile(r"/enc([A-Za-z0-9]{8,64})")


def kind_of(other_id: str, sign_code: str = "") -> str:
    o = str(other_id or "").strip()
    if o == "2":
        return KIND_QR
    if o == "4":
        return KIND_LOCATION
    if o == "5":
        return KIND_CODE
    if str(sign_code or "").strip():
        return KIND_CODE
    return KIND_NORMAL


def extract_enc(text: str) -> str:
    """从扫码结果里挑 `enc`。四种形态见 `qr.py`（同一套正则这里也留一份，纯逻辑自测用）。"""
    s = (text or "").strip()
    if not s:
        return ""
    m = _RE_ENC_QUERY.search(s)
    if m:
        from urllib.parse import unquote

        return unquote(m.group(1))
    m = _RE_ENC_JSON.search(s)
    if m:
        return m.group(1)
    if _RE_ENC_PLAIN.match(s):
        return "" if s.isdigit() else s
    m = _RE_ENC_PATH.search(s)
    if m:
        return m.group(1)
    return ""


def is_xxt_sign_text(text: str) -> bool:
    """**只认学习通签到码**：有 enc，且带学习通特征（或整串就是那段值）。"""
    s = (text or "").strip()
    if not s or not extract_enc(s):
        return False
    low = s.lower()
    if any(k in low for k in XXT_MARKERS):
        return True
    # 有人只贴了「那一段值」，那就没有域名可判 —— 只有整串确实是一个 enc 值时才认
    return bool(_RE_ENC_PLAIN.match(s))


def mask_phone(uname: str) -> str:
    """手机号前三位 + 四个星号 + 后两位（`150****24`）。不是手机号的按普通打码。"""
    u = str(uname or "").strip()
    if len(u) == 11 and u.isdigit():
        return u[:3] + "****" + u[-2:]
    if len(u) >= 5:
        return u[:2] + "***" + u[-2:]
    return u or "（未命名）"


def dedupe_key(active_id: str, now: datetime = None) -> str:
    now = now or datetime.now()
    return now.strftime("%Y-%m-%d") + ":" + str(active_id or "").strip()


def fm_dur(minutes) -> str:
    try:
        m = int(minutes)
    except Exception:
        return "说不清"
    if m <= 0:
        return "已结束/即将结束"
    if m < 60:
        return "约 %d 分钟" % m
    return "约 %d 小时 %d 分" % (m // 60, m % 60)


def remaining_minutes(start_ts, duration_sec, now_ts) -> int:
    """剩余分钟：认不出就回 -1（调用方据此不写剩余时间，而不是编一个）。"""
    try:
        start = float(start_ts)
        dur = float(duration_sec or 0)
    except Exception:
        return -1
    if dur <= 0:
        return -1
    left = start + dur - float(now_ts)
    if left < 0:
        return 0
    return int(left // 60)


def reminder_text(course: str, kind: str, remaining: int = -1,
                  need_code: bool = False, active_id: str = "") -> str:
    """群里那条提醒的正文（@ 由 OneBot 的 at 段负责，不塞在这里）。"""
    label = KIND_LABEL.get(kind, "签到")
    lines = ["【学习通·%s】%s" % (label, course or "（没拿到课程名）")]
    if remaining >= 0:
        lines.append("剩余：" + fm_dur(remaining))
    if kind == KIND_QR:
        lines.append("这条要扫码：把老师屏幕上的**学习通签到二维码**拍照发到本群，"
                     "我会自动给所有已登录账号签（只认学习通的码，别的图不理会）。")
        lines.append("也可 /扫码签到 <二维码里的链接> 直接签。")
    elif kind == KIND_CODE:
        lines.append("这条要签到码：" + ("服务端已经给出，直接用 /签到 签即可。"
                                   if not need_code else
                                   "先发 /签到要求 <活动id> 取码，再 /签到 <活动id> <码>。"))
    elif kind == KIND_LOCATION:
        lines.append("这条按配置的坐标签：/签到 %s" % (active_id or "<活动id>"))
    else:
        lines.append("这条不用额外东西：直接 /签到 %s" % (active_id or "<活动id>"))
    if active_id:
        lines.append("活动 id：%s" % active_id)
    return "\n".join(lines)


def split_results(results) -> dict:
    """[(显示名, 成功?, 原话, 没有该课程?)] → 三块名单。"""
    ok, fail, noc = [], [], []
    for item in results or []:
        try:
            name, good, msg = item[0], item[1], item[2]
            no_course = bool(item[3]) if len(item) > 3 else False
        except Exception:
            continue
        if no_course:
            noc.append((str(name), str(msg or "")))
        elif good:
            ok.append((str(name), ""))
        else:
            fail.append((str(name), str(msg or "")))
    return {"ok": ok, "fail": fail, "no_course": noc}


def report_text(course: str, kind: str, results, show_fail: bool = True) -> str:
    """签到报告。**没有任何人签上就回空串**（群里不刷屏）；有成功时把三块都列出来。"""
    s = split_results(results)
    if not s["ok"]:
        return ""
    label = KIND_LABEL.get(kind, "签到")
    head = "✅ 学习通%s%s" % (label, ("：" + course) if course else "")
    lines = [head]
    lines.append("已签上（%d）：%s" % (len(s["ok"]), "、".join(n for n, _ in s["ok"])))
    if show_fail and s["fail"]:
        bits = []
        for n, msg in s["fail"]:
            why = (msg or "").strip().replace("\n", " ")[:40]
            bits.append("%s（%s）" % (n, why) if why else n)
        lines.append("没签上（%d）：%s" % (len(bits), "、".join(bits)))
    if s["no_course"]:
        lines.append("没有这门课（%d）：%s" % (len(s["no_course"]),
                                            "、".join(n for n, _ in s["no_course"])))
    return "\n".join(lines)


def notice(results, kind: str) -> str:
    """兼容旧调用：等同 report_text（成功才回话）。"""
    return report_text("", kind, results)


def merge_reminders(items) -> str:
    """一轮里多条新签到 → **一条**提醒（@ 只发一次）。

    items: [(课程名, kind, 剩余分钟, 活动id)]
    """
    items = [x for x in (items or []) if x]
    if not items:
        return ""
    if len(items) == 1:
        course, kind, remain, aid = items[0]
        return reminder_text(course, kind, remain, active_id=aid)
    lines = ["【学习通】一下子来了 %d 条签到：" % len(items)]
    for i, (course, kind, remain, aid) in enumerate(items, 1):
        label = KIND_LABEL.get(kind, "签到")
        tail = ("（%s）" % fm_dur(remain)) if isinstance(remain, int) and remain >= 0 else ""
        lines.append("%d. %s —— %s%s　id=%s" % (i, course or "（没拿到课程名）", label, tail, aid))
    if any(k == KIND_QR for _c, k, _r, _a in items):
        lines.append("其中二维码签到：把老师屏幕上的学习通二维码拍照发到本群即可自动签。")
    return "\n".join(lines)


def image_key(data: bytes) -> str:
    """图片去重键：同一张图 5 分钟内不要重复签（转发一次签一遍会把服务端打烦）。"""
    import hashlib
    return hashlib.sha256(data or b"").hexdigest()[:16]


def sign_line(idx: int, course: str, title: str, kind: str = "", remain: int = -1,
              aid: str = "") -> str:
    """一行签到：**`序号. 课程-签到名`**，后面再补类型/剩余/id（用户要的格式就前半段）。"""
    head = "%d. %s-%s" % (idx, course or "（没拿到课程名）", title or "（没拿到签到名）")
    bits = []
    if kind:
        bits.append(KIND_LABEL.get(kind, kind))
    if isinstance(remain, int) and remain >= 0:
        bits.append("剩" + fm_dur(remain).replace("约 ", ""))
    if aid:
        bits.append("id=" + str(aid))
    return head + (("　[" + " / ".join(bits) + "]") if bits else "")


def queue_text(lines) -> str:
    """「开始签到」那条回话：列出来 + 教怎么发图。"""
    lines = [x for x in (lines or []) if x]
    if not lines:
        return "现在没有待签的**二维码**签到（别的类型用 /签到列表 看，或直接 /签到 <id>）。"
    return ("进入扫码签到：只列没签到的二维码签到（%d 条）\n%s\n\n"
            "把老师屏幕上的学习通二维码拍照发到群里，我按这个顺序**一个一个试**；"
            "签上一条就报一条。\n（不抓了发 /结束签到）" % (len(lines), "\n".join(lines)))


def place_row(idx: int, p: dict, current: str = "") -> str:
    """一行快捷定位点：`1. 莲4号教学楼 34.8300, 113.5500 · 备注（当前）`。"""
    label = str((p or {}).get("label") or "")
    lat, lng = str((p or {}).get("lat") or ""), str((p or {}).get("lng") or "")
    note = str((p or {}).get("note") or "").strip()
    tail = ("  " + lat + ", " + lng) if lat and lng else "  （没坐标）"
    if note:
        tail += " · " + note
    if current and label == current:
        tail += "　← 当前"
    return "%d. %s%s" % (idx, label or "（没名字）", tail)


def find_place(places, name: str):
    """按名字找工作点（也认「第N个」和包含匹配）。找不到回 None。"""
    name = str(name or "").strip()
    if not name:
        return None
    for p in places or []:
        if str(p.get("label") or "") == name:
            return p
    for p in places or []:
        if name and name in str(p.get("label") or ""):
            return p
    return None


def place_help() -> str:
    return ("快捷定位点（位置签到用，工大小助手那套）：\n"
            "/签到地点　　　　列出已存的点\n"
            "/签到地点 加 名字 纬度 经度 [备注]\n"
            "/签到地点 删 名字　/签到地点 用 名字（用 清 = 不指定）\n"
            "签的时候也能临时指定：/签到 <活动id> <地点名>")


def qr_ready_text(pending: int) -> str:
    if pending <= 0:
        return ""
    return "有 %d 个二维码签到在等图：把学习通的签到二维码拍照发到本群即可自动签。" % pending


def parse_at_list(raw) -> list:
    """`at_qq` 配置 → 去重后的 QQ 号字符串列表（非数字丢掉，不猜）。"""
    if isinstance(raw, str):
        items = [x for x in raw.replace("，", ",").split(",")]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        return []
    out = []
    for x in items:
        s = str(x or "").strip()
        if s.isdigit() and s not in out:
            out.append(s)
    return out
