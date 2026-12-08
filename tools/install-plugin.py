#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把插件直接装进 AstrBot 的 `data/plugins/`，**绕开面板上传**。

面板「上传 zip」偶发 `Internal server error`（AstrBot 的安装接口抛的，文件其实已经解压了），
这时候用这个脚本反而稳：拷目录 → 重启 → 完事。

用法
----
    # 装交付目录里的单包
    python tools/install-plugin.py music --plugins-dir /AstrBot/data/plugins --from-zip D:/x/astrbot_plugin_music_request.zip

    # 装本仓库里正在开发的那份源码（直接拷目录，比 zip 更直观）
    python tools/install-plugin.py music --plugins-dir /AstrBot/data/plugins

    # 已经装过、想覆盖（旧的会改名 .bak-时间戳 留着）
    python tools/install-plugin.py music --plugins-dir /AstrBot/data/plugins --force

    # 面板上传一直 500 时：先清理坏状态（嵌套目录/残留/缓存），再装
    python tools/install-plugin.py music --plugins-dir /AstrBot/data/plugins --from-zip ./x.zip --repair

名字可以写短：`music` → `astrbot_plugin_music_request`，`chaoxing` → `astrbot_plugin_haut_chaoxing`。
"""
from __future__ import annotations

import argparse
import shutil
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent          # 06-qqbot
PLUGINS = ROOT / "astrbot" / "plugins"
OPTIONAL = ROOT / "astrbot" / "optional-plugins"
SKIP = {"__pycache__", "data", "_plugin_data", ".git"}


def resolve_name(short: str) -> Path:
    """`music` / `music_request` / 全名 → 源码目录。"""
    short = short.strip().strip("/")
    cands = []
    for base in (PLUGINS, OPTIONAL):
        if not base.is_dir():
            continue
        for d in sorted(base.iterdir()):
            if d.is_dir() and (d / "main.py").exists():
                if d.name == short or d.name.endswith("_" + short) or short in d.name:
                    cands.append(d)
    if not cands:
        raise SystemExit("找不到插件「%s」。可用：" % short)
    if len(cands) > 1:
        print("匹配到多个，用全名再来一次：")
        for c in cands:
            print("  - " + c.name)
        raise SystemExit(2)
    return cands[0]


def repair_dir(plugins_dir: Path, name: str) -> list:
    """清掉让面板安装 500 的坏状态。返回做过的清理动作（人话）。"""
    acted = []
    dst = plugins_dir / name
    if dst.is_dir():
        # ① 嵌套：<name>/<name>/main.py（上一次解压多套了一层）
        nested = dst / name
        if nested.is_dir() and (nested / "main.py").exists():
            for child in nested.iterdir():
                target = dst / child.name
                if target.exists():
                    continue
                child.rename(target)
            try:
                nested.rmdir()
            except OSError:
                pass
            acted.append("拆掉嵌套目录 %s/%s" % (name, name))
        # ② 目标目录里没有 metadata.yaml → 基本就是坏残留，整个挪走
        if not (dst / "metadata.yaml").exists():
            bak = dst.with_name(dst.name + ".broken-%d" % int(time.time()))
            dst.rename(bak)
            acted.append("残留目录改名 %s（缺 metadata.yaml）" % bak.name)
        # ③ 缓存
        for p in dst.rglob("__pycache__") if dst.exists() else []:
            shutil.rmtree(p, ignore_errors=True)
            acted.append("删 __pycache__（%s）" % p.parent.name)
    # ④ 旧的 .bak-* / .broken-* 只留最近一个
    sibs = sorted([p for p in plugins_dir.glob(name + ".bak-*")] +
                  [p for p in plugins_dir.glob(name + ".broken-*")],
                  key=lambda p: p.name)
    for old in sibs[:-1]:
        shutil.rmtree(old, ignore_errors=True)
        acted.append("删旧备份 %s" % old.name)
    return acted


def diagnose(plugins_dir: Path, name: str, zip_path: Path | None) -> int:
    """对着 AstrBot `_install_plugin_from_directory` 的三条 raise 逐条体检。"""
    import re

    print("=== 体检：%s ===" % name)
    problems = []

    dst = plugins_dir / name
    print("目标目录：%s  %s" % (dst, "存在" if dst.exists() else "不存在"))
    if dst.is_dir():
        meta = dst / "metadata.yaml"
        print("  · metadata.yaml：%s" % ("有" if meta.exists() else "**缺**"))
        if not meta.exists():
            problems.append("目标目录缺 metadata.yaml → AstrBot 认不出它，重装必 500（用 --repair）")
        else:
            raw = meta.read_bytes()
            if raw.startswith(b"\xef\xbb\xbf"):
                problems.append("目标目录的 metadata.yaml 带 UTF-8 BOM → 插件名读成空，重装必 500")
            m = re.search(r"^name:\s*(\S+)", meta.read_text(encoding="utf-8-sig"), re.M)
            got = m.group(1).strip() if m else ""
            print("    name=%r（目录名 %r）%s" % (got, name, "" if got == name else "  ← 不一致"))
            if got != name:
                problems.append("目标目录的 metadata.name 和目录名不一致 → 「安装失败：目录已存在」→ 500")
        nested = dst / name
        if nested.is_dir():
            print("  · 嵌套目录：**有** %s/%s" % (name, name))
            problems.append("目标目录里套了一层同名目录 → 比对失败 → 500（用 --repair 拆掉）")
        pyc = list(dst.rglob("__pycache__"))
        if pyc:
            print("  · __pycache__：%d 处（无害，可清）" % len(pyc))
    for bak in list(plugins_dir.glob(name + ".bak-*")) + list(plugins_dir.glob(name + ".broken-*")):
        print("  · 旧备份：%s（无害；多个可以删）" % bak.name)

    if zip_path and zip_path.is_file():
        import zipfile
        print("\n待装包：%s（%d 字节）" % (zip_path.name, zip_path.stat().st_size))
        with zipfile.ZipFile(zip_path) as z:
            names = z.namelist()
            print("  · 条目数：%d" % len(names))
            # 包可能是「根下一层同名目录」（市场同款），先算出前缀再找关键文件
            files = [n for n in names if not n.endswith("/")]
            tops = {n.split("/")[0] for n in files if "/" in n}
            flat = any("/" not in n for n in files)
            prefix = ""
            if tops and not flat and len(tops) == 1:
                prefix = list(tops)[0] + "/"
            have = {n[len(prefix):] for n in files if n.startswith(prefix)}
            if "metadata.yaml" not in have and "metadata.yml" not in have:
                problems.append("包里没有 metadata.yaml（前缀 %r 下也没有）→ AstrBot 装不上" % (prefix or "/"))
            if "main.py" not in have:
                problems.append("包里没有 main.py（前缀 %r 下也没有）" % (prefix or "/"))
            tops = {n.split("/")[0] for n in names if "/" in n}
            flat = any("/" not in n for n in names if not n.endswith("/"))
            if flat and tops:
                problems.append("包里既有根级文件又有目录（%s）→ 结构混乱，AstrBot 可能认错" % sorted(tops))
            elif tops and tops != {name}:
                problems.append("包里那层目录叫 %s，和包名 %r 不一致 → 装完目录名会对不上" % (sorted(tops), name))
            elif tops:
                print("  · 布局：根下一层 %s/（市场同款，安装时会 flatten）" % name)
            else:
                print("  · 布局：扁平（main.py 在根）")
            if prefix + "metadata.yaml" in names:
                raw = z.read(prefix + "metadata.yaml")
                if raw.startswith(b"\xef\xbb\xbf"):
                    problems.append("包里的 metadata.yaml 带 UTF-8 BOM")
                txt = raw.decode("utf-8-sig", "ignore")
                m = re.search(r"^name:\s*(\S+)", txt, re.M)
                got = m.group(1).strip() if m else ""
                ver = (re.search(r"^version:\s*(\S+)", txt, re.M) or [None, ""])[1]
                print("  · metadata.name=%r version=%s" % (got, ver))
                if got != name:
                    problems.append("包内 metadata.name=%r ≠ 目标目录名 %r" % (got, name))
                spec = re.search(r"^astrbot_version:\s*\"?([^\"\n]+)", txt, re.M)
                if spec:
                    print("  · 要求 AstrBot %s（装不上时可在面板勾「忽略版本检查」）" % spec.group(1).strip())
            if "requirements.txt" in names:
                problems.append("包里有 requirements.txt：安装时 AstrBot 会跑 pip，没网就会失败")

    print("\n=== 结论 ===")
    if not problems:
        print("没发现会触发 500 的问题。若面板仍报错，把 `docker logs astrbot | tail -100` 里的 Traceback 发出来。")
        return 0
    for i, p in enumerate(problems, 1):
        print("%d. %s" % (i, p))
    print("\n建议：`--repair --force` 重装一遍，或按上面逐条手工处理。")
    return 1


def copy_tree(src: Path, dst: Path) -> int:
    n = 0
    dst.mkdir(parents=True, exist_ok=True)
    for p in src.rglob("*"):
        rel = p.relative_to(src)
        if any(part in SKIP for part in rel.parts):
            continue
        target = dst / rel
        if p.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, target)
        n += 1
    return n


def main() -> int:
    ap = argparse.ArgumentParser(description="把插件装进 AstrBot 的 data/plugins（绕开面板上传）")
    ap.add_argument("name", help="插件名（可写短名，如 music / chaoxing）")
    ap.add_argument("--plugins-dir", required=True, help="AstrBot 的 data/plugins 目录")
    ap.add_argument("--from-zip", default="", help="从 zip 装（不填就拷本仓库源码）")
    ap.add_argument("--force", action="store_true", help="已存在时覆盖（旧的改名 .bak-时间戳）")
    ap.add_argument("--diagnose", action="store_true",
                    help="只体检不安装：对照 AstrBot 的三条 raise 位置报出问题（面板 500 时先跑这个）")
    ap.add_argument("--repair", action="store_true",
                    help="先清理坏状态：嵌套的 <name>/<name>/、*.bak-*、__pycache__、空的残留目录")
    args = ap.parse_args()

    plugins_dir = Path(args.plugins_dir).expanduser()
    if not plugins_dir.is_dir():
        print("目标目录不存在：%s（AstrBot 里一般是 /AstrBot/data/plugins 或 ~/AstrBot/data/plugins）"
              % plugins_dir)
        return 2

    if args.diagnose:
        zip_path = Path(args.from_zip).expanduser() if args.from_zip else None
        try:
            target = zip_path.stem if zip_path else resolve_name(args.name).name
        except SystemExit:
            target = args.name
        return diagnose(plugins_dir, target, zip_path)

    if args.repair:
        target_name = None
        if args.from_zip:
            target_name = Path(args.from_zip).expanduser().stem
        else:
            try:
                target_name = resolve_name(args.name).name
            except SystemExit:
                target_name = None
        if target_name:
            acted = repair_dir(plugins_dir, target_name)
            if acted:
                print("已清理：")
                for a in acted:
                    print("  · " + a)
            else:
                print("目录很干净，没什么要清的。")
        if not args.from_zip:
            args.force = True      # repair 之后就是要覆盖

    if args.from_zip:
        zp = Path(args.from_zip).expanduser()
        if not zp.is_file():
            print("zip 不存在：%s" % zp)
            return 2
        name = zp.stem
        if not name.startswith("astrbot_plugin_"):
            print("这个 zip 名不像插件包：%s" % zp.name)
            return 2
        # 先用短名核一下，避免装错包
        try:
            src_dir = resolve_name(args.name)
        except SystemExit:
            src_dir = None
        if src_dir is not None and src_dir.name != name:
            print("注意：短名 %r 对应 %s，但你给的是 %s —— 按 zip 里的来。" % (args.name, src_dir.name, name))
        dst = plugins_dir / name
        if dst.exists() and not args.force:
            print("已经装过了：%s\n要覆盖就加 --force" % dst)
            return 1
        if dst.exists():
            bak = dst.with_name(dst.name + ".bak-%d" % int(time.time()))
            dst.rename(bak)
            print("旧版本已改名：%s" % bak.name)
        n = 0
        with zipfile.ZipFile(zp) as z:
            # 带一层目录的包（市场同款）要先剥掉外层，否则会装成 <name>/<name>/main.py
            names = z.namelist()
            top = ""
            if names and all(n.startswith(zp.stem + "/") for n in names if not n.endswith("/")):
                top = zp.stem + "/"
            elif names:
                first = names[0].split("/")[0]
                if first and all(n.startswith(first + "/") or n == first for n in names) and first != "main.py":
                    top = first + "/"
            for info in z.infolist():
                if info.is_dir():
                    continue
                raw = info.filename[len(top):] if top and info.filename.startswith(top) else info.filename
                if not raw:
                    continue
                rel = Path(raw)
                if any(part in SKIP for part in rel.parts):
                    continue
                target = dst / rel
                if target.resolve().parent.parent != dst.resolve() and dst.resolve() not in target.resolve().parents:
                    print("跳过可疑路径：%s" % info.filename)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with z.open(info) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
                n += 1
        print("已解压 %d 个文件 → %s" % (n, dst))
    else:
        src = resolve_name(args.name)
        dst = plugins_dir / src.name
        if dst.exists() and not args.force:
            print("已经装过了：%s\n要覆盖就加 --force（旧的会改名 .bak-时间戳）" % dst)
            return 1
        if dst.exists():
            bak = dst.with_name(dst.name + ".bak-%d" % int(time.time()))
            dst.rename(bak)
            print("旧版本已改名：%s" % bak.name)
        n = copy_tree(src, dst)
        print("已拷 %d 个文件 → %s" % (n, dst))

    print("""
下一步：
  1. 重启 AstrBot（docker restart astrbot / systemctl restart astrbot）；
  2. 看日志确认版本：`Plugin %s (vX.Y.Z) by ...` —— 版本没变说明装的是旧包；
  3. 面板里别在上一条「加载中」时重复点上传（重复上传会互相打架，那才是 500 的常见来源）。
""" % (Path(args.name).name if args.name.startswith("astrbot_plugin_") else args.name))
    return 0


if __name__ == "__main__":
    sys.exit(main())
