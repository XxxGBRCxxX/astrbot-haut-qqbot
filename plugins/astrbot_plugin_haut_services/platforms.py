"""三个平台「登录」的纯逻辑，供 `/登录` 的唯一持有者（教务助手）复用。

为什么要单独一个文件：AstrBot 里同一个命令名被两个插件注册就会**指令冲突**
（Warp 会弹「检测到指令冲突」）。所以：

- `/登录` **只由教务助手注册一次**（它是教务+平台的总入口）
- 本插件不再注册 `/登录`，只注册 `/平台登录`（单平台直连，命令名唯一）
- 教务助手处理到「完美校园/闪动校园」时，调这里的函数拿结果、
  再写进本插件的数据文件（`data.json`）

这样既有「一个 /登录 包办四个平台」的体验，又没有重名。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

DATA_FILE = Path(__file__).parent / "data.json"

JWC_DIR = Path(__file__).parent.parent / "astrbot_plugin_haut_jwc"
import sys as _sys

_sys.path.insert(0, str(JWC_DIR))

def load() -> dict:
    if DATA_FILE.exists():
        try:
            d = json.loads(DATA_FILE.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:
            pass
    return {}


def save(d: dict) -> None:
    DATA_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")


def mask(text: str) -> str:
    t = str(text or "")
    if len(t) <= 4:
        return t
    if len(t) <= 8:
        return t[:2] + "*" * (len(t) - 4) + t[-2:]
    return t[:4] + "*" * (len(t) - 8) + t[-4:]


def bind_wanxiao(uid: str, sid: str):
    """完美校园：只记学号（接口不带密码）。"""
    if not sid or not sid.isdigit() or len(sid) < 6:
        return False, "用法：`/登录 完美校园 学号`（例：`/登录 完美校园 2023123456`）"
    d = load()
    rec = d.setdefault(uid, {})
    rec["wx_sid"] = sid
    save(d)
    return True, ("完美校园已绑定（学号 %s）。\n（只记学号，没要也没存密码）\n\n"
                  "接下来：`/查房间` 看绑定房间　`/查水电` 查余额" % mask(sid))


def bind_shandong(uid: str, acct: str, service_base: str):
    """闪动校园：先记账号；服务没配就如实说明为什么还用不了。"""
    d = load()
    rec = d.setdefault(uid, {})
    rec["sd_account"] = acct
    save(d)
    if not service_base:
        return True, ("账号 %s 先记下了，但**闪动校园还没接上**：\n"
                      "它的登录要过滑块人机验证 + AES 签名，得自部署服务（见 README），\n"
                      "把服务地址填进 `shandong_service_base` 后才能真拉记录。\n"
                      "（不代跑，只读记录/围栏）" % mask(acct))
    return True, ("账号 %s 已记下。闪动服务在 `%s`，`/跑步` 现在可用。\n"
                  "（只读：记录与围栏；不模拟跑步）" % (mask(acct), service_base))
