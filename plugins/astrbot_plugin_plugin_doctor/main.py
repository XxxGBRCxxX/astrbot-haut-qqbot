"""插件体检与管理（只读为主，不改别人的代码）。

为什么需要它：AstrBot 的插件页能装、能停，但**看不出「为什么不行」**。
最典型的一次事故：内置指令插件占了 `/help`，我们自己的插件也注册 `/help`，
结果群里永远只回框架那一串英文命令 —— 从界面上完全看不出是「命令重名」。
这个插件就是把这类问题查出来：

  /插件          概览：几个插件、几个命令、谁最占地方
  /插件列表       逐个列出 名称 / 版本 / 作者 / 命令数
  /插件详情 <词>   看某个插件的 metadata、目录大小、注册了哪些命令
  /插件体检       ① 命令重名 ② metadata 缺字段 ③ 顶层 import 找不到 ④ 目录异常大
  /插件备份       把 data/plugins 打成 zip（排除 __pycache__ 与 data 里的缓存）
  /插件清单       导出 Markdown 清单到 data/（写文档、交接用）

边界：**只读**。不启停插件、不改配置、不删文件 —— 那些该在 WebUI 里做，
机器人手里有写权限反而危险。
"""

import json
import re
import time
import zipfile
from datetime import datetime
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

PLUGIN_DIR = Path(__file__).parent
DATA_ROOT = PLUGIN_DIR.parents[1]            # .../data
PLUGINS_ROOT = DATA_ROOT / "plugins"
PERM_FILE = DATA_ROOT / "haut_perm.json"
EXPORT_DIR = DATA_ROOT / "exports"

CMD_RE = re.compile(r'@filter\.(?:command|command_group)\(\s*"([^"]+)"')
REGEX_RE = re.compile(r'@filter\.regex\(\s*r?"([^"]+)"')
IMPORT_RE = re.compile(r"^\s*(?:from\s+([A-Za-z_][\w.]*)\s+import|import\s+([A-Za-z_][\w.]*(?:\s*,\s*[A-Za-z_][\w.]*)*))", re.M)
START_TS = time.time()

STDLIB_HINT = {
    "os", "sys", "re", "json", "time", "math", "random", "asyncio", "pathlib", "datetime",
    "typing", "collections", "itertools", "functools", "sqlite3", "hashlib", "base64",
    "subprocess", "shutil", "zipfile", "tempfile", "logging", "threading", "uuid",
    "html", "urllib", "socket", "struct", "zlib", "csv", "io", "glob", "copy", "enum",
    "dataclasses", "textwrap", "traceback", "warnings", "string", "binascii", "platform",
}


# ── 纯函数（可单测）
def parse_metadata(text: str) -> dict:
    """metadata.yaml 只取顶层 key: value，够用且不依赖 pyyaml。"""
    out = {}
    for line in (text or "").lstrip("\ufeff").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line[0] in " \t":
            continue
        if ":" in line:
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def scan_commands(source: str):
    return [m.group(1) for m in CMD_RE.finditer(source or "")]


def scan_regexes(source: str):
    return [m.group(1) for m in REGEX_RE.finditer(source or "")]


def top_level_imports(source: str):
    """只认顶格（无缩进）的 import —— 函数内的延迟 import 不算缺失。"""
    roots = set()
    for m in IMPORT_RE.finditer(source or ""):
        raw = m.group(1) or m.group(2) or ""
        for part in raw.split(","):
            root = part.strip().split(".")[0].split(" ")[0]
            if root and root.isidentifier() and not root.startswith("astrbot"):
                roots.add(root)
    return roots


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%.0f%s" % (n, unit)) if unit == "B" else ("%.1f%s" % (n, unit))
        n /= 1024.0
    return "%d B" % n


def dir_size(path: Path) -> int:
    total = 0
    try:
        for p in path.rglob("*"):
            if p.is_file() and "__pycache__" not in p.parts:
                total += p.stat().st_size
    except Exception:
        pass
    return total


def _card_renderer():
    """按文件路径加载教务助手的 haut_card（绕开 sys.modules 缓存），拿不到回 None。"""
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


