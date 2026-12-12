# -*- coding: utf-8 -*-
"""让每个插件的 `@register(...)` 版本号与 `metadata.yaml` 的 version 一致。

为什么重要：AstrBot 加载插件时日志打的是 **`@register` 的版本**，
而面板显示的是 `metadata.version`。两边不一致时，用户看到「装了新版、日志还是旧版」，
根本没法判断装没装上（这次排查学习通就被它误导过）。
"""
import re
import sys
from pathlib import Path

# 默认取本文件所在仓库的上一层（== 仓库根）；也可用 --root 覆盖
ROOT = Path(sys.argv[sys.argv.index("--root") + 1]).resolve() if "--root" in sys.argv else Path(__file__).resolve().parent.parent
BASES = [ROOT / "plugins", ROOT / "optional-plugins"]
CHECK = "--check" in sys.argv

bad = []
fixed = []
for base in BASES:
    if not base.is_dir():
        continue
    for d in sorted(base.iterdir()):
        mp, mf = d / "main.py", d / "metadata.yaml"
        if not (mp.is_file() and mf.is_file()):
            continue
        m = re.search(r"^version:\s*(\S+)", mf.read_text(encoding="utf-8"), re.M)
        ver = (m.group(1) if m else "").lstrip("v")
        src = mp.read_text(encoding="utf-8")
        r = re.search(r"@register\([^)]*\)", src, re.S)
        if not r or not ver:
            continue
        call = r.group(0)
        parts = re.findall(r'"([^"]*)"', call)
        rv = parts[-1] if parts else ""
        if rv == ver:
            continue
        if CHECK:
            bad.append("%s metadata=%s register=%s" % (d.name, ver, rv))
            continue
        # 把最后一个引号里的版本换掉
        idx = call.rfind('"%s"' % rv)
        if idx < 0:
            bad.append("%s 找不到可替换的版本串" % d.name)
            continue
        new_call = call[:idx] + '"%s"' % ver + call[idx + len('"%s"' % rv):]
        mp.write_text(src.replace(call, new_call, 1), encoding="utf-8")
        fixed.append("%s → %s" % (d.name, ver))

if CHECK:
    if bad:
        print("版本不一致 %d 个：" % len(bad))
        for b in bad:
            print("  " + b)
        print("跑 `python tools/check-versions.py`（不带 --check）修")
        sys.exit(1)
    print("所有插件的 @register 版本与 metadata 一致")
    sys.exit(0)

print("已修 %d 个：" % len(fixed))
for f in fixed:
    print("  " + f)
if bad:
    print("有问题：")
    for b in bad:
        print("  " + b)
