#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""听课状态的数据层与 API —— 与 tools/att_api.py（出勤）平行的一套。

和出勤数据的关系
----------------
  出勤系统回答「来了多少人」，本模块回答「来的��什么状态」。
  两者共用同一批课次（session），通过 (date, room, classId) 关联。

为什么不并进 att_db.py
----------------------
  att_db.py 是线上正在跑的出勤库，改它的 DDL 有风险（迁移失败会直接影响
  出勤统计）。状态识别还在迭代期，单独一张表更安全：状态出问题不会
  影响出勤数据，出勤数据也不会因为状态表结构变化而要重跑迁移。

表设计
------
  state_session  一节课一条状态结论（与 session 表按 date+room+classId 关联）
  state_correction  人工修正记录（与 correction 表同风格）

口径
----
  · 状态结论永远是「行为观察」，不是「认知判断」
  · 抬头率高不等于专注（可能是伪专注），所以 headUpRate 和 engagementRate 分开给
  · 所有聚合都带 confidence，低置信度的课次在界面上会被标出来
"""
import datetime
import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import states  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB = os.path.join(ROOT, "data", "attendance", "attendance.db")
SEMESTER_ANCHOR = os.environ.get("SEMESTER_ANCHOR", "2026-09-07")
XNXQH = os.environ.get("XNXQH", "2026-2027-1")

DDL = """
CREATE TABLE IF NOT EXISTS state_session (
  id INTEGER PRIMARY KEY,
  date TEXT NOT NULL,
  room TEXT NOT NULL,
  class_id TEXT,
  xnxqh TEXT,
  week INTEGER,
  period INTEGER,
  course_id TEXT,
  course_name TEXT,
  teacher_id TEXT,
  teacher_name TEXT,
  college TEXT,
  expected INTEGER,
  head_up_rate REAL,
  head_down_rate REAL,
  sprawl_rate REAL,
  phone_rate REAL,
  engagement_rate REAL,
  engagement_score REAL,
  depth TEXT,
  state_mix TEXT,
  level_mix TEXT,
  patterns TEXT,
  confidence REAL,
  duration_sec REAL,
  frames INTEGER,
  snap TEXT,
  note TEXT,
  sampled_at TEXT NOT NULL,
  UNIQUE(date, room, class_id, period)
);

CREATE TABLE IF NOT EXISTS state_correction (
  id INTEGER PRIMARY KEY,
  state_id INTEGER,
  old TEXT,
  new TEXT,
  by TEXT,
  at TEXT,
  note TEXT
);

