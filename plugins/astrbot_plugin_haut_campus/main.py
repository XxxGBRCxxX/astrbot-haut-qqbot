"""河南工业大学校园助手（全部功能无需配置、无需账号、公开可查）。

已删掉的命令（v1.4.1）：免责 / 常用软件 / 一卡通 / vpn / 校历 / 第几周。
理由：它们要么是纯文案、要么依赖「你自己填的开学日期」，价值不高还占屏幕。

现在的 8 条命令，数据来源全部是公开页面与公开接口：
  · 官网新闻、教务处通知 —— 抓公开列表页（不登录、不带上任何 cookie）
  · 郑州天气 —— open-meteo 公开接口（无 key、无账号）
  · 校区地址、图书馆馆舍、洗衣房指路 —— 静态事实

定时播报（v1.5.1 新增，不占命令名）：
  · 每天一个固定时刻（默认 07:00）把「校园新闻标题 + 两个校区天气 + 穿衣建议」推到群里
  · 三个开关都在 _conf_schema.json：daily_push_enabled / daily_push_time / daily_push_targets
  · 没配推送目标就不推，日志里直说；新闻抓不到、天气接口不通都原样写进播报，不拿「暂无数据」糊

边界：不代登录、不代抢课、不查他人信息、不做第三方设备查询（胖乖无开放接口）。
"""

import urllib.parse
import urllib.request
import os
import asyncio
import json
import re
import time
from datetime import datetime, timedelta
from html import unescape
from urllib.parse import urljoin
from pathlib import Path as _P
from pathlib import Path

try:
    from astrbot.api.event import GreedyStr  # type: ignore
except Exception:
    try:
        from astrbot.core.star.filter.command import GreedyStr  # type: ignore
    except Exception:
        GreedyStr = str


try:
    import aiohttp
except Exception:  # 服务器上没装 aiohttp 也要能加载，命令里再报错
    aiohttp = None

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

# 闪动协议查询 / 多线程下载（2026-10-23）。协议本体在 07-shandong-run，下载在本插件进程里跑。
try:
    from . import download_engine, delivery, huyou, huyou_card, huyou_proto
except Exception:  # 直接跑单文件调试时
    import download_engine  # type: ignore
try:
    from . import pg_card
    from .pangguai import (Pangguai, CAMPUS as PG_CAMPUS, mask as pg_mask,
                           RELAY_DEFAULT_BASE as _PG_DEFAULT_BASE)
except Exception:  # 直接跑脚本时
    import pg_card  # type: ignore
    from pangguai import (Pangguai, CAMPUS as PG_CAMPUS, mask as pg_mask,  # type: ignore
                          RELAY_DEFAULT_BASE as _PG_DEFAULT_BASE)
    import delivery  # type: ignore
    import huyou  # type: ignore
    import huyou_card  # type: ignore
    import huyou_proto  # type: ignore

# ────────────────────────── 数据目录 ──────────────────────────
#
# **数据不能放插件目录** —— 升级脚本是「删目录 + 解压新的」，
# 放里面等于每次更新都丢：push_targets / bili_state 全没。
#
# 官方约定是 `data/plugin_data/<插件名>/`（`star_tools.py:244`）。

_DATA_DIR_CACHE = None


def _data_dir():
    """插件数据目录（插件目录外）。三级兜底，见各分支注释。"""
    global _DATA_DIR_CACHE
    if _DATA_DIR_CACHE is not None:
        return _DATA_DIR_CACHE
    name = "astrbot_plugin_haut_campus"
    try:
        from astrbot.core.star.star_tools import StarTools
        d = StarTools.get_data_dir(name)
        if d:
            from pathlib import Path as _P
            p = _P(d)
            p.mkdir(parents=True, exist_ok=True)
            _DATA_DIR_CACHE = p
            return p
    except Exception:
        pass
    try:
        from pathlib import Path as _P
        here = _P(__file__).parent
        for up in (here.parent.parent, here.parent, here):
            if (up / "data").is_dir():
                cand = up / "data" / "plugin_data" / name
                cand.mkdir(parents=True, exist_ok=True)
                _DATA_DIR_CACHE = cand
                return cand
    except Exception:
        pass
    # 兜底 2.5：在**插件目录的父目录**建 `_plugin_data/<名字>`。
    # 父目录是 `plugins/`，升级脚本删的是 `plugins/<本插件>/`，不会碰它。
    try:
        from pathlib import Path as _P
        cand = _P(__file__).parent.parent / "_plugin_data" / name
        cand.mkdir(parents=True, exist_ok=True)
        _DATA_DIR_CACHE = cand
        return cand
    except Exception:
        pass
    # 最后才退回插件目录（至少能用，虽然升级会丢）
    from pathlib import Path as _P
    _DATA_DIR_CACHE = _P(__file__).parent
    return _DATA_DIR_CACHE


def _migrate(old_name: str, new_path) -> None:
    """把插件目录里的老文件搬到新位置。目标已存在就不动。"""
    try:
        from pathlib import Path as _P
        o = _P(__file__).parent / old_name
        n = _P(new_path)
        if o.exists() and not n.exists():
            n.parent.mkdir(parents=True, exist_ok=True)
            import shutil as _sh
            _sh.copy2(str(o), str(n))
    except Exception:
        pass

try:
    from astrbot.api.message_components import Plain
except Exception:
    try:
        from astrbot.core.message.components import Plain  # 真实定义处
    except Exception:
        Plain = None

try:
    from astrbot.api.event import MessageChain
except Exception:
    try:
        from astrbot.core.message.message_event_result import MessageChain
    except Exception:
        MessageChain = None

DEFAULT_LINKS = {
    "学校官网": "https://www.haut.edu.cn/",
    "教务处": "https://jwc.haut.edu.cn/",
    "教务系统": "https://jw.haut.edu.cn/",
    "图书馆": "https://lib.haut.edu.cn/",
    "校园门户": "https://my.haut.edu.cn/",
}

LIBRARY_FACTS = (
    "图书馆座位预约平台上只有两个馆舍：\n"
    "· 莲花街图书馆（平台里就叫「莲花街图书馆」，编号 1）\n"
    "· 东区图书馆（嵩山路校区那个馆，编号 2）\n"
    "当天的座位一般早上 07:30 放出来；具体以平台当天显示为准。\n"
    "入口：图书馆站点的「座位预约」，或用工大小助手里的预约助手。"
)

MACHINE_NOTE = (
    "洗衣机 / 吹风机 / 饮水机的状态，请用「胖乖生活」App 扫码看。\n"
    "为什么不在这里查：那是第三方（杭州企鹅科技）的服务，没有开放接口。\n"
    "这条功能已经删掉了：机器人不碰这类接口。"
)

# 莲花街校区（主校区，高新区莲花街 100 号）。`/天气` 与每日播报都用这一组。
# 取到小数点后两位够用：open-meteo 的格点本身约 1-11 km，多写几位是假精度。
LAT, LON = 34.83, 113.53

# 嵩山路校区（东区，郑州市中原区嵩山路 140 号）。
# 34.7205, 113.6182 是按门牌号估的，几百米量级的误差；两个校区同在郑州城区，
# 天气大体同步，但降水是局地的 —— 所以播报里**两个校区各说一份**，不合并成一句。
SONGSHAN_LAT, SONGSHAN_LON = 34.7205, 113.6182

WMO = {
    0: "晴", 1: "晴间多云", 2: "多云", 3: "阴",
    45: "雾", 48: "雾凇",
    51: "毛毛雨", 53: "小雨", 55: "中雨",
    61: "小雨", 63: "中雨", 65: "大雨",
    66: "冻雨", 67: "强冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒",
    80: "阵雨", 81: "强阵雨", 82: "暴雨",
    85: "阵雪", 86: "强阵雪",
    95: "雷阵雨", 96: "雷阵雨伴冰雹", 99: "强雷暴伴冰雹",
}

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

# B 站接口专用的 UA（各方法里原本各自写了一份，提到模块级，WBI/二维码那几条共用）
UA2 = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


#: 标题尾部常见的日期形态。学校官网列表页常把日期写在同一个 `<a>` 里。
_DATE_TAIL = [
    re.compile(r"\s*\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?\s*$"),
    re.compile(r"\s*\d{4}-\d{2}-\d{2}\s*$"),
    re.compile(r"\s*\d{1,2}-\d{1,2}\s*$"),
    re.compile(r"\s*\d{4}年\s*$"),
]


def _title_clean(title: str) -> str:
    """把标题里混进来的日期剔掉。

    **只在「剔掉之后还够长」时才剔** ——
    万一有个真标题叫「2026年10月21日」，剔完就空了，那不如留着。
    底线是 6 个字，短于此就原样返回。
    """
    s = (title or "").strip()
    if not s:
        return s
    for pat in _DATE_TAIL:
        t2 = pat.sub("", s).strip()
        if t2 != s and len(t2) >= 6:
            return t2
    return s


def _load_push_card():
    """按**文件路径**加载 push_card.py。

    不能用 `import push_card` —— AstrBot 加载插件时不一定把插件目录加进
    `sys.path`，那样会 `ModuleNotFoundError`，表现就是「推送永远是文字」。
    """
    try:
        import importlib.util as _iu
        here = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(here, "push_card.py")
        if not os.path.exists(path):
            return None
        # **不做模块缓存** —— 踩过两次坑：
        #
        # 缓存住之后，重新装包、重新加载 main.py，内存里那份 `haut_push_card`
        # 还是旧的。表现就是「日志说 Installed successfully，但跑的还是老代码」。
        # 2026-10-23 这一晚上连着踩了两轮（先缺 import os，后 textsize 不存在），
        # 都是因为改完的 push_card.py 根本没被重新执行。
        #
        # 11KB 的 py 文件，一天只加载两次（天气 + 新闻）。这点开销换「改完就生效」
        # 完全值得 —— 排错时不用再猜「跑的是哪一版」。
        spec = _iu.spec_from_file_location("haut_push_card", path)
        mod = _iu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception as e:
        logger.warning("[haut_campus] 加载 push_card 失败：%s" % e)
        return None


def travel_advice_of(cur: dict) -> str:
    """按当前天气给一句出行建议。**只说命中的那条。**

    @param cur open-meteo 的 `current` 对象
    @return 建议文字；什么都没命中回空串（不硬凑一句「适宜出行」）
    """
    tips = []
    try:
        code = int(cur.get("weather_code", -1))
    except (TypeError, ValueError):
        code = -1
    try:
        wind = float(cur.get("wind_speed_10m"))
    except (TypeError, ValueError):
        wind = -1.0
    try:
        temp = float(cur.get("temperature_2m"))
    except (TypeError, ValueError):
        temp = 999.0
    try:
        precip = float(cur.get("precipitation") or 0)
    except (TypeError, ValueError):
        precip = 0.0

    # 降水类天气码
    if code in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82) or precip > 0:
        tips.append("有雨，带把伞")
    # 雪
    if code in (71, 73, 75, 77, 85, 86):
        tips.append("有雪，路面滑，走路当心")
    # 雷
    if code in (95, 96, 99):
        tips.append("有雷，别在空旷处打伞")
    if wind >= 30:
        tips.append("风大（%.0f km/h），骑车注意" % wind)
    elif wind >= 20:
        tips.append("风有点大")
    if temp >= 33:
        tips.append("热，少在外面走")
    elif temp <= 0:
        tips.append("零下，路面可能结冰")

    return "；".join(tips)


#: 固定日期的节日与校历节点。`(月, 日): 名字`
#:
#: **农历节日不在这张表里** —— 春节/端午/中秋的公历日期每年变，
#: 硬写进来会错。那几天认不出就不显示，**不猜**。
FIXED_DAYS = {
    (1, 1): "元旦",
    (3, 8): "妇女节",
    (3, 12): "植树节",
    (5, 1): "劳动节",
    (5, 4): "青年节",
    (6, 1): "儿童节",
    (7, 1): "建党节",
    (8, 1): "建军节",
    (9, 10): "教师节",
    (10, 1): "国庆节",
    (12, 24): "平安夜",
    (12, 25): "圣诞节",
}

#: 近几年春节/端午/中秋的公历日期（`(年, 月, 日)`）。过期就查不到，不猜。
LUNAR_APPROX = {
    (2026, 2, 17): "春节",
    (2026, 6, 19): "端午节",
    (2026, 9, 25): "中秋节",
    (2027, 2, 6): "春节",
    (2027, 6, 9): "端午节",
    (2027, 9, 15): "中秋节",
}


def festivals_of(dt) -> list:
    """今天是什么日子。回名字列表（可能为空）。"""
    out = []
    name = FIXED_DAYS.get((dt.month, dt.day))
    if name:
        out.append(name)
    lunar = LUNAR_APPROX.get((dt.year, dt.month, dt.day))
    if lunar:
        out.append(lunar)
    return out


class WeatherError(Exception):
    """天气没拿到。`kind` 分清是哪一类失败，别混成一句「网络错误」。

    net     连不上（DNS/超时/断网）—— 该重试
    http    连上了、对面回状态码（对面拒绝）—— 看状态码
    notjson 回了网页/空包而不是 JSON（网关或限流页）
    parse   通了但字段读不懂（接口改版）
    env     本机缺库（aiohttp 没装），连请求都没发出去
    """

    def __init__(self, kind: str, detail: str):
        super().__init__(detail)
        self.kind = kind
        self.detail = detail

    def why(self) -> str:
        """一句话说清是哪一类失败。"""
        if self.kind == "net":
            return "连不上 open-meteo 接口（%s）" % self.detail
        if self.kind == "http":
            return "连上了，但 open-meteo 拒绝了这个请求（%s）" % self.detail
        if self.kind == "notjson":
            return "open-meteo 回的不是 JSON，多半中间挡了网关或限流页（%s）" % self.detail
        if self.kind == "env":
            return "本机缺依赖，请求没发出去（%s）" % self.detail
        return "接口通了、字段读不懂（%s）" % self.detail


def _classify_fetch(exc: BaseException):
    """把抓取异常分成 (kind, 说明)，供 WeatherError 与新闻失败共用。"""
    name = type(exc).__name__
    text = str(exc)
    if isinstance(exc, RuntimeError) and "aiohttp" in text:
        return "env", text
    if aiohttp is not None and isinstance(exc, aiohttp.ClientResponseError):
        return "http", "HTTP %s %s" % (exc.status, (exc.message or "").strip())
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return "net", "等超时了（%s）" % (text or "没有更多详情")
    if aiohttp is not None and isinstance(exc, aiohttp.ClientConnectorError):
        return "net", "连不上服务器（域名解析或端口不通）"
    if aiohttp is not None and isinstance(exc, aiohttp.ClientError):
        return "net", "%s: %s" % (name, text)
    return "net", "%s: %s" % (name, text)


def _fetch_why(kind: str, detail: str) -> str:
    """把 (kind, 说明) 翻成一句给用户看的话。"""
    if kind == "http":
        return "站点回了 %s（对面拒绝）" % detail
    if kind == "notjson":
        return "站点回的不是 JSON（%s）" % detail
    if kind == "env":
        return detail
    return "连不上站点（%s）" % detail


def _as_bool(raw, default: bool = False) -> bool:
    """把配置里的开关值读成 bool。

    **为什么要这个函数**：`bool("false")` 是 True —— 面板把布尔值当字符串传下来时，
    直接 bool() 会让开关永远关不掉。这里把能想到的「假」写法都认了，
    认不出的按 default（不猜成 True）。
    """
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return default
    if isinstance(raw, (int, float)):
        return raw != 0
    s = str(raw).strip().lower()
    if s in ("1", "true", "yes", "y", "on", "开", "是", "启用"):
        return True
    if s in ("0", "false", "no", "n", "off", "关", "否", "禁用", ""):
        return False
    return default


def _parse_hhmm(text: str):
    """把 `HH:MM` 读成 (时, 分, 读成功没)。读不懂回 (7, 0, False)，由调用方打警告 —— 不静默乱猜。"""
    m = re.match(r"^\s*(\d{1,2})\s*[:：]\s*(\d{1,2})\s*$", str(text or ""))
    if not m:
        return 7, 0, False
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return 7, 0, False
    return hour, minute, True


def _parse_targets(raw):
    """把 daily_push_targets 读成 (能用的 umo 列表, 不像 umo 的原文列表)。

    允许 list（推荐）或「逗号/换行分隔的字符串」。umo 形如
    `aiocqhttp:GroupMessage:123456`，至少两个冒号；不像的原样报出来、不发。

    去重按**归一化后的群号**：`…:123456` 与 `…:0123456` 视为同一个群 —— 以前只按
    整串比较，两种写法会各推一份，群里就是两条一样播报。
    """
    if isinstance(raw, str):
        items = re.split(r"[,，;；\s]+", raw)
    elif isinstance(raw, (list, tuple)):
        items = [str(x) for x in raw]
    else:
        items = []
    good, bad, seen = [], [], set()
    for it in items:
        v = str(it or "").strip()
        if not v:
            continue
        if v.count(":") >= 2:
            parts = v.split(":")
            if parts[-1].isdigit():
                parts[-1] = str(int(parts[-1]))
            key = ":".join(parts)
            if key not in seen:
                seen.add(key)
                good.append(v)
        else:
            bad.append(v)
    return good, bad


def _self_id_of_event(event) -> str:
    """机器人自己的 QQ 号（字符串）。OneBot 调用带上它，连接才选得准。"""
    cands = []
    mo = getattr(event, "message_obj", None)
    if mo is not None:
        cands.append(getattr(mo, "self_id", None))
    for name in ("self_id", "get_self_id"):
        obj = getattr(event, name, None)
        try:
            if callable(obj):
                obj = obj()
        except Exception:
            obj = None
        cands.append(obj)
    for c in cands:
        if c:
            s = str(c).strip()
            if s and s != "None":
                return s
    return ""


# 本进程里已经处理过的播报日期（多实例 / 多循环共享）：
# `self._pushed_day` 是实例属性，重载后新实例看不到旧实例的状态，光靠它挡不住重复。
_PUSH_DONE = set()


def _astrbot_temp_dir():
    """AstrBot 的 data/temp（图片/语音中转都堆在这里）。拿不到就退回插件自己目录下的 temp。"""
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
        return Path(get_astrbot_temp_path())
    except Exception:  # noqa: BLE001
        try:
            return _data_dir().parent.parent / "temp"
        except Exception:  # noqa: BLE001
            return None


def _human_bytes(n) -> str:
    try:
        n = float(n)
    except Exception:  # noqa: BLE001
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "?"


def clean_temp(keep_hours: float = 24.0, max_files: int = 400,
               dry_run: bool = False) -> dict:
    """清 AstrBot `data/temp` 里的临时文件。

    规则（**只动聊天中转产物，不碰配置/日志/插件数据**）：
      · 只处理这些前缀/后缀：`media_image_*`、`media_*`、`*.jpg/.jpeg/.png/.webp/.gif`、
        `*.amr/.silk/.mp3/.wav/.ogg`、`*.tmp/.part`；
      · 先按「超过 keep_hours 小时」删；删完仍超过 max_files 个，就按最旧的继续删到上限。
    返回 {"dir", "deleted", "freed", "left", "errors"}。
    """
    import time as _t

    root = _astrbot_temp_dir()
    info = {"dir": str(root or ""), "deleted": 0, "freed": 0, "left": 0, "errors": 0}
    if root is None or not Path(root).is_dir():
        return info
    exts = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".amr", ".silk", ".mp3", ".wav",
            ".ogg", ".tmp", ".part"}
    cutoff = _t.time() - max(0.0, float(keep_hours)) * 3600
    files = []
    try:
        for p in Path(root).iterdir():
            if not p.is_file():
                continue
            name = p.name
            if not (name.startswith("media_") or p.suffix.lower() in exts):
                continue
            try:
                st = p.stat()
            except Exception:  # noqa: BLE001
                continue
            files.append((st.st_mtime, st.st_size, p))
    except Exception:  # noqa: BLE001
        info["errors"] += 1
        return info

    files.sort()                       # 最旧的在前
    victims = [x for x in files if x[0] < cutoff]
    survivors = [x for x in files if x[0] >= cutoff]
    limit = max(0, int(max_files))
    while len(survivors) > limit:      # 还太多就继续按最旧删
        victims.append(survivors.pop(0))

    for _mt, size, p in victims:
        if dry_run:
            info["deleted"] += 1
            info["freed"] += size
            continue
        try:
            p.unlink()
            info["deleted"] += 1
            info["freed"] += size
        except Exception:  # noqa: BLE001
            info["errors"] += 1
    info["left"] = len(files) - info["deleted"]
    return info
# 到点后多久之内还算「可以补推」（重启 / 休眠错过那一分钟不至于整天没有播报）
PUSH_LATE_SEC = 6 * 3600


def _next_fire_text(hour: int, minute: int) -> str:
    """下一次推送的时刻（只用于日志，让人一眼看出配置生效没）。"""
    now = datetime.now()
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target = target + timedelta(days=1)
    return target.strftime("%m-%d %H:%M")


def dressing_advice(t_min: float, t_max: float) -> str:
    """按**今日最高温**给白天穿什么、按**今日最低温**给要不要加一件；依据写进句子里。

    分档只看今日最高温：<5℃ 羽绒服；5-15℃ 外套；15-25℃ 长袖；>=25℃ 短袖。
    两条补充：最低温 <=5℃ 且最高温 >=15℃（温差大）带一件外套；最低温 <0℃ 帽子手套。

    0℃ 就是真的 0℃，不当成「没有数据」；数据缺失由调用方处理，这里只收数字。
    """
    if t_max < 5:
        main = "羽绒服或厚棉服，里面加毛衣"
    elif t_max < 15:
        main = "外套（风衣/夹克），里面长袖"
    elif t_max < 25:
        main = "长袖（薄衬衫/卫衣就够）"
    else:
        main = "短袖"
    extra = []
    if t_min <= 5 <= t_max and t_max >= 15:
        extra.append("早晚温差大，带一件外套")
    if t_min < 0:
        extra.append("最低温在零下，帽子手套别忘")
    text = "%s（按今日 %.0f~%.0f℃，白天看最高温）" % (main, t_min, t_max)
    if extra:
        text += "；" + "；".join(extra)
    return text + "。"


def pick_links(html: str, base_url: str, limit: int = 8):
    """从列表页里挑「像新闻/通知」的链接：标题长度 ≥8，href 里带 info/ 或 .htm。

    不依赖具体 DOM 结构（学校站点常改版），所以用宽匹配 + 去重 + 绝对化。
    """
    out, seen = [], set()
    for m in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', html or "", re.S | re.I):
        href, text = m.group(1), unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
        if len(text) < 8 or len(text) > 60:
            continue
        if not re.search(r"(info/|\.htm|content)", href, re.I):
            continue
        url = urljoin(base_url, href)
        if url in seen:
            continue
        seen.add(url)
        out.append((text, url))
        if len(out) >= limit:
            break
    return out


# 河工大相关的全部指令（跨插件，一处看全）
PLUGINS_ROOT = _P(__file__).resolve().parent.parent  # data/plugins


def _scan_plugin_commands():
    """真实读取 data/plugins/*/main.py，抠出每个插件的 @filter.command 指令。

    返回 {插件目录名: [指令, ...]}，按插件名排序；读不到就跳过（不猜）。
    """
    out = {}
    try:
        dirs = sorted([d for d in PLUGINS_ROOT.iterdir() if d.is_dir()])
    except Exception:
        return out
    for d in dirs:
        f = d / "main.py"
        if not f.is_file():
            continue
        try:
            txt = f.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        cmds = re.findall(r'@filter\.command\("([^"]+)"\)', txt)
        # 去重保序
        seen = []
        for c in cmds:
            if c not in seen:
                seen.append(c)
        if seen:
            out[d.name] = seen
    return out