def collect(root: Path):
    """扫一遍 plugins 目录，返回每个插件的信息。"""
    items = []
    if not root.exists():
        return items
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name.startswith("."):
            continue
        meta_file = d / "metadata.yaml"
        meta = parse_metadata(meta_file.read_text(encoding="utf-8", errors="ignore")) if meta_file.exists() else {}
        cmds, regexes, imports, has_main = [], [], set(), False
        main_py = d / "main.py"
        if main_py.exists():
            has_main = True
            imports = top_level_imports(main_py.read_text(encoding="utf-8", errors="ignore"))
        # 商店插件的命令可能写在别的 .py 里，整目录都扫（排除 __pycache__）
        for py in sorted(d.rglob("*.py")):
            if "__pycache__" in py.parts:
                continue
            try:
                src = py.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            for c in scan_commands(src):
                if c not in cmds:
                    cmds.append(c)
            for r in scan_regexes(src):
                if r not in regexes:
                    regexes.append(r)
        items.append({
            "dir": d.name,
            "name": meta.get("name") or d.name,
            "display": meta.get("display_name") or meta.get("name") or d.name,
            "version": meta.get("version") or "-",
            "desc": (meta.get("desc") or "").replace("\n", " ")[:90],
            "author": meta.get("author") or "-",
            "commands": cmds,
            "regexes": regexes,
            "imports": imports,
            "has_main": has_main,
            "meta_keys": set(meta.keys()),
            "size": dir_size(d),
        })
    return items


def find_duplicate_commands(items):
    """命令重名 → {命令: [插件名, ...]}，只留冲突的。"""
    table = {}
    for it in items:
        for c in it["commands"]:
            table.setdefault(c, []).append(it["display"])
    return {c: names for c, names in table.items() if len(names) > 1}


def missing_imports(items):
    """尝试 import 顶层依赖，找不到的列出来。"""
    import importlib.util

    bad = {}
    for it in items:
        for mod in sorted(it["imports"]):
            if mod in STDLIB_HINT or mod in ("PIL",):  # PIL 单独判
                if mod == "PIL" and importlib.util.find_spec("PIL") is None:
                    bad.setdefault(it["display"], []).append("PIL(Pillow)")
                continue
            try:
                if importlib.util.find_spec(mod) is None:
                    bad.setdefault(it["display"], []).append(mod)
            except Exception:
                bad.setdefault(it["display"], []).append(mod)
    return bad


def metadata_problems(items):
    problems = []
    need = ("name", "version", "author", "desc")
    for it in items:
        lack = [k for k in need if k not in it["meta_keys"]]
        if not it["has_main"]:
            problems.append("%s：没有 main.py" % it["display"])
        if lack:
            problems.append("%s：metadata 缺 %s" % (it["display"], "、".join(lack)))
    return problems


def astrbot_version() -> str:
    # ① 包属性 ② 已安装发行版元数据 ③ 容器里的 pyproject
    try:
        import astrbot

        for attr in ("__version__", "VERSION", "version"):
            v = getattr(astrbot, attr, None)
            if v:
                return str(v)
    except Exception:
        pass
    try:
        from importlib.metadata import version as dist_version

        for name in ("astrbot", "AstrBot"):
            try:
                return dist_version(name)
            except Exception:
                continue
    except Exception:
        pass
    for cand in ("pyproject.toml", "../pyproject.toml", "/AstrBot/pyproject.toml"):
        p = (DATA_ROOT / cand).resolve() if not cand.startswith("/") else Path(cand)
        try:
            if p.exists():
                for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.strip().startswith("version") and "=" in line:
                        return line.split("=", 1)[1].strip().strip('"').strip("'")
        except Exception:
            continue
    return "读不到（不影响使用）"


def proc_stats() -> str:
    """内存占用：psutil → /proc/self/statm → resource。都没有就直说。"""
    try:
        import os

        import psutil

        return "%.0f MB" % (psutil.Process(os.getpid()).memory_info().rss / 1024 / 1024)
    except Exception:
        pass
    try:
        import os

        pages = os.sysconf("SC_PAGE_SIZE")
        with open("/proc/self/statm", "r") as f:
            rss = int(f.read().split()[1])
        return "%.0f MB" % (rss * pages / 1024 / 1024)
    except Exception:
        pass
    try:
        import resource  # noqa

        return "%.0f MB（峰值）" % (resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024)
    except Exception:
        return "读不到"

LOG_CANDIDATES = ["astrbot.log", "logs/astrbot.log", "log/astrbot.log", "data/astrbot.log"]


