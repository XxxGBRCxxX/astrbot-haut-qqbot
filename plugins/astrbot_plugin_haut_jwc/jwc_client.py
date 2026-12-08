"""河工大教务系统客户端（照 com.haut.assistant 的实现抄的，纯 Python）。

来源：工大小助手 `net/LoginApi.kt` / `net/ZfHttp.kt` / `net/api/TimetableApi.kt`。
那份代码是拿**真实账号逐跳实测**过的，注释里写清了每一步为什么这么写，
所以这里不做"优化"，只做等价翻译 —— 包括那些看起来多余的地方。

## 登录链路（河工大真正的路）

    GET  https://jwglxt.haut.edu.cn/sso/jhlogin
     304→ https://mapp.haut.edu.cn/cas/login?service=https%3A%2F%2Fjwglxt.haut.edu.cn%2Fsso%2Fjhlogin
    解析 form#fm1 → action / lt / execution / _eventId
    POST action  username=学号  password={gilight}_<Base64(明文)>
                 lt=<页面值>  execution=<页面值或 e1s1>  _eventId=submit
     30x→ https://jwglxt.haut.edu.cn/sso/jhlogin?ticket=…
   成功判据：不再停在 cas/login，也不含 id="loginForm"

**正方自带的那张登录页（login_slogin.html）"对任何输入都回用户名或密码不正确"**
—— 工大小助手用真账号做了八个用例（错口令/真口令/不存在学号/空 body/乱写 csrftoken），
响应逐字节相同。所以这里**不做** RSA 那条回落，省得给你一个"密码错了"的假象。

## 业务接口

  POST /jwglxt/kbcx/xskbcx_cxXsKb.html?gnmkdm=N2151      form: xnm, xqm, kzlx=ck   → JSON.kbList
  POST /jwglxt/cjcx/cjcx_cxDgXscj.html?doType=query&gnmkdm=N305005  → JSON.items
  GET  /jwglxt/kbcx/xskbcx_cxXskbcxIndex.html?gnmkdm=N2151  → 页面里选中的学期

几个必须照抄的坑：
  · `xnm`/`xqm` 必须原样用教务给的值（`2026` / `3`），不要美化成 `2026-2027`；
  · `jcs` 是 `"3-4"` 这种范围字符串，解析不出来就留空，**不能默认成第 1 节**；
  · `xqj` 不在 1..7 的行整行丢掉（教务会用 8 表示"时间待定"）。
"""

from pathlib import Path
import base64
import hashlib
import json
import re
from urllib.parse import urljoin

try:
    import aiohttp
except Exception:
    aiohttp = None

BASE = "https://jwglxt.haut.edu.cn"
CAS_ENTRY_PATH = "/sso/jhlogin"
CAS_DEFAULT_EXECUTION = "e1s1"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

TIMETABLE_PATH = "/jwglxt/kbcx/xskbcx_cxXsKb.html?gnmkdm=N2151"
SEMESTER_FORM_PATH = "/jwglxt/kbcx/xskbcx_cxXskbcxIndex.html?gnmkdm=N2151"
GRADE_PATH = "/jwglxt/cjcx/cjcx_cxDgXscj.html?doType=query&gnmkdm=N305005"

HIDDEN_RE = re.compile(r'<input[^>]+name="([^"]+)"[^>]*value="([^"]*)"', re.I)
FORM_ACTION_RE = re.compile(r'<form[^>]+action="([^"]+)"', re.I)
OPTION_SELECTED_RE = re.compile(
    r'<option[^>]*value="([^"]+)"[^>]*selected[^>]*>(.*?)</option>', re.I | re.S)


# ── 纯函数（可单测）
def encode_password(plain: str) -> str:
    """CAS 的密码编码：`{gilight}_` + Base64(UTF-8 明文)。"""
    return "{gilight}_" + base64.b64encode((plain or "").encode("utf-8")).decode("ascii")


def upgrade_https(url: str) -> str:
    if url.lower().startswith("http://"):
        return "https://" + url[len("http://"):]
    return url


def parse_cas_form(html: str, page_url: str) -> dict:
    """从认证页里取 action 与隐藏字段（lt / execution / _eventId）。"""
    action = ""
    m = FORM_ACTION_RE.search(html or "")
    if m:
        action = urljoin(page_url, m.group(1).replace("&amp;", "&"))
    hidden = {k: v for k, v in HIDDEN_RE.findall(html or "")}
    return {
        "action": action or page_url,
        "lt": hidden.get("lt", ""),
        "execution": hidden.get("execution", "") or CAS_DEFAULT_EXECUTION,
        "eventId": hidden.get("_eventId", "") or "submit",
        "service": hidden.get("service", ""),
    }


def looks_like_cas(html: str) -> bool:
    low = (html or "").lower()
    return "cas/login" in low or 'id="fm1"' in low or ("name=\"password\"" in low and "name=\"username\"" in low)


def cas_error(html: str) -> str:
    """CAS 页面上的报错文字（有就回，没有回空串）。"""
    text = re.sub(r"<[^>]+>", " ", html or "")
    text = re.sub(r"\s+", " ", text)
    m = re.search(r"(用户名|密码|账号|账户|学号)[^。！？]{0,20}(错误|不正确|无效|锁定|过期)", text)
    return m.group(0)[:60] if m else ""


