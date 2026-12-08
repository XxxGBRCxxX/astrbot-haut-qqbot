"""把下好的文件发到群/私聊，并在若干秒后自动撤回（2026-10-23）。

为什么单独一个文件：这段逻辑只在「QQ/OneBot 这一侧」有意义，跟下载引擎无关；
而且撤回要走 **消息 id**，AstrBot 的 `event.send()` 不返回 id，所以这里直接用
`bot.call_action("send_group_msg"/"send_private_msg")` 拿回执里的 `message_id`。

## 路径 vs base64（2026-10-23 现场踩到）

OneBot 实现（NapCat / Lagrange）**在它自己的进程/容器里**打开 `file` 指向的路径。
AstrBot 在 Docker 里、NapCat 在另一个容器时，`/AstrBot/data/.../geek.zip` 在 NapCat 那边不存在，
于是回 `ENOENT: no such file or directory`。

所以这里分两步：
  1. 先用 `file://` 路径发（同机/同容器/挂了共享卷时最快，不占内存）；
  2. 失败且错误像「文件不存在」，就把内容读成 `base64://` 再发一次（上限默认 8 MB）；
     再不行就回一句人话，让用户去配卷或调小文件。

撤回：`delete_msg`，说明文字与文件两条都撤；撤回失败只记日志，不影响已经发出的文件。
"""

from __future__ import annotations

import asyncio
import base64
import os
from typing import Optional

try:
    from astrbot.api import logger as _logger
except Exception:  # 单文件调试时
    import logging

    _logger = logging.getLogger("delivery")

DEFAULT_BASE64_MAX_MB = 8


def _file_uri(path: str) -> str:
    p = os.path.abspath(path).replace("\\", "/")
    if not p.startswith("/"):
        p = "/" + p
    return "file://" + p


def _seg_path(path: str, name: str) -> dict:
    return {"type": "file", "data": {"file": _file_uri(path), "name": name}}


def _seg_base64(path: str, name: str) -> dict:
    with open(path, "rb") as f:
        raw = base64.b64encode(f.read()).decode("ascii")
    return {"type": "file", "data": {"file": "base64://" + raw, "name": name}}


def _self_id_of_bot(bot) -> str:
    """从 aiocqhttp 的客户端里反推 self_id：反向 WS 上只有一条连接时才敢用。

    这里的调用方手上只有 bot、没有 event，所以只能这样拿；拿不到就不加 ——
    aiocqhttp 是 elif 链：给了错的 self_id 会直接抛 ApiNotAvailable，
    不给时还能靠「连接数 == 1」兜底，给错的比不给更糟。
    """
    try:
        wsr = getattr(getattr(getattr(bot, "_api", None), "_wsr_api", None), "_api_clients", None)
        if isinstance(wsr, dict) and len(wsr) == 1:
            return str(next(iter(wsr)))
    except Exception:
        pass
    return ""


async def _call_action(bot, action: str, **payload):
    """兼容 aiocqhttp 的两种写法：`bot.call_action` 与 `bot.api.call_action`。"""
    if "self_id" not in payload:
        sid = _self_id_of_bot(bot)
        if sid.isdigit():
            payload["self_id"] = int(sid)
    if hasattr(bot, "call_action"):
        return await bot.call_action(action, **payload)
    if hasattr(bot, "api") and hasattr(bot.api, "call_action"):
        return await bot.api.call_action(action, **payload)
    raise RuntimeError("这个平台没有 call_action，发不了文件")


def _looks_like_missing_file(err) -> bool:
    s = str(err).lower()
    return ("no such file" in s) or ("enoent" in s) or ("文件不存在" in str(err))


async def _send_payload(bot, is_group: bool, target_id: int, payload):
    if is_group:
        return await _call_action(bot, "send_group_msg", group_id=target_id, message=[payload])
    return await _call_action(bot, "send_private_msg", user_id=target_id, message=[payload])


async def _recall_later(bot, message_id, delay: int, label: str):
    await asyncio.sleep(max(1, delay))
    try:
        await _call_action(bot, "delete_msg", message_id=message_id)
        _logger.info("[delivery] 已撤回 %s（%s）", label, message_id)
    except Exception as e:  # noqa: BLE001
        _logger.warning("[delivery] 撤回 %s 失败：%s", message_id, e)


async def send_file(
    bot,
    *,
    is_group: bool,
    target_id: int,
    path: str,
    name: Optional[str] = None,
    caption: str = "",
    recall_seconds: int = 120,
    base64_max_mb: int = DEFAULT_BASE64_MAX_MB,
    logger=None,
):
    """发一条说明 + 文件本身；两个都按 `recall_seconds` 撤回（<=0 表示不撤回）。

    返回 (是否成功, 说明)。失败时把原因带出来，调用方原样回给用户更好排错。
    """
    log = logger or _logger
    if not os.path.exists(path):
        return False, "文件不存在：" + path
    name = name or os.path.basename(path)
    size_mb = os.path.getsize(path) / (1024 * 1024)
    ids = []

    try:
        if caption:
            if is_group:
                r = await _call_action(bot, "send_group_msg", group_id=target_id, message=caption)
            else:
                r = await _call_action(bot, "send_private_msg", user_id=target_id, message=caption)
            mid = (r or {}).get("message_id") if isinstance(r, dict) else None
            if mid is not None:
                ids.append((mid, "说明"))
    except Exception as e:  # noqa: BLE001
        log.warning("[delivery] 说明文字没发出去：%s", e)

    sent = False
    err_text = ""
    # ① 先按路径发
    try:
        r = await _send_payload(bot, is_group, target_id, _seg_path(path, name))
        mid = (r or {}).get("message_id") if isinstance(r, dict) else None
        if mid is not None:
            ids.append((mid, name))
        sent = True
    except Exception as e:  # noqa: BLE001
        err_text = str(e)
        log.warning("[delivery] 按路径发失败（%s）；文件在 %.1f MB，准备试 base64", e, size_mb)

        # ② 路径发不出去（典型：OneBot 在另一个容器里看不到这个路径）→ 用 base64
        if base64_max_mb > 0 and size_mb <= base64_max_mb:
            try:
                payload = await asyncio.to_thread(_seg_base64, path, name)
                r = await _send_payload(bot, is_group, target_id, payload)
                mid = (r or {}).get("message_id") if isinstance(r, dict) else None
                if mid is not None:
                    ids.append((mid, name))
                sent = True
                log.info("[delivery] 改用 base64 发送成功（%.1f MB）", size_mb)
            except Exception as e2:  # noqa: BLE001
                err_text = str(e2)
                log.warning("[delivery] base64 发送也失败：%s", e2)
        else:
            err_text += "（文件 %.1f MB 超过 base64 上限 %d MB）" % (size_mb, base64_max_mb)

    if not sent:
        if _looks_like_missing_file(err_text):
            return False, ("没发出去：OneBot 那边打不开 %s。"
                           "常见原因是 AstrBot 与 NapCat 不在同一个容器/宿主机，"
                           "给它俩挂同一个目录，或把 download_dir 指到共享卷。" % path)
        return False, "发送失败：%s" % err_text

    if recall_seconds and ids:
        for mid, label in ids:
            asyncio.create_task(_recall_later(bot, mid, recall_seconds, label))
        log.info("[delivery] %s 已发出，%d 秒后撤回", name, recall_seconds)

    return True, ""
