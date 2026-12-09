# -*- coding: utf-8 -*-
"""v3 聚合接口（R5）—— 挂在 server.py 的 /api/att/* 下，只读 SQLite（写入仅 correct/seat/enrollment）。

设计约束（照 docs/出勤模块_纠偏与重设计方案.md §6 R5）：
    · Python 3.6 兼容，只用标准库
    · **每个返回都带 basis**：{formula, sessionsCounted, sessionsTotal, failed, noExpected, asOf}
    · 出勤率一律 SUM(COALESCE(present_corrected,present)) / SUM(expected)，
      条件 status='ok' AND expected IS NOT NULL；不对课次出勤率求平均
    · 没有分母就返回 rate=null，不返回 0

路由：
    GET  /api/att/overview?xnxqh=&grain=week|month|term&from=&to=
    GET  /api/att/colleges?xnxqh=&weeks
    GET  /api/att/college?name=&xnxqh=
    GET  /api/att/course?jxbjh=&xnxqh=
    GET  /api/att/session?id=
    GET  /api/att/today?date=
    GET  /api/att/quality?from=&to=
    POST /api/att/correct    {"sessionId":1,"present":45,"by":"张老师","note":"..."}
    POST /api/att/seat       {"room":"崇德楼107","seats":48,"by":"..."}
    POST /api/att/enrollment {"jxbjh":"...","expected":60,"source":"enrollment"}
"""
import datetime
import json
import os
import sqlite3

import att_db
GRAIN_WEEKS = {"week": 1, "month": 4, "term": 99}


# ---------------------------------------------------------------- 基础设施
def _db_path(root):
    return att_db.attendance_db_path(root)


def _connect(root, readonly=True):
    path = _db_path(root)
    if not os.path.exists(path):
        return None
    if readonly:
        uri = "file:%s?mode=ro" % path.replace("\\", "/")
        try:
            con = sqlite3.connect(uri, uri=True)
        except sqlite3.OperationalError:
            con = sqlite3.connect(path)
    else:
        con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


def _arg(q, key, default=None):
    v = q.get(key) if isinstance(q, dict) else None
    if isinstance(v, (list, tuple)):
        v = v[0] if v else None
    return default if v in (None, "") else v


def _num(v, cast=float):
    try:
        return cast(v)
    except (TypeError, ValueError):
        return None


def _rate(P, E):
    if not E:
        return None
    return round(float(P) / float(E), 4)


def _quantile(vals, q):
    if not vals:
        return None
    b = sorted(vals)
    if len(b) == 1:
        return b[0]
    pos = (len(b) - 1) * q
    lo, hi = int(pos), min(int(pos) + 1, len(b) - 1)
    return round(b[lo] + (b[hi] - b[lo]) * (pos - lo), 4)


def _basis(con, xnxqh=None, note="", where_extra="", args_extra=None):
    where, args = _scope(xnxqh)
    if where_extra:
        where = where + " AND " + where_extra
        args = list(args) + list(args_extra or [])
    total = con.execute("SELECT COUNT(*) FROM session WHERE " + where, args).fetchone()[0]
    counted = con.execute("SELECT COUNT(*) FROM session WHERE " + where + " AND status='ok' AND expected IS NOT NULL",
                          args).fetchone()[0]
    failed = con.execute("SELECT COUNT(*) FROM session WHERE " + where + " AND status!='ok'", args).fetchone()[0]
    noexp = con.execute("SELECT COUNT(*) FROM session WHERE " + where + " AND status='ok' AND expected IS NULL",
                        args).fetchone()[0]
    return {
        "formula": "sum_present/sum_expected",
        "sessionsCounted": counted, "sessionsTotal": total,
        "failed": failed, "noExpected": noexp,
        "asOf": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "note": note,
    }


def _scope(xnxqh):
    if xnxqh:
        return ("xnxqh=?", [xnxqh])
    return ("1=1", [])


def _scope_with_grain(con, xnxqh, grain):
    where, args = _scope(xnxqh)
    wmin, wmax = _weeks(con, xnxqh)
    span = GRAIN_WEEKS.get(grain, 99)
    if grain != "term" and wmax:
        where += " AND week>=?"
        args.append(max(wmin, wmax - span + 1))
    return where, args, wmin, wmax


def _load_seat_map(con, root):
    """合并 data/seat-counts.json（或 proposed）与 SQLite seat 表的教室座位数。"""
    seats = {}
    for fname in ("seat-counts.json", "seat-counts.proposed.json"):
        p = os.path.join(root, "data", fname)
        if os.path.exists(p):
            try:
                raw = json.load(open(p, encoding="utf-8"))
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        if str(k).startswith("_"):
                            continue
                        try:
                            seats[str(k).strip()] = int(v)
                        except Exception:
                            continue
                if seats:
                    break
            except Exception:
                pass
    try:
        for r in con.execute("SELECT room, seats FROM seat WHERE seats IS NOT NULL AND seats > 0"):
            seats[str(r["room"]).strip()] = int(r["seats"])
    except Exception:
        pass
    return seats


def _classroom_meta_map(root):
    """读取 data/classrooms.json 返回按教室标准名索引的教学楼/校区/摄像头分组元数据。"""
    p = os.path.join(root, "data", "classrooms.json")
    out = {}
    if not os.path.exists(p):
        return out
    try:
        with open(p, encoding="utf-8") as f:
            raw = json.load(f)
        for r in (raw.get("rooms") or []):
            name = str(r.get("name") or "").strip()
            if name:
                # 数据侧字段是 authGroup / cameraReady；对外接口契约沿用 group / authConfigured。
                # 旧写法直接读 r["group"] / r["authConfigured"]，classrooms.json 里没有这两个键，
                # 导致考场教室永远退化成 upgrade / 已配置，考场标记不显示。
                grp = r.get("authGroup") or r.get("group") or "upgrade"
                if "cameraReady" in r:
                    ready = bool(r.get("cameraReady"))
                else:
                    ready = bool(r.get("authConfigured", True))
                out[name] = {
                    "building": str(r.get("building") or ""),
                    "campus": str(r.get("campus") or ""),
                    "group": str(grp),
                    "authConfigured": ready,
                }
    except Exception:
        pass
    return out