def period_range(raw: str):
    """`"3-4"` → (3,4)；`"3"` → (3,3)；认不出 → (0,0)。"""
    t = (raw or "").strip()
    if not t:
        return 0, 0
    parts = re.split(r"[-~—]", t)
    try:
        a = int(parts[0].strip())
    except Exception:
        return 0, 0
    b = a
    if len(parts) > 1:
        try:
            b = int(parts[1].strip())
        except Exception:
            b = a
    if a <= 0:
        return 0, 0
    return (a, a if b < a else b)


def parse_timetable_json(body: str):
    """kbList → 课程列表（day 从 0 开始；jcs 解析不出来整行丢掉）。"""
    try:
        data = json.loads(body)
    except Exception:
        return None
    rows = data.get("kbList") or data.get("items") or []
    if not isinstance(rows, list):
        return []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("kcmc") or row.get("courseName") or "").strip()
        if not name:
            continue
        try:
            day = int(row.get("xqj") or 0)
        except Exception:
            continue
        if not (1 <= day <= 7):      # 8 = 时间待定，整行丢掉
            continue
        s, e = period_range(str(row.get("jcs") or row.get("jc") or ""))
        if s <= 0:
            continue
        out.append({
            "day": day - 1,
            "start": s,
            "end": e,
            "name": name,
            "room": str(row.get("cdmc") or row.get("jxdd") or "").strip(),
            "teacher": str(row.get("xm") or "").strip(),
            "weeks": str(row.get("zcd") or "").strip(),
        })
    return out


def parse_grades_json(body: str):
    try:
        data = json.loads(body)
    except Exception:
        return None
    rows = data.get("items") or []
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        name = str(r.get("kcmc") or "").strip()
        if not name:
            continue
        out.append({
            "name": name,
            "score": str(r.get("cj") or r.get("zpcj") or "").strip(),
            "credit": str(r.get("xf") or "").strip(),
            "term": str(r.get("xqmmc") or "").strip(),
        })
    return out


def parse_semester(html: str):
    """从表单页里拿教务认的当前学期：返回 (xnm, xqm)，读不到回 ("","")."""
    opts = OPTION_SELECTED_RE.findall(html or "")
    picked = [v for v, _ in opts if v]
    # 页面顺序：先学年下拉，再学期下拉
    xnm = picked[0] if len(picked) > 0 else ""
    xqm = picked[1] if len(picked) > 1 else ""
    return xnm, xqm



# ── 周次解析（照 WeekParser.kt 的宽松扫描，不做整串正则）
def parse_weeks(raw: str):
    """返回 (周次集合, 单双标记) —— ("1-16周(单)" → ({1..16}, "odd")). 认不出回空集。"""
    text = (raw or "").strip()
    if not text:
        return set(), ""
    if "未安排" in text:
        return set(), ""

    def parity_of(seg: str) -> str:
        if "单" in seg:
            return "odd"
        if "双" in seg:
            return "even"
        return ""

    weeks = set()
    parity = parity_of(text)
    # 按逗号/顿号分段，每段里找 a-b 或单个数字
    for seg in re.split(r"[,，、;；]", text):
        seg_parity = parity_of(seg) or parity
        nums = [int(n) for n in re.findall(r"\d{1,2}", seg)]
        if not nums:
            continue
        # 括号优先级：`len(nums) >= 2 and ("-" in seg or "~" in seg or "至" in seg)`
        # 原来写的是 `A and B or C or D`，只要带「~」或「至」就进区间分支，
        # 而那段里只有一个数字时 nums[1] 直接 IndexError，整条课表解析失败（2026-10-29 修）
        has_range_sep = ("-" in seg or "~" in seg or "至" in seg or "－" in seg)
        if len(nums) >= 2 and has_range_sep:
            a, b = nums[0], nums[1]
            if b < a:
                a, b = b, a
            rng = range(a, b + 1)
        else:
            rng = [nums[0]]
        for w in rng:
            if seg_parity == "odd" and w % 2 == 0:
                continue
            if seg_parity == "even" and w % 2 == 1:
                continue
            if 1 <= w <= 40:
                weeks.add(w)
    return weeks, parity


# ── 日期规范化（2026-09-01 / 2026年9月1日 / 2026/9/1 → 2026-09-01）
DATE_RE = re.compile(r"(20\d{2})\s*[-年/.]\s*(\d{1,2})\s*[-月/.]\s*(\d{1,2})")


def canonical_date(text: str):
    m = DATE_RE.search(text or "")
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if not (1 <= mo <= 12 and 1 <= d <= 31):
        return None
    return "%04d-%02d-%02d" % (y, mo, d)


# 学期范围那句话（照 CalendarText.TERM_RE 抄，宽容点也一样）
TERM_RE = re.compile(
    r"(\d{4})-(\d{4})\s*学年\s*(?:第)?\s*([一二三四1-4])\s*学期\s*[（(]\s*(\S{6,12}?)\s*至\s*(\S{6,12}?)\s*[)）]")
RCSTR_RE = re.compile(r"<input[^<>]*?id\s*=\s*[\"']rcStr[\"'][^<>]*?>", re.I)
VALUE_RE = re.compile(r"value\s*=\s*[\"']([^\"']*)[\"']", re.I)


def parse_term(html: str):
    """从校历页拿学期：返回 {label, xnm, start, end}，拿不到就 start=''。"""
    t = html or ""
    m = TERM_RE.search(t)
    if m:
        start = canonical_date(m.group(4))
        end = canonical_date(m.group(5))
        if start and end:
            return {
                "label": m.group(0)[:60],
                "xnm": "%s-%s" % (m.group(1), m.group(2)),
                "term": m.group(3),
                "start": start,
                "end": end,
            }
    # 退路：页面上只要有「开学」附近一个日期，就用它
    near = re.search(r"开学[^0-9]{0,12}(20\d{2}\s*[-年/.]\s*\d{1,2}\s*[-月/.]\s*\d{1,2})", t)
    if near:
        d = canonical_date(near.group(1))
        if d:
            return {"label": "开学日", "xnm": "", "term": "", "start": d, "end": ""}
    return {"label": "", "xnm": "", "term": "", "start": "", "end": ""}


