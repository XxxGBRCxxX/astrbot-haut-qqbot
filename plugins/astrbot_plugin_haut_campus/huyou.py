"""狐友帖子解析 + 刷浏览任务登记（2026-10-24）。

`/v7/feeds/show` 的实测字段（2026-10-24 抓 `1488948885018852480`）：
  · `sourceFeed.content` / `userName` / `avatar` / `exposureCount` / `commentCount` / `repostCount`
  · `score`（毫秒时间戳）/ `sourceRegion` / `circle`（字符串里还有圈子名）
  · **没有点赞数** —— 试过 `/v8/feeds/show`、`/feeds/show`、`/v7/feeds/detail`、`POST /v6/feeds/show`
    全是 `200002 Request api not found` 或空 data；点赞要走需登录的写接口，读接口不给。
    所以卡片上如实写「接口未提供」，不拿 0 冒充。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Optional

try:
    import aiohttp
except Exception:  # noqa: BLE001
    aiohttp = None

APPID = "330009"
APP_VERSION = "6.24.0"
SALT = "iRdd30902004306B"
DEFAULT_GID = "x099980109ee1d55274a9e40c00069c4998f61d30f85"
BASE = "https://cs-ol.sns.sohu.com"
SHOW_PATH = "/v7/feeds/show"

VIEWS_PER_OPEN = 1.9
SECONDS_PER_OPEN = 7.0

# adb 模式的「每次打开之后等多久」——速度档同样能用（打开一次还多 0.7 秒的 force-stop）
ADB_WAITS = {"极速": 2, "高速": 4, "标准": 6}


# ────────────────────────── 任务登记 ──────────────────────────
@dataclass
class BrushTask:
    feed_id: str
    title: str
    start_views: int
    target_views: int        # 目标「净增」的浏览数
    current_views: int = 0
    opens: int = 0
    started_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    status: str = "running"  # running / done / failed / stopped
    error: str = ""
    mode: str = "adb"        # adb | proto
    speed_label: str = ""    # 极速 / 高速 / 标准
    rate: float = 0.9        # proto 模式每秒请求数
    gap: float = 1.0         # 每次请求之间的间隔（秒），跑的过程中会被自动降速改写
    sent: int = 0            # 已发请求数（proto）/ 已打开次数（adb），= opens 的别名
    pushed: int = 0          # 已上报的曝光条数（proto 批量模式下一次请求算 batch 条）
    batch: int = 1           # 一次请求塞几个 feedId（数组形态）
    workers: int = 1         # 并发几路
    send_seconds: float = 0.0  # 第一轮「发请求」本身花了多久（不含等落账）
    last_update: float = 0.0 # 最近一次有进展的时刻（用来判「是不是卡住了」）
    note: str = ""           # 跑的时候留下的说明（限流、自动降速…），不编
    task_id: str = ""        # 短 id（#7），状态卡与结束消息靠它点名是哪条任务

    @property
    def done(self) -> int:
        return max(0, self.current_views - self.start_views)

    @property
    def percent(self) -> float:
        if self.target_views <= 0:
            return 100.0
        return min(100.0, self.done * 100.0 / self.target_views)

    @property
    def remaining_views(self) -> int:
        return max(0, self.target_views - self.done)

    def eta_seconds(self) -> float:
        """还剩多久。

        proto 模式：一次请求 = batch 条曝光，workers 路并发 ⇒
            剩余 / (batch × workers / gap)；
        adb 模式：1 次打开 ≈ +1.9 浏览、每次约 7 秒。
        """
        if self.mode == "proto":
            per_sec = (max(1, self.batch) * max(1, self.workers)) / max(0.05, self.gap or 1.0)
            return self.remaining_views / max(0.05, per_sec)
        return self.remaining_views / VIEWS_PER_OPEN * SECONDS_PER_OPEN

    def elapsed(self) -> float:
        end = self.finished_at or time.time()
        return max(0.0, end - self.started_at)

    # ── `/刷取状态` 用得到的几个纯计算 ──
    def speed_text(self) -> str:
        if self.mode == "proto":
            lab = self.speed_label or "—"
            if max(1, self.batch) > 1 or max(1, self.workers) > 1:
                per_sec = (max(1, self.batch) * max(1, self.workers)) / max(0.05, self.gap or 1.0)
                return "%s %d×%d（理论 %.0f 条/秒）" % (
                    lab, max(1, self.batch), max(1, self.workers), per_sec)
            return "%s（%.2f 秒/条，约 %.0f 条/分）" % (
                lab, self.gap or 1.0, 60.0 / max(0.2, self.gap or 1.0))
        lab = self.speed_label if self.speed_label and self.speed_label != "adb" else "—"
        return "%s（每次约 %.0f 秒）" % (lab, self.gap or SECONDS_PER_OPEN)

    def bar(self, width: int = 12) -> str:
        pct = self.percent
        filled = max(0, min(width, int(round(width * pct / 100.0))))
        return "█" * filled + "░" * (width - filled)

    def stalled(self) -> bool:
        """在跑却半天没进展：可能被限流了。判据用「最近一次进展」而不是猜。"""
        if self.status != "running":
            return False
        base = self.last_update or self.started_at
        return (time.time() - base) > max(30.0, (self.gap or 1.0) * 20)


TASKS: dict[str, BrushTask] = {}

_SEQ = 0


def next_task_id() -> str:
    """给每个任务一个短 id（`#1`、`#2`…），状态卡与结束消息靠它点名是哪条任务。

    只在本进程内自增：重启后从 `#1` 开始（任务表本来也只在内存里）。
    """
    global _SEQ
    _SEQ += 1
    return "#%d" % _SEQ


def get_task(feed_id: str) -> Optional[BrushTask]:
    return TASKS.get(feed_id)


def list_tasks(limit: int = 8) -> list:
    return sorted(TASKS.values(), key=lambda t: t.started_at, reverse=True)[:limit]


def find_task(ref: str) -> Optional[BrushTask]:
    """按 `#7` / `7` / feedId / 分享链接找一条任务。找不到回 None。

    顺序：先当任务短号找（`#7`、`7`），再当 feedId / 链接找；都没中再按 feedId 子串找一次。
    """
    s = (ref or "").strip()
    if not s:
        return None
    key = s.lstrip("#")
    if key.isdigit():
        for t in TASKS.values():
            if (getattr(t, "task_id", "") or "").lstrip("#") == key:
                return t
    fid = parse_feed_id(s)
    if fid and fid in TASKS:
        return TASKS[fid]
    for f, t in TASKS.items():
        if fid and fid in f:
            return t
        if len(s) >= 6 and s in f:
            return t
    return None


def running_tasks() -> list:
    """还在跑的任务（`/取消刷浏览 全部` 用）。"""
    return [t for t in TASKS.values() if t.status == "running"]


def prune(keep: int = 20) -> int:
    """任务表只留最近 keep 条（正在跑的一律不动）。回清掉几条。

    任务表在内存里，不清理的话刷几百次就一直涨；状态卡最多画 8 条，留着也没人看。
    """
    if len(TASKS) <= keep:
        return 0
    removable = sorted(
        [t for t in TASKS.values() if t.status != "running"],
        key=lambda t: t.started_at,
    )
    drop = max(0, len(TASKS) - keep)
    dropped = 0
    for t in removable:
        if dropped >= drop:
            break
        TASKS.pop(t.feed_id, None)
        dropped += 1
    return dropped


# ────────────────────────── 解析 ──────────────────────────
def parse_feed_id(text: str) -> str:
    s = (text or "").strip()
    if not s:
        return ""
    if s.isdigit():
        return s
    m = re.search(r"[?&]feedId=(\d+)", s, re.I)
    if m:
        return m.group(1)
    m = re.search(r"/feed/(\d+)", s)
    if m:
        return m.group(1)
    m = re.search(r"(\d{15,25})", s)
    return m.group(1) if m else ""


def _sign(params: dict) -> str:
    parts = ["%s=%s" % (k, params[k]) for k in sorted(params)]
    return hashlib.md5(("".join(parts) + SALT).encode("utf-8")).hexdigest()


@dataclass
class FeedInfo:
    feed_id: str
    content: str
    author: str
    avatar: str = ""
    views: int = -1
    comments: int = -1
    reposts: int = -1
    likes: int = -1          # 读接口不提供，保持 -1 表示「没有这个数据」
    publish_ts: int = 0
    region: str = ""
    circle: str = ""

    @property
    def title(self) -> str:
        line = (self.content or "").strip().splitlines()[0] if (self.content or "").strip() else ""
        line = line.strip()
        return line[:40] + ("…" if len(line) > 40 else "") if line else "（无正文）"


def _circle_name(raw: str) -> str:
    if not raw:
        return ""
    try:
        d = json.loads(raw)
        if isinstance(d, dict):
            for k in ("name", "circleName", "title"):
                if d.get(k):
                    return str(d[k])
    except Exception:  # noqa: BLE001
        pass
    m = re.search(r'"name"\s*:\s*"([^"]+)"', raw)
    return m.group(1) if m else ""


async def _get_json(path: str, params: dict, gid: str, timeout: int = 12) -> dict:
    if aiohttp is None:
        raise RuntimeError("服务器缺 aiohttp")
    flyer = str(int(time.time() * 1000))
    p = dict(params, flyer=flyer, appid=APPID, app_key_vs=APP_VERSION)
    p["sig"] = _sign(p)
    url = BASE + path + "?" + urllib.parse.urlencode(p)
    headers = {
        "S-VS": APP_VERSION, "P-APPID": "110510",
        "S-CID": gid, "gid": gid, "User-Agent": "Mozilla/5.0",
    }
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
        async with s.get(url, headers=headers) as r:
            text = await r.text()
    try:
        return json.loads(text)
    except Exception:  # noqa: BLE001
        return {"_raw": text}


async def fetch_feed(feed_id: str, gid: str = DEFAULT_GID) -> Optional[FeedInfo]:
    """读帖子详情；解析不出来回 None（界面照实说）。"""
    d = await _get_json(SHOW_PATH, {"feed_id": feed_id}, gid)
    data = d.get("data") or {}
    sf = data.get("sourceFeed") or {}
    if not sf:
        return None
    return FeedInfo(
        feed_id=str(sf.get("feedId") or feed_id),
        content=str(sf.get("content") or ""),
        author=str(sf.get("userName") or ""),
        avatar=str(sf.get("avatar") or ""),
        views=int(sf.get("exposureCount") or -1),
        comments=int(sf.get("commentCount") or -1),
        reposts=int(sf.get("repostCount") or -1),
        likes=-1,
        publish_ts=int(sf.get("score") or 0),
        region=str(sf.get("sourceRegion") or ""),
        circle=_circle_name(str(sf.get("circle") or "")),
    )


async def fetch_exposure(feed_id: str, gid: str = DEFAULT_GID, timeout: int = 10) -> int:
    d = await _get_json(SHOW_PATH, {"feed_id": feed_id}, gid, timeout)
    sf = ((d.get("data") or {}).get("sourceFeed") or {})
    if "exposureCount" in sf:
        try:
            return int(sf["exposureCount"])
        except Exception:  # noqa: BLE001
            return -1
    m = re.search(r'"exposureCount"\s*:\s*(\d+)', json.dumps(d))
    return int(m.group(1)) if m else -1


def plan(need: int) -> dict:
    need = max(0, int(need))
    opens = max(1, int(round(need / VIEWS_PER_OPEN))) if need else 0
    seconds = opens * SECONDS_PER_OPEN
    return {"need": need, "opens": opens, "seconds": int(seconds), "eta": human_duration(seconds)}


def human_duration(seconds: float) -> str:
    s = int(max(0, seconds))
    if s < 60:
        return "%d 秒" % s
    m, s = divmod(s, 60)
    if m < 60:
        return "%d 分 %02d 秒" % (m, s)
    h, m = divmod(m, 60)
    return "%d 小时 %02d 分" % (h, m)


class AdbError(RuntimeError):
    """adb 不在环境里，或者设备连不上。"""


async def adb_available(adb: str, timeout: int = 8):
    """检查 adb 可执行文件在不在。回 (ok, 说明)。

    为什么单独查一次：AstrBot 常跑在 Linux/Docker 里，adb 往往根本没装，
    而 create_subprocess_exec 会直接抛 FileNotFoundError —— 用户只看到
    「调用插件处理函数时出现异常」，完全不知道该装什么（2026-10-24 现场）。
    """
    import asyncio
    try:
        proc = await asyncio.create_subprocess_exec(
            adb, "version",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        text = out.decode("utf-8", "ignore").strip().splitlines()
        return True, (text[0] if text else "adb 可用")
    except FileNotFoundError:
        return False, "找不到 adb（%s）" % adb
    except Exception as e:  # noqa: BLE001
        return False, "adb 跑不起来：%s" % e


async def adb_connect(adb: str, remote: str, timeout: int = 12):
    """把网络 adb 接上（容器里访问宿主机模拟器时用，例如 host.docker.internal:16384）。"""
    import asyncio
    if not remote:
        return True, ""
    try:
        proc = await asyncio.create_subprocess_exec(
            adb, "connect", remote,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        text = out.decode("utf-8", "ignore").strip()
        return ("connected" in text.lower() or "already" in text.lower()), text
    except FileNotFoundError:
        return False, "找不到 adb（%s）" % adb
    except Exception as e:  # noqa: BLE001
        return False, "adb connect 失败：%s" % e

async def device_ready(adb: str, device: str, timeout: int = 10) -> bool:
    import asyncio
    try:
        proc = await asyncio.create_subprocess_exec(
            adb, "devices", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return False
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return False
    for line in out.decode("utf-8", "ignore").splitlines():
        if line.startswith(device) and "\tdevice" in line:
            return True
    return False


async def run(
    adb: str, device: str, feed_id: str, target_delta: int,
    wait_sec: int = 6, gid: str = DEFAULT_GID, max_opens: int = 400,
    on_progress=None, log=None, task: Optional[BrushTask] = None,
):
    """反复开深链刷曝光；同时把进度写进 [TASKS]（`/刷取任务` 读它）。"""
    import asyncio
    log = log or (lambda *a: None)

    async def sh(*args, timeout=25):
        try:
            proc = await asyncio.create_subprocess_exec(
                adb, "-s", device, *args,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
        except FileNotFoundError:
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()

    start = await fetch_exposure(feed_id, gid)
    if start < 0:
        if task:
            task.status, task.error = "failed", "读不到初始曝光"
        return -1, -1, 0, "读不到初始曝光（接口没回 exposureCount）"

    if task:
        task.start_views = start
        task.current_views = start
        task.gap = max(2, wait_sec) + 0.7
        task.last_update = time.time()

    opens = 0
    last = start
    while (last - start) < target_delta and opens < max_opens:
        opens += 1
        await sh("shell", "am", "start", "-a", "android.intent.action.VIEW",
                 "-d", "sohuhy://w.sohu.com/feedDetail?feedId=" + feed_id)
        await asyncio.sleep(max(2, wait_sec))
        await sh("shell", "am", "force-stop", "com.sohu.sohuhy")
        await asyncio.sleep(0.7)

        if task:
            task.opens = opens
            task.sent = opens
            task.gap = max(2, wait_sec) + 0.7
            task.last_update = time.time()

        if opens % 5 == 0 or (last - start) + VIEWS_PER_OPEN >= target_delta:
            cur = await fetch_exposure(feed_id, gid)
            if cur >= 0:
                last = cur
                if task:
                    task.current_views = cur
            if on_progress:
                await on_progress(opens, last, start)

    if task:
        task.current_views = last
        task.finished_at = time.time()
        task.status = "done" if (last - start) >= target_delta else "stopped"
    return start, last, opens, ""
