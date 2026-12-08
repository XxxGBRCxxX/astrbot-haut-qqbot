"""二维码：把一张图解成文本，再从文本里挑出 `enc` 与活动号。

`enc` 的形态照 `04-haut-assistant/.../xxt/QrEnc.kt`（2026-11-11 从教室大屏照片解出来的真实样本）：

    https://mobilelearn.chaoxing.com/widget/sign/e?id=2000180021958&c=519814&enc=0E6DE1D130FED1A16FD2D1A41B2642F0&...

- `enc` 固定 **32 位大写 hex**，与 `c` 成对变化，**服务端算的，反推不出来**；
- 活动号在这条 URL 里叫 **`id=`**，不叫 `activeId=`（早先只认后者，扫码这条路永远填不进活动号）。

解码要第三方库，按可用性降级：
  1. `opencv-python(-headless)` 的 `QRCodeDetector`（轮子自带，推荐）；
  2. `pyzbar`（Linux 还要 apt install libzbar0）；
  3. 都没有 → 返回空串，调用方如实说「没装解码库」并给 `/学习通扫码 <链接>` 这条退路。
"""
from __future__ import annotations

import re

_OPENCV = None
_PYZBAR = None
_PROBED = False


def _probe() -> None:
    global _OPENCV, _PYZBAR, _PROBED
    if _PROBED:
        return
    _PROBED = True
    try:
        import cv2  # noqa: F401
        _OPENCV = cv2
    except Exception:
        _OPENCV = None
    try:
        from pyzbar import pyzbar  # noqa: F401
        _PYZBAR = pyzbar
    except Exception:
        _PYZBAR = None


def decoder_name() -> str:
    """当前能用的解码器名字；一个都没有回空串（给 `/学习通状态` 用）。"""
    _probe()
    if _OPENCV is not None:
        return "opencv"
    if _PYZBAR is not None:
        return "pyzbar"
    return ""


def decode_image(data: bytes) -> str:
    """图片字节 → 二维码文本；解不出回空串（不猜、不截断）。"""
    _probe()
    if not data:
        return ""
    if _OPENCV is not None:
        text = _decode_opencv(data)
        if text:
            return text
    if _PYZBAR is not None:
        text = _decode_pyzbar(data)
        if text:
            return text
    return ""


def _decode_opencv(data: bytes) -> str:
    try:
        import numpy as np

        arr = np.frombuffer(data, dtype=np.uint8)
        img = _OPENCV.imdecode(arr, _OPENCV.IMREAD_COLOR)
        if img is None:
            return ""
        det = _OPENCV.QRCodeDetector()
        try:
            ok, texts, _pts, _ = det.detectAndDecodeMulti(img)
            if ok and texts:
                for t in texts:
                    if t:
                        return str(t)
        except Exception:
            pass
        text, _pts, _ = det.detectAndDecode(img)
        return str(text or "")
    except Exception:
        return ""


def _decode_pyzbar(data: bytes) -> str:
    try:
        from io import BytesIO

        from PIL import Image

        img = Image.open(BytesIO(data))
        for item in _PYZBAR.decode(img):
            try:
                t = item.data.decode("utf-8", "replace")
            except Exception:
                t = str(getattr(item, "data", ""))
            if t:
                return t
    except Exception:
        return ""
    return ""


# ── 文本 → 参数（照 QrEnc.kt 的四种形态） ──────────────────────────
_RE_ENC_QUERY = re.compile(r"[?&]enc=([A-Za-z0-9%._-]{8,64})")
_RE_ENC_JSON = re.compile(r'"enc"\s*:\s*"([A-Za-z0-9+/=._-]{8,64})"')
_RE_ENC_PLAIN = re.compile(r"^[A-Za-z0-9+/=_-]{16,64}$")
_RE_ENC_PATH = re.compile(r"/enc([A-Za-z0-9]{8,64})")


def extract_enc(text: str) -> str:
    """从扫码结果里挑 `enc`；认不出回空串（绝不拿 activeId 冒充）。"""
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
        # 纯数字不是 enc（那多半是活动号）
        return "" if s.isdigit() else s
    m = _RE_ENC_PATH.search(s)
    if m:
        return m.group(1)
    return ""


def extract_active_id(text: str) -> str:
    """扫码结果里的活动号：`id=` 优先（实测就是这种形状），其次老形状 `activeId=`。"""
    s = (text or "").strip()
    if not s:
        return ""
    m = re.search(r"[?&]id=(\d{4,})", s)
    if m:
        return m.group(1)
    m = re.search(r"(?:[?&]|^)activeId=(\d{4,})", s)
    if m:
        return m.group(1)
    return ""


def extract_candidate(text: str) -> str:
    """扫码 URL 里那个 `c`（六位数字，与 enc 成对变化）。只提取、不猜用途。"""
    m = re.search(r"[?&]c=(\d{3,12})", (text or "").strip())
    return m.group(1) if m else ""


def describe_decode(text: str) -> str:
    """给用户的一句人话（空串 = 没解出东西）。"""
    if not (text or "").strip():
        return ""
    enc = extract_enc(text)
    if enc:
        return "已认出 enc（%d 位），可以签了" % len(enc)
    return "这段里没认出 enc（二维码内容通常是 …&enc=… 这样的地址）"