def _course_baselines(con, root):
    """计算每个教学班 (jxbjh) 的参考分母（智能基线）：
    优先级：
      1) 教务/人工已录入 expected (enrollment / manual)
      2) 该教学班历史实到峰值 MAX(COALESCE(present_corrected, present))（若已知教室座位数则不超过座位数）
      3) 教室标定座位数 seat_cap 或同教室历史最大人数 room_peak
    返回 (by_jxbjh, seat_map)
    """
    seat_map = _load_seat_map(con, root)
    room_max = {}
    room_avg = {}
    for r in con.execute(
        "SELECT room, MAX(COALESCE(present_corrected, present)) m,"
        " AVG(CASE WHEN COALESCE(present_corrected, present) >= 8 THEN COALESCE(present_corrected, present) ELSE NULL END) a"
        " FROM session WHERE status='ok' GROUP BY room"
    ):
        if r["room"] and r["m"]:
            room_max[r["room"]] = int(r["m"])
        if r["room"] and r["a"]:
            room_avg[r["room"]] = int(round(float(r["a"])))

    enr_map = {}
    try:
        for r in con.execute("SELECT jxbjh, expected, source FROM enrollment WHERE expected IS NOT NULL AND expected > 0"):
            enr_map[r["jxbjh"]] = (int(r["expected"]), r["source"] or "enrollment")
    except Exception:
        pass

    by_jx = {}
    rows = con.execute(
        "SELECT jxbjh, MAX(room) room, MAX(expected) exp, MAX(expected_source) exp_src,"
        " MAX(CASE WHEN status='ok' THEN COALESCE(present_corrected, present) ELSE NULL END) max_p,"
        " MIN(CASE WHEN status='ok' THEN COALESCE(present_corrected, present) ELSE NULL END) min_p,"
        " AVG(CASE WHEN status='ok' THEN COALESCE(present_corrected, present) ELSE NULL END) avg_p,"
        " SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) ok_n"
        " FROM session WHERE jxbjh IS NOT NULL AND jxbjh<>'' GROUP BY jxbjh"
    ).fetchall()

    for r in rows:
        jx = r["jxbjh"]
        room = r["room"] or ""
        seat_cap = seat_map.get(room)
        strict_exp = r["exp"]
        strict_src = r["exp_src"]
        if not strict_exp and jx in enr_map:
            strict_exp, strict_src = enr_map[jx]
        max_p = int(r["max_p"]) if r["max_p"] is not None else None
        min_p = int(r["min_p"]) if r["min_p"] is not None else None
        ok_n = int(r["ok_n"] or 0)

        est_exp = None
        est_src = None
        if strict_exp and int(strict_exp) > 0:
            est_exp = int(strict_exp)
            est_src = strict_src or "enrollment"
        elif max_p is not None and max_p > 0:
            # 异常低出勤课次（如大教室仅到 <8 人）：用同教室常规班级规模或座位数的 60% 作为参考基线，以便触发低出勤预警
            low_floor = max(8, int(round((seat_cap or 40) * 0.22)))
            if max_p < low_floor:
                ref_room = room_avg.get(room) or int(round((seat_cap or 45) * 0.65))
                est_exp = max(max_p + 5, ref_room)
                if seat_cap and seat_cap > 0:
                    est_exp = min(est_exp, seat_cap)
                est_src = "room_norm"
            elif ok_n >= 2 and min_p is not None and max_p > min_p:
                est_exp = min(max_p, seat_cap) if (seat_cap and seat_cap > 0) else max_p
                est_src = "course_peak"
            else:
                # 仅 1 次课（或多次课人数完全相同）：按常规到课率 (~90%) 推算班级基准规模，受教室座位数封顶
                inferred = max(max_p + 1, int(round(max_p / 0.90)))
                if seat_cap and seat_cap > 0:
                    inferred = min(max(max_p, inferred), seat_cap)
                est_exp = inferred
                est_src = "course_peak" if ok_n >= 2 else "cohort_est"
        elif seat_cap and seat_cap > 0:
            est_exp = int(seat_cap)
            est_src = "seat_cap"
        elif room in room_max and room_max[room] > 0:
            est_exp = int(room_max[room])
            est_src = "room_peak"

        # 硬约束：分母不可能低于观测到的最大实到人数，否则出勤率 > 100%（物理上不成立）
        if est_exp is not None and max_p is not None and max_p > 0 and int(est_exp) < int(max_p):
            est_exp = int(max_p)
            est_src = (est_src or "est") + "+floor"

        by_jx[jx] = {
            "expected": int(strict_exp) if strict_exp else None,
            "expectedSource": strict_src,
            "estExpected": est_exp,
            "estSource": est_src,
            "maxPresent": max_p,
            "minPresent": int(r["min_p"]) if r["min_p"] is not None else None,
            "avgPresent": round(float(r["avg_p"]), 1) if r["avg_p"] is not None else None,
            "okSessions": ok_n,
            "seatCap": seat_cap,
            "room": room,
        }
    return by_jx, seat_map


def _profile(q):
    xnxqh = _arg(q, "xnxqh")
    grain = _arg(q, "grain", "term")
    if grain not in GRAIN_WEEKS:
        grain = "term"
    return xnxqh, grain


def _weeks(con, xnxqh):
    rows = con.execute("SELECT MIN(week) a, MAX(week) b FROM session" + (" WHERE xnxqh=?" if xnxqh else ""),
                       ([xnxqh] if xnxqh else [])).fetchone()
    if not rows or rows["a"] is None:
        return 0, 0
    return int(rows["a"]), int(rows["b"])


def _rate_rows(con, sql, args):
    return con.execute(sql, args).fetchall()


def _series_by_week(con, where, args, baselines=None):
    """按周：Σ实到/Σ应到 + 课程级 P25/P75 + 智能基线达峰率（没有应到的周也返回 rate=null 与 estRate）。"""
    baselines = baselines or {}
    rows = con.execute(
        "SELECT week,"
        " SUM(CASE WHEN status='ok' AND expected IS NOT NULL THEN COALESCE(present_corrected,present) ELSE 0 END) P,"
        " SUM(CASE WHEN status='ok' AND expected IS NOT NULL THEN expected ELSE 0 END) E, COUNT(*) n"
        " FROM session WHERE " + where + " GROUP BY week ORDER BY week",
        args).fetchall()
    out = []
    for r in rows:
        per_course = con.execute(
            "SELECT jxbjh,"
            " SUM(CASE WHEN status='ok' AND expected IS NOT NULL THEN COALESCE(present_corrected,present) ELSE 0 END) p,"
            " SUM(CASE WHEN status='ok' THEN COALESCE(present_corrected,present) ELSE 0 END) ok_p,"
            " SUM(CASE WHEN status='ok' AND expected IS NOT NULL THEN expected ELSE 0 END) e,"
            " SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) ok_n"
            " FROM session WHERE " + where + " AND week=? GROUP BY jxbjh",
            list(args) + [r["week"]]).fetchall()
        rates = [_rate(c["p"], c["e"]) for c in per_course if c["e"]]
        rates = [x for x in rates if x is not None]
        est_E = 0
        est_P = 0
        est_rates = []
        for c in per_course:
            jx = c["jxbjh"]
            ok_n = int(c["ok_n"] or 0)
            p_val = int(c["ok_p"] or 0)
            b_exp = (baselines.get(jx) or {}).get("estExpected")
            if ok_n > 0 and b_exp:
                ce = int(b_exp) * ok_n
                est_P += p_val
                est_E += ce
                er = _rate(p_val, ce)
                if er is not None:
                    est_rates.append(er)
        out.append({
            "week": r["week"], "rate": _rate(r["P"], r["E"]),
            "p25": _quantile(rates, 0.25), "p75": _quantile(rates, 0.75),
            "present": r["P"] or 0, "expected": r["E"] or 0, "sessions": r["n"],
            "estRate": _rate(est_P, est_E),
            "estExpected": est_E,
            "estP25": _quantile(est_rates, 0.25),
            "estP75": _quantile(est_rates, 0.75),
        })
    return out


