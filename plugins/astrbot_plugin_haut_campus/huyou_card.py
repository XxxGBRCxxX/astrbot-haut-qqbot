"""狐友帖子的卡片渲染（PIL，2026-10-24）。

三张图：
  · `render_feed(info)`    —— 帖子解析卡：标题/作者/浏览量/评论/圈子/发布时间
  · `render_status(tasks)` —— 刷取状态卡（`/刷取状态` 与「任务结束」都发这张）：
       每条任务 = 短 id（`#7`）+ 帖子标题 + feedId + 状态 + 浏览起止 + 已刷/目标 + 进度条 +
       速度档 + 已发次数 + 已用/剩余；`detail=True` 再多给实测吞吐 / 最近一次进展 / 备注 / 错误
  · `render_tasks(tasks)`  —— 老接口，等价于 `render_status(..., title="刷取任务")`

**不画点赞与转发**（2026-10-24 按用户要求去掉）：点赞这个读接口本来就不给，
转发数对刷浏览也没有意义，画上去只是占地方。

PIL 不在就回 None，调用方退回纯文字（不假装画得出来）。
"""

from __future__ import annotations

import os
import time
from typing import Optional

try:
    from PIL import Image, ImageDraw, ImageFont
except Exception:  # noqa: BLE001
    Image = None
    ImageDraw = None
    ImageFont = None


#: 当前配色模式（由调用方 `set_mode()` 设置；画每张卡前都会重新应用一次）
_MODE = "auto"


def set_mode(mode: str = "auto") -> None:
    """设置日间/夜间（"auto" | "day" | "night"，也认中文）；下次画图时生效。"""
    global _MODE
    _MODE = str(mode or "auto")


def _apply_theme() -> None:
    """按 cardstyle 的配色重绑本模块的颜色常量；cardstyle 不在就保持原样（不报错）。"""
    try:
        import cardstyle as cs
        th = cs.theme(_MODE)
    except Exception:  # noqa: BLE001
        return
    mapping = {
        "BG": th["bg"], "CARD": th["card"], "FG": th["fg"], "INK": th["fg"],
        "DIM": th["dim"], "SUB": th["dim"], "ACCENT": th["accent"],
        "LINE": th["line"], "GREEN": th["ok"], "RED": th["bad"],
        "WARN": th["warn"], "PILL": th["pill_bg"],
    }
    g = globals()
    for k, v in mapping.items():
        if k in g:
            g[k] = v


W = 900
PAD = 32
BG = (24, 26, 32)
CARD = (34, 37, 45)
FG = (232, 236, 244)
DIM = (150, 158, 172)
ACCENT = (90, 160, 255)
GREEN = (80, 200, 130)
RED = (235, 105, 105)
FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/System/Library/Fonts/PingFang.ttc",
]


def available() -> bool:
    return Image is not None and any(os.path.exists(p) for p in FONT_CANDIDATES)


def _font(size: int, bold: bool = False):
    for p in FONT_CANDIDATES:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:  # noqa: BLE001
                continue
    return ImageFont.load_default()


def _wrap(draw, text: str, font, max_w: int) -> list:
    lines, cur = [], ""
    for ch in text:
        if ch == "\n":
            lines.append(cur)
            cur = ""
            continue
        if draw.textlength(cur + ch, font=font) > max_w:
            lines.append(cur)
            cur = ch
        else:
            cur += ch
    if cur:
        lines.append(cur)
    return lines


def _fmt_num(n: int) -> str:
    if n is None or n < 0:
        return "接口未提供"
    return "{:,}".format(n)