def parse_calendar_events(html: str):
    """校历 rcStr 里的条目：!two! 分隔事件、!one! 分隔字段 → [{name,start,end,place,note}]"""
    m = RCSTR_RE.search(html or "")
    raw = ""
    if m:
        v = VALUE_RE.search(m.group(0))
        raw = v.group(1) if v else ""
    if not raw:
        return []
    out = []
    for chunk in raw.split("!two!"):
        parts = chunk.split("!one!")
        if len(parts) < 4:
            continue
        name = parts[1].strip()
        s, e = canonical_date(parts[2]), canonical_date(parts[3])
        if not name or not s or not e or e < s:
            continue
        out.append({"name": name[:40], "start": s, "end": e,
                    "place": parts[4].strip()[:20] if len(parts) > 4 else "",
                    "note": parts[5].strip()[:30] if len(parts) > 5 else ""})
    return out


CALENDAR_PATH = "/jwglxt/xtgl/index_cxAreaFive.html"
# 考试安排：**只能用 GET + doType=query**（POST 回 901；不带 doType 回的是查询表单）
EXAM_PATH = "/jwglxt/kwgl/kscx_cxXsksxxIndex.html?gnmkdm=N358105"

# 教务字段 → 中文栏目（照 ExamTable.LABELS；认不出就原样显示键名，不猜）
EXAM_LABELS = {
    "kcmc": "课程", "kcmcShow": "课程", "kc": "课程", "kch": "课程号",
    "ksrq": "考试日期", "kssj": "开考时间", "sjsj": "预计考试时间", "kssc": "考试时长",
    "ksdd": "考试地点", "jsmc": "考场", "cdmc": "考场", "zwh": "座位号",
    "ksyq": "考试要求", "ksfs": "考试方式", "bzxx": "备注", "ksmc": "考试名称",
    "zjkjs": "主监考教师", "fjkjs": "副监考教师", "xzb": "行政班",
}

EXAM_ORDER = ["课程", "考试日期", "开考时间", "考场", "座位号", "考试方式", "考试名称", "备注"]


def parse_exam_json(body: str):
    """jqGrid 的 {"items":[...]} → 考试列表；不是 JSON 回 None（区别于"空数组=还没排考"）。"""
    try:
        data = json.loads(body)
    except Exception:
        return None
    items = data.get("items") or data.get("rows") or []
    if not isinstance(items, list):
        return []
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        row = {}
        for k, v in it.items():
            label = EXAM_LABELS.get(k, k)
            if v not in (None, ""):
                row[label] = str(v).strip()
        if row:
            out.append(row)
    return out


def format_exam_row(row: dict) -> str:
    """按 EXAM_ORDER 拼一行；没有的栏目跳过。"""
    when = " ".join(x for x in (row.get("考试日期", ""), row.get("开考时间", "")) if x)
    where = row.get("考场") or row.get("考试地点") or ""
    bits = [row.get("课程") or "（未写课程）"]
    if when:
        bits.append(when)
    if where:
        bits.append(where)
    if row.get("座位号"):
        bits.append("座位 " + row["座位号"])
    if row.get("考试方式"):
        bits.append(row["考试方式"])
    if row.get("备注"):
        bits.append("备注：" + row["备注"])
    return "　".join(bits)


def course_in_week(course: dict, week: int) -> bool:
    """这门课在本周上不上：周次解析不出来就**当作上**（宁可多显示，也不漏课）。"""
    raw = course.get("weeks") or ""
    weeks, _ = parse_weeks(raw)
    if not weeks:
        return True
    return week in weeks



# ── 完美校园智能水电（河南工业大学 customerCode 见“学校编码”表）
# POST https://xqh5.17wanxiao.com/smartWaterAndElectricityService/SWAEServlet
#   query: param={"cmd":"getbindroom","account":"<学号>"} & customerCode=43 & method=getbindroom
# 回包: {"code_":0,"sign":"...","result_":"true","body":"<又是一段 JSON 字符串>","message_":"获取成功！"}
WANXIAO_URL = "https://xqh5.17wanxiao.com/smartWaterAndElectricityService/SWAEServlet"
HAUT_CUSTOMER_CODE = 43


def unwrap_wanxiao(payload) -> dict:
    """完美校园的回包是套娃：外层 dict，body 里还是 JSON 字符串。尽量解开到能看的那一层。"""
    if not isinstance(payload, dict):
        return {"ok": False, "raw": payload, "note": "回包不是 JSON 对象"}
    ok = str(payload.get("code_", payload.get("code", ""))) in ("0", "200")
    message = payload.get("message_") or payload.get("message") or ""
    inner, note = None, ""
    body = payload.get("body")
    for _ in range(3):                      # 最多扒三层，防手抖死循环
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except Exception:
                note = "body 不是 JSON 字符串"
                break
        else:
            break
    inner = body
    return {"ok": ok, "message": message, "inner": inner, "note": note, "raw": payload}