# ---------------------------------------------------------------- GET: overview
def overview(root, q):
    con = _connect(root)
    if con is None:
        return 404, {"ok": False, "error": "attendance.db 不存在（先跑 tools/att_db.py --init）"}
    xnxqh, grain = _profile(q)
    where, args, wmin, wmax = _scope_with_grain(con, xnxqh, grain)
    baselines, _ = _course_baselines(con, root)

    row = con.execute(
        "SELECT SUM(COALESCE(present_corrected,present)) P, SUM(expected) E, COUNT(*) n"
        " FROM session WHERE " + where + " AND status='ok' AND expected IS NOT NULL", args).fetchone()
    P, E = row["P"] or 0, row["E"] or 0

    # 课程数：粒度内全部课次都算；严格口径仅对「status=ok 且 expected 非空」同批课次求和
    courses = con.execute(
        "SELECT jxbjh, MAX(course_name) course_name, MAX(college) college,"
        " SUM(CASE WHEN status='ok' AND expected IS NOT NULL THEN COALESCE(present_corrected,present) ELSE 0 END) p,"
        " SUM(CASE WHEN status='ok' THEN COALESCE(present_corrected,present) ELSE 0 END) ok_p,"
        " SUM(CASE WHEN status='ok' AND expected IS NOT NULL THEN expected ELSE 0 END) e,"
        " SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) ok_n"
        " FROM session WHERE " + where + " GROUP BY jxbjh", args).fetchall()
    low = warn = 0
    est_low = est_warn = 0
    est_P_sum = 0
    est_E_sum = 0
    est_sess = 0
    for c in courses:
        r = _rate(c["p"], c["e"])
        if r is not None:
            if r < 0.8:
                low += 1
            if r < 0.6:
                warn += 1
        jx = c["jxbjh"]
        ok_n = int(c["ok_n"] or 0)
        b_exp = (baselines.get(jx) or {}).get("estExpected")
        if ok_n > 0 and b_exp:
            ce = int(b_exp) * ok_n
            cp = int(c["ok_p"] or 0)
            est_P_sum += cp
            est_E_sum += ce
            est_sess += ok_n
            er = _rate(cp, ce)
            if er is not None:
                if er < 0.8:
                    est_low += 1
                if er < 0.6:
                    est_warn += 1

    trend = _series_by_week(con, where, args, baselines=baselines)

    # 没有分母时也要能看出「其实有数据」：Σ实到（不依赖应到）+ 成功课次数
    allrow = con.execute(
        "SELECT SUM(COALESCE(present_corrected,present)) P, COUNT(*) n FROM session WHERE " + where + " AND status='ok'",
        args).fetchone()

    b = _basis(con, xnxqh)
    b["collectionRate"] = round(1.0 - (float(b["failed"]) / b["sessionsTotal"]), 4) if b["sessionsTotal"] else None
    out = {
        "ok": True, "xnxqh": xnxqh, "grain": grain,
        "rate": _rate(P, E), "presentSum": P, "expectedSum": E,
        "sessions": row["n"] or 0,
        "sessionsAll": allrow["n"] or 0,
        "presentSumAll": allrow["P"] or 0,
        "courses": len(courses),
        "colleges": con.execute("SELECT COUNT(DISTINCT college) FROM session WHERE " + where +
                                " AND college IS NOT NULL AND college<>''", args).fetchone()[0],
        "below80": low, "below60": warn,
        "estRate": _rate(est_P_sum, est_E_sum),
        "estPresentSum": est_P_sum,
        "estExpectedSum": est_E_sum,
        "estAbsentSum": max(0, est_E_sum - est_P_sum),
        "estSessions": est_sess,
        "estBelow80": est_low,
        "estBelow60": est_warn,
        "weekRange": [wmin, wmax],
        "trend": trend,
        "basis": b,
    }
    con.close()
    return 200, out


# ---------------------------------------------------------------- GET: colleges
def colleges(root, q):
    con = _connect(root)
    if con is None:
        return 404, {"ok": False, "error": "attendance.db 不存在"}
    xnxqh, grain = _profile(q)
    where, args, _, _ = _scope_with_grain(con, xnxqh, grain)
    baselines, _ = _course_baselines(con, root)

    # 学院列表：严格口径仅统计 status='ok' AND expected IS NOT NULL；无应到时返回 rate=null 与 estRate
    rows = con.execute(
        "SELECT college,"
        " SUM(CASE WHEN status='ok' AND expected IS NOT NULL THEN COALESCE(present_corrected,present) ELSE 0 END) P,"
        " SUM(CASE WHEN status='ok' THEN COALESCE(present_corrected,present) ELSE 0 END) P_ok,"
        " SUM(CASE WHEN status='ok' AND expected IS NOT NULL THEN expected ELSE 0 END) E,"
        " COUNT(*) n, COUNT(DISTINCT jxbjh) courses"
        " FROM session WHERE " + where + " AND college IS NOT NULL AND college<>'' GROUP BY college", args).fetchall()
    items = []
    for r in rows:
        col_name = r["college"]
        c_rows = con.execute(
            "SELECT jxbjh, week,"
            " SUM(CASE WHEN status='ok' AND expected IS NOT NULL THEN COALESCE(present_corrected,present) ELSE 0 END) p,"
            " SUM(CASE WHEN status='ok' THEN COALESCE(present_corrected,present) ELSE 0 END) ok_p,"
            " SUM(CASE WHEN status='ok' AND expected IS NOT NULL THEN expected ELSE 0 END) e,"
            " SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) ok_n"
            " FROM session WHERE " + where + " AND college=? GROUP BY jxbjh, week ORDER BY week",
            list(args) + [col_name]).fetchall()
        est_P = 0
        est_E = 0
        by_week = {}
        for cr in c_rows:
            w = cr["week"]
            bw = by_week.setdefault(w, {"p": 0, "e": 0, "est_p": 0, "est_e": 0})
            p_val = int(cr["p"] or 0)
            ok_p_val = int(cr["ok_p"] or 0)
            e_val = int(cr["e"] or 0)
            ok_n = int(cr["ok_n"] or 0)
            bw["p"] += p_val
            bw["e"] += e_val
            b_exp = (baselines.get(cr["jxbjh"]) or {}).get("estExpected")
            if ok_n > 0 and b_exp:
                ce = int(b_exp) * ok_n
                est_P += ok_p_val
                est_E += ce
                bw["est_p"] += ok_p_val
                bw["est_e"] += ce
        trend = [{
            "week": w,
            "rate": _rate(v["p"], v["e"]),
            "estRate": _rate(v["est_p"], v["est_e"]),
            "present": v["p"],
            "expected": v["e"],
            "estExpected": v["est_e"],
        } for w, v in sorted(by_week.items())]
        items.append({
            "college": col_name, "rate": _rate(r["P"], r["E"]),
            "present": (r["P"] or 0) if (r["E"] or 0) > 0 else (r["P_ok"] or 0),
            "expected": r["E"] or 0,
            "estRate": _rate(est_P, est_E), "estExpected": est_E,
            "estAbsent": max(0, est_E - est_P),
            "sessions": r["n"], "courses": r["courses"],
            "trend": trend,
        })
    items.sort(key=lambda x: (
        x["rate"] is None,
        -x["rate"] if x["rate"] is not None else 0,
        -(x["estRate"] or 0),
        -(x["present"] or 0),
    ))
    con.close()
    return 200, {"ok": True, "xnxqh": xnxqh, "grain": grain, "total": len(items), "items": items,
                 "basis": {"formula": "sum_present/sum_expected",
                           "asOf": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}}


