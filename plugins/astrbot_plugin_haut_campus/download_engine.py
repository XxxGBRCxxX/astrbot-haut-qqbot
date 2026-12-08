"""多线程分段下载器（2026-10-23，照 PCL2 CE 的 AdaptiveRangeDownloader 做的）。

和 PCL-CE 保持一致的关键策略（常量在下面都能对上）：
  · 小于 4 MiB 直接单流，不做 Range 探测（多段握手比下载本身还慢）；
  · 初始每段 8 MiB，最多 1024 段；
  · 探测用 `Range: bytes=0-0`，看 206 + `Content-Range` 才能判定支持分段；
  · 慢连接检测：8 秒内不到 50 KiB/s、且剩余 > 1 MiB，就把剩下的段拆一半塞回队列；
  · 每段最多重试 2 次，退避 250~1000 ms；
  · 先写 `<目标>.part`，写完校验字节数，再改名；取消/失败删 `.part`，不留半个成品。

只在插件进程里跑（不是系统服务），所以「AstrBot 重启 → 任务没了」是预期行为。
"""

from __future__ import annotations

import asyncio
import os
import random
import re
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

try:
    import aiohttp
except Exception:  # 服务器上没装 aiohttp 时，命令里再报错
    aiohttp = None

SMALL_FILE_THRESHOLD = 4 * 1024 * 1024
TARGET_SEGMENT = 8 * 1024 * 1024
MAX_SEGMENTS = 1024
BUFFER = 64 * 1024
SLOW_CHECK_SECONDS = 8.0
SLOW_SPEED = 50 * 1024
MIN_RESTART_REMAIN = 1 * 1024 * 1024
MAX_RETRY = 2
UA = "Mozilla/5.0 (Linux; Android 14) PCL-Downloader/1.0"


@dataclass
class Segment:
    start: int
    end: int
    done: int = 0
    retry: int = 0


@dataclass
class Task:
    id: str
    url: str
    name: str
    target: str
    threads: int
    total: int = -1
    done: int = 0
    speed: int = 0
    status: str = "running"       # running / done / failed / cancelled
    error: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    _cancel: Optional[asyncio.Event] = None
    _job: Optional[asyncio.Task] = None

    @property
    def percent(self) -> float:
        if self.total > 0:
            return min(100.0, self.done * 100.0 / self.total)
        return 100.0 if self.status == "done" else 0.0


_TASKS: Dict[str, Task] = {}
_SEQ = 0


