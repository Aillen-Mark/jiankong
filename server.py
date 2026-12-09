#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
基于 ReID 的多媒体教师身份识别系统 —— 演示服务
纯 Python 标准库实现：静态页面 + 电子班牌课表接口代理 + 本地缓存

启动:  python3 server.py [--port 8090]
访问:  http://127.0.0.1:8090
"""
import argparse
import base64
import csv
import datetime as dt
import hashlib
import hmac
import io
import json
import os
import re
import secrets as _secrets_mod
import socketserver
import sys
import threading
import time
import urllib.request
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, unquote

# --- 听课状态模块（由 deploy_state.py 注入）---
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools"))
try:
    import att_state_api
except Exception:
    att_state_api = None


ROOT = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(ROOT, "web")
DATA = os.path.join(ROOT, "data")

# ---- v3 出勤聚合接口（R5，见 tools/att_api.py）----
try:
    import sys as _sys_att
    if os.path.join(ROOT, "tools") not in _sys_att.path:
        _sys_att.path.insert(0, os.path.join(ROOT, "tools"))
    import att_api as _att_api
except Exception:
    _att_api = None

CACHE = os.path.join(DATA, "cache")
FACE_STATUS = os.path.join(DATA, "face-status.json")
FACE_EVENTS = os.path.join(DATA, "face-events")
FACE_SNAPS = os.path.join(DATA, "face-snaps")
TEACHER_PHOTOS = os.path.join(DATA, "teacher-photos")

# ---- 凭据外部化：优先环境变量，其次 local_secrets.json（已被 .gitignore 排除） ----
_LOCAL_SECRETS = {}
try:
    with open(os.path.join(ROOT, "local_secrets.json"), encoding="utf-8") as _f:
        _LOCAL_SECRETS = json.load(_f)
except (FileNotFoundError, ValueError):
    pass


def secret(key, default=""):
    """取配置：环境变量 > local_secrets.json > 默认值。"""
    val = os.environ.get(key)
    if val:
        return val
    val = _LOCAL_SECRETS.get(key)
    return default if val in (None, "") else val


API = secret("ROSTER_API")
HUB = secret("CAM_HUB")                                    # 服务端访问取流中枢
HUB_PUBLIC = os.environ.get("CAM_HUB_PUBLIC", HUB)          # 浏览器访问取流中枢的地址

HEADERS = {
    "applyId": secret("ROSTER_APPLY_ID"),
    "secretKey": secret("ROSTER_SECRET_KEY"),
    "Content-Type": "application/json",
}
PAGE_SIZE = 1000
CACHE_TTL_TODAY = 1800      # 当天数据 30 分钟
CACHE_TTL_PAST = 86400 * 7  # 历史数据 7 天

# ---- 多媒体教室刷卡信息（学生行为分析系统_多媒体教室刷卡信息）
CARD_API = secret("CARD_API")
CARD_HEADERS = {
    "applyId": secret("CARD_APPLY_ID"),
    "secretKey": secret("CARD_SECRET_KEY"),
    "Content-Type": "application/json",
}
CARD_TTL_TODAY = 120        # 刷卡记录变化快，当天 2 分钟
CARD_TTL_PAST = 86400 * 7

_lock = threading.Lock()
_day_cache = {}   # date -> {"ts": float, "rows": [...]}
_card_cache = {}  # date -> {"ts": float, "rows": [...]}
_refreshing = set()
_cards_refreshing = set()

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}


# ---------------------------------------------------------------- 数据访问
def api_query(payload, timeout=30):
    req = urllib.request.Request(API, data=json.dumps(payload).encode(), headers=HEADERS, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_day(date):
    """拉取某天全部课表（分页），返回 rows"""
    payload = {
        "page": 1,
        "pagesize": PAGE_SIZE,
        "params": {
            "kssj": [
                {"relation": "and", "logic": ">=", "value": f"{date} 00:00:00"},
                {"relation": "and", "logic": "<=", "value": f"{date} 23:59:59"},
            ]
        },
    }
    rows, page = [], 1
    while page <= 12:
        payload["page"] = page
        d = api_query(payload)
        batch = (d.get("data") or {}).get("Rows") or []
        rows.extend(batch)
        if len(batch) < PAGE_SIZE:
            break
        page += 1
    return rows


def ttl_of(date):
    return CACHE_TTL_TODAY if date == dt.date.today().isoformat() else CACHE_TTL_PAST


def _save_cache(date, rows):
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, f"schedule-{date}.json")
    ts = time.time()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"ts": ts, "date": date, "rows": rows}, f, ensure_ascii=False)
    os.replace(tmp, path)
    with _lock:
        _day_cache[date] = {"ts": ts, "rows": rows}


def _bg_refresh(date):
    """后台刷新，不阻塞请求"""
    with _lock:
        if date in _refreshing:
            return
        _refreshing.add(date)
    def run():
        try:
            rows = fetch_day(date)
            _save_cache(date, rows)
            print(f"  [cache] {date} 已刷新 {len(rows)} 条")
        except Exception as e:  # noqa: BLE001
            print(f"  [cache] {date} 刷新失败: {e}")
        finally:
            with _lock:
                _refreshing.discard(date)
    threading.Thread(target=run, daemon=True).start()


def load_day(date, force=False):
    """stale-while-revalidate：优先返回缓存，过期则后台刷新"""
    path = os.path.join(CACHE, f"schedule-{date}.json")
    now = time.time()
    ttl = ttl_of(date)

    with _lock:
        hit = _day_cache.get(date)
    if hit and not force:
        if now - hit["ts"] < ttl:
            return hit["rows"], "memory"
        _bg_refresh(date)
        return hit["rows"], "memory-stale"

    if os.path.exists(path) and not force:
        try:
            with open(path, encoding="utf-8") as f:
                obj = json.load(f)
            rows = obj["rows"]
            with _lock:
                _day_cache[date] = {"ts": obj.get("ts", 0), "rows": rows}
            if now - obj.get("ts", 0) >= ttl:
                _bg_refresh(date)
                return rows, "disk-stale"
            return rows, "disk"
        except Exception:  # noqa: BLE001
            pass

    # 无任何缓存：阻塞拉取
    rows = fetch_day(date)
    _save_cache(date, rows)
    return rows, "api"


BUILDING_RE = re.compile(r"^(.*?楼|.*?场|.*?馆|.*?中心|.*?室)(\d+)?$")


# ---------------------------------------------------------------- 刷卡数据
def card_api_query(payload, timeout=40):
    req = urllib.request.Request(CARD_API, data=json.dumps(payload).encode(), headers=CARD_HEADERS, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_cards(date):
    """拉取某天全部刷卡记录（分页）"""
    payload = {
        "page": 1,
        "pagesize": 1000,
        "order": {"skjlid": "ASC"},
        "params": {
            "sktzsj": [
                {"relation": "and", "logic": ">=", "value": f"{date} 00:00:00",
                 "format": "to_timestamp(sktzsj,'YYYY-MM-DD HH24:MI:SS')"},
                {"relation": "and", "logic": "<=", "value": f"{date} 23:59:59",
                 "format": "to_timestamp(sktzsj,'YYYY-MM-DD HH24:MI:SS')"},
            ]
        },
    }
    rows, page = [], 1
    while page <= 3:
        payload["page"] = page
        d = card_api_query(payload)
        batch = (d.get("data") or {}).get("Rows") or []
        rows.extend(batch)
        if len(batch) < 1000:
            break
        page += 1
    return rows


def _save_card_cache(date, rows):
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, f"cards-{date}.json")
    ts = time.time()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"ts": ts, "date": date, "rows": rows}, f, ensure_ascii=False)
    os.replace(tmp, path)
    with _lock:
        _card_cache[date] = {"ts": ts, "rows": rows}


def _card_bg_refresh(date):
    with _lock:
        if date in _cards_refreshing:
            return
        _cards_refreshing.add(date)

    def run():
        try:
            rows = fetch_cards(date)
            _save_card_cache(date, rows)
            print(f"  [cards] {date} 已刷新 {len(rows)} 条")
        except Exception as e:  # noqa: BLE001
            print(f"  [cards] {date} 刷新失败: {e}")
        finally:
            with _lock:
                _cards_refreshing.discard(date)
    threading.Thread(target=run, daemon=True).start()


def load_day_cards(date, force=False):
    """刷卡记录按天缓存，策略同课表：先返回、后台刷新"""
    path = os.path.join(CACHE, f"cards-{date}.json")
    now = time.time()
    ttl = CARD_TTL_TODAY if date == dt.date.today().isoformat() else CARD_TTL_PAST

    with _lock:
        hit = _card_cache.get(date)
    if hit and not force:
        if now - hit["ts"] < ttl:
            return hit["rows"], "memory"
        _card_bg_refresh(date)
        return hit["rows"], "memory-stale"

    if os.path.exists(path) and not force:
        try:
            with open(path, encoding="utf-8") as f:
                obj = json.load(f)
            rows = obj["rows"]
            with _lock:
                _card_cache[date] = {"ts": obj.get("ts", 0), "rows": rows}
            if now - obj.get("ts", 0) >= ttl:
                _card_bg_refresh(date)
                return rows, "disk-stale"
            return rows, "disk"
        except Exception:  # noqa: BLE001
            pass

    try:
        rows = fetch_cards(date)
    except Exception as e:  # noqa: BLE001
        # 接口不可用时退回已有缓存（哪怕是过期的），没有就返回空
        if hit:
            print(f"  [cards] {date} 拉取失败，沿用旧缓存: {e}")
            return hit["rows"], "memory-fallback"
        return [], f"error: {e}"
    _save_card_cache(date, rows)
    return rows, "api"


PERSON_RE = re.compile(r"^(.*)\((\d+)\)$")


def parse_dt(s):
    """'2026-10-21 08:02:18' -> datetime；兼容服务器上的 Python 3.6（无 fromisoformat）"""
    try:
        return dt.datetime.strptime((s or "")[:19], "%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        return None


def parse_person(s):
    """'谭艳艳(613060)' -> ('谭艳艳', '613060')"""
    m = PERSON_RE.match(s or "")
    if not m:
        return (s or "").strip(), ""
    return m.group(1).strip(), m.group(2).strip()


def load_device_map():
    """读卡设备 -> 教室 的推断映射（tools/build_device_map.py 生成）

    只保留有基本证据的映射：至少 2 票且最高票占比 ≥ 50%，
    票数太低的只在原始文件里留档，不参与界面判定，避免把教室名显示错。
    """
    try:
        with open(os.path.join(DATA, "device-rooms.json"), encoding="utf-8") as f:
            obj = json.load(f)
    except Exception:  # noqa: BLE001
        return {"devices": {}, "summary": {}}
    raw = obj.get("devices") or {}
    kept = {
        k: v for k, v in raw.items()
        if v.get("room") and v.get("votes", 0) >= 2 and v.get("ratio", 0) >= 0.5
    }
    obj["devices"] = kept
    obj["summary"] = dict(obj.get("summary") or {}, kept=len(kept), dropped=len(raw) - len(kept))
    return obj


DEVICE_MAP = load_device_map()
DEVICE_ROOM = {k: v["room"] for k, v in (DEVICE_MAP.get("devices") or {}).items() if v.get("room")}
ROOM_DEVICES = {}
for _dev, _room in DEVICE_ROOM.items():
    ROOM_DEVICES.setdefault(_room, []).append(_dev)


ACTION = {"0": "拔卡", "1": "插卡"}


def enrich_cards(rows):
    """刷卡原始记录 -> 界面字段；并把同一 (设备, 人) 的插卡/拔卡配成一次使用"""
    out = []
    for r in rows:
        name, no = parse_person(r.get("iccardjlid"))
        t = (r.get("sktzsj") or "")[:19]
        dev = r.get("deviceid") or ""
        out.append({
            "id": r.get("skjlid"),
            "time": t,
            "date": t[:10],
            "hm": t[11:16],
            "person": name,
            "staffNo": no,
            "cardNo": r.get("iccardkh"),
            "actionCode": r.get("skqqm"),
            "action": ACTION.get(r.get("skqqm"), f"码{r.get('skqqm')}"),
            # 插卡成功=1、拔卡正常=0，255 才是读卡异常
            "ok": r.get("sqskjgm") in ("0", "1"),
            "resultCode": r.get("sqskjgm"),
            "verify": "在线" if r.get("skyzmsm") == "0" else "离线",
            "device": dev,
            "room": DEVICE_ROOM.get(dev, ""),
            "durationMin": None,
            "openTime": None,
        })
    out.sort(key=lambda x: (x["time"] or "", x["id"] or ""))

    # 配对：同一个人在同一台设备上「插卡 -> 拔卡」算一次使用
    open_ev = {}
    for c in out:
        if c["actionCode"] not in ("0", "1"):
            continue
        key = (c["device"], c["staffNo"] or c["person"])
        if c["actionCode"] == "1":
            open_ev[key] = c
        elif c["actionCode"] == "0" and key in open_ev:
            o = open_ev.pop(key)
            d0 = parse_dt(o["time"])
            d1 = parse_dt(c["time"])
            if d0 and d1:
                o["durationMin"] = int((d1 - d0).total_seconds() // 60)
    out.reverse()  # 最新的在前
    return out


JUDGE_BEFORE_MIN = 40      # 开课前 40 分钟内插卡算按时
JUDGE_AFTER_MIN = 15       # 开课后 15 分钟内插卡仍算


def _shift(s, minutes):
    d = parse_dt(s)
    if not d:
        return s
    return (d + dt.timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")


def _delay(t, start):
    """刷卡时间相对开课时间的分钟差（负=提前）"""
    a, b = parse_dt(t), parse_dt(start)
    if not a or not b:
        return None
    return int((a - b).total_seconds() // 60)


def judge_courses(raw_rows, cards):
    """刷卡侧的中间判定（cardStatus）：正常上课 / 借卡上课 / 代课 / 未刷卡 / 无刷卡数据

    最终 status 由 fuse_status() 融合课表教师、刷卡工号、人脸工号后覆盖；
    本函数只负责判断“这张卡是谁的、和课表教师是否一致”。
    规则（只用刷卡数据可以支撑的部分，其余不下结论）：
      · 授课教师本人的卡在本教室、开课前 40 分钟~开课后 15 分钟内插卡成功 -> 正常上课
      · 本教室该时段刷的是别人的卡：
          持卡人此刻在别的教室也有课  -> 借卡上课（卡被借出）
          持卡人此刻没有别的课        -> 代课（疑似持卡人代上）
      · 本教室当天有人用过卡、但该时段没有任何插卡 -> 未刷卡（是否缺课需中控/ReID 核实）
      · 本教室没有读卡设备，或当天一次都没刷过   -> 无刷卡数据（不下判定）
    """
    by_room = {}
    for c in cards:
        if c["actionCode"] == "1" and c["ok"] and c["room"]:
            by_room.setdefault(c["room"], []).append(c)

    # 当天该教室有没有人用过卡：整天都没人刷，说明这套设备当天没被使用，
    # 不能据此判「缺课」，只能算「无刷卡数据」。
    active_rooms = set(by_room)

    # 当天一条刷卡记录都没有：接口未同步或数据中断，不能判成「全校缺课」
    if not cards:
        note = "当天接口无刷卡记录（可能尚未同步）"
        return {r.get("id"): {"status": "无刷卡数据", "cardNote": note, "judgeBy": "none"} for r in raw_rows}

    teacher_courses = {}
    teacher_by_name = {}
    for r in raw_rows:
        if r.get("jgh"):
            teacher_courses.setdefault(r["jgh"], []).append(r)
        if r.get("xm"):
            teacher_by_name.setdefault(r["xm"], []).append(r)

    def is_teacher(card, teacher_no, teacher_name):
        """卡号能对上工号就算本人；卡里没有工号时（部分老卡只写姓名）退化为姓名比对"""
        if teacher_no and card["staffNo"]:
            return card["staffNo"] == teacher_no
        return bool(teacher_name) and card["person"] == teacher_name

    def busy_elsewhere(card, room, start):
        """持卡人此刻是否在别的教室上课"""
        courses = teacher_courses.get(card["staffNo"], []) if card["staffNo"] else teacher_by_name.get(card["person"], [])
        for r in courses:
            if r.get("jsbh") == room:
                continue
            s = (r.get("kssj") or "")[:19]
            if _shift(start, -15) <= s <= _shift(start, 30):
                return r
        return None

    out = {}
    for r in raw_rows:
        rid = r.get("id")
        room = (r.get("jsbh") or "").strip()
        teacher_no = (r.get("jgh") or "").strip()
        teacher_name = (r.get("xm") or "").strip()
        start = (r.get("kssj") or "")[:19]
        res = {
            "status": "无刷卡数据",
            "cardTime": "",
            "cardUser": "",
            "cardStaffNo": "",
            "cardNo": "",
            "cardDelay": None,
            "cardDuration": None,
            "cardRoom": room,
            "cardNote": "该教室未接读卡设备",
            "judgeBy": "none",
        }
        if not room or not start:
            out[rid] = res
            continue
        lo, hi = _shift(start, -JUDGE_BEFORE_MIN), _shift(start, JUDGE_AFTER_MIN)
        cands = [c for c in by_room.get(room, []) if lo <= c["time"] <= hi]
        mine = [c for c in cands if is_teacher(c, teacher_no, teacher_name)]
        if mine:
            c = sorted(mine, key=lambda x: x["time"])[0]
            res.update({
                "status": "正常上课",
                "cardTime": c["time"],
                "cardUser": c["person"],
                "cardStaffNo": c["staffNo"],
                "cardNo": c["cardNo"],
                "cardDelay": _delay(c["time"], start),
                "cardDuration": c["durationMin"],
                "cardNote": "本人刷卡",
                "judgeBy": "card",
            })
        elif cands:
            c = sorted(cands, key=lambda x: x["time"])[0]
            other = busy_elsewhere(c, room, start)
            res.update({
                "status": "借卡上课" if other else "代课",
                "cardTime": c["time"],
                "cardUser": c["person"],
                "cardStaffNo": c["staffNo"],
                "cardNo": c["cardNo"],
                "cardDelay": _delay(c["time"], start),
                "cardDuration": c["durationMin"],
                "cardNote": (f"持卡人同时在{other.get('jsbh')}有课" if other else "持卡人此时段无课"),
                "judgeBy": "card",
            })
        elif room in active_rooms:
            res.update({"status": "未刷卡", "cardNote": "该教室当天有人刷卡，本节时段无插卡", "judgeBy": "card"})
        else:
            res["cardNote"] = "该教室当天无任何插卡记录" if ROOM_DEVICES.get(room) else "该教室未接读卡设备"
        out[rid] = res
    return out


def split_room(jsbh):
    """把教室编号拆成（教学楼, 房间号）
    '教学四楼4209' -> ('教学四楼', '4209')
    '综合楼C区C204' -> ('综合楼C区', 'C204')
    '长清校区篮球场' -> ('长清校区篮球场', '')
    '00201'        -> ('', '00201')
    """
    s = (jsbh or "").strip()
    if not s:
        return "", ""
    m = re.match(r"^(.*?(?:楼|场|馆|中心))(\d+[A-Za-z]?)?$", s)
    if m and m.group(1):
        return m.group(1), (m.group(2) or "")
    m = re.match(r"^(.*?[^\dA-Za-z])([A-Za-z]?\d+[A-Za-z]?)$", s)
    if m and m.group(1):
        return m.group(1), m.group(2)
    return "", s


CN_NUM_BUILDING = re.compile(r"^教学(\d)楼$")


try:
    sys.path.insert(0, os.path.join(ROOT, "tools")) if os.path.join(ROOT, "tools") not in sys.path else None
    from room_util import canon_room as _canon_room_name
except Exception:
    def _canon_room_name(name):
        return str(name or "").strip()


_ENR_CACHE = {"key": None, "byJxb": {}, "byJxbSrc": {}, "byClass": {}}


def _enrollment_lookup():
    """读取 enrollment.json（按 mtime 缓存；测试隔离 ATTENDANCE_DIR 时不串用生产分母）。"""
    p = _att_data_path("ATTENDANCE_ENROLLMENT", "enrollment.json")
    if not os.path.isfile(p):
        return {}, {}, {}
    try:
        stat = os.stat(p)
        key = (p, stat.st_mtime_ns, stat.st_size)
        if key == _ENR_CACHE["key"]:
            return _ENR_CACHE["byJxb"], _ENR_CACHE["byJxbSrc"], _ENR_CACHE["byClass"]
        with open(p, "r", encoding="utf-8") as f:
            raw = json.load(f) or {}
        _ENR_CACHE["byJxb"] = raw.get("byJxb") or {}
        _ENR_CACHE["byJxbSrc"] = raw.get("byJxbSource") or {}
        _ENR_CACHE["byClass"] = raw.get("byClass") or {}
        _ENR_CACHE["key"] = key
        return _ENR_CACHE["byJxb"], _ENR_CACHE["byJxbSrc"], _ENR_CACHE["byClass"]
    except Exception:
        return {}, {}, {}


_ESTIMATED_ENROLLMENT_SOURCES = {"observed_max", "course_peak", "single_peak", "seat_cap", "room_peak"}


def _course_expected(value, source):
    n = _att_int(value)
    source = _att_str(source)
    if n and n > 0 and source not in _ESTIMATED_ENROLLMENT_SOURCES:
        return n, source or "enrollment"
    return None, ""


def enrich(rows, cards=None):
    """课表原始行 -> 界面字段；status 由刷卡记录判定（不再用哈希模拟）"""
    cards = cards or []
    judged = judge_courses(rows, cards)
    by_jxb, by_jxb_src, _ = _enrollment_lookup()
    out = []
    for r in rows:
        b, room = split_room(r.get("jsbh"))
        j = judged.get(r.get("id"), {})
        rname = r.get("jsmc") or b + room or r.get("jsbh") or ""
        jx = str(r.get("jxbjh") or "").strip()
        exp, exp_src = _course_expected(by_jxb.get(jx), by_jxb_src.get(jx))
        out.append(
            {
                "id": r.get("id"),
                "jxbjh": jx,
                "date": (r.get("kssj") or "")[:10],
                "start": r.get("kssj"),
                "end": r.get("jssj"),
                "period": r.get("jc"),
                "course": r.get("kcmc"),
                "courseNo": r.get("kch"),
                "teacher": r.get("xm"),
                "teacherNo": r.get("jgh"),
                "college": r.get("yxmc"),
                "class": r.get("bjmc"),
                "room": r.get("jsbh"),
                # roomName = 教务的 jsmc（教室全名，如「明德楼312」）。
                # room 是 jsbh（常为纯房间号 00201），classrooms.name 是全名，
                # 二者对不上会导致「该教室今日课表」永远 0 节。前端匹配一律用 roomName。
                "roomName": rname,
                "canonRoom": _canon_room_name(rname),
                "expected": int(exp) if exp else None,
                "expectedSource": exp_src,
                "building": b,
                "roomNo": room,
                "campus": "千佛山校区" if r.get("xqh") == "01" else ("长清校区" if r.get("xqh") == "02" else ""),
                "weeks": r.get("kkzc"),
                "oddEven": r.get("dsz"),
                "weekday": r.get("xqj"),
                # 判定（来源：多媒体教室刷卡信息；随后由 fuse_status 融合人脸）
                "status": j.get("status", "无刷卡数据"),
                "cardStatus": j.get("status", "无刷卡数据"),
                "statusReason": j.get("cardNote", ""),
                "cardTime": j.get("cardTime", ""),
                "cardUser": j.get("cardUser", ""),
                "cardStaffNo": j.get("cardStaffNo", ""),
                "cardNo": j.get("cardNo", ""),
                "cardDelay": j.get("cardDelay"),
                "cardDuration": j.get("cardDuration"),
                "cardNote": j.get("cardNote", ""),
                "judgeBy": j.get("judgeBy", "none"),
            }
        )
    return sorted(out, key=lambda x: (x["start"] or "", x["room"] or ""))


JUDGE_ORDER = ["正常上课", "正常上课（未刷卡）", "正常上课（仅刷卡）", "借卡上课", "代课", "待核实"]


def card_summary(cards):
    opens = [c for c in cards if c["actionCode"] == "1"]
    ok_opens = [c for c in opens if c["ok"]]
    return {
        "total": len(cards),
        "opens": len(opens),
        "closes": len([c for c in cards if c["actionCode"] == "0"]),
        "okOpens": len(ok_opens),
        "failed": len([c for c in cards if not c["ok"]]),
        "people": len({c["staffNo"] or c["person"] for c in ok_opens}),
        "devices": len({c["device"] for c in cards if c["device"]}),
        "mappedDevices": len({c["device"] for c in cards if c["room"]}),
        "rooms": len({c["room"] for c in cards if c["room"]}),
        "durationMin": sum(c["durationMin"] or 0 for c in cards if c["actionCode"] == "1" and c["durationMin"]),
        "first": min([c["time"] for c in cards], default=""),
        "last": max([c["time"] for c in cards], default=""),
    }


def stats_of(rows, date):
    now = dt.datetime.now()
    current = [r for r in rows if r["start"] <= now.strftime("%Y-%m-%d %H:%M:%S") <= r["end"]]
    by_building, by_period, teacher = {}, {}, {}
    by_status = {s: 0 for s in JUDGE_ORDER}
    for r in rows:
        if r["building"]:
            by_building[r["building"]] = by_building.get(r["building"], 0) + 1
        by_period[r["period"]] = by_period.get(r["period"], 0) + 1
        if r["teacher"]:
            teacher[r["teacher"]] = teacher.get(r["teacher"], 0) + 1
        if r.get("status") in by_status:
            by_status[r["status"]] += 1
    return {
        "date": date,
        "total": len(rows),
        "rooms": len({r["room"] for r in rows}),
        "teachers": len({r["teacherNo"] for r in rows if r["teacherNo"]}),
        "current": len(current),
        "byBuilding": sorted(by_building.items(), key=lambda x: -x[1])[:12],
        "byPeriod": [(k, by_period[k]) for k in sorted(by_period, key=lambda x: int(x or 0))],
        "topTeachers": sorted(teacher.items(), key=lambda x: -x[1])[:10],
        "byStatus": [{"status": s, "count": by_status[s]} for s in JUDGE_ORDER],
    }


def hub_health(timeout=2.5):
    """探测取流中枢，失败返回 None"""
    try:
        with urllib.request.urlopen(f"{HUB}/health", timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None


def build_streams():
    """合并：中枢里已上线的摄像头 + data/streams.json 的手工映射"""
    from urllib.parse import quote

    rooms = {}
    # 1) 手工映射优先
    try:
        with open(os.path.join(DATA, "streams.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        for room, item in (cfg.get("rooms") or {}).items():
            if isinstance(item, str):
                item = {"url": item}
            if item.get("url"):
                entry = {"url": item["url"], "kind": item.get("kind", "mjpeg"),
                         "test": bool(item.get("test", False)), "source": "config"}
                if item.get("snap"):
                    entry["snap"] = item["snap"]
                rooms[room] = entry
    except Exception:  # noqa: BLE001
        pass

    # 2) 中枢实时状态
    h = hub_health()
    if h:
        for cid, st in (h.get("cameras") or {}).items():
            if "@" in cid:  # 画质变体（如 教室@high）不作为独立教室
                continue
            # 中枢是「按需启动」的，未在推流也照样给出地址，前端一旦请求即自动拉流
            rooms.setdefault(cid, {
                "url": f"{HUB_PUBLIC}/stream/{quote(cid)}",
                "snap": f"{HUB_PUBLIC}/snap/{quote(cid)}.jpg",
                "kind": "mjpeg",
                "test": cid.startswith("TEST-"),
                "alive": bool(st.get("alive")),
                "source": "hub",
            })
    try:
        with open(os.path.join(DATA, "cameras.json"), "r", encoding="utf-8") as f:
            cams_raw = (json.load(f) or {}).get("cameras") or []
    except Exception:
        cams_raw = []
    cams_items = (cams_raw.items() if isinstance(cams_raw, dict)
                  else ((str(m.get("id") or ""), m) for m in cams_raw if isinstance(m, dict)))
    for cid, meta in cams_items:
        if not cid or not isinstance(meta, dict):
            continue
        ready = bool(meta.get("authConfigured", True))
        group = str(meta.get("authGroup") or ("upgrade" if ready else "exam_bc"))
        if cid in rooms:
            rooms[cid]["ready"] = ready
            rooms[cid]["authGroup"] = group
        else:
            rooms[cid] = {
                "url": f"{HUB_PUBLIC}/stream/{quote(cid)}",
                "snap": f"{HUB_PUBLIC}/snap/{quote(cid)}.jpg",
                "kind": "mjpeg",
                "test": cid.startswith("TEST-"),
                "alive": False,
                "ready": ready,
                "authGroup": group,
                "source": "config",
            }
    return {"hub": HUB_PUBLIC, "online": bool(h), "rooms": rooms}


# ---------------------------------------------------------------- 人脸识别
def load_face_status():
    """worker 写的各教室最新识别结果；worker 未启动时返回空结构"""
    try:
        with open(FACE_STATUS, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {"updatedAt": "", "worker": {}, "rooms": {}}


def load_face_db_meta():
    """底库元信息（不含 512 维特征），供页面展示"""
    try:
        with open(os.path.join(DATA, "face-db.json"), encoding="utf-8") as f:
            obj = json.load(f)
        return {
            "generatedAt": obj.get("generatedAt"),
            "detector": obj.get("detector"),
            "recognizer": obj.get("recognizer"),
            "metric": obj.get("metric"),
            "threshold": obj.get("threshold"),
            "dim": obj.get("dim"),
            "report": obj.get("report") or {},
            "people": [
                {"xgh": p.get("xgh"), "xm": p.get("xm"), "detScore": p.get("detScore")}
                for p in (obj.get("people") or [])
            ],
        }
    except Exception:  # noqa: BLE001
        return {"people": [], "report": {}}


def attach_face(rows):
    """把当前上课时段的识别结果挂到对应课表行（按 classId 对齐）"""
    st = load_face_status()
    by_class = {}
    for rec in (st.get("rooms") or {}).values():
        if rec.get("classId"):
            by_class[rec["classId"]] = rec
    for r in rows:
        r["face"] = by_class.get(r.get("id"))
    return rows


def _same_person(no1, name1, no2, name2):
    """工号优先、姓名兜底（老卡可能只有姓名）"""
    if no1 and no2:
        return no1 == no2
    return bool(name1 and name2 and name1 == name2)


def _face_info(f):
    """从人脸状态里取出可信身份；低于阈值的候选不算确认"""
    if not f:
        return {"known": False, "no": "", "name": "", "score": None, "state": "", "note": "无识别数据"}
    state = f.get("state") or ""
    m = f.get("match") or {}
    no = (m.get("xgh") or "").strip()
    name = (m.get("xm") or "").strip()
    score = f.get("score")
    note = {
        "no_face": "未抓到可识别人脸",
        "unidentified": "检测到人脸但不在教师底库",
        "uncertain": "人脸相似度不足",
        "pending": "等待人脸识别",
        "no_schedule": "无课表数据",
        "match": "人脸核验通过",
        "mismatch": "人脸与课表不一致",
        "no_reference": "课表教师不在底库",
    }.get(state, "无识别数据")
    known = state in ("match", "mismatch", "no_reference") and bool(no or name)
    return {"known": known, "no": no, "name": name, "score": score, "state": state, "note": note}


def fuse_status(rows):
    """课表教师 T + 刷卡人工号 C + 人脸识别 F 的联合判定。

    规则（不依赖多媒体使用日志）：
      C=T ∧ F=T                  -> 正常上课
      C=T ∧ F未知                -> 正常上课（仅刷卡）
      C缺失 ∧ F=T                -> 正常上课（未刷卡）
      C≠T ∧ F=T                  -> 借卡上课（课表教师用了别人的卡）
      F≠T 且 F有身份             -> 代课
      C缺失 ∧ F未知              -> 待核实（不判缺课）
    """
    for r in rows:
        t_no = (r.get("teacherNo") or "").strip()
        t_name = (r.get("teacher") or "").strip()
        c_no = (r.get("cardStaffNo") or "").strip()
        c_name = (r.get("cardUser") or "").strip()
        c_present = bool(c_no or c_name)
        f = _face_info(r.get("face"))
        f_known, f_no, f_name = f["known"], f["no"], f["name"]
        f_is_t = f_known and _same_person(f_no, f_name, t_no, t_name)
        c_is_t = c_present and _same_person(c_no, c_name, t_no, t_name)
        c_is_f = c_present and f_known and _same_person(c_no, c_name, f_no, f_name)
        c_label = c_name or c_no or "未刷卡"
        f_label = (f_name or f_no) if f_known else ""

        if not (t_no or t_name):
            status, reason = "待核实", "课表缺少授课教师"
        elif c_is_t and f_is_t:
            status, reason = "正常上课", "刷卡与课表教师一致，人脸核验通过"
        elif c_is_t and not f_known:
            status, reason = "正常上课（仅刷卡）", "刷卡为课表教师；" + f["note"]
        elif c_is_t and f_known and not f_is_t:
            status, reason = "代课", "讲台人脸为 %s，不是课表教师 %s" % (f_label, t_name or t_no)
        elif not c_present and f_is_t:
            status, reason = "正常上课（未刷卡）", "人脸核验为课表教师；本节未检测到插卡"
        elif not c_present and f_known and not f_is_t:
            status, reason = "代课", "讲台人脸为 %s，不是课表教师；本节未检测到插卡" % f_label
        elif not c_present and not f_known:
            status, reason = "待核实", "无刷卡记录；" + f["note"]
        elif not c_is_t and f_is_t:
            status, reason = "借卡上课", "讲台为课表教师 %s；刷卡人为 %s" % (t_name or t_no, c_label)
        elif not c_is_t and f_known and c_is_f:
            status, reason = "代课", "刷卡人 %s 本人在讲台，但不是课表教师 %s" % (c_label, t_name or t_no)
        elif not c_is_t and f_known and not c_is_f:
            status, reason = "代课", "讲台人脸 %s、刷卡人 %s 均不是课表教师 %s" % (f_label, c_label, t_name or t_no)
        else:
            status, reason = "待核实", "刷卡人 %s 不是课表教师；%s" % (c_label, f["note"])

        r["status"] = status
        r["statusReason"] = reason
        r["fuseBy"] = "schedule+card+face"
        r["faceUser"] = f_name if f_known else ""
        r["faceNo"] = f_no if f_known else ""
        r["faceScore"] = f["score"]
        r["faceState"] = f["state"]
        r["faceNote"] = f["note"]
    return rows


def load_face_events(date, room="", limit=200):
    path = os.path.join(FACE_EVENTS, f"{date}.jsonl")
    if not os.path.isfile(path):
        return []
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if room and room not in (e.get("room"), e.get("apiRoom")):
                    continue
                out.append(e)
    except Exception:  # noqa: BLE001
        return []
    out.reverse()
    return out[:limit]

# —— 人脸核验成功记录的汇总 ——
# 三种结论都算"识别成功"：match=课表教师本人；mismatch=认出人但与课表不符（代课）；
# identified=无课表教室的 1:N 识别成功，不能当"核验通过"用。
VERIFIED_STATES = ("match", "mismatch", "identified")
VERIFIED_LABEL = {
    "match": "核验通过",
    "mismatch": "人脸不符（代课）",
    "identified": "识别到教师（无课表）",
}


def load_face_verified(days=None, state="", room="", limit=2000,
                       semester="", week="", month="", college="", year=""):
    """汇总所有日期的人脸核验成功记录；同一教室同一课次只保留分数最高的一条"""
    if not os.path.isdir(FACE_EVENTS):
        return [], []
    files = sorted([f for f in os.listdir(FACE_EVENTS) if f.endswith(".jsonl")])
    dates = [f[:-6] for f in files]
    if days:
        want = set(days)
        files = [f for f in files if f[:-6] in want]
    best = {}
    daysem = day_semester_map()
    tcol = teacher_college_map()
    for fn in files:
        path = os.path.join(FACE_EVENTS, fn)
        try:
            fh = open(path, encoding="utf-8")
        except Exception:  # noqa: BLE001
            continue
        with fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if e.get("state") not in VERIFIED_STATES:
                    continue
                if state and e.get("state") != state:
                    continue
                if room and room not in (e.get("room") or "", e.get("apiRoom") or ""):
                    continue
                if semester or week or month or college or year:
                    _d = (e.get("ts") or "")[:10]
                    _code = daysem.get(_d, "")
                    if semester and _code != semester:
                        continue
                    if month and _d[:7] != month:
                        continue
                    if year and _d[:4] != year:
                        continue
                    if week and str(teaching_week(_d, _code)) != str(week):
                        continue
                    if college:
                        _xgh = ((e.get("scheduled") or {}).get("xgh")
                                or (e.get("match") or {}).get("xgh") or "")
                        if tcol.get(str(_xgh), "") != college:
                            continue
                key = "%s|%s" % (e.get("room") or "",
                                 e.get("classId") or e.get("start") or e.get("ts") or "")
                prev = best.get(key)
                if prev is None or float(e.get("score") or 0) > float(prev.get("score") or 0):
                    best[key] = e
    # 再补上 face-status.json 里当前仍成立的结论，保证页面不会漏掉刚出的结果
    try:
        st = load_face_status()
        for e in ((st.get("rooms") or {}).values()):
            if e.get("state") not in VERIFIED_STATES:
                continue
            if state and e.get("state") != state:
                continue
            if room and room not in ((e.get("room") or ""), (e.get("apiRoom") or "")):
                continue
            if semester or week or month or college or year:
                _d = (e.get("ts") or "")[:10]
                _code = daysem.get(_d, "")
                if semester and _code != semester:
                    continue
                if month and _d[:7] != month:
                    continue
                if year and _d[:4] != year:
                    continue
                if week and str(teaching_week(_d, _code)) != str(week):
                    continue
                if college:
                    _xgh = ((e.get("scheduled") or {}).get("xgh")
                            or (e.get("match") or {}).get("xgh") or "")
                    if tcol.get(str(_xgh), "") != college:
                        continue
            key = "%s|%s" % (e.get("room") or "",
                             e.get("classId") or e.get("start") or e.get("ts") or "")
            prev = best.get(key)
            if prev is None or float(e.get("score") or 0) > float(prev.get("score") or 0):
                best[key] = e
    except Exception:  # noqa: BLE001
        pass
    rows = sorted(best.values(),
                  key=lambda e: (e.get("ts") or "", e.get("room") or ""), reverse=True)
    for e in rows:
        _d = (e.get("ts") or "")[:10]
        _code = daysem.get(_d, "")
        e["month"] = _d[:7]
        e["year"] = _d[:4]
        e["semester"] = _code
        e["semesterLabel"] = semester_label(_code)
        e["week"] = teaching_week(_d, _code)
        _xgh = str(((e.get("scheduled") or {}).get("xgh")
                    or (e.get("match") or {}).get("xgh") or ""))
        e["college"] = tcol.get(_xgh, "") or "未匹配学院"
    return rows[:limit], dates


def verified_summary(rows):
    s = {"total": len(rows), "match": 0, "mismatch": 0, "identified": 0,
         "rooms": 0, "teachers": 0}
    rooms, teachers = set(), set()
    for e in rows:
        st = e.get("state")
        if st in s:
            s[st] += 1
        rooms.add(e.get("room") or "")
        m = e.get("match") or {}
        if m.get("xgh"):
            teachers.add(m.get("xgh"))
    s["rooms"] = len(rooms)
    s["teachers"] = len(teachers)
    return s


def _schedule_cache_days():
    if not os.path.isdir(CACHE):
        return []
    return sorted([f[9:-5] for f in os.listdir(CACHE)
                   if f.startswith("schedule-") and f.endswith(".json")])


def build_teacher_meta():
    """从课表缓存里汇总 工号 -> 姓名/学院（取出现次数最多的学院），以及 日期 -> 学期

    学院的唯一来源是课表接口的 yxmc 字段，不手工维护映射表。
    """
    teachers = {}
    day_sem = {}
    sem_count = {}
    for day in _schedule_cache_days():
        path = os.path.join(CACHE, "schedule-%s.json" % day)
        try:
            with open(path, encoding="utf-8") as f:
                obj = json.load(f)
        except Exception:  # noqa: BLE001
            continue
        rows = obj.get("rows") or []
        for r in rows:
            sem = (r.get("xnxqh") or "").strip()
            if sem:
                day_sem.setdefault(day, sem)
                sem_count[sem] = sem_count.get(sem, 0) + 1
            xgh = (r.get("jgh") or "").strip()
            if not xgh:
                continue
            t = teachers.setdefault(xgh, {"xm": "", "colleges": {}, "count": 0})
            if not t["xm"] and (r.get("xm") or "").strip():
                t["xm"] = (r.get("xm") or "").strip()
            col = (r.get("yxmc") or "").strip()
            if col:
                t["colleges"][col] = t["colleges"].get(col, 0) + 1
            t["count"] += 1
    for xgh, t in teachers.items():
        cols = t.pop("colleges", {})
        t["college"] = max(cols.items(), key=lambda kv: kv[1])[0] if cols else ""
    semester = max(sem_count.items(), key=lambda kv: kv[1])[0] if sem_count else ""
    return teachers, day_sem, semester


def semester_label(code):
    """2026-2027-1 -> 2026-2027 学年第一学期"""
    if not code:
        return ""
    parts = code.split("-")
    if len(parts) == 3 and parts[2].isdigit():
        idx = {"1": "第一学期", "2": "第二学期", "3": "第三学期"}.get(parts[2], "第%s学期" % parts[2])
        return "%s-%s 学年%s" % (parts[0], parts[1], idx)
    return code


def semester_of_day(day, day_sem, fallback):
    if day in day_sem:
        return day_sem[day]
    if fallback:
        return fallback
    try:
        m = int(day[5:7])
    except Exception:  # noqa: BLE001
        return "未知学期"
    y = int(day[:4])
    return "%d-%d-1" % ((y, y + 1) if m >= 8 else (y - 1, y))


# 学期第 1 周的周一（教学周按这个起算）。换学期只改这里。
SEMESTER_ANCHOR = {
    "2026-2027-1": "2026-08-31",
    "2026-2027-2": "2027-02-15",
}
TEACHING_WEEKS = 18


def _anchor_of(code):
    if code in SEMESTER_ANCHOR:
        try:
            return dt.date(*[int(x) for x in SEMESTER_ANCHOR[code].split("-")])
        except Exception:  # noqa: BLE001
            return None
    if code and code.endswith("-1"):
        d = dt.date(int(code[:4]), 9, 1)
        return d - dt.timedelta(days=d.weekday())
    if code and code.endswith("-2"):
        d = dt.date(int(code[:4]) + 1, 2, 20)
        return d - dt.timedelta(days=d.weekday())
    return None


def teaching_week(day, code):
    a = _anchor_of(code)
    if not a:
        return None
    try:
        d = dt.date(int(day[:4]), int(day[5:7]), int(day[8:10]))
    except Exception:  # noqa: BLE001
        return None
    return (d - a).days // 7 + 1


_COLLEGE_CACHE = {"ts": 0.0, "map": {}}


def teacher_college_map():
    """工号 -> 学院（取自课表 yxmc），带 5 分钟缓存，避免每次请求都扫全部课表缓存"""
    now = time.time()
    if _COLLEGE_CACHE["map"] and now - _COLLEGE_CACHE["ts"] < 300:
        return _COLLEGE_CACHE["map"]
    try:
        teachers, _day_sem, _sem = build_teacher_meta()
    except Exception:  # noqa: BLE001
        teachers = {}
    m = {}
    for xgh, t in (teachers or {}).items():
        if t.get("college"):
            m[xgh] = t["college"]
    _COLLEGE_CACHE["map"] = m
    _COLLEGE_CACHE["ts"] = now
    return m


def day_semester_map():
    """日期 -> 学期代码（取自课表缓存 xnxqh）"""
    out = {}
    for day in _schedule_cache_days():
        rows = _schedule_rows_of(day)
        if not rows:
            continue
        for r in rows:
            if r.get("xnxqh"):
                out[day] = r["xnxqh"].strip()
                break
    return out


def bucket_of(day, grain, day_sem, fallback_sem):
    """返回 (key, label, 起止日期)"""
    try:
        d = dt.date(int(day[:4]), int(day[5:7]), int(day[8:10]))
    except Exception:  # noqa: BLE001
        return day, day, [day, day]
    if grain == "month":
        key = "%04d-%02d" % (d.year, d.month)
        last = (d.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
        return key, "%d年%d月" % (d.year, d.month), [d.replace(day=1).isoformat(), last.isoformat()]
    if grain == "semester":
        sem = semester_of_day(day, day_sem, fallback_sem)
        return sem, semester_label(sem), [day, day]
    iso = d.isocalendar()
    monday = d - dt.timedelta(days=d.weekday())
    sunday = monday + dt.timedelta(days=6)
    key = "%04d-W%02d" % (iso[0], iso[1])
    return key, "第%d周 %s~%s" % (iso[1], monday.strftime("%m-%d"), sunday.strftime("%m-%d")),         [monday.isoformat(), sunday.isoformat()]


GRAIN_LABEL = {"week": "按周", "month": "按月", "semester": "按学期"}


def face_stats(grain="week"):
    """人脸识别成功记录的统计：按学院 + 按时间桶 + 交叉"""
    if grain not in GRAIN_LABEL:
        grain = "week"
    rows, _dates = load_face_verified(None, "", "", 5000)
    teachers, day_sem, fallback_sem = build_teacher_meta()

    def college_of(e):
        sched = e.get("scheduled") or {}
        xgh = (sched.get("xgh") or "").strip()
        if xgh and teachers.get(xgh, {}).get("college"):
            return teachers[xgh]["college"]
        m = e.get("match") or {}
        mxgh = (m.get("xgh") or "").strip()
        if mxgh and teachers.get(mxgh, {}).get("college"):
            return teachers[mxgh]["college"]
        return "未匹配学院"

    col_stat, bucket_stat, cross = {}, {}, {}
    teachers_seen = set()
    scores = []
    days = []
    for e in rows:
        day = (e.get("ts") or "")[:10]
        if not day:
            continue
        days.append(day)
        st = e.get("state") or ""
        col = college_of(e)
        bkey, blabel, brange = bucket_of(day, grain, day_sem, fallback_sem)

        c = col_stat.setdefault(col, {"name": col, "total": 0, "match": 0, "mismatch": 0,
                                      "identified": 0, "teachers": set(), "_score": []})
        c["total"] += 1
        if st in c:
            c[st] += 1
        sched = e.get("scheduled") or {}
        who = (sched.get("xgh") or (e.get("match") or {}).get("xgh") or "")
        if who:
            c["teachers"].add(who)
            teachers_seen.add(who)
        if e.get("score") is not None:
            try:
                c["_score"].append(float(e["score"]))
                scores.append(float(e["score"]))
            except Exception:  # noqa: BLE001
                pass

        b = bucket_stat.setdefault(bkey, {"key": bkey, "label": blabel, "range": brange,
                                         "total": 0, "match": 0, "mismatch": 0, "identified": 0,
                                         "colleges": set()})
        b["total"] += 1
        if st in b:
            b[st] += 1
        b["colleges"].add(col)

        cc = cross.setdefault(col, {}).setdefault(bkey, {"total": 0, "match": 0,
                                                         "mismatch": 0, "identified": 0})
        cc["total"] += 1
        if st in cc:
            cc[st] += 1

    colleges = []
    for col, c in col_stat.items():
        sc = c.pop("_score", [])
        c["teachers"] = len(c.pop("teachers", set()))
        c["avgScore"] = round(sum(sc) / len(sc), 3) if sc else None
        colleges.append(c)
    colleges.sort(key=lambda x: (-x["total"], -(x["match"]), x["name"]))

    buckets = []
    for bkey, b in bucket_stat.items():
        b["colleges"] = len(b.pop("colleges", set()))
        buckets.append(b)
    buckets.sort(key=lambda x: x["range"][0], reverse=True)

    cross_rows = []
    for col in [c["name"] for c in colleges]:
        cells = cross.get(col, {})
        cross_rows.append({"college": col, "cells": cells,
                           "total": sum(v["total"] for v in cells.values())})

    # 教师维度（按人汇总）
    tstat = {}
    daily = {}
    for e in rows:
        day = (e.get("ts") or "")[:10]
        st = e.get("state") or ""
        if day:
            d0 = daily.setdefault(day, {"date": day, "total": 0, "match": 0,
                                        "mismatch": 0, "identified": 0})
            d0["total"] += 1
            if st in d0:
                d0[st] += 1
        sched = e.get("scheduled") or {}
        m = e.get("match") or {}
        xgh = (sched.get("xgh") or "").strip() or (m.get("xgh") or "").strip()
        if not xgh:
            continue
        info = teachers.get(xgh) or {}
        t = tstat.setdefault(xgh, {
            "xgh": xgh,
            "xm": (sched.get("xm") or m.get("xm") or info.get("xm") or "").strip(),
            "college": info.get("college") or "未匹配学院",
            "total": 0, "match": 0, "mismatch": 0, "identified": 0,
            "last": "", "_s": [],
        })
        t["total"] += 1
        if st in t:
            t[st] += 1
        if (e.get("ts") or "") > t["last"]:
            t["last"] = e.get("ts") or ""
        if e.get("score") is not None:
            try:
                t["_s"].append(float(e["score"]))
            except Exception:  # noqa: BLE001
                pass
    teacher_rows = []
    for t in tstat.values():
        ss = t.pop("_s", [])
        t["avgScore"] = round(sum(ss) / len(ss), 3) if ss else None
        teacher_rows.append(t)
    teacher_rows.sort(key=lambda x: (-x["total"], x["xm"]))
    daily_rows = sorted(daily.values(), key=lambda x: x["date"])

    st_now = load_face_status()
    today_states = {}
    for r in ((st_now.get("rooms") or {}).values()):
        k = r.get("state") or "unknown"
        if r.get("stale") and k in ("match", "mismatch", "identified"):
            k = k + "_stale"
        today_states[k] = today_states.get(k, 0) + 1

    return {
        "grain": grain,
        "grainLabel": GRAIN_LABEL[grain],
        "semesterCode": fallback_sem,
        "semesterLabel": semester_label(fallback_sem),
        "enabledGrains": [{"key": k, "label": v} for k, v in GRAIN_LABEL.items()],
        "summary": {
            "total": len(rows),
            "match": sum(1 for e in rows if e.get("state") == "match"),
            "mismatch": sum(1 for e in rows if e.get("state") == "mismatch"),
            "identified": sum(1 for e in rows if e.get("state") == "identified"),
            "teachers": len(teachers_seen),
            "colleges": len([c for c in colleges if c["name"] != "未匹配学院"]),
            "unmatched": len([c for c in colleges if c["name"] == "未匹配学院"]),
            "avgScore": round(sum(scores) / len(scores), 3) if scores else None,
            "range": [min(days), max(days)] if days else [],
        },
        "colleges": colleges,
        "buckets": buckets,
        "cross": cross_rows,
        "teachers": teacher_rows,
        "daily": daily_rows,
        "todayStates": today_states,
        "generatedAt": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def _card_teacher_ids(day):
    """某天刷卡记录里出现过「插卡成功」的教师工号集合"""
    path = os.path.join(CACHE, "cards-%s.json" % day)
    if not os.path.isfile(path):
        return set(), 0, False
    try:
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
    except Exception:  # noqa: BLE001
        return set(), 0
    ids, plugs = set(), 0
    seen_any = False
    # 只有当天确实有刷卡记录才认为"有数据可对照"；
    # 文件存在但 0 行，通常是刷卡接口当天没返回数据，不能算成"无人插卡"
    seen_any = bool(obj.get("rows"))
    for r in obj.get("rows") or []:
        who = r.get("iccardjlid") or ""
        m = re.search(r"[（(]\s*([0-9A-Za-z_-]{3,32})\s*[)）]", who)
        if not m:
            continue
        if str(r.get("sqskjgm")) == "1":
            ids.add(m.group(1))
            plugs += 1
    return ids, plugs, seen_any


def _school_room_meta():
    """教室 -> 楼栋；以及监控接入规模"""
    rooms = {}
    try:
        with open(os.path.join(DATA, "classrooms.json"), encoding="utf-8") as f:
            obj = json.load(f)
        rows = obj if isinstance(obj, list) else (obj.get("rooms") or obj.get("classrooms") or [])
        for r in rows:
            nm = (r.get("name") or "").strip()
            if nm:
                rooms[nm] = (r.get("building") or "").strip()
    except Exception:  # noqa: BLE001
        pass
    cams = 0
    for cand in (os.environ.get("CAMERAS") or "",
                 os.path.join(DATA, "cameras.json"),
                 "/opt/cameras.json"):
        if not cand or not os.path.isfile(cand):
            continue
        try:
            with open(cand, encoding="utf-8") as f:
                obj = json.load(f)
            cams = len(obj.get("cameras") or [])
            if cams:
                break
        except Exception:  # noqa: BLE001
            continue
    return rooms, len(rooms), cams


def _schedule_rows_of(day):
    path = os.path.join(CACHE, "schedule-%s.json" % day)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
    except Exception:  # noqa: BLE001
        return None
    return obj.get("rows") or []


def school_stats(grain="week"):
    """教学运行宏观统计：按学院 + 按周/月/学期

    口径：以课表节次记录为主粒度（一行＝一节课）。
    学院直接用课表自带的 yxmc，不靠映射表。
    刷卡覆盖按「该教师当天是否插过卡」判定（稳健、可解释），不做教室+时段的精细匹配。
    """
    if grain not in GRAIN_LABEL:
        grain = "week"
    days = _schedule_cache_days()
    rows_by_day = {}
    for day in days:
        rows = _schedule_rows_of(day)
        if rows:
            rows_by_day[day] = rows
    days = sorted(rows_by_day)

    face_rows, _fdates = load_face_verified(None, "", "", 5000)
    face_by_day = {}
    for e in face_rows:
        face_by_day.setdefault((e.get("ts") or "")[:10], []).append(e)

    col_stat, bucket_stat, cross = {}, {}, {}
    daily = []
    day_sem = {}
    total_classes = 0
    teach_set, room_set, course_set, col_set = set(), set(), set(), set()

    for day in days:
        rows = rows_by_day[day]
        cards_t, plugs, has_cards = _card_teacher_ids(day)
        sem = ""
        for r in rows:
            if r.get("xnxqh"):
                sem = r["xnxqh"].strip()
                break
        if sem:
            day_sem[day] = sem
        bkey, blabel, brange = bucket_of(day, grain, day_sem, sem)

        d_classes = 0
        d_teachers, d_rooms = set(), set()
        d_cardcls = 0
        for r in rows:
            col = (r.get("yxmc") or "").strip() or "未标注学院"
            jgh = (r.get("jgh") or "").strip()
            room = (r.get("jsbh") or "").strip()
            course = (r.get("kcmc") or "").strip()
            grad = (r.get("catalog") or "").strip() == "研究生"
            has_card = bool(jgh and jgh in cards_t)

            total_classes += 1
            d_classes += 1
            col_set.add(col)
            if jgh:
                teach_set.add(jgh)
                d_teachers.add(jgh)
            if room:
                room_set.add(room)
                d_rooms.add(room)
            if course:
                course_set.add(course)
            if has_card:
                d_cardcls += 1

            c = col_stat.setdefault(col, {
                "name": col, "classes": 0, "courses": set(), "teachers": set(),
                "rooms": set(), "grad": 0, "cardTeachers": set(), "cardClasses": 0,
                "cdTeachers": set(), "cdCard": set(), "cardDays": 0,
                "faceVerified": 0, "faceMatch": 0, "faceMismatch": 0, "_days": set(),
            })
            c["classes"] += 1
            if course:
                c["courses"].add(course)
            if jgh:
                c["teachers"].add(jgh)
            if room:
                c["rooms"].add(room)
            if grad:
                c["grad"] += 1
            if has_cards and jgh:
                c["cdTeachers"].add(jgh)
            if has_card:
                c["cardTeachers"].add(jgh)
                c["cardClasses"] += 1
                c["cdCard"].add(jgh)
            c["_days"].add(day)

            b = bucket_stat.setdefault(bkey, {
                "key": bkey, "label": blabel, "range": brange, "classes": 0,
                "courses": set(), "teachers": set(), "rooms": set(), "grad": 0,
                "cardTeachers": set(), "cardClasses": 0, "cdTeachers": set(), "cdCard": set(),
                "cardDays": 0, "faceVerified": 0,
                "faceMatch": 0, "faceMismatch": 0, "_days": set(), "colleges": set(),
            })
            b["classes"] += 1
            if course:
                b["courses"].add(course)
            if jgh:
                b["teachers"].add(jgh)
            if room:
                b["rooms"].add(room)
            if grad:
                b["grad"] += 1
            if has_cards and jgh:
                b["cdTeachers"].add(jgh)
            if has_card:
                b["cardTeachers"].add(jgh)
                b["cardClasses"] += 1
                b["cdCard"].add(jgh)
            b["_days"].add(day)
            b["colleges"].add(col)

            cc = cross.setdefault(col, {}).setdefault(bkey, {"classes": 0})
            cc["classes"] += 1

        if has_cards:
            seen_cols = set()
            for _r in rows:
                seen_cols.add((_r.get("yxmc") or "").strip() or "未标注学院")
            for _col in seen_cols:
                c2 = col_stat.get(_col)
                if c2 is not None:
                    c2["cardDays"] = c2.get("cardDays", 0) + 1
            bucket_stat[bkey]["cardDays"] = bucket_stat[bkey].get("cardDays", 0) + 1

        # 人脸核验落到学院
        for e in face_by_day.get(day, []):
            who = ((e.get("scheduled") or {}).get("xgh") or (e.get("match") or {}).get("xgh") or "").strip()
            col = ""
            for r in rows:
                if who and (r.get("jgh") or "").strip() == who:
                    col = (r.get("yxmc") or "").strip()
                    break
            col = col or "未标注学院"
            st = e.get("state")
            for target in (col_stat.get(col), bucket_stat.get(bkey)):
                if not target:
                    continue
                target["faceVerified"] = target.get("faceVerified", 0) + 1
                if st == "match":
                    target["faceMatch"] = target.get("faceMatch", 0) + 1
                elif st == "mismatch":
                    target["faceMismatch"] = target.get("faceMismatch", 0) + 1

        daily.append({"date": day, "classes": d_classes, "teachers": len(d_teachers),
                      "rooms": len(d_rooms), "cardTeachers": len(cards_t),
                      "plugs": plugs, "cardClasses": d_cardcls,
                      "face": len(face_by_day.get(day, []))})

    def pack(o, keep_ratio=True):
        d = {k: v for k, v in o.items() if not isinstance(v, (set,))}
        for k in ("courses", "teachers", "rooms", "cardTeachers", "_days", "colleges"):
            if k in o:
                d[k] = len(o[k])
        d["days"] = len(o.get("_days") or [])
        cd_t = o.get("cdTeachers") or set()
        cd_c = o.get("cdCard") or set()
        d["cardDays"] = o.get("cardDays", 0)
        d["cardBase"] = len(cd_t)
        d["cardHit"] = len(cd_c)
        # 同源口径：分子=有刷卡缓存的日子里插过卡的人，分母=同那些日子任课的人
        d["cardRate"] = round(len(cd_c) / len(cd_t) * 100, 1) if cd_t else None
        d["cardRateAll"] = None
        tn = len(o.get("teachers") or [])
        if tn:
            d["cardRateAll"] = round(len(o.get("cardTeachers") or []) / tn * 100, 1)
        return d

    colleges = sorted((pack(c) for c in col_stat.values()), key=lambda x: -x["classes"])
    buckets = sorted((pack(b) for b in bucket_stat.values()), key=lambda x: x["range"][0], reverse=True)
    cross_rows = [{"college": c, "cells": cross.get(c, {})} for c in [x["name"] for x in colleges]]

    rooms_meta, room_n, cam_n = _school_room_meta()
    sem_code = max(day_sem.items(), key=lambda kv: kv[0])[1] if day_sem else ""

    return {
        "grain": grain,
        "grainLabel": GRAIN_LABEL[grain],
        "enabledGrains": [{"key": k, "label": v} for k, v in GRAIN_LABEL.items()],
        "semesterCode": sem_code,
        "semesterLabel": semester_label(sem_code),
        "summary": {
            "days": len(days),
            "classes": total_classes,
            "courses": len(course_set),
            "teachers": len(teach_set),
            "rooms": len(room_set),
            "colleges": len([c for c in col_set if c != "未标注学院"]),
            "unlabeled": len([c for c in colleges if c["name"] == "未标注学院"]),
            "range": [days[0], days[-1]] if days else [],
            "monitorRooms": room_n,
            "monitorCams": cam_n,
            "faceRecords": len(face_rows),
        },
        "colleges": colleges,
        "buckets": buckets,
        "cross": cross_rows,
        "daily": daily,
        "generatedAt": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


# ---------------- 课表缓存同步（让 月/学期 视图有完整数据） ----------------
SYNC_STATE = {"running": False, "done": 0, "total": 0, "current": "",
              "from": "", "to": "", "started": "", "error": "", "added": 0}


def sync_status():
    return dict(SYNC_STATE)


def start_sync(date_from, date_to, force=False):
    if SYNC_STATE.get("running"):
        return {"ok": False, "msg": "已有同步任务在跑", "state": sync_status()}
    try:
        d0 = dt.date(int(date_from[:4]), int(date_from[5:7]), int(date_from[8:10]))
        d1 = dt.date(int(date_to[:4]), int(date_to[5:7]), int(date_to[8:10]))
    except Exception:  # noqa: BLE001
        return {"ok": False, "msg": "日期格式应为 YYYY-MM-DD"}
    if d1 < d0:
        return {"ok": False, "msg": "结束日期早于开始日期"}
    total_days = (d1 - d0).days + 1
    if total_days > 200:
        return {"ok": False, "msg": "单次最多同步 200 天"}
    todo = []
    d = d0
    while d <= d1:
        day = d.isoformat()
        path = os.path.join(CACHE, "schedule-%s.json" % day)
        if force or not os.path.isfile(path):
            todo.append(day)
        d += dt.timedelta(days=1)
    if not todo:
        return {"ok": True, "msg": "该区间课表已全部缓存，无需同步", "state": sync_status()}

    SYNC_STATE.update({"running": True, "done": 0, "total": len(todo), "current": "",
                       "from": date_from, "to": date_to, "error": "", "added": 0,
                       "started": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")})

    def run():
        added = 0
        try:
            for day in todo:
                SYNC_STATE["current"] = day
                try:
                    rows = fetch_day(day)
                    _save_cache(day, rows)
                    added += 1
                except Exception as e:  # noqa: BLE001
                    SYNC_STATE["error"] = "%s: %s" % (day, e)
                SYNC_STATE["done"] += 1
                SYNC_STATE["added"] = added
                time.sleep(0.35)     # 接口限频 20 次/秒，这里远低于阈值
        finally:
            SYNC_STATE["running"] = False
            SYNC_STATE["current"] = ""
            evict_memory_caches()

    threading.Thread(target=run, daemon=True).start()
    return {"ok": True, "msg": "开始同步 %d 天" % len(todo), "state": sync_status()}


def evict_memory_caches():
    """同步完把进程内缓存清掉，保证统计读到新文件"""
    try:
        with _lock:
            _day_cache.clear()
    except Exception:  # noqa: BLE001
        pass


def verified_csv(rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["核验时间", "日期", "年", "教学周", "月份", "学期", "学院", "教室", "课节",
                "课程", "课表教师", "课表工号", "讲台识别", "识别工号", "相似度", "结论",
                "备注", "证据文件"])
    for e in rows:
        sched = e.get("scheduled") or {}
        m = e.get("match") or {}
        sc = e.get("score")
        w.writerow([
            e.get("ts") or "",
            (e.get("ts") or "")[:10],
            str(e.get("year") or ""),
            "" if e.get("week") is None else str(e.get("week")),
            e.get("month") or "",
            e.get("semesterLabel") or e.get("semester") or "",
            e.get("college") or "未匹配学院",
            e.get("room") or "",
            e.get("period") or "",
            e.get("course") or "",
            sched.get("xm") or "",
            sched.get("xgh") or "",
            m.get("xm") or "",
            m.get("xgh") or "",
            "" if sc is None else "%.3f" % float(sc),
            VERIFIED_LABEL.get(e.get("state"), e.get("state") or ""),
            (e.get("note") or "").replace("\n", " "),
            e.get("snap") or "",
        ])
    # Excel 认 UTF-8 需要 BOM，否则中文全是乱码
    return "\ufeff" + buf.getvalue()


# ===== attendance (新增模块，勿与上方逻辑混用) =====
# 课堂出勤统计：3 个只读接口（明细 / 聚合统计 / 截图）+ 1 个人工修正接口。
# 数据全部读文件（data/attendance/*.jsonl、data/enrollment.json、data/seat-zones.json），不查库。
#
# 兼容线上 Python 3.6.9：
#   · 不用 f-string 调试语法、海象运算符、dataclasses、datetime 的 ISO 解析捷径（3.7+ 才有）；
#   · 时间解析统一走上面的 parse_dt()；
#   · 时间分桶复用 SEMESTER_ANCHOR / teaching_week() / semester_of_day() / bucket_of()，不另算一套。
# 目录覆盖（自测/预发用，每次调用都读环境变量，改完立即生效，不用重启进程）：
#   ATTENDANCE_DIR 明细目录、ATTENDANCE_SNAP_DIR 截图目录、
#   ATTENDANCE_ENROLLMENT 应到人数文件、SEAT_ZONES 座位容量文件；
#   后两者不设时，先找 <ATTENDANCE_DIR>/enrollment.json、<ATTENDANCE_DIR>/seat-zones.json，
#   再退回 data/ 下的同名文件。
# 口径铁律：rate = Σpresent / Σexpected（先各自求和再相除，绝不对每节课的 rate 求平均）。

from urllib.parse import quote as _att_quote
import behavior_api

ATT_STATUSES = ("ok", "no_frame", "no_camera", "model_error", "stale")
ATT_LEVELS = (("school", "按学院"), ("college", "按课程"), ("course", "按时间"))
ATT_DATE_RE = re.compile("^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
# 截图名白名单：中文/字母/数字/下划线/连字符/点 + 图片后缀，其余一律拒绝（防路径穿越）
ATT_SNAP_RE = re.compile("^[A-Za-z0-9_.\\-\\u4e00-\\u9fa5]+\\.(jpg|jpeg|png)$", re.IGNORECASE)
ATT_DEFAULT_CAP = 1000          # 拿不到教室座位数时，人工修正的上限兜底
ATT_MAX_BODY = 1 << 20          # POST body 上限 1MB
ATT_LOCK = threading.Lock()     # 修正是「读 → 改 → 原子替换」，必须串行
_ATT_CACHE = {}                 # 明细缓存：path -> {"mtime": float, "rows": [...]}
_ATT_CAP_CACHE = {"ts": 0.0, "map": {}}


class AttError(Exception):
    """出勤模块的可预期错误（带 HTTP 状态码），由 Handler 统一转成 JSON"""

    def __init__(self, msg, code=400):
        Exception.__init__(self, msg)
        self.msg = msg
        self.code = code


# ---------------------------------------------------------------- 小工具
def _att_int(val):
    """宽容取整：'42' / 42 / 42.0 都归一成 int；布尔、空、脏数据一律 None"""
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if abs(val - int(val)) < 0.000001 else None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            return int(s)
        except Exception:  # noqa: BLE001
            return None
    return None


def _att_str(val):
    if val is None:
        return ""
    return str(val).strip()


def _att_load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None


def att_dirs():
    """返回 (明细目录, 截图目录, 修正日志路径)"""
    env_base = _att_str(os.environ.get("ATTENDANCE_DIR"))
    base = env_base or os.path.join(DATA, "attendance")
    snap = _att_str(os.environ.get("ATTENDANCE_SNAP_DIR"))
    if not snap:
        if env_base:
            # 自测目录：优先 <ATTENDANCE_DIR>/snaps，其次 <ATTENDANCE_DIR>-snaps
            for cand in (os.path.join(base, "snaps"), base + "-snaps"):
                if os.path.isdir(cand):
                    snap = cand
                    break
        if not snap:
            snap = os.path.join(DATA, "attendance-snaps")
    return base, snap, os.path.join(base, "corrections.log")


def att_check_date(date):
    """date 既是查询键也是文件名：必须严格 YYYY-MM-DD，顺带挡掉路径穿越"""
    d = _att_str(date)
    if not ATT_DATE_RE.match(d):
        raise AttError("date 必须是 YYYY-MM-DD", 400)
    try:
        dt.datetime.strptime(d, "%Y-%m-%d")
    except Exception:  # noqa: BLE001
        raise AttError("date 不是合法日期: %s" % d, 400)
    return d


def att_dates(date_from="", date_to=""):
    """明细目录里有哪些天（升序），可按日期区间裁剪"""
    base, _snap, _log = att_dirs()
    if date_from and not ATT_DATE_RE.match(date_from):
        raise AttError("dateFrom 必须是 YYYY-MM-DD", 400)
    if date_to and not ATT_DATE_RE.match(date_to):
        raise AttError("dateTo 必须是 YYYY-MM-DD", 400)
    if not os.path.isdir(base):
        return []
    out = []
    for fn in os.listdir(base):
        if not fn.endswith(".jsonl"):
            continue
        d = fn[:-6]
        if not ATT_DATE_RE.match(d):
            continue
        if date_from and d < date_from:
            continue
        if date_to and d > date_to:
            continue
        out.append(d)
    out.sort()
    return out


# ---------------------------------------------------------------- 数据来源
def _att_data_path(env_key, filename):
    """配置文件定位：
    1) 显式环境变量 env_key（如 ATTENDANCE_ENROLLMENT / SEAT_COUNTS / SEAT_ZONES）
    2) 若显式设置了 ATTENDANCE_DIR（自测/隔离目录），则固定定位到 <ATTENDANCE_DIR>/<filename>
       （确保自测不会读到线上 data/ 下的真实配置）
    3) 默认生产/本地模式：主路径 data/<filename>（与 sync_academic_data / att_api 一致），
       若主路径不存在而 data/attendance/<filename> 存在则兼容回退后者。
    """
    env = _att_str(os.environ.get(env_key))
    if env:
        return env
    if _att_str(os.environ.get("ATTENDANCE_DIR")):
        return os.path.join(att_dirs()[0], filename)
    primary = os.path.join(DATA, filename)
    if os.path.isfile(primary):
        return primary
    cand = os.path.join(att_dirs()[0], filename)
    if os.path.isfile(cand):
        return cand
    return primary


def load_enrollment():
    """应到人数 {"byJxb":{教学班号:n}, "byClass":{班级号:n}}；合并 enrollment.json 与 SQLite enrollment。"""
    path = _att_data_path("ATTENDANCE_ENROLLMENT", "enrollment.json")
    obj = _att_load_json(path) if os.path.isfile(path) else None
    out = {"byJxb": {}, "byClass": {}, "source": "", "updatedAt": "", "path": path, "exists": bool(obj)}
    if isinstance(obj, dict):
        for key in ("byJxb", "byClass"):
            raw = obj.get(key)
            if not isinstance(raw, dict):
                continue
            for k, v in raw.items():
                n = _att_int(v)
                if n is not None:
                    out[key][_att_str(k)] = n
        out["source"] = _att_str(obj.get("source"))
        out["updatedAt"] = _att_str(obj.get("updatedAt"))
    db_path = os.path.join(att_dirs()[0], "attendance.db")
    if os.path.isfile(db_path):
        try:
            import sqlite3
            con = sqlite3.connect("file:%s?mode=ro" % db_path.replace("\\", "/"), uri=True)
            for r in con.execute("SELECT jxbjh, expected FROM enrollment WHERE expected IS NOT NULL AND expected > 0"):
                jx = _att_str(r[0])
                n = _att_int(r[1])
                if jx and n is not None and n > 0:
                    out["byJxb"][jx] = n
            con.close()
            out["exists"] = True
        except Exception:
            pass
    return out


_ATT_CAP_FIELDS = ("total", "seats", "seatTotal", "totalSeats", "capacity", "count", "num")


def _att_cap_of_room(val):
    """单间教室配置里抠座位数；抠不到返回 None。

    按 data/attendance-schema.md：座位数只来自 data/seat-counts.json（{"教室名": 120}），
    classrooms.json 的 size 只有「大教室/小教室」，不是座位数，绝不拿它估算；
    seat-zones.json 是座位区多边形（没有数字就是 None，不猜）。
    """
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        n = _att_int(val)
        return n if n is not None and n > 0 else None
    if not isinstance(val, dict):
        return None
    for key in _ATT_CAP_FIELDS:
        n = _att_int(val.get(key))
        if n is not None and n > 0:
            return n
    zones = val.get("zones")
    if isinstance(zones, list):
        total, hit = 0, False
        for z in zones:
            if not isinstance(z, dict):
                continue
            rows, cols = _att_int(z.get("rows")), _att_int(z.get("cols"))
            if rows and cols and rows > 0 and cols > 0:
                total += rows * cols
                hit = True
                continue
            for key in _ATT_CAP_FIELDS:
                n = _att_int(z.get(key))
                if n is not None and n > 0:
                    total += n
                    hit = True
                    break
        if hit:
            return total
    return None


def _att_caps_from(obj):
    """从一份 {教室: x} / {"rooms": {...}} / [{"name":...,"total":...}] 里抽出座位数"""
    caps = {}
    if not isinstance(obj, dict):
        return caps
    cand = obj.get("rooms") if isinstance(obj.get("rooms"), (dict, list)) else obj
    if isinstance(cand, dict):
        for k, v in cand.items():
            n = _att_cap_of_room(v)
            if n:
                caps[_att_str(k)] = n
    elif isinstance(cand, list):
        for item in cand:
            if not isinstance(item, dict):
                continue
            name = _att_str(item.get("name") or item.get("room") or item.get("id"))
            n = _att_cap_of_room(item)
            if name and n:
                caps[name] = n
    return caps


def load_seat_caps(max_age=60):
    """教室 -> 座位数。

    主源 data/seat-counts.json（契约口径），次源 data/seat-zones.json（有数字才用）。
    两个都没有就是空字典，绝不瞎编数字。
    """
    now = time.time()
    if _ATT_CAP_CACHE["map"] and now - _ATT_CAP_CACHE["ts"] < max_age:
        return _ATT_CAP_CACHE["map"]
    caps = {}
    for env_key, fname in (("SEAT_COUNTS", "seat-counts.json"), ("SEAT_ZONES", "seat-zones.json")):
        path = _att_data_path(env_key, fname)
        if not os.path.isfile(path):
            continue
        for k, n in _att_caps_from(_att_load_json(path)).items():
            caps.setdefault(k, n)      # seat-counts 优先，seat-zones 只补缺
    _ATT_CAP_CACHE["map"] = caps
    _ATT_CAP_CACHE["ts"] = now
    return caps


def att_capacity_of(room):
    """教室座位数：没有就是 None（调用方自己决定兜底）"""
    return load_seat_caps().get(_att_str(room))


def load_attendance_raw(date, use_cache=True):
    """读一天明细（按 mtime 做缓存，修正后 mtime 变了自动失效）"""
    path = os.path.join(att_dirs()[0], "%s.jsonl" % date)
    if not os.path.isfile(path):
        return []
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = 0.0
    if use_cache:
        hit = _ATT_CACHE.get(path)
        if hit is not None and hit["mtime"] == mtime:
            return hit["rows"]
    rows = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
    except Exception:  # noqa: BLE001
        return []
    if use_cache:
        _ATT_CACHE[path] = {"mtime": mtime, "rows": rows}
    return rows


# ---------------------------------------------------------------- 字段归一
def att_present_of(obj):
    """(对外 present, 系统原值, 修正人, 修正时间)

    corrected 非空时对外取修正值；corrected.orig 永远保留最初的系统值（多次修正也不覆盖）。
    """
    system = _att_int(obj.get("present"))
    cor = obj.get("corrected")
    if not isinstance(cor, dict):
        return system, system, "", ""
    fixed = _att_int(cor.get("present"))
    if fixed is None:
        return system, system, "", ""
    orig = _att_int(cor.get("orig"))
    if orig is None:
        orig = system
    return fixed, orig, _att_str(cor.get("by")), _att_str(cor.get("at"))


def att_expected_of(obj, enrollment=None):
    """应到人数：先按教学班号 byJxb；再按班级号 byClass（合班时求和）；都没有返回 None"""
    en = enrollment if isinstance(enrollment, dict) else load_enrollment()
    jxb = _att_str(obj.get("jxbjh"))
    by_jxb = en.get("byJxb") or {}
    if jxb and jxb in by_jxb:
        return _att_int(by_jxb[jxb])
    by_cls = en.get("byClass") or {}
    bjh = obj.get("bjh")
    if isinstance(bjh, str):
        bjh = [bjh]
    elif not isinstance(bjh, list):
        bjh = []
    total, hit = 0, 0
    for b in bjh:
        n = _att_int(by_cls.get(_att_str(b)))
        if n is not None:
            total += n
            hit += 1
    if hit:
        return total
    return None


def att_row(obj, enrollment=None, caps=None):
    """一条 JSONL -> 对外行（字段名与 JSONL 对齐，前端不用二次映射）"""
    present, orig, by, at = att_present_of(obj)
    cor = obj.get("corrected")
    is_corrected = isinstance(cor, dict) and _att_int(cor.get("present")) is not None
    snap = _att_str(obj.get("snap")).replace("\\", "/")
    name = os.path.basename(snap)
    room = _att_str(obj.get("room"))
    seats = obj.get("seats") if isinstance(obj.get("seats"), dict) else None
    bjh = obj.get("bjh")
    if isinstance(bjh, str):
        bjh = [bjh] if bjh else []
    elif not isinstance(bjh, list):
        bjh = []
    counts = obj.get("counts")
    conf = obj.get("confidence")
    if not isinstance(conf, (int, float)) or isinstance(conf, bool):
        conf = None
    return {
        "date": _att_str(obj.get("date")),
        "period": _att_str(obj.get("period")),
        "start": _att_str(obj.get("start")),
        "room": room,
        "camera": _att_str(obj.get("camera")),
        "courseId": _att_str(obj.get("courseId")),
        "courseName": _att_str(obj.get("courseName")),
        "teacherId": _att_str(obj.get("teacherId")),
        "teacherName": _att_str(obj.get("teacherName")),
        "college": _att_str(obj.get("college")),
        "jxbjh": _att_str(obj.get("jxbjh")),
        "bjh": [_att_str(x) for x in bjh],
        "status": _att_str(obj.get("status")) or "unknown",
        "source": _att_str(obj.get("source")),
        "present": present,
        "presentOrig": orig if is_corrected else None,
        "corrected": is_corrected,
        "correctedBy": by,
        "correctedAt": at,
        "expected": att_expected_of(obj, enrollment),
        "counts": counts if isinstance(counts, list) else None,
        "confidence": conf,
        "seats": {"total": _att_int(seats.get("total")),
                  "occupied": _att_int(seats.get("occupied"))} if seats else None,
        "capacity": (caps or {}).get(room),
        "zonesUsed": bool(obj.get("zonesUsed")),
        "snap": name,
        "snapUrl": ("/attendance-snaps/" + _att_quote(name)) if name else "",
        "model": _att_str(obj.get("model")),
        "algoVersion": _att_str(obj.get("algoVersion")),
        "createdAt": _att_str(obj.get("createdAt")),
    }


# ---------------------------------------------------------------- 口径
def att_rate(present_sum, expected_sum):
    """rate = Σpresent / Σexpected；分母 <= 0 或缺失一律 null（不返回 0，也不对单节 rate 求平均）"""
    try:
        exp = float(expected_sum or 0)
        pre = float(present_sum or 0)
    except Exception:  # noqa: BLE001
        return None
    if exp <= 0:
        return None
    return round(pre / exp, 4)


def _att_new_acc():
    return {"sessions": 0, "ok": 0, "skipped": 0, "presentSum": 0, "expectedSum": 0,
            "presentSumAll": 0, "noExpected": 0, "noPresent": 0, "unknown": 0,
            "statusCount": dict((k, 0) for k in ATT_STATUSES),
            "courses": set(), "colleges": set(), "rooms": set(), "days": set(),
            "first": "", "last": ""}


def _att_add(acc, rec):
    """把一条记录累加进聚合器。status != ok 的只进 skipped，不进 present/expected 合计。"""
    st = rec.get("status") or "unknown"
    acc["sessions"] += 1
    acc["statusCount"][st] = acc["statusCount"].get(st, 0) + 1
    if st not in ATT_STATUSES:
        acc["unknown"] += 1
    if rec.get("date"):
        acc["days"].add(rec["date"])
        if not acc["first"] or rec["date"] < acc["first"]:
            acc["first"] = rec["date"]
        if not acc["last"] or rec["date"] > acc["last"]:
            acc["last"] = rec["date"]
    if rec.get("room"):
        acc["rooms"].add(rec["room"])
    if rec.get("courseName"):
        acc["courses"].add(rec["courseName"])
    if rec.get("college"):
        acc["colleges"].add(rec["college"])
    if st != "ok":
        acc["skipped"] += 1
        return
    acc["ok"] += 1
    present = _att_int(rec.get("present"))
    if present is None:
        # 契约第三节：present=null 不参与任何人数统计（跳过，不按 0 计）
        acc["noPresent"] += 1
        return
    acc["presentSumAll"] += present
    exp = _att_int(rec.get("expected"))
    if exp is None or exp <= 0:
        acc["noExpected"] += 1
        return
    acc["presentSum"] += present
    acc["expectedSum"] += exp


def _att_pack(acc, with_courses=False):
    """聚合器 -> 对外一行；presentSum / expectedSum 用同一批「status=ok 且 expected 已知」的记录"""
    sessions = acc["sessions"]
    out = {
        "sessions": sessions,
        "presentSum": acc["presentSum"],
        "expectedSum": acc["expectedSum"],
        "rate": att_rate(acc["presentSum"], acc["expectedSum"]),
        "coverage": round(float(acc["ok"]) / sessions, 4) if sessions else None,
        "skipped": acc["skipped"],
        "noExpected": acc["noExpected"],
        "noPresent": acc["noPresent"],
        "statusCount": acc["statusCount"],
        "courses": len(acc["courses"]),
        "colleges": len(acc["colleges"]),
        "rooms": len(acc["rooms"]),
        "days": len(acc["days"]),
        "range": [acc["first"], acc["last"]] if acc["first"] else [],
    }
    r = out["rate"]
    out["ratePct"] = round(r * 100, 1) if r is not None else None
    if with_courses:
        out["courseList"] = sorted(acc["courses"])
    return out


def _att_day_summary(rows):
    """单日汇总：状态计数 + presentSum / avgPresent / coverage（分母为 0 时 null）"""
    counts = dict((k, 0) for k in ATT_STATUSES)
    present_sum, ok_n = 0, 0
    for r in rows:
        st = r.get("status") or "unknown"
        counts[st] = counts.get(st, 0) + 1
        if st == "ok":
            ok_n += 1
            v = _att_int(r.get("present"))
            if v is not None:
                present_sum += v
    total = len(rows)
    out = dict(counts)
    out["total"] = total
    out["presentSum"] = present_sum
    out["avgPresent"] = round(float(present_sum) / ok_n, 2) if ok_n else None
    out["coverage"] = round(float(ok_n) / total, 4) if total else None
    return out


# ---------------------------------------------------------------- 接口 1：单日明细
def attendance_day(date, room="", status="", limit=0):
    """GET /api/attendance —— 某天明细 + 汇总（按 start 升序）"""
    day = att_check_date(date)
    room = _att_str(room)
    status = _att_str(status)
    enrollment = load_enrollment()
    caps = load_seat_caps()
    rows = [att_row(o, enrollment, caps) for o in load_attendance_raw(day)]
    summary_all = _att_day_summary(rows)
    out = rows
    if room:
        out = [r for r in out if r["room"] == room]
    if status:
        out = [r for r in out if r["status"] == status]
    out.sort(key=lambda r: (r["start"] or "", r["room"], r["period"]))
    if limit and limit > 0:
        out = out[:limit]
    return {
        "date": day,
        "room": room,
        "status": status,
        "total": len(out),
        "totalAll": len(rows),
        "summary": _att_day_summary(out),
        "summaryAll": summary_all,
        "rows": out,
        "enrollment": {"source": enrollment["source"], "updatedAt": enrollment["updatedAt"],
                       "exists": enrollment["exists"],
                       "byJxb": len(enrollment["byJxb"]), "byClass": len(enrollment["byClass"])},
        "generatedAt": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


# ---------------------------------------------------------------- 接口 2：聚合统计
def attendance_stats(grain="week", level="school", college="", course="", date_from="", date_to=""):
    """GET /api/attendance/stats

    · 时间分桶复用 bucket_of()（内部用 SEMESTER_ANCHOR / teaching_week / semester_of_day）
    · level=school  : rows = 每个学院一行
    · level=college : rows = 学院内每门课一行（不传 college 则全院展开）
    · level=course  : rows = 指定课程按时间桶的趋势
    · rate = Σpresent / Σexpected（同一批记录先求和再相除），expectedSum 为 0/缺失时 null
    """
    if grain not in GRAIN_LABEL:
        grain = "week"
    level = _att_str(level) or "school"
    if level not in ("school", "college", "course"):
        raise AttError("level 只能是 school / college / course", 400)
    college = _att_str(college)
    course = _att_str(course)
    if level == "course" and not course:
        raise AttError("level=course 必须带 course 参数", 400)
    dates = att_dates(date_from, date_to)
    enrollment = load_enrollment()
    caps = load_seat_caps()
    try:
        cmap = teacher_college_map() or {}
    except Exception:  # noqa: BLE001
        cmap = {}
    try:
        _teachers, day_sem, fallback_sem = build_teacher_meta()
    except Exception:  # noqa: BLE001
        day_sem, fallback_sem = {}, ""

    overall = _att_new_acc()
    bucket_acc = {}
    college_acc = {}
    course_acc = {}
    cross_acc = {}
    course_bucket = {}
    bucket_meta = {}

    for day in dates:
        for obj in load_attendance_raw(day):
            rec = att_row(obj, enrollment, caps)
            if not rec["date"]:
                rec["date"] = day
            if not rec["college"]:
                rec["college"] = cmap.get(rec["teacherId"]) or "未标注学院"
            if not rec["courseName"]:
                rec["courseName"] = "未标注课程"
            if college and rec["college"] != college:
                continue
            if course and rec["courseName"] != course:
                continue
            bkey, blabel, brange = bucket_of(day, grain, day_sem, fallback_sem)
            if bkey not in bucket_meta:
                sem = semester_of_day(day, day_sem, fallback_sem)
                bucket_meta[bkey] = {"key": bkey, "label": blabel, "range": list(brange),
                                     "semester": sem, "teachingWeek": teaching_week(day, sem)}
            rec["bucket"] = bkey
            _att_add(overall, rec)
            _att_add(bucket_acc.setdefault(bkey, _att_new_acc()), rec)
            _att_add(college_acc.setdefault(rec["college"], _att_new_acc()), rec)
            _att_add(course_acc.setdefault(rec["courseName"], _att_new_acc()), rec)
            _att_add(cross_acc.setdefault(rec["college"], {}).setdefault(bkey, _att_new_acc()), rec)
            _att_add(course_bucket.setdefault(rec["courseName"], {}).setdefault(bkey, _att_new_acc()), rec)

    def bucket_order(k):
        meta = bucket_meta.get(k) or {}
        rng = meta.get("range") or [""]
        return (rng[0] or "", k)

    def bucket_out(acc_map, with_courses=False):
        out = []
        for k in sorted(acc_map, key=bucket_order):
            acc = acc_map[k]
            meta = bucket_meta.get(k) or {"key": k, "label": k, "range": [acc["first"], acc["last"]]}
            item = _att_pack(acc, with_courses)
            item["key"] = k
            item["label"] = meta.get("label") or k
            item["range"] = [acc["first"], acc["last"]] if acc["first"] else meta.get("range")
            item["teachingWeek"] = meta.get("teachingWeek")
            item["semester"] = meta.get("semester")
            out.append(item)
        return out

    if level == "school":
        rows = []
        for col in sorted(college_acc, key=lambda c: (-college_acc[c]["sessions"], c)):
            item = _att_pack(college_acc[col], with_courses=True)
            item["college"] = col
            rows.append(item)
        top_buckets = bucket_out(bucket_acc)
        cross_rows = [{"college": col,
                       "cells": dict((k, _att_pack(v)) for k, v in cells.items())}
                      for col, cells in sorted(cross_acc.items())]
    elif level == "college":
        rows = []
        for cname in sorted(course_acc, key=lambda c: (-course_acc[c]["sessions"], c)):
            item = _att_pack(course_acc[cname])
            item["course"] = cname
            item["courseName"] = cname
            cols = sorted(course_acc[cname]["colleges"])
            item["college"] = college or (cols[0] if cols else "")
            rows.append(item)
        if college:
            top_buckets = bucket_out(cross_acc.get(college) or {})
        else:
            top_buckets = bucket_out(bucket_acc)
        cross_rows = []
    else:
        rows = bucket_out(course_bucket.get(course) or {}, with_courses=False)
        for item in rows:
            item["course"] = course
            item["courseName"] = course
        top_buckets = rows
        cross_rows = []

    # 学期代码：优先取分桶里出现最多的学期
    sem_count = {}
    for meta in bucket_meta.values():
        sem = meta.get("semester") or ""
        if sem:
            sem_count[sem] = sem_count.get(sem, 0) + 1
    sem_code = ""
    if sem_count:
        sem_code = max(sem_count.items(), key=lambda kv: kv[1])[0]

    summary = _att_pack(overall)
    summary["range"] = [dates[0], dates[-1]] if dates else []
    summary["dayList"] = dates
    return {
        "grain": grain,
        "grainLabel": GRAIN_LABEL[grain],
        "level": level,
        "enabledGrains": [{"key": k, "label": v} for k, v in GRAIN_LABEL.items()],
        "enabledLevels": [{"key": k, "label": v} for k, v in ATT_LEVELS],
        "semesterCode": sem_code,
        "semesterLabel": semester_label(sem_code),
        "range": [dates[0], dates[-1]] if dates else [],
        "filter": {"college": college, "course": course, "dateFrom": date_from, "dateTo": date_to},
        "buckets": top_buckets,
        "rows": rows,
        "cross": cross_rows,
        "summary": summary,
        "coverage": summary["coverage"],
        "rate": summary["rate"],
        "enrollment": {"source": enrollment["source"], "updatedAt": enrollment["updatedAt"],
                       "exists": enrollment["exists"],
                       "byJxb": len(enrollment["byJxb"]), "byClass": len(enrollment["byClass"])},
        "generatedAt": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


# ---------------------------------------------------------------- 接口 3：截图（防穿越）
def attendance_snap_path(name):
    """截图名 -> 绝对路径；不合法直接抛 AttError(403)。

    白名单：^[A-Za-z0-9_.\\-\\u4e00-\\u9fa5]+\\.(jpg|jpeg|png)$
    另外拒绝含 .. / 斜杠 / 绝对路径的名字，最后再用 realpath 确认没跑出截图目录。
    """
    raw = unquote(_att_str(name))
    if not raw:
        raise AttError("bad name", 403)
    if ".." in raw or "/" in raw or "\\" in raw or ":" in raw:
        raise AttError("bad name", 403)
    if os.path.isabs(raw) or os.path.basename(raw) != raw:
        raise AttError("bad name", 403)
    if not ATT_SNAP_RE.match(raw):
        raise AttError("bad name", 403)
    snap_dir = att_dirs()[1]
    root = os.path.realpath(snap_dir)
    cand = os.path.realpath(os.path.join(root, raw))
    if cand != root and not cand.startswith(root + os.sep):
        raise AttError("bad name", 403)
    return cand


# ---------------------------------------------------------------- 接口 4：人工修正
def _att_log_correction(date, room, period, orig, present, by, matched):
    """一行一条审计：时间  操作人  date/room/period  原值  新值"""
    log_path = att_dirs()[2]
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = "%s\tby=%s\tdate=%s\troom=%s\tperiod=%s\torig=%s\tpresent=%s\tmatched=%d\n" % (
        ts, by, date, room, period,
        "" if orig is None else str(orig), str(present), matched)
    try:
        parent = os.path.dirname(log_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:  # noqa: BLE001
        pass


# ===== attendance live（实时查询页用；2026-11-01 新增）=====
ATT_LIVE_BASELINE_DAYS = 14


ATT_COURSE_WINDOW_MIN = 120      # 一节课从开始到采样的最大追溯窗口


def _lookup_live_expected(room, date, period="", jxbjh=""):
    """查找实时教室当前课次对应的真实选课应到人数（先查 jxbjh / enrollment.json，再查 SQLite）。"""
    by_jxb, by_jxb_src, _ = _enrollment_lookup()
    jx = _att_str(jxbjh)
    if jx:
        expected = _course_expected(by_jxb.get(jx), by_jxb_src.get(jx))
        if expected[0] is not None:
            return expected
    db_path = os.path.join(att_dirs()[0], "attendance.db")
    if not os.path.isfile(db_path):
        return None, ""
    import sqlite3
    from contextlib import closing
    try:
        with closing(sqlite3.connect("file:%s?mode=ro" % db_path.replace("\\", "/"), uri=True)) as con:
            if jx:
                row = con.execute("SELECT expected,source FROM enrollment WHERE jxbjh=?", (jx,)).fetchone()
                if row:
                    return _course_expected(*row)
                return None, ""
            p_num = _att_int(str(period).split("-")[0]) if period else None
            if p_num is None:
                return None, ""
            canon = _canon_room_name(room)
            rows = con.execute(
                "SELECT room,jxbjh,expected,expected_source FROM session "
                "WHERE date=? AND period_from<=? AND period_to>=?", (date, p_num, p_num))
            matches = [row for row in rows if _canon_room_name(row[0]) == canon]
            if len(matches) == 1:
                return _course_expected(matches[0][2], matches[0][3])
    except sqlite3.Error:
        pass
    return None, ""


def attendance_live(room, date="", period="", start="", jxbjh=""):
    """某间教室的实时到课人数 + 出勤率/上座率 + 今日序列。"""
    import glob
    room = (room or "").strip()
    if not room:
        raise AttError("缺少 room 参数", 400)
    if not date:
        date = dt.date.today().isoformat()
    att_check_date(date)

    canon = _canon_room_name(room)
    rows_today = load_attendance_raw(date)
    mine = [r for r in rows_today if _canon_room_name(r.get("room")) == canon]
    mine.sort(key=lambda r: str(r.get("createdAt") or ""))

    # 按课程时段筛：给了 start 就只认「该节课开始后 PRIOR_WINDOW 分钟内」的采样，
    # 避免把上一节课的人数当成这一节的。
    period = _att_str(period)
    start = _att_str(start)
    scope = "latest"          # latest=当天最新；course=本节课时段
    in_course = mine
    if start:
        scope = "course"
        base = parse_dt(start)
        if base:
            lo = base
            hi = base + dt.timedelta(minutes=ATT_COURSE_WINDOW_MIN)
            in_course = []
            for r in mine:
                t = parse_dt(str(r.get("createdAt") or ""))
                if t is None:
                    continue
                if lo <= t <= hi:
                    in_course.append(r)
            # period 也匹配的话再收一次（同一时段可能有合班多门课）
            if period:
                only = [r for r in in_course if _att_str(r.get("period")) == period]
                if only:
                    in_course = only
                elif not in_course:
                    # 时间窗口内没有采样，但当天有「同节次」的记录：
                    # 手动采样（--force）会写成该教室第一节课的 period、时间戳却是当前时刻，
                    # 因此不能只按时间窗口判，退回按节次匹配，避免"刚采完还显示未采样"。
                    fallback = [r for r in mine if _att_str(r.get("period")) == period]
                    if fallback:
                        in_course = fallback

    ok_rows = [r for r in in_course
               if str(r.get("status") or "") == "ok" and r.get("present") is not None]

    present = None
    updated_at = ""
    last = None
    if ok_rows:
        last = ok_rows[-1]
        present = att_present_of(last)[0]
        updated_at = str(last.get("createdAt") or "")
    elif in_course:
        last = in_course[-1]

    # 基线：近 N 天（含当天）该教室的最大观测值
    baseline = 0
    baseline_from = ""
    baseline_days_seen = 0
    try:
        d0 = parse_dt(date + " 00:00:00")
        days = []
        for i in range(ATT_LIVE_BASELINE_DAYS):
            days.append((d0 - dt.timedelta(days=i)).strftime("%Y-%m-%d"))
        for d in days:
            day_max = 0
            for r in load_attendance_raw(d):
                if _canon_room_name(r.get("room")) != canon:
                    continue
                if str(r.get("status") or "") != "ok":
                    continue
                v = r.get("present")
                if v is None:
                    continue
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    continue
                if v > day_max:
                    day_max = v
            if day_max > 0:
                baseline_days_seen += 1
                if day_max > baseline:
                    baseline = day_max
                    baseline_from = d
    except Exception:
        baseline = 0
        baseline_days_seen = 0

    expected, expected_src = _lookup_live_expected(room, date, period=period, jxbjh=jxbjh)

    # 有真实选课应到分母时直接计算真实「出勤率」；否则回退到近 14 天峰值「上座率」
    MIN_BASELINE_DAYS = 3
    rate = None
    rate_label = "上座率"
    rate_hint = (("历史峰值基线（近 %d 天最大 %d 人）" % (ATT_LIVE_BASELINE_DAYS, baseline))
                 if baseline_days_seen >= MIN_BASELINE_DAYS
                 else ("历史样本不足（仅 %d 天），暂不计算比率" % baseline_days_seen))
    if expected and expected > 0:
        rate_label = "出勤率"
        rate_hint = "教务选课应到 %d 人" % expected
        if present is not None:
            rate = round(float(present) / float(expected), 4)
    elif baseline > 0 and present is not None and baseline_days_seen >= MIN_BASELINE_DAYS:
        rate = round(float(present) / float(baseline), 4)

    # 今日序列（按 createdAt 升序，供前端画小趋势）
    series = []
    for r in ok_rows:
        series.append({
            "slot": str(r.get("slot") or r.get("period") or ""),
            "present": att_present_of(r)[0],
            "at": str(r.get("createdAt") or "")[11:16],
        })

    snap = ""
    if last:
        snap = str(last.get("snap") or "")

    return {
        "room": room,
        "date": date,
        "present": present,
        "expected": expected,
        "expectedSource": expected_src,
        "updatedAt": updated_at,
        "status": str((last or {}).get("status") or "no_data"),
        "source": str((last or {}).get("source") or ""),
        "snap": snap,
        "snapUrl": ("/attendance-snaps/" + snap) if snap else "",
        "baseline": baseline,
        "baselineFrom": baseline_from,
        "baselineDays": ATT_LIVE_BASELINE_DAYS,
        "baselineSamples": baseline_days_seen,
        "rate": rate,
        "rateLabel": rate_label,
        "rateHint": rate_hint,
        "series": series,
        "scope": scope,
        "courseStart": start,
        "coursePeriod": period,
        "sampledCount": len(ok_rows),
        "needSample": (scope == "course" and present is None),
    }


_SAMPLE_LOCK = threading.Lock()


def attendance_sample_now(room):
    """立即对本教室抓拍一次并计数（同步，约 30-60 秒，进程内互斥防并发打爆 CPU/RTSP）。

    为什么走子进程：
        server.py 跑在系统 Python 3.6 且只有标准库，没有 cv2；
        真正的推理在 /opt/face/python 里。所以这里 subprocess 调 count_worker 的
        --once --force 单教室模式，它会把结果原子写进当天的 jsonl，随后再读出来返回。
    """
    import subprocess

    room = (room or "").strip()
    if not room:
        raise AttError("缺少 room 参数", 400)
    if not _SAMPLE_LOCK.acquire(False):
        raise AttError("已有实时采样任务正在执行，请稍后再试", 409)

    try:
        py = "/opt/face/python/bin/python3"
        if not os.path.exists(py):
            py = sys.executable
        script = os.path.join(ROOT, "tools", "count_worker.py")
        model = os.path.join(ROOT, "data", "models", "head_yolov8s_960.onnx")
        if not os.path.exists(model):
            model = os.path.join(ROOT, "data", "models", "count", "head_yolov8s_960.onnx")
        if not os.path.exists(py):
            raise AttError("找不到推理环境 %s" % py, 500)
        if not os.path.exists(script):
            raise AttError("找不到 count_worker.py", 500)

        cmd = [py, script, "--root", ROOT, "--model", model,
               "--input-size", "960", "--tiles", "2x2", "--conf", "0.35",
               "--dual", "--dual-recall-conf", "0.25", "--dual-recall-tiles", "2x2",
               "--core-assign",
               "--hub", os.environ.get("CAM_HUB", "http://127.0.0.1:9800"),
               "--once", "--room", room, "--force"]
        t0 = time.time()
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    cwd=ROOT)
            try:
                out = proc.communicate(timeout=180)[0] or b""
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
                raise AttError("采样超时（>180 秒）", 504)
        except AttError:
            raise
        except Exception as e:  # noqa: BLE001
            raise AttError("采样进程启动失败：%s" % e, 500)

        text = out.decode("utf-8", "replace")
        elapsed = round(time.time() - t0, 1)
        tail = "\n".join([ln for ln in text.strip().split("\n") if ln.strip()][-6:])

        today = dt.date.today().isoformat()
        rows = load_attendance_raw(today, use_cache=False)
        mine = [r for r in rows if str(r.get("room") or "") == room]
        mine.sort(key=lambda r: str(r.get("createdAt") or ""))
        last = mine[-1] if mine else None
        return {
            "ok": bool(last),
            "room": room,
            "elapsedSec": elapsed,
            "present": att_present_of(last)[0] if last else None,
            "status": str((last or {}).get("status") or "unknown"),
            "updatedAt": str((last or {}).get("createdAt") or ""),
            "snap": str((last or {}).get("snap") or ""),
            "snapUrl": ("/attendance-snaps/" + str((last or {}).get("snap") or ""))
                       if (last or {}).get("snap") else "",
            "logTail": tail,
        }
    finally:
        _SAMPLE_LOCK.release()


def attendance_correct(payload):
    """POST /api/attendance/correct

    body: {"date","room","period","present","by"}
    只改对应行的 corrected 字段（不动物理 present 列），临时文件 + os.replace 原子写回；
    corrected.orig 保留最初的系统值；审计追加到 <明细目录>/corrections.log。
    """
    if not isinstance(payload, dict):
        raise AttError("body 必须是 JSON 对象", 400)
    date = att_check_date(payload.get("date"))
    room = _att_str(payload.get("room"))
    if not room:
        raise AttError("room 必填", 400)
    # 契约第三节：period 允许是空字符串（count_worker --room 强制调试时），
    # 所以这里只拒绝「字段缺失」，不拒绝空串——空串本身就是 (date, room, period) 去重键的一部分。
    if "period" not in payload or payload.get("period") is None:
        raise AttError("period 必填（调试行可传空字符串）", 400)
    period = _att_str(payload.get("period"))
    if payload.get("present") is None or isinstance(payload.get("present"), bool):
        raise AttError("present 必须是非负整数", 400)
    value = _att_int(payload.get("present"))
    if value is None or value < 0:
        raise AttError("present 必须是非负整数", 400)
    by = _att_str(payload.get("_authActor")) or _att_str(payload.get("by")) or "unknown"
    base = att_dirs()[0]
    path = os.path.join(base, "%s.jsonl" % date)
    if not os.path.isfile(path):
        raise AttError("没有 %s 的出勤明细" % date, 404)

    found_present, found_orig, matched, cap = None, None, 0, None
    with ATT_LOCK:
        try:
            with open(path, encoding="utf-8") as f:
                lines = f.readlines()
        except Exception as e:  # noqa: BLE001
            raise AttError("读明细失败: %s" % e, 500)
        now_s = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        seat_total = None
        for i, line in enumerate(lines):
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(obj, dict):
                continue
            if _att_str(obj.get("room")) != room or _att_str(obj.get("period")) != period:
                continue
            system = _att_int(obj.get("present"))
            _cur, cur_orig, _b, _a = att_present_of(obj)
            cor = obj.get("corrected")
            if not isinstance(cor, dict):
                cor = {}
            keep_orig = _att_int(cor.get("orig"))
            if keep_orig is None:
                keep_orig = cur_orig if cur_orig is not None else system
            if keep_orig is None:
                keep_orig = 0
            obj["corrected"] = {"present": value, "by": by, "at": now_s, "orig": keep_orig}
            lines[i] = json.dumps(obj, ensure_ascii=False) + "\n"
            found_present, found_orig = value, keep_orig
            matched += 1
            # 容量上限：seat-counts.json > 该行 seats.total（worker 标定值） > 1000 兜底
            seats = obj.get("seats")
            if isinstance(seats, dict):
                st = _att_int(seats.get("total"))
                if st is not None and st > 0 and (seat_total is None or st > seat_total):
                    seat_total = st
        if not matched:
            raise AttError("未找到 date=%s room=%s period=%s 的记录" % (date, room, period), 404)
        cap = att_capacity_of(room) or seat_total or ATT_DEFAULT_CAP
        if value > cap:
            raise AttError("present=%d 超过教室容量上限 %d" % (value, cap), 400)
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(lines)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except Exception as e:  # noqa: BLE001
            try:
                if os.path.isfile(tmp):
                    os.remove(tmp)
            except Exception:  # noqa: BLE001
                pass
            raise AttError("原子写回失败: %s" % e, 500)
        _ATT_CACHE.pop(path, None)

    _att_log_correction(date, room, period, found_orig, found_present, by, matched)
    return {"ok": True, "date": date, "room": room, "period": period,
            "present": found_present, "orig": found_orig, "matched": matched,
            "by": by, "capacity": cap,
            "at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}


# ---------------------------------------------------------------- HTTP
# ---------------------------------------------------------------- HTTP 安全与鉴权
_WEB_STATIC_EXT = {
    ".html", ".css", ".js", ".svg", ".png", ".jpg", ".jpeg", ".gif",
    ".webp", ".ico", ".woff", ".woff2", ".json", ".map",
}
_FORBIDDEN_STATIC_PARTS = (".bak", ".old", ".orig", ".tmp", ".swp", ".pyc", ".pyo")
_SESSION_COOKIE = "sdnu_sid"
_SESSION_TTL = 12 * 3600
_PROCESS_SESSION_KEY = ""


def _session_key():
    """读取/初始化 HMAC 会话签名密钥（环境 > 配置 > data/.session_secret > 进程随机）。"""
    global _PROCESS_SESSION_KEY
    env = _att_str(os.environ.get("SESSION_SECRET")) or _att_str(secret("SESSION_SECRET"))
    if env:
        return env.encode("utf-8")
    if _PROCESS_SESSION_KEY:
        return _PROCESS_SESSION_KEY.encode("utf-8")
    sec_path = os.path.join(DATA, ".session_secret")
    if os.path.isfile(sec_path):
        try:
            raw = open(sec_path, "r", encoding="utf-8").read().strip()
            if len(raw) >= 32:
                _PROCESS_SESSION_KEY = raw
                return _PROCESS_SESSION_KEY.encode("utf-8")
        except Exception:
            pass
    raw = _secrets_mod.token_hex(32)
    _PROCESS_SESSION_KEY = raw
    try:
        os.makedirs(DATA, exist_ok=True)
        with open(sec_path, "w", encoding="utf-8") as f:
            f.write(raw)
        try:
            os.chmod(sec_path, 0o600)
        except Exception:
            pass
    except Exception:
        pass
    return _PROCESS_SESSION_KEY.encode("utf-8")


def _auth_users():
    """返回 {username: secret_or_pwd} 与 Bearer token。"""
    users = {}
    raw_map = os.environ.get("ADMIN_USERS") or secret("ADMIN_USERS")
    if isinstance(raw_map, dict):
        for k, v in raw_map.items():
            if str(k).strip() and str(v or ""):
                users[str(k).strip()] = str(v)
    elif isinstance(raw_map, str) and raw_map.strip().startswith("{"):
        try:
            for k, v in json.loads(raw_map).items():
                if str(k).strip() and str(v or ""):
                    users[str(k).strip()] = str(v)
        except Exception:
            pass
    u = _att_str(os.environ.get("ADMIN_USER") or secret("ADMIN_USER", "admin"))
    p = str(os.environ.get("ADMIN_PWD") or secret("ADMIN_PWD", "") or "")
    if u and p:
        users.setdefault(u, p)
    tok = str(os.environ.get("ADMIN_TOKEN") or secret("ADMIN_TOKEN", "") or "")
    return users, tok, (u or "admin")


# ---------------------------------------------------------------- 读侧鉴权开关
# READ_AUTH=off | pii | all
#   off：显式启用旧部署的匿名读模式
#   pii：证件照 / 人脸抓拍 / 人脸事件与核验记录 / 刷卡明细（姓名工号卡号）/ 出勤截图 需要登录
#   all：除 /api/auth/*、/api/health 与静态资源外，全部接口需要登录
_READ_AUTH_PII_PREFIXES = (
    "/api/face/photo/",
    "/api/face/snap/",
    "/api/face/events",
    "/api/face/verified",
    "/api/cards",
    "/attendance-snaps/",
    "/api/attendance/snap/",
)
_READ_AUTH_PUBLIC = {"/api/auth/status", "/api/health"}


# ---------------------------------------------------------------- 认证总开关
# AUTH_MODE=off（默认）：不启用登录，任何页面直接可看可改，操作人记为 ANON_ACTOR，
#   行为与加入登录体系之前一致；READ_AUTH 在此模式下强制为 off。
# AUTH_MODE=on：启用登录 / 会话 / 写接口鉴权 / READ_AUTH 读侧保护。
ANON_ACTOR = "web"


def _auth_enabled():
    raw = (_att_str(os.environ.get("AUTH_MODE"))
           or _att_str(secret("AUTH_MODE", ""))
           or "off").strip().lower()
    return raw == "on"


def _read_auth_level():
    if not _auth_enabled():
        return "off"
    raw = (_att_str(os.environ.get("READ_AUTH"))
           or _att_str(secret("READ_AUTH", ""))
           or "all").strip().lower()
    return raw if raw in ("off", "pii", "all") else "all"


def _read_auth_need(path, level):
    """返回该 GET 路径在当前 READ_AUTH 档位下是否必须已登录。"""
    if level == "off" or not path:
        return False
    if path in _READ_AUTH_PUBLIC:
        return False
    if level == "pii":
        return path.startswith(_READ_AUTH_PII_PREFIXES)
    # all：静态资源放行（否则登录页本身加载不出来），其余 /api/* 全要登录
    return path.startswith(("/api/", "/attendance-snaps/"))


def _sign_session(user, ttl=_SESSION_TTL):
    exp = int(time.time()) + int(ttl)
    payload = ("%s|%d" % (user, exp)).encode("utf-8")
    b64 = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    sig = base64.urlsafe_b64encode(
        hmac.new(_session_key(), b64.encode("ascii"), hashlib.sha256).digest()
    ).decode("ascii").rstrip("=")
    return "%s.%s" % (b64, sig)


def _verify_session(token):
    if not token or "." not in token:
        return None
    try:
        b64, sig = token.split(".", 1)
        expected = base64.urlsafe_b64encode(
            hmac.new(_session_key(), b64.encode("ascii"), hashlib.sha256).digest()
        ).decode("ascii").rstrip("=")
        if not hmac.compare_digest(sig, expected):
            return None
        pad = "=" * ((4 - len(b64) % 4) % 4)
        raw = base64.urlsafe_b64decode((b64 + pad).encode("ascii")).decode("utf-8")
        user, exp_s = raw.rsplit("|", 1)
        if not user or int(exp_s) < int(time.time()):
            return None
        return user
    except Exception:
        return None


def _is_safe_web_target(web_root, target):
    """静态资源安全校验：禁止路径穿越、隐藏文件、备份扩展名及非白名单后缀。"""
    if target != web_root and not target.startswith(web_root + os.sep):
        return False
    rel = os.path.relpath(target, web_root)
    parts = rel.replace("\\", "/").split("/")
    for seg in parts:
        if not seg or seg == ".":
            continue
        if seg.startswith("."):
            return False
        low = seg.lower()
        if any(bad in low for bad in _FORBIDDEN_STATIC_PARTS) or low.endswith("~"):
            return False
    ext = os.path.splitext(target)[1].lower()
    if ext not in _WEB_STATIC_EXT:
        return False
    return True


class Handler(BaseHTTPRequestHandler):
    server_version = "ReID-Demo/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def _auth_actor(self):
        """从 Authorization Bearer 或签名 Cookie 提取已认证操作人；失败返回 None。

        AUTH_MODE=off（默认）时不启用登录：一律以 ANON_ACTOR 作为操作人，
        写接口不再要求认证，与加入登录之前的行为一致。
        """
        if not _auth_enabled():
            return ANON_ACTOR
        users, tok, tok_user = _auth_users()
        auth_hdr = str(self.headers.get("Authorization") or "").strip()
        if auth_hdr.lower().startswith("bearer "):
            given = auth_hdr[7:].strip()
            if tok and given and hmac.compare_digest(given.encode("utf-8"), tok.encode("utf-8")):
                return tok_user
            return None
        cookie_hdr = str(self.headers.get("Cookie") or "")
        if cookie_hdr:
            c = SimpleCookie()
            try:
                c.load(cookie_hdr)
            except Exception:
                return None
            if _SESSION_COOKIE in c:
                user = _verify_session(c[_SESSION_COOKIE].value)
                if user and (users or tok):
                    return user
        return None

    def _read_json_body(self, max_bytes=ATT_MAX_BODY, allow_empty=False):
        raw_cl = self.headers.get("Content-Length")
        if raw_cl is None or not str(raw_cl).strip():
            n = 0
        else:
            try:
                n = int(str(raw_cl).strip())
            except Exception:
                return None, ("Content-Length 非法", 400)
        if n < 0:
            return None, ("Content-Length 非法", 400)
        if n == 0:
            if allow_empty:
                return {}, None
            return None, ("空请求体", 400)
        if n > max_bytes:
            return None, ("请求体过大（上限 %d 字节）" % max_bytes, 413)
        raw = self.rfile.read(n)
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception as e:
            return None, ("body 不是合法 JSON: %s" % e, 400)
        if not isinstance(obj, dict):
            return None, ("body 必须是 JSON 对象", 400)
        obj.pop("_authActor", None)
        return obj, None

    # ---------- helpers
    def send_json(self, obj, code=200, extra_headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if code == 413:
            self.send_header("Connection", "close")
            self.close_connection = True
        for k, v in (extra_headers or []):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def send_bytes(self, body, ctype="application/octet-stream", download=""):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if download:
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % download)
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path):
        if not os.path.isfile(path):
            self.send_json({"error": "not found", "path": path}, 404)
            return
        ext = os.path.splitext(path)[1].lower()
        with open(path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", MIME.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    # ---------- routes
    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        p = u.path

        try:
            # 读侧鉴权开关（默认 all）
            if _read_auth_need(p, _read_auth_level()) and not self._auth_actor():
                return self.send_json({
                    "ok": False,
                    "error": "需要管理员认证",
                    "needAuth": True,
                }, 401)

            if _att_api is not None and p.startswith("/api/att/"):
                _code, _obj = _att_api.handle_get(ROOT, p, q)
                return self.send_json(_obj, _code)

            if p == "/api/classrooms":
                return self.send_file(os.path.join(DATA, "classrooms.json"))

            if p == "/api/schedule":
                date = (q.get("date") or [dt.date.today().isoformat()])[0]
                force = (q.get("force") or ["0"])[0] == "1"
                rows, src = load_day(date, force=force)
                cards_raw, card_src = load_day_cards(date)
                cards = enrich_cards(cards_raw)
                return self.send_json({
                    "date": date, "source": src, "total": len(rows),
                    "cardSource": card_src, "cardTotal": len(cards),
                    "rows": fuse_status(attach_face(enrich(rows, cards))),
                })

            if p == "/api/cards":
                date = (q.get("date") or [dt.date.today().isoformat()])[0]
                force = (q.get("force") or ["0"])[0] == "1"
                room = (q.get("room") or [""])[0].strip()
                kw = (q.get("q") or [""])[0].strip()
                action = (q.get("action") or [""])[0].strip()
                only_ok = (q.get("ok") or [""])[0] == "1"
                raw, src = load_day_cards(date, force=force)
                cards = enrich_cards(raw)
                out = cards
                if room:
                    out = [c for c in out if c["room"] == room]
                if kw:
                    out = [c for c in out if kw in (c["person"] or "") or kw in (c["staffNo"] or "") or kw in (c["cardNo"] or "")]
                if action:
                    out = [c for c in out if c["action"] == action]
                if only_ok:
                    out = [c for c in out if c["ok"]]
                return self.send_json({
                    "date": date, "source": src, "summary": card_summary(cards),
                    "total": len(out), "rows": out,
                    "deviceMap": {"mapped": len(DEVICE_ROOM), "summary": DEVICE_MAP.get("summary", {}),
                                  "generatedAt": DEVICE_MAP.get("generatedAt", "")},
                })

            if p == "/api/device-map":
                return self.send_json(DEVICE_MAP)

            if behavior_api.handle(self, p, q): return
            if p == "/api/stats":
                date = (q.get("date") or [dt.date.today().isoformat()])[0]
                rows, src = load_day(date)
                cards_raw, card_src = load_day_cards(date)
                cards = enrich_cards(cards_raw)
                enriched = fuse_status(attach_face(enrich(rows, cards)))
                return self.send_json({"source": src, "cardSource": card_src,
                                       "cards": card_summary(cards), **stats_of(enriched, date)})

            if p == "/api/current":
                date = dt.date.today().isoformat()
                rows, src = load_day(date)
                cards_raw, card_src = load_day_cards(date)
                cards = enrich_cards(cards_raw)
                now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                enriched = fuse_status(attach_face(enrich(rows, cards)))
                cur = [r for r in enriched if r["start"] <= now <= r["end"]]
                nxt = [r for r in enriched if r["start"] > now]
                return self.send_json(
                    {"date": date, "source": src, "cardSource": card_src, "now": now,
                     "current": cur, "next": nxt[:20], "recentCards": cards[:20]}
                )

            if p == "/api/days":
                files = sorted(os.listdir(CACHE)) if os.path.isdir(CACHE) else []
                days = [f[9:-5] for f in files if f.startswith("schedule-") and f.endswith(".json")]
                card_days = [f[6:-5] for f in files if f.startswith("cards-") and f.endswith(".json")]
                return self.send_json({"days": days, "cardDays": card_days})

            if p == "/api/streams":
                return self.send_json(build_streams())

            if p == "/api/hub/health":
                return self.send_json({"hub": HUB, "health": hub_health()})

            if p == "/api/face/status":
                return self.send_json({
                    "status": load_face_status(),
                    "db": load_face_db_meta(),
                    "now": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                })

            if p == "/api/face/db":
                return self.send_json(load_face_db_meta())

            if p == "/api/face/events":
                date = (q.get("date") or [dt.date.today().isoformat()])[0]
                room = (q.get("room") or [""])[0].strip()
                try:
                    limit = max(1, min(1000, int((q.get("limit") or ["200"])[0])))
                except Exception:  # noqa: BLE001
                    limit = 200
                rows = load_face_events(date, room, limit)
                return self.send_json({"date": date, "room": room, "total": len(rows), "rows": rows})

            if p in ("/api/face/verified", "/api/face/verified.csv"):
                dates_q = (q.get("dates") or [""])[0].strip()
                days = [d.strip() for d in dates_q.split(",") if d.strip()] if dates_q else None
                state_q = (q.get("state") or [""])[0].strip()
                room_q = (q.get("room") or [""])[0].strip()
                try:
                    limit = max(1, min(5000, int((q.get("limit") or ["2000"])[0])))
                except Exception:  # noqa: BLE001
                    limit = 2000
                rows, dates = load_face_verified(
                    days, state_q, room_q, limit,
                    (q.get("semester") or [""])[0].strip(),
                    (q.get("week") or [""])[0].strip(),
                    (q.get("month") or [""])[0].strip(),
                    (q.get("college") or [""])[0].strip(),
                    (q.get("year") or [""])[0].strip())
                if p.endswith(".csv"):
                    return self.send_bytes(
                        verified_csv(rows).encode("utf-8"),
                        "text/csv; charset=utf-8",
                        "face-verified-%s.csv" % dt.date.today().isoformat())
                return self.send_json({
                    "total": len(rows), "rows": rows, "dates": dates,
                    "summary": verified_summary(rows),
                    "states": [{"key": k, "label": VERIFIED_LABEL[k]} for k in VERIFIED_STATES],
                    "now": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                })

            if p == "/api/stats/school":
                grain = (q.get("grain") or ["week"])[0].strip()
                return self.send_json(school_stats(grain))

            if p == "/api/stats/sync":
                if (q.get("from") or [""])[0].strip():
                    if not self._auth_actor():
                        return self.send_json({"ok": False, "error": "需要管理员认证", "needAuth": True}, 401)
                    return self.send_json(start_sync(
                        (q.get("from") or [""])[0].strip(),
                        (q.get("to") or [""])[0].strip(),
                        (q.get("force") or [""])[0] == "1"))
                return self.send_json({"state": sync_status()})

            if p == "/api/face/stats":
                grain = (q.get("grain") or ["week"])[0].strip()
                return self.send_json(face_stats(grain))

            if p.startswith("/api/face/photo/"):
                xgh = unquote(p[len("/api/face/photo/"):]).strip()
                if not re.match(r"^[0-9A-Za-z_-]{1,32}$", xgh):
                    return self.send_json({"error": "bad id"}, 400)
                return self.send_file(os.path.join(TEACHER_PHOTOS, xgh + ".jpg"))

            if p.startswith("/api/face/snap/"):
                name = unquote(p[len("/api/face/snap/"):]).strip()
                if os.path.basename(name) != name or not name.lower().endswith(".jpg"):
                    return self.send_json({"error": "bad name"}, 400)
                return self.send_file(os.path.join(FACE_SNAPS, name))

            # ===== attendance (新增模块，勿与上方逻辑混用) =====
            if p == "/api/attendance":
                try:
                    return self.send_json(attendance_day(
                        (q.get("date") or [dt.date.today().isoformat()])[0],
                        (q.get("room") or [""])[0],
                        (q.get("status") or [""])[0],
                        _att_int((q.get("limit") or ["0"])[0]) or 0))
                except AttError as e:
                    return self.send_json({"error": e.msg}, e.code)

            if p == "/api/attendance/live":
                return self.send_json(attendance_live(
                    q.get("room", [""])[0], q.get("date", [""])[0],
                    q.get("period", [""])[0], q.get("start", [""])[0],
                    q.get("jxbjh", [""])[0]))
            if p == "/api/attendance/sample":
                if not self._auth_actor():
                    return self.send_json({"ok": False, "error": "需要管理员认证", "needAuth": True}, 401)
                return self.send_json(attendance_sample_now(q.get("room", [""])[0]))
            if p == "/api/attendance/stats":
                try:
                    return self.send_json(attendance_stats(
                        (q.get("grain") or ["week"])[0],
                        (q.get("level") or ["school"])[0],
                        (q.get("college") or [""])[0],
                        (q.get("course") or [""])[0],
                        (q.get("dateFrom") or [""])[0],
                        (q.get("dateTo") or [""])[0]))
                except AttError as e:
                    return self.send_json({"error": e.msg}, e.code)

            if p.startswith("/attendance-snaps/"):
                try:
                    return self.send_file(attendance_snap_path(p[len("/attendance-snaps/"):]))
                except AttError as e:
                    return self.send_json({"error": e.msg}, e.code)

            # 契约文档里举的例子是 /api/attendance/snap/<文件名>，这里是同一个实现的别名
            if p.startswith("/api/attendance/snap/"):
                try:
                    return self.send_file(attendance_snap_path(p[len("/api/attendance/snap/"):]))
                except AttError as e:
                    return self.send_json({"error": e.msg}, e.code)

            if p == "/api/auth/status":
                actor = self._auth_actor()
                return self.send_json({
                    "ok": True,
                    "authenticated": bool(actor),
                    "user": actor or "",
                    "authEnabled": _auth_enabled(),
                    "readAuth": _read_auth_level(),
                })

            if p == "/api/health":
                if not self._auth_actor():
                    return self.send_json({"ok": True})
                st = load_face_status()
                return self.send_json({
                    "ok": True, "time": dt.datetime.now().isoformat(timespec="seconds"),
                    "face": {"updatedAt": st.get("updatedAt", ""), "worker": st.get("worker", {})},
                })

                        # --- 听课状态路由（由 deploy_state.py 注入）---
            if p.startswith("/api/state/"):
                if att_state_api is None:
                    return self.send_json({"ok": False, "error": "状态模块未部署"}, 404)
                _code, _payload = att_state_api.dispatch(ROOT, p, q)
                return self.send_json(_payload, _code)

            # 静态文件（严格 realpath 越界、禁止 .bak/隐藏文件及非白名单后缀）
            web_root = os.path.realpath(WEB)
            rel = unquote(p).lstrip("/") or "index.html"
            target = os.path.realpath(os.path.join(web_root, rel))
            if target != web_root and not target.startswith(web_root + os.sep):
                return self.send_json({"error": "forbidden"}, 403)
            if os.path.isdir(target):
                target = os.path.realpath(os.path.join(target, "index.html"))
            # 前端路由 (#/xxx) 由 JS 处理，未知扩展回落到 index.html
            if not os.path.isfile(target) and "." not in os.path.basename(target):
                target = os.path.realpath(os.path.join(web_root, "index.html"))
            if not _is_safe_web_target(web_root, target):
                return self.send_json({"error": "forbidden"}, 403)
            return self.send_file(target)
        except Exception as e:  # noqa: BLE001
            self.send_json({"error": str(e), "type": type(e).__name__}, 500)


    # ---------- routes (POST 统一入口：/api/auth/*, /api/att/*, /api/state/*, /api/attendance/correct)
    def do_POST(self):
        u = urlparse(self.path)
        p = u.path
        try:
            if p == "/api/auth/login":
                if not _auth_enabled():
                    return self.send_json({"ok": True, "user": ANON_ACTOR, "authEnabled": False},
                                          200)
                body, err = self._read_json_body(max_bytes=64 * 1024)
                if err:
                    return self.send_json({"ok": False, "error": err[0]}, err[1])
                users, tok, tok_user = _auth_users()
                if not users and not tok:
                    return self.send_json({"ok": False, "error": "服务端未配置 ADMIN_PWD 或 ADMIN_TOKEN"}, 503)
                given_tok = str(body.get("token") or "").strip()
                given_u = _att_str(body.get("username")) or tok_user
                given_p = str(body.get("password") or "")
                authed_user = None
                if given_tok and tok and hmac.compare_digest(given_tok.encode("utf-8"), tok.encode("utf-8")):
                    authed_user = tok_user
                elif given_u in users and given_p and hmac.compare_digest(given_p.encode("utf-8"), users[given_u].encode("utf-8")):
                    authed_user = given_u
                elif tok and given_p and hmac.compare_digest(given_p.encode("utf-8"), tok.encode("utf-8")) and given_u == tok_user:
                    # 方便未单独设 ADMIN_PWD 时直接用 ADMIN_TOKEN 密码框登录
                    authed_user = given_u
                if not authed_user:
                    return self.send_json({"ok": False, "error": "账号或口令错误"}, 401)
                cookie_val = _sign_session(authed_user)
                hdrs = [("Set-Cookie", "%s=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d" % (
                    _SESSION_COOKIE, cookie_val, _SESSION_TTL))]
                return self.send_json({"ok": True, "user": authed_user}, 200, extra_headers=hdrs)

            if p == "/api/auth/logout":
                hdrs = [("Set-Cookie", "%s=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0" % _SESSION_COOKIE)]
                return self.send_json({"ok": True}, 200, extra_headers=hdrs)

            actor = self._auth_actor()
            if not actor:
                return self.send_json({
                    "ok": False, "error": "未登录或凭据无效，请先登录管理员账号", "needAuth": True
                }, 401)

            if _att_api is not None and p.startswith("/api/att/"):
                _payload, err = self._read_json_body(max_bytes=ATT_MAX_BODY, allow_empty=(p == "/api/att/enrollment/autofill"))
                if err:
                    return self.send_json({"ok": False, "error": err[0]}, err[1])
                _payload["_authActor"] = actor
                _payload["by"] = actor
                _code, _obj = _att_api.handle_post(ROOT, p, _payload)
                return self.send_json(_obj, _code)

            if p.startswith("/api/state/"):
                _body, err = self._read_json_body(max_bytes=2 * 1024 * 1024)
                if err:
                    return self.send_json({"ok": False, "error": err[0]}, err[1])
                if att_state_api is None:
                    return self.send_json({"ok": False, "error": "状态模块未部署"}, 404)
                _body["_authActor"] = actor
                _body["by"] = actor
                _code, _payload = att_state_api.dispatch_post(ROOT, p, _body)
                return self.send_json(_payload, _code)

            # ===== attendance (新增模块，勿与上方逻辑混用) =====
            if p == "/api/attendance/correct":
                payload, err = self._read_json_body(max_bytes=ATT_MAX_BODY)
                if err:
                    raise AttError(err[0], err[1])
                payload["_authActor"] = actor
                payload["by"] = actor
                return self.send_json(attendance_correct(payload))
            return self.send_json({"error": "not found", "path": p}, 404)
        except AttError as e:
            return self.send_json({"error": e.msg}, e.code)
        except Exception as e:  # noqa: BLE001
            self.send_json({"error": str(e), "type": type(e).__name__}, 500)


class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    os.makedirs(CACHE, exist_ok=True)
    srv = Server((args.host, args.port), Handler)
    print(f"  基于ReID的多媒体教师身份识别系统 · 演示服务")
    print(f"  http://{args.host}:{args.port}")

    # 启动即预热今天 + 昨天，避免首屏等待接口
    def warm():
        for d in (dt.date.today().isoformat(), (dt.date.today() - dt.timedelta(days=1)).isoformat()):
            try:
                rows, src = load_day(d)
                print(f"  [warm] {d} 课表 {len(rows)} 条（{src}）")
            except Exception as e:  # noqa: BLE001
                print(f"  [warm] {d} 课表失败: {e}")
            try:
                cards, csrc = load_day_cards(d)
                print(f"  [warm] {d} 刷卡 {len(cards)} 条（{csrc}）")
            except Exception as e:  # noqa: BLE001
                print(f"  [warm] {d} 刷卡失败: {e}")
    threading.Thread(target=warm, daemon=True).start()

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n  已停止")


if __name__ == "__main__":
    main()