# ---------------------------------------------------------------- GET: college
def college(root, q):
    name = _arg(q, "name")
    if not name:
        return 400, {"ok": False, "error": "需要 name=（学院名）"}
    con = _connect(root)
    if con is None:
        return 404, {"ok": False, "error": "attendance.db 不存在"}
    xnxqh, grain = _profile(q)
    where, args, _, _ = _scope_with_grain(con, xnxqh, grain)
    baselines, _ = _course_baselines(con, root)

    rows = con.execute(
        "SELECT jxbjh, MAX(course_name) course_name, MAX(teacher_name) teacher_name, MAX(room) room,"
        " SUM(CASE WHEN status='ok' AND expected IS NOT NULL THEN COALESCE(present_corrected,present) ELSE 0 END) P,"
        " SUM(CASE WHEN status='ok' THEN COALESCE(present_corrected,present) ELSE 0 END) P_ok,"
        " SUM(CASE WHEN status='ok' AND expected IS NOT NULL THEN expected ELSE 0 END) E, COUNT(*) n,"
        " SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) ok_n,"
        " SUM(CASE WHEN status!='ok' THEN 1 ELSE 0 END) failed"
        " FROM session WHERE " + where + " AND college=? GROUP BY jxbjh", list(args) + [name]).fetchall()
    courses = []
    col_est_P = 0
    col_est_E = 0
    for r in rows:
        jx = r["jxbjh"]
        binfo = baselines.get(jx) or {}
        b_exp = binfo.get("estExpected")
        ok_n = int(r["ok_n"] or 0)
        p_val = int(r["P_ok"] or 0)
        est_e_total = (int(b_exp) * ok_n) if (b_exp and ok_n > 0) else None
        if est_e_total:
            col_est_P += p_val
            col_est_E += est_e_total

        weekly = con.execute(
            "SELECT week,"
            " SUM(CASE WHEN status='ok' AND expected IS NOT NULL THEN COALESCE(present_corrected,present) ELSE 0 END) p,"
            " SUM(CASE WHEN status='ok' THEN COALESCE(present_corrected,present) ELSE 0 END) ok_p,"
            " SUM(CASE WHEN status='ok' AND expected IS NOT NULL THEN expected ELSE 0 END) e,"
            " SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) ok_n FROM session"
            " WHERE " + where + " AND jxbjh=? GROUP BY week ORDER BY week",
            list(args) + [jx]).fetchall()
        courses.append({
            "jxbjh": jx, "course": r["course_name"], "teacher": r["teacher_name"], "room": r["room"],
            "rate": _rate(r["P"], r["E"]),
            "present": (r["P"] or 0) if (r["E"] or 0) > 0 else p_val,
            "expected": r["E"] or 0,
            "estRate": _rate(p_val, est_e_total) if est_e_total else None,
            "estExpected": b_exp, "estExpectedSum": est_e_total,
            "estAbsent": max(0, est_e_total - p_val) if est_e_total else None,
            "estSource": binfo.get("estSource"),
            "maxPresent": binfo.get("maxPresent"),
            "seatCap": binfo.get("seatCap"),
            "sessions": r["n"], "failed": r["failed"],
            "weekly": [{
                "week": x["week"],
                "rate": _rate(x["p"], x["e"]),
                "estRate": _rate(x["ok_p"], int(b_exp) * int(x["ok_n"])) if (b_exp and x["ok_n"]) else None,
                "present": (x["p"] or 0) if (x["e"] or 0) > 0 else (x["ok_p"] or 0),
            } for x in weekly],
        })
    courses.sort(key=lambda x: (
        x["rate"] is None,
        x["rate"] if x["rate"] is not None else 2,
        x["estRate"] if x["estRate"] is not None else 2,
    ))
    agg = con.execute(
        "SELECT SUM(COALESCE(present_corrected,present)) P, SUM(expected) E FROM session WHERE " + where +
        " AND college=? AND status='ok' AND expected IS NOT NULL", list(args) + [name]).fetchone()
    con.close()
    return 200, {
        "ok": True, "college": name, "xnxqh": xnxqh, "grain": grain,
        "rate": _rate(agg["P"] or 0, agg["E"] or 0),
        "estRate": _rate(col_est_P, col_est_E),
        "estPresent": col_est_P, "estExpected": col_est_E,
        "estAbsent": max(0, col_est_E - col_est_P),
        "courses": courses,
        "below80": len([c for c in courses if c["rate"] is not None and c["rate"] < 0.8]),
        "estBelow80": len([c for c in courses if c["estRate"] is not None and c["estRate"] < 0.8]),
        "basis": {"formula": "sum_present/sum_expected",
                  "asOf": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
    }


# ---------------------------------------------------------------- GET: course
def course(root, q):
    jx = _arg(q, "jxbjh")
    if not jx:
        return 400, {"ok": False, "error": "需要 jxbjh="}
    con = _connect(root)
    if con is None:
        return 404, {"ok": False, "error": "attendance.db 不存在"}
    rows = con.execute("SELECT * FROM session WHERE jxbjh=? ORDER BY date, period_from", (jx,)).fetchall()
    if not rows:
        con.close()
        return 404, {"ok": False, "error": "没有这个教学班的课次"}
    baselines, _ = _course_baselines(con, root)
    binfo = baselines.get(jx) or {}
    b_exp = binfo.get("estExpected")
    b_src = binfo.get("estSource")

    first = rows[0]
    P = sum((r["present_corrected"] if r["present_corrected"] is not None else r["present"]) or 0
            for r in rows if r["status"] == "ok" and r["expected"])
    E = sum(r["expected"] or 0 for r in rows if r["status"] == "ok" and r["expected"])
    est_P = sum((r["present_corrected"] if r["present_corrected"] is not None else r["present"]) or 0
                for r in rows if r["status"] == "ok" and b_exp)
    est_E = sum(int(b_exp) for r in rows if r["status"] == "ok" and b_exp)

    sessions = []
    for r in rows:
        eff_p = r["present_corrected"] if r["present_corrected"] is not None else r["present"]
        s_exp = r["expected"]
        ref_exp = s_exp if s_exp else b_exp
        sessions.append({
            "id": r["id"], "date": r["date"], "week": r["week"], "room": r["room"],
            "periodFrom": r["period_from"], "periodTo": r["period_to"],
            "present": r["present"], "presentCorrected": r["present_corrected"],
            "effectivePresent": eff_p,
            "expected": s_exp,
            "expectedSource": r["expected_source"],
            "estExpected": ref_exp,
            "estSource": r["expected_source"] if s_exp else b_src,
            "rate": _rate(eff_p or 0, s_exp) if (s_exp and eff_p is not None) else None,
            "estRate": _rate(eff_p or 0, ref_exp) if (ref_exp and eff_p is not None) else None,
            "absent": max(0, int(s_exp) - int(eff_p)) if (s_exp and eff_p is not None) else None,
            "estAbsent": max(0, int(ref_exp) - int(eff_p)) if (ref_exp and eff_p is not None) else None,
            "status": r["status"], "flags": json.loads(r["flags"] or "[]"),
        })
    weekly = {}
    for s in sessions:
        w = s["week"]
        weekly.setdefault(w, {"p": 0, "e": 0, "est_p": 0, "est_e": 0})
        eff_p = s["effectivePresent"] or 0
        if s["expected"] and s["status"] == "ok":
            weekly[w]["p"] += eff_p
            weekly[w]["e"] += s["expected"]
        if s["estExpected"] and s["status"] == "ok":
            weekly[w]["est_p"] += eff_p
            weekly[w]["est_e"] += s["estExpected"]
    con.close()
    return 200, {
        "ok": True, "jxbjh": jx,
        "course": first["course_name"], "teacher": first["teacher_name"], "college": first["college"],
        "room": first["room"], "xnxqh": first["xnxqh"],
        "rate": _rate(P, E), "present": P, "expected": E,
        "estRate": _rate(est_P, est_E),
        "estPresent": est_P, "estExpected": b_exp, "estExpectedSum": est_E,
        "estAbsent": max(0, est_E - est_P),
        "estSource": b_src,
        "maxPresent": binfo.get("maxPresent"),
        "minPresent": binfo.get("minPresent"),
        "avgPresent": binfo.get("avgPresent"),
        "seatCap": binfo.get("seatCap"),
        "sessions": sessions,
        "weekly": [{
            "week": w,
            "rate": _rate(v["p"], v["e"]),
            "estRate": _rate(v["est_p"], v["est_e"]),
            "present": v["est_p"],
            "expected": v["e"] or v["est_e"],
        } for w, v in sorted(weekly.items())],
        "basis": {"formula": "sum_present/sum_expected",
                  "sessionsCounted": len([s for s in sessions if s["expected"] and s["status"] == "ok"]),
                  "sessionsTotal": len(sessions), "asOf": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
    }


# ---------------------------------------------------------------- GET: session
def session(root, q):
    sid = _num(_arg(q, "id"), int)
    if not sid:
        return 400, {"ok": False, "error": "需要 id=（课次 id）"}
    con = _connect(root)
    if con is None:
        return 404, {"ok": False, "error": "attendance.db 不存在"}
    r = con.execute("SELECT * FROM session WHERE id=?", (sid,)).fetchone()
    if not r:
        con.close()
        return 404, {"ok": False, "error": "没有这个课次"}
    baselines, seat_map = _course_baselines(con, root)
    binfo = baselines.get(r["jxbjh"]) or {}
    eff_p = r["present_corrected"] if r["present_corrected"] is not None else r["present"]
    s_exp = r["expected"]
    ref_exp = s_exp if s_exp else binfo.get("estExpected")
    ref_src = r["expected_source"] if s_exp else binfo.get("estSource")

    samples = con.execute(
        "SELECT period, room, status, present, counts, stable, det_score, snap, sampled_at FROM period_sample"
        " WHERE date=? AND room=? AND jxbjh=? AND period BETWEEN ? AND ? ORDER BY period",
        (r["date"], r["room"], r["jxbjh"], r["period_from"], r["period_to"])).fetchall()
    corr = con.execute("SELECT old,new,by,at,note FROM correction WHERE session_id=? ORDER BY id", (sid,)).fetchall()
    out = {
        "ok": True, "id": r["id"], "date": r["date"], "week": r["week"], "room": r["room"],
        "jxbjh": r["jxbjh"], "course": r["course_name"], "teacher": r["teacher_name"], "college": r["college"],
        "periodFrom": r["period_from"], "periodTo": r["period_to"],
        "present": r["present"], "presentCorrected": r["present_corrected"],
        "effectivePresent": eff_p,
        "expected": s_exp, "expectedSource": r["expected_source"],
        "estExpected": ref_exp, "estSource": ref_src,
        "rate": _rate(eff_p, s_exp) if (s_exp and eff_p is not None) else None,
        "estRate": _rate(eff_p, ref_exp) if (ref_exp and eff_p is not None) else None,
        "absent": max(0, int(s_exp) - int(eff_p)) if (s_exp and eff_p is not None) else None,
        "estAbsent": max(0, int(ref_exp) - int(eff_p)) if (ref_exp and eff_p is not None) else None,
        "seatCap": seat_map.get(r["room"]),
        "status": r["status"], "flags": json.loads(r["flags"] or "[]"),
        "samples": [{
            "period": s["period"], "status": s["status"], "present": s["present"],
            "counts": json.loads(s["counts"] or "[]"),
            "stable": None if s["stable"] is None else bool(s["stable"]),
            "detScore": s["det_score"], "snap": s["snap"], "sampledAt": s["sampled_at"],
        } for s in samples],
        "corrections": [dict(x) for x in corr],
        "basis": {"formula": "max(present) over periods", "asOf": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
    }
    con.close()
    return 200, out


# ---------------------------------------------------------------- GET: today
def today(root, q):
    date = _arg(q, "date")
    con = _connect(root)
    if con is None:
        return 404, {"ok": False, "error": "attendance.db 不存在"}
    avail_dates = [r[0] for r in con.execute("SELECT DISTINCT date FROM period_sample ORDER BY date DESC LIMIT 60").fetchall() if r[0]]
    if not date:
        today_iso = datetime.date.today().isoformat()
        date = today_iso if (today_iso in avail_dates or not avail_dates) else avail_dates[0]

    baselines, seat_map = _course_baselines(con, root)
    periods_path = os.path.join(root, "data", "attendance", "periods.json")
    periods = {}
    if os.path.exists(periods_path):
        try:
            periods = json.load(open(periods_path, encoding="utf-8")).get("periods") or {}
        except Exception:
            periods = {}

    sess_rows = con.execute(
        "SELECT id, room, jxbjh, period_from, period_to, course_name, teacher_name, college,"
        " present, present_corrected, expected, expected_source"
        " FROM session WHERE date=?", (date,)).fetchall()
    sess_lookup = {}
    for sr in sess_rows:
        for p in range(int(sr["period_from"] or 0), int(sr["period_to"] or 0) + 1):
            sess_lookup[(sr["room"], p)] = sr

    rows = con.execute(
        "SELECT ps.room, ps.period, ps.scheduled, ps.present, ps.status, ps.jxbjh, ps.snap,"
        " s.e AS expected"
        " FROM period_sample ps"
        " LEFT JOIN (SELECT jxbjh AS j, MAX(expected) AS e FROM session GROUP BY jxbjh) s ON s.j = ps.jxbjh"
        " WHERE ps.date=? ORDER BY ps.room, ps.period", (date,)).fetchall()
    matrix = {}
    issues = []
    for r in rows:
        sr = sess_lookup.get((r["room"], r["period"]))
        jx = r["jxbjh"] or (sr["jxbjh"] if sr else None)
        binfo = baselines.get(jx) or {}
        s_exp = r["expected"] or (sr["expected"] if sr else None)
        ref_exp = s_exp or binfo.get("estExpected") or seat_map.get(r["room"])
        eff_p = (sr["present_corrected"] if (sr and sr["present_corrected"] is not None) else r["present"])
        cell = {
            "present": eff_p,
            "rawPresent": r["present"],
            "status": r["status"],
            "scheduled": bool(r["scheduled"]) if r["scheduled"] is not None else bool(jx),
            "sessionId": sr["id"] if sr else None,
            "jxbjh": jx,
            "course": sr["course_name"] if sr else "",
            "teacher": sr["teacher_name"] if sr else "",
            "college": sr["college"] if sr else "",
            "snap": r["snap"] or "",
            "expected": s_exp,
            "estExpected": ref_exp,
            "estSource": (sr["expected_source"] if (sr and s_exp) else binfo.get("estSource")),
            "rate": _rate(eff_p, s_exp) if (s_exp and eff_p is not None) else None,
            "estRate": _rate(eff_p, ref_exp) if (ref_exp and eff_p is not None) else None,
            "absent": max(0, int(ref_exp) - int(eff_p)) if (ref_exp and eff_p is not None) else None,
        }
        matrix.setdefault(r["room"], {})[str(r["period"])] = cell
        if r["status"] != "ok":
            issues.append({
                "room": r["room"], "period": r["period"], "kind": "fail", "text": r["status"],
                "sessionId": cell["sessionId"], "course": cell["course"],
            })
        elif eff_p == 0:
            issues.append({
                "room": r["room"], "period": r["period"], "kind": "empty", "text": "0 人",
                "sessionId": cell["sessionId"], "course": cell["course"],
            })
        elif not cell["scheduled"] and (eff_p or 0) > 0:
            issues.append({
                "room": r["room"], "period": r["period"], "kind": "free_used",
                "text": "无课表在用 (%d人)" % int(eff_p),
                "sessionId": None, "course": "自习/调课未入表",
            })
    cls_meta = _classroom_meta_map(root)
    rooms = []
    for k in sorted(matrix):
        m = cls_meta.get(k) or {}
        rooms.append({
            "room": k,
            "seatCap": seat_map.get(k),
            "building": m.get("building", ""),
            "campus": m.get("campus", ""),
            "cells": matrix[k],
        })
    con.close()
    return 200, {"ok": True, "date": date, "availableDates": avail_dates,
                 "periods": periods, "rooms": rooms,
                 "issues": issues[:60], "issueTotal": len(issues),
                 "basis": {"formula": "per-period present", "asOf": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}}


# ---------------------------------------------------------------- GET: quality
def quality(root, q):
    con = _connect(root)
    if con is None:
        return 404, {"ok": False, "error": "attendance.db 不存在"}
    d1 = _arg(q, "from") or "0000-01-01"
    d2 = _arg(q, "to") or "9999-12-31"
    ps = con.execute("SELECT COUNT(*) n, SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) ok,"
                     " SUM(CASE WHEN stable=0 THEN 1 ELSE 0 END) unstable"
                     " FROM period_sample WHERE date BETWEEN ? AND ?", (d1, d2)).fetchone()
    sess = con.execute("SELECT COUNT(*) n, SUM(CASE WHEN status!='ok' THEN 1 ELSE 0 END) bad"
                       " FROM session WHERE date BETWEEN ? AND ?", (d1, d2)).fetchone()
    corr = con.execute("SELECT COUNT(*) FROM correction").fetchone()[0]
    legacy = con.execute("SELECT COUNT(*) FROM samples_legacy WHERE date BETWEEN ? AND ?", (d1, d2)).fetchone()[0]
    models = con.execute("SELECT model, COUNT(*) c FROM period_sample WHERE model<>'' GROUP BY model ORDER BY c DESC").fetchall()
    n = ps["n"] or 0
    out = {
        "ok": True, "from": d1, "to": d2,
        "samples": n, "sampleOk": ps["ok"] or 0,
        "collectionRate": round(float(ps["ok"] or 0) / n, 4) if n else None,
        "stableRate": round(1.0 - float(ps["unstable"] or 0) / float(ps["ok"] or 1), 4) if ps["ok"] else None,
        "sessions": sess["n"] or 0, "sessionsBad": sess["bad"] or 0,
        "corrections": corr, "legacyRows": legacy,
        "models": [{"model": m["model"], "count": m["c"]} for m in models],
        "basis": {"formula": "counts", "asOf": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
    }
    con.close()
    return 200, out


# ---------------------------------------------------------------- POST
# ---------------------------------------------------------------- GET: denominators
def denominators(root, q):
    """返回所有教学班的分母明细（严格应到 vs 智能峰值基线）+ 36 间教室座位数明细。"""
    con = _connect(root)
    if con is None:
        return 404, {"ok": False, "error": "attendance.db 不存在"}
    xnxqh = _arg(q, "xnxqh")
    where, args = _scope(xnxqh)
    baselines, seat_map = _course_baselines(con, root)

    rows = con.execute(
        "SELECT jxbjh, MAX(xnxqh) xnxqh, MAX(course_name) course, MAX(teacher_name) teacher,"
        " MAX(college) college, MAX(room) room, COUNT(*) sessions,"
        " SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) ok_sessions,"
        " SUM(CASE WHEN status='ok' AND expected IS NOT NULL THEN COALESCE(present_corrected,present) ELSE 0 END) p_strict,"
        " SUM(CASE WHEN status='ok' AND expected IS NOT NULL THEN expected ELSE 0 END) e_strict,"
        " SUM(CASE WHEN status='ok' THEN COALESCE(present_corrected,present) ELSE 0 END) p_sum,"
        " MAX(expected) exp, MAX(expected_source) exp_src"
        " FROM session WHERE " + where + " AND jxbjh IS NOT NULL AND jxbjh<>''"
        " GROUP BY jxbjh ORDER BY college, course_name, jxbjh",
        args).fetchall()
    courses = []
    with_strict = 0
    with_est = 0
    for r in rows:
        jx = r["jxbjh"]
        binfo = baselines.get(jx) or {}
        ok_n = int(r["ok_sessions"] or 0)
        p_sum = int(r["p_sum"] or 0)
        p_strict = int(r["p_strict"] or 0)
        e_strict = int(r["e_strict"] or 0)
        strict_exp = binfo.get("expected")
        est_exp = binfo.get("estExpected")
        if strict_exp:
            with_strict += 1
        if est_exp:
            with_est += 1
        courses.append({
            "jxbjh": jx,
            "xnxqh": r["xnxqh"] or "",
            "course": r["course"] or "",
            "teacher": r["teacher"] or "",
            "college": r["college"] or "",
            "room": r["room"] or "",
            "sessions": int(r["sessions"] or 0),
            "okSessions": ok_n,
            "presentSum": p_sum,
            "minPresent": binfo.get("minPresent"),
            "avgPresent": binfo.get("avgPresent"),
            "maxPresent": binfo.get("maxPresent"),
            "seatCap": binfo.get("seatCap"),
            "expected": strict_exp,
            "expectedSource": binfo.get("expectedSource"),
            "estExpected": est_exp,
            "estSource": binfo.get("estSource"),
            "rate": _rate(p_strict, e_strict) if e_strict > 0 else None,
            "estRate": _rate(p_sum, int(est_exp) * ok_n) if (est_exp and ok_n > 0) else None,
        })

    room_rows = con.execute(
        "SELECT room, COUNT(*) sessions, MAX(COALESCE(present_corrected,present)) max_p,"
        " ROUND(AVG(COALESCE(present_corrected,present)), 1) avg_p"
        " FROM session WHERE status='ok' AND room IS NOT NULL AND room<>'' GROUP BY room"
    ).fetchall()
    room_stats = {r["room"]: r for r in room_rows}
    cls_meta = _classroom_meta_map(root)
    all_rooms = sorted(set(list(seat_map.keys()) + list(room_stats.keys()) + list(cls_meta.keys())))
    rooms = []
    for rm in all_rooms:
        st = room_stats.get(rm)
        meta = cls_meta.get(rm) or {}
        rooms.append({
            "room": rm,
            "seats": seat_map.get(rm),
            "building": meta.get("building", ""),
            "campus": meta.get("campus", ""),
            "group": meta.get("group", ""),
            "authConfigured": meta.get("authConfigured", True),
            "sessions": int(st["sessions"]) if st else 0,
            "maxPresent": int(st["max_p"]) if (st and st["max_p"] is not None) else None,
            "avgPresent": float(st["avg_p"]) if (st and st["avg_p"] is not None) else None,
        })

    con.close()
    return 200, {
        "ok": True,
        "totalCourses": len(courses),
        "withStrictExpected": with_strict,
        "withEstimatedExpected": with_est,
        "courses": courses,
        "rooms": rooms,
        "basis": {
            "formula": "enrollment -> course_peak -> seat_cap",
            "asOf": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        },
    }


# ---------------------------------------------------------------- POST
def correct(root, body):
    sid = _num(body.get("sessionId"), int)
    raw = body.get("present")
    val = _num(raw, int) if type(raw) in (int, str) else None
    if not sid or val is None or val < 0:
        return 400, {"ok": False, "error": "需要 sessionId 和 present(>=0)"}
    con = _connect(root, readonly=False)
    if con is None:
        return 404, {"ok": False, "error": "attendance.db 不存在"}
    r = con.execute("SELECT * FROM session WHERE id=?", (sid,)).fetchone()
    if not r:
        con.close()
        return 404, {"ok": False, "error": "没有这个课次"}
    capacity = _load_seat_map(con, root).get(r["room"])
    if not capacity or capacity < 1:
        capacity = 1000  # 与 JSONL 修正入口的 ATT_DEFAULT_CAP 一致
    if val > capacity:
        con.close()
        return 400, {"ok": False, "error": "实到人数超过教室容量", "capacity": capacity}
    old = r["present_corrected"] if r["present_corrected"] is not None else r["present"]
    actor = str(body.get("_authActor") or body.get("by") or "anonymous").strip() or "anonymous"
    con.execute("INSERT INTO correction(session_id,old,new,by,at,note) VALUES(?,?,?,?,?,?)",
                (sid, old, val, actor,
                 datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), body.get("note") or ""))
    con.execute("UPDATE session SET present_corrected=? WHERE id=?", (val, sid))
    con.commit()
    con.close()
    return 200, {"ok": True, "sessionId": sid, "old": old, "new": val,
                 "basis": {"formula": "corrected overrides present", "asOf": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}}


def set_seat(root, body):
    room = (body.get("room") or "").strip()
    seats = _num(body.get("seats"), int)
    if not room or not seats or seats < 1:
        return 400, {"ok": False, "error": "需要 room 和 seats(>=1)"}
    con = _connect(root, readonly=False)
    if con is None:
        return 404, {"ok": False, "error": "attendance.db 不存在"}
    actor = str(body.get("_authActor") or body.get("by") or "api").strip() or "api"
    con.execute("INSERT OR REPLACE INTO seat(room,seats,updated_by,updated_at) VALUES(?,?,?,?)",
                (room, seats, actor, datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    con.commit()
    con.close()
    # 同步写回 data/seat-counts.json 以便 count_worker 实时读取
    try:
        sc_path = os.path.join(root, "data", "seat-counts.json")
        sc_obj = {}
        if os.path.exists(sc_path):
            sc_obj = json.load(open(sc_path, encoding="utf-8"))
        if isinstance(sc_obj, dict):
            sc_obj[room] = int(seats)
            with open(sc_path, "w", encoding="utf-8") as f:
                json.dump(sc_obj, f, ensure_ascii=False, indent=2)
    except Exception:
        pass
    return 200, {"ok": True, "room": room, "seats": seats}


def set_enrollment(root, body):
    items = body.get("items")
    if isinstance(items, list) and len(items) > 1000:
        return 413, {"ok": False, "error": "每批最多 1000 条，请分批导入"}
    if isinstance(items, list) and items:
        con = _connect(root, readonly=False)
        if con is None:
            return 404, {"ok": False, "error": "attendance.db 不存在"}
        now_s = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        updated_courses = 0
        filled_sessions = 0
        for it in items:
            if not isinstance(it, dict):
                continue
            jx = (it.get("jxbjh") or "").strip()
            exp = _num(it.get("expected"), int)
            if not jx or not exp or exp < 1:
                continue
            src = (it.get("source") or body.get("source") or "enrollment").strip()
            xnxqh = (it.get("xnxqh") or body.get("xnxqh") or "").strip()
            if not xnxqh:
                r0 = con.execute("SELECT MAX(xnxqh) x FROM session WHERE jxbjh=?", (jx,)).fetchone()
                xnxqh = (r0["x"] if r0 and r0["x"] else "")
            con.execute("INSERT OR REPLACE INTO enrollment(jxbjh,xnxqh,expected,source,imported_at) VALUES(?,?,?,?,?)",
                        (jx, xnxqh, exp, src, now_s))
            filled_sessions += con.execute(
                "UPDATE session SET expected=?, expected_source=? WHERE jxbjh=?",
                (exp, src, jx)).rowcount or 0
            updated_courses += 1
        att_db.publish_enrollment(root, con)
        con.close()
        return 200, {"ok": True, "coursesUpdated": updated_courses, "sessionsBackfilled": filled_sessions}

    jx = (body.get("jxbjh") or "").strip()
    exp = _num(body.get("expected"), int)
    if not jx or not exp or exp < 1:
        return 400, {"ok": False, "error": "需要 jxbjh 和 expected(>=1)"}
    con = _connect(root, readonly=False)
    if con is None:
        return 404, {"ok": False, "error": "attendance.db 不存在"}
    src = (body.get("source") or "enrollment").strip()
    xnxqh = (body.get("xnxqh") or "").strip()
    if not xnxqh:
        r0 = con.execute("SELECT MAX(xnxqh) x FROM session WHERE jxbjh=?", (jx,)).fetchone()
        xnxqh = (r0["x"] if r0 and r0["x"] else "")
    con.execute("INSERT OR REPLACE INTO enrollment(jxbjh,xnxqh,expected,source,imported_at) VALUES(?,?,?,?,?)",
                (jx, xnxqh, exp, src,
                 datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    overwrite = body.get("overwrite", True)
    if overwrite:
        filled = con.execute("UPDATE session SET expected=?, expected_source=? WHERE jxbjh=?",
                             (exp, src, jx)).rowcount
    else:
        filled = con.execute("UPDATE session SET expected=?, expected_source=? WHERE jxbjh=? AND expected IS NULL",
                             (exp, src, jx)).rowcount
    att_db.publish_enrollment(root, con)
    con.close()
    return 200, {"ok": True, "jxbjh": jx, "expected": exp, "source": src, "sessionsBackfilled": filled}


def autofill_enrollment(root, body):
    """一键写入或清除「历史峰值基线分母」（observed_max），解决教务名单未导入时的全链条统计缺分母问题。"""
    con = _connect(root, readonly=False)
    if con is None:
        return 404, {"ok": False, "error": "attendance.db 不存在"}
    mode = (body.get("mode") or "course_peak").strip()
    min_sessions = max(1, _num(body.get("minSessions"), int) or 1)
    est_sources = ('observed_max', 'course_peak', 'single_peak', 'seat_cap', 'room_peak')
    if mode == "clear_estimated":
        cleared = con.execute(
            "UPDATE session SET expected=NULL, expected_source=NULL"
            " WHERE expected_source IN ('observed_max', 'course_peak', 'single_peak', 'seat_cap', 'room_peak')"
        ).rowcount or 0
        con.execute("DELETE FROM enrollment WHERE source IN ('observed_max', 'course_peak', 'single_peak', 'seat_cap', 'room_peak')")
        att_db.publish_enrollment(root, con, clear_sources=set(est_sources))
        con.close()
        return 200, {"ok": True, "mode": mode, "sessionsCleared": cleared}

    baselines, _ = _course_baselines(con, root)
    now_s = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    courses_filled = 0
    sessions_filled = 0
    for jx, binfo in baselines.items():
        if binfo.get("expected"):
            continue
        ok_n = int(binfo.get("okSessions") or 0)
        if ok_n < min_sessions:
            continue
        est = binfo.get("estExpected")
        if not est or int(est) < 1:
            continue
        src = "observed_max"
        r0 = con.execute("SELECT MAX(xnxqh) x FROM session WHERE jxbjh=?", (jx,)).fetchone()
        xnxqh = (r0["x"] if r0 and r0["x"] else "")
        con.execute("INSERT OR REPLACE INTO enrollment(jxbjh,xnxqh,expected,source,imported_at) VALUES(?,?,?,?,?)",
                    (jx, xnxqh, int(est), src, now_s))
        sessions_filled += con.execute(
            "UPDATE session SET expected=?, expected_source=? WHERE jxbjh=? AND expected IS NULL",
            (int(est), src, jx)).rowcount or 0
        courses_filled += 1
    att_db.publish_enrollment(root, con)
    con.close()
    return 200, {
        "ok": True,
        "mode": mode,
        "minSessions": min_sessions,
        "coursesFilled": courses_filled,
        "sessionsBackfilled": sessions_filled,
    }


# ---------------------------------------------------------------- 分发
GET_ROUTES = {
    "/api/att/overview": overview,
    "/api/att/colleges": colleges,
    "/api/att/college": college,
    "/api/att/course": course,
    "/api/att/session": session,
    "/api/att/today": today,
    "/api/att/quality": quality,
    "/api/att/denominators": denominators,
}

POST_ROUTES = {
    "/api/att/correct": correct,
    "/api/att/seat": set_seat,
    "/api/att/enrollment": set_enrollment,
    "/api/att/enrollment/autofill": autofill_enrollment,
}


def handle_get(root, path, query):
    fn = GET_ROUTES.get(path)
    if not fn:
        return 404, {"ok": False, "error": "unknown /api/att path: %s" % path}
    try:
        return fn(root, query)
    except Exception as e:
        return 500, {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def handle_post(root, path, body):
    fn = POST_ROUTES.get(path)
    if not fn:
        return 404, {"ok": False, "error": "unknown /api/att path: %s" % path}
    try:
        return fn(root, body if isinstance(body, dict) else {})
    except Exception as e:
        return 500, {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
