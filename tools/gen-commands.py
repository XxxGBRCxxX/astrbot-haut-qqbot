#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从插件源码生成《指令总表》。

    python tools/gen-commands.py            # 写到 astrbot/指令总表.md
    python tools/gen-commands.py --check    # 只比对，不写（CI/自检用）

为什么要生成：手工表一次只写到 27 条 / 5 个插件，后来加了 haut_ai、haut_jwc、
haut_services 和三个可选插件，表就再也没跟上了。`/HAUT 检查` 能对账，但那是
装上去以后才能用；这张表是**给还没装的人看的**，必须先准。

识别口径（宁可少列，也不编）：
  · `@filter.command("名字")` 后面的 `async def xxx(...)`；
  · 参数里出现 `GreedyStr` 的标「收整段剩余文本」；
  · docstring 第一行当说明；没有就留空（不猜）。
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGINS = ROOT / "astrbot" / "plugins"
OPTIONAL = ROOT / "astrbot" / "optional-plugins"
OUT = ROOT / "astrbot" / "指令总表.md"

CMD_RE = re.compile(r'@filter\.command\(\s*"([^"]+)"')
DEF_RE = re.compile(r'async def\s+(\w+)\s*\(([^)]*)\)')
DOC_RE = re.compile(r'"""(.*?)"""', re.S)


def metadata(d: Path) -> dict:
    f = d / "metadata.yaml"
    out = {}
    if not f.exists():
        return out
    for line in f.read_text(encoding="utf-8").splitlines():
        m = re.match(r"\s*(\w+)\s*:\s*(.+?)\s*$", line)
        if m and not line.lstrip().startswith("#"):
            out[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return out


def commands_of(path: Path):
    src = path.read_text(encoding="utf-8")
    out = []
    for m in CMD_RE.finditer(src):
        name = m.group(1)
        tail = src[m.end(): m.end() + 1200]
        d = DEF_RE.search(tail)
        if not d:
            continue
        args = d.group(2)
        # 去掉 self / event
        params = [a.strip() for a in args.split(",")]
        params = [p for p in params if p and p not in ("self", "event", "AstrMessageEvent")]
        greedy = any("GreedyStr" in p for p in params)
        # docstring：必须是「def 行之后、下一个 def 之前」的第一段三引号文本，
        # 否则会把隔壁函数的说明贴过来（以前出现过 `/洗衣房` 写成「取命令名之后的全部参数」）
        after = tail[d.end():]
        stop = len(after)
        for marker in ("\n    async def ", "\n    def ", "\n    @filter."):
            k = after.find(marker)
            if 0 <= k < stop:
                stop = k
        head = after[:stop]
        dm = DOC_RE.search(head)
        doc = ""
        if dm and dm.start() < 200:
            body = dm.group(1).strip()
            doc = body.splitlines()[0].strip() if body else ""
        out.append({"cmd": name, "greedy": greedy, "doc": doc, "handler": d.group(1)})
    return out


def scan(dir_: Path, optional: bool):
    rows = []
    if not dir_.exists():
        return rows
    for d in sorted(dir_.iterdir()):
        main = d / "main.py"
        if not main.exists():
            continue
        meta = metadata(d)
        cmds = commands_of(main)
        if not cmds:
            continue
        rows.append({
            "dir": d.name,
            "name": meta.get("name") or d.name,
            "version": meta.get("version") or meta.get("ver") or "",
            "desc": meta.get("desc") or meta.get("description") or "",
            "optional": optional,
            "commands": cmds,
        })
    return rows


def build():
    plugins = scan(PLUGINS, False)
    optional = scan(OPTIONAL, True)
    rows = plugins + optional
    # 源码没写 docstring 的，用 tools/command_docs.json 里人工补的一句（写不准的留空，不编）
    docs = {}
    f = ROOT / "tools" / "command_docs.json"
    if f.exists():
        try:
            docs = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            docs = {}
    for p in rows:
        table = docs.get(p["dir"]) or {}
        for c in p["commands"]:
            if not c["doc"]:
                c["doc"] = str(table.get(c["cmd"], "") or "")
    # 重名：同一条命令被两个插件注册（装一起会互相抢或双回）
    seen = {}
    for p in rows:
        for c in p["commands"]:
            seen.setdefault(c["cmd"], []).append(p["dir"])
    dup = {k: v for k, v in seen.items() if len(v) > 1}
    total = sum(len(p["commands"]) for p in rows)
    lines = []
    lines.append("# 指令总表（%d 条命令 · %d 个插件）" % (total, len(rows)))
    lines.append("")
    lines.append("> 本文件由 `tools/gen-commands.py` 从源码生成，**不要手改**（改完代码重跑一次）。")
    lines.append("> 口径：`@filter.command(\"名字\")` + 紧跟的 `async def`；说明取 docstring 第一行，")
    lines.append("> 源码没写 docstring 的用 `tools/command_docs.json` 里人工补的那一句（都没有就留空）。")
    lines.append("> 标「整段」的表示该命令用 `GreedyStr` 收剩余全部文本（多词参数不会只拿到第一个词）。")
    lines.append("> AstrBot 两种写法都认：带 `/` 前缀，或直接发中文命令名。")
    lines.append("")
    if dup:
        lines.append("## ⚠ 命令重名（同时装会双回 / 互相抢）")
        lines.append("")
        for k, v in sorted(dup.items()):
            lines.append("- `/%s` —— %s" % (k, "、".join(v)))
        lines.append("")
    idx = 0
    for group, group_rows in (("内置插件", plugins), ("可选插件（按需启用）", optional)):
        if not group_rows:
            continue
        lines.append("## %s" % group)
        lines.append("")
        for p in group_rows:
            idx += 1
            ver = ""
            if p["version"]:
                v = str(p["version"]).strip()
                ver = " v" + (v[1:] if v.lower().startswith("v") else v)
            lines.append("### %d. %s `%s`%s" % (idx, p["name"], p["dir"], ver))
            if p["desc"]:
                lines.append("")
                lines.append(p["desc"])
            lines.append("")
            lines.append("| 命令 | 参数 | 说明 |")
            lines.append("|---|---|---|")
            for c in p["commands"]:
                lines.append("| `/%s` | %s | %s |" % (
                    c["cmd"], "整段" if c["greedy"] else "—", c["doc"] or ""))
            lines.append("")
    return "\n".join(lines).rstrip() + "\n", total


def main() -> int:
    text, total = build()
    if "--check" in sys.argv:
        old = OUT.read_text(encoding="utf-8") if OUT.exists() else ""
        if old.strip() == text.strip():
            print("指令总表是最新的（%d 条）" % total)
            return 0
        print("指令总表已过期：重跑 python tools/gen-commands.py")
        return 1
    OUT.write_text(text, encoding="utf-8")
    print("已写：%s（%d 条命令）" % (OUT, total))
    return 0


if __name__ == "__main__":
    sys.exit(main())