def parse_rooms(inner):
    """把 getbindroom 的 body 解析成房间列表：[{name, verify, odd, use}]。

    真实结构两种都见过：
      · 多间：{"roomlist": [{"roomfullname": "...", "roomverify": "99-5--20-24603",
                            "detaillist": [{"odd": "196.86", "use": "10066.2"}]}, ...]}
      · 单间：直接是 {"roomfullname": "...", "roomverify": "...", "detaillist": [...]}
    """
    if not isinstance(inner, dict):
        return []
    raw = inner.get("roomlist")
    if not isinstance(raw, list):
        raw = [inner] if inner.get("roomverify") or inner.get("roomfullname") else []
    out = []
    for r0 in raw:
        if not isinstance(r0, dict):
            continue
        verify = str(r0.get("roomverify") or "").strip()
        if not verify:
            continue
        odd, use = "", ""
        det = r0.get("detaillist")
        if isinstance(det, list) and det and isinstance(det[0], dict):
            odd = str(det[0].get("odd") or "")
            use = str(det[0].get("use") or "")
        out.append({"name": str(r0.get("roomfullname") or verify),
                    "verify": verify, "odd": odd, "use": use})
    return out


def parse_water(inner):
    """把 h5_getstuindexpage（房间详情）解析成 dict。

    真实结构：{"roomfullname": "E02公寓电控-1325", "roomverify": "102-19--85-1325",
              "modlist": [{"devicename": "DDS1351电控", "odd": 10, "todayuse": 2,
                           "price": "0.56", "status": 1,
                           "weekuselist": [{"date": "10-15", "use": 4.3}, ...],
                           "sumbuy": 10.0, "sumsub": 0, "monthuselist": [...]}]}
    """
    if not isinstance(inner, dict):
        return {}
    mods = inner.get("modlist") or []
    m0 = mods[0] if (isinstance(mods, list) and mods and isinstance(mods[0], dict)) else {}
    week = []
    for w in (m0.get("weekuselist") or [])[-7:]:
        if isinstance(w, dict):
            week.append((str(w.get("date") or ""), w.get("use")))
    month = []
    for w in (m0.get("monthuselist") or [])[-3:]:
        if isinstance(w, dict):
            month.append((str(w.get("yearmonth") or ""), w.get("monthuse")))
    def num(v):
        try:
            return float(v)
        except Exception:
            return None
    return {
        "room": str(inner.get("roomfullname") or inner.get("roomverify") or ""),
        "verify": str(inner.get("roomverify") or ""),
        "device": str(m0.get("devicename") or "电控"),
        "odd": num(m0.get("odd")),
        "today": num(m0.get("todayuse")),
        "price": str(m0.get("price") or ""),
        "status": m0.get("status"),
        "week": week,
        "month": month,
        "sumbuy": num(m0.get("sumbuy")),
    }


def guess_rooms(inner):
    """兼容旧调用：只回房间名（verify 优先）。"""
    return [r["verify"] for r in parse_rooms(inner)]


def guess_money(inner):
    """详情接口 → [(标签, 值)]；认不出回空列表（不猜）。"""
    w = parse_water(inner)
    if not w:
        return []
    out = []
    if w.get("room"):
        out.append(("房间", w["room"]))
    if w.get("odd") is not None:
        out.append(("剩余", ("%.2f 元" % w["odd"]) if w["odd"] < 10000 else str(w["odd"])))
    if w.get("today") is not None:
        out.append(("今日用电", "%s 度" % w["today"]))
    if w.get("price"):
        out.append(("电价", "%s 元/度" % w["price"]))
    if w.get("sumbuy") is not None:
        out.append(("累计充值", "%.2f 元" % w["sumbuy"]))
    if w.get("week"):
        out.append(("近 7 天", "、".join("%s %s" % (d, u) for d, u in w["week"][-7:])))
    return out

def normalize_device_status(detail: dict) -> dict:
    """pg_hono 的 statusFromDetail 口径（抄自 src/lib/devices.ts）。"""
    if not isinstance(detail, dict):
        return {"kind": "unknown", "text": "认不出", "remain": 0}
    code = "" if detail.get("deviceErrorCode") is None else str(detail.get("deviceErrorCode"))
    remain = max(0, int(detail.get("remainTime") or 0))
    if not code and remain == 0:
        kind = "idle"
    elif code == "2" or remain > 0:
        kind = "running"
    elif code == "7":
        kind = "reserved"
    elif code == "4111":
        kind = "disabled"
    elif code in ("4204", "99"):
        kind = "offline"
    elif code in ("-100", "4000", "4107", "5023"):
        kind = "fault"
    else:
        kind = "unknown"
    text = {"idle": "空闲", "running": "使用中", "reserved": "已预约",
            "disabled": "已停用", "offline": "离线", "fault": "故障", "unknown": "状态未知"}[kind]
    return {"kind": kind, "text": text, "remain": remain,
            "name": detail.get("name") or "", "msg": detail.get("deviceErrorMsg") or ""}


# ── WakeUp 分享口令「直接」解码（vendored: airline233/WakeUp2ICS 的 wakeup_share_sim.py）
# 链路：读 APK 里的签名与 public_token → signA → /pluto/app/antispam 取 signB → token
#      → /share_schedule/getv2 → RC4 解密 → 课表 JSON
# **必须有 WakeUp APK**（签名从 APK 里取）；没有就明说，不假装能解。
WAKEUP_ANTISPAM = "https://api.wakeup.fun/pluto/app/antispam"
WAKEUP_SHARE = "https://api.wakeup.fun/share_schedule/getv2"