def tail_log(n: int = 20) -> str:
    for name in LOG_CANDIDATES:
        p = DATA_ROOT / name
        if p.exists():
            try:
                lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()
                return "日志：%s\n" % p + "\n".join(lines[-n:])
            except Exception:
                continue
    return ("找不到日志文件（试过 %s）。AstrBot 默认把日志打到标准输出，"
            "看日志请在雨云控制台的「日志」页看。" % "、".join(LOG_CANDIDATES))

def match_plugins(items, arg: str):
    """按「序号（1 起）」或「名字片段」挑插件；挑不到回空列表。"""
    a = (arg or "").strip()
    if not a:
        return []
    if a.isdigit():
        i = int(a)
        return [items[i - 1]] if 1 <= i <= len(items) else []
    low = a.lower()
    return [it for it in items if low in it["dir"].lower() or low in it["display"].lower()]


def is_admin(event, extra: list) -> bool:
    uid = ""
    fn = getattr(event, "get_sender_id", None)
    if callable(fn):
        try:
            uid = str(fn() or "")
        except Exception:
            uid = ""
    if uid and uid in [str(x) for x in extra]:
        return True
    try:
        if PERM_FILE.exists():
            data = json.loads(PERM_FILE.read_text(encoding="utf-8"))
            if uid and uid in [str(x) for x in (data.get("owners") or [])]:
                return True
            gid = ""
            fn3 = getattr(event, "get_group_id", None)
            if callable(fn3):
                try:
                    gid = str(fn3() or "")
                except Exception:
                    gid = ""
            admins = (data.get("admins") or {}).get(gid) or []
            if uid and uid in [str(x) for x in admins]:
                return True
    except Exception:
        pass
    sender = getattr(getattr(event, "message_obj", None), "sender", None)
    if str(getattr(sender, "role", "") or "").lower() in ("admin", "owner"):
        return True
    fn2 = getattr(event, "is_admin", None)
    if callable(fn2):
        try:
            return bool(fn2())
        except Exception:
            return False
    return False