CREATE INDEX IF NOT EXISTS ix_state_week ON state_session(xnxqh, week);
CREATE INDEX IF NOT EXISTS ix_state_college ON state_session(college, week);
CREATE INDEX IF NOT EXISTS ix_state_date ON state_session(date);
CREATE INDEX IF NOT EXISTS ix_state_course ON state_session(course_id);
"""


# ---------------------------------------------------------------- 基础

def _db_path(root):
    return os.path.join(root, "data", "attendance", "attendance.db")


def connect(root, readonly=False):
    path = _db_path(root) if root else DEFAULT_DB
    if readonly:
        if not os.path.exists(path):
            return None
        uri = "file:%s?mode=ro" % path.replace("\\", "/")
        try:
            con = sqlite3.connect(uri, uri=True)
        except sqlite3.OperationalError:
            # 有些环境下 mode=ro 会因为 WAL 失败，退回普通连接
            con = sqlite3.connect(path)
    else:
        d = os.path.dirname(path)
        if d and not os.path.isdir(d):
            os.makedirs(d)
        con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


def _has_table(con, name):
    try:
        con.execute("SELECT 1 FROM %s LIMIT 1" % name).fetchone()
        return True
    except Exception:  # noqa: BLE001
        return False


def _open_for_read(root):
    """只读打开，并确认状态表已建好。

    表不存在时返回 None（而不是抛异常）—— 这样状态接口会返回
    「还没采集数据」的友好提示，而不是 500。
    """
    con = connect(root, readonly=True)
    if con is None:
        return None
    if not _has_table(con, "state_session"):
        con.close()
        return None
    return con


def init_db(con):
    con.executescript(DDL)
    con.commit()


def week_of(date_str, anchor=None):
    try:
        a = datetime.date(*[int(x) for x in (anchor or SEMESTER_ANCHOR).split("-")])
        d = datetime.date(*[int(x) for x in date_str.split("-")[:3]])
        return (d - a).days // 7 + 1
    except Exception:  # noqa: BLE001
        return None


def upsert_session(con, rec):
    """写入一节课的状态结论（幂等：同 (date, room, class_id, period) 覆盖）。

    字段名兼容：采集侧可能写 courseName，也可能写课表原始名 course/kcmc。
    这里统一兜住 —— 之前只认 courseName，导致导入后课程名全是 None。
    """
    mix = rec.get("stateMix") or {}
    lvl = rec.get("levelMix") or {}
    pats = rec.get("patterns") or []
    eng = rec.get("engagementScore") or {}

    def pick(*keys):
        for k in keys:
            v = rec.get(k)
            if v not in (None, ""):
                return v
        return None

    con.execute(
        "INSERT OR REPLACE INTO state_session"
        "(date,room,class_id,xnxqh,week,period,course_id,course_name,teacher_id,teacher_name,"
        " college,expected,head_up_rate,head_down_rate,sprawl_rate,phone_rate,"
        " engagement_rate,engagement_score,depth,state_mix,level_mix,patterns,"
        " confidence,duration_sec,frames,snap,note,sampled_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            rec.get("date"), rec.get("room"), pick("classId", "class_id"),
            rec.get("xnxqh") or XNXQH,
            rec.get("week") or week_of(rec.get("date") or ""),
            rec.get("period"),
            pick("courseId", "courseNo", "kch"),
            pick("courseName", "course", "kcmc"),
            pick("teacherId", "teacherNo", "jgh"),
            pick("teacherName", "teacher", "xm"),
            rec.get("college") or rec.get("yxmc"), rec.get("expected"),
            rec.get("headUpRate"), rec.get("headDownRate"),
            rec.get("sprawlRate"), rec.get("phoneRate"),
            rec.get("engagementRate"), eng.get("score"), rec.get("depth"),
            json.dumps(mix, ensure_ascii=False),
            json.dumps(lvl, ensure_ascii=False),
            json.dumps(pats, ensure_ascii=False),
            rec.get("confidence"), rec.get("durationSec"), rec.get("frames"),
            rec.get("snap"), rec.get("note"),
            rec.get("ts") or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        ),
    )
    con.commit()


# ---------------------------------------------------------------- 导入

def import_jsonl(con, path):
    """把 state_worker 写的 jsonl 导入数据库。返回导入条数。"""
    n = 0
    if not os.path.isfile(path):
        return 0
    with open(path, encoding="utf-8") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except Exception:  # noqa: BLE001
                continue
            if not rec.get("date") or not rec.get("room"):
                continue
            upsert_session(con, rec)
            n += 1
    return n


# ---------------------------------------------------------------- 查询

def _arg(q, key, default=None):
    v = q.get(key) if isinstance(q, dict) else None
    if isinstance(v, (list, tuple)):
        v = v[0] if v else None
    return default if v in (None, "") else v


def _scope(xnxqh):
    if xnxqh:
        return ("xnxqh=?", [xnxqh])
    return ("1=1", [])


def _week_range(q):
    wf = _arg(q, "weekFrom")
    wt = _arg(q, "weekTo")
    if wf is None and wt is None:
        return "1=1", []
    sql = "1=1"
    args = []
    if wf is not None:
        sql += " AND week>=?"
        args.append(int(wf))
    if wt is not None:
        sql += " AND week<=?"
        args.append(int(wt))
    return sql, args


def _row_out(r):
    """数据库行 -> 接口输出。state_mix 还原成 dict。"""
    def _j(v, d):
        if not v:
            return d
        try:
            return json.loads(v)
        except Exception:  # noqa: BLE001
            return d
    return {
        "id": r["id"],
        "date": r["date"],
        "room": r["room"],
        "classId": r["class_id"],
        "week": r["week"],
        "period": r["period"],
        "courseId": r["course_id"],
        "courseName": r["course_name"],
        "teacherId": r["teacher_id"],
        "teacherName": r["teacher_name"],
        "college": r["college"],
        "expected": r["expected"],
        "headUpRate": r["head_up_rate"],
        "headDownRate": r["head_down_rate"],
        "sprawlRate": r["sprawl_rate"],
        "phoneRate": r["phone_rate"],
        "engagementRate": r["engagement_rate"],
        "engagementScore": r["engagement_score"],
        "depth": r["depth"],
        "stateMix": _j(r["state_mix"], {}),
        "levelMix": _j(r["level_mix"], {}),
        "patterns": _j(r["patterns"], []),
        "confidence": r["confidence"],
        "durationSec": r["duration_sec"],
        "frames": r["frames"],
        "snap": r["snap"],
        "note": r["note"],
        "sampledAt": r["sampled_at"],
    }


def overview(root, q):
    """课堂级状态总览。"""
    con = _open_for_read(root)
    if con is None:
        return 200, {"ok": True, "empty": True, "sessions": [],
                     "colleges": [], "trend": [], "catalog": states.state_catalog()}
    try:
        where, args = _scope(_arg(q, "xnxqh"))
        wsql, wargs = _week_range(q)
        where2 = where + " AND " + wsql
        args2 = list(args) + list(wargs)

        rows = con.execute(
            "SELECT * FROM state_session WHERE " + where2 + " ORDER BY date DESC, id DESC",
            args2).fetchall()
        sessions = [_row_out(r) for r in rows]

        # 学院汇总：按状态取加权平均（用 engagement_rate 的均值）
        colleges = {}
        for s in sessions:
            name = s.get("college") or "未标注学院"
            e = colleges.setdefault(name, {"name": name, "sessions": 0, "engagementSum": 0.0,
                                           "engagementN": 0, "headUpSum": 0.0, "headUpN": 0,
                                           "headDownSum": 0.0, "headDownN": 0,
                                           "sprawlSum": 0.0, "sprawlN": 0,
                                           "courses": set(), "rooms": set()})
            e["sessions"] += 1
            if s.get("engagementRate") is not None:
                e["engagementSum"] += s["engagementRate"]
                e["engagementN"] += 1
            if s.get("headUpRate") is not None:
                e["headUpSum"] += s["headUpRate"]
                e["headUpN"] += 1
            if s.get("headDownRate") is not None:
                e["headDownSum"] += s["headDownRate"]
                e["headDownN"] += 1
            if s.get("sprawlRate") is not None:
                e["sprawlSum"] += s["sprawlRate"]
                e["sprawlN"] += 1
            if s.get("courseId"):
                e["courses"].add(s["courseId"])
            if s.get("room"):
                e["rooms"].add(s["room"])

        out = []
        for c in colleges.values():
            out.append({
                "name": c["name"],
                "sessions": c["sessions"],
                "courses": len(c["courses"]),
                "rooms": len(c["rooms"]),
                "engagementRate": round(c["engagementSum"] / c["engagementN"], 4) if c["engagementN"] else None,
                "headUpRate": round(c["headUpSum"] / c["headUpN"], 4) if c["headUpN"] else None,
                "headDownRate": round(c["headDownSum"] / c["headDownN"], 4) if c["headDownN"] else None,
                "sprawlRate": round(c["sprawlSum"] / c["sprawlN"], 4) if c["sprawlN"] else None,
            })
        out.sort(key=lambda x: (-(x["engagementRate"] or 0), x["name"]))

        # 按周趋势
        trend = con.execute(
            "SELECT week, COUNT(*) n, AVG(engagement_rate) e, AVG(head_up_rate) u, "
            "AVG(head_down_rate) d FROM state_session WHERE " + where2 +
            " GROUP BY week ORDER BY week", args2).fetchall()
        trend_rows = [{
            "week": t["week"], "sessions": t["n"],
            "engagementRate": round(t["e"], 4) if t["e"] is not None else None,
            "headUpRate": round(t["u"], 4) if t["u"] is not None else None,
            "headDownRate": round(t["d"], 4) if t["d"] is not None else None,
        } for t in trend]

        # 模式统计（记笔记尖峰/集体趴桌等各出现多少次）
        pat = {}
        for s in sessions:
            for p in s.get("patterns") or []:
                k = p.get("key") or p.get("label")
                pat[k] = pat.get(k, 0) + 1

        return 200, {
            "ok": True,
            "sessions": sessions,
            "summary": {
                "sessions": len(sessions),
                "colleges": len([c for c in out if c["name"] != "未标注学院"]),
                "courses": len({s["courseId"] for s in sessions if s.get("courseId")}),
                "rooms": len({s["room"] for s in sessions if s.get("room")}),
                "avgEngagement": round(
                    sum(s["engagementRate"] for s in sessions if s.get("engagementRate") is not None)
                    / max(1, len([s for s in sessions if s.get("engagementRate") is not None])), 4),
                "avgHeadUp": round(
                    sum(s["headUpRate"] for s in sessions if s.get("headUpRate") is not None)
                    / max(1, len([s for s in sessions if s.get("headUpRate") is not None])), 4),
                "avgHeadDown": round(
                    sum(s["headDownRate"] for s in sessions if s.get("headDownRate") is not None)
                    / max(1, len([s for s in sessions if s.get("headDownRate") is not None])), 4),
                "lowConfidence": len([s for s in sessions if (s.get("confidence") or 0) < 0.5]),
                "patterns": pat,
            },
            "colleges": out,
            "trend": trend_rows,
            "catalog": states.state_catalog(),
        }
    finally:
        con.close()


def session_detail(root, q):
    con = _open_for_read(root)
    if con is None:
        return 404, {"ok": False, "error": "数据库不存在"}
    try:
        sid = _arg(q, "id")
        if not sid:
            return 400, {"ok": False, "error": "缺少 id"}
        r = con.execute("SELECT * FROM state_session WHERE id=?", (int(sid),)).fetchone()
        if r is None:
            return 404, {"ok": False, "error": "课次不存在"}
        out = _row_out(r)
        # 状态目录与判定依据说明放在顶层：前端拿这个课次详情时
        # 一次就能拿到「这个结论是怎么来的」，不用再单独请求 catalog
        out["catalog"] = states.state_catalog()
        out["explanation"] = _explain(out)
        return 200, {"ok": True, "session": out,
                     "catalog": out["catalog"],
                     "explanation": out["explanation"]}
    finally:
        con.close()


def _explain(s):
    """把这个结论的依据讲清楚 —— 可解释性优先于好看。"""
    mix = s.get("stateMix") or {}
    lines = []
    for k, v in sorted(mix.items(), key=lambda kv: -kv[1]):
        if v <= 0.02:
            continue
        spec = states.STATE_SPECS.get(k)
        if not spec:
            continue
        lines.append({
            "state": spec["label"],
            "code": spec["code"],
            "share": v,
            "howToTell": spec["howToTell"],
            "pitfall": spec["pitfall"],
        })
    return {
        "states": lines,
        "patterns": s.get("patterns") or [],
        "caveats": [
            "低头既可能是记笔记也可能是趴桌，本结论依据时间序列形态区分，单帧无法判定",
            "抬头只代表朝向讲台，可能是「伪专注」，不等同于深度投入",
            "本系统只能观察行为，无法判断认知状态",
            "结论仅作教学参考，不作为考核或纪律处理依据",
        ],
        "note": s.get("note") or "",
    }


def college(root, q):
    """单个学院的课堂状态明细。"""
    con = _open_for_read(root)
    if con is None:
        return 200, {"ok": True, "sessions": [], "courses": []}
    try:
        name = _arg(q, "name")
        where, args = _scope(_arg(q, "xnxqh"))
        wsql, wargs = _week_range(q)
        args2 = list(args) + list(wargs)
        sql = "SELECT * FROM state_session WHERE " + where + " AND " + wsql
        if name:
            sql += " AND college=?"
            args2.append(name)
        rows = con.execute(sql + " ORDER BY date DESC, id DESC", args2).fetchall()
        sessions = [_row_out(r) for r in rows]

        courses = {}
        for s in sessions:
            cid = s.get("courseId") or "—"
            c = courses.setdefault(cid, {"courseId": cid, "courseName": s.get("courseName") or "—",
                                         "sessions": 0, "engagementSum": 0.0, "n": 0})
            c["sessions"] += 1
            if s.get("engagementRate") is not None:
                c["engagementSum"] += s["engagementRate"]
                c["n"] += 1
        clist = []
        for c in courses.values():
            clist.append({
                "courseId": c["courseId"], "courseName": c["courseName"],
                "sessions": c["sessions"],
                "engagementRate": round(c["engagementSum"] / c["n"], 4) if c["n"] else None,
            })
        clist.sort(key=lambda x: (-(x["engagementRate"] or 0), x["courseName"]))
        return 200, {"ok": True, "name": name, "sessions": sessions, "courses": clist}
    finally:
        con.close()


def today(root, q):
    """当天的状态概览（按教室排课次）。"""
    con = _open_for_read(root)
    if con is None:
        return 200, {"ok": True, "sessions": []}
    try:
        date = _arg(q, "date") or datetime.date.today().isoformat()
        rows = con.execute(
            "SELECT * FROM state_session WHERE date=? ORDER BY period, room", (date,)).fetchall()
        return 200, {"ok": True, "date": date, "sessions": [_row_out(r) for r in rows]}
    finally:
        con.close()


def catalog(root, q):
    """只返回状态定义（前端图例与说明页用）。"""
    return 200, {"ok": True, "catalog": states.state_catalog()}


def live(root, q):
    """实时页（#/live）用的单教室状态卡片。

    与 today/overview 的区别：这里只关心「这间教室此刻的这节课」，
    返回一条最新状态 + 精简的状态定义，前端一次拿全直接渲染。

    口径要点（前端文案要据此写）：
      · 状态是**行为观察**，不是认知判断
      · 抬头率不等于专注率，两者必须分开显示
      · 数据有滞后性：带 sampledAt 与 ageMin，前端要标出「几分钟前」
    """
    room = _arg(q, "room") or ""
    date = _arg(q, "date") or datetime.date.today().isoformat()
    con = _open_for_read(root)
    if con is None:
        return 200, {"ok": True, "empty": True, "room": room, "date": date,
                     "status": "no_data", "catalog": _mini_catalog()}
    try:
        if room:
            row = con.execute(
                "SELECT * FROM state_session WHERE date=? AND room=?"
                " ORDER BY sampled_at DESC LIMIT 1", (date, room)).fetchone()
        else:
            row = con.execute(
                "SELECT * FROM state_session WHERE date=?"
                " ORDER BY sampled_at DESC LIMIT 1", (date,)).fetchone()

        if row is None:
            return 200, {"ok": True, "empty": True, "room": room, "date": date,
                         "status": "no_data", "catalog": _mini_catalog()}

        s = _row_out(row)

        # 数据时效：状态是采样得到的，不是逐帧实时的
        age_min = None
        at = s.get("sampledAt") or ""
        if at:
            try:
                t = datetime.datetime.strptime(at[:19], "%Y-%m-%d %H:%M:%S")
                age_min = int((datetime.datetime.now() - t).total_seconds() // 60)
            except Exception:  # noqa: BLE001
                age_min = None

        return 200, {
            "ok": True, "empty": False,
            "room": room, "date": date,
            "status": "ok",
            "session": s,
            "ageMin": age_min,
            # 精简状态定义：只带前端渲染图例需要的字段
            "catalog": _mini_catalog(),
        }
    finally:
        con.close()


def _mini_catalog():
    """给实时卡片用的精简状态目录（体积小，够渲染图例）。"""
    out = []
    for k, v in states.STATE_SPECS.items():
        out.append({"key": k, "code": v["code"], "label": v["label"],
                    "level": v["level"], "levelLabel": v["levelLabel"],
                    "color": v["color"], "howToTell": v["howToTell"]})
    return {"states": out, "levels": {
        states.LEVEL_ENGAGED: {"label": "主动投入", "desc": "有明确学习行为"},
        states.LEVEL_PASSIVE: {"label": "被动投入", "desc": "在场但以接收信息为主"},
        states.LEVEL_OFF: {"label": "脱离任务", "desc": "与课堂任务无关"},
        states.LEVEL_ABSENT: {"label": "离席", "desc": "不在画面"},
    }}


# ---------------------------------------------------------------- 人工修正

def correct_state(root, body):
    """人工修正一节课的状态结论。

    识别结论一定会出错 —— 判错了就该能改，而且要留痕。
    修正记录进 state_correction 表，和出勤系统的 correction 表同风格。
    """
    sid = body.get("id") or body.get("sessionId")
    if not sid:
        return 400, {"ok": False, "error": "缺少 id"}
    by = (str(body.get("_authActor") or body.get("by") or "").strip()) or "未署名"
    note = (body.get("note") or "").strip()

    con = connect(root)
    if con is None:
        return 404, {"ok": False, "error": "数据库不存在"}
    try:
        init_db(con)
        r = con.execute("SELECT * FROM state_session WHERE id=?", (int(sid),)).fetchone()
        if r is None:
            return 404, {"ok": False, "error": "课次不存在"}
        old = {"engagementRate": r["engagement_rate"],
               "headUpRate": r["head_up_rate"],
               "headDownRate": r["head_down_rate"],
               "depth": r["depth"],
               "stateMix": r["state_mix"]}
        new = {}
        # 只允许改这几个字段：都是可解释的观测量，不允许改识别框本身
        for k, col in (("engagementRate", "engagement_rate"),
                       ("headUpRate", "head_up_rate"),
                       ("headDownRate", "head_down_rate"),
                       ("depth", "depth")):
            if k in body and body[k] is not None:
                new[col] = body[k]
        if "stateMix" in body and isinstance(body["stateMix"], dict):
            new["state_mix"] = json.dumps(body["stateMix"], ensure_ascii=False)
        if not new:
            return 400, {"ok": False, "error": "没有可修正的字段"}
        sets = ", ".join("%s=?" % k for k in new)
        con.execute("UPDATE state_session SET %s WHERE id=?" % sets,
                    list(new.values()) + [int(sid)])
        at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        con.execute(
            "INSERT INTO state_correction(state_id,old,new,by,at,note) VALUES(?,?,?,?,?,?)",
            (int(sid), json.dumps(old, ensure_ascii=False),
             json.dumps(body, ensure_ascii=False), by, at, note))
        con.commit()
        return 200, {"ok": True, "id": int(sid), "updated": list(new.keys()),
                     "by": by, "at": at}
    finally:
        con.close()


GET_ROUTES = {
    "/api/state/overview": overview,
    "/api/state/session": session_detail,
    "/api/state/college": college,
    "/api/state/today": today,
    "/api/state/catalog": catalog,
    "/api/state/live": live,
}

POST_ROUTES = {
    "/api/state/correct": correct_state,
}


def handle_get(root, path, query):
    fn = GET_ROUTES.get(path)
    if not fn:
        return 404, {"ok": False, "error": "unknown /api/state path: %s" % path}
    try:
        return fn(root, query)
    except Exception as e:  # noqa: BLE001
        return 500, {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def main():
    """命令行：把 jsonl 导入数据库 / 查看统计。"""
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=ROOT)
    ap.add_argument("--import-jsonl", default="", help="导入 state_worker 写的 jsonl")
    ap.add_argument("--import-dir", default="", help="导入目录下所有 states-*.jsonl")
    ap.add_argument("--stats", action="store_true")
    args = ap.parse_args()

    con = connect(args.root)
    init_db(con)
    if args.import_jsonl:
        n = import_jsonl(con, args.import_jsonl)
        print("导入 %d 条" % n)
    if args.import_dir:
        total = 0
        for fn in sorted(os.listdir(args.import_dir)):
            if fn.startswith("states-") and fn.endswith(".jsonl"):
                total += import_jsonl(con, os.path.join(args.import_dir, fn))
        print("导入 %d 条" % total)
    if args.stats:
        r = con.execute("SELECT COUNT(*) n, AVG(engagement_rate) e, AVG(head_up_rate) u "
                        "FROM state_session").fetchone()
        print("课次 %d，平均投入率 %s，平均抬头率 %s" %
              (r["n"], round(r["e"], 3) if r["e"] is not None else None,
               round(r["u"], 3) if r["u"] is not None else None))
    con.close()


if __name__ == "__main__":
    main()