def _apk_candidates(apk_path: str):
    """把配置里的路径展开成要试的候选。

    插件实际位置：<AstrBot>/data/plugins/<插件名>/，所以相对路径按这些根依次找：
      插件目录 → plugins 目录 → data 目录 → AstrBot 根 → cwd → cwd 的上级。
    以 data/ 开头的（WebUI 文件面板里显示的那种）再把 data/ 去掉试一次
      —— 面板里的 data/wakeup/wakeup.apk 真身是 <AstrBot>/data/wakeup/wakeup.apk。
    """
    raw = (apk_path or "").strip().strip('"').strip("'")
    if not raw:
        return []
    rel = raw.replace("\\", "/")
    p = Path(rel)
    if p.is_absolute() or raw.startswith("/"):
        return [p]

    here = Path(__file__).resolve().parent
    roots = [here, here.parent]
    try:
        roots += [here.parents[1], here.parents[2]]
    except Exception:
        pass
    roots += [Path.cwd(), Path.cwd().parent]
    out = [r / p for r in roots]
    if rel.startswith("data/"):
        rest = rel[len("data/"):]
        for r in roots:
            out.append(r / rest)
    seen, uniq = set(), []
    for c in out:
        k = str(c)
        if k not in seen:
            seen.add(k)
            uniq.append(c)
    return uniq


def resolve_apk(apk_path: str):
    """返回第一个真实存在的 APK 路径（找不到回 None）。"""
    for p in _apk_candidates(apk_path):
        try:
            if p.is_file():
                return p
        except Exception:
            continue
    return None


def wakeup_ready(apk_path: str) -> bool:
    try:
        import requests  # noqa
        import cryptography  # noqa
    except Exception:
        return False
    return resolve_apk(apk_path) is not None


def wakeup_diagnose(apk_path: str) -> dict:
    """把「为什么不能用」说清楚：依赖 / 文件 / 可读性 / APK 结构。"""
    info = {"configured": (apk_path or "").strip(), "deps": [], "missing_deps": [],
            "resolved": "", "size_mb": 0.0, "ok": False, "reason": "", "apk": {}}
    for mod in ("requests", "cryptography"):
        try:
            __import__(mod)
            info["deps"].append(mod)
        except Exception:
            info["missing_deps"].append(mod)
    if not info["configured"]:
        info["reason"] = "没有配置 `wakeup_apk_path`"
        return info
    path = resolve_apk(info["configured"])
    if path is None:
        seen, tried = set(), []
        for p in _apk_candidates(info["configured"]):
            key = str(p)
            if key not in seen:
                seen.add(key)
                tried.append(key)
        info["reason"] = "配的路径在**容器里不存在**（试过：%s）" % "、".join(tried)
        return info
    info["resolved"] = str(path)
    try:
        info["size_mb"] = round(path.stat().st_size / 1048576.0, 1)
    except Exception:
        pass
    try:
        sim = _load_wakeup_sim()
        info["apk"] = sim.parse_manifest_info(path) or {}
        info["apk"]["channel"] = sim.read_apk_text_entry(path, "assets/channel") or ""
        token = sim.read_public_token(path) or ""
        info["apk"]["token_ok"] = bool(token)
        chars, entry = sim.read_signature_chars(path)
        info["apk"]["cert"] = entry
        info["apk"]["cert_of"] = hashlib.md5(chars.encode("utf-8")).hexdigest()[:12]
    except Exception as e:
        info["reason"] = "文件在，但读不出签名/token：%s（%s）" % (e, type(e).__name__)
        return info
    if info["missing_deps"]:
        info["reason"] = "缺 Python 库：%s" % "、".join(info["missing_deps"])
        return info
    info["ok"] = True
    info["reason"] = "可用"
    return info