HAUT_COMMANDS = [
    ("校园", [
        ("/HAUT [分组]", "这张表（校园/课表/教务/平台/AI/管理）；不带参数看分组索引"),
        ("/河工大", "五个校园入口（官网/教务处/教务系统/图书馆/门户）"),
        ("/校区 /图书馆 /天气", "校区地址、图书馆馆舍与放座时间、校区天气"),
        ("/新闻 /教务通知", "官网新闻、教务处通知（抓不到会说明原因）"),
        ("/洗衣房", "设备状态用胖乖生活扫码（不代查）"),
        ("/推送 开|关 / 推送 时间 HH:MM / 推送 群 <umo> / 推送 记录", "每日播报（天气+新闻）的开关、时间、目标群；同一天每种只推一份；记录=看今天推了几条"),
        ("/清理缓存 [temp|卡片|全部]", "教务助手那条：清旧卡片 + AstrBot data/temp 里的临时中转文件（本插件只自动清，不占这条命令）"),
        ("/图片样式 日|夜|自动", "所有图片（狐友卡/天气新闻卡/课表卡）的配色；auto=19:00–07:00 夜间"),
    ]),
    ("课表", [
        ("/本周 /课表图 [周次]", "本周/指定周课表图片（按校历周次筛选）"),
        ("/当前课程 [-all]", "今日进度条：正在上/下一节/已上完；-all 看全群"),
        ("/周次", "第几教学周"),
        ("/课表导入 /导入 ics /wakeup 口令", "三种导入：贴表格 / ICS / WakeUp 口令（配 APK 可直解）"),
        ("/课表 /下节课 /课表添加 /课表删除 /课表清空", "轻量课表命令（课表插件）"),
    ]),
    ("教务", [
        ("/登录 [平台] 账号 密码", "私聊登录：教务 / 完美校园 / 闪动校园 / 胖乖生活（胖乖只支持验证码）；不写默认教务，成功后自动联登 AI"),
        ("/成绩 /考试 /校历 /补课", "登录时一起拉的数据"),
        ("/教务", "教务助手总览：这个插件的全部能力 + 导入语法（贴文本就能用，不需要账号）"),
        ("/提醒 开 [分钟] /提醒 关", "开/关上课提醒（默认提前 30 分钟）"),
        ("/提醒列表 /删除提醒 /修改提醒时间 20", "提醒的三个独立命令（等价于 /提醒 列表|删除|时间）"),
        ("/nickname 新名字 /课表隐私 开|关", "改显示名 / -all 里隐藏课程名"),
        ("/状态", "各平台登录状态（教务/AI/水电/闪动/WakeUp）"),
        ("/注销 /清除 确认", "清登录态 / 清空全部记录"),
        ("/显示模式 [纯文字|纯文本图片|带头像图片]", "owner 专属：查询结果用文字还是图片"),
    ]),
    ("学习通", [
        ("/签到登录 /学习通登录 <手机号> <密码>", "私聊登录学习通（只存 cookie，不存密码）；也可 /签到登录 cookie <串>"),
        ("/签到账号 /签到删除 <手机号>", "看已登录的账号（按 QQ 归组、手机号打码）/ 删一个"),
        ("/签到课程 /学习通课程", "列出课程（顺手确认会话还活着）"),
        ("/签到活动 [课程名]", "课程下当前的活动，标出哪些像签到"),
        ("/签到要求 <活动id>", "这次要什么：签到码 / 位置 / 二维码；还会列出可选的快捷定位点"),
        ("/签到 /学习通签到 <活动id> [签到码|地点名]", "给所有账号签一次；不带 id 就是列出来"),
        ("/扫码签到 <二维码里的链接>", "没装解码库时的退路：从链接里抽 enc 再签"),
        ("/签到列表", "全部签到，格式「序号. 课程-签到名」，并按账号给出 已签 x/y"),
        ("/开始签到 /结束签到", "开始抓取二维码签到（只列没签到的、排队一个一个试）/ 停掉自动抓取"),
        ("/签到地点 列|加|删|用", "快捷定位点：/签到地点 加 莲4号教学楼 34.8300 113.5500 305教室"),
        ("/签到样式 日|夜|自动", "签到类命令的图片配色；单条想看文字加 -t"),
        ("/签到提醒 群 <umo> / @all / 开|关", "提醒推到哪个群、艾特谁、总开关"),
        ("/签到测试 /签到状态", "发一条测试提醒 / 看账号数、抓取状态、在等图的签到、上次签成时间"),
        ("收到学习通签到二维码照片", "群里（或私聊）发图即给所有账号签，只报签上的"),
    ]),
    ("狐友", [
        ("/刷浏览 <帖子链接> -n 次数", "狐友刷浏览：深链计数，一次约 +1.9 浏览、约 7 秒"),
        ("/刷浏览 <帖子链接> -t 目标浏览量", "刷到目标浏览量就停"),
        ("/刷取状态 [链接|feedId]", "看刷浏览任务进度（出图卡）"),
        ("/取消刷浏览 [#id|链接|全部]", "停掉在跑的刷浏览任务"),
        ("/狐友热门 /狐友周报", "今日热门 10 条（卡片图 + 原帖图）/ 本周周报（卡片图+正文）"),
        ("/狐友播报 开|关 /狐友状态", "每天定时推热门 / 看推送配置"),
        ("/狐友查信息 <ID|昵称|链接>", "查狐友资料（图片卡片）：昵称/ID/地区/标签/头像/简介/粉丝；不带参数=自己"),
        ("/狐友查信息 <ID> 头像", "只取这个人的头像图"),
        ("/狐友信息 <ID|昵称|链接>", "狐友查信息的别名（旧名字）"),
    ]),
    ("工具", [
        ("/下载 <URL> [文件名]", "多线程分段高速下载（8MiB 一段、慢段拆半；默认 120 秒撤回）"),
        ("/下载 状态 /下载 取消 <id>", "看进度 / 取消并清分段"),
        ("/表情包 [关键词]", "从本地表情库挑一张发出来（表情包转图片）"),
        ("/AI 下载 <url>", "用 AI 会话凭据取文件并发到当前会话"),
        ("/全部指令 /指令 /插件 /插件体检", "插件医生：全量指令检索、插件清单与体检"),
        ("/复读 [-n 次数] [-q] [-t] [-noat] [-raw] [-del]", "引用消息后整体复读：文字/@/图片/表情/卡片/语音/合并转发都不丢；-q 带引用、-t 只文字、-noat 去 @、-raw 看原始段、-del 撤回原消息"),
        ("/群分析 [day|week|month|all]", "群发言统计：总数/发言人数/排行（图片卡）"),
        ("/活跃榜 /沉默榜", "最活跃的几个人 / 一直没说话的几个人"),
        ("/赞 @某人 /评价 @某人 内容 /评价榜 /撤销评价", "群友互评与评价榜"),
        ("/关系图 /关系导出", "群内互动关系图（Pillow 出图）/ 导出关系数据"),
        ("/日报 /周报 /月报", "按天的群数据小结（可选插件 group_stats，需它在跑）"),
    ]),
    ("平台", [
        ("/平台绑定", "这个插件接的两个平台（完美校园 / 闪动校园）总览"),
        ("/登录 完美校园 学号", "只要学号（接口不带密码）"),
        ("/查房间 [学号]", "列出完美校园绑定房间（私聊显示全名，群聊隐房号）"),
        ("/查水电 [房间|序号]", "余额 / 今日用电 / 电价 / 近 7 天"),
        ("/查水电 图", "近 7 天用电折线图"),
        ("/查水电 月图", "近 6 个月用电折线图"),
        ("/查水电 充值", "余额 + 累计充值（充值明细接口不给）"),
        ("/胖乖验证码 手机号", "私聊：给这个号发胖乖的登录验证码（4 位数字）"),
        ("/胖乖店铺 [莲花街|嵩山路|纬度 经度]", "附近店铺列表（设备地图页那个）；默认莲花街校区"),
        ("/胖乖设备 [店铺名或编号]", "某个店铺下的每台机器与空闲状态。只查，不开锁、不下单"),
        ("/跑步 登录 <token>", "私聊：把闪动校园 token 交给插件（最省设备名额）"),
        ("/跑步 登录 手机号 密码", "先弹警告，确认后过滑块登录（会顶掉手机上的登录、占一个设备名额）"),
        ("/跑步 登录 确认", "3 分钟内确认上一步"),
        ("/跑步", "累计里程/天数/时长/配速"),
        ("/跑步 sun [页] / /跑步 free [页]", "阳光跑 / 自由跑记录"),
        ("/跑步 围栏", "校园电子围栏"),
        ("/闪动 码|规则|状态", "闪动协议查询：码含义 / 本学期规则 / 服务状态"),
        ("/b站登录", "owner 私聊：出 B 站登录二维码，扫码后自动保存 cookie（只发私聊）"),
        ("/b站状态", "B站推送现状：开关/UID/间隔/cookie/已记条数/最近一次查询结果"),
        ("/b站测试 [推送]", "owner：立刻查一次；带「推送」把最新 3 条按真实格式推出去"),
        ("/刷浏览 <链接> -n 次数 [档位]", "狐友刷浏览：档位 标准/高速/极速/批量/极限（批量=每请求20条×5路，实测约300次/秒）"),
        ("/解析帖子 <链接>", "狐友帖子解析（图卡）：标题/作者/浏览/评论"),
        ("/刷取状态 [#id|链接]", "刷浏览进度图卡（每块带 #id + 帖子标题 + feedId）；不带参数看全部"),
        ("/取消刷浏览 [#id|全部]", "真停掉后台任务（已发的仍会算）；不带参数列出在跑的"),
        ("/刷取任务", "刷浏览任务的图卡（老命令，保留）"),
        ("/下载 <URL> [文件名]", "多线程分段下载（8 MiB 一段、慢段拆半）；下完发到本群/私聊，默认 120 秒撤回"),
        ("/下载 状态 | 取消 <id>", "看进度 / 取消并清理分段"),
        ("/平台状态 / /平台解绑 <平台>", "各平台绑定情况 / 单个解绑"),
    ]),
    ("AI", [
        ("/AI 登录 学号 密码", "私聊登录学校 AI（教务登录后已自动联登）"),
        ("/AI 问题", "提问（工大DeepSeek，走 SSE 流式）"),
        ("/AI 联网 on|off", "联网搜索开关（对应应用的 online 选项）"),
        ("/AI 应用 / /AI 应用 3", "列出可用应用 / 切换（切完自动换票）"),
        ("/chat on /chat off", "聊天模式：普通消息直接转给 AI（命令不会被转发）"),
        ("/新对话 /对话 /选择对话 N /删除对话 N /重命名对话 名字", "会话管理（删除不可恢复）"),
        ("直接发文件 / /对话文件 <路径> <问题>", "带文件提问"),
        ("/AI 下载 <url>", "取文件并直接发到当前群/私聊"),
        ("/AI 状态 / /AI 退出", "看登录状态 / 清内存凭据"),
    ]),
    ("点歌", [
        ("/点歌 <歌名|链接|ID>", "搜第一首发语音；语音发不了退 mp3 文件，再失败给链接（四路上游兜底）"),
        ("/点歌列表 <关键词>", "列 5 首带 ID，回序号点播"),
        ("/点歌下载 <关键词|ID>", "只发 mp3 文件"),
        ("/诊断点歌 /点歌诊断 <关键词>", "自己排查：搜索、下载、发送三段各自的回包"),
        ("/本地点歌 → 发音频文件 → /发送语音", "群里发的音频转成语音；播放/发送失败会存起来等你再试"),
        ("/转文件（引用语音）", "把 QQ 语音存成 silk/amr/mp3 文件发回来"),
        ("/转直链（发文件）", "群文件/私聊文件 → 临时直链"),
        ("/歌单点歌 <ID|链接|序号> /歌单搜索 /歌单页 N /下一页 /上一页 /页数 N", "歌单：全量拉取、每页 10 首、可按序号点播"),
        ("/网易云登录 <手机号> <密码>", "owner：账号密码登录（这版接口要 ENC，多半失败）"),
        ("/网易云cookie <MUSIC_U=…>", "owner：直接贴 cookie（最稳的一条）"),
        ("/网易云二维码 /网易云扫码", "扫码登录：出二维码图，扫完自动轮询并回报结果"),
        ("/网易云状态 /网易云自检", "看登录状态 / 一条命令报出二维码与取地址四路的真实结果"),
    ]),
    ("胖乖/探针", [
        ("/胖乖验证码 <手机号>", "胖乖生活发码（被 WAF 拦会自动走国内转发）"),
        ("/胖乖登录 <手机号> <4位码>", "登录（token 存 data/pangguai.json）"),
        ("/胖乖店铺 /胖乖设备 <序号|店铺编号>", "附近店铺（图卡）/ 店铺设备（图卡，序号指上一张卡的编号；只查不代操作）"),
        ("/胖乖转发 [地址 密钥] / 胖乖转发 关", "国内转发：直连被 WAF 拦时自动走；配完立刻做健康检查"),
        ("/胖乖诊断 /胖乖版本", "健康检查 + 最近一次 code/msg / 协议版本"),
        ("/ob连接", "OneBot 连接事实：几条 api 客户端、X-Self-ID、本事件 self_id 命中没"),
        ("/ob能力 [发]", "逐个 action 实测（OK / ActionFailed / ApiNotAvailable / 超时），加「发」会真发一次"),
        ("/ob帮助", "探针用法"),
    ]),
    ("管理", [
        ("/权限", "看自己的身份与各角色人数；`/权限 初始化` 把首位用户设为 owner"),
        ("/权限 授权 @某人 管理员 / /权限 收回 @某人", "owner 改角色"),
        ("/黑名单 加|删|列表", "机器人不回应的人"),
        ("/审计 [条数]", "管理操作流水（不记正文）"),
        ("/关键词 / /关键词 加 词 回复 / /关键词 删 词", "关键词自动回复"),
        ("/防刷 / /防刷 开|关", "刷屏阈值与开关"),
        ("/插件列表", "全部插件：序号 + 版本 + 命令数"),
        ("/插件 / /插件详情 <序号>", "插件总览 / 单个插件的详细体检"),
        ("/指令 <序号或名字>", "只看一个插件的指令"),
        ("/全部指令 [关键词]", "跨插件列出全部指令（默认画成图片）"),
        ("/指令查 <词>", "反查命令属于哪个插件"),
        ("/冲突", "只查命令重名（含商店插件）"),
("/机器人 [日志] / /插件体检 / /插件备份 / /插件清单", "运行状态 / 自检 / 备份 / 导出清单"),
        ("/菜单 /问 <问题> /人工", "群答疑（haut_faq）：发「菜单」看分类、发「1.2」直接给答案、问不到就叫人"),
        ("/帮助", "按模块列出全部指令（help_perm 插件）；权限管理也在这个插件里"),
        ("/学习通", "学习通那套已搬到 chaoxing 插件：这里只给一行指引（真命令见「学习通」分组）"),
    ]),
]



def _audit_commands() -> str:
    """拿 HAUT_COMMANDS 和插件源码里真实的命令对账。

    两边不一致时如实列出来 —— 手工表漏了就说漏了，源码没有就说源码没有。
    **不猜、不自动改**：改哪一边是人的判断。
    """
    from pathlib import Path as _P
    import re as _re

    # 手工表里的命令（去掉参数部分、去掉子命令的斜杠写法）
    listed = set()
    for _, items in HAUT_COMMANDS:
        for c, _d in items:
            for part in _re.split(r"\s+(?=/)", c):        # "/a /b" 或 "/a / /b" 一行多条
                m = _re.match(r"([/／][^\s\[【(（]+)", part.strip())
                if m:
                    listed.add(m.group(1).lstrip("/／"))

    # 源码里真实的命令
    real = set()
    # 两个插件根都要扫：可选的 group_stats 等也在 /HAUT 表里，只扫 plugins/ 会永远「表里多出」
    root = _P(__file__).resolve().parent.parent          # data/plugins
    roots = [root, root.parent / "optional-plugins"]
    for r in roots:
        if not r.is_dir():
            continue
        for py in r.rglob("*.py"):
            if "__pycache__" in py.parts:
                continue
            try:
                src = py.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            for m in _re.finditer(r'@filter\.command\("([^"]+)"\)', src):
                real.add(m.group(1))

    if not real:
        return "扫不到插件源码（%s），没法对账。" % root

    missing = sorted(real - listed)   # 源码有、表里没有
    extra = sorted(listed - real)     # 表里有、源码没有

    lines = ["**指令表对账**", ""]
    lines.append("源码里 %d 条 / 手工表 %d 条" % (len(real), len(listed)))
    if not missing and not extra:
        lines.append("")
        lines.append("两边一致，没有问题。")
        return "\n".join(lines)

    if missing:
        lines.append("")
        lines.append("**表里漏了 %d 条**（源码有，/HAUT 里查不到）：" % len(missing))
        for c in missing:
            lines.append("·  " + "/" + c)
    if extra:
        lines.append("")
        lines.append("**表里多出 %d 条**（源码里已经没有了）：" % len(extra))
        for c in extra:
            lines.append("·  " + "/" + c)

    lines.append("")
    lines.append("改哪一边是人决定的，这里只报差异。")
    return "\n".join(lines)


def _card_renderer():
    """按文件路径加载 haut_card（绕开 sys.modules 缓存），拿不到回 None。"""
    try:
        import importlib.util as _ilu
        import sys as _sys
        from pathlib import Path as _P
        path = _P(__file__).resolve().parent.parent / "astrbot_plugin_haut_jwc" / "haut_card.py"
        if not path.exists():
            return None
        tag = "haut_card_%d" % int(path.stat().st_mtime)
        hc = _sys.modules.get(tag)
        if hc is None:
            spec = _ilu.spec_from_file_location(tag, path)
            hc = _ilu.module_from_spec(spec)
            spec.loader.exec_module(hc)
            _sys.modules[tag] = hc
        if getattr(hc, "load_mode", lambda: "带头像图片")() == getattr(hc, "MODE_TEXT", "纯文字"):
            return None
        return hc
    except Exception:
        return None




def _quoted_text(event) -> str:
    """抠「被引用那条消息」的文字（不同 AstrBot 版本 Reply 字段不一样，能拿多少拿多少）。"""
    try:
        msg = getattr(getattr(event, "message_obj", None), "message", None) or []
    except Exception:
        msg = []
    for seg in msg:
        name = seg.__class__.__name__
        if name not in ("Reply", "ReplyMessage", "Quote"):
            continue
        for attr in ("message_str", "text", "content", "message"):
            v = getattr(seg, attr, None)
            if isinstance(v, str) and v.strip():
                return v.strip()
        chain = getattr(seg, "chain", None) or getattr(seg, "message", None)
        if isinstance(chain, (list, tuple)):
            parts = []
            for c in chain:
                t = getattr(c, "text", None)
                if isinstance(t, str):
                    parts.append(t)
            if parts:
                return "".join(parts).strip()
    return ""





def _group_of(event) -> str:
    """取群号：优先 message_obj.group_id，其次从 unified_msg_origin 里抠。"""
    try:
        gid = getattr(getattr(event, "message_obj", None), "group_id", None)
        if gid:
            return str(gid)
    except Exception:
        pass
    try:
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        m = __import__("re").search(r"GroupMessage:(\d+)", umo)
        if m:
            return m.group(1)
    except Exception:
        pass
    return ""

def _rest(event, *cmds) -> str:
    """拿「命令之后」的整段文字（**保留内部空格**）。

    为什么要它：部分 AstrBot 版本里 `GreedyStr` 只给第一个词（甚至空），
    多参数命令（`/胖乖登录 手机号 验证码`）靠它解析必错 —— 表现就是永远回「用法」。
    这里直接读 `message_str`，掐掉开头的 `/命令` 再返回。
    """
    raw = str(getattr(event, "message_str", "") or "").strip()
    for name in [c for c in (cmds or ()) if c]:
        for head in ("/" + name, "／" + name):
            if raw.startswith(head):
                rest = raw[len(head):]
                if not rest or rest[0] in " \t\u3000":
                    return rest.strip()
    parts = raw.split(None, 1)          # 认不出命令名：退化成「丢掉第一段」
    return parts[1].strip() if len(parts) > 1 else ""


def _argv(event, *cmds) -> list:
    """`_rest` 再按空白切。"""
    return _rest(event, *cmds).split()


REPEAT_TEXT_LIMIT = 3000      # QQ 单段文字上限留点余量
REPEAT_TEXT_MAXPARTS = 3      # 最多切几段（再多就不像"复读"了）


def _split_text(txt: str, limit: int = REPEAT_TEXT_LIMIT,
                max_parts: int = REPEAT_TEXT_MAXPARTS) -> list:
    """长文字切成若干段。**超出的部分明确丢弃**（调用方要提示），不静默截断。"""
    txt = str(txt or "")
    if not txt:
        return []
    return [txt[i:i + limit] for i in range(0, len(txt), limit)][:max_parts]


def _repeat_opts(raw: str) -> tuple:
    """解析 `/复读` 的可选参数 → (opts, 剩下的文字)。

    认不出的 `-x` 一律原样留在文字里 —— 用户的正文不该被吞。
    """
    opts = {"n": 1, "q": False, "t": False, "noat": False, "raw": False, "del": False}
    words = str(raw or "").split()
    text = []
    i = 0
    while i < len(words):
        w = words[i]
        nxt = words[i + 1] if i + 1 < len(words) else ""
        if w in ("-n", "--n", "-times") and nxt.isdigit():
            opts["n"] = max(1, min(5, int(nxt)))
            i += 2
            continue
        if w in ("-q", "--quote"):
            opts["q"] = True
        elif w in ("-t", "--text"):
            opts["t"] = True
        elif w in ("-noat", "--no-at"):
            opts["noat"] = True
        elif w in ("-raw", "--raw"):
            opts["raw"] = True
        elif w in ("-del", "--del"):
            opts["del"] = True
        else:
            text.append(w)
        i += 1
    return opts, " ".join(text)


async def _fetch_quoted_raw(event):
    """取被引用消息的原始段（文字/图片/表情/卡片/合并转发）和发送者。"""
    reply_id = None
    for seg in (getattr(getattr(event, "message_obj", None), "message", None) or []):
        if seg.__class__.__name__ in ("Reply", "ReplyMessage", "Quote"):
            reply_id = (getattr(seg, "id", None) or getattr(seg, "message_id", None)
                        or getattr(seg, "reply_id", None))
            break
    if not reply_id:
        return None, []
    bot = getattr(event, "bot", None)
    for obj in (bot, getattr(bot, "api", None)):
        if obj is None:
            continue
        for meth in ("call_action", "call_api"):
            fn = getattr(obj, meth, None)
            if not fn:
                continue
            for style in ("kwargs", "dict"):
                try:
                    data = await (fn("get_msg", message_id=int(reply_id)) if style == "kwargs"
                                  else fn("get_msg", {"message_id": int(reply_id)}))
                except TypeError:
                    continue
                except Exception:
                    continue
                msg = (data or {}).get("message") if isinstance(data, dict) else None
                sender = str(((data or {}).get("sender") or {}).get("user_id") or "") if isinstance(data, dict) else ""
                segs = []
                if isinstance(msg, str):
                    segs = [{"type": "text", "data": {"text": msg}}]
                elif isinstance(msg, list):
                    segs = [x for x in msg if isinstance(x, dict)]
                return sender, segs
    return None, []


@register("astrbot_plugin_haut_campus", "HAUT Vibe Coding Group.", "河工大校园助手", "1.35.1")


