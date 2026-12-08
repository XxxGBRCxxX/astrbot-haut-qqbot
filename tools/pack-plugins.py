#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把插件打成单包（每个插件一个 zip）+ 一个合集包。

    python tools/pack-plugins.py                # 打到 astrbot/dist/ 与 交付产物/06-qqbot插件/单插件/
    python tools/pack-plugins.py --out DIR      # 只打到一个目录
    python tools/pack-plugins.py --only haut_campus

排除：`__pycache__`、`_plugin_data`、`data/cards`、`data/downloads`、`*.pyc`、`*.tmp`、
`*.bad-*`、`__MACOSX` —— 这些是运行时产物，打进包里只会让包变大、还可能带上别人的聊天图。

编码：文件名走 UTF-8，`zipfile` 会自动给非 ASCII 名字置通用标志位 bit 11，
Windows 资源管理器 / 7z / 新版 unzip 解压中文路径不会乱码。

单包结构（AstrBot 认这个）：zip 根下直接是 `main.py` / `metadata.yaml` / `_conf_schema.json`，
外面不能再套一层目录 —— 套了就装不上。
"""
import argparse
import hashlib
import json
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGINS = ROOT / "astrbot" / "plugins"
OPTIONAL = ROOT / "astrbot" / "optional-plugins"
DIST = ROOT / "astrbot" / "dist"
DELIVERY = ROOT.parent / "交付产物" / "06-qqbot插件" / "单插件"

SKIP_DIRS = {"__pycache__", "_plugin_data", "__MACOSX", ".git", "tests"}
SKIP_SUFFIX = (".pyc", ".pyo", ".tmp", ".log")
SKIP_NAME_PARTS = (".bad-", ".bak")


def should_skip(p: Path) -> bool:
    if p.name in SKIP_DIRS:
        return True
    if p.suffix in SKIP_SUFFIX:
        return True
    if any(x in p.name for x in SKIP_NAME_PARTS):
        return True
    # data/ 下的运行产物（图卡、下载文件）不进包
    parts = set(p.parts)
    if "data" in parts:
        return True
    return False


def files_of(base: Path):
    out = []
    for p in base.rglob("*"):
        if p.is_dir():
            continue
        rel = p.relative_to(base)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        if should_skip(p):
            continue
        out.append(p)
    return sorted(out)


def make_zip(base: Path, target: Path, nested: bool = True) -> dict:
    """打一个插件包。

    Args:
        base: 插件源码目录。
        target: 目标 zip。
        nested: True = zip 根下先放一层 `base.name/`（与插件市场/ GitHub archive 一致），
            False = 扁平（main.py 直接在根）。AstrBot 两种都能装，默认用 nested。
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".zip.tmp")
    n = 0
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for p in files_of(base):
            rel = p.relative_to(base).as_posix()
            arc = (base.name + "/" + rel) if nested else rel
            z.write(p, arc)
            n += 1
    tmp.replace(target)
    data = target.read_bytes()
    return {"zip": target, "files": n, "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest()}


def plugin_dirs():
    for d in sorted(PLUGINS.iterdir()):
        if d.is_dir() and (d / "main.py").exists():
            yield d, "内置"
    for d in sorted(OPTIONAL.iterdir()):
        if d.is_dir() and (d / "main.py").exists():
            yield d, "可选"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    ap.add_argument("--only", default="")
    ap.add_argument("--no-delivery", action="store_true")
    args = ap.parse_args()

    out_dirs = [Path(args.out)] if args.out else [DIST]
    if not args.out and not args.no_delivery:
        out_dirs.append(DELIVERY)

    rows = []
    for d, kind in plugin_dirs():
        if args.only and args.only not in d.name:
            continue
        meta = {}
        mf = d / "metadata.yaml"
        if mf.exists():
            for line in mf.read_text(encoding="utf-8").splitlines():
                if ":" in line and not line.lstrip().startswith("#"):
                    k, v = line.split(":", 1)
                    meta[k.strip()] = v.strip().strip('"').strip("'")
        # 主包：带一层目录（市场同款）；另出一份扁平包对照
        # 主包 = **扁平**（main.py 在 zip 根）：AstrBot 4.29.1 里这条分支最短
        # （`_resolve_archive_root_dir()` 直接 return ""，不 flatten），实测能装；
        # nested 另出一份 `-nested.zip` 给偏爱市场布局的人。
        r = make_zip(d, out_dirs[0] / (d.name + ".zip"), nested=False)
        targets = [out_dirs[0] / (d.name + ".zip")]
        for out in out_dirs[1:]:
            targets.append(make_zip(d, out / (d.name + ".zip"), nested=False)["zip"])
        for out in out_dirs:
            make_zip(d, out / (d.name + "-nested.zip"), nested=True)
        rows.append({"dir": d.name, "kind": kind, "version": meta.get("version", ""),
                     "files": r["files"], "bytes": r["bytes"],
                     "sha256": r["sha256"], "zip": str(r["zip"]),
                     "copies": [str(x) for x in targets]})

    # 合集：所有内置插件 + 可选插件，各占一个顶层目录（解压到一个地方后手动挑）
    if not args.only and not args.out:
        bundle = DIST / "AstrBot-HAUT插件包.zip"
        tmp = bundle.with_suffix(".zip.tmp")
        n = 0
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
            for d, kind in plugin_dirs():
                for p in files_of(d):
                    z.write(p, d.name + "/" + p.relative_to(d).as_posix())
                    n += 1
            readme = ROOT / "astrbot" / "指令总表.md"
            if readme.exists():
                z.write(readme, "指令总表.md")
                n += 1
        tmp.replace(bundle)
        data = bundle.read_bytes()
        rows.append({"dir": "AstrBot-HAUT插件包", "kind": "合集", "version": "",
                     "files": n, "bytes": len(data),
                     "sha256": hashlib.sha256(data).hexdigest(), "zip": str(bundle)})

    print("%-34s %-6s %-8s %8s  %s" % ("插件", "类型", "版本", "字节", "文件"))
    for r in rows:
        print("%-34s %-6s %-8s %8d  %4d  %s" % (
            r["dir"], r["kind"], r["version"], r["bytes"], r["files"], r["sha256"][:16]))
    manifest = DIST / "MANIFEST.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print("\n清单：%s（单包 %d 个）" % (manifest, len([r for r in rows if r["kind"] != "合集"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