def _load_wakeup_sim():
    """按路径加载同目录下的 wakeup_sim 模块（避免包导入问题）。"""
    import importlib.util
    mod_path = Path(__file__).resolve().parent / "wakeup_sim.py"
    spec = importlib.util.spec_from_file_location("wakeup_sim_mod", mod_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _wakeup_common_args(cuid, adid, channel, public_token):
    from types import SimpleNamespace
    return SimpleNamespace(
        area="", screensize="1080x2400", cuid=cuid, city="", abis="arm64-v8a",
        channel=channel, app_bit="64", device_id="", public_token=public_token,
        adid=adid, province="", app_id="wakeup", download_type="1",
        sdk=35, device="Pixel 7", brand="google", operatorid="",
    )


def _extract_sign_b(text: str) -> str:
    import json as _json
    payload = _json.loads(text)
    candidate = payload.get("data")
    if isinstance(candidate, dict):
        candidate = candidate.get("data")
    if not isinstance(candidate, str):
        result_obj = payload.get("result")
        candidate = result_obj.get("data") if isinstance(result_obj, dict) else None
    if not isinstance(candidate, str) or not candidate:
        raise ValueError("antispam 回包里没有 signB")
    return candidate


def wakeup_direct(code: str, apk_path: str, android_id: str = "0000000000000000"):
    """同步执行（调用方用 to_thread 包）。返回 (schedule_json, 错误说明)。"""
    import importlib.util
    import requests

    sim_path = Path(__file__).parent / "wakeup_sim.py"
    if not sim_path.exists():
        return None, "缺少 wakeup_sim.py"
    spec = importlib.util.spec_from_file_location("wakeup_sim", sim_path)
    sim = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sim)

    apk = Path(apk_path)
    if not apk.exists():
        return None, "找不到 WakeUp APK（配置 wakeup_apk_path）"
    manifest = sim.parse_manifest_info(apk)
    channel = sim.read_apk_text_entry(apk, "assets/channel") or ""
    public_token = sim.read_public_token(apk)
    if not public_token:
        return None, "APK 里没找到 public_token"
    signature_chars, _cert = sim.read_signature_chars(apk)

    cuid = sim.cuid_from_android_id(android_id)
    adid = sim.adid_from_android_id(android_id)
    sign_a, rand10, _plain = sim.make_sign_a(cuid, signature_chars)
    common = sim.make_common_params(_wakeup_common_args(cuid, adid, channel, public_token), manifest)

    session = requests.Session()
    try:
        a = sim.build_antispam_request(sign_a, common)
        ra = sim.post_form(WAKEUP_ANTISPAM, a["body"], 15, session=session, cuid=cuid, did="", adid=adid)
        if ra.status_code != 200:
            return None, "antispam 回了 HTTP %d" % ra.status_code
        token, _ = sim.token_from_sign_b(_extract_sign_b(ra.text), rand10)

        sh = sim.build_share_request(code, token, manifest.get("version_code"), common, did="")
        rs = sim.post_form(WAKEUP_SHARE, sh["body"], 15, session=session, cuid=cuid, did="", adid=adid)
        if rs.status_code != 200:
            return None, "拉课表回了 HTTP %d（口令可能过期）" % rs.status_code
        decrypted = sim.decrypt_response_data(rs.text, sh["rc4_key"])
    except Exception as e:
        return None, "解码链路出错：%s（%s）" % (e, type(e).__name__)
    finally:
        try:
            session.close()
        except Exception:
            pass

    if isinstance(decrypted, dict) and "plain_json" in decrypted:
        return decrypted["plain_json"], ""
    if isinstance(decrypted, dict) and decrypted.get("error"):
        return None, "解密失败：%s" % decrypted.get("error")
    return None, "解密后没有课表 JSON"


def _wakeup_rows_legacy(rows):
    """老结构（直接给 courses 数组）的兜底解析。"""
    def pick(d, *keys):
        for k in keys:
            if k in d and d[k] not in (None, ""):
                return d[k]
        return None

    out, bad = [], 0
    for r in rows:
        if not isinstance(r, dict):
            continue
        name = pick(r, "name", "courseName", "course")
        day = pick(r, "day", "weekday", "dayOfWeek")
        start = pick(r, "startNode", "start", "node", "startSection")
        count = pick(r, "nodeCount", "length", "sectionCount", "step")
        end = pick(r, "endNode", "end", "endSection")
        try:
            day, start = int(day), int(start)
            end = int(end) if end is not None else start + int(count or 1) - 1
        except Exception:
            bad += 1
            continue
        if not name or not (1 <= day <= 7):
            bad += 1
            continue
        out.append({"day": day - 1, "start": start, "end": max(start, end),
                    "name": str(name)[:40],
                    "room": str(pick(r, "room", "place", "classroom") or "")[:24],
                    "weeks": str(pick(r, "weeks", "weekStr", "weekText") or "")})
    return out, (("有 %d 条认不出" % bad) if bad else "")


def _weeks_label(ranges):
    """[(6,19),(21,22)] → "6-19,21-22"；单周直接写数字。"""
    merged = []
    for a, b in sorted(ranges):
        a, b = int(a), int(b or a)
        if b < a:
            a, b = b, a
        if merged and a <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return ",".join(str(a) if a == b else "%d-%d" % (a, b) for a, b in merged)


def parse_wakeup_share(raw):
    """WakeUp 分享体（shareData 的多行 JSON）→ (settings, nodes, meta, defs, insts)。

    真实结构（2026-10 抓包，v6.5.4）共 5 段，用「有哪个键」来认，不靠行号：
      1. {"courseLen":45,"name":"默认",...}                      ← 表格设置
      2. [{"node":1,"startTime":"08:30","endTime":"09:15"}, ...]  ← 节次时间
      3. {"school":"河南工业大学","startDate":"2026-9-2",...}    ← 表元信息
      4. [{"id":0,"courseName":"高等数学B（一）",...}, ...]      ← 课程名表
      5. [{"id":0,"day":1,"startNode":1,"step":2,"startWeek":6,
           "endWeek":19,"room":"...","teacher":"..."}, ...]      ← 课程实例（id 引用第 4 段）
    """
    settings, nodes, meta, defs, insts = {}, [], {}, [], []
    text = raw
    if isinstance(text, str):
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if isinstance(obj, dict):
                if "courseLen" in obj:
                    settings = obj
                elif "startDate" in obj or "tableName" in obj:
                    meta = obj
            elif isinstance(obj, list) and obj:
                head = obj[0]
                if isinstance(head, dict):
                    if "courseName" in head:
                        defs = obj
                    elif "node" in head:
                        nodes = obj
                    elif "startNode" in head:
                        insts = obj
    return settings, nodes, meta, defs, insts


