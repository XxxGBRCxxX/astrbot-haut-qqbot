# -*- coding: utf-8 -*-
"""把 shared/cardstyle.py 同步进需要画图的插件（一份源码，多处使用）。

用法：
    python tools/sync-cardstyle.py          # 同步
    python tools/sync-cardstyle.py --check  # 只校验（门禁用；有不一致就 exit 1）

哪些插件需要：写在这里的 `TARGETS`。新增插件画图时把它加进来，
然后 `import cardstyle as cs`（同目录，无需相对导入）。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "shared" / "cardstyle.py"
PLUGINS = ROOT / "astrbot" / "plugins"
OPTIONAL = ROOT / "astrbot" / "optional-plugins"

TARGETS = [
    "astrbot_plugin_haut_campus",
    "astrbot_plugin_haut_chaoxing",
    "astrbot_plugin_haut_jwc",
    "astrbot_plugin_haut_services",
    "astrbot_plugin_huyou_info",
    "astrbot_plugin_huyou_daily",
    "astrbot_plugin_music_request",
    "astrbot_plugin_group_stats",
]


def main() -> int:
    check = "--check" in sys.argv
    if not SRC.is_file():
        print("源文件不存在：%s" % SRC)
        return 1
    body = SRC.read_bytes()
    bad, ok = [], 0
    for name in TARGETS:
        for base in (PLUGINS, OPTIONAL):
            d = base / name
            if not d.is_dir():
                continue
            dst = d / "cardstyle.py"
            if check:
                same = dst.is_file() and dst.read_bytes() == body
                (ok := ok) if same else bad.append(name)
                if same:
                    ok += 1
            else:
                dst.write_bytes(body)
                ok += 1
    if check:
        if bad:
            print("cardstyle.py 与 shared 不一致：%s" % "、".join(sorted(set(bad))))
            print("跑 `python tools/sync-cardstyle.py` 同步")
            return 1
        print("cardstyle.py 已同步（%d 个插件）" % ok)
        return 0
    print("已同步 %d 个插件" % ok)
    return 0


if __name__ == "__main__":
    sys.exit(main())
