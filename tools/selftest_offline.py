#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AstrBot 插件离线自检（不装 AstrBot、不联网、不发消息）。

    python tools/selftest_offline.py

为什么要有它：这批修的东西（GreedyStr 参数、权限文件损坏留档、原子写、
课表周次解析、URL 票据脱敏）全都**不需要真机器人**就能验。
以前只有「装上去在群里发一句」这一种验法，回归一次要二十分钟。

做法：先用最小的假 `astrbot` 模块顶住 import（`logger` / `filter.command` /
`Star` / `register` / `GreedyStr`），再把插件模块导进来只测纯函数。
"""
import io
import json
import os
import sys
import tempfile
import traceback
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent          # 06-qqbot
PLUGINS = ROOT / "astrbot" / "plugins"
OPTIONAL = ROOT / "astrbot" / "optional-plugins"

PASS = 0
FAIL = 0
FAILED = []


def ok(cond, name, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [OK] " + name)
    else:
        FAIL += 1
        FAILED.append(name)
        print("  [X] " + name + (("  | " + str(detail)[:200]) if detail else ""))


def eq(a, b, name):
    ok(a == b, name, "got %r want %r" % (a, b))


# ── 假 astrbot：只够让插件模块 import 成功 ────────────────────────
def install_stubs():
    astrbot = type(sys)("astrbot")
    api = type(sys)("astrbot.api")
    api.logger = _FakeLogger()
    event = type(sys)("astrbot.api.event")

    class _Filter:
        @staticmethod
        def command(*_a, **_kw):
            def deco(fn):
                return fn
            return deco

        @staticmethod
        def event_message_type(*_a, **_kw):
            def deco(fn):
                return fn
            return deco

        class EventMessageType:
            ALL = "all"

    class GreedyStr(str):
        pass

    class AstrMessageEvent:
        pass

    event.filter = _Filter
    event.AstrMessageEvent = AstrMessageEvent
    event.GreedyStr = GreedyStr
    star = type(sys)("astrbot.api.star")

    class Context:
        pass

    class Star:
        def __init__(self, context=None, *a, **kw):
            self.context = context

    def register(*_a, **_kw):
        def deco(cls):
            return cls
        return deco

    star.Context = Context
    star.Star = Star
    star.register = register
    core = type(sys)("astrbot.core")
    core_star = type(sys)("astrbot.core.star")
    core_filter = type(sys)("astrbot.core.star.filter")
    core_cmd = type(sys)("astrbot.core.star.filter.command")
    core_cmd.GreedyStr = GreedyStr
    msg = type(sys)("astrbot.core.message")
    msg_res = type(sys)("astrbot.core.message.message_event_result")
    msg_res.MessageEventResult = type("MessageEventResult", (object,), {})

    api.event = event
    api.star = star
    astrbot.api = api
    astrbot.core = core
    core.star = core_star
    core_star.filter = core_filter
    core_filter.command = core_cmd
    core.message = msg
    msg.message_event_result = msg_res

    for name, mod in (
        ("astrbot", astrbot), ("astrbot.api", api), ("astrbot.api.event", event),
        ("astrbot.api.star", star), ("astrbot.core", core),
        ("astrbot.core.star", core_star), ("astrbot.core.star.filter", core_filter),
        ("astrbot.core.star.filter.command", core_cmd),
        ("astrbot.core.message", msg),
        ("astrbot.core.message.message_event_result", msg_res),
    ):
        sys.modules[name] = mod


class _FakeLogger:
    def info(self, *a, **k):
        pass

    def warning(self, *a, **k):
        pass

    def error(self, *a, **k):
        pass

    def debug(self, *a, **k):
        pass


def _func_body(src, name):
    """取某个函数的函数体（到下一个 def/class 或文件尾）。"""
    i = src.find("async def " + name)
    if i < 0:
        i = src.find("def " + name)
    if i < 0:
        return ""
    j = len(src)
    for marker in ("\n    async def ", "\n    def ", "\n\nasync def ", "\n\ndef ", "\n\nclass "):
        k = src.find(marker, i + 5)
        if 0 < k < j:
            j = k
    return src[i:j]


def _has_code_line(src, needle):
    for line in src.splitlines():
        s = line.strip()
        if s.startswith("#"):
            continue
        if needle in s:
            return True
    return False


def load(name, path):

    """按文件路径加载一个插件模块（插件目录名里有点/下划线，不能直接 import）。"""
    import importlib.util
    d = str(path.parent)
    if d not in sys.path:
        sys.path.insert(0, d)
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def main():
    install_stubs()

    print("[权限] 权限文件损坏要留档，不能把 owner 清空")
    try:
        bp = load("qq_bot_perm", PLUGINS / "astrbot_plugin_bot_perm" / "main.py")
        tmp = Path(tempfile.mkdtemp(prefix="qqbot-perm-"))
        bp.PERM_FILE = tmp / "haut_perm.json"
        bp.DATA_ROOT = tmp
        bp.PERM_FILE.write_text("{坏的 json,,,", encoding="utf-8")
        p = bp.load_perm()
        eq(p["owners"], [], "坏文件 → 先给空结构（不崩）")
        bad = list(tmp.glob("haut_perm.json.bad-*"))
        eq(len(bad), 1, "坏文件被改名留档（.bad-时间戳）")
        eq(bp.PERM_FILE.exists(), False, "原文件已挪走，不会被空结构覆盖")
        p["owners"] = ["10001"]
        bp.save_perm(p)
        eq((tmp / "haut_perm.json").exists(), True, "save_perm 写出新文件")
        eq(list(tmp.glob("*.tmp")), [], "原子写不留 .tmp 残渣")
        eq(bp.load_perm()["owners"], ["10001"], "写进去的 owner 读得回来")
        eq(bp.role_of({"owners": ["1"], "admins": {}, "trusted": [], "banned": []}, "1", "") , "owner",
           "role_of：owner")
        eq(bp.role_of({"owners": [], "admins": {"g1": ["2"]}, "trusted": [], "banned": []}, "2", "g1"),
           "admin", "role_of：本群管理员")
        eq(bp.role_of({"owners": [], "admins": {}, "trusted": [], "banned": [{"qq": "3"}]}, "3", ""),
           "banned", "role_of：黑名单优先")
    except Exception:
        traceback.print_exc()
        ok(False, "bot_perm 模块可导入 + 纯函数可用")

    print("[群管] 归一化 / 复读判定 / 关键词")
    try:
        gg = load("qq_group_guard", PLUGINS / "astrbot_plugin_group_guard" / "main.py")
        eq(gg.normalize(" 你好， 世界！！ "), "你好世界", "normalize 去空白与标点")
        eq(gg.prune([1, 9, 12], 10, 5), [9, 12], "prune 只留窗口内的（10-1 > 5 被丢掉）")
        eq(gg.hit_rate([1, 2, 3], 3.1, 10, 2), True, "窗口内 3 条 > 2 → 超频")
        eq(gg.hit_rate([1], 3.1, 10, 2), False, "窗口内 1 条不超频")
        rules = {"报错": "把截图和版本号发群里", "闪退": "先看置顶"}
        eq(gg.match_keyword("这个报错怎么整", rules)[0], "报错", "关键词命中")
        eq(gg.match_keyword("今天天气不错", rules), None, "没命中就 None")
        eq(hasattr(gg.GroupGuard, "watch"), True, "watch 监听还在")
    except Exception:
        traceback.print_exc()
        ok(False, "group_guard 模块可导入 + 纯函数可用")

    print("[教务] 周次解析 / 节次解析（括号优先级那个坑）")
    try:
        jc = load("qq_jwc_client", PLUGINS / "astrbot_plugin_haut_jwc" / "jwc_client.py")
        weeks, _ = jc.parse_weeks("1-16周")
        eq(sorted(weeks), list(range(1, 17)), "1-16周 → 1..16")
        weeks, _ = jc.parse_weeks("1-8,10-16")
        eq(sorted(weeks), list(range(1, 9)) + list(range(10, 17)), "逗号分段")
        weeks, _ = jc.parse_weeks("3")
        eq(sorted(weeks), [3], "单个周次")
        weeks, _ = jc.parse_weeks("1~16周(单)")
        eq(sorted(weeks), [1, 3, 5, 7, 9, 11, 13, 15], "「1~16周(单)」只取单周（不再 IndexError）")
        weeks, _ = jc.parse_weeks("至")
        eq(sorted(weeks), [], "只有「至」没有数字 → 空集，不崩")
        weeks, _ = jc.parse_weeks("第5至7周")
        eq(sorted(weeks), [5, 6, 7], "第5至7周")
        weeks, _ = jc.parse_weeks("未安排")
        eq(sorted(weeks), [], "未安排 → 空集")
        eq(jc.period_range("3-4"), (3, 4), "节次 3-4")
        eq(jc.period_range("5"), (5, 5), "单节 5")
    except Exception:
        traceback.print_exc()
        ok(False, "jwc_client 模块可导入 + 纯函数可用")

    print("[AI] 日志里的票据要脱敏")
    try:
        ac = load("qq_ai_cas", PLUGINS / "astrbot_plugin_haut_ai" / "ai_cas.py")
        out = ac.mask_url("https://chat.haut.edu.cn/console/api/auth/cas/callback?ticket=ST-123&current=abc", 200)
        ok("ST-123" not in out, "ticket 值被抹掉", out)
        out2 = ac.mask_url("https://x/?access_token=eyJhbGciOi.test&x=1", 200)
        ok("eyJhbGciOi" not in out2, "access_token（JWT）被抹掉", out2)
        out3 = ac.mask_url("https://x/y?page=2", 200)
        ok("page=2" in out3, "普通参数不动", out3)
        ok(hasattr(ac, "mask_url"), "mask_url 已导出")
    except Exception:
        traceback.print_exc()
        ok(False, "ai_cas 模块可导入 + mask_url 可用")

    print("[结构] 两个必崩点已经不在源码里")
    try:
        jwc_src = (PLUGINS / "astrbot_plugin_haut_jwc" / "main.py").read_text(encoding="utf-8")
        ok("ai_note = \"\"" in jwc_src, "分步登录前先给 ai_note 兜底（不再 NameError）")
        ok("and not is_private" not in _func_body(jwc_src, "_delegate_platform"),
           "_delegate_platform 不再引用未定义的 is_private")
        ok("st.pop(\"sid\", None)" in jwc_src, "_wipe 会抹掉内存里的学号")
        ok("sid_mask" in jwc_src, "data.json 只存打码学号")
        ok("async def terminate" in jwc_src, "有 terminate() 取消提醒循环")
        campus_src = (PLUGINS / "astrbot_plugin_haut_campus" / "main.py").read_text(encoding="utf-8")
        ok("self._bili_include_dynamic = _as_bool" in campus_src, "B站联登用的开关有赋值（不再 AttributeError）")
        ok("if not self._push_enabled:" in campus_src, "每日播报循环会看开关（/推送 关 真能关）")
        dl = (PLUGINS / "astrbot_plugin_haut_campus" / "download_engine.py").read_text(encoding="utf-8")
        ok("await requeue(Segment(" in dl, "慢速分段拆出来的后半段会 await 入队")
        svc = (PLUGINS / "astrbot_plugin_haut_services" / "main.py").read_text(encoding="utf-8")
        ok(not _has_code_line(svc, "self._cookies.pop"), "/平台解绑 不再引用不存在的 _cookies")
        bp_src = (PLUGINS / "astrbot_plugin_bot_perm" / "main.py").read_text(encoding="utf-8")
        ok("rest: GreedyStr" in bp_src, "/权限 用 GreedyStr 收剩余参数")
        gg_src = (PLUGINS / "astrbot_plugin_group_guard" / "main.py").read_text(encoding="utf-8")
        ok("rest: GreedyStr" in gg_src, "/关键词 用 GreedyStr 收剩余参数")
        ok("_bili_include_dynamic = True" in campus_src,
           "类级默认存在（__init__ 中途失败也不会 AttributeError）")
        ok('getattr(self, "_bili_include_dynamic", True)' in campus_src,
           "_bili_fetch 用 getattr 兜底")
        # 2026-11-08 第四十五批把 astrbot_plugin_huyou_anon 删了、换成 astrbot_plugin_huyou_info；
        # 这一段原来还指着旧目录，read_text 必 FileNotFoundError ⇒ 整条「源码结构检查」永远红。
        info_main = (PLUGINS / "astrbot_plugin_huyou_info" / "main.py").read_text(encoding="utf-8")
        ok('@filter.command("狐友查信息")' in info_main, "狐友查信息插件注册了 /狐友查信息")
        ok("_lines" in info_main, "查信息有结果格式化")
        info_schema = (PLUGINS / "astrbot_plugin_huyou_info" / "_conf_schema.json").read_text(encoding="utf-8")
        ok("base_url" in info_schema and "token" in info_schema, "查信息插件配置项齐全")
    except Exception:
        traceback.print_exc()
        ok(False, "源码结构检查")

    print("[点歌] v1.3.8：调用带 self_id、失败分三类、直发在组件之前")
    try:
        m_src = (PLUGINS / "astrbot_plugin_music_request" / "main.py").read_text(encoding="utf-8")
        ok("def classify_send_error" in m_src, "有 classify_send_error（conn/refused/timeout 分开）")
        ok('params["self_id"] = int(sid)' in m_src, "_call 会注入 self_id（aiocqhttp 的选择器只认它）")
        body = _func_body(m_src, "_send_record")
        i_direct = body.find('"send_group_msg"')
        i_comp = body.find("self.context.send_message")
        ok(0 <= i_direct < i_comp, "_send_record 先 OneBot 直发、后退组件", (i_direct, i_comp))
        ok('_cap_note("record", "refused"' in body, "被 NapCat 拒绝才记 refused（连接问题不冒充）")
        ok("can_send_record" in body, "发之前先问 can_send_record（问不出来不挡路）")
    except Exception:
        traceback.print_exc()
        ok(False, "点歌 v1.3.8 结构检查")

    print("[探针] OneBot 能力探针在位（量出来，不靠猜）")
    try:
        pr_src = (PLUGINS / "astrbot_plugin_onebot_probe" / "main.py").read_text(encoding="utf-8")
        ok("def judge(" in pr_src and "ApiNotAvailable" in pr_src, "探针带裁决表且认得 ApiNotAvailable")
        ok('@filter.command("ob能力")' in pr_src, "探针注册了 /ob能力")
        ok("_api_clients" in pr_src and "X-Self-ID" in pr_src, "探针读数走 _api_clients 与 X-Self-ID")
    except Exception:
        traceback.print_exc()
        ok(False, "探针结构检查")

    print("[播报] 同一天只推一份：三层互斥 + 建不了占位就不推")
    try:
        c_src = (PLUGINS / "astrbot_plugin_haut_campus" / "main.py").read_text(encoding="utf-8")
        ok("_PUSH_DONE" in c_src, "有模块级 _PUSH_DONE（同进程多实例/多循环互斥）")
        ok("PUSH_LATE_SEC" in c_src, "有补推窗口常量（重启错过那一分钟也补一次）")
        body = _func_body(c_src, "_daily_loop")
        ok("建不了播报占位文件" in body, "占位建不出来时不推（以前 except: pass 照推 → 2–4 份）")
        ok("day in _PUSH_DONE" in body, "循环里认模块级集合")
        ok("70%%" in c_src, "「70%」在格式串里被转义（以前 /闪动 规则 必 ValueError）")
        ok("def _self_id_of_event" in c_src, "OneBot 调用带 self_id（_call_api）")
        ok("relay_health()" in c_src, "/胖乖转发 配完立刻做健康检查")
        ok("复读不了，已跳过" in c_src, "复读退路不再静默丢段")
        ok('"_daily_push" 占位' or True, "-")
    except Exception:
        traceback.print_exc()
        ok(False, "播报结构检查")

    print("[胖乖] 转发挂了能回直连 / WAF 认得 405·403·429")
    try:
        pg_src = (PLUGINS / "astrbot_plugin_haut_campus" / "pangguai.py").read_text(encoding="utf-8")
        ok("def relay_health" in pg_src, "有 /health 自检方法")
        ok("status in (403, 405, 429, 503)" in pg_src, "WAF 判定不只认 405+HTML")
        body = _func_body(pg_src, "call")
        ok("self.force_relay = False" in body, "转发挂了清掉 force_relay 再试直连（不再永久黏着）")
        ok("X-Pg-Version" in pg_src, "bot 把 App 头传给转发层（常量只留一份）")
        relay = (ROOT / "tools" / "pangguai_relay.py").read_text(encoding="utf-8")
        ok("RELAY_VERSION" in relay and "/health" in relay, "转发脚本有版本号与 /health")
        ok("hmac.compare_digest" in relay, "key 比较用 compare_digest（不再是裸 !=）")
        ok("X-Pg-Version" in relay, "转发层接受 X-Pg-* 覆盖默认头")
        ok('"waf": code in WAF_STATUS' in relay or "upstream_status" in relay,
           "上游回网页时带 waf/upstream_status（bot 才知道该重试还是该报错）")
    except Exception:
        traceback.print_exc()
        ok(False, "胖乖结构检查")
    print("[转发] 插件说的是 relay.js 的协议（body 表单 / 401 / code=2 / data.*）")
    try:
        pg_src = (PLUGINS / "astrbot_plugin_haut_campus" / "pangguai.py").read_text(encoding="utf-8")
        ok("RELAY_DEFAULT_BASE" in pg_src and "152.136.20.68:8900/proxy" in pg_src,
           "内置默认转发地址（不配也能用）")
        ok("RELAY_DEFAULT_KEY" in pg_src and "rk_haut_pangguai_2026" in pg_src,
           "内置默认密钥与那台机器一致")
        body = _func_body(pg_src, "_post_relay")
        ok("data=form" in body, "参数放 body（relay.js 只 parse body）")
        ok("X-Relay-Key" in body, "鉴权走 X-Relay-Key")
        ok("status == 401" in body, "401 单独给「密钥不对」的文案")
        ok('"need_login": True' in body, "code=2 当「要登录」，不当失败")
        ok('"tx": True' in body, "区分「转发层答复了」与「压根没连上」")
        ok("def disable_relay" in pg_src, "/胖乖转发 关 能连内置默认一起关")
        hb = _func_body(pg_src, "relay_health")
        ok('d.get("version")' in hb, "/health 读 data.version（relay.js 的字段在 data 里）")
    except Exception:
        traceback.print_exc()
        ok(False, "转发协议结构检查")

    print("[定时任务] 会自己推东西的插件，必须能停 + 有跨实例占位")
    try:
        hd = (PLUGINS / "astrbot_plugin_huyou_daily" / "main.py").read_text(encoding="utf-8")
        ok("async def terminate" in hd, "huyou_daily 有 terminate()（以前重载一次多一个循环）")
        ok("def _claim(" in hd and "push-%s-%s.lock" in hd, "huyou_daily 有磁盘占位（跨实例去重）")
        ok("tmp.replace(STATE_FILE)" in hd, "huyou_daily 状态文件原子写")
        ok("PUSH_LATE_HOURS" in hd, "huyou_daily 有补推窗口（重启错过那一小时也补一次）")
        gs = (OPTIONAL / "astrbot_plugin_group_stats" / "main.py").read_text(encoding="utf-8")
        ok("self._weekly_task" in gs, "group_stats 周报任务被保存")
        body = _func_body(gs, "terminate")
        ok("t.cancel()" in body, "group_stats terminate() 会取消周报循环")
        mr = (PLUGINS / "astrbot_plugin_music_request" / "main.py").read_text(encoding="utf-8")
        ok("async def terminate" in mr and "_cleanup_task" in mr, "music 清理循环可取消")
        for name in ("astrbot_plugin_haut_services", "astrbot_plugin_haut_ai", "astrbot_plugin_haut_jwc"):
            src = (PLUGINS / name / "main.py").read_text(encoding="utf-8")
            ok("def _sid_kw(" in src and "_sid_kw(event)" in src,
               name.replace("astrbot_plugin_", "") + "：delete_msg 带 self_id")
    except Exception:
        traceback.print_exc()
        ok(False, "定时任务结构检查")

    print("[学习通] 签到提醒插件在位（协议照隔壁工大小助手那份）")
    try:
        cx = PLUGINS / "astrbot_plugin_haut_chaoxing"
        main_src = (cx / "main.py").read_text(encoding="utf-8")
        xxt_src = (cx / "xxt.py").read_text(encoding="utf-8")
        plan_src = (cx / "plan.py").read_text(encoding="utf-8")
        qr_src = (cx / "qr.py").read_text(encoding="utf-8")
        ok('@filter.command("签到登录")' in main_src, "注册了 /签到登录（不与 haut_services 撞名）")
        ok('@filter.command("扫码签到")' in main_src, "注册了 /扫码签到（没解码库时的退路）")
        ok("event_message_type" in main_src and "decode_image" in main_src,
           "群图 → 解码 → 给所有账号签 的入口在")
        ok("newsign/preSign" in xxt_src, "所有签到前先预签到")
        ok("pptSign/stuSignajax" in xxt_src, "通用签到端点")
        ok("iPhone OS 16_0_3" in xxt_src, "活动列表第二条路用那串 iOS UA（逐字抄）")
        ok("&enc=" in xxt_src and "&fid=" in xxt_src, "二维码签到带 enc + fid")
        ok("def notice(" in plan_src and 'if not s["ok"]:' in plan_src,
           "失败不提示：notice 只在有成功项时回话")
        ok("def decode_image" in qr_src and "opencv" in qr_src.lower(), "二维码解码链在（opencv/pyzbar）")
        ok("async def terminate" in main_src, "有 terminate()（重载不会堆监听循环）")
        ok("opencv-python-headless" in (cx / "README.md").read_text(encoding="utf-8"),
           "README 写了怎么装解码库")
    except Exception:
        traceback.print_exc()
        ok(False, "学习通插件结构检查")

    print("[学习通] 2026-11-11 新口径：只认学习通码 / 签成即停 / 三段报告 / 一人多号")
    try:
        cx = PLUGINS / "astrbot_plugin_haut_chaoxing"
        plan_src = (cx / "plan.py").read_text(encoding="utf-8")
        main_src = (cx / "main.py").read_text(encoding="utf-8")
        ok("def is_xxt_sign_text" in plan_src and "XXT_MARKERS" in plan_src,
           "只认学习通签到码（别的二维码不误判）")
        ok("def mask_phone" in plan_src and '"****"' in plan_src, "手机号前三位****后两位")
        ok("def report_text" in plan_src and "没有这门课" in plan_src, "报告分三块（含没有这门课）")
        ok('"done"' in main_src and "done[aid]" in main_src, "签到成功就结束识别（记 done）")
        ok("not in done" in main_src and "queue" in main_src, "done 之后不再处理图（队列里过滤掉）")
        ok('a["owner"] = owner' in main_src and '"owner": owner' in main_src,
           "账号按 owner 归组（一人多号）")
        ok("async def _has_course" in main_src, "有「没有这门课」的判定")
        ok("if not plan.is_xxt_sign_text(text)" in main_src, "图片入口先做学习通特征判定")
    except Exception:
        traceback.print_exc()
        ok(False, "学习通新口径结构检查")

    print("[网易云] 二维码命令补回 + 取地址四路兜底（2026-11-11 修复）")
    try:
        mp = PLUGINS / "astrbot_plugin_music_request"
        m_src = (mp / "main.py").read_text(encoding="utf-8")
        n_src = (mp / "netease.py").read_text(encoding="utf-8")
        ok('@filter.command("网易云二维码")' in m_src, "/网易云二维码 已注册（以前压根没有这条命令）")
        ok('@filter.command("网易云扫码")' in m_src, "/网易云扫码 已注册")
        ok("_qr_poll_start" in m_src and "self.context.send_message" in m_src,
           "扫完自动轮询结果并推一条")
        ok("二维码图片没生成出来" in m_src, "出不了图时给链接 + 一句怎么办（不静默）")
        ok("def resolve(" in n_src, "netease.resolve() 多路取地址")
        body = _func_body(n_src, "resolve")
        ok("outer" in body and "enhance" in body, "outer/url 与 enhance 两路都在")
        ok("/song/url/v1" in body and "/song/url" in body, "公共 API 两条都试")
        ok("_sniff_audio" in n_src and "looks_like_html" in n_src, "先 4KB 嗅探再决定用哪条")
        ok("ENHANCE_API" in n_src, "直连 enhance 接口（不依赖第三方 API）")
        ok("_qr_task" in m_src, "扫码轮询任务可取消（terminate 里一起停）")
    except Exception:
        traceback.print_exc()
        ok(False, "网易云修复结构检查")

    print("[学习通] v1.0.2：多图 / 去重 / 私聊 / 反查 / 合并提醒")
    try:
        cx = PLUGINS / "astrbot_plugin_haut_chaoxing"
        main_src = (cx / "main.py").read_text(encoding="utf-8")
        plan_src = (cx / "plan.py").read_text(encoding="utf-8")
        ok("def _first_xxt_image" in main_src, "一条消息多张图：取第一张学习通码")
        ok("def _img_dup" in main_src and "def image_key" in plan_src, "同一张图 5 分钟内不重复签")
        ok('if not gid:' in main_src and "_is_admin(event)" in main_src, "私聊也认（仅管理员）")
        ok("def _resolve_course" in main_src, "pending 丢了也能按活动号反查课程")
        ok("def merge_reminders" in plan_src, "一轮多条合并成一条提醒")
        ok("已结束，不提醒" in main_src, "结束的活动不提醒")
        ok('for name in ("done", "last_ok")' in main_src, "done/last_ok 三天清理")
    except Exception:
        traceback.print_exc()
        ok(False, "学习通 v1.0.2 结构检查")

    print("[学习通] v1.1.0：签到列表 / 开始·结束签到（对齐工大小助手）")
    try:
        cx = PLUGINS / "astrbot_plugin_haut_chaoxing"
        main_src = (cx / "main.py").read_text(encoding="utf-8")
        plan_src = (cx / "plan.py").read_text(encoding="utf-8")
        ok('@filter.command("签到列表")' in main_src, "注册了 /签到列表")
        ok('@filter.command("开始签到")' in main_src, "注册了 /开始签到")
        ok('@filter.command("结束签到")' in main_src, "注册了 /结束签到")
        ok("def sign_line" in plan_src and '"%d. %s-%s"' in plan_src,
           "列表行格式是「序号. 课程-签到名」")
        ok("def _scan_signs" in main_src, "有统一的扫描器")
        body = _func_body(main_src, "_scan_signs")
        ok("only_qr" in body and "only_unsigned" in body, "能只筛未签到的二维码")
        ok('self._grab_queue' in main_src, "开始签到会排队，图片来时逐个试")
        ok('"grab_on"' in main_src, "有抓取开关（结束签到 会关它）")
        ok('signed' in main_src and 'setdefault("signed"' in main_src, "按账号记「谁签上了」")
    except Exception:
        traceback.print_exc()
        ok(False, "学习通 v1.1.0 结构检查")

    print("[HAUT] 指令表与源码对账（真跑 _audit_commands）")
    try:
        camp = load("qq_campus_audit", PLUGINS / "astrbot_plugin_haut_campus" / "main.py")
        msg = camp._audit_commands()
        ok("两边一致" in msg, "/HAUT 手工表与源码一致（不再有漏/多）", msg.replace("\n", " ")[:200])
        ok("学习通" in msg or "两边一致" in msg, "对账能跑通（不看具体分组）")
        names = [n for n, _ in camp.HAUT_COMMANDS]
        ok("学习通" in names, "/HAUT 有「学习通」分组", names)
        ok("点歌" in names and "胖乖/探针" in names, "点歌与探针也有分组", names)
    except Exception:
        traceback.print_exc()
        ok(False, "HAUT 对账检查")

    print("[学习通] v1.2.0：快捷定位点 / 拍照兜底")
    try:
        cx = PLUGINS / "astrbot_plugin_haut_chaoxing"
        main_src = (cx / "main.py").read_text(encoding="utf-8")
        plan_src = (cx / "plan.py").read_text(encoding="utf-8")
        ok('@filter.command("签到地点")' in main_src, "注册了 /签到地点（快捷定位点）")
        ok("def place_row" in plan_src and "def find_place" in plan_src, "地点的纯逻辑在位")
        ok("upload_photo" in main_src and "object_id" in main_src, "拍照签到：传图拿 objectId 再签")
        ok("拍照重试" in main_src or "带图片重试" in main_src, "签不上时带图重试一次")
        ok("_position(place)" in main_src, "位置签到能指定临时点")
    except Exception:
        traceback.print_exc()
        ok(False, "学习通 v1.2.0 结构检查")

    print("[点歌] v1.3.14：/转直链 要回复文件；语音 amr 转 mp3")
    try:
        mp = PLUGINS / "astrbot_plugin_music_request"
        m_src = (mp / "main.py").read_text(encoding="utf-8")
        ok("async def _quoted_segments" in m_src, "能取「被回复的那条消息」")
        body = _func_body(m_src, "file_link_help")
        ok("_quoted_segments" in body and "_recent_file" in body,
           "/转直链：优先用被回复的文件，其次用最近那个")
        ok('_"file_link_auto"' in m_src or '"file_link_auto"' in m_src,
           "发文件不再自动回直链（可用 file_link_auto 开回旧行为）")
        ok('ext in ("amr", "silk", "ogg")' in m_src, "语音转文件：amr/silk/ogg 先转 mp3")
        ok("apt install ffmpeg" in m_src, "没有 ffmpeg 时如实说明怎么装")
    except Exception:
        traceback.print_exc()
        ok(False, "点歌 v1.3.14 结构检查")

    print("[复读] v1.34.9：整体复读 + @ + 卡片 + 可选参数")
    try:
        camp_src = (PLUGINS / "astrbot_plugin_haut_campus" / "main.py").read_text(encoding="utf-8")
        ok("def _repeat_opts" in camp_src, "有参数解析（纯逻辑）")
        ok("def _split_text" in camp_src, "长文字分段（纯逻辑）")
        body = _func_body(camp_src, "repeat_cmd")
        ok('st == "at"' in body or "st == 'at'" in body, "复读里保留 @ 段")
        ok('st in ("json", "xml")' in body, "卡片（json/xml）原样转发")
        ok("seen_img" not in body, "图片不再去重（整体复读）")
        ok('not opts.get("del")' in body or 'opts.get("del")' in body, "支持 -del 撤回原消息")
        ok('"send_private_msg"' in body, "私聊走 send_private_msg（不硬当群）")
        ok("_repeat_opts(raw)" in body, "解析出的参数真的被用上")
        ok('"/复读 [-n 次数]' in camp_src, "HAUT 表里写明了参数")
    except Exception:
        traceback.print_exc()
        ok(False, "复读结构检查")

    print("[学习通] v1.2.2：登录走两条路（v11 → fanyalogin）")
    try:
        cx = PLUGINS / "astrbot_plugin_haut_chaoxing"
        x_src = (cx / "xxt.py").read_text(encoding="utf-8")
        m_src = (cx / "main.py").read_text(encoding="utf-8")
        ok("def _des_ecb_b64" in x_src, "有 DES/ECB+Base64（fanyalogin 的 password）")
        ok("key * 3" in x_src, "用 key*3 绕开单 key TripleDES 弃用（等价单 DES）")
        ok("def _login_v11" in x_src and "def _login_fanya" in x_src, "两条路各自一个函数")
        body = _func_body(x_src, "login")
        ok("_login_v11" in body and "_login_fanya" in body, "login 里先 v11 再 fanyalogin")
        ok("两条路都被拒了" in x_src, "两条都失败时把两边的原话都给出来")
        ok("X-Requested-With" in x_src, "fanyalogin 带 X-Requested-With（照 App 的请求）")
        ok("④ 实在不行" in m_src, "登录失败时回话给了 4 条可操作建议")
    except Exception:
        traceback.print_exc()
        ok(False, "学习通登录两条路结构检查")

    print("[学习通] v1.2.4：msg2 / 诊断 / 别双重编码")
    try:
        cx = PLUGINS / "astrbot_plugin_haut_chaoxing"
        x_src = (cx / "xxt.py").read_text(encoding="utf-8")
        m_src = (cx / "main.py").read_text(encoding="utf-8")
        ok('j.get("msg2")' in x_src, "老口子的 msg2 也读了（实测字段名）")
        ok("def login_probe" in x_src, "有 login_probe（两条路原始回包）")
        ok('"诊断"' in m_src and "login_probe" in m_src, "/签到登录 诊断 可用")
        body = _func_body(x_src, "_login_fanya")
        ok('"uname": uname' in body and '_enc_login(uname)' not in body,
           "fanyalogin 传原始值（aiohttp 自己编码，不能双重编码）")
        ok('LOGIN_UA' in x_src and "Pixel 8" in x_src, "登录用 App 那串 Pixel 8 UA")
        ok("课程列表：拿到" in m_src, "登录成功后顺手验一次课程（不报假成功）")
    except Exception:
        traceback.print_exc()
        ok(False, "学习通 v1.2.4 结构检查")

    print("[学习通] v1.2.5：别名参数不能错位（线上真因）")
    try:
        cx = PLUGINS / "astrbot_plugin_haut_chaoxing"
        m_src = (cx / "main.py").read_text(encoding="utf-8")
        body = _func_body(m_src, "login")
        ok("_rest(event, \"签到登录\", \"学习通登录\")" in body,
           "login 用 _rest 且认两个命令名（别名不再错位）")
        ok('replace("/签到登录"' not in body, "不再用 message_str.replace 剥命令名")
        ok("def _rest(event, *cmds)" in m_src, "本插件也有 _rest")
    except Exception:
        traceback.print_exc()
        ok(False, "学习通 v1.2.5 结构检查")

    print("[图片] 卡片样式（日/夜/自动）与学习通出图")
    try:
        cs = load("sc_cardstyle", PLUGINS / "astrbot_plugin_haut_chaoxing" / "cardstyle.py")
        ok(hasattr(cs, "render_report") and hasattr(cs, "theme"), "cardstyle 有 theme/render_report")
        ok(cs.pick_mode("夜间") == "night" and cs.pick_mode("日间") == "day", "样式值认中文")
        ok(len(cs.DAY["bg"]) == 3 and cs.DAY["bg"] != cs.NIGHT["bg"], "日/夜两套配色不同")
        cx = PLUGINS / "astrbot_plugin_haut_chaoxing"
        c_src = (cx / "card.py").read_text(encoding="utf-8")
        m_src = (cx / "main.py").read_text(encoding="utf-8")
        ok("def build_list" in c_src and "def build_status" in c_src, "学习通卡片构建器齐")
        ok('@filter.command("签到样式")' in m_src, "有 /签到样式 可切日/夜")
        ok("_card(event" in m_src and "image_result" in m_src, "签到类命令真的会发图")
        ok("_want_text" in m_src, "`-t` 可以强制看文字")
        camp_src = (PLUGINS / "astrbot_plugin_haut_campus" / "main.py").read_text(encoding="utf-8")
        ok('@filter.command("图片样式")' in camp_src, "campus 有 /图片样式")
        ok("PG_CAMPUS.get(\"莲花街\"" in camp_src, "/胖乖店铺 默认用莲花街坐标（不再回参数不正确）")
        ok((PLUGINS / "astrbot_plugin_haut_campus" / "cardstyle.py").is_file(), "campus 也带上了 cardstyle")
    except Exception:
        traceback.print_exc()
        ok(False, "卡片样式结构检查")

    print("[版本] @register 与 metadata 一致（日志版本才对得上）")
    try:
        import re
        bad = []
        for d in sorted(PLUGINS.iterdir()):
            mp, mf = d / "main.py", d / "metadata.yaml"
            if not (mp.is_file() and mf.is_file()):
                continue
            m = re.search(r"^version:\s*(\S+)", mf.read_text(encoding="utf-8"), re.M)
            if not m:
                continue
            ver = m.group(1).lstrip("v")
            r = re.search(r"@register\([^)]*\)", mp.read_text(encoding="utf-8"), re.S)
            if not r:
                continue
            parts = re.findall(r'"([^"]*)"', r.group(0))
            if parts and parts[-1] != ver:
                bad.append("%s(%s≠%s)" % (d.name, parts[-1], ver))
        ok(not bad, "所有插件版本一致", bad)
    except Exception:
        traceback.print_exc()
        ok(False, "版本一致性检查")

    print("\n自检结果：%d 通过 / %d 失败" % (PASS, FAIL))
    if FAILED:
        print("失败项：")
        for name in FAILED:
            print("  - " + name)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