def convert_wakeup(courses_json, sections=None):
    """WakeUp 课表 → 课程列表。返回 (rows, note, meta)。

    rows: [{day(0-6), start, end, name, room, weeks, teacher}]
    meta: {"start_date": "2026-9-2", "school": "...", "table_name": "...", "sections": {节点: (开始, 结束)}}
    """
    payload = courses_json
    raw = None
    if isinstance(payload, dict) and "shareData" in payload:
        raw = payload["shareData"]
    elif isinstance(payload, str):
        raw = payload

    if raw:
        settings, nodes, table_meta, defs, insts = parse_wakeup_share(raw)
        if insts:
            name_of = {d.get("id"): d.get("courseName") for d in defs if isinstance(d, dict)}
            grouped = {}
            for x in insts:
                if not isinstance(x, dict):
                    continue
                try:
                    day = int(x.get("day"))
                    start = int(x.get("startNode"))
                    step = int(x.get("step") or 1)
                except Exception:
                    continue
                if not (1 <= day <= 7) or start < 1:
                    continue
                name = str(name_of.get(x.get("id")) or "").strip()
                if not name:
                    continue
                key = (day - 1, start, start + step - 1, name)
                g = grouped.setdefault(key, {"room": "", "teacher": "", "ranges": []})
                if not g["room"] and x.get("room"):
                    g["room"] = str(x["room"])
                if not g["teacher"] and x.get("teacher"):
                    g["teacher"] = str(x["teacher"])
                sw = x.get("startWeek")
                ew = x.get("endWeek")
                if sw:
                    g["ranges"].append((int(sw), int(ew or sw)))
            rows = []
            for (day, start, end, name), g in sorted(grouped.items()):
                rows.append({"day": day, "start": start, "end": end, "name": name[:40],
                             "room": g["room"][:24], "teacher": g["teacher"][:16],
                             "weeks": _weeks_label(g["ranges"]) if g["ranges"] else ""})
            sec = {}
            for n in nodes:
                if not isinstance(n, dict):
                    continue
                try:
                    st, et = str(n["startTime"]), str(n["endTime"])
                    # WakeUp 的节点表有 60 个槽位，没用到的全是 00:00，别当成真节次
                    if not st or st == "00:00" or et == "00:00":
                        continue
                    sec[int(n["node"])] = (st, et)
                except Exception:
                    continue
            meta = {"start_date": str(table_meta.get("startDate") or ""),
                    "school": str(table_meta.get("school") or ""),
                    "table_name": str(table_meta.get("tableName") or ""),
                    "max_week": table_meta.get("maxWeek") or 0,
                    "sections": sec}
            note = "识别到 %d 条课程（%d 门）" % (len(rows), len({r["name"] for r in rows}))
            if meta["start_date"]:
                note += "，表里写的开学日是 %s" % meta["start_date"]
            return rows, note, meta
        # 认不出新结构就退回老解析
        rows, note = _wakeup_rows_legacy([raw] if isinstance(raw, str) else raw)
        return rows, note or "没认出 WakeUp 分享体结构", {}

    # 兼容：调用方直接给 courses 数组或 {"courses":[...]}
    rows = []
    if isinstance(payload, dict):
        for key in ("courses", "courseList", "list", "data", "schedule"):
            v = payload.get(key)
            if isinstance(v, list):
                rows = v
                break
    elif isinstance(payload, list):
        rows = payload
    if not rows:
        return [], "课表 JSON 里没找到课程数组", {}
    out, note = _wakeup_rows_legacy(rows)
    return out, note, {}


