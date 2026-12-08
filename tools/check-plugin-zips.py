#!/usr/bin/env python3
"""校验插件 zip：文件名 / metadata.name / README 标题 是否一致（2026-11-08）

用法（在放 zip 的目录里）：
    python3 check-plugin-zips.py
    python3 check-plugin-zips.py 某个.zip
"""
import os
import re
import sys
import zipfile


def check(path):
    name = os.path.basename(path)[:-4]
    for suf in ("-flat", "-nested"):   # 布局对照包：文件名带后缀，metadata.name 仍是不带后缀的那个
        if name.endswith(suf):
            name = name[:-len(suf)]
            break
    try:
        z = zipfile.ZipFile(path)
    except Exception as e:
        return name, "打不开", str(e)
    # 包可能是「根下一层同名目录」（市场同款），也可能扁平 —— 挑最浅的那个
    cands = [x for x in z.namelist()
             if x.rsplit("/", 1)[-1] in ("metadata.yaml", "metadata.yml") and not x.endswith("/")]
    if not cands:
        return name, "缺 metadata.yaml", ""
    entry = sorted(cands, key=lambda x: (x.count("/"), len(x)))[0]
    try:
        meta = z.read(entry).decode("utf-8-sig", "ignore")
    except Exception as e:
        return name, "读不出 metadata", str(e)
    m = re.search(r"^name:\s*(\S+)", meta, re.M)
    disp = re.search(r"^display_name:\s*(.+)$", meta, re.M)
    meta_name = m.group(1).strip() if m else ""
    readme = ""
    try:
        prefix = entry.rsplit("/", 1)[0] + "/" if "/" in entry else ""
        readme = z.read(prefix + "README.md").decode("utf-8-sig", "ignore")
        title = (readme.splitlines() or [""])[0]
    except KeyError:
        pass
    problems = []
    if meta_name != name:
        problems.append("metadata.name=%r ≠ 文件名" % meta_name)
    # README 标题里如果出现别的插件包名，基本就是打错包了
    for other in re.findall(r"astrbot_plugin_[a-z0-9_]+", readme):
        if other != name:
            problems.append("README 里提到 %s" % other)
            break
    return name, (disp.group(1).strip() if disp else ""), ("; ".join(problems) or "OK")


def main():
    targets = sys.argv[1:]
    if not targets:
        targets = sorted(f for f in os.listdir(".") if f.endswith(".zip") and f.startswith("astrbot_plugin_"))
    bad = 0
    for t in targets:
        name, disp, status = check(t)
        flag = "OK " if status == "OK" else "BAD"
        if status != "OK":
            bad += 1
        print("%s %-42s %-22s %s" % (flag, t, disp, status))
    print("\n共 %d 个包，%d 个有问题" % (len(targets), bad))
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