@register("astrbot_plugin_plugin_doctor", "HAUT Vibe Coding Group.", "插件管理 + 机器人状态（只读）", "1.5.0")
class PluginDoctor(Star):
    def __init__(self, context: Context, config=None, *args, **kwargs):
        super().__init__(context)
        self.config = config if isinstance(config, dict) else {}
        self.admins = self.config.get("admin_qq") or []
        logger.info("[plugin_doctor] 插件目录：%s（%d 个插件）"
                    % (PLUGINS_ROOT, len(collect(PLUGINS_ROOT))))

    @filter.command("全部指令")
    async def all_commands(self, event: AstrMessageEvent, keyword: str = ""):
        items = collect(PLUGINS_ROOT)
        kw = (keyword or "").strip().lower()
        dup = find_duplicate_commands(items)
        lines = []
        shown = 0
        for idx, it in enumerate(items, 1):   # 与 /插件列表 同一顺序，序号才对得上
            cmds = [c for c in it["commands"] if not kw or kw in c.lower()]
            if not cmds:
                continue
            shown += len(cmds)
            lines.append("▍%d. %s %s（%d 条）" % (idx, it["display"], it["version"], len(cmds)))
            cap = len(cmds) if kw else 12
            for c in cmds[:cap]:
                flag = "  ⚠️重名" if c in dup else ""
                lines.append("  /%s%s" % (c, flag))
            if len(cmds) > cap:
                lines.append("  …还有 %d 条（发 /指令 %d 看全）" % (len(cmds) - cap, idx))
        if not lines:
            yield event.plain_result("没有匹配「%s」的命令。" % keyword if keyword else "没扫到命令。")
            return
        head = "全部插件指令 · %d 个插件 / %d 条命令" % (
            len(items), sum(len(i["commands"]) for i in items))
        if kw:
            head += "（筛「%s」）" % keyword

        # 先试「文字图片」
        hc = _card_renderer()
        if hc is not None:
            sections = []
            for idx, it in enumerate(items, 1):
                cmds = [c for c in it["commands"] if not kw or kw in c.lower()]
                if not cmds:
                    continue
                cap = len(cmds) if kw else 12
                sections.append(("%d. %s %s（%d 条）" % (idx, it["display"], it["version"], len(cmds)),
                                 [("/" + c + ("  ⚠️重名" if c in dup else ""), "") for c in cmds[:cap]]))
            try:
                img = hc.render_sections(head, sections,
                                         footer="发 /指令 <序号> 只看一个插件；⚠️ 表示与其他插件重名")
            except Exception as e:
                img = None
                logger.info("[doctor] 画指令图失败：%s" % type(e).__name__)
            if img is not None:
                yield event.image_result(str(img))
                return

        body = "\n".join(lines)
        body += "\n\n/插件列表 看插件序号　/指令 <序号或名字> 只看一个插件"
        yield event.plain_result("【" + head + "】\n\n" + body)

    @filter.command("指令查")
    async def find_command(self, event: AstrMessageEvent, keyword: str = ""):
        kw = (keyword or "").strip().lower()
        if not kw:
            yield event.plain_result("用法：/指令查 课表")
            return
        items = collect(PLUGINS_ROOT)
        hits = []
        for it in items:
            for c in it["commands"]:
                if kw in c.lower():
                    hits.append((c, it["display"], it["version"]))
        if not hits:
            yield event.plain_result("没有命令包含「%s」。" % keyword)
            return
        dup = find_duplicate_commands(items)
        lines = ["【命令反查】「%s」命中 %d 条：" % (keyword, len(hits))]
        for c, name, ver in hits:
            lines.append("  /%s ← %s %s%s" % (c, name, ver, "  ⚠️重名" if c in dup else ""))
        yield event.plain_result("\n".join(lines))

    @filter.command("机器人")
    async def bot_status(self, event: AstrMessageEvent, action: str = ""):
        act = (action or "").strip()
        if act == "日志":
            yield event.plain_result(tail_log(20))
            return

        items = collect(PLUGINS_ROOT)
        up = max(0, int(time.time() - START_TS))
        h, m = up // 3600, (up % 3600) // 60
        dup = find_duplicate_commands(items)
        total_cmds = sum(len(i["commands"]) for i in items)
        data_size = dir_size(DATA_ROOT)
        lines = [
            "【机器人状态】",
            "AstrBot 版本：%s" % astrbot_version(),
            "本插件已加载：%d 小时 %d 分钟" % (h, m),
            "插件 %d 个，注册命令 %d 条" % (len(items), total_cmds),
            "data 目录：%s" % human_size(data_size),
            "本进程内存：%s" % proc_stats(),
        ]
        if dup:
            lines.append("⚠️ 命令重名 %d 处（发 /插件 看详情）" % len(dup))
        else:
            lines.append("✅ 命令无重名")
        lines.append("")
        lines.append("/全部指令 看所有命令；/机器人 日志 看尾部日志（若日志落文件）")
        yield event.plain_result("\n".join(lines))
    @filter.command("插件")
    async def overview(self, event: AstrMessageEvent):
        items = collect(PLUGINS_ROOT)
        if not items:
            yield event.plain_result("没扫到插件目录：%s" % PLUGINS_ROOT)
            return
        total_cmds = sum(len(i["commands"]) for i in items)
        total_size = sum(i["size"] for i in items)
        dup = find_duplicate_commands(items)
        biggest = sorted(items, key=lambda i: -i["size"])[:3]
        lines = [
            "【插件概览】%d 个插件，共注册 %d 条命令，占 %s" % (len(items), total_cmds, human_size(total_size)),
            "最占地方：%s" % "、".join("%s %s" % (b["display"], human_size(b["size"])) for b in biggest),
        ]
        if dup:
            lines.append("")
            lines.append("⚠️ 命令重名 %d 处（多半就是「命令没反应」的原因）：" % len(dup))
            for c, names in list(dup.items())[:6]:
                lines.append("  /%s ← %s" % (c, "、".join(names)))
        else:
            lines.append("✅ 没有命令重名")
        lines.append("")
        lines.append("细看：/插件列表　/指令 <序号或名字>　/全部指令　/插件详情 <词>")
        lines.append("体检/备份/清单：/插件体检、/插件备份、/插件清单")
        yield event.plain_result("\n".join(lines))

    @filter.command("插件列表")
    async def list_plugins(self, event: AstrMessageEvent):
        items = collect(PLUGINS_ROOT)
        total_cmds = sum(len(i["commands"]) for i in items)
        lines = ["【插件列表】%d 个插件，共 %d 条命令" % (len(items), total_cmds), ""]
        for i, it in enumerate(items, 1):
            lines.append("%2d. %s" % (i, it["display"]))
            lines.append("     %s　%d 条命令　%s　%s" % (
                it["version"], len(it["commands"]), human_size(it["size"]), it["dir"]))
        lines.append("")
        lines.append("看某个插件的全部指令：/指令 <序号 或 名字>")
        lines.append("看全部指令（分组）：/全部指令")
        yield event.plain_result("\n".join(lines))

    @filter.command("指令")
    async def one_plugin_commands(self, event: AstrMessageEvent, arg: str = ""):
        """按插件列出全部指令：/指令 5 或 /指令 校园"""
        items = collect(PLUGINS_ROOT)
        if not (arg or "").strip():
            yield event.plain_result(
                "用法：/指令 <序号 或 名字片段>\n"
                "先用 /插件列表 看序号（例如 /指令 3）。"
            )
            return
        picked = match_plugins(items, arg)
        if not picked:
            yield event.plain_result("没找到「%s」对应的插件。/插件列表 看序号。" % arg)
            return
        it = picked[0]
        lines = ["【%s】%s · %d 条命令" % (it["display"], it["version"], len(it["commands"]))]
        if not it["commands"]:
            lines.append("  （这个插件没有注册 @filter.command 命令）")
        for c in it["commands"]:
            lines.append("  /%s" % c)
        if it["regexes"]:
            lines.append("")
            lines.append("另外有 %d 条正则触发（不是命令，按消息内容匹配）" % len(it["regexes"]))
        lines.append("")
        lines.append("目录：plugins/%s　体积：%s" % (it["dir"], human_size(it["size"])))
        yield event.plain_result("\n".join(lines))

    @filter.command("插件详情")
    async def detail(self, event: AstrMessageEvent, keyword: str = ""):
        kw = (keyword or "").strip().lower()
        if not kw:
            yield event.plain_result("用法：/插件详情 校园")
            return
        items = [i for i in collect(PLUGINS_ROOT) if kw in i["dir"].lower() or kw in i["display"].lower()]
        if not items:
            yield event.plain_result("没有匹配「%s」的插件。" % keyword)
            return
        it = items[0]
        lines = [
            "【%s】%s" % (it["display"], it["version"]),
            "目录：plugins/%s" % it["dir"],
            "作者：%s" % it["author"],
            "命令 %d 条：%s" % (len(it["commands"]), "、".join("/" + c for c in it["commands"]) or "（无）"),
        ]
        if it["regexes"]:
            lines.append("正则触发 %d 条" % len(it["regexes"]))
        if it["desc"]:
            lines.append("简介：%s" % it["desc"])
        lines.append("体积：%s" % human_size(it["size"]))
        lack = [k for k in ("name", "version", "author", "desc") if k not in it["meta_keys"]]
        if lack:
            lines.append("⚠️ metadata 缺字段：%s" % "、".join(lack))
        yield event.plain_result("\n".join(lines))

    @filter.command("冲突")
    async def conflicts(self, event: AstrMessageEvent):
        """只看命令冲突（含商店插件），并给出两边所属插件。"""
        items = collect(PLUGINS_ROOT)
        dup = find_duplicate_commands(items)
        if not dup:
            yield event.plain_result("✅ 没有命令冲突（扫了 %d 个插件、%d 条命令）"
                                     % (len(items), sum(len(i["commands"]) for i in items)))
            return
        lines = ["⚠️ 命令冲突 %d 处（同名命令只有一个插件会响应，另一个等于失效）：" % len(dup)]
        for c, names in dup.items():
            lines.append("  /%s" % c)
            lines.append("     冲突方：%s" % "、".join(names))
        lines.append("")
        lines.append("处理：给其中一个插件的命令加前缀（在它的 @filter.command(\"名字\") 里改），")
        lines.append("或在 AstrBot「指令管理」里把不用的那个禁用。")
        yield event.plain_result("\n".join(lines))

    @filter.command("插件体检")
    async def checkup(self, event: AstrMessageEvent):
        if not is_admin(event, self.admins):
            yield event.plain_result("这个命令只有管理员/owner 能用（配置 admin_qq 里加你的 QQ）。")
            return
        items = collect(PLUGINS_ROOT)
        dup = find_duplicate_commands(items)
        bad_imports = missing_imports(items)
        meta_bad = metadata_problems(items)
        huge = [i for i in items if i["size"] > 20 * 1024 * 1024]

        lines = ["【插件体检】共 %d 个插件" % len(items), ""]
        if dup:
            lines.append("① 命令重名 %d 处 —— 重名的命令只会有一个插件响，其余等于失效：" % len(dup))
            for c, names in dup.items():
                lines.append("   /%s ← %s" % (c, "、".join(names)))
                lines.append("      建议：给其中一个加前缀（如 /haut%s），或让另一个插件改名" % c)
        else:
            lines.append("① 命令重名：✅ 没有")

        if bad_imports:
            lines.append("")
            lines.append("② 依赖缺失（这些插件一加载就会报 ImportError）：")
            for name, mods in bad_imports.items():
                lines.append("   %s 缺 %s" % (name, "、".join(mods)))
        else:
            lines.append("② 依赖缺失：✅ 没有（顶层 import 都能找到）")

        if meta_bad:
            lines.append("")
            lines.append("③ metadata 问题：")
            for p in meta_bad[:8]:
                lines.append("   " + p)
        else:
            lines.append("③ metadata：✅ 齐全")

        if huge:
            lines.append("")
            lines.append("④ 体积偏大（>20 MB，注意 data 里是不是堆了缓存）：")
            for h in huge:
                lines.append("   %s %s" % (h["display"], human_size(h["size"])))
        else:
            lines.append("④ 体积：✅ 都正常")

        lines.append("")
        lines.append("（只读检查，不改任何文件；要启停/卸载请去 WebUI 插件页）")
        yield event.plain_result("\n".join(lines))

    @filter.command("插件备份")
    async def backup(self, event: AstrMessageEvent):
        if not is_admin(event, self.admins):
            yield event.plain_result("这个命令只有管理员/owner 能用。")
            return
        EXPORT_DIR.mkdir(parents=True, exist_ok=True)
        out = EXPORT_DIR / ("plugins-%s.zip" % datetime.now().strftime("%Y%m%d-%H%M%S"))
        count = 0
        try:
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
                for d in sorted(PLUGINS_ROOT.iterdir()) if PLUGINS_ROOT.exists() else []:
                    if not d.is_dir():
                        continue
                    for f in d.rglob("*"):
                        if f.is_dir() or "__pycache__" in f.parts:
                            continue
                        if f.suffix in (".pyc", ".pyo", ".tmp", ".log"):
                            continue
                        z.write(f, f.relative_to(DATA_ROOT))
                        count += 1
        except Exception as e:
            logger.warning("[plugin_doctor] 备份失败：%s" % e)
            yield event.plain_result("备份失败：%s" % e)
            return
        yield event.plain_result(
            "已备份 %d 个文件 → %s（%s）\n路径在服务器上，用文件管理或 scp 取走。"
            % (count, out, human_size(out.stat().st_size))
        )

    @filter.command("插件清单")
    async def manifest(self, event: AstrMessageEvent):
        if not is_admin(event, self.admins):
            yield event.plain_result("这个命令只有管理员/owner 能用。")
            return
        items = collect(PLUGINS_ROOT)
        EXPORT_DIR.mkdir(parents=True, exist_ok=True)
        out = EXPORT_DIR / ("plugins-%s.md" % datetime.now().strftime("%Y%m%d-%H%M%S"))
        lines = [
            "# 插件清单",
            "",
            "导出时间：%s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "",
            "| 插件 | 版本 | 作者 | 命令数 | 体积 |",
            "|---|---|---|---|---|",
        ]
        for it in items:
            lines.append("| %s | %s | %s | %d | %s |" % (
                it["display"], it["version"], it["author"], len(it["commands"]), human_size(it["size"])))
        lines.append("")
        lines.append("## 命令明细")
        for it in items:
            lines.append("")
            lines.append("### %s（%s）" % (it["display"], it["version"]))
            lines.append("```")
            lines.append("、".join("/" + c for c in it["commands"]) or "（无命令）")
            lines.append("```")
        out.write_text("\n".join(lines), encoding="utf-8")
        yield event.plain_result("已导出清单 → %s（%d 个插件，%d 条命令）"
                                 % (out, len(items), sum(len(i["commands"]) for i in items)))