# ── 客户端
class ZfClient:
    def __init__(self, base: str = BASE, timeout: int = 20):
        self.base = (base or BASE).rstrip("/")
        self.timeout = timeout
        self.session = None

    async def __aenter__(self):
        if aiohttp is None:
            raise RuntimeError("服务器缺 aiohttp（pip install aiohttp）")
        self.session = aiohttp.ClientSession(
            headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
            cookie_jar=aiohttp.CookieJar(unsafe=True),   # 跨 jwglxt/mapp 两个域
        )
        return self

    async def __aexit__(self, *exc):
        if self.session:
            await self.session.close()
            self.session = None

    async def _follow(self, url: str, method: str = "GET", data=None, hops: int = 8):
        """手动跟跳：每一跳把 http 升成 https（正方会回 http://jwglxt…/sso/jhlogin?ticket=…）。"""
        url = upgrade_https(url)
        last = None
        for _ in range(hops):
            kw = {"allow_redirects": False, "timeout": aiohttp.ClientTimeout(total=self.timeout)}
            if method == "POST":
                async with self.session.post(url, data=data, **kw) as r:
                    body = await r.text(errors="ignore")
                    last = (r.status, body, url, dict(r.headers))
            else:
                async with self.session.get(url, **kw) as r:
                    body = await r.text(errors="ignore")
                    last = (r.status, body, url, dict(r.headers))
            status, body, cur, headers = last
            loc = headers.get("Location") or headers.get("location")
            if status in (301, 302, 303, 307, 308) and loc:
                url = upgrade_https(urljoin(cur, loc))
                method = "GET"
                data = None
                continue
            return last
        return last

    async def login(self, sid: str, password: str):
        """返回 (ok, 消息)。密码只在这一次请求里用。"""
        entry = self.base + CAS_ENTRY_PATH
        status, body, cur, _ = await self._follow(entry)
        if not looks_like_cas(body):
            return False, "打开统一身份认证页失败（HTTP %s）。教务系统可能在校内网，先连 WebVPN。" % status

        f = parse_cas_form(body, cur)
        payload = {
            "username": (sid or "").strip(),
            "password": encode_password(password),   # ← 明文只在这里出现一次
            "execution": f["execution"],
            "_eventId": f["eventId"],
        }
        if f["lt"]:
            payload["lt"] = f["lt"]

        status, body2, cur2, _ = await self._follow(f["action"], method="POST", data=payload)
        payload["password"] = None            # 立刻丢掉

        back = looks_like_cas(body2) or "login_slogin" in cur2 or 'id="loginForm"' in body2
        if back:
            why = cas_error(body2) or "认证没通过（页面没写原因）"
            if "验证码" in body2 or "captcha" in body2.lower():
                why += "\n认证页出现验证码：需要人工登录一次，自动化过不去"
            return False, why
        self.xnm, self.xqm = await self.semester()
        return True, "登录成功"

    async def semester(self):
        status, body, _, _ = await self._follow(self.base + SEMESTER_FORM_PATH)
        return parse_semester(body)

    async def timetable(self, xnm: str = "", xqm: str = ""):
        xnm = xnm or getattr(self, "xnm", "")
        xqm = xqm or getattr(self, "xqm", "")
        form = {"xnm": xnm, "xqm": xqm, "kzlx": "ck"}
        status, body, _, _ = await self._follow(self.base + TIMETABLE_PATH, method="POST", data=form)
        rows = parse_timetable_json(body)
        if rows is None:
            return None, "课表接口回的不是 JSON（可能需要重新登录，或学校换版了）"
        return rows, ""

    async def calendar(self):
        """拉校历页（首页区域五），回 (term dict, events list)。"""
        status, body, _, _ = await self._follow(self.base + CALENDAR_PATH)
        return parse_term(body), parse_calendar_events(body)

    async def exam(self, xnm: str = "", xqm: str = ""):
        """考试安排。返回 (rows|None, 说明)。None = 回的不是 JSON（改版/掉登录）。"""
        xnm = xnm or getattr(self, "xnm", "")
        xqm = xqm or getattr(self, "xqm", "")
        q = self.base + EXAM_PATH + "&doType=query"
        if xnm:
            q += "&xnm=%s&xqm=%s" % (xnm, xqm)
        status, body, _, _ = await self._follow(q)
        rows = parse_exam_json(body)
        if rows is None:
            return None, "考试页回的不是 JSON（可能改版或登录掉了）"
        return rows, ""

    async def wanxiao(self, cmd: str, account: str, room: str = "", customer_code: int = HAUT_CUSTOMER_CODE):
        """完美校园智能水电（2026-10-21 按官方开放文档 apifox 逐字段验证）

        两个接口同一个 Servlet，全靠 query 上的 param/method 区分：

          ① cmd=getbindroom          param={"cmd":"getbindroom","account":"学号"}
             返回 body 里是 roomlist（多间）或单间对象，含 roomverify / roomfullname / detaillist

          ② cmd=getroomstatus（详情） param={"cmd":"h5_getstuindexpage","roomverify":"…",
                                            "account":"学号","timestamp":"yyyyMMddHHmmss000"}
             **method 要写 h5_getstuindexpage**，并且多带一个 `command=JBSWaterElecService`

        ⚠️ 三个坑（都踩过）：
          · 参数名是 **`customercode`（全小写）**；写成 `customerCode` 一律回 code_ 55「无效的参数」
          · 详情接口的 cmd 不是 getroomstatus，而是 h5_getstuindexpage
          · 要带 Origin / Referer(/userwaterelecmini/index.html) / X-Requested-With: com.newcapec.mobile.ncp
        """
        import datetime
        import json as _json

        cc = str(customer_code)
        method = cmd
        extra = {}
        if cmd == "getbindroom":
            param = {"cmd": "getbindroom", "account": str(account)}
        else:
            ts = datetime.datetime.now().strftime("%Y%m%d%H%M%S000")
            param = {"cmd": "h5_getstuindexpage", "roomverify": str(room),
                     "account": str(account), "timestamp": ts}
            method = "h5_getstuindexpage"
            extra["command"] = "JBSWaterElecService"

        q = {"param": _json.dumps(param, ensure_ascii=False), "customercode": cc, "method": method}
        q.update(extra)
        headers = {
            "User-Agent": ("Mozilla/5.0 (Linux; Android 14; wv) AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Version/4.0 Chrome/127.0.6533.103 Mobile Safari/537.36 Wanxiao/5.8.6"),
            "Accept": "*/*",
            "Origin": "https://xqh5.17wanxiao.com",
            "X-Requested-With": "com.newcapec.mobile.ncp",
            "Referer": "https://xqh5.17wanxiao.com/userwaterelecmini/index.html",
            "content-type": "application/x-www-form-urlencoded",
        }
        url = self.base_wanxiao if hasattr(self, "base_wanxiao") else WANXIAO_URL
        try:
            async with self.session.post(url, params=q, data=b"", headers=headers,
                                         timeout=aiohttp.ClientTimeout(total=20)) as r:
                status = r.status
                text = await r.text(errors="ignore")
        except Exception as e:
            return {"ok": False, "message": "网络失败：%s（%s）" % (e, type(e).__name__),
                    "raw": "%s: %s" % (type(e).__name__, e), "note": "请求失败"}
        try:
            payload = _json.loads(text)
        except Exception:
            return {"ok": False, "message": "回包不是 JSON（HTTP %d）" % status,
                    "raw": "HTTP %d｜%s" % (status, text[:200]), "note": "回包不是 JSON"}
        return unwrap_wanxiao(payload)

    async def grades(self, xnm: str = "", xqm: str = ""):
        xnm = xnm or getattr(self, "xnm", "")
        xqm = xqm or getattr(self, "xqm", "")
        form = {"xnm": xnm, "xqm": xqm, "kzlx": "ck"}
        status, body, _, _ = await self._follow(self.base + GRADE_PATH, method="POST", data=form)
        rows = parse_grades_json(body)
        if rows is None:
            return None, "成绩接口回的不是 JSON（可能需要重新登录）"
        return rows, ""