def _bar(draw, x, y, w, h, pct: float, color=GREEN):
    draw.rounded_rectangle([x, y, x + w, y + h], radius=h // 2, fill=(52, 56, 66))
    fill_w = max(0, min(w, int(w * pct / 100.0)))
    if fill_w > 2:
        draw.rounded_rectangle([x, y, x + fill_w, y + h], radius=h // 2, fill=color)


def render_feed(info, out_dir: str) -> Optional[str]:
    _apply_theme()   # 日间/夜间配色在每次画图前重新应用
    if not available():
        return None
    try:
        f_title = _font(34, True)
        f_body = _font(24)
        f_small = _font(20)
        tmp = Image.new("RGB", (W, 10), BG)
        d = ImageDraw.Draw(tmp)
        title_lines = _wrap(d, info.title, f_title, W - PAD * 2)
        body = (info.content or "").strip()
        # 短帖的正文就等于标题，重复画一遍没有意义
        content_lines = [] if body == (info.content or "").strip() and body.startswith(info.title.rstrip("…")) else _wrap(d, body[:220], f_body, W - PAD * 2)[:6]

        h = PAD + 44 + len(title_lines) * 44 + 10 + len(content_lines) * 34 + 200 + 46 + PAD
        img = Image.new("RGB", (W, h), BG)
        draw = ImageDraw.Draw(img)

        # 顶部标题
        draw.text((PAD, PAD), "狐友帖子解析", font=f_title, fill=FG)
        y = PAD + 48
        for line in title_lines:
            draw.text((PAD, y), line, font=f_title, fill=FG)
            y += 44

        y += 6
        for line in content_lines:
            draw.text((PAD, y), line, font=f_body, fill=DIM)
            y += 34

        y += 12
        # 数据卡
        draw.rounded_rectangle([PAD, y, W - PAD, y + 150], radius=16, fill=CARD)
        rows = [
            ("作者", info.author or "未知"),
            ("浏览量", _fmt_num(info.views)),
            ("评论", _fmt_num(info.comments)),
        ]
        ry = y + 16
        for k, v in rows:
            draw.text((PAD + 20, ry), k, font=f_small, fill=DIM)
            draw.text((PAD + 200, ry), str(v), font=f_body, fill=FG)
            ry += 40

        y += 170
        pub = time.strftime("%Y-%m-%d %H:%M", time.localtime(info.publish_ts / 1000)) if info.publish_ts else "未知"
        tail = "圈子：%s　发布：%s　地区：%s" % (info.circle or "—", pub, info.region or "—")
        for line in _wrap(draw, tail, f_small, W - PAD * 2)[:2]:
            draw.text((PAD, y), line, font=f_small, fill=DIM)
            y += 28
        draw.text((PAD, y + 6), "feedId " + info.feed_id, font=f_small, fill=(110, 118, 132))

        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, "huyou_feed_%s_%d.png" % (info.feed_id, int(time.time())))
        img.save(path)
        return path
    except Exception:  # noqa: BLE001
        return None


STATUS_STYLE = {
    "running": ("进行中", ACCENT),
    "done": ("已完成", GREEN),
    "stopped": ("已停止", DIM),
    "cancelled": ("已取消", (200, 170, 90)),
    "failed": ("失败", RED),
}


def _clip(draw, text: str, font, max_w: int) -> str:
    """超宽就截断加省略号（不缩放字号，和 App 那边「放不下就丢字，不缩字号」一个口径）。"""
    text = text or ""
    if draw.textlength(text, font=font) <= max_w:
        return text
    cur = ""
    for ch in text:
        if draw.textlength(cur + ch + "…", font=font) > max_w:
            break
        cur += ch
    return (cur + "…") if cur else "…"


def _task_extra_lines(t, detail: bool) -> list:
    """一条任务在卡片上的「附加行」，回 [(文字, 颜色), …]。数量决定卡片高度。"""
    out = []
    mode = getattr(t, "mode", "adb")
    batch_mode = mode == "proto" and max(1, getattr(t, "batch", 1)) > 1
    # 批量模式第四行只放「速度 + 已发/上报」，时间挪到这一行（一行塞不下会被截断）
    if batch_mode:
        out.append(("已用 %s%s" % (
            _human(t.elapsed()),
            ("　剩余约 %s" % _human(max(1.0, t.eta_seconds()))) if t.status == "running" else ""), DIM))
    # 实测吞吐（有数据才说，不拿计划速度冒充实际速度）
    if detail and t.done > 0:
        # 发送耗时优先：finished 的 elapsed 里含着 20~25 秒等落账的时间，拿它算会严重低估
        send_s = getattr(t, "send_seconds", 0.0) or 0.0
        el = send_s if (send_s > 0 and t.status != "running") else t.elapsed()
        if el >= 0.1:
            plan = (1.0 if mode == "proto" else 1.9) / max(0.05, getattr(t, "gap", 1.0) or 1.0)
            if batch_mode:
                plan *= max(1, getattr(t, "batch", 1)) * max(1, getattr(t, "workers", 1))
                out.append(("实测 %.1f 条/秒（理论上限 %.0f）" % (t.done / el, plan), DIM))
            else:
                out.append(("实测 %.2f 浏览/秒（计划 %.2f）" % (t.done / el, plan), DIM))
    if detail or t.note or getattr(t, "error", ""):
        if t.status == "running":
            base = t.last_update or t.started_at
            age = max(0, time.time() - base)
            if t.stalled():
                out.append(("注意：已经 %s没有新进展，可能被限流了" % _human(age), RED))
            else:
                out.append(("最近一次进展：%s前" % _human(age), DIM))
    if getattr(t, "note", ""):
        out.append(("备注：%s" % t.note, DIM))
    if getattr(t, "error", ""):
        out.append(("错误：%s" % t.error, RED))
    return out


def render_status(tasks, out_dir: str, detail: bool = False,
                  title: str = "刷取状态") -> Optional[str]:
    """刷取状态卡：一条任务一块，块里有 id、帖子标题、feedId、进度、速度与用时。

    detail=True（单条查询、「任务结束」时用）：多给实测吞吐与「最近一次进展」。
    """
    _apply_theme()   # 日间/夜间配色在每次画图前重新应用
    if not available():
        return None
    try:
        f_head = _font(34, True)
        f_id = _font(26, True)
        f_name = _font(24, True)
        f_body = _font(21)
        f_small = _font(19)
        head_h = 100
        running = sum(1 for t in tasks if t.status == "running")
        done_n = sum(1 for t in tasks if t.status == "done")

        plans = [(t, _task_extra_lines(t, detail)) for t in tasks]
        block_hs = [158 + 24 * len(extra) + 14 for _, extra in plans]
        h = head_h + (sum(block_hs) if plans else 90) + PAD
        img = Image.new("RGB", (W, h), BG)
        draw = ImageDraw.Draw(img)

        draw.text((PAD, 24), title, font=f_head, fill=FG)
        summary = "共 %d 个" % len(tasks) if tasks else "还没有任务"
        if tasks:
            summary += "　进行中 %d　已完成 %d" % (running, done_n)
        draw.text((W - PAD - draw.textlength(summary, font=f_body) - 4, 36),
                  summary, font=f_body, fill=DIM)

        y = head_h
        if not plans:
            draw.text((PAD, y + 6), "用 /刷浏览 <链接> -n 100 开一个，例如：",
                      font=f_body, fill=DIM)
            draw.text((PAD, y + 40), "/刷浏览 1488948885018852480 -n 100 高速", font=f_body, fill=FG)
        for t, extra in plans:
            bh = 158 + 24 * len(extra) + 14
            draw.rounded_rectangle([PAD, y, W - PAD, y + bh - 14], radius=16, fill=CARD)

            st_txt, st_color = STATUS_STYLE.get(t.status, (t.status, DIM))
            draw.text((W - PAD - draw.textlength(st_txt, font=f_body) - 18, y + 16),
                      st_txt, font=f_body, fill=st_color)

            # 第一行：短 id + 帖子标题（超宽截断，不压到状态字上）
            tid = getattr(t, "task_id", "") or "—"
            draw.text((PAD + 18, y + 12), tid, font=f_id, fill=ACCENT)
            id_w = draw.textlength(tid, font=f_id) + 10
            name_w = W - PAD * 2 - 36 - id_w - 110
            draw.text((PAD + 18 + id_w, y + 14),
                      _clip(draw, t.title or t.feed_id, f_name, int(name_w)),
                      font=f_name, fill=FG)

            # 第二行：feedId（哪条任务靠它对齐）
            draw.text((PAD + 18, y + 48), "feedId %s" % t.feed_id, font=f_small, fill=DIM)

            # 第三行：浏览起止 + 已刷/目标（读不到初始曝光时不许把 -1 画出来；超额照实写）
            if t.start_views < 0:
                draw.text((PAD + 18, y + 74),
                          "浏览 未知（接口没回 exposureCount）　目标 +%d" % t.target_views,
                          font=f_body, fill=FG)
                _bar(draw, PAD + 18, y + 108, W - PAD * 2 - 36, 14, 0, DIM)
            else:
                if t.done > t.target_views:
                    prog = "已刷 %d / 目标 +%d（超额 %d 条）" % (
                        t.done, t.target_views, t.done - t.target_views)
                else:
                    prog = "已刷 %d / 目标 +%d（%.1f%%）" % (t.done, t.target_views, t.percent)
                draw.text((PAD + 18, y + 74),
                          "浏览 %d → %d　%s" % (t.start_views, t.current_views, prog),
                          font=f_body, fill=FG)
                _bar(draw, PAD + 18, y + 108, W - PAD * 2 - 36, 14, t.percent, st_color)

            # 第四行：速度 + 已发（批量模式把「请求数 / 上报条数」都写出来，时间在附加行里）
            unit = "发请求" if mode_proto(t) else "打开"
            if mode_proto(t) and max(1, getattr(t, "batch", 1)) > 1:
                line4 = "速度 %s　已发 %d 个请求（上报 %d 条）" % (
                    t.speed_text(), getattr(t, "sent", 0) or t.opens, getattr(t, "pushed", 0))
            else:
                line4 = "速度 %s　已%s %d 次　已用 %s%s" % (
                    t.speed_text(), unit, getattr(t, "sent", 0) or t.opens, _human(t.elapsed()),
                    ("　剩余约 %s" % _human(max(1.0, t.eta_seconds()))) if t.status == "running" else "")
            draw.text((PAD + 18, y + 130), _clip(draw, line4, f_small, W - PAD * 2 - 36),
                      font=f_small, fill=DIM)

            ey = y + 156
            for text, color in extra:
                draw.text((PAD + 18, ey), _clip(draw, text, f_small, W - PAD * 2 - 36),
                          font=f_small, fill=color)
                ey += 24
            y += bh

        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, "huyou_status_%d.png" % int(time.time() * 1000))
        img.save(path)
        return path
    except Exception:  # noqa: BLE001
        return None


def mode_proto(t) -> bool:
    return getattr(t, "mode", "adb") == "proto"


def render_tasks(tasks, out_dir: str) -> Optional[str]:
    """老接口（`/刷取任务`）：等价于一张不分详情的状态卡。"""
    _apply_theme()   # 日间/夜间配色在每次画图前重新应用
    return render_status(tasks, out_dir, detail=False, title="刷取任务")


def _human(seconds: float) -> str:
    s = int(max(0, seconds))
    if s < 60:
        return "%d 秒" % s
    m, s = divmod(s, 60)
    if m < 60:
        return "%d 分" % m
    h, m = divmod(m, 60)
    return "%d 时 %02d 分" % (h, m)
