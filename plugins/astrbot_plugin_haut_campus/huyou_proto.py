"""协议层刷浏览（2026-10-24 实测成立）。

## 结论（带对照组的实测）

| 方式 | 结果 |
| --- | --- |
| 静置 40 秒对照 | Δ=0 / Δ=0（两个帖子都不动） |
| `POST opapi-ol.sns.sohu.com/openapi/pingback/log/h5Report`（H5 页面浏览埋点） | **1 次 = +1 曝光**，按 `feedIdList` 精准落到目标帖 |
| 同一批给 A 发 10 次 | A Δ=+10，对照帖 B Δ=0 |
| 再给 B 发 10 次 | B Δ=+10（证明按 feedId 计，不是随机波动） |

也就是说：**不需要 adb、不需要设备、不需要 App 签名**，只要这条 JSON 埋点。
（早先文档里「H5 埋点不成立」的结论是错的 —— 那次是浏览器里被 CORS 挡住、
请求根本没发出去；服务端直发是 200 `{"errorCode":0}`。）

## 速率（同一台机器实测，每批 10 次）

| 间隔 | 10 次上报的实际增量 |
| --- | --- |
| 1.2 s | +9 ~ +10（≈1:1） |
| 1.0 s | +10（≈1:1，稳） |
| 0.8 s | +11（≈1:1，有抖动） |
| 0.76 s | +5（开始丢） |
| 0.70 s | +16（有时整批算、有时不算） |
| 0.62 s | **0**（被打回去，一条不记）← 限流边界在这附近 |
| 0.5 s | **0** |
| 0.3 s 且每次换 sessionId | +20（去重是按 sessionId 的） |

三档就按这张表定：

| 档 | 间隔 | 位置 |
| --- | --- | --- |
| 极速 | `0.72 s` | 比「刚好被限」的 0.62~0.65 慢一点点，跑起来最快的一档 |
| 高速 | `0.86 s` | 标准与极速的正中间 |
| 标准 | `1.00 s` | 默认，1 秒 1 次，最稳 |

跑的过程中还有一层自动保护：实收明显低于已发（`got < sent * 0.6`）就把间隔往上抬
（最多 1.2 s），不把请求白扔；连续 5 次失败退避 15 秒。所以「极速」不会把整批撞没。

## 用法

```python
await brush_proto(feed_id, need=100, gap=0.72, gid=..., task=task)
```

`on_progress(已发请求数, 当前曝光, 起始曝光)` 仍然保留，但**默认没人接**：
进度不再往群里推，改成用 `/刷取状态` 主动查（2026-10-24 起）。
任务对象（`huyou.BrushTask`）在跑的过程中会实时更新
`sent / gap / current_views / last_update`，`/刷取状态` 读的就是这几个字段。

## 要登录吗

**不需要。** 这条埋点匿名：`userId / passportId / tel / deviceId` 全传空串，
服务端只按 `feedIdList` + `sessionId` 计数。实测（见上表）匿名直发 1 次 = +1 曝光。
带登录态不会更快，只会把刷量行为和真人账号绑在一起。

## 2026-10-24 复测（25 次目标 + 5 个月前的冷门帖）

| 事实 | 数字 |
| --- | --- |
| 目标 | +25 浏览，标准速度 1.0 秒/次 |
| 实际发出 | 旧写法 **55 次**（超发一倍）→ 新写法 **25 次** |
| 结算 | 基线 688 → 743，**+55 → 最终 +55（旧）/ +25（新）** |
| 计数延迟 | 跑的过程中连读 20 秒都是 688，结束后 25 秒才跳上去 |

结论：协议**有效**（1 请求 = +1 浏览，匿名、不需要登录），但**浏览数不是实时指标**。
所以停止条件、限流判据都不能看它（见 `brush_proto` 的 KDoc）。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from typing import Optional

try:
    import aiohttp
except Exception:  # noqa: BLE001
    aiohttp = None

try:
    from . import huyou  # 复用 fetch_exposure / 任务类型
except Exception:  # 直接按文件加载时（AstrBot 装 zip 的情形）
    import huyou  # type: ignore

REPORT_URL = "https://opapi-ol.sns.sohu.com/openapi/pingback/log/h5Report"
UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1")
SUB_CHANNEL = "share_M10000063"

# 速度档：值是「两次上报之间隔多少秒」。
#
# 2026-10-24 上午重新测了一遍速率（24 条 2025 年的冷门帖做对照），结论跟早先那版**不一样**：
#   · 0.3 秒间隔、sessionId 空着 → 20 次 = **+20**（早先记的「0.5/0.3 秒整批丢」这次没复现）
#   · 0.3 秒 + 每请求换 sessionId   → 30 次 = **+30**
#   · 单路 0.05 秒（12 次/秒）      → 50 次 = **+50**
#   · 20 路并发、sessionId 空       → 200 请求 = **+200**（0.3 秒发完）
# 也就是说**卡人的不是间隔，是请求数**。真正的加速方法是「一次请求塞多个相同 feedId」：
#   · `feedIdList: [id, id, id, id, id]`（JSON 数组）→ 一次请求记 **+5**
#   · 数组 20 个 → +20；100 个 → +100；500 个 → +500；1000 个 → +1000（都没截断）
#   · 逗号串 `"id,id,id,id,id"`（字符串）→ **+0**，整串不认，别用这个形态
#   · 数组 5 个 × 10 路并发（50 请求）→ 0.73 秒、+250，1:1
#   · 数组 20 个 × 20 路并发（100 请求）→ 0.19 秒、+2000，1:1
# 所以档位改成「间隔 + 每请求条数 + 并发路数」三件套：
#   标准/高速/极速 = 一次一条（老路子，最保守）
#   批量           = 一次 20 条 × 5 路（实测约 300 次/秒）
#   极限           = 一次 100 条 × 10 路（实测 2000 次在 0.2 秒内记上）
# 越快越容易被平台清洗/风控，默认仍是标准；要快就自己显式选档。
SPEEDS = {"标准": 1.00, "高速": 0.86, "极速": 0.72, "批量": 0.30, "极限": 0.05}
BATCH = {"标准": 1, "高速": 1, "极速": 1, "批量": 20, "极限": 100}
WORKERS = {"标准": 1, "高速": 1, "极速": 2, "批量": 5, "极限": 10}
# `exposureCount` 的落账有 20~25 秒延迟（2026-10-24 复测：跑完当场 +48、25 秒后 +55）。
# 所以「发完等落账、不够再补」的窗口给到 60 秒；别拿浏览数当实时指标。
TOPUP_WAIT = 60
SPEED_ALIASES = {
    "极速": "极速", "turbo": "极速", "fastest": "极速", "极": "极速",
    "高速": "高速", "fast": "高速", "高": "高速",
    "标准": "标准", "normal": "标准", "std": "标准", "标": "标准",
    "批量": "批量", "batch": "批量", "bulk": "批量", "批": "批量",
    "极限": "极限", "burst": "极限", "max": "极限", "极": "极速", "限": "极限",
}
# 长词优先匹配（「高速」不能被单字「高」抢走），单字/英文短别名放在后面。
_SPEED_WORDS = sorted(
    [k for k in SPEED_ALIASES if len(k) > 1], key=len, reverse=True
) + [k for k in SPEED_ALIASES if len(k) == 1]


def parse_speed(text: str, default: str = "标准"):
    """从整段参数里拆出速度档，回 (档名, 是否显式写了, 去掉速度词之后的文本)。

    只在**独立词**上认（前后不能紧贴字母/数字），避免 `feedId` 里的字母、
    链接 query 里的单字母被误认；认不出回 default。
    """
    s = text or ""
    key = ""
    rest = s
    given = False
    for w in _SPEED_WORDS:
        pat = re.compile(r"(?<![0-9A-Za-z])" + re.escape(w) + r"(?![0-9A-Za-z])", re.I)
        m = pat.search(s)
        if m:
            key = SPEED_ALIASES[w]
            rest = s[:m.start()] + " " + s[m.end():]
            given = True
            break
    if not key:
        key = SPEED_ALIASES.get(str(default or "").strip(), "标准")
    return key, given, rest



def _body(feed_id: str, session_id: str = "", batch: int = 1) -> dict:
    """埋点请求体。

    `batch > 1` 时 `feedIdList` 用 **JSON 数组**重复同一个 feedId —— 实测一次请求记 batch 次曝光。
    （字符串逗号串 `"id,id,id"` 实测整串不认，别用；batch=1 保持原来的字符串形态，行为已验证。）
    """
    now = int(time.time() * 1000)
    feed_list = [feed_id] * int(batch) if int(batch) > 1 else feed_id
    return {
        "publicMeta": {
            "deviceId": "", "sessionId": session_id, "userId": "", "passportId": "",
            "tel": "", "channelId": "", "subChannelId": SUB_CHANNEL,
            "createTime": now, "submitTime": now,
            "version": "", "os": "O_IOS", "event": "E_PAGE_VIEW",
        },
        "pageViewMeta": {"pageEnum": "P_FEED_DETAIL_H5", "feedIdList": feed_list},
    }


async def _post(session, feed_id: str, unique_session: bool, batch: int = 1) -> bool:
    sid = uuid.uuid4().hex if unique_session else ""
    headers = {
        "Content-Type": "application/json", "User-Agent": UA,
        "Origin": "https://h5-ol.sns.sohu.com", "Referer": "https://h5-ol.sns.sohu.com/",
    }
    try:
        async with session.post(REPORT_URL, headers=headers,
                                data=json.dumps(_body(feed_id, sid, batch))) as r:
            text = await r.text()
            return r.status == 200 and '"errorCode":0' in text.replace(" ", "")
    except Exception:  # noqa: BLE001
        return False


async def brush_proto(
    feed_id: str,
    need: int,
    gap: float = 1.0,
    rate: float = 0.9,
    gid: str = huyou.DEFAULT_GID,
    unique_session: bool = False,
    max_requests: int = 0,
    on_progress=None,
    log=None,
    task: Optional["huyou.BrushTask"] = None,
    batch: int = 1,
    workers: int = 1,
):
    """协议层刷 need 次曝光。回 (起始, 结束, 发送请求数, 备注)。

    `batch` = 一次请求塞几个相同 feedId（数组形态，实测 1:1 计数，20/100/500/1000 都没截断）；
    `workers` = 并发几路。两者都为 1 时就是老行为（一次一条、串行）。

    2026-10-24 复测定的三条规矩（旧写法会超发 + 误判限流）：

    1. **停止条件按「发了多少条曝光」**，不按浏览涨了多少。`exposureCount` 落账有 20~25 秒延迟，
       拿它当停止条件会一直发（实测要 25 次发了 55 次、结算 +55）。
    2. **限流判据只看 HTTP 成功率**（`errorCode==0` 的比例），浏览数不参与降速决策。
    3. 发完先等落账（`TOPUP_WAIT` 秒）看真实增量，不够再补，总预算按请求数封顶。
    """
    log = log or (lambda *a: None)
    if aiohttp is None:
        return -1, -1, 0, "服务器缺 aiohttp"

    # gap 优先（命令里选的档）；只给 rate 时按 rate 换算
    if gap is None or gap <= 0:
        gap = 1.0 / max(0.2, min(3.0, rate))
    gap = max(0.05, min(3.0, float(gap)))
    batch = max(1, min(1000, int(batch or 1)))
    workers = max(1, min(20, int(workers or 1)))

    start = await huyou.fetch_exposure(feed_id, gid)
    if start < 0:
        if task:
            task.status, task.error = "failed", "读不到初始曝光"
        return -1, -1, 0, "读不到初始曝光"

    if task:
        task.start_views = start
        task.current_views = start
        task.mode = "proto"
        task.rate = 1.0 / gap
        task.gap = gap
        task.batch = batch
        task.workers = workers

    sent = 0            # 已发请求数
    ok = 0              # HTTP 成功（errorCode==0）数
    pushed = 0          # 已上报的曝光条数（≈ need）
    fail_streak = 0
    last = start
    # 预算按请求数：默认给 need 的两倍余量 + 10 个请求（batch=1 时等于 need*2+10，和以前一致）
    budget = max_requests or (int(need * 2.0 / max(1, batch)) + 10)

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:

        async def poll_views() -> int:
            """读一次真实曝光并同步到任务；曝光只会涨，取 max 免得抖动把 Δ 弄小。"""
            nonlocal last
            cur = await huyou.fetch_exposure(feed_id, gid)
            if cur >= 0:
                last = max(last, cur)
                if task:
                    task.current_views = last
            if on_progress:
                await on_progress(sent, last, start)
            return last

        async def fire(count: int):
            """上报 count 条曝光：按 batch 切成请求，workers 路并发。"""
            remaining = int(count)
            q: asyncio.Queue = asyncio.Queue()
            while remaining > 0:
                n = min(batch, remaining)
                q.put_nowait(n)
                remaining -= n
            lanes = min(workers, q.qsize() or 1)

            async def lane():
                nonlocal sent, ok, pushed, fail_streak, gap
                while True:
                    if sent >= budget:
                        return
                    if sent >= 20 and ok == 0:
                        log("[huyou] 已经发了 %d 个请求、一次都没成功，停下来" % sent)
                        return
                    try:
                        n = q.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    sent += 1
                    good = await _post(s, feed_id, unique_session, n)
                    if good:
                        ok += 1
                        pushed += n
                        fail_streak = 0
                    else:
                        fail_streak += 1
                        if fail_streak >= 5:
                            log("[huyou] 连续 %d 个请求失败，退避 15 秒" % fail_streak)
                            await asyncio.sleep(15)
                            fail_streak = 0
                    if task:
                        task.opens = task.sent = sent
                        task.pushed = pushed
                        task.last_update = time.time()
                        task.gap = gap

                    if sent % 5 == 0:
                        await poll_views()
                        # 自适应降速：只看 HTTP 成功率（浏览数有落账延迟，拿它判只会误伤）
                        if sent >= 15 and ok < sent * 0.6 and gap < 1.2:
                            gap = min(1.2, gap + 0.15)
                            if task:
                                task.gap = gap
                                task.rate = 1.0 / gap
                                task.note = "请求成功率 %.0f%%，已自动放慢到 %.2f 秒/请求" % (
                                    ok * 100.0 / sent, gap)
                            log("[huyou] 请求成功率 %d/%d 偏低，自动放慢到 %.2f 秒/请求" % (ok, sent, gap))
                    await asyncio.sleep(gap)

            await asyncio.gather(*[lane() for _ in range(lanes)])

        t_fire = time.time()
        await fire(need)
        if task:
            task.send_seconds = max(0.0, time.time() - t_fire)

        # 等落账；确实不够再补（最多两轮，别无限追）。3 秒读一次，别把落账窗口等满
        rounds = 0
        while (last - start) < need and rounds < 2 and sent < budget:
            waited = 0.0
            while waited < TOPUP_WAIT:
                await asyncio.sleep(3)
                waited += 3
                await poll_views()
                if (last - start) >= need:
                    break
            if (last - start) >= need or sent >= budget:
                break
            rounds += 1
            short = min(need - (last - start), (budget - sent) * batch)
            if short <= 0:
                break
            log("[huyou] 落账后还差 %d 条，补报 %d 条（%d 个请求）" % (
                need - (last - start), short, (short + batch - 1) // batch))
            await fire(short)

    if task:
        task.current_views = last
        task.finished_at = time.time()
        task.status = "done" if (last - start) >= need else "stopped"

    got = max(0, last - start)
    if got == 0:
        note = "服务端一条都没记（发了 %d 个请求、成功率 %d%%）：确认帖子还在、或换「标准」速度重试" % (
            sent, int(ok * 100.0 / sent) if sent else 0)
    elif got < need:
        note = "只记上 %d/%d（%d 个请求 / %d 条上报）：计数有 20~25 秒落账延迟，稍后 /刷取状态 再看一次" % (
            got, need, sent, pushed)
    else:
        note = ""

    if task:
        task.note = note
        task.sent = sent
        task.pushed = pushed
    return start, last, sent, note
