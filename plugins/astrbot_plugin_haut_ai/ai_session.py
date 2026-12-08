"""跨插件共享的「AI 助手凭据」注册表（只在内存里）。

为什么要有这个模块：教务助手（`astrbot_plugin_haut_jwc`）在 `/登录` 成功后，
想「顺手把学校 AI 助手也登上」——两边用同一套 CAS 学号密码。
但两个插件的实例互相看不见，所以把凭据放在一个**模块级单例**里：

    sys.path.insert(0, <ai 插件目录>)
    import ai_session          # Python 会缓存模块对象 → 两个插件拿到同一个 dict

**只放内存**：进程重启即清空；不写盘、不进日志、不打印值。
"""

import time

_TTL = 2 * 3600
_AUTH = {}


def put(uid: str, jwt: str = "", cookie: str = "", ttl: int = _TTL, extra: dict | None = None) -> dict:
    item = {
        "jwt": jwt or "",
        "cookie": cookie or "",
        "exp": time.time() + ttl,
        "conv": "",
    }
    if extra:
        item.update({k: v for k, v in extra.items() if k not in ("jwt", "cookie")})
    _AUTH[str(uid)] = item
    return item


def get(uid: str):
    item = _AUTH.get(str(uid))
    if not item:
        return None
    if item.get("exp", 0) < time.time():
        _AUTH.pop(str(uid), None)
        return None
    return item


def drop(uid: str) -> bool:
    return _AUTH.pop(str(uid), None) is not None


def count() -> int:
    """当前有多少人持有凭据（只用于状态展示，不暴露是谁）。"""
    now = time.time()
    for k in [k for k, v in _AUTH.items() if v.get("exp", 0) < now]:
        _AUTH.pop(k, None)
    return len(_AUTH)