def sanitize_name(name: str) -> str:
    n = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", (name or "").strip())
    n = re.sub(r"^\.+", "", n).strip()
    if not n:
        return ""
    if re.match(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$", n, re.I):
        n = "_" + n
    if len(n) > 160:
        base, dot, ext = n.rpartition(".")
        n = (base[:150] + "." + ext) if dot else n[:160]
    return n


def guess_name(url: str) -> str:
    from urllib.parse import unquote, urlparse

    path = urlparse(url).path.rstrip("/")
    raw = path.rsplit("/", 1)[-1]
    return sanitize_name(unquote(raw)) or ("download-%d" % int(time.time()))


def list_tasks(limit: int = 5) -> List[Task]:
    return sorted(_TASKS.values(), key=lambda t: t.started_at, reverse=True)[:limit]


def cancel(task_id: str) -> bool:
    t = _TASKS.get(task_id)
    if not t:
        return False
    if t._cancel:
        t._cancel.set()
    if t._job and not t._job.done():
        t._job.cancel()
    t.status = "cancelled"
    t.finished_at = time.time()
    return True


async def probe(session: "aiohttp.ClientSession", url: str):
    """返回 (size, ranged)。拿不到长度就返回 (-1, False)。"""
    async with session.get(url, headers={"User-Agent": UA, "Range": "bytes=0-0",
                                        "Accept-Encoding": "identity"}) as r:
        if r.status >= 400:
            raise RuntimeError("目标返回 HTTP %d" % r.status)
        cr = r.headers.get("Content-Range") or ""
        total = None
        if "/" in cr:
            tail = cr.rsplit("/", 1)[-1]
            total = int(tail) if tail.isdigit() else None
        if r.status == 206 and total:
            return total, True
        length = r.headers.get("Content-Length")
        return (int(length) if length and length.isdigit() else -1), False


async def _write_at(path: str, offset: int, data: bytes):
    def _do():
        with open(path, "r+b") as f:
            f.seek(offset)
            f.write(data)
    await asyncio.to_thread(_do)


async def _run_segment(session, task: Task, part: str, seg: Segment, counters, requeue):
    offset = seg.start + seg.done
    if offset > seg.end:
        return
    headers = {"User-Agent": UA, "Range": "bytes=%d-%d" % (offset, seg.end),
               "Accept-Encoding": "identity"}
    async with session.get(task.url, headers=headers) as r:
        if r.status not in (200, 206):
            raise RuntimeError("分段 HTTP %d" % r.status)
        last_at = time.monotonic()
        last_bytes = 0
        while True:
            chunk = await r.content.read(BUFFER)
            if not chunk:
                break
            if task._cancel and task._cancel.is_set():
                raise asyncio.CancelledError()
            await _write_at(part, offset, chunk)
            offset += len(chunk)
            seg.done += len(chunk)
            task.done += len(chunk)
            counters["bytes"] += len(chunk)
            last_bytes += len(chunk)

            now = time.monotonic()
            if now - last_at >= SLOW_CHECK_SECONDS:
                rate = last_bytes / max(0.001, now - last_at)
                remain = seg.end - offset + 1
                if rate < SLOW_SPEED and remain > MIN_RESTART_REMAIN:
                    mid = offset + remain // 2
                    # requeue 是 async 的：不 await 就等于什么都没放回队列，
                    # 慢速连接拆出来的后半段永远不下载 → 最后报「分段下载不完整」（2026-10-29 修）
                    await requeue(Segment(start=mid, end=seg.end))
                    seg.end = mid - 1
                last_at, last_bytes = now, 0


async def _download(url: str, target: str, threads: int, task: Task):
    if aiohttp is None:
        raise RuntimeError("服务器缺 aiohttp（pip install aiohttp 后重启 AstrBot）")
    os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
    part = target + ".part"
    timeout = aiohttp.ClientTimeout(total=None, connect=20, sock_read=40)
    connector = aiohttp.TCPConnector(limit=threads + 2)
    async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
        size, ranged = await probe(session, url)
        task.total = size

        if not ranged or size < SMALL_FILE_THRESHOLD:
            # 单流
            if os.path.exists(part):
                os.remove(part)
            done = 0
            last = time.monotonic()
            last_bytes = 0
            async with session.get(url, headers={"User-Agent": UA}) as r:
                if r.status >= 400:
                    raise RuntimeError("目标返回 HTTP %d" % r.status)
                with open(part, "wb") as f:
                    while True:
                        chunk = await r.content.read(BUFFER)
                        if not chunk:
                            break
                        if task._cancel and task._cancel.is_set():
                            raise asyncio.CancelledError()
                        f.write(chunk)
                        done += len(chunk)
                        task.done = done
                        now = time.monotonic()
                        if now - last >= 0.4:
                            task.speed = int((done - last_bytes) / max(0.001, now - last))
                            last, last_bytes = now, done
            if task.total <= 0:
                task.total = done
        else:
            if os.path.exists(part):
                os.remove(part)
            with open(part, "wb") as f:
                f.truncate(size)

            count = max(1, min(MAX_SEGMENTS, (size + TARGET_SEGMENT - 1) // TARGET_SEGMENT))
            seg_size = (size + count - 1) // count
            queue: "asyncio.Queue[Segment]" = asyncio.Queue()
            for start in range(0, size, seg_size):
                await queue.put(Segment(start=start, end=min(size - 1, start + seg_size - 1)))

            counters = {"bytes": 0}

            async def requeue(seg: Segment):
                await queue.put(seg)

            async def worker():
                while True:
                    try:
                        seg = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    try:
                        await _run_segment(session, task, part, seg, counters, requeue)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        if seg.retry < MAX_RETRY:
                            seg.retry += 1
                            await asyncio.sleep(random.uniform(0.25, 1.0))
                            await queue.put(seg)
                        else:
                            raise

            workers = [asyncio.create_task(worker()) for _ in range(min(threads, count))]
            reporter = asyncio.create_task(_reporter(task, counters))

            try:
                # 等着队列消化干净：worker 会自己退出，但拆分出来的段会补进队列
                while any(not w.done() for w in workers) or not queue.empty():
                    await asyncio.sleep(0.2)
                    if all(w.done() for w in workers) and not queue.empty():
                        workers = [asyncio.create_task(worker()) for _ in range(min(threads, queue.qsize()))]
                await asyncio.gather(*workers, return_exceptions=True)
            finally:
                reporter.cancel()
                for w in workers:
                    w.cancel()

            if task.done != size:
                raise RuntimeError("分段下载不完整：写入 %d，应为 %d" % (task.done, size))

    if os.path.exists(target):
        os.remove(target)
    os.replace(part, target)
    task.speed = 0


async def _reporter(task: Task, counters):
    last_bytes, last_at = counters["bytes"], time.monotonic()
    while True:
        await asyncio.sleep(0.5)
        now = time.monotonic()
        task.speed = int((counters["bytes"] - last_bytes) / max(0.001, now - last_at))
        last_bytes, last_at = counters["bytes"], now


async def start(url: str, directory: str, name: str, threads: int = 8) -> Task:
    """建任务并在后台跑；立刻返回 Task（可以在命令里马上回消息）。"""
    global _SEQ
    if not re.match(r"^https?://", url or "", re.I):
        raise ValueError("只支持 http/https 的地址")
    os.makedirs(directory, exist_ok=True)
    _SEQ += 1
    fname = sanitize_name(name) or guess_name(url)
    target = os.path.join(directory, fname)
    if os.path.exists(target):
        base, dot, ext = fname.rpartition(".")
        fname = (base + "-%d." % int(time.time()) + ext) if dot else (fname + "-%d" % int(time.time()))
        target = os.path.join(directory, fname)

    task = Task(id="dl%d-%d" % (_SEQ, int(time.time()) % 10000), url=url, name=fname,
                target=target, threads=max(1, min(16, int(threads or 8))),
                _cancel=asyncio.Event())

    async def run():
        try:
            await _download(url, target, task.threads, task)
            task.status = "done"
            task.finished_at = time.time()
        except asyncio.CancelledError:
            task.status = "cancelled"
            task.finished_at = time.time()
            _cleanup(task)
        except Exception as e:  # noqa: BLE001
            task.status = "failed"
            task.error = str(e)
            task.finished_at = time.time()
            _cleanup(task)

    _TASKS[task.id] = task
    task._job = asyncio.create_task(run())
    return task


def _cleanup(task: Task):
    part = task.target + ".part"
    try:
        if os.path.exists(part):
            os.remove(part)
    except OSError:
        pass


def size_text(n: int) -> str:
    if not n or n <= 0:
        return "0 B"
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    v, i = float(n), 0
    while v >= 1024 and i < len(units) - 1:
        v /= 1024
        i += 1
    return ("%d B" % n) if i == 0 else ("%.2f %s" % (v, units[i]))