def _bili_ts(ts=None, text: str = "") -> int:
    """把 B 站的发布时间弄成 unix 秒。

    动态接口里 `module_author` 有时只给 `pub_time`（字符串「2026-11-11 18:25」），
    拿不到 `pub_ts` 就会一路 0 —— 卡片上就显示成 `1970-01-01 08:00`。
    """
    import datetime as _dt
    try:
        if ts:
            v = int(float(ts))
            if v > 0:
                return v
    except Exception:  # noqa: BLE001
        pass
    s = str(text or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return int(_dt.datetime.strptime(s, fmt).timestamp())
        except Exception:  # noqa: BLE001
            continue
    return 0


def _bili_date(ts, text: str = ""):
    v = _bili_ts(ts, text)
    if not v:
        return ""          # 读不到就留空，不显示 1970
    try:
        import datetime as _dt
        return _dt.datetime.fromtimestamp(v).strftime("%Y-%m-%d %H:%M")
    except Exception:  # noqa: BLE001
        return ""


def _bili_card(item):
    """把 B 站更新画成一张 PNG（版式/配色走 cardstyle：日间、夜间都能看）。

    参数用 dict：kind(视频/动态) / type_label / title / desc / author / time / bvid / url。
    PIL 或字体缺失时回 None（调用方退回文字，不假装画得出来）。
    """
    try:
        import cardstyle as cs
    except Exception:  # noqa: BLE001  同目录按路径兜底
        import importlib.util
        import os
        import sys

        here = os.path.dirname(os.path.abspath(__file__))
        spec = importlib.util.spec_from_file_location("cardstyle", os.path.join(here, "cardstyle.py"))
        cs = importlib.util.module_from_spec(spec)
        sys.modules.setdefault("cardstyle", cs)
        spec.loader.exec_module(cs)

    kind = str(item.get("kind") or "动态")
    tag = "新视频" if kind == "视频" else ("动态 · " + str(item.get("type_label") or "动态"))
    title = str(item.get("title") or "").replace("\n", " ").strip() or "（无标题）"
    desc = str(item.get("desc") or "").replace("\n", " ").strip()
    if desc == title:
        desc = ""
    date = _bili_date(item.get("time"), str(item.get("time_text") or ""))
    bv = str(item.get("bvid") or "")
    url = str(item.get("url") or "")
    author = str(item.get("author") or "").strip()

    head = []
    if author:
        head.append("UP：" + author)
    head.append("时间：" + (date or "没读到（B站没给）"))
    if bv:
        head.append("BV：" + bv)

    secs = [(title, head)]
    if desc:
        secs.append(("正文", [desc[:300] + ("…" if len(desc) > 300 else "")]))
    if url:
        secs.append(("打开", [url]))

    mode = str(getattr(_bili_card, "_mode", "") or "auto")
    png = cs.render_report("B站 · 河工大追踪", [tag], secs,
                           footer="B站 · 河工大追踪 · " + time.strftime("%m-%d %H:%M"), mode=mode)
    if not png:
        return None
    import tempfile
    from pathlib import Path as _Path

    out_dir = _Path(tempfile.gettempdir()) / "haut_bili_cards"
    out_dir.mkdir(parents=True, exist_ok=True)
    fp = out_dir / ("bili-%s.png" % str(item.get("id") or "x").replace("/", "_"))
    try:
        fp.write_bytes(png)
    except Exception:  # noqa: BLE001
        return None
    return str(fp)

class HautCampusPlugin(Star):
    def __init__(self, context: Context, config=None, *args, **kwargs):
        super().__init__(context)
        self.config = config if isinstance(config, dict) else {}
        self.links = dict(DEFAULT_LINKS)
        self.links.update(self.config.get("campus_links") or {})
        self._cache: dict[str, tuple[float, str]] = {}
        # 图片样式：日间/夜间/自动（配置 card_style 或 /图片样式 写下的文件都认）
        try:
            self._apply_card_style(self._card_style())
        except Exception:  # noqa: BLE001
            pass
        logger.info("[haut_campus] 入口 %d 个；新闻/通知/天气 走公开来源" % len(self.links))

        # ── 每日播报：三个配置项各读一次，读不懂 / 没配目标都在日志里说清
        self._push_task = None
        self._temp_task = None
        self._bili_task = None
        #: 刷浏览的后台 asyncio 任务（feed_id → task），`/取消刷浏览` 靠它真取消
        self._huyou_jobs: dict[str, object] = {}

        #: B 站推送开关。**独立于天气/新闻** —— 它每 10 分钟查一次，
        #: 和每天 07:00 的播报不是一个频率，必须分开。
        self._bili_enabled = _as_bool(self.config.get("bili_push_enabled", True))
        # 配置项真的生效：schema 里一直有 bili_uid / bili_interval / bili_include_dynamic，
        # 代码却只读类常量 —— 用户改配置等于没改，而且 `_bili_include_dynamic` 从来没人赋值，
        # 每轮 _bili_fetch 都 AttributeError，被外层 except 吞成一行 info（2026-10-29 修）。
        try:
            self.BILI_UID = str(self.config.get("bili_uid") or self.BILI_UID).strip()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.BILI_INTERVAL = max(120, int(self.config.get("bili_interval") or self.BILI_INTERVAL))
        except Exception:  # noqa: BLE001
            self.BILI_INTERVAL = 600
        self._bili_include_dynamic = _as_bool(self.config.get("bili_include_dynamic", True))
        self._pushed_day = ""            # 已经推过的日期（同一天只推一次）
        # 从磁盘恢复：插件重载后同一天不再重复播报（之前每次重载都重推，群里刷 2-4 份）
        try:
            import json as _j
            _f = _data_dir() / "daily_push.json"
            if _f.exists():
                self._pushed_day = str((_j.loads(_f.read_text(encoding="utf-8")) or {}).get("day") or "")
        except Exception:
            pass
        # **默认开**：以前默认 False，而配置项又没在 README 里说清，
        # 结果这个功能装了等于没装（永远不响）。开箱能用比「默认保守」重要 ——
        # 真不想要的人发 `/推送 关` 就行，那比让所有人去翻配置容易。
        self._push_enabled = _as_bool(self.config.get("daily_push_enabled", True))
        raw_at = self.config.get("daily_push_time")
        hour, minute, time_ok = _parse_hhmm(raw_at if raw_at not in (None, "") else "07:00")
        self._push_at = (hour, minute)
        if not time_ok:
            logger.warning("[haut_campus] daily_push_time 读不懂（「%s」），按默认 07:00 处理；格式要 HH:MM"
                           % (raw_at,))
        self._push_targets, _bad_targets = _parse_targets(self.config.get("daily_push_targets"))
        # 把「发过命令的会话」并进来（用户发 `/推送 这里` 时写进去的）
        try:
            for _u in self._remembered_targets():
                if _u not in self._push_targets:
                    self._push_targets.append(_u)
        except Exception:
            pass
        if _bad_targets:
            logger.warning("[haut_campus] 这些推送目标不像 umo，跳过不发：%s（要形如 aiocqhttp:GroupMessage:123456）"
                           % "、".join(_bad_targets))
        if not self._push_enabled:
            logger.info("[haut_campus] 每日播报关着（daily_push_enabled=false），不会自动推")
        elif not self._push_targets:
            logger.warning("[haut_campus] 每日播报开着，但没配推送目标（daily_push_targets 为空）—— 不推。"
                           "填 umo，形如 aiocqhttp:GroupMessage:123456")
        else:
            try:
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    loop = asyncio.get_event_loop()
                self._push_task = loop.create_task(self._daily_loop())
                logger.info("[haut_campus] 每日播报：每天 %02d:%02d 推到 %d 个目标（下次 %s）"
                            % (hour, minute, len(self._push_targets), _next_fire_text(hour, minute)))
            except Exception as e:
                logger.warning("[haut_campus] 每日播报任务没起来：%s: %s" % (type(e).__name__, e))

        # ── 临时文件自动清理：**无条件启动**（播报关着也要清，否则 data/temp 会一直涨）──
        try:
            try:
                loop3 = asyncio.get_running_loop()
            except RuntimeError:
                loop3 = asyncio.get_event_loop()
            self._temp_task = loop3.create_task(self._temp_loop())
        except Exception as e:  # noqa: BLE001
            logger.warning("[haut_campus] 临时清理任务没起来：%s: %s" % (type(e).__name__, e))

        # ── B 站推送：独立任务、独立频率 ──
        #
        # **和 `_daily_loop` 分开**：那个每天 07:00 一次，这个每 10 分钟一次。
        # 塞进同一个循环里会导致天气/新闻也被查 144 遍/天。
        try:
            try:
                loop2 = asyncio.get_running_loop()
            except RuntimeError:
                loop2 = asyncio.get_event_loop()
            self._bili_task = loop2.create_task(self._bili_loop())
            logger.info("[haut_campus] B站推送：%s（每 %d 秒查一次，UID %s）"
                        % ("开" if self._bili_enabled else "关",
                           self.BILI_INTERVAL, self.BILI_UID))
        except Exception as e:
            logger.warning("[haut_campus] B站轮询没起来：%s: %s" % (type(e).__name__, e))

    # ── 公共
    async def _fetch(self, url: str, timeout: int = 12) -> str:
        """抓一页/一个接口，回正文。

        2026-10-22 修：原来在 logger 里引用了还没赋值的 `text`（必抛 NameError），
        于是 `/新闻` `/天气` 一律被 except 接住、一律说「抓不到 / 接口不通」——
        明明是代码自己炸了，说成网络问题就是糊人。
        """
        if aiohttp is None:
            raise RuntimeError("服务器缺 aiohttp（pip install aiohttp 后重启 AstrBot）")
        async with aiohttp.ClientSession(headers={"User-Agent": UA}) as s:
            async with s.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                r.raise_for_status()
                body = await r.text(errors="ignore")
        logger.info("[haut_campus] 抓取 %s → %d 字节" % (url[:60], len(body or "")))
        return body

    async def _grab(self, label: str, url: str, limit: int = 8):
        """抓列表页并挑出「像新闻」的链接，回 (items, 失败说明)。

        成功时失败说明是空串；失败时 items 为空，说明里写清是哪一类失败
        （连不上 / 对面拒绝 / 本机缺库 / 页面没解析出来）。
        `/新闻` `/教务通知` 与每日播报共用这一条路，不各写一套。
        """
        try:
            html = await self._fetch(url)
        except Exception as e:
            kind, detail = _classify_fetch(e)
            logger.warning("[haut_campus] 抓 %s 失败（%s）：%s" % (label, kind, detail))
            return [], "抓不到%s：%s" % (label, _fetch_why(kind, detail))
        items = pick_links(html, url, limit)
        if not items:
            logger.info("[haut_campus] %s 页面上没挑出链接（判据：标题 8-60 字 + href 带 info/ 或 .htm）"
                        % label)
            return [], "%s页面上没解析出列表（可能改版了）" % label
        return items, ""

    async def _list(self, label: str, url: str, limit: int = 8) -> str:
        key = label + "|" + url
        hit = self._cache.get(key)
        if hit and time.time() - hit[0] < 600:
            return hit[1]
        items, err = await self._grab(label, url, limit)
        if err:
            return ("%s。\n直接看：%s\n"
                    "（学校站点偶尔改版，抓不到我会直说，不给你编标题）" % (err, url))
        lines = ["【%s】来源：%s" % (label, url)]
        for i, (t, u) in enumerate(items, 1):
            lines.append("%d. %s\n   %s" % (i, t, u))
        lines.append("")
        lines.append("（抓的是公开页面，缓存 10 分钟）")
        text = "\n".join(lines)
        self._cache[key] = (time.time(), text)
        return text

    # ── 每日播报（定时推送；不占命令名，靠三个配置项开关）
    async def _weather_data(self, lat: float, lon: float) -> dict:
        """拉一次 open-meteo 并解析成 dict（`/天气` 与每日播报共用）。

        失败时抛 WeatherError —— 分清是「连不上 / 对面拒绝 / 回了网页 / 字段读不懂」。
        """
        api = (
            "https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s"
            "&current=temperature_2m,relative_humidity_2m,precipitation,weather_code,wind_speed_10m"
            "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max"
            "&timezone=Asia%%2FShanghai&forecast_days=2"
        ) % (lat, lon)
        try:
            raw = await self._fetch(api, timeout=10)
        except Exception as e:
            kind, detail = _classify_fetch(e)
            raise WeatherError(kind, detail) from None
        try:
            data = json.loads(raw)
        except Exception:
            head = (raw or "").strip()[:60].replace("\n", " ").replace("\r", " ")
            raise WeatherError("notjson", "回包开头是「%s」" % (head or "（空）")) from None
        try:
            cur = data["current"]
            daily = data["daily"]
            if not isinstance(cur, dict) or not isinstance(daily, dict):
                raise TypeError("current / daily 不是对象")
            cur["temperature_2m"]
            cur["relative_humidity_2m"]
            cur["wind_speed_10m"]
            daily["temperature_2m_max"]
            daily["temperature_2m_min"]
            daily["time"]
        except Exception as e:
            raise WeatherError("parse", "%s: %s" % (type(e).__name__, e)) from None
        return data

    def _weather_lines(self, label: str, data: dict):
        """把一个校区的天气排成一行，并按今日最高/最低温给一句穿衣建议。

        回 (行列表, 穿衣建议)。温度字段缺了就说「读不出来」，
        **不拿 0 顶**、也不凭感觉给建议。
        """
        cur = data["current"]
        daily = data["daily"]
        try:
            code = int(cur.get("weather_code", -1))
        except (TypeError, ValueError):
            code = -1
        desc = WMO.get(code, "未知天气")
        tmax_list = daily.get("temperature_2m_max") or []
        tmin_list = daily.get("temperature_2m_min") or []
        tmin = tmin_list[0] if tmin_list else None
        tmax = tmax_list[0] if tmax_list else None
        if not (isinstance(tmin, (int, float)) and isinstance(tmax, (int, float))):
            return (["· %s：%s（今天的最高/最低温字段没给全，这一步读不出来）" % (label, desc)],
                    "今日最高/最低温没拿到，不猜穿什么。")
        now_t = cur.get("temperature_2m")
        head = "· %s：%s，" % (label, desc)
        if isinstance(now_t, (int, float)):
            head += "现在 %.1f℃，" % float(now_t)
        else:
            head += "现在温度没给，"
        head += "今天 %.0f~%.0f℃" % (float(tmin), float(tmax))
        pop = daily.get("precipitation_probability_max") or []
        if pop and pop[0] is not None:
            head += "，降水概率 %s%%" % pop[0]
        return [head], dressing_advice(float(tmin), float(tmax))

    async def _send(self, umo: str, text: str) -> bool:
        """往一个 umo 会话发纯文字。发不出去回 False（原因进日志），不假装成功。"""
        if MessageChain is None:
            logger.warning("[haut_campus] 这个版本没有 MessageChain，每日播报发不出去")
            return False
        try:
            try:
                chain = MessageChain().message(text)
            except Exception:
                chain = MessageChain(chain=[Plain(text)] if Plain is not None else [])
            if not getattr(chain, "chain", None) and Plain is not None:
                chain = MessageChain(chain=[Plain(text)])
            ok = await self.context.send_message(umo, chain)
            return bool(ok)
        except Exception as e:
            logger.warning("[haut_campus] 发到 %s 失败：%s: %s" % (umo, type(e).__name__, e))
            return False

    async def _send_card(self, umo: str, path: str, caption: str = "") -> bool:
        """发一张图卡（可以带一行文字说明）。没有图、发不出去都回 False，由调用方退回文字。"""
        if not path:
            return False
        try:
            from astrbot.api.message_components import Image as _Img
            from astrbot.api.event import MessageChain as _MC

            chain = [_Img.fromFileSystem(str(path))]
            if caption and Plain is not None:
                chain.append(Plain(caption))
            await self.context.send_message(umo, _MC(chain))
            return True
        except Exception as e:  # noqa: BLE001
            logger.info("[haut_campus] 图卡发不出去（%s），退回文字" % e)
            return False

    async def _weather_report(self):
        """天气那张。回 (图片路径 或 None, 文字兜底)。

        两个校区各查一次 —— 降水是局地的，合并成一句等于骗人。
        """
        now = datetime.now()
        day = "%s 周%s" % (now.strftime("%m月%d日"), "一二三四五六日"[now.weekday()])

        campuses = []
        advice = ""
        travel_advice = ""
        for label, lat, lon in (
            ("莲花街校区", LAT, LON),
            ("嵩山路校区", SONGSHAN_LAT, SONGSHAN_LON),
        ):
            try:
                data = await self._weather_data(lat, lon)
            except WeatherError as e:
                logger.warning("[haut_campus] 播报里 %s 天气失败：%s" % (label, e.why()))
                campuses.append((label, None, e.why()))
                continue
            except Exception as e:
                logger.warning("[haut_campus] 播报里 %s 天气异常：%s" % (label, e))
                campuses.append((label, None, "%s: %s" % (type(e).__name__, e)))
                continue

            cur = data.get("current") or {}
            daily = data.get("daily") or {}
            try:
                t_now = int(round(float(cur.get("temperature_2m"))))
                temp = "%d°" % t_now
            except (TypeError, ValueError):
                temp = "?"

            try:
                code = int(cur.get("weather_code", -1))
            except (TypeError, ValueError):
                code = -1
            desc = WMO.get(code, "未知天气")

            try:
                lo = int(round(float((daily.get("temperature_2m_min") or [None])[0])))
                hi = int(round(float((daily.get("temperature_2m_max") or [None])[0])))
                rng = "%d° ~ %d°" % (lo, hi)
            except (TypeError, ValueError, IndexError):
                rng = ""

            try:
                hum = "%.0f%%" % float(cur.get("relative_humidity_2m"))
            except (TypeError, ValueError):
                hum = ""
            try:
                wind = "%.0f km/h" % float(cur.get("wind_speed_10m"))
            except (TypeError, ValueError):
                wind = ""

            campuses.append((label, temp, desc, rng, hum, wind))

            # 出行建议取第一个拿到数据的校区（和穿衣同一取法）
            if not travel_advice:
                travel_advice = travel_advice_of(cur)

            # 穿衣建议取第一个拿到数据的校区（两个校区温度差不多，说两遍没意义）
            if not advice:
                try:
                    _block, advice = self._weather_lines(label, data)
                except Exception:
                    advice = ""

        festivals = festivals_of(now)

        footer = "数据：open-meteo 公开接口（无需账号）；坐标取校区附近，温差以实地为准"

        # 文字兜底
        text_lines = ["【河工大天气】" + day, ""]
        for c in campuses:
            if c[1] is None:
                text_lines.append("· %s：天气没拿到 —— %s" % (c[0], c[2]))
            else:
                bits = [c[0], c[1], c[2]]
                if c[3]:
                    bits.append(c[3])
                text_lines.append("· " + "　".join(x for x in bits if x))
        if festivals:
            text_lines.append("")
            text_lines.append("今天是：" + "、".join(festivals))
        if advice:
            text_lines.append("")
            text_lines.append("穿衣：" + advice)
        if travel_advice:
            text_lines.append("出行：" + travel_advice)
        text_lines.append("")
        text_lines.append(footer)

        img = None
        try:
            pc = _load_push_card()
            if pc is not None and pc.available():
                import asyncio as _a
                img = await _a.to_thread(
                    pc.render_weather_card, day, campuses, advice,
                    travel_advice, festivals, footer)
        except Exception as e:
            logger.warning("[haut_campus] 画天气卡失败：%s" % e)

        return img, "\n".join(text_lines)

    async def _news_report(self):
        """新闻那张（只列标题）。回 (图片路径 或 None, 文字兜底)。"""
        now = datetime.now()
        day = "%s 周%s" % (now.strftime("%m月%d日"), "一二三四五六日"[now.weekday()])

        url = (self.config.get("news_url") or self.links.get("学校官网")
               or DEFAULT_LINKS.get("学校官网", ""))
        items, err = await self._grab("校园新闻", url, 6)
        titles = [_title_clean(t) for t, _l in items] if not err else []

        footer = "只列标题；链接发 /新闻 看"

        # 文字兜底
        text_lines = ["【河工大新闻】" + day, ""]
        if err:
            text_lines.append("这次没抓到 —— " + err + "。")
            text_lines.append("（源：%s）" % url)
        elif not titles:
            text_lines.append("这次没抓到标题。")
        else:
            for i, t in enumerate(titles, 1):
                text_lines.append("%d. %s" % (i, t))
            text_lines.append("")
            text_lines.append(footer + "（源：%s）" % url)

        img = None
        try:
            pc = _load_push_card()
            if pc is not None and pc.available():
                import asyncio as _a
                img = await _a.to_thread(pc.render_news_card, day, titles, err or "", footer)
        except Exception as e:
            logger.warning("[haut_campus] 画新闻卡失败：%s" % e)

        return img, "\n".join(text_lines)

    def _is_owner(self, uid) -> bool:
        """owner 判定：读共享的 `haut_perm.json`，再退回配置 `admin_qq`。"""
        try:
            import json as _j
            from pathlib import Path as _P
            perm = _P(__file__).parent.parent.parent / "haut_perm.json"
            if perm.exists():
                d = _j.loads(perm.read_text(encoding="utf-8"))
                owners = d.get("owners") or d.get("owner") or []
                if isinstance(owners, str):
                    owners = [owners]
                if str(uid) in [str(x) for x in owners]:
                    return True
        except Exception:
            pass
        adm = self.config.get("admin_qq") or []
        if isinstance(adm, (str, int)):
            adm = [adm]
        return str(uid) in [str(x) for x in adm]

    # ── B 站推送（UP 主有新视频/动态就推）──

    #: 河南工业大学的 B 站 UID
    # 类级默认：__init__ 万一在中途抛异常（配置读崩、super 报错），bili_test 也不会 AttributeError
    _bili_include_dynamic = True
    BILI_UID = "1966517420"

    #: 多久查一次（秒）。10 分钟够用又不至于被限流。
    BILI_INTERVAL = 600

    def _bili_state_file(self):
        from pathlib import Path
        p = Path(_data_dir()) / "bili_state.json"
        _migrate("bili_state.json", p)
        return p

    def _bili_state(self) -> dict:
        try:
            import json as _j
            f = self._bili_state_file()
            if not f.exists():
                return {}
            v = _j.loads(f.read_text(encoding="utf-8"))
            return v if isinstance(v, dict) else {}
        except Exception:
            return {}

    def _bili_save_state(self, d: dict):
        try:
            import json as _j
            self._bili_state_file().write_text(
                _j.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    # ── B 站登录 ──

    def _bili_cookie_file(self):
        from pathlib import Path
        return Path(_data_dir()) / "bili_cookie.json"

    def _bili_cookie(self) -> str:
        """读已保存的 cookie 串。没登录过回空串。"""
        try:
            import json as _j
            f = self._bili_cookie_file()
            if not f.exists():
                return ""
            d = _j.loads(f.read_text(encoding="utf-8"))
            if not isinstance(d, dict):
                return ""
            parts = []
            for k in ("SESSDATA", "bili_jct", "DedeUserID", "buvid3"):
                v = d.get(k)
                if v:
                    parts.append("%s=%s" % (k, v))
            return "; ".join(parts)
        except Exception:
            return ""

    def _bili_save_cookie(self, pairs: dict) -> bool:
        """存 cookie。`pairs` 是 `{名字: 值}`。"""
        try:
            import json as _j
            from pathlib import Path as _P
            f = _P(self._bili_cookie_file())
            f.parent.mkdir(parents=True, exist_ok=True)
            d = {}
            if f.exists():
                try:
                    d = _j.loads(f.read_text(encoding="utf-8")) or {}
                except Exception:
                    d = {}
            if not isinstance(d, dict):
                d = {}
            for k, v in pairs.items():
                if v:
                    d[k] = v
            f.write_text(_j.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
            return True
        except Exception:
            return False

    async def _bili_qr_start(self):
        """申请一个登录二维码。回 `(url, qrcode_key)` 或 `("", "")`。"""
        import json as _json
        UA2 = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
        try:
            req = urllib.request.Request(
                "https://passport.bilibili.com/x/passport-login/web/qrcode/generate",
                headers={"User-Agent": UA2, "Referer": "https://www.bilibili.com/"})
            with urllib.request.urlopen(req, timeout=15) as r:
                d = _json.loads(r.read().decode("utf-8"))
            if d.get("code") != 0:
                return "", ""
            data = d.get("data") or {}
            return str(data.get("url") or ""), str(data.get("qrcode_key") or "")
        except Exception as e:
            logger.info("[haut_campus] B站二维码申请失败：%s" % e)
            return "", ""

    async def _bili_qr_poll(self, key: str):
        """轮询扫码状态。回 `(状态, cookie字典)`。

        状态：`wait`（未扫）/ `scanned`（已扫未确认）/ `ok` / `expired` / `err`
        """
        import json as _json
        UA2 = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
        try:
            u = ("https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
                 "?qrcode_key=%s&source=main-fe-header" % urllib.parse.quote(key))
            req = urllib.request.Request(u, headers={
                "User-Agent": UA2, "Referer": "https://www.bilibili.com/"})
            with urllib.request.urlopen(req, timeout=15) as r:
                raw = r.read().decode("utf-8")
                cookies = {}
                # **从 Set-Cookie 头里抠** —— 这是登录成功的唯一凭据
                try:
                    for h in r.headers.get_all("Set-Cookie") or []:
                        kv = h.split(";")[0]
                        if "=" in kv:
                            k2, v2 = kv.split("=", 1)
                            cookies[k2.strip()] = v2.strip()
                except Exception:
                    pass
            d = _json.loads(raw)
            if d.get("code") != 0:
                return "err", {}
            inner = (d.get("data") or {}).get("code")
            # 86101 未扫码 / 86090 已扫未确认 / 0 成功
            if inner == 86101:
                return "wait", {}
            if inner == 86090:
                return "scanned", {}
            if inner == 0:
                return "ok", cookies
            if inner == 86038:
                return "expired", {}
            return "err", {}
        except Exception:
            return "err", {}

    async def _bili_login_by_password(self, phone: str, pwd: str):
        """账密登录。回 `(成功?, 说明, cookie字典)`。

        **密码不落盘** —— 加密后发出去，拿到 cookie 就丢。
        """
        import json as _json
        UA2 = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

        # ① 拿公钥
        try:
            req = urllib.request.Request(
                "https://passport.bilibili.com/x/passport-login/web/key",
                headers={"User-Agent": UA2, "Referer": "https://www.bilibili.com/"})
            with urllib.request.urlopen(req, timeout=15) as r:
                d = _json.loads(r.read().decode("utf-8"))
            data = d.get("data") or {}
            hash_ = str(data.get("hash") or "")
            pub = str(data.get("key") or "")
            if not hash_ or not pub:
                return False, "拿不到 B 站公钥", {}
        except Exception as e:
            return False, "拿公钥失败：%s" % type(e).__name__, {}

        # ② RSA 加密 "hash + 密码"
        try:
            import base64 as _b64
            enc = None
            # cryptography（AstrBot 一般带）
            try:
                from cryptography.hazmat.primitives import serialization, hashes
                from cryptography.hazmat.primitives.asymmetric import padding
                key_obj = serialization.load_pem_public_key(pub.encode("utf-8"))
                ct = key_obj.encrypt(
                    (hash_ + pwd).encode("utf-8"),
                    padding.PKCS1v15(),
                )
                enc = _b64.b64encode(ct).decode("ascii")
            except Exception:
                enc = None
            # pycryptodome 兜底
            if not enc:
                try:
                    from Crypto.PublicKey import RSA as _RSA
                    from Crypto.Cipher import PKCS1_v1_5 as _PK
                    k = _RSA.import_key(pub.encode("utf-8"))
                    enc = _b64.b64encode(
                        _PK.new(k).encrypt((hash_ + pwd).encode("utf-8"))).decode("ascii")
                except Exception as e2:
                    return False, ("没有可用的 RSA 库（cryptography / pycryptodome 都没装）：%s"
                                   % type(e2).__name__), {}
        except Exception as e:
            return False, "加密失败：%s" % type(e).__name__, {}

        # ③ 提交
        try:
            body = urllib.parse.urlencode({
                "source": "main-fe-header",
                "username": phone,
                "password": enc,
                "keep": "1",
            }).encode("utf-8")
            req2 = urllib.request.Request(
                "https://passport.bilibili.com/x/passport-login/web/login",
                data=body,
                headers={
                    "User-Agent": UA2,
                    "Referer": "https://www.bilibili.com/",
                    "Content-Type": "application/x-www-form-urlencoded",
                })
            with urllib.request.urlopen(req2, timeout=15) as r2:
                raw = r2.read().decode("utf-8")
                cookies = {}
                try:
                    for h in r2.headers.get_all("Set-Cookie") or []:
                        kv = h.split(";")[0]
                        if "=" in kv:
                            k2, v2 = kv.split("=", 1)
                            cookies[k2.strip()] = v2.strip()
                except Exception:
                    pass
            d2 = _json.loads(raw)
            if d2.get("code") == 0:
                return True, "登录成功", cookies
            return False, "B 站回 %s：%s" % (d2.get("code"), d2.get("message") or ""), {}
        except Exception as e:
            return False, "提交失败：%s" % type(e).__name__, {}

    # ── B 站接口签名（WBI）─────────────────────────────────────────────
    #
    # 2023 年起 B 站把「空间」类接口换成了 **WBI 签名**：不带 `w_rid`/`wts` 直接回
    # `-352`（风控校验失败）或 412。这一步不补，视频列表看起来「没数据」、动态几乎永远空，
    # 而且不报错 —— 最容易被当成「UP 主没更新」。
    #
    # 算法：取 nav 接口的 img/sub 两张图名，拼成 64 字符的 raw key，
    # 按固定置换表取前 32 位做 mixinKey；请求参数按 key 排序、过滤 `!'()*` 后 urlencode，
    # 再 md5(query + mixinKey) = w_rid。参数里再加 `wts`（秒级时间戳）。
    _WBI_TAB = (
        46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
        27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
        37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
        22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
    )

    def _wbi_mixin_key(self, raw: str) -> str:
        return "".join(raw[i] for i in self._WBI_TAB)[:32]

    async def _wbi_keys(self, session) -> str:
        """取 mixinKey；拿不到就回空串（调用方退回不带签名的请求）。"""
        try:
            async with session.get("https://api.bilibili.com/x/web-interface/nav",
                                   headers={"User-Agent": UA2}) as r:
                d = await r.json(content_type=None)
            wbi = ((d.get("data") or {}).get("wbi_img") or {})
            img = str(wbi.get("img_url") or "").rsplit("/", 1)[-1].split(".")[0]
            sub = str(wbi.get("sub_url") or "").rsplit("/", 1)[-1].split(".")[0]
            if img and sub:
                return self._wbi_mixin_key(img + sub)
        except Exception as e:  # noqa: BLE001
            logger.info("[haut_campus] 取 WBI 密钥失败：%s" % e)
        return ""

    def _wbi_sign(self, params: dict, mixin: str) -> str:
        import hashlib as _h
        import urllib.parse as _up

        p = dict(params)
        p["wts"] = int(time.time())
        items = []
        for k in sorted(p):
            v = str(p[k])
            v = "".join(ch for ch in v if ch not in "!'()*")
            items.append((_up.quote(k, safe=""), _up.quote(v, safe="")))
        query = "&".join("%s=%s" % (k, v) for k, v in items)
        p["w_rid"] = _h.md5((query + mixin).encode("utf-8")).hexdigest()
        return _up.urlencode(p)

    async def _bili_cookie_header(self, session) -> str:
        """把登录 cookie 与「游客基础 cookie」合起来。

        游客 cookie 从 `x/frontend/finger/spi` 取（`buvid3`/`buvid4`）：不带它，
        空间接口会直接 412。**登录 cookie 不再整串覆盖** —— 以前那样会把新拿到的 buvid3 顶掉。
        """
        saved = self._bili_cookie()          # "SESSDATA=...; bili_jct=..."
        parts = [x.strip() for x in saved.split(";") if x.strip()] if saved else []
        have = {x.split("=", 1)[0] for x in parts}
        try:
            async with session.get("https://api.bilibili.com/x/frontend/finger/spi",
                                   headers={"User-Agent": UA2}) as r:
                d = await r.json(content_type=None)
            data = d.get("data") or {}
            for key, val in (("buvid3", data.get("b_3")), ("buvid4", data.get("b_4"))):
                if val and key not in have:
                    parts.append("%s=%s" % (key, val))
        except Exception:
            pass
        if "b_nut" not in have:
            parts.append("b_nut=%d" % int(time.time()))
        return "; ".join(parts)

    async def _bili_rss_videos(self, session, uid: str):
        """视频接口被风控时的兜底：走 RSSHub 的公开路由。

        为什么要兜底：`x/space/wbi/arc/search` 对**机房 IP** 经常直接回
        `-412 request was banned`（签名是对的，是 IP 被限），换多少次 mixinKey 都没用。
        RSSHub 这层是别人维护的公共出口，拿到的是同一批视频，代价是慢一点、可能抽风，
        所以只在主接口失败时才试。
        """
        import xml.etree.ElementTree as _ET

        urls = [
            "https://rsshub.app/bilibili/user/video/" + uid,
            "https://rsshub.rssforever.com/bilibili/user/video/" + uid,
        ]
        for u in urls:
            try:
                async with session.get(u, headers={"User-Agent": UA2}) as r:
                    if r.status != 200:
                        continue
                    raw = await r.text()
                root = _ET.fromstring(raw)
                out = []
                for it in root.iter("item"):
                    link = (it.findtext("link") or "").strip()
                    title = (it.findtext("title") or "").strip()
                    if not link or "/video/" not in link:
                        continue
                    bv = link.rsplit("/", 1)[-1].split("?")[0]
                    desc = (it.findtext("description") or "").strip()
                    desc = re.sub(r"<[^>]+>", "", desc)[:200]
                    out.append({
                        "id": "v_" + bv,
                        "bvid": bv,
                        "kind": "视频",
                        "title": title or "（无标题）",
                        "desc": desc,
                        "url": link,
                        "time": 0,
                        "cover": "",
                    })
                if out:
                    logger.info("[haut_campus] 视频走 RSSHub 兜底，拿到 %d 条" % len(out))
                    return out
            except Exception as e:  # noqa: BLE001
                logger.info("[haut_campus] RSSHub（%s）没成：%s" % (u.split('/')[2], type(e).__name__))
        return []

    async def _bili_fetch(self):
        """拉 UP 主的视频与动态。回 (列表, 失败说明)。

        视频走 `x/space/wbi/arc/search`（**带 WBI 签名**），动态走
        `x/polymer/web-dynamic/v1/feed/space`（同样要签名 + 游客 cookie）。
        `-352` 表示签名/风控没过：刷新一次 mixinKey 再试同一轮，仍失败就带说明返回。
        """
        uid = str(getattr(self, "BILI_UID", "") or "").strip()
        ua = UA2
        out = []
        err = ""

        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            cookie = await self._bili_cookie_header(session)
            mixin = await self._wbi_keys(session)

            def headers(referer):
                h = {"User-Agent": ua, "Referer": referer,
                     "Accept": "application/json, text/plain, */*"}
                if cookie:
                    h["Cookie"] = cookie
                return h

            async def get_signed(base: str, params: dict, referer: str):
                q = self._wbi_sign(params, mixin) if mixin else                     __import__("urllib.parse", fromlist=["urlencode"]).urlencode(params)
                async with session.get(base + "?" + q, headers=headers(referer)) as r:
                    return await r.json(content_type=None), r.status

            # ── 视频 ──
            try:
                d, status = await get_signed(
                    "https://api.bilibili.com/x/space/wbi/arc/search",
                    {"mid": uid, "ps": 10, "pn": 1, "order": "pubdate"},
                    "https://space.bilibili.com/%s/video" % uid,
                )
                code = d.get("code")
                if code in (-352, -412) and mixin:
                    mixin = await self._wbi_keys(session)
                    d, status = await get_signed(
                        "https://api.bilibili.com/x/space/wbi/arc/search",
                        {"mid": uid, "ps": 10, "pn": 1, "order": "pubdate"},
                        "https://space.bilibili.com/%s/video" % uid,
                    )
                    code = d.get("code")
                if code == 0:
                    vlist = ((d.get("data") or {}).get("list") or {}).get("vlist") or []
                    for v in vlist:
                        bv = str((v or {}).get("bvid") or "")
                        if not bv:
                            continue
                        out.append({
                            "id": "v_" + bv,
                            "kind": "视频",
                            "title": str(v.get("title") or "").strip() or "（无标题）",
                            "desc": str(v.get("description") or "").strip(),
                            "bvid": bv,
                            "url": "https://www.bilibili.com/video/" + bv,
                            "time": _bili_ts(v.get("created")),
                            "cover": ("https:" + str(v.get("pic"))) if v.get("pic") else "",
                        })
                elif code == -799:
                    return out, "限流（-799），这轮跳过"
                elif code in (-352, -412):
                    # 签名是对的（动态接口同签名能通），这两个码基本都是 IP 被风控
                    fallback = await self._bili_rss_videos(session, uid)
                    if fallback:
                        out.extend(fallback)
                        err = ""
                    else:
                        err = "风控（%s）：这个 IP 被 B 站限了，RSSHub 兜底也没拿到" % code
                elif code == -404:
                    err = "UP 主不存在或已注销（mid=%s）" % uid
                else:
                    err = "视频接口回 %s：%s" % (code, d.get("message") or "")
            except Exception as e:  # noqa: BLE001
                err = "视频接口异常：%s" % type(e).__name__

            # ── 动态（失败不致命）──
            if getattr(self, "_bili_include_dynamic", True):
                try:
                    d2, _st = await get_signed(
                        "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space",
                        {"host_mid": uid, "features": "itemOpusStyle"},
                        "https://space.bilibili.com/%s/dynamic" % uid,
                    )
                    if d2.get("code") == 0:
                        items = (d2.get("data") or {}).get("items") or []
                        for it in items:
                            did = str((it or {}).get("id_str") or "")
                            if not did:
                                continue
                            md = ((it.get("modules") or {}).get("module_dynamic") or {})
                            txt = str(((md.get("desc") or {}).get("text")) or "").strip()
                            cover = ""
                            major = md.get("major") or {}
                            if isinstance(major, dict):
                                draw = (major.get("draw") or {})
                                arr = draw.get("items") or []
                                if arr and isinstance(arr[0], dict):
                                    cover = str(arr[0].get("src") or "")
                                arch = (major.get("archive") or {})
                                if not cover and arch.get("cover"):
                                    cover = str(arch.get("cover"))
                            tmap = {
                                "DYNAMIC_TYPE_DRAW": "图文", "DYNAMIC_TYPE_WORD": "文字",
                                "DYNAMIC_TYPE_AV": "视频", "DYNAMIC_TYPE_ARTICLE": "专栏",
                                "DYNAMIC_TYPE_LIVE": "直播", "DYNAMIC_TYPE_FORWARD": "转发",
                                "DYNAMIC_TYPE_MUSIC": "音乐", "DYNAMIC_TYPE_PGC": "番剧",
                            }
                            raw_type = str(it.get("type") or "")
                            label = tmap.get(raw_type, "动态")
                            bvid = ""
                            if isinstance(major, dict):
                                arch2 = major.get("archive") or {}
                                bvid = str(arch2.get("bvid") or "")
                            # 正文/标题：照 multi_parser 的做法按 major.type 分派
                            desc2 = str(((md.get("desc") or {}).get("text")) or "").strip()
                            arch = (major.get("archive") or {}) if isinstance(major, dict) else {}
                            opus = (major.get("opus") or {}) if isinstance(major, dict) else {}
                            art = (major.get("article") or {}) if isinstance(major, dict) else {}
                            draw2 = (major.get("draw") or {}) if isinstance(major, dict) else {}
                            if not txt and arch.get("title"):
                                txt = str(arch.get("title") or "").strip()
                            if not desc2 and arch.get("desc"):
                                desc2 = str(arch.get("desc") or "").strip()
                            if not txt and opus.get("title"):
                                txt = str(opus.get("title") or "").strip()
                            if not desc2 and isinstance(opus.get("summary"), dict):
                                desc2 = str((opus.get("summary") or {}).get("text") or "").strip()
                            if not txt and art.get("title"):
                                txt = str(art.get("title") or "").strip()
                            if not desc2 and art.get("desc"):
                                desc2 = str(art.get("desc") or "").strip()
                            n_pics = len([x for x in (draw2.get("items") or []) if isinstance(x, dict)])
                            if not txt and n_pics:
                                txt = "图文动态（%d 张图）" % n_pics
                            if not txt:
                                txt = "%s动态" % label
                            if not cover and n_pics:
                                if not str(cover or ""):
                                    pass
                            out.append({
                                "id": "d_" + did,
                                "kind": "动态",
                                "type_label": label,
                                "title": txt[:80],
                                "desc": desc2,
                                "bvid": bvid,
                                "url": "https://t.bilibili.com/" + did,
                                "time": _bili_ts(
                                    (((it.get("modules") or {}).get("module_author") or {}).get("pub_ts"))
                                    or it.get("pub_ts"),
                                    str((((it.get("modules") or {}).get("module_author") or {}).get("pub_time"))
                                        or "")),
                                "cover": cover,
                                "author": str((((it.get("modules") or {}).get("module_author") or {})
                                               .get("name")) or ""),
                                "type_raw": raw_type,
                            })
                    elif d2.get("code") not in (0,):
                        logger.info("[haut_campus] 动态接口回 %s（不影响视频）" % d2.get("code"))
                except Exception as e:  # noqa: BLE001
                    logger.info("[haut_campus] 动态这一轮没拉到：%s" % type(e).__name__)

        return out, err

    async def _send_bili_item(self, umo: str, item: dict, text: str) -> bool:
        """发一条 B 站更新：有封面就走「图 + 文字」，没有就只发文字。

        封面是 **URL**（`https://i0.hdslb.com/...`），用 `Image.fromURL`；
        某些平台/版本没有这个方法或不允许外链，失败就退回纯文字 —— 推送不能因为封面挂掉。
        """
        cover = str(item.get("cover") or "").strip()
        if cover.startswith("//"):
            cover = "https:" + cover
        # 先尝试画一张信息卡（标题/简介/日期/BV/链接）
        card = _bili_card(item)
        if card:
            try:
                from astrbot.api.message_components import Image as _Img2
                from astrbot.api.event import MessageChain as _MC2
                await self.context.send_message(umo, _MC2([_Img2.fromFileSystem(card)]))
                return True
            except Exception as e:  # noqa: BLE001
                logger.info("[haut_campus] B站卡片没发出去（%s），退回封面/文字" % type(e).__name__)
        if cover:
            try:
                from astrbot.api.message_components import Image as _Img
                from astrbot.api.event import MessageChain as _MC

                await self.context.send_message(umo, _MC([_Img.fromURL(cover)]))
                if await self._send(umo, text):
                    return True
            except Exception as e:  # noqa: BLE001
                logger.info("[haut_campus] B站封面没发出去（%s），只发文字" % type(e).__name__)
        return await self._send(umo, text)

    async def _bili_check(self):
        """查一次，有新东西就推。回推了几条。"""
        if not getattr(self, "_bili_enabled", False):
            return 0
        targets = self._sync_targets()
        if not targets:
            return 0

        items, err = await self._bili_fetch()
        # 记一笔最近一次查询结果，/b站状态 直接读它（不在状态命令里再打一次接口）
        self._bili_last = {
            "at": time.time(), "count": len(items or []), "err": err or "",
            "videos": sum(1 for x in (items or []) if x.get("kind") == "视频"),
            "dynamics": sum(1 for x in (items or []) if x.get("kind") == "动态"),
        }
        if err and not items:
            logger.info("[haut_campus] B站这轮没查成：%s" % err)
            return 0
        if not items:
            return 0

        st = self._bili_state()
        seen = st.get("seen") or []
        seen_set = set(seen) if isinstance(seen, list) else set()

        # **第一次运行：全部记下但不推**
        first_time = not seen_set
        ids_now = [x["id"] for x in items]
        new_items = [] if first_time else [x for x in items if x["id"] not in seen_set]

        merged = ids_now + [s for s in seen if s not in set(ids_now)]
        st["seen"] = merged[:100]
        self._bili_save_state(st)

        if first_time:
            logger.info("[haut_campus] B站首次运行，记下 %d 条（不推）" % len(items))
            return 0
        if not new_items:
            return 0

        new_items.sort(key=lambda x: x.get("time") or 0)
        pushed = 0
        for umo in targets:
            for it in new_items[:5]:
                # 不用 Markdown 星号：纯文本推送里 ** 会原样显示
                date = _bili_date(it.get("time"))
                if it.get("kind") == "视频":
                    desc = str(it.get("desc") or "").strip().replace("\n", " ")
                    if len(desc) > 120:
                        desc = desc[:120] + "…"
                    text = "【新视频】%s\n简介：%s\n日期：%s\nBV号：%s\n%s" % (
                        it["title"], desc if desc else "（没有简介）",
                        date or "未知", it.get("bvid") or "未知", it["url"])
                else:
                    text = "【动态 · %s】%s\n日期：%s\n%s" % (
                        it.get("type_label") or "动态", it["title"], date or "未知", it["url"])
                ok = await self._send_bili_item(umo, it, text)
                if ok:
                    pushed += 1
                else:
                    logger.warning("[haut_campus] B站这条没发出去：%s → %s" % (it.get("id"), umo))
        logger.info("[haut_campus] B站推了 %d 条（%d 个目标，本轮新 %d 条）"
                    % (pushed, len(targets), len(new_items)))
        return pushed

    async def _bili_loop(self):
        """B 站轮询。**和天气/新闻的 `_daily_loop` 分开** ——
        那两个每天一次，这个每 10 分钟一次。"""
        import asyncio as _a
        while True:
            try:
                await _a.sleep(self.BILI_INTERVAL)
                await self._bili_check()
            except _a.CancelledError:
                return
            except Exception as e:
                logger.info("[haut_campus] B站轮询出错：%s" % e)

    def _targets_file(self):
        from pathlib import Path
        p = Path(_data_dir()) / "push_targets.json"
        _migrate("push_targets.json", p)
        return p

    def _remembered_targets(self):
        """读「记住的会话」列表。"""
        try:
            import json as _j
            f = self._targets_file()
            if not f.exists():
                return []
            v = _j.loads(f.read_text(encoding="utf-8"))
            return [str(x) for x in v] if isinstance(v, list) else []
        except Exception:
            return []

    def _save_remembered(self, arr):
        try:
            import json as _j
            self._targets_file().write_text(
                _j.dumps(arr, ensure_ascii=False, indent=2), encoding="utf-8")
            return True
        except Exception:
            return False

    def _sync_targets(self):
        """把记住的会话并进内存里的 _push_targets（配置里的保留）。"""
        try:
            conf, _bad = _parse_targets(self.config.get("daily_push_targets"))
            merged = list(conf)
            for u in self._remembered_targets():
                if u not in merged:
                    merged.append(u)
            self._push_targets = merged
        except Exception:
            pass
        return getattr(self, "_push_targets", [])

    async def _send_rich(self, umo: str, img, text: str) -> bool:
        """有图发图，没图发文字。**两条都失败才算失败**（这里只管一条）。"""
        if img:
            try:
                from astrbot.api.message_components import Image as _Img
                from astrbot.api.event import MessageChain as _MC
                await self.context.send_message(umo, _MC([_Img.fromFileSystem(str(img))]))
                return True
            except Exception as e:
                logger.warning("[haut_campus] 发图失败（%s），退回文字" % e)
        return await self._send(umo, text)

    async def _daily_loop(self):
        """每 20 秒看一眼钟：到配置的时刻推一次，同一天只推一次（迟到 6 小时内补推）。

        防重复一共三层，缺一层就会出现「同一天 2–4 份」：
          ① `self._pushed_day` —— 同一实例内（也从 `daily_push.json` 回填，重启后仍有效）；
          ② 模块级 `_PUSH_DONE` —— 同进程里的多个实例/多个循环（`/推送 开` 会再建一个 task）；
          ③ `daily_push-<日期>.lock` 原子占位 —— 跨进程（两个 AstrBot、或两个插件目录各一份）。
        以前第 ③ 层建文件失败时是 `except Exception: pass` **继续往下推**，磁盘满/目录只读
        的时候三层全失效 ⇒ 每个实例各推一份，正好对上「2–4 份」那个现象。
        """
        hour, minute = self._push_at
        while True:
            try:
                await asyncio.sleep(20)
                if not self._push_enabled:
                    # `/推送 关` 之后不再推（以前只改标志、循环照跑，关不掉）
                    continue
                now = datetime.now()
                target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                day = now.strftime("%Y-%m-%d")
                if now < target:
                    continue                      # 今天还没到点
                if (now - target).total_seconds() > PUSH_LATE_SEC:
                    # 早就过了窗口（比如晚上才重启）：记成已推，明天照常，不补一条隔夜的
                    _PUSH_DONE.add(day)
                    continue
                if self._pushed_day == day or day in _PUSH_DONE:
                    continue
                # 先在进程内占位，再落盘占位：两个都成功才推
                _PUSH_DONE.add(day)
                self._pushed_day = day
                claim = _data_dir() / ("daily_push-%s.lock" % day)
                try:
                    fd = os.open(str(claim), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    os.write(fd, str(os.getpid()).encode("ascii"))
                    os.close(fd)
                except FileExistsError:
                    logger.info("[haut_campus] 今天的播报已被别的实例推过，跳过")
                    continue
                except Exception as e:
                    # 建不了占位就别推：宁可少一条，也不要每隔 20 秒多一条
                    logger.warning("[haut_campus] 建不了播报占位文件（%s: %s，%s），这一轮不推"
                                   % (type(e).__name__, e, claim))
                    continue
                if len(_PUSH_DONE) > 30:
                    _PUSH_DONE.clear()
                    _PUSH_DONE.add(day)
                # 落盘：记 day + pid + 数据目录，下次有人问「谁推的」能看出是两台机器还是两个目录
                try:
                    (_data_dir() / "daily_push.json").write_text(
                        json.dumps({"day": day, "pid": os.getpid(), "data_dir": str(_data_dir()),
                                  "at": now.strftime("%Y-%m-%d %H:%M:%S")},
                                 ensure_ascii=False), encoding="utf-8")
                except Exception:
                    pass
                logger.info("[haut_campus] 到点（%02d:%02d，现在 %02d:%02d），开始拼每日播报；"
                            "占位=%s pid=%s"
                            % (hour, minute, now.hour, now.minute, claim.name, os.getpid()))
                # **两张图**：天气一张、新闻一张；每种、每个目标各自再占一次位，
                # 这样「同一天同一群」无论从哪条代码路径过来都只会收到一份。
                w_img, w_text = await self._weather_report()
                n_img, n_text = await self._news_report()
                for umo in list(self._push_targets):
                    for kind, img, txt in (("天气", w_img, w_text), ("新闻", n_img, n_text)):
                        if not self._claim_push(day, kind, umo):
                            logger.info("[haut_campus] %s 的%s今天已经推过，跳过" % (umo, kind))
                            continue
                        ok = await self._send_rich(umo, img, txt)
                        self._log_push(day, kind, umo, bool(ok))
                        if ok:
                            logger.info("[haut_campus] 每日播报已推到 %s（%s=%s）"
                                        % (umo, kind, "图" if img else "文"))
                        else:
                            logger.warning("[haut_campus] 每日播报没发出去：%s / %s" % (umo, kind))
            except asyncio.CancelledError:
                logger.info("[haut_campus] 每日播报循环已取消")
                return
            except Exception as e:
                logger.warning("[haut_campus] 每日播报这一轮出错：%s: %s" % (type(e).__name__, e))

    # ── 临时文件自动清理 ─────────────────────────────────────────
    async def _temp_loop(self):
        """每 10 分钟看一眼 `data/temp`：超时的临时图片/语音顺手清掉。

        为什么要它：AstrBot 把聊天里的图片中转成 `media_image_<时间>_<hash>.jpg` 堆在
        `data/temp` 里，**它自己不清** —— 群里发图越多，磁盘越少（用户截图里就是一长串）。
        这里只动「临时中转产物」，不动日志/配置/插件数据。
        """
        if not _as_bool(self.config.get("temp_auto_clean", True)):
            logger.info("[haut_campus] 临时文件自动清理关着（temp_auto_clean=false）")
            return
        keep = float(self.config.get("temp_keep_hours") or 24)
        cap = int(self.config.get("temp_max_files") or 400)
        first = True
        while True:
            try:
                if not first:
                    await asyncio.sleep(600)
                first = False
                r = clean_temp(keep_hours=keep, max_files=cap)
                if r.get("deleted"):
                    logger.info("[haut_campus] 自动清理临时文件：删了 %d 个（%s），还剩 %d 个"
                                % (r["deleted"], _human_bytes(r["freed"]), r["left"]))
            except asyncio.CancelledError:
                logger.info("[haut_campus] 临时清理循环已取消")
                return
            except Exception as e:  # noqa: BLE001
                logger.warning("[haut_campus] 清理临时文件出错：%s: %s" % (type(e).__name__, e))

    # ── 推送占位与记录 ────────────────────────────────────────────
    def _claim_push(self, day: str, kind: str, umo: str) -> bool:
        """(日期, 种类, 目标) 的原子占位：拿到 True 才发，拿不到就说明今天已经发过。"""
        import hashlib
        tag = hashlib.sha1(str(umo).encode("utf-8")).hexdigest()[:10]
        f = _data_dir() / ("push-%s-%s-%s.lock" % (day, kind, tag))
        try:
            fd = os.open(str(f), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, ("%s %s" % (os.getpid(), umo)).encode("utf-8"))
            os.close(fd)
            return True
        except FileExistsError:
            return False
        except Exception as e:  # noqa: BLE001
            # 建不了占位就别发：宁可少一条，也不要重复
            logger.warning("[haut_campus] 建不了推送占位（%s: %s），这次不发" % (type(e).__name__, e))
            return False

    def _log_push(self, day: str, kind: str, umo: str, ok: bool) -> None:
        """每次真实发送都留一行，排查「到底谁在推」时直接看。"""
        try:
            rec = {"day": day, "kind": kind, "umo": umo, "ok": bool(ok),
                   "pid": os.getpid(), "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
            with open(_data_dir() / "daily_push_log.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception as e:  # noqa: BLE001
            logger.info("[haut_campus] 推送记录没写成：%s" % e)

    def _push_history(self, day: str = "", limit: int = 20) -> list:
        """读 `daily_push_log.jsonl`（默认只看今天），最新的在前。"""
        f = _data_dir() / "daily_push_log.jsonl"
        if not f.is_file():
            return []
        day = day or datetime.now().strftime("%Y-%m-%d")
        rows = []
        try:
            for line in f.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if str(rec.get("day") or "") == day:
                    rows.append(rec)
        except Exception:  # noqa: BLE001
            return []
        return rows[-int(limit):][::-1]

    # ── 命令
    async def _download_temp(self, url: str, prefix: str = "tmp"):
        import tempfile, uuid
        from pathlib import Path as _Path
        if not aiohttp:
            return None
        out = _Path(tempfile.gettempdir()) / ("haut-%s-%s.img" % (prefix, uuid.uuid4().hex[:8]))
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as sess:
            async with sess.get(url) as r:
                if r.status != 200:
                    return None
                data = await r.read()
        if len(data) < 1024:
            return None
        out.write_bytes(data)
        return str(out)

    async def _call_api(self, event, action: str, **params):
        """兼容不同 AstrBot/OneBot 签名；失败抛最后一次异常。

        **一律带 self_id**：aiocqhttp 的 WebSocketReverseApi 是 elif 链 —— 给了 self_id
        却对不上会直接抛 ApiNotAvailable，而不给时要靠「连接数 == 1」赌；
        带对反而最稳（`/复读`、合并转发都走这里）。
        """
        sid = _self_id_of_event(event)
        if sid and "self_id" not in params and sid.isdigit():
            params = dict(params)
            params["self_id"] = int(sid)
        bot = getattr(event, "bot", None)
        last = None
        for obj in (bot, getattr(bot, "api", None)):
            if obj is None:
                continue
            for meth in ("call_action", "call_api"):
                fn = getattr(obj, meth, None)
                if not fn:
                    continue
                for style in ("kwargs", "dict"):
                    try:
                        return await (fn(action, **params) if style == "kwargs" else fn(action, params))
                    except TypeError as e:
                        last = e
                        continue
        raise RuntimeError(str(last or "当前平台不支持 " + action))

    @filter.command("复读")
    async def repeat_cmd(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        """**整体**复读被引用的那条消息：文字 / @ / 图片 / 表情 / 卡片 / 语音 / 合并转发都不丢。

        可选参数（可任意组合）：
          -n 3     复读 3 次（1–5，默认 1）
          -q       带上「回复」关系一起发
          -t       只复读文字（不要图/@/卡片）
          -noat    去掉 @
          -raw     把原始段结构打印出来（排查卡片/未知段专用）
          -del     复读完把原消息撤回
        """
        raw = _rest(event, "复读") or str(arg or "").strip()
        opts, text = _repeat_opts(raw)
        sender, segs = await _fetch_quoted_raw(event)

        if opts.get("raw"):
            import json as _json
            try:
                dump = _json.dumps(segs, ensure_ascii=False)
            except Exception:
                dump = str(segs)
            yield event.plain_result("原始段（%d 段）：\n%s" % (len(segs or []), dump[:1800]))
            return

        if not segs:
            if text:
                for _ in range(opts["n"]):
                    yield event.plain_result(text)
                return
            yield event.plain_result(
                "用法：**引用**一条消息再发 /复读（整体复读，不丢段）\n"
                "  -n 3     复读 3 次（最多 5）\n"
                "  -q       带上「回复」关系\n"
                "  -t       只复读文字\n"
                "  -noat    去掉 @\n"
                "  -raw     打印原始段（排查卡片/未知段）\n"
                "  -del     复读后撤回原消息\n"
                "也可以直接：/复读 想说的话")
            return

        # 合并转发：按 id 直接转发
        fwd = next((x for x in segs if x.get("type") == "forward"), None)
        if fwd:
            fid = str((fwd.get("data") or {}).get("id") or "")
            gid = _group_of(event)
            if fid and gid:
                try:
                    await self._call_api(event, "send_group_forward_msg", group_id=int(gid),
                                         messages=[{"type": "node", "data": {"id": fid}}])
                    return
                except Exception as e:
                    logger.info("[haut_campus] 合并转发复读失败：%s" % e)
                yield event.plain_result("这条是合并转发，当前连接转发不了。")
                return
            yield event.plain_result("这条是合并转发，需要群里才能转发。")
            return

        # 引用关系（-q 才带）
        reply_id = None
        for seg in (getattr(getattr(event, "message_obj", None), "message", None) or []):
            if seg.__class__.__name__ in ("Reply", "ReplyMessage", "Quote"):
                reply_id = (getattr(seg, "id", None) or getattr(seg, "message_id", None)
                            or getattr(seg, "reply_id", None))
                break

        only_text = bool(opts.get("t"))
        out_segs, notes = [], []
        if opts.get("q") and reply_id:
            out_segs.append({"type": "reply", "data": {"id": str(reply_id)}})

        for seg in segs:
            st = str(seg.get("type") or "")
            d = seg.get("data") or {}
            if st == "reply":
                continue                      # 原消息自己的引用关系不带过来
            if st == "text":
                for piece in _split_text(str(d.get("text") or "")):
                    out_segs.append({"type": "text", "data": {"text": piece}})
                continue
            if st == "at":
                if only_text or opts.get("noat"):
                    continue
                qq = str(d.get("qq") or "")
                if qq:
                    out_segs.append({"type": "at", "data": {"qq": qq}})
                continue
            if st == "image":
                if only_text:
                    continue
                u = str(d.get("url") or d.get("file") or "")
                if u:
                    out_segs.append({"type": "image", "data": {"file": u}})   # 不去重：整体复读
                else:
                    notes.append("图片（没有地址）")
                continue
            if st == "face":
                if not only_text:
                    out_segs.append({"type": "face", "data": {"id": str(d.get("id") or "")}})
                continue
            if st == "mface":
                if not only_text:
                    out_segs.append({"type": "mface", "data": d})
                continue
            if st == "record":
                if only_text:
                    continue
                u = str(d.get("url") or d.get("file") or "")
                p2 = await self._download_temp(u, "repeat") if u else ""
                if not p2:
                    notes.append("语音（没下到）")
                    continue
                try:
                    import base64 as _b64
                    with open(p2, "rb") as f:
                        body = "base64://" + _b64.b64encode(f.read()).decode("ascii")
                    out_segs.append({"type": "record", "data": {"file": body}})
                except Exception:
                    notes.append("语音")
                continue
            if st in ("json", "xml"):
                if only_text:
                    continue
                out_segs.append({"type": st, "data": d})      # 卡片：原样转发
                continue
            if st == "video":
                u = str(d.get("url") or d.get("file") or "")
                if only_text or not u:
                    notes.append("视频")
                    continue
                out_segs.append({"type": "video", "data": {"file": u}})
                continue
            if st == "file":
                notes.append("文件（跨会话发不了）")
                continue
            notes.append(st or "未知段")

        if len(out_segs) > 60:
            notes.append("段数太多只复读前 60 段")
            out_segs = out_segs[:60]

        if not out_segs:
            yield event.plain_result("这条消息里没有可复读的内容%s。"
                                     % (("（%s）" % "、".join(sorted(set(notes)))) if notes else ""))
            return

        # 用 OneBot 直发，避免 AstrBot 给命令回包自动加「@ + 引用」
        import asyncio as _asyncio
        gid = _group_of(event)
        sent = 0
        for i in range(opts["n"]):
            try:
                if gid:
                    await self._call_api(event, "send_group_msg", group_id=int(gid), message=out_segs)
                else:
                    await self._call_api(event, "send_private_msg",
                                         user_id=int(event.get_sender_id()), message=out_segs)
                sent += 1
            except Exception as e:
                logger.info("[haut_campus] 复读直发失败（%s）" % e)
                break
            if i + 1 < opts["n"]:
                await _asyncio.sleep(0.6)

        if not sent:
            # 退回：context 发（同样不带 @）。复读不了的段要说出来，不能悄悄丢掉
            dropped = []
            for seg in out_segs:
                if seg["type"] == "text":
                    yield event.plain_result(seg["data"]["text"])
                elif seg["type"] == "image":
                    p = await self._download_temp(seg["data"]["file"], "repeat")
                    if p:
                        yield event.image_result(p)
                    else:
                        dropped.append("图片")
                elif seg["type"] in ("at", "face", "mface", "json", "xml", "video", "reply"):
                    dropped.append(str(seg["type"]))
            if dropped:
                yield event.plain_result("（有 %d 段这条连接上复读不了，已跳过：%s）"
                                         % (len(set(dropped)), "、".join(sorted(set(dropped)))))
            return

        if opts.get("del") and reply_id:
            self._del_later(event, reply_id)

        if notes:
            yield event.plain_result("（没复读：%s）" % "、".join(sorted(set(notes))))

    def _del_later(self, event, message_id) -> None:
        """`-del`：复读完把原消息撤回（失败只记日志，不打扰用户）。"""
        async def _go():
            try:
                import asyncio as _asyncio
                await _asyncio.sleep(1.0)
                await self._call_api(event, "delete_msg", message_id=int(message_id))
            except Exception as e:
                logger.info("[haut_campus] 撤回原消息失败：%s" % e)

        try:
            import asyncio as _asyncio
            _asyncio.get_event_loop().create_task(_go())
        except Exception as e:
            logger.info("[haut_campus] 撤回任务没起来：%s" % e)

    # ── 图片样式（日/夜/自动）────────────────────────────────────
    def _card_style_file(self):
        return _data_dir() / "card_style.json"

    def _card_style(self) -> str:
        """配置优先 → /图片样式 写下的文件 → auto。"""
        try:
            cfg = str(self.config.get("card_style") or "").strip()
            if cfg:
                return cfg
        except Exception:  # noqa: BLE001
            pass
        try:
            import json as _j
            f = self._card_style_file()
            if f.is_file():
                return str((_j.loads(f.read_text(encoding="utf-8")) or {}).get("style") or "auto")
        except Exception:  # noqa: BLE001
            pass
        return "auto"

    def _apply_card_style(self, mode: str) -> None:
        """把样式设进各卡片模块（它们每画一张都重新应用，所以立刻生效）。"""
        try:
            _bili_card._mode = str(mode or "auto")      # B站卡也跟随
        except Exception:  # noqa: BLE001
            pass
        mods = [huyou_card]
        pc = _load_push_card()
        if pc is not None:
            mods.append(pc)
        for mod in mods:
            try:
                setter = getattr(mod, "set_mode", None)
                if setter:
                    setter(mode)
            except Exception:  # noqa: BLE001
                pass

    @filter.command("图片样式")
    async def card_style_cmd(self, event: AstrMessageEvent, arg: str = ""):
        """图片（卡片）用日间还是夜间：/图片样式 日|夜|自动。"""
        a = (_rest(event, "图片样式") or str(arg or "")).strip().lower()
        names = {"日": "day", "白天": "day", "日间": "day", "浅色": "day", "亮": "day",
                 "夜": "night", "夜间": "night", "晚上": "night", "深色": "night", "暗": "night",
                 "自动": "auto", "auto": "auto", "day": "day", "light": "day",
                 "night": "night", "dark": "night"}
        if not a:
            cur = self._card_style()
            label = {"day": "日间", "night": "夜间"}.get(cur, "自动（19:00–07:00 夜间）")
            yield event.plain_result("现在的图片样式：%s\n改：/图片样式 日|夜|自动" % label)
            return
        if a not in names:
            yield event.plain_result("认不出「%s」。用法：/图片样式 日|夜|自动" % a)
            return
        mode = names[a]
        try:
            import json as _j
            f = self._card_style_file()
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(_j.dumps({"style": mode}, ensure_ascii=False), encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            logger.warning("[haut_campus] 样式没写进文件：%s" % e)
        self._apply_card_style(mode)
        label = {"day": "日间", "night": "夜间"}.get(mode, "自动（19:00–07:00 夜间）")
        yield event.plain_result("✅ 图片样式：%s（下一张卡就生效）" % label)

    # ── 胖乖生活（发码/登录/附近店铺/设备）
    def _pg(self) -> "Pangguai":
        if not hasattr(self, "_pg_client"):
            try:
                rf = str(_data_dir() / "pangguai_relay.json")
            except Exception:
                rf = ""
            self._pg_client = Pangguai(relay_file=rf)
            # 默认允许用内置转发（152.136.20.68:8900 + 默认密钥）：直连被 WAF 拦时自动切
            self._pg_client.auto_relay = bool(self.config.get("pangguai_relay_auto", True))
            rb = str(self.config.get("pangguai_relay_base") or "").strip()
            rk = str(self.config.get("pangguai_relay_key") or "").strip()
            if rb and not (self._pg_client.relay.get("base") or ""):
                self._pg_client.set_relay(rb, rk)
                self._pg_client.auto_relay = True
        return self._pg_client

    @filter.command("胖乖转发")
    async def pg_relay(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        """配置国内转发：/胖乖转发 http://1.2.3.4:8900/proxy rk_xxx ；/胖乖转发 关"""
        a = _rest(event, "胖乖转发") or str(arg or "").strip()
        c = self._pg()
        if a in ("关", "off", "关闭", ""):
            if not a:
                st = "当前转发：%s（密钥：%s）" % (
                    c.relay_base() or "未配置（直连）",
                    "内置默认" if not (c.relay.get("key") or "") else "已自定义")
                yield event.plain_result(
                    st + "\n设置：/胖乖转发 http://国内IP:8900/proxy 密钥"
                    "\n（插件内置默认 %s，不配也能用；/胖乖转发 关 可彻底关掉）" % _PG_DEFAULT_BASE)
                return
            c.disable_relay()
            yield event.plain_result("已关闭转发（连内置默认也关掉），以后只走直连。")
            return
        parts = a.split()
        base = parts[0]
        key = parts[1] if len(parts) > 1 else ""
        if not base.startswith("http"):
            yield event.plain_result("地址要以 http:// 开头，例：/胖乖转发 http://152.136.20.68:8900/proxy rk_xxx")
            return
        c.set_relay(base, key)
        h = await c.relay_health()
        if h.get("ok"):
            tail = "健康检查：通了（%s）" % (h.get("msg") or "ok")
        else:
            tail = ("健康检查：没通 —— %s\n先确认那台国内机器上 `python pangguai_relay.py --port 8900 --key …` 在跑、8900 放行。"
                    % (h.get("msg") or "（没给原因）"))
        yield event.plain_result("✅ 已设置转发：%s\n%s\n被 WAF 拦（405/网页）时会自动走它；也可 /胖乖原始 验证。"
                                 % (base, tail))

    @filter.command("胖乖验证码")
    async def pg_send_code(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        parts0 = _argv(event, "胖乖验证码") or str(arg or "").split()
        phone = parts0[0] if parts0 else ""
        if not phone.isdigit() or len(phone) != 11:
            yield event.plain_result("用法：/胖乖验证码 13800138000（11 位手机号）")
            return
        r = await self._pg().send_code(phone)
        if not r.get("ok"):
            yield event.plain_result("发码失败（%s）：%s" % (r.get("code"), r.get("msg") or "未知原因"))
            return
        uid = str(getattr(event, "get_sender_id", lambda: "")() or "")
        if not hasattr(self, "_pg_pending"):
            self._pg_pending = {}
        if uid:
            self._pg_pending[uid] = phone
        yield event.plain_result("✅ 已给 %s 发验证码。收到后发：/胖乖登录 %s <4位验证码>" % (pg_mask(phone), phone))

    @filter.command("胖乖登录")
    async def pg_login(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        parts = _argv(event, "胖乖登录") or str(arg or "").split()
        if len(parts) < 2:
            pending = getattr(self, "_pg_pending", {}).get(str(getattr(event, "get_sender_id", lambda: "")() or ""), "")
            tip = ("（刚才发码的号：%s）" % pg_mask(pending)) if pending else ""
            yield event.plain_result("用法：/胖乖登录 手机号 验证码%s" % tip)
            return
        phone, code = parts[0], parts[1]
        r = await self._pg().login(phone, code)
        if not r.get("ok"):
            yield event.plain_result("登录失败（%s）：%s" % (r.get("code"), r.get("msg") or "验证码可能过期"))
            return
        # token 落盘，方便下次直接用
        try:
            import json as _j
            f = _data_dir() / "pangguai.json"
            f.write_text(_j.dumps({"phone": phone, "token": r.get("token"), "userId": r.get("userId")}, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
        yield event.plain_result("✅ 胖乖登录成功（%s）。现在可以 /胖乖店铺 或 /胖乖设备 <店铺编号>" % pg_mask(phone))

    @filter.command("胖乖店铺")
    async def pg_shops(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        a = _rest(event, "胖乖店铺") or str(arg or "").strip()
        if a in PG_CAMPUS:
            lat, lng = PG_CAMPUS[a]
            used = a
        elif len(a.split()) == 2 and all(x.replace(".", "").isdigit() for x in a.split()):
            lat, lng = a.split()
            used = "%s, %s" % (lat, lng)
        elif a:
            yield event.plain_result(
                "「%s」这个位置我不认识。\n"
                "用法：/胖乖店铺 莲花街 ｜ /胖乖店铺 嵩山路 ｜ /胖乖店铺 34.8385 113.5601" % a)
            return
        else:
            # 关键：不给坐标时上游回「参数不正确（code 1）」，默认用莲花街校区
            lat, lng = PG_CAMPUS.get("莲花街", ("34.8385", "113.5601"))
            used = "莲花街（默认）"
        r = await self._pg().shops(lat, lng)
        if not r.get("ok"):
            yield event.plain_result(
                "查店铺失败（%s）：%s\n（用 %s 的坐标 %s,%s；换校区：/胖乖店铺 嵩山路）"
                % (r.get("code"), r.get("msg") or "未知原因", used, lat, lng))
            return
        # 记下这一页，供 `/胖乖设备 <序号>` 用（那串 30 位 id 没人愿意抄）
        items = r.get("list") or []
        if not hasattr(self, "_pg_last_shops"):
            self._pg_last_shops = {}
        umo0 = str(getattr(event, "unified_msg_origin", "") or "")
        self._pg_last_shops[umo0] = items[:10]
        items = r.get("list") or []
        if not items:
            yield event.plain_result("附近没查到店铺（可以试试 /胖乖店铺 莲花街）")
            return
        built = pg_card.build_shops(items[:10], campus=used)
        png = pg_card.render(*built, mode=self._card_style())
        if png:
            path = _data_dir() / ("pg-shops-%d.png" % int(time.time() * 1000))
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(png)
                yield event.image_result(str(path))
                return
            except Exception as e:  # noqa: BLE001
                logger.warning("[haut_campus] 店铺卡片落盘失败：%s" % e)
        lines = ["胖乖附近店铺（%d 家）：" % len(items)]
        for it in items[:10]:
            sid = it.get("shopId") or it.get("id") or ""
            name = it.get("shopName") or it.get("name") or "（未命名）"
            dist = it.get("distance") or it.get("distanceM")
            lines.append("· %s（编号 %s）%s" % (name, sid, (" · %s m" % dist) if dist else ""))
        lines.append("看设备：/胖乖设备 <编号>")
        yield event.plain_result("\n".join(lines))

    @filter.command("胖乖设备")
    async def pg_points(self, event: AstrMessageEvent, arg: GreedyStr = ""):
        parts0 = _argv(event, "胖乖设备") or str(arg or "").split()
        raw = parts0[0] if parts0 else ""
        umo0 = str(getattr(event, "unified_msg_origin", "") or "")
        shops_last = (getattr(self, "_pg_last_shops", {}) or {}).get(umo0) or []
        shop_name, sid = "", raw
        # 支持「序号」：先用 /胖乖店铺 看列表，再 /胖乖设备 1
        if raw.isdigit() and len(raw) <= 2 and shops_last and 1 <= int(raw) <= len(shops_last):
            item = shops_last[int(raw) - 1]
            sid = str(item.get("shopId") or item.get("id") or "")
            shop_name = str(item.get("shopName") or item.get("name") or "")
        if not sid:
            yield event.plain_result(
                "用法：/胖乖设备 <序号|店铺编号>\n"
                "先 /胖乖店铺 看列表，然后 /胖乖设备 1（就是列表里第 1 家）")
            return
        if raw.isdigit() and len(raw) <= 2 and not shop_name:
            yield event.plain_result(
                "这个序号没有对应的店铺 —— 先 /胖乖店铺 拉一份列表，再 /胖乖设备 %s。" % raw)
            return
        r = await self._pg().machines(sid)
        if not r.get("ok"):
            yield event.plain_result("查设备失败（%s）：%s" % (r.get("code"), r.get("msg") or "未知原因"))
            return
        groups = r.get("groups") or {}
        total = int(r.get("count") or 0) or sum(len(v or ()) for v in groups.values())
        if not total:
            yield event.plain_result("这家店没查到设备（%s）。\n"
                                     "（洗衣机在 00 组、烘干机 02、吹风机 03；这家店可能只有别的机型）"
                                     % (shop_name or sid))
            return
        png = pg_card.render(*pg_card.build_points({"id": sid, "name": shop_name or ("店铺 " + sid)},
                                                   groups, count=total,
                                                   free=int(r.get("free") or 0)),
                             mode=self._card_style())
        if png:
            path = _data_dir() / ("pg-points-%d.png" % int(time.time() * 1000))
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(png)
                yield event.image_result(str(path))
                return
            except Exception as e:  # noqa: BLE001
                logger.warning("[haut_campus] 设备卡片落盘失败：%s" % e)
        lines = ["店铺 %s 设备（%d 台，空闲 %d 台）："
                 % (shop_name or sid, total, int(r.get("free") or 0))]
        for tname, items0 in groups.items():
            lines.append("【%s】" % tname)
            for it in (items0 or ())[:12]:
                lines.append("· %s %s" % (it.get("name") or "设备", it.get("state") or ""))
        yield event.plain_result("\n".join(lines))

    @filter.command("胖乖诊断")
    async def pg_diag(self, event: AstrMessageEvent):
        c = self._pg()
        r = getattr(c, "_last", None) or {}
        if not r:
            yield event.plain_result("还没有发过码。先 /胖乖验证码 手机号")
            return
        h = await c.relay_health()
        yield event.plain_result(
            "转发：%s\n健康检查：%s\n最近一次：code=%s  msg=%s"
            % (c.relay_base() or "未配置（直连）",
               ("通了 " + (h.get("msg") or "")) if h.get("ok") else ("没通 —— " + (h.get("msg") or "?")),
               r.get("code"), (r.get("msg") or "")[:200]))

    @filter.command("胖乖版本")
    async def pg_version(self, event: AstrMessageEvent):
        try:
            from .pangguai import APP_VERSION as _V
        except Exception:
            from pangguai import APP_VERSION as _V
        yield event.plain_result("胖乖协议版本：%s（插件内置客户端）" % _V)

    @filter.command("HAUT")
    async def haut_menu(self, event: AstrMessageEvent, arg: str = ""):
        """河工大相关指令总表（跨插件的）。

        不带参数 = **分组索引**（每组几条 + 怎么看）；`/HAUT 教务` = 只看这组；
        `/HAUT 全部` = 全部画一张（会很长）。
        """
        topic = (arg or "").strip()

        # ── 对账：手工表 vs 实际扫到的命令 ──
        if topic.startswith("插件"):
            kw = topic[2:].strip().lower()
            data = _scan_plugin_commands()
            if not data:
                yield event.plain_result("没读到插件目录（%s）。" % PLUGINS_ROOT)
                return
            lines = ["全部插件指令（共 %d 个插件）" % len(data), ""]
            for name, cmds in data.items():
                hit = [c for c in cmds if (not kw) or (kw in c.lower()) or (kw in name.lower())]
                if not hit:
                    continue
                lines.append("【%s】%d 条" % (name, len(hit)))
                lines.append("  " + " · ".join(hit[:30]) + (" …" if len(hit) > 30 else ""))
            if len(lines) == 2:
                yield event.plain_result("没有匹配「%s」的插件或指令。" % kw)
                return
            lines.append("")
            lines.append("搜单个：/HAUT 插件 <关键词>；本插件目录：%s" % PLUGINS_ROOT)
            yield event.plain_result("\n".join(lines))
            return

        if topic in ("检查", "check", "对账"):
            yield event.plain_result(_audit_commands())
            return

        if not topic:
            hc = _card_renderer()
            if hc is not None:
                rows = []
                for name, items in HAUT_COMMANDS:
                    rows.append(("h", name))
                    rows.append(("sub2", "%d 条命令" % len(items)))
                rows.append(("sub", "看某组：/HAUT 校园 · 课表 · 教务 · 平台 · 狐友 · 工具 · AI · 管理"))
                rows.append(("sub", "全部插件指令：/HAUT 插件（可加关键词，如 /HAUT 插件 狐友）"))
                rows.append(("sub", "全部画一张：/HAUT 全部（会很长）"))
                rows.append(("sub", "对账：/HAUT 检查（看表有没有漏命令）"))
                try:
                    img = hc.render_card("", "河工大指令 · 分组", rows, b"", True, False)
                except Exception:
                    img = None
                if img is not None:
                    yield event.image_result(str(img))
                    return
            lines = ["**河南工业大学 · 指令分组**"]
            for name, items in HAUT_COMMANDS:
                lines.append("· %s（%d 条）" % (name, len(items)))
            lines.append("")
            lines.append("看某组：`/HAUT 校园|课表|教务|平台|狐友|工具|AI|管理`　全部：`/HAUT 全部`")
            lines.append("所有插件指令：`/HAUT 插件 [关键词]`")
            yield event.plain_result("\n".join(lines))
            return
        if topic in ("全部", "all"):
            topic = ""
        lines = ["**河南工业大学 · 全部指令**"]
        shown = 0
        for name, items in HAUT_COMMANDS:
            if topic and topic not in name:
                continue
            lines.append("")
            lines.append("**▍%s**" % name)
            for c, d in items:
                # 一条命令一行：命令在上、说明在下（窄屏也不会错位）
                lines.append("· `%s`" % c)
                lines.append("   %s" % d)
                shown += 1
        if not shown:
            lines.append("没有匹配「%s」的分组。分组：%s" % (topic, "、".join(n for n, _ in HAUT_COMMANDS)))
            yield event.plain_result("\n".join(lines))
            return
        hc = _card_renderer()
        if hc is not None:
            try:
                img = hc.render_sections(
                    "河南工业大学 · 指令%s" % ("（%s）" % topic if topic else ""),
                    [(n, items2) for n, items2 in HAUT_COMMANDS if not topic or topic in n],
                    footer="不含代抢课/代考/代签/模拟跑步；AI 是学校部署，内容会被记录")
            except Exception as e:
                img = None
                logger.info("[haut_campus] 画指令图失败：%s" % type(e).__name__)
            if img is not None:
                yield event.image_result(str(img))
                return
        lines.append("")
        lines.append("—")
        lines.append("各插件 README：`data/plugins/<插件名>/README.md`")
        lines.append("不含代抢课 / 代考 / 代签 / 模拟跑步；AI 是学校部署，内容会被记录。")
        yield event.plain_result("\n".join(lines))

    @filter.command("河工大")
    async def home(self, event: AstrMessageEvent):
        yield event.plain_result(
            "河南工业大学（HAUT）常用入口：\n"
            + "\n".join("· %s：%s" % (k, v) for k, v in self.links.items())
            + "\n\n可以问：校区 / 图书馆 / 新闻 / 教务通知 / 天气 / 洗衣房"
        )

    @filter.command("校区")
    async def campus(self, event: AstrMessageEvent):
        yield event.plain_result(
            self.config.get("campus_help")
            or (
                "莲花街校区（主校区）：郑州市高新区莲花街 100 号\n"
                "嵩山路校区（东区）：郑州市中原区嵩山路 140 号\n"
                "中原路校区：郑州市中原区中原西路 195 号\n"
                "以学校官网与录取通知为准；班车、门禁时间问辅导员最靠谱。"
            )
        )

    @filter.command("图书馆")
    async def library(self, event: AstrMessageEvent):
        yield event.plain_result("图书馆站点：%s\n\n%s" % (self.links.get("图书馆"), LIBRARY_FACTS))

    @filter.command("新闻")
    async def news(self, event: AstrMessageEvent):
        url = self.config.get("news_url") or self.links.get("学校官网") or DEFAULT_LINKS["学校官网"]
        yield event.plain_result(await self._list("校园新闻", url))

    @filter.command("教务通知")
    async def notice(self, event: AstrMessageEvent):
        url = self.config.get("notice_url") or self.links.get("教务处") or DEFAULT_LINKS["教务处"]
        yield event.plain_result(await self._list("教务处通知", url))

    @filter.command("天气")
    async def weather(self, event: AstrMessageEvent):
        try:
            data = await self._weather_data(LAT, LON)
        except WeatherError as e:
            logger.warning("[haut_campus] 天气失败（%s）：%s" % (e.kind, e.detail))
            if e.kind == "parse":
                yield event.plain_result("天气数据拿到了但读不懂（%s），接口可能改字段了。" % e.detail)
            else:
                yield event.plain_result("天气接口暂时不通（%s）。可以自己搜「郑州天气」。" % e.why())
            return

        try:
            cur = data["current"]
            daily = data["daily"]
            desc = WMO.get(int(cur.get("weather_code", -1)), "未知天气")
            lines = [
                "【郑州 · 莲花街校区附近】%s" % desc,
                "现在 %.1f°C，湿度 %d%%，风速 %.1f km/h" % (
                    cur["temperature_2m"], cur["relative_humidity_2m"], cur["wind_speed_10m"]),
            ]
            if cur.get("precipitation"):
                lines.append("当前降水 %.1f mm" % cur["precipitation"])
            for i in range(len(daily.get("time", [])[:2])):
                tag = "今天" if i == 0 else "明天"
                lines.append("%s %.0f~%.0f°C，降水概率 %s%%" % (
                    tag, daily["temperature_2m_min"][i], daily["temperature_2m_max"][i],
                    daily["precipitation_probability_max"][i]))
            lines.append("")
            lines.append("数据：open-meteo 公开接口（无需账号）；坐标取校区附近，温差以实地为准")
            yield event.plain_result("\n".join(lines))
        except Exception as e:
            logger.warning("[haut_campus] 天气解析失败：%s" % e)
            yield event.plain_result("天气数据拿到了但读不懂（%s），接口可能改字段了。" % e)

    @filter.command("推送")
    async def daily_push(self, event: AstrMessageEvent, arg: str = ""):
        """每日推送（天气 + 校园新闻）的开关与设置。

        `/推送`            看状态
        `/推送 开|关`
        `/推送 时间 07:30`
        `/推送 这里`        把当前会话加成推送目标
        `/推送 移除`        把当前会话从目标里去掉
        `/推送 测试`        立刻推一次
        `/推送 记录`        今天推了哪几条（排查重复推送）
        """
        raw = (arg or "").strip()
        words = raw.split()
        sub = words[0] if words else ""

        umo = ""
        try:
            umo = str(getattr(event, "unified_msg_origin", "") or "")
        except Exception:
            umo = ""

        # ── 今天的推送记录（排查「同一天推了好几份」）──
        if sub in ("记录", "log", "history"):
            rows = self._push_history()
            if not rows:
                yield event.plain_result("今天还没有推送记录（`/推送 测试` 会立刻推一次并留记录）。")
                return
            lines = ["今天推了 %d 条（最新的在上面）：" % len(rows)]
            for r in rows:
                lines.append("· %s %s → %s %s（pid %s）"
                             % (str(r.get("at") or "")[11:], r.get("kind") or "?",
                                str(r.get("umo") or "?")[-12:],
                                "成功" if r.get("ok") else "失败", r.get("pid")))
            lines.append("")
            lines.append("（`kind` 有两种：天气 / 新闻；同一个群同一天各只有一条，出现重复说明占了位还被推 —— 把这行发我）")
            yield event.plain_result("\n".join(lines))
            return

        # ── 看状态 ──
        if not sub:
            targets = self._sync_targets()
            hh, mm = self._push_at
            state = "开着" if self._push_enabled else "**关着**"
            lines = [
                "**每日播报**（天气 + 新闻）：%s" % state,
                "时间：每天 %02d:%02d" % (hh, mm),
                "内容：两个校区天气 + 穿衣建议 + 校园新闻标题",
                "",
                "**B站推送**（河南工业大学 UID %s）：%s"
                % (self.BILI_UID, "开着" if self._bili_enabled else "**关着**"),
                "频率：每 %d 分钟查一次，有新视频/动态就推" % (self.BILI_INTERVAL // 60),
                "",
                "目标：%d 个" % len(targets),
            ]
            for u in targets[:8]:
                lines.append("  · %s" % u)
            if not targets:
                lines.append("  （一个都没有 —— 发 `/推送 这里` 把当前会话加进去）")
            lines.append("")
            lines.append("`/推送 开`　`/推送 关`　`/推送 时间 07:30`")
            lines.append("`/推送 B站 开`　`/推送 B站 关`　`/推送 B站 测试`")
            lines.append("`/推送 这里`　`/推送 移除`　`/推送 测试`")
            yield event.plain_result("\n".join(lines))
            return

        # ── 开 / 关 ──
        if sub in ("开", "开启", "on"):
            self._push_enabled = True
            if self._push_task is None or (hasattr(self._push_task, "done") and self._push_task.done()):
                try:
                    import asyncio as _a
                    self._push_task = _a.get_event_loop().create_task(self._daily_loop())
                except Exception as e:
                    yield event.plain_result("开关开了，但定时任务没起来：%s" % e)
                    return
            hh, mm = self._push_at
            yield event.plain_result("开了。每天 %02d:%02d 推一次。" % (hh, mm))
            return

        if sub in ("关", "关闭", "off"):
            self._push_enabled = False
            # 真停循环：只改标志的话任务还在跑（重载/改时间还会再起一个）
            try:
                if self._push_task is not None:
                    self._push_task.cancel()
                    self._push_task = None
            except Exception:  # noqa: BLE001
                pass
            yield event.plain_result(
                "关了，不会再自动推。\n（想看现在的内容随时 `/推送 测试`）")
            return

        # ── 时间 ──
        if sub in ("时间", "time"):
            if len(words) < 2:
                hh, mm = self._push_at
                yield event.plain_result(
                    "现在每天 %02d:%02d 推。改法：`/推送 时间 07:30`" % (hh, mm))
                return
            h2, m2, ok = _parse_hhmm(words[1])
            if not ok:
                yield event.plain_result(
                    "「%s」读不懂。格式要 `HH:MM`，比如 `07:30`。" % words[1][:12])
                return
            self._push_at = (h2, m2)
            # 改了时间要让循环重新等到新时刻：直接重启任务最省事
            try:
                if self._push_task is not None:
                    self._push_task.cancel()
                import asyncio as _a
                self._push_task = _a.get_event_loop().create_task(self._daily_loop())
            except Exception:
                pass
            yield event.plain_result("改好了：每天 %02d:%02d 推。" % (h2, m2))
            return

        # ── 加 / 去当前会话 ──
        if sub in ("这里", "加", "添加"):
            if not umo:
                yield event.plain_result(
                    "拿不到这个会话的标识，加不进去。\n"
                    "换个方式：把 `aiocqhttp:GroupMessage:<群号>` 填进配置的 `daily_push_targets`。")
                return
            arr = self._remembered_targets()
            if umo in arr:
                yield event.plain_result("这个会话已经在推送目标里了。")
                return
            arr.append(umo)
            if not self._save_remembered(arr):
                yield event.plain_result("写 push_targets.json 失败了。")
                return
            self._sync_targets()
            yield event.plain_result(
                "加上了，以后每天推到这个会话。\n现在有 %d 个目标。"
                "\n（`/推送 列表` 看全部，`/推送 移除` 撤掉这个）" % len(self._sync_targets()))
            return

        if sub in ("移除", "删", "删除"):
            arr = self._remembered_targets()
            if umo not in arr:
                yield event.plain_result("这个会话不在推送目标里。")
                return
            arr = [x for x in arr if x != umo]
            self._save_remembered(arr)
            self._sync_targets()
            yield event.plain_result("移除了，以后不往这个会话推。")
            return

        # ── B 站 ──
        if sub in ("B站", "b站", "BILI", "bili"):
            w2 = words[1] if len(words) > 1 else ""
            if w2 in ("开", "开启", "on"):
                self._bili_enabled = True
                yield event.plain_result(
                    "B站推送开了。每 %d 分钟查一次河南工业大学（UID %s）的更新。"
                    % (self.BILI_INTERVAL // 60, self.BILI_UID))
                return
            if w2 in ("关", "关闭", "off"):
                self._bili_enabled = False
                yield event.plain_result("B站推送关了。")
                return
            if w2 in ("登录", "扫码", "login"):
                # **owner only** —— 登录态全插件共用，普通用户改会影响所有人
                uid2 = ""
                try:
                    uid2 = str(event.get_sender_id())
                except Exception:
                    pass
                if not self._is_owner(uid2):
                    yield event.plain_result(
                        "B 站登录只有 owner 能做 ——\n"
                        "登录态是全插件共用的（所有群都用同一个 cookie），\n"
                        "普通用户改会影响所有人。")
                    return

                url, key = await self._bili_qr_start()
                if not url or not key:
                    yield event.plain_result("拿不到二维码，B 站接口没响应。")
                    return

                # 二维码图用在线服务生成（服务器没装 qrcode 库）
                import urllib.parse as _up
                img = ("https://api.qrserver.com/v1/create-qr-code/?size=320x320&data="
                       + _up.quote(url, safe=""))
                yield event.image_result(img)
                yield event.plain_result(
                    "用 **B 站手机 App** 扫码，扫完点「确认登录」。\n"
                    "（二维码 3 分钟内有效）")

                # **在这里等** —— 命令返回了就没人在接扫码结果
                import asyncio as _a3
                deadline = 180
                waited = 0
                while waited < deadline:
                    await _a3.sleep(3)
                    waited += 3
                    state, ck = await self._bili_qr_poll(key)
                    if state == "ok":
                        if self._bili_save_cookie(ck):
                            yield event.plain_result(
                                "登录成功，cookie 已保存。\n\n"
                                "接下来 `/推送 B站 测试` 看看能不能拉到内容。")
                        else:
                            yield event.plain_result("登录成功但 cookie 没存进去（写文件失败）。")
                        return
                    if state == "expired":
                        yield event.plain_result("二维码过期了，重新发 `/推送 B站 登录`。")
                        return
                    # wait / scanned / err 都继续等
                yield event.plain_result(
                    "等了三分钟还没扫。重新发 `/推送 B站 登录` 换个二维码。")
                return

            if w2 in ("账密", "密码"):
                uid3 = ""
                try:
                    uid3 = str(event.get_sender_id())
                except Exception:
                    pass
                if not self._is_owner(uid3):
                    yield event.plain_result("B 站账密登录只有 owner 能做。")
                    return
                # 只在私聊收密码
                try:
                    priv = event.is_private_chat()
                except Exception:
                    priv = True
                if not priv:
                    yield event.plain_result(
                        "密码只在**私聊**里发。\n"
                        "群里发一次就等于公开一次。")
                    return
                rest = words[2:] if len(words) > 2 else []
                if len(rest) < 2:
                    yield event.plain_result(
                        "用法：`/推送 B站 账密 手机号 密码`（私聊）\n\n"
                        "或者用 `/推送 B站 登录` 扫码 —— 不用发密码。")
                    return
                phone2, pwd2 = rest[0], rest[1]
                # 立刻把密码从内存里抹掉（发完就用不上了）
                try:
                    words[2] = "***"
                    words[3] = "***"
                except Exception:
                    pass
                ok2, msg2, ck2 = await self._bili_login_by_password(phone2, pwd2)
                pwd2 = None
                if ok2:
                    self._bili_save_cookie(ck2)
                    yield event.plain_result(
                        "登录成功，cookie 已保存。\n\n"
                        "`/推送 B站 测试` 看看效果。")
                else:
                    yield event.plain_result("登录没成功：%s" % msg2)
                return

            if w2 in ("状态", "status"):
                has = bool(self._bili_cookie())
                yield event.plain_result(
                    "B站登录态：%s\n\n"
                    "`/推送 B站 登录` 扫码　`/推送 B站 账密 手机号 密码`"
                    % ("**已登录**" if has else "未登录（会限流）"))
                return

            if w2 in ("测试", "test"):
                yield event.plain_result("查一下 B 站…")
                items, err = await self._bili_fetch()
                if err and not items:
                    yield event.plain_result(
                        "这轮没查到：%s\n\n"
                        "**`-799` 是 B 站限流**，一般是查得太频繁。等十几分钟会恢复 —— "
                        "不用改任何设置。" % err)
                    return
                if not items:
                    yield event.plain_result("接口通了，但这轮没返回内容。")
                    return
                lines = ["B站最新 %d 条：" % len(items[:5]), ""]
                for it in items[:5]:
                    lines.append("[%s] %s" % (it["kind"], it["title"][:50]))
                    lines.append("  " + it["url"])
                yield event.plain_result("\n".join(lines))
                return
            yield event.plain_result(
                "`/推送 B站 开`　`/推送 B站 关`　`/推送 B站 测试`\n"
                "`/推送 B站 登录`（扫码）　`/推送 B站 状态`")
            return

        # ── 测试 ──
        if sub in ("测试", "test"):
            yield event.plain_result("开始抓天气和新闻，稍等…")
            w_img, n_img = None, None
            w_text, n_text = "", ""
            try:
                w_img, w_text = await self._weather_report()
            except Exception as e:
                w_text = "天气出错了：%s: %s" % (type(e).__name__, e)
            try:
                n_img, n_text = await self._news_report()
            except Exception as e:
                n_text = "新闻出错了：%s: %s" % (type(e).__name__, e)

            # 两张分开发
            if w_img:
                yield event.image_result(str(w_img))
            else:
                yield event.plain_result(w_text)

            if n_img:
                yield event.image_result(str(n_img))
            else:
                yield event.plain_result(n_text)
            return

        yield event.plain_result(
            "认不出「%s」。能用的：\n"
            "`/推送`　`/推送 开`　`/推送 关`\n"
            "`/推送 时间 07:30`　`/推送 这里`　`/推送 移除`　`/推送 测试`" % sub[:10])

    @filter.command("洗衣房")
    async def laundry_note(self, event: AstrMessageEvent):
        yield event.plain_result(MACHINE_NOTE)

    # ────────────────────────── 闪动协议 / 下载器（2026-10-23 新增） ──────────────────────────

    def _raw_args(self, event, cmd: str) -> str:
        """取「命令名之后的全部参数」。

        为什么不用框架传进来的 `arg`：AstrBot 会先把消息按空格切成 token，
        再按参数名塞给处理函数（`core/star/filter/command.py:209`）——
        多词参数只拿到**第一个** token。于是 `/刷浏览 <链接> -n 10` 里 `arg` 只有链接，
        `-n 10` 直接丢了（2026-10-24 日志：三次调用全挂，裸 feedId 那次也一样）。

        取法：先在原始消息里定位命令名；找不到就退到「消息链里的纯文本段」再找一次。
        """
        text = (event.get_message_str() or "").strip()
        idx = text.find(cmd)
        if idx < 0:
            try:
                parts = []
                for seg in (event.get_messages() or []):
                    t = getattr(seg, "text", None)
                    if isinstance(t, str):
                        parts.append(t)
                joined = "".join(parts).strip()
                j = joined.find(cmd)
                if j >= 0:
                    return joined[j + len(cmd):].strip()
                if joined:
                    text = joined
            except Exception:  # noqa: BLE001
                pass
        if idx >= 0:
            return text[idx + len(cmd):].strip()
        return text.strip()

    def _proto_api(self) -> str:
        return str(self.config.get("proto_api") or "http://127.0.0.1:8789").rstrip("/")

    async def _proto(self, path: str, payload=None, timeout: int = 25):
        """请求 07-shandong-run 的网页服务（协议唯一实现那一份）。"""
        if aiohttp is None:
            raise RuntimeError("服务器缺 aiohttp（pip install aiohttp 后重启 AstrBot）")
        url = self._proto_api() + path
        async with aiohttp.ClientSession() as session:
            if payload is None:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                    return await r.json(content_type=None)
            async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                return await r.json(content_type=None)

    @filter.command("闪动")
    async def shandong_cmd(self, event: AstrMessageEvent, arg: str = ""):
        arg = self._raw_args(event, "闪动")
        """闪动协议查询：/闪动 码 1604 · /闪动 规则 3000 · /闪动 状态

        数据来自 07-shandong-run 的网页服务（签名与滑块只有那一份实现）。
        """
        parts = (arg or "").strip().split()
        sub = parts[0] if parts else ""
        tail = parts[1] if len(parts) > 1 else ""
        try:
            if not sub:
                yield event.plain_result(
                    "闪动协议工具：\n"
                    "· /闪动 码 1604   —— 查回包码是什么意思\n"
                    "· /闪动 规则 3000 —— 本学期规则 + 中间 70% 抽样（里程 m）\n"
                    "· /闪动 状态      —— 服务是否登录、当前有没有在跑"
                )
                return

            if sub in ("码", "code"):
                data = await self._proto("/api/proto/codes")
                hit = (data.get("codes") or {}).get(tail.replace(" ", ""))
                if hit:
                    todo = ("\n处置：" + hit["todo"]) if hit.get("todo") else ""
                    yield event.plain_result("code %s · %s %s%s" % (tail, hit.get("level", ""), hit.get("text", ""), todo))
                else:
                    yield event.plain_result(
                        "没有 code %s 的记录。常见：1516 请登录、1600 要滑块、1604 密码不对、"
                        "2030 当日配额、2070 有未完成跑步。" % (tail or "(空)")
                    )
                return

            if sub in ("规则", "rules"):
                dist = int(tail) if tail.isdigit() else 0
                data = await self._proto("/api/proto/rules", {"targetDistance": dist})
                rules = data.get("rules") or {}
                sample = data.get("sample") or {}

                def pace(v):
                    v = int(v or 0)
                    return "%d'%02d\"" % (v // 60, v % 60)

                lines = [
                    "L4 规则来源：%s" % ("服务端 schoolDemandRule" if data.get("source") == "remote" else "默认值（学期未开始或没拉到）"),
                    "里程 %s–%s m，配速 %s–%s，步频 %s–%s spm" % (
                        rules.get("minDistanceM"), rules.get("maxDistanceM"),
                        pace(rules.get("fastestPaceSecPerKm")), pace(rules.get("slowestPaceSecPerKm")),
                        rules.get("minCadenceSpm"), rules.get("maxCadenceSpm")),
                    "抽样（中间 70%%）：%s m / %s / %s spm / 步幅 %s m" % (
                        sample.get("distanceM"), pace(sample.get("paceSecPerKm")),
                        sample.get("cadenceSpm"), sample.get("strideM")),
                ]
                issues = ((data.get("check") or {}).get("issues") or [])
                if issues:
                    lines.append("注意：" + "；".join(issues))
                yield event.plain_result("\n".join(lines))
                return

            if sub in ("状态", "status"):
                data = await self._proto("/api/state")
                run = data.get("run") or {}
                lines = ["模式：%s　登录：%s　版本：%s" % (
                    data.get("mode", "?"), "已登录" if data.get("loggedIn") else "未登录", data.get("version", "?"))]
                lines.append("当前跑步：%s，已跑 %s m" % (run.get("status"), run.get("distance", 0))
                             if run.get("status") else "当前没有在跑的单")
                yield event.plain_result("\n".join(lines))
                return

            yield event.plain_result("不认识的子命令「%s」。发「/闪动」看清单。" % sub)
        except Exception as e:
            logger.warning("[haut_campus] 闪动指令失败：%s" % e)
            yield event.plain_result(
                "协议服务没连上（%s）：%s\n先确认 07-shandong-run 的 server.js 在跑。" % (self._proto_api(), e)
            )

    @filter.command("下载")
    async def download_file(self, event: AstrMessageEvent, arg: str = ""):
        arg = self._raw_args(event, "下载")
        """多线程下载：/下载 <URL> [文件名]　·　/下载 状态　·　/下载 取消 <id>

        走插件自带的 download_engine（照 PCL2 CE 分段策略：8 MiB 一段、慢段拆半、
        每段重试 2 次、先写 .part 再改名）。下完直接发到本群/私聊，默认 120 秒后撤回。
        """
        if not self.config.get("allow_download", True):
            yield event.plain_result("下载指令被关了（插件配置 allow_download=false）。")
            return

        parts = (arg or "").strip().split()
        if not parts:
            yield event.plain_result("用法：/下载 <URL> [文件名]\n· /下载 状态\n· /下载 取消 <任务id>")
            return

        sub = parts[0]
        if sub == "状态":
            tasks = download_engine.list_tasks(5)
            if not tasks:
                yield event.plain_result("还没有下载任务。发「/下载 <URL>」开始。")
                return
            lines = []
            for t in tasks:
                pct = ("%.2f%%" % t.percent) if t.total > 0 else download_engine.size_text(t.done)
                lines.append("· %s　%s　%s　%s/s　id=%s" % (
                    t.name, t.status, pct, download_engine.size_text(t.speed), t.id))
            yield event.plain_result("\n".join(lines))
            return

        if sub == "取消":
            tid = parts[1] if len(parts) > 1 else ""
            yield event.plain_result("已取消 %s（分段文件已清理）" % tid
                                     if download_engine.cancel(tid) else "取消失败：没有这个任务")
            return

        url = sub
        if not (url.startswith("http://") or url.startswith("https://")):
            yield event.plain_result("只支持 http/https 的地址。")
            return

        directory = str(self.config.get("download_dir") or "").strip()
        if not directory:
            directory = os.path.join(os.path.dirname(os.path.abspath(__file__)), "downloads")
        threads = int(self.config.get("download_threads") or 8)

        try:
            task = await download_engine.start(url, directory, " ".join(parts[1:]), threads)
        except Exception as e:
            logger.warning("[haut_campus] 下载启动失败：%s" % e)
            yield event.plain_result("下载没开始：%s" % e)
            return

        note = ""
        if self.config.get("download_send_file", True):
            seconds = int(self.config.get("download_recall_seconds", 120) or 0)
            max_mb = int(self.config.get("download_max_send_mb", 100) or 100)
            asyncio.create_task(self._deliver_when_done(task, event, seconds, max_mb))
            note = "\n下完会直接发到这里" + ("，%d 秒后自动撤回" % seconds if seconds > 0 else "")

        yield event.plain_result(
            "已开始：%s\n保存到 %s\n发「/下载 状态」看进度；id=%s%s" % (
                task.name, task.target, task.id, note)
        )

    @filter.command("解析帖子")
    async def huyou_parse(self, event: AstrMessageEvent, arg: str = ""):
        arg = self._raw_args(event, "解析帖子")
        """狐友帖子解析：/解析帖子 <分享链接 | 深链 | feedId>

        读的是匿名接口 `/v7/feeds/show`（不需要登录）：标题/正文、作者、浏览量、评论。
        卡片上不再显示点赞与转发（2026-10-24 按用户要求去掉）：点赞这个读接口本来也不给
        （v8/feeds/show、feeds/show、v7/feeds/detail、POST v6/feeds/show 全是 200002 或空 data），
        与其写「接口未提供」占一行，不如不显示。
        """

        fid = huyou.parse_feed_id(arg)
        if not fid:
            yield event.plain_result("用法：/解析帖子 <分享链接 | sohuhy:// 深链 | feedId>")
            return
        gid = str(self.config.get("huyou_gid") or huyou.DEFAULT_GID)
        try:
            info = await huyou.fetch_feed(fid, gid)
        except Exception as e:  # noqa: BLE001
            yield event.plain_result("解析失败（接口异常）：%s" % e)
            return
        if info is None:
            yield event.plain_result("这个 feedId 没解析出内容（接口回空 data）：%s" % fid)
            return

        out_dir = os.path.join(_data_dir(), "huyou")
        img = huyou_card.render_feed(info, out_dir)
        if img:
            try:
                from astrbot.api.message_components import Image as _Img
                from astrbot.api.event import MessageChain as _MC

                await self.context.send_message(event.unified_msg_origin, _MC([_Img.fromFileSystem(img)]))
                return
            except Exception as e:  # noqa: BLE001
                logger.info("[haut_campus] 解析卡发图失败（%s），退回文字" % e)

        pub = time.strftime("%Y-%m-%d %H:%M", time.localtime(info.publish_ts / 1000)) if info.publish_ts else "未知"
        yield event.plain_result(
            "【狐友帖子】%s\n作者：%s\n浏览：%s　评论：%s\n圈子：%s　发布：%s\n%s" % (
                info.title, info.author or "未知",
                info.views, info.comments,
                info.circle or "—", pub, "https://h5-ol.sns.sohu.com/hy-super-h5/share/feed/" + info.feed_id,
            )
        )

    @staticmethod
    def _brush_status_lines(t) -> list:
        """把一条刷浏览任务摊成几行文字（`/刷取状态` 用；纯计算，失败也编不出来）。"""
        st = {"running": "进行中", "done": "已完成", "stopped": "已停止",
              "failed": "失败"}.get(t.status, t.status)
        out = [
            "任务 %s　【%s】%s" % (getattr(t, "task_id", "") or "—", st,
                                 (t.title or t.feed_id)[:24]),
            "浏览 %d → %d　已刷 %d / 目标 +%d（%.1f%%）" % (
                t.start_views, t.current_views, t.done, t.target_views, t.percent),
            "%s %.1f%%" % (t.bar(14), t.percent),
            "模式 %s　速度 %s" % ("协议层" if t.mode == "proto" else "adb 深链", t.speed_text()),
            "已%s %d 次　已用 %s%s" % (
                "发请求" if t.mode == "proto" else "打开", t.sent or t.opens,
                huyou.human_duration(t.elapsed()),
                ("　剩余约 %s" % huyou.human_duration(max(1.0, t.eta_seconds()))) if t.status == "running" else ""),
        ]
        if t.mode == "proto" and max(1, getattr(t, "batch", 1)) > 1:
            out.append("批量：每个请求 %d 条 × %d 路并发，已上报 %d 条" % (
                max(1, t.batch), max(1, t.workers), getattr(t, "pushed", 0)))
        # 实测吞吐（有数据才说，不拿计划速度冒充实际速度）；单位统一成「浏览/秒」
        el = t.elapsed()
        if t.done > 0 and el >= 5:
            plan_rate = (1.0 if t.mode == "proto" else huyou.VIEWS_PER_OPEN) / max(0.2, t.gap or 1.0)
            out.append("实测 %.2f 浏览/秒（计划 %.2f）" % (t.done / el, plan_rate))
        if t.status == "running":
            base = t.last_update or t.started_at
            age = max(0, time.time() - base)
            if t.stalled():
                out.append("⚠ 已经 %s没有新进展，可能被限流了：停掉换「标准」速度重开一条更稳。"
                           % huyou.human_duration(age))
            else:
                out.append("最近一次进展：%s前" % huyou.human_duration(age))
        if t.note:
            out.append("备注：%s" % t.note)
        if t.error:
            out.append("错误：%s" % t.error)
        out.append("feedId %s" % t.feed_id)
        return out

    @filter.command("刷取状态")
    async def huyou_status(self, event: AstrMessageEvent, arg: str = ""):
        arg = self._raw_args(event, "刷取状态")
        """查刷浏览进度：/刷取状态        —— 最近 8 个任务（出图卡）

        　　　　　　　　　/刷取状态 <链接|feedId> —— 只看这一条（出详细图卡）
        2026-10-24 起：
          · 跑的时候不再每 10 次往对话里推一条进度，要看就发这条；
          · **输出是图卡**（`huyou_card.render_status`），每块都写清「#id + 帖子标题 + feedId」，
            一眼能对上是哪条任务；PIL 或发图失败时才退回文字（不假装画得出来）。
        """
        if not self.config.get("huyou_allow", True):
            yield event.plain_result("刷浏览功能被关了（插件配置 huyou_allow=false）。")
            return

        gid = str(self.config.get("huyou_gid") or huyou.DEFAULT_GID)
        ref = (arg or "").strip()
        if ref:
            t = huyou.find_task(ref)
            if not t:
                yield event.plain_result(
                    "没找到「%s」这条任务。发「/刷取状态」看全部，或用 #id / feedId / 分享链接再试。" % ref[:30])
                return
            tasks = [t]
        else:
            tasks = huyou.list_tasks(8)

        # 进行中的顺手刷新一次真实曝光（拉不到就沿用上次的值，不编）
        for t in tasks:
            if t.status == "running":
                try:
                    cur = await huyou.fetch_exposure(t.feed_id, gid)
                    if cur >= 0:
                        t.current_views = cur
                except Exception:
                    pass

        out_dir = os.path.join(_data_dir(), "huyou")
        img = huyou_card.render_status(tasks, out_dir, detail=bool(ref),
                                       title="刷取状态")
        if await self._send_card(event.unified_msg_origin, img):
            return

        if not tasks:
            yield event.plain_result("还没有任务。用「/刷浏览 <链接> -n 100」开一个。")
            return
        lines = ["刷取状态（%d 个任务）" % len(tasks) if not ref else "刷取状态"]
        for t in tasks:
            if len(tasks) > 1:
                lines.append("")
            lines.extend(self._brush_status_lines(t))
        yield event.plain_result("\n".join(lines))

    @filter.command("刷取任务")
    async def huyou_tasks(self, event: AstrMessageEvent, arg: str = ""):
        arg = self._raw_args(event, "刷取任务")
        """刷浏览任务的图卡（老命令，保留）。和 `/刷取状态` 同一张卡的紧凑版。"""
        tasks = huyou.list_tasks(8)
        gid = str(self.config.get("huyou_gid") or huyou.DEFAULT_GID)
        # 进行中的先刷新一次当前浏览（失败就沿用上次的值，不编）
        for t in tasks:
            if t.status == "running":
                try:
                    cur = await huyou.fetch_exposure(t.feed_id, gid)
                    if cur >= 0:
                        t.current_views = cur
                except Exception:
                    pass

        out_dir = os.path.join(_data_dir(), "huyou")
        img = huyou_card.render_tasks(tasks, out_dir)
        if await self._send_card(event.unified_msg_origin, img):
            return

        if not tasks:
            yield event.plain_result("还没有任务。用 /刷浏览 <链接> -n 100 开一个。")
            return
        lines = ["刷取任务（%d 个）" % len(tasks)]
        for t in tasks:
            lines.append("· %s　%s　%d/%d（%.1f%%）　%s　剩余 %s" % (
                getattr(t, "task_id", "") or "—", (t.title or t.feed_id)[:16],
                t.done, t.target_views, t.percent,
                {"running": "进行中", "done": "已完成", "stopped": "已停止", "failed": "失败"}.get(t.status, t.status),
                huyou.human_duration(t.eta_seconds()) if t.status == "running" else "—"))
        yield event.plain_result("\n".join(lines))

    @filter.command("取消刷浏览")
    async def huyou_cancel(self, event: AstrMessageEvent, arg: str = ""):
        arg = self._raw_args(event, "取消刷浏览")
        """停掉刷浏览任务：/取消刷浏览        —— 列出在跑的（带 #id）

        　　　　　　　　/取消刷浏览 <#id|链接|feedId> —— 停这一条
        　　　　　　　　/取消刷浏览 全部     —— 全停
        后台是真 asyncio task，这里会 cancel() 掉，不是只把状态改字：
        已经发出去的请求收不回来（照样计数），后面的不会再发。
        """
        if not self.config.get("huyou_allow", True):
            yield event.plain_result("刷浏览功能被关了（插件配置 huyou_allow=false）。")
            return
        if self.config.get("huyou_owner_only", True) and not self._is_owner(str(event.get_sender_id())):
            yield event.plain_result("刷浏览只给 owner 用（huyou_owner_only=true），取消也一样。")
            return

        ref = (arg or "").strip()
        if not ref:
            running = huyou.running_tasks()
            if not running:
                yield event.plain_result("现在没有在跑的刷浏览任务。发「/刷取状态」可以看历史任务。")
                return
            lines = ["在跑的任务（发「/取消刷浏览 #id」停某条，「/取消刷浏览 全部」全停）："]
            for t in sorted(running, key=lambda x: x.started_at):
                lines.append("· %s　%s　%d / %d（%.1f%%）　feedId %s" % (
                    t.task_id or "—", (t.title or t.feed_id)[:20],
                    t.done, t.target_views, t.percent, t.feed_id))
            yield event.plain_result("\n".join(lines))
            return

        if ref in ("全部", "all", "ALL", "*"):
            targets = huyou.running_tasks()
        else:
            t = huyou.find_task(ref)
            if not t:
                yield event.plain_result(
                    "没找到「%s」这条任务。发「/取消刷浏览」看现在在跑哪些。" % ref[:30])
                return
            if t.status != "running":
                st = {"done": "已完成", "stopped": "已停止", "failed": "失败",
                      "cancelled": "已取消"}.get(t.status, t.status)
                yield event.plain_result("任务 %s 已经不是进行中了（%s），不用取消。" % (
                    t.task_id or "—", st))
                return
            targets = [t]

        if not targets:
            yield event.plain_result("现在没有在跑的刷浏览任务。")
            return

        by_id = {t.feed_id: t for t in targets}
        for fid, t in by_id.items():
            job = self._huyou_jobs.pop(fid, None)
            if job is not None:
                try:
                    job.cancel()
                except Exception as e:  # noqa: BLE001
                    logger.info("[haut_campus] cancel 失败（%s）：%s" % (fid, e))
            t.status = "cancelled"
            t.finished_at = time.time()
            t.note = (t.note + "；" if t.note else "") + "被 /取消刷浏览 停掉（已发出去的仍会算）"

        ids = "、".join((t.task_id or "—") for t in targets)
        text = "已停 %d 条：%s" % (len(targets), ids)
        out_dir = os.path.join(_data_dir(), "huyou")
        card = huyou_card.render_status(targets, out_dir, detail=True, title="已取消")
        if await self._send_card(event.unified_msg_origin, card, text):
            return
        yield event.plain_result(text + "\n（已发出去的请求收不回来，后面的不会再发）")

    @filter.command("刷浏览")
    async def brush_views(self, event: AstrMessageEvent, arg: str = ""):
        arg = self._raw_args(event, "刷浏览")
        """狐友刷浏览：/刷浏览 <帖子链接> -n <次数>   或   /刷浏览 <帖子链接> -t <目标浏览量>

        原理（文档实测）：让 App 打开深链 `sohuhy://w.sohu.com/feedDetail?feedId=…` 才计数，
        每次打开后必须 force-stop，否则复用会话不计数；一次打开约 +1.9 浏览、耗时约 7 秒。

        需要：服务器上的 adb 能连到一台**已登录狐友**的设备（模拟器/真机）。
        默认只给 owner 用（它会真的在你设备上反复开关 App）。
        """
        if not self.config.get("huyou_allow", True):
            yield event.plain_result("刷浏览功能被关了（插件配置 huyou_allow=false）。")
            return
        if self.config.get("huyou_owner_only", True) and not self._is_owner(str(event.get_sender_id())):
            yield event.plain_result("这条是 owner 的：它会真的在你设备上反复开关 App。")
            return

        parts = (arg or "").strip().split()
        if not parts:
            yield event.plain_result(
                "用法：\n"
                "/刷浏览 <帖子链接> -n 100            刷 100 次（默认标准，1 秒 1 次）\n"
                "/刷浏览 <帖子链接> -t 10000 批量     刷到 10000 浏览，用批量档\n"
                "链接可以是分享链接（…/share/feed/<id>）、sohuhy:// 深链，或直接给 feedId。\n"
                "速度档（写在最后，不写就是标准）：\n"
                "  标准 = 1 秒 1 条（最保守）\n"
                "  高速 = 0.86 秒/条\n"
                "  极速 = 0.72 秒/条（2 路并发）\n"
                "  批量 = 每请求 20 条 × 5 路（实测约 300 次/秒）\n"
                "  极限 = 每请求 100 条 × 10 路（实测 2000 条 0.2 秒记上）\n"
                "  0.3 秒、12 次/秒、20 路并发都实测 1:1 记上，快的关键是「一次请求塞多条」\n"
                "  （feedIdList 用数组，重复同一个 id）；逗号串形态实测 +0，别用。\n"
                "管理：/刷取状态 [#id|链接] 看图卡，/取消刷浏览 [#id|全部] 停掉任务。"
            )
            return

        # 参数解析用正则，不再依赖 token 顺序。
        # 2026-10-24 现场：链接里带 ?subChannelId=…&sf_hy_new=… 这种长 query，
        # 按空格切 token 再找 "-n" 会漏（日志里就是回了「要带 -n <次数>」）。
        m_flag = re.search(r"-(n|t)\s*(\d+)", arg or "")
        mode = ("-" + m_flag.group(1)) if m_flag else ""
        value = int(m_flag.group(2)) if m_flag else 0
        # 速度档（可选，独立词）：标准/高速/极速/批量/极限；不写就用配置的默认
        _default_speed = str(self.config.get("huyou_speed") or "标准").strip()
        speed_key, speed_given, rest = huyou_proto.parse_speed(arg or "", _default_speed)
        gap = huyou_proto.SPEEDS.get(speed_key, 1.0)
        batch = huyou_proto.BATCH.get(speed_key, 1)
        workers = huyou_proto.WORKERS.get(speed_key, 1)

        link = re.sub(r"-(n|t)\s*\d+", " ", rest or "").strip()
        link = link.split()[0] if link.split() else ""

        feed_id = huyou.parse_feed_id(link)
        if not feed_id:
            yield event.plain_result("从「%s」里没认出发帖 id。直接发 feedId（一串数字）也行。" % link[:40])
            return
        if mode not in ("-n", "-t") or value <= 0:
            # 把实际取到的参数带出来：下次出问题不用再猜框架传了什么
            echo = (arg or "").strip()
            if len(echo) > 90:
                echo = echo[:90] + "…"
            yield event.plain_result(
                "要带 -n <次数> 或 -t <目标浏览量>，例如：/刷浏览 %s -n 100\n"
                "（我收到的参数：%s）" % (feed_id, echo if echo else "（空）"))
            return

        adb = str(self.config.get("huyou_adb") or "adb")
        device = str(self.config.get("huyou_device") or "127.0.0.1:16384")
        gid = str(self.config.get("huyou_gid") or huyou.DEFAULT_GID)
        wait_sec = int(self.config.get("huyou_wait_sec") or huyou.ADB_WAITS.get("标准", 6))
        if speed_given:
            # 显式写了速度档：adb 模式也照它走（极速 2s / 高速 4s / 标准 6s 的每次打开后等待）
            wait_sec = huyou.ADB_WAITS.get(speed_key, wait_sec)
        max_opens = int(self.config.get("huyou_max_opens") or 400)

        # 选模式：proto = 纯 HTTP 埋点（2026-10-24 实测 1 次 = +1 浏览，不需要设备）
        #         adb   = 深链反复打开（需要一台登录狐友的设备）
        mode_cfg = str(self.config.get("huyou_mode") or "auto").lower()
        proto_rate = float(self.config.get("huyou_proto_rate") or 0.9)
        proto_unique = bool(self.config.get("huyou_proto_unique_session", False))

        adb_ok, adb_note = await huyou.adb_available(adb)
        use_proto = (mode_cfg == "proto") or (mode_cfg == "auto" and not adb_ok)

        if not use_proto:
            if not adb_ok:
                yield event.plain_result(
                    "adb 模式要先有 adb，但这台机器上没有：%s\n"
                    "两条路：\n"
                    "① 装：Debian/Ubuntu 里 apt-get update && apt-get install -y android-tools-adb；\n"
                    "② 容器里装不了就把模拟器/真机的 adb 端口映射进来，"
                    "配 huyou_adb_remote（例：host.docker.internal:16384），huyou_device 写同一串。\n"
                    "或者把 huyou_mode 设成 proto，改走纯 HTTP 模式（不需要设备）。\n"
                    "（现在 huyou_adb=%s；%s）" % (adb_note, adb, adb_note))
                return

            remote = str(self.config.get("huyou_adb_remote") or "").strip()
            if remote:
                ok, note = await huyou.adb_connect(adb, remote)
                if not ok:
                    yield event.plain_result("adb connect %s 没成功：%s" % (remote, note))
                    return

            if not await huyou.device_ready(adb, device):
                yield event.plain_result(
                    "adb 上找不到设备 %s。先确认模拟器/真机连着（%s devices）。" % (device, adb))
                return

        cur = await huyou.fetch_exposure(feed_id, gid)
        if cur < 0:
            yield event.plain_result("读当前曝光失败（接口没回 exposureCount）。稍后再试，或先用 /刷浏览 %s -n 10 小口试。" % feed_id)
            return

        need = value if mode == "-n" else max(0, value - cur)
        if need <= 0:
            yield event.plain_result("当前已经是 %d 浏览，不用刷。" % cur)
            return

        # 建任务时就解析一次：既取标题，也立刻把解析卡发出去（用户点完就能看到这条帖子是什么）
        _info = None
        try:
            _info = await huyou.fetch_feed(feed_id, gid)
        except Exception as e:  # noqa: BLE001
            logger.info("[haut_campus] 建任务时解析失败：%s" % e)
        _title = (_info.title if _info else "") or feed_id

        if _info is not None:
            _img = huyou_card.render_feed(_info, os.path.join(_data_dir(), "huyou"))
            if _img:
                try:
                    from astrbot.api.message_components import Image as _Img
                    from astrbot.api.event import MessageChain as _MC

                    await self.context.send_message(event.unified_msg_origin, _MC([_Img.fromFileSystem(_img)]))
                except Exception as e:  # noqa: BLE001
                    logger.info("[haut_campus] 任务解析卡发图失败（%s）" % e)

        task = huyou.BrushTask(
            feed_id=feed_id, title=_title, start_views=cur,
            target_views=need, current_views=cur,
            mode="proto" if use_proto else "adb",
            rate=(1.0 / gap if use_proto else 0.9),
            gap=gap if use_proto else max(2, wait_sec) + 0.7,
            speed_label=(speed_key if use_proto else speed_key),
            batch=(batch if use_proto else 1),
            workers=(workers if use_proto else 1),
            task_id=huyou.next_task_id(),
        )
        task.last_update = time.time()
        _old = huyou.TASKS.get(feed_id)
        replaced = bool(_old and _old.status == "running" and _old is not task)
        if replaced:
            # 同一条帖子重开：把还在跑的那个后台任务真停掉，不然两条循环会互相覆盖进度
            _job = self._huyou_jobs.pop(feed_id, None)
            if _job is not None:
                try:
                    _job.cancel()
                except Exception:
                    pass
            _old.status = "cancelled"
            _old.note = "被同一条帖子的新任务替换"
            _old.finished_at = time.time()
        huyou.TASKS[feed_id] = task
        huyou.prune(20)

        plan = huyou.plan(need)
        tid = getattr(task, "task_id", "") or "—"
        eta = huyou.human_duration(max(1.0, task.eta_seconds() if use_proto
                                       else need / huyou.VIEWS_PER_OPEN * 7.0))
        if use_proto:
            yield event.plain_result(
                "任务 %s　帖子 %s\n当前浏览 %d → 目标 +%d\n"
                "模式：协议层（H5 页面浏览埋点，匿名，不需要登录/设备）\n"
                "速度：%s\n预计用时 %s%s\n"
                "进度不刷屏：发「/刷取状态」看图卡（每块带 #id），要停发「/取消刷浏览 %s」。" % (
                    tid, feed_id, cur, need, task.speed_text(), eta,
                    "\n（同一条帖子原来的任务已被这条替换）" if replaced else "",
                    tid,
                )
            )
        else:
            yield event.plain_result(
                "任务 %s　帖子 %s\n当前浏览 %d → 目标 +%d\n"
                "模式：adb 深链（1 次打开约 +%.1f 浏览，设备上得已登录狐友）\n"
                "速度：%s\n≈ %d 次打开，预计用时 %s%s\n"
                "进度不刷屏：发「/刷取状态」看图卡（每块带 #id），要停发「/取消刷浏览 %s」。" % (
                    tid, feed_id, cur, need, huyou.VIEWS_PER_OPEN, task.speed_text(),
                    plan["opens"], plan["eta"],
                    "\n（同一条帖子原来的任务已被这条替换）" if replaced else "",
                    tid,
                )
            )

        job = asyncio.create_task(
            self._huyou_task(event, feed_id, need, gid, adb, device, wait_sec, max_opens, cur,
                             use_proto, proto_rate, proto_unique, gap, speed_key,
                             batch, workers)
        )
        self._huyou_jobs[feed_id] = job

    async def _huyou_task(self, event, feed_id, need, gid, adb, device, wait_sec, max_opens, start,
                          use_proto=False, proto_rate=0.9, proto_unique=False, gap=1.0, speed_key="标准",
                          batch=1, workers=1):
        """后台跑刷浏览：proto = 协议层埋点；adb = 深链反复打开。

        **中间进度一律不推**（2026-10-24 起）：每 10 次一条会把对话刷得没法看。
        任务对象（`huyou.BrushTask`）在跑的过程中实时更新 sent / pushed / gap / current_views /
        last_update，用户发「/刷取状态」时才现算现回。
        **跑完回一张结果图卡**（#id + 帖子标题 + feedId + 净增 + 用时），发不出图才退回文字；
        `huyou_finish_notify=false` 可连这张卡也关掉。
        被 `/取消刷浏览` 取消时走 `except CancelledError`，状态由命令那边写成「已取消」。
        """
        umo = event.unified_msg_origin
        notify = bool(self.config.get("huyou_finish_notify", True))
        task = huyou.TASKS.get(feed_id)
        out_dir = os.path.join(_data_dir(), "huyou")

        async def send_result(text: str) -> None:
            """先试图卡（带一行摘要），发不出去再发纯文字。"""
            card = huyou_card.render_status([task], out_dir, detail=True,
                                            title="刷浏览结果") if task else None
            if await self._send_card(umo, card, text):
                return
            await self._send(umo, text)

        try:
            if use_proto:
                s0, s1, reqs, err = await huyou_proto.brush_proto(
                    feed_id, need, gap=gap, rate=proto_rate, gid=gid,
                    unique_session=proto_unique, batch=batch, workers=workers,
                    on_progress=None, log=logger.info, task=task,
                )
            else:
                s0, s1, reqs, err = await huyou.run(
                    adb, device, feed_id, need,
                    wait_sec=wait_sec, gid=gid, max_opens=max_opens,
                    on_progress=None, log=logger.info, task=task,
                )
            if not notify:
                return
            tid = getattr(task, "task_id", "") or "—"
            if err:
                await send_result("任务 %s 刷浏览没成：%s" % (tid, err))
                return
            delta = max(0, s1 - s0)
            send_s = getattr(task, "send_seconds", 0.0) or 0.0
            if use_proto and max(1, batch) > 1:
                detail = "共 %d 个请求（上报 %d 条，发送 %.1f 秒）" % (
                    reqs, getattr(task, "pushed", 0) or 0, send_s)
            else:
                detail = "共%s %d 次%s" % (
                    ("发请求" if use_proto else "打开"), reqs,
                    ("（%.1f 秒）" % send_s) if send_s > 0 else "")
            await send_result(
                "任务 %s 刷浏览完成：%d → %d（+%d），%s，用 %s。" % (
                    tid, s0, s1, delta, detail,
                    huyou.human_duration((task.elapsed() if task else 0) or 0)) +
                ("" if delta >= need else "\n没到目标的 %d 次：计数有 20~25 秒落账延迟，稍后再 /刷取状态 看一眼。" % need),
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("[haut_campus] 刷浏览出错：%s", e)
            if not notify:
                return
            try:
                await send_result("任务 %s 刷浏览出错：%s" % (
                    getattr(task, "task_id", "") or "—", e))
            except Exception:
                pass
        finally:
            if self._huyou_jobs.get(feed_id) is asyncio.current_task():
                self._huyou_jobs.pop(feed_id, None)

    @filter.command("b站状态")
    async def bili_status(self, event: AstrMessageEvent, arg: str = ""):
        arg = self._raw_args(event, "b站状态")
        """看一眼 B 站推送现在是什么状态（不打接口，只报最近一次结果）。"""
        cookie = self._bili_cookie()
        has = "有" if cookie else "没有"
        st = self._bili_state()
        seen = st.get("seen") or []
        last = getattr(self, "_bili_last", {}) or {}
        lines = [
            "B站推送：%s　UID %s　每 %d 秒查一次　动态=%s" % (
                "开" if getattr(self, "_bili_enabled", False) else "关",
                self.BILI_UID, self.BILI_INTERVAL,
                "抓" if getattr(self, "_bili_include_dynamic", True) else "不抓"),
            "登录 cookie：%s　已记 id：%d 条" % (has, len(seen) if isinstance(seen, list) else 0),
        ]
        if last.get("at"):
            import datetime as _dt
            t = _dt.datetime.fromtimestamp(last["at"]).strftime("%m-%d %H:%M:%S")
            lines.append("最近一次查询：%s，拿到 %d 条（视频 %d / 动态 %d）%s" % (
                t, last.get("count", 0), last.get("videos", 0), last.get("dynamics", 0),
                ("，问题：" + last["err"]) if last.get("err") else ""))
        else:
            lines.append("还没查过（第一轮要等 %d 秒）。" % self.BILI_INTERVAL)
        lines.append("推送目标：%s" % ("、".join(self._sync_targets()) or "（没配，用 /推送 这里 记一个）"))
        yield event.plain_result("\n".join(lines))

    @filter.command("b站测试")
    async def bili_test(self, event: AstrMessageEvent, arg: str = ""):
        arg = self._raw_args(event, "b站测试")
        """owner 用：立刻查一次 B 站，把结果摊开；带「推送」就顺手把最新 3 条推出去。

        /b站测试        —— 只查，看能不能拿到视频/动态（验证网络与 WBI 签名）
        /b站测试 推送   —— 再把最新 3 条按真实格式推给推送目标（验证发送与文案）
        """
        if not self._is_owner(str(event.get_sender_id())):
            yield event.plain_result("这条是 owner 的验证命令。看状态用 /b站状态。")
            return

        # 老版本/半初始化实例可能没有这个属性（用户报的 AttributeError 就是它）：现补一个
        if not hasattr(self, "_bili_include_dynamic"):
            try:
                self._bili_include_dynamic = _as_bool(self.config.get("bili_include_dynamic", True))
            except Exception:  # noqa: BLE001
                self._bili_include_dynamic = True

        items, err = await self._bili_fetch()
        videos = [x for x in (items or []) if x.get("kind") == "视频"]
        dyn = [x for x in (items or []) if x.get("kind") == "动态"]
        lines = [
            "查询结果：视频 %d 条，动态 %d 条%s" % (
                len(videos), len(dyn), ("；问题：" + err) if err else ""),
        ]
        for x in (videos[:3] + dyn[:2]):
            title = str(x.get("title") or "")[:40]
            desc = str(x.get("desc") or "")[:40]
            lines.append("· [%s] %s%s" % (x.get("kind"), title, ("｜" + desc) if desc else ""))

        if not items:
            yield event.plain_result("\n".join(lines) + "\n（一条都没拿到，先看上面的问题与日志）")
            return

        if (arg or "").strip() in ("推送", "push"):
            targets = self._sync_targets()
            if not targets:
                targets = [event.unified_msg_origin]
                lines.append("没配推送目标，就先发到当前会话。")
            latest = sorted(items, key=lambda x: x.get("time") or 0)[-3:]
            ok = 0
            for umo in targets:
                for it in latest:
                    if it.get("kind") == "视频":
                        desc = str(it.get("desc") or "").strip().replace("\n", " ")
                        if len(desc) > 120:
                            desc = desc[:120] + "…"
                        text = "【新视频·测试】%s\n%s\n%s" % (
                            it["title"], desc if desc else "（没有简介）", it["url"])
                    else:
                        text = "【%s·测试】%s\n%s" % (it["kind"], it["title"], it["url"])
                    if await self._send(umo, text):
                        ok += 1
            lines.append("推送完成：发了 %d 条（%d 个目标）" % (ok, len(targets)))

        yield event.plain_result("\n".join(lines))

    @filter.command("b站登录")
    async def bili_login(self, event: AstrMessageEvent):
        """owner 私聊拿 B 站登录二维码：扫码 → 自动保存 cookie。

        为什么必须私聊：二维码等于一次登录机会，发到群里谁都能先扫。
        为什么要 owner：cookie 是全插件共用的，普通用户登进来会影响所有人的推送与查询。
        """
        if not event.is_private_chat():
            yield event.plain_result("这条命令只在私聊里用：二维码等于一次登录机会，别发在群里。")
            return
        uid = str(event.get_sender_id())
        if not self._is_owner(uid):
            yield event.plain_result("只有 owner 能登录 B 站（cookie 是全插件共用的）。")
            return

        url, key = await self._bili_qr_start()
        if not url or not key:
            yield event.plain_result("申请二维码失败（B 站接口没回 url/qrcode_key），过会儿再试。")
            return

        # 自己画二维码：服务器上没有 qrcode/PIL 也能出图（见 qrimg.py）
        try:
            from . import qrimg as _qr
        except Exception:  # noqa: BLE001
            import qrimg as _qr  # type: ignore

        import os as _os
        out_dir = _os.path.join(_data_dir(), "qr")
        _os.makedirs(out_dir, exist_ok=True)
        png_path = _os.path.join(out_dir, "bili_login_%d.png" % int(time.time()))
        try:
            _qr.write_png(_qr.make_qr(url), png_path, scale=8, border=4)
        except Exception as e:  # noqa: BLE001
            logger.warning("[haut_campus] 生成二维码图失败：%s" % e)
            yield event.plain_result("二维码图没生成出来（%s）。可以手动打开这个链接用 B 站 App 扫：\n%s" % (e, url))
            return

        try:
            from astrbot.api.message_components import Image as _Img
            from astrbot.api.event import MessageChain as _MC

            await self.context.send_message(event.unified_msg_origin, _MC([_Img.fromFileSystem(png_path)]))
        except Exception as e:  # noqa: BLE001
            logger.warning("[haut_campus] 发二维码图失败：%s" % e)
            yield event.plain_result("二维码图没发出来（%s）。先手动打开链接扫：\n%s" % (e, url))

        yield event.plain_result(
            "用 **B 站手机 App** 扫上面这张码，扫完在手机上点「确认登录」。\n"
            "二维码 3 分钟内有效；成功后 cookie 会存到本机，之后推送与查询都用它。"
        )

        asyncio.create_task(self._bili_qr_wait(event, key, uid))

    async def _bili_qr_wait(self, event, key: str, uid: str):
        """轮询扫码状态，成功后落 cookie 并回一条消息。"""
        deadline = time.time() + 180
        scanned_notified = False
        while time.time() < deadline:
            await asyncio.sleep(3)
            status, cookies = await self._bili_qr_poll(key)
            if status == "wait":
                continue
            if status == "scanned":
                if not scanned_notified:
                    scanned_notified = True
                    await self._send(event.unified_msg_origin, "已扫码，请在手机上点「确认登录」。")
                continue
            if status == "expired":
                await self._send(event.unified_msg_origin, "二维码过期了，再发一次 /b站登录。")
                return
            if status == "ok":
                if not cookies or "SESSDATA" not in cookies:
                    await self._send(event.unified_msg_origin, "扫是扫上了，但没拿到 SESSDATA。再试一次。")
                    return
                ok = self._bili_save_cookie(cookies)
                name = cookies.get("DedeUserID", "")
                await self._send(
                    event.unified_msg_origin,
                    ("B 站登录成功" + ("（UID %s）" % name if name else "") +
                     "，cookie 已保存。" if ok else "B 站登录成功，但 cookie 落盘失败（看日志）。"))
                logger.info("[haut_campus] B站登录成功：%s" % ("已保存 cookie" if ok else "保存失败"))
                return
        await self._send(event.unified_msg_origin, "等超时了（3 分钟没确认）。再发一次 /b站登录。")

    async def _deliver_when_done(self, task, event, recall_seconds: int, max_mb: int):
        """轮询下载任务，完成后发文件并按配置撤回（发不出去只记日志）。"""
        try:
            for _ in range(3600):
                if task.status != "running":
                    break
                await asyncio.sleep(2)
        except asyncio.CancelledError:
            return
        if task.status != "done":
            return

        size_mb = os.path.getsize(task.target) / (1024 * 1024) if os.path.exists(task.target) else 0
        if max_mb > 0 and size_mb > max_mb:
            logger.info("[haut_campus] %s 有 %.1f MB，超过 %d MB，不发送", task.name, size_mb, max_mb)
            return

        is_group = not event.is_private_chat()
        target_id = int(event.get_group_id()) if is_group else int(event.get_sender_id())
        base64_max = int(self.config.get("download_base64_max_mb", 8) or 0)
        ok, why = await delivery.send_file(
            event.bot, is_group=is_group, target_id=target_id, path=task.target, name=task.name,
            caption="「%s」下好了（%.2f MB）" % (task.name, size_mb),
            recall_seconds=recall_seconds, base64_max_mb=base64_max, logger=logger,
        )
        if not ok:
            logger.warning("[haut_campus] 投递 %s 失败：%s", task.name, why)
            # 发不出去要让用户知道，不然他以为还在排队
            try:
                await self._send(event.unified_msg_origin, "文件没发出去：%s" % why)
            except Exception:
                pass

    async def terminate(self):
        """插件卸载 / 热重载时把播报循环取消掉。

        不取消的话每次重载都会多一个 while True（一天推好几遍、还都发到同一个群）。
        """
        # B 站轮询先单独停（它和播报不是一个任务）
        try:
            bt = getattr(self, "_bili_task", None)
            if bt is not None and not bt.done():
                bt.cancel()
                logger.info("[haut_campus] B站轮询已停")
        except Exception:
            pass

        # 临时清理任务也停掉（它每 10 分钟跑一次）
        try:
            tt = getattr(self, "_temp_task", None)
            if tt is not None and not tt.done():
                tt.cancel()
                logger.info("[haut_campus] 临时清理已停")
        except Exception:
            pass

        task = getattr(self, "_push_task", None)
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.info("[haut_campus] 停播报循环时出了点小状况：%s: %s" % (type(e).__name__, e))
        logger.info("[haut_campus] 每日播报循环已停")