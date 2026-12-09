# -*- coding: utf-8 -*-
"""出勤数据层（R3）——SQLite 建表 / 写入 / 课次合并 / 应到回填 / 旧整点迁移 / 自检。

兼容 Python 3.6，只用标准库（sqlite3 / json / argparse / datetime / os / sys）。
表结构照 `docs/出勤模块_纠偏与重设计方案.md` §4：

    period_sample  每个教室每个节次一行（采集侧写这里）
    session        课次（出勤统计的基本单位，由 period_sample 合并而来）
    enrollment     教学班应到人数（教务导入）
    class_size     班级人数（备选分母，暂未启用）
    seat           座位数（R1 已用）
    correction     人工修正流水
    samples_legacy 旧整点 sweep 数据（只做展示，不进统计）

常用：
    python3 tools/att_db.py --init
    python3 tools/att_db.py --selftest
    python3 tools/att_db.py --stats
    python3 tools/att_db.py --merge --date 2026-11-02
    python3 tools/att_db.py --backfill --enroll data/enrollment.json
    python3 tools/att_db.py --migrate-legacy --jsonl data/attendance/2026-11-01.jsonl
    python3 tools/att_db.py --week-of 2026-10-21

设计要点：
    · 课次实到 = 该课次各节 present 的最大值（反映到课人数，中途离开不算缺勤）
    · 各节相差 > 20% 打 fluctuation 标记；任一节 stable=0 打 unstable 标记
    · 出勤率一律 SUM(COALESCE(present_corrected,present)) / SUM(expected)，
      条件 status='ok' AND expected IS NOT NULL —— 不对课次出勤率求平均
"""
import argparse
import datetime
import json
import os
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB = os.path.join(ROOT, "data", "attendance", "attendance.db")
SEMESTER_ANCHOR = os.environ.get("SEMESTER_ANCHOR", "2026-09-07")   # 第 1 教学周的周一（见 --week-of 说明）
XNXQH = os.environ.get("XNXQH", "2026-2027-1")


def attendance_db_path(root):
    directory = (os.environ.get("ATTENDANCE_DIR") or "").strip()
    return os.path.join(directory or os.path.join(root, "data", "attendance"), "attendance.db")


def enrollment_path(data_dir):
    explicit = (os.environ.get("ATTENDANCE_ENROLLMENT") or "").strip()
    if explicit:
        return explicit
    directory = (os.environ.get("ATTENDANCE_DIR") or "").strip()
    if directory:
        return os.path.join(directory, "enrollment.json")
    primary = os.path.join(data_dir, "enrollment.json")
    legacy = os.path.join(data_dir, "attendance", "enrollment.json")
    return legacy if not os.path.isfile(primary) and os.path.isfile(legacy) else primary


def publish_enrollment(root, con=None, academic=None, clear_sources=()):
    """发布同一份分母快照。数据库写事务串行化 API 与教务同步的发布。"""
    path = enrollment_path(os.path.join(root, "data"))
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    try:
        if con is not None and not con.in_transaction:
            con.execute("BEGIN IMMEDIATE")
        if academic is not None:
            obj = dict(academic)
        elif os.path.isfile(path):
            with open(path, encoding="utf-8") as fp:
                obj = json.load(fp)
        else:
            obj = {}
        counts = dict(obj.get("byJxb", {}))
        sources = dict(obj.get("byJxbSource", {}))
        for key, source in list(sources.items()):
            if source in clear_sources:
                counts.pop(key, None)
                sources.pop(key)
        if con is not None:
            for key, count, source in con.execute(
                    "SELECT jxbjh,expected,source FROM enrollment WHERE expected > 0"):
                counts[key] = count
                sources[key] = source or "enrollment"
        obj.update(byJxb=counts, byJxbSource=sources,
                   updatedAt=datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        obj.setdefault("byClass", {})
        fd, tmp = tempfile.mkstemp(dir=parent, prefix=".enrollment-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                json.dump(obj, fp, ensure_ascii=False)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        if con is not None:
            con.commit()
        return obj
    except Exception:
        if con is not None:
            con.rollback()
        raise


DDL = """
CREATE TABLE IF NOT EXISTS period_sample (
  id INTEGER PRIMARY KEY,
  date TEXT NOT NULL,
  period INTEGER NOT NULL,
  room TEXT NOT NULL,
  scheduled INTEGER NOT NULL,
  jxbjh TEXT,
  status TEXT NOT NULL,
  counts TEXT,
  present INTEGER,
  stable INTEGER,
  det_score REAL,
  snap TEXT,
  thumb TEXT,
  model TEXT,
  sampled_at TEXT NOT NULL,
  UNIQUE(date, period, room)
);

CREATE TABLE IF NOT EXISTS session (
  id INTEGER PRIMARY KEY,
  date TEXT NOT NULL,
  room TEXT NOT NULL,
  jxbjh TEXT NOT NULL,
  xnxqh TEXT NOT NULL,
  week INTEGER NOT NULL,
  period_from INTEGER,
  period_to INTEGER,
  course_id TEXT,
  course_name TEXT,
  teacher_id TEXT,
  teacher_name TEXT,
  college TEXT,
  present INTEGER,
  present_corrected INTEGER,
  expected INTEGER,
  expected_source TEXT,
  status TEXT NOT NULL,
  flags TEXT,
  UNIQUE(date, room, jxbjh, period_from)
);

CREATE TABLE IF NOT EXISTS enrollment (
  jxbjh TEXT PRIMARY KEY,
  xnxqh TEXT,
  expected INTEGER,
  source TEXT,
  imported_at TEXT
);

CREATE TABLE IF NOT EXISTS class_size (
  bjh TEXT PRIMARY KEY,
  size INTEGER,
  imported_at TEXT
);

CREATE TABLE IF NOT EXISTS seat (
  room TEXT PRIMARY KEY,
  seats INTEGER,
  updated_by TEXT,
  updated_at TEXT
);

CREATE TABLE IF NOT EXISTS correction (
  id INTEGER PRIMARY KEY,
  session_id INTEGER,
  old INTEGER,
  new INTEGER,
  by TEXT,
  at TEXT,
  note TEXT
);

CREATE TABLE IF NOT EXISTS samples_legacy (
  id INTEGER PRIMARY KEY,
  date TEXT NOT NULL,
  hour INTEGER,
  room TEXT NOT NULL,
  present INTEGER,
  status TEXT,
  det_score REAL,
  snap TEXT,
  created_at TEXT,
  UNIQUE(date, hour, room)
);

CREATE INDEX IF NOT EXISTS ix_session_week ON session(xnxqh, week);
CREATE INDEX IF NOT EXISTS ix_session_college ON session(college, week);
CREATE INDEX IF NOT EXISTS ix_session_date ON session(date);
CREATE INDEX IF NOT EXISTS ix_ps_date ON period_sample(date);
"""


# ---------------------------------------------------------------- 基础
def connect(path, readonly=False):
    if readonly:
        uri = "file:%s?mode=ro" % path.replace("\\", "/")
        return sqlite3.connect(uri, uri=True)
    d = os.path.dirname(path)
    if d and not os.path.isdir(d):
        os.makedirs(d)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


def init_db(con):
    con.executescript(DDL)
    con.commit()


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def week_of(date_str, anchor=None):
    a = datetime.date(*[int(x) for x in (anchor or SEMESTER_ANCHOR).split("-")])
    d = datetime.date(*[int(x) for x in date_str.split("-")[:3]])
    return (d - a).days // 7 + 1


# ---------------------------------------------------------------- 写入
def add_period_sample(con, date, period, room, scheduled, jxbjh, status, counts,
                      present, stable, det_score, snap, sampled_at, thumb="", model=""):
    con.execute(
        "INSERT OR REPLACE INTO period_sample"
        "(date,period,room,scheduled,jxbjh,status,counts,present,stable,det_score,snap,thumb,model,sampled_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (date, period, room, 1 if scheduled else 0, jxbjh or None, status,
         json.dumps(counts or [], ensure_ascii=False), present,
         None if stable is None else (1 if stable else 0), det_score, snap, thumb, model, sampled_at),
    )


# ---------------------------------------------------------------- 课次合并
def merge_day(con, date, purge_orphans=True):
    """把某天的 period_sample 合并成 session。返回 (写入课次数, 其中 partial/failed 数, 清理的孤儿数)。"""
    rows = con.execute(
        "SELECT * FROM period_sample WHERE date=? AND scheduled=1 AND jxbjh IS NOT NULL AND jxbjh<>''"
        " ORDER BY room, jxbjh, period", (date,)).fetchall()

    groups = []
    cur_key = None
    cur_run = []
    for r in rows:
        key = (r["room"], r["jxbjh"])
        if key != cur_key:
            if cur_run:
                groups.append(cur_run)
            cur_run = [r]
            cur_key = key
            continue
        if r["period"] == cur_run[-1]["period"] + 1:
            cur_run.append(r)
        else:
            groups.append(cur_run)
            cur_run = [r]
    if cur_run:
        groups.append(cur_run)

    written = 0
    degraded = 0
    keys = []
    for run in groups:
        ok_present = [x["present"] for x in run if x["status"] == "ok" and x["present"] is not None]
        n_fail = len([x for x in run if x["status"] != "ok"])
        present = max(ok_present) if ok_present else None
        if n_fail == 0:
            status = "ok"
        elif ok_present:
            status = "partial"
        else:
            status = "failed"
        flags = []
        if ok_present and min(ok_present) > 0 and (max(ok_present) - min(ok_present)) / float(min(ok_present)) > 0.2:
            flags.append("fluctuation")
        if any(x["stable"] == 0 for x in run):
            flags.append("unstable")
        first = run[0]
        room, jxbjh = first["room"], first["jxbjh"]
        flags_json = json.dumps(flags, ensure_ascii=False)
        # 不用 UPSERT（ON CONFLICT DO UPDATE）：Ubuntu 18.04 自带的 SQLite 只有 3.22，语法不支持
        old = con.execute(
            "SELECT id FROM session WHERE date=? AND room=? AND jxbjh=? AND period_from=?",
            (date, room, jxbjh, first["period"])).fetchone()
        if old:
            con.execute(
                "UPDATE session SET period_to=?, present=?, status=?, flags=?, xnxqh=?, week=? WHERE id=?",
                (run[-1]["period"], present, status, flags_json, XNXQH, week_of(date), old["id"]))
        else:
            con.execute(
                "INSERT INTO session(date,room,jxbjh,xnxqh,week,period_from,period_to,present,status,flags)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (date, room, jxbjh, XNXQH, week_of(date), first["period"], run[-1]["period"],
                 present, status, flags_json))
        keys.append((date, room, jxbjh, first["period"]))
        written += 1
        if status != "ok":
            degraded += 1

    purged = 0
    if purge_orphans:
        existing = con.execute("SELECT id,date,room,jxbjh,period_from FROM session WHERE date=?", (date,)).fetchall()
        want = set(keys)
        for e in existing:
            if (e["date"], e["room"], e["jxbjh"], e["period_from"]) in want:
                continue
            used = con.execute("SELECT COUNT(*) FROM correction WHERE session_id=?", (e["id"],)).fetchone()[0]
            if used:
                continue
            con.execute("DELETE FROM session WHERE id=?", (e["id"],))
            purged += 1
    con.commit()
    return written, degraded, purged


# ---------------------------------------------------------------- 应到回填
def backfill_expected(con):
    """session.expected ← enrollment（按 jxbjh）。返回 (填了几条, 仍缺几条)。"""
    rows = con.execute("SELECT id,jxbjh,expected FROM session").fetchall()
    filled = 0
    missing = 0
    for r in rows:
        if r["expected"] is not None:
            continue
        e = con.execute("SELECT expected,source FROM enrollment WHERE jxbjh=?", (r["jxbjh"],)).fetchone()
        if e and e["expected"]:
            con.execute("UPDATE session SET expected=?, expected_source=? WHERE id=?",
                        (int(e["expected"]), e["source"] or "enrollment", r["id"]))
            filled += 1
        else:
            missing += 1
    con.commit()
    return filled, missing


def import_enrollment(con, path, source="enrollment"):
    """{"jxbjh": 45} 或 [{"jxbjh":..., "expected":45}]"""
    data = json.load(open(path, encoding="utf-8"))
    items = []
    if isinstance(data, dict):
        items = [{"jxbjh": k, "expected": v} for k, v in data.items()]
    else:
        items = data
    n = 0
    for it in items:
        j = (it.get("jxbjh") or "").strip()
        e = it.get("expected")
        if not j or not isinstance(e, (int, float)) or e <= 0:
            continue
        con.execute("INSERT OR REPLACE INTO enrollment(jxbjh,xnxqh,expected,source,imported_at) VALUES(?,?,?,?,?)",
                    (j, it.get("xnxqh") or XNXQH, int(e), source, now()))
        n += 1
    con.commit()
    return n


# ---------------------------------------------------------------- 旧整点迁移
def migrate_legacy(con, jsonl_path):
    n = 0
    with open(jsonl_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            at = (r.get("createdAt") or "")
            hour = int(at[11:13]) if len(at) >= 13 and at[11:13].isdigit() else None
            con.execute(
                "INSERT OR IGNORE INTO samples_legacy(date,hour,room,present,status,det_score,snap,created_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (r.get("date") or at[:10], hour, r.get("room") or "", r.get("present"),
                 r.get("status"), r.get("confidence"), r.get("snap") or r.get("snapUrl"), at))
            n += 1
    con.commit()
    return n


# ---------------------------------------------------------------- 汇总 / 体检
def summary(con, xnxqh=None, week_from=None, week_to=None):
    where = ["status='ok'", "expected IS NOT NULL"]
    args = []
    if xnxqh:
        where.append("xnxqh=?")
        args.append(xnxqh)
    if week_from is not None:
        where.append("week>=?")
        args.append(week_from)
    if week_to is not None:
        where.append("week<=?")
        args.append(week_to)
    sql = ("SELECT COUNT(*) n, SUM(COALESCE(present_corrected,present)) P, SUM(expected) E"
           " FROM session WHERE " + " AND ".join(where))
    row = con.execute(sql, args).fetchone()
    total = con.execute("SELECT COUNT(*) FROM session WHERE xnxqh=?", (xnxqh or XNXQH,)).fetchone()[0]
    noexp = con.execute("SELECT COUNT(*) FROM session WHERE xnxqh=? AND status='ok' AND expected IS NULL",
                        (xnxqh or XNXQH,)).fetchone()[0]
    failed = con.execute("SELECT COUNT(*) FROM session WHERE xnxqh=? AND status!='ok'", (xnxqh or XNXQH,)).fetchone()[0]
    n = row["n"] or 0
    P = row["P"] or 0
    E = row["E"] or 0
    return {
        "sessionsCounted": n, "sessionsTotal": total, "failed": failed, "noExpected": noexp,
        "presentSum": P, "expectedSum": E, "rate": (float(P) / E) if E else None,
        "formula": "sum_present/sum_expected",
    }


def check(con):
    """返回 (ok, problems[])。"""
    problems = []
    dup = con.execute("SELECT COUNT(*) FROM (SELECT date,period,room,COUNT(*) c FROM period_sample GROUP BY 1,2,3 HAVING c>1)").fetchone()[0]
    if dup:
        problems.append("period_sample 有 %d 组重复键" % dup)
    orphan = con.execute("SELECT COUNT(*) FROM session s WHERE NOT EXISTS"
                         "(SELECT 1 FROM period_sample p WHERE p.date=s.date AND p.room=s.room AND p.jxbjh=s.jxbjh"
                         " AND p.period BETWEEN s.period_from AND s.period_to)").fetchone()[0]
    if orphan:
        problems.append("%d 个课次找不到对应节记录" % orphan)
    bad = con.execute("SELECT COUNT(*) FROM session WHERE period_to < period_from").fetchone()[0]
    if bad:
        problems.append("%d 个课次起止节次颠倒" % bad)
    neg = con.execute("SELECT COUNT(*) FROM session WHERE present < 0").fetchone()[0]
    if neg:
        problems.append("%d 个课次人数为负" % neg)
    return (not problems), problems


def stats(con):
    out = {}
    for t in ("period_sample", "session", "enrollment", "class_size", "seat", "correction", "samples_legacy"):
        try:
            out[t] = con.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
        except sqlite3.OperationalError:
            out[t] = None
    return out


# ---------------------------------------------------------------- 自检
def selftest(verbose=True):
    tmp = os.path.join(tempfile.mkdtemp(prefix="attdb-"), "t.db")
    con = connect(tmp)
    init_db(con)
    D = "2026-11-02"
    # 教室 A：一门课，第 1-2 节，三张图计数稳定；教室 B：同一门课第 3-4 节，第 4 节采集失败
    plan = [
        ("崇德楼107", 1, "JXB-A", "ok", [50, 51, 50], 50, 1),
        ("崇德楼107", 2, "JXB-A", "ok", [52, 53, 52], 52, 1),
        ("厚德楼102", 3, "JXB-B", "ok", [30, 31, 30], 30, 0),   # stable=0 → unstable 标记
        ("厚德楼102", 4, "JXB-B", "camera_broken", [], None, None),
        ("明德楼110", 5, "JXB-C", "ok", [60, 60, 61], 60, 1),   # 第 5、6 节不连续 → 两个课次
        ("明德楼110", 7, "JXB-C", "ok", [40, 41, 40], 40, 1),
    ]
    for room, period, jx, st, counts, present, stable in plan:
        add_period_sample(con, D, period, room, True, jx, st, counts, present, stable, 0.7,
                          "snap.jpg", D + " 08:3%d:00" % period)
    con.commit()

    written, degraded, purged = merge_day(con, D)
    con.execute("INSERT OR REPLACE INTO enrollment(jxbjh,xnxqh,expected,source,imported_at) VALUES(?,?,?,?,?)",
                ("JXB-A", XNXQH, 60, "enrollment", now()))
    filled, missing = backfill_expected(con)
    s = summary(con)

    ok = True

    def expect(cond, label, got):
        nonlocal ok
        if not cond:
            ok = False
        if verbose:
            sys.stdout.write(("  ok   " if cond else "  FAIL ") + label + "  → " + str(got) + "\n")

    expect(written == 4, "课次合并数量（A 1-2 两节=1，B 3-4=1，C 5 与 7 断开=2）", written)
    expect(degraded == 1, "降级课次数（B 第 4 节失败 → partial）", degraded)
    expect(purged == 0, "首次合并无孤儿", purged)

    rows = {r["jxbjh"] + "@" + str(r["period_from"]): r for r in con.execute("SELECT * FROM session").fetchall()}
    a = rows.get("JXB-A@1")
    expect(a and a["present"] == 52, "课次实到=各节最大值（50,52 → 52）", a["present"] if a else None)
    expect(a and a["period_to"] == 2, "课次覆盖 1-2 节", a["period_to"] if a else None)
    expect(a and json.loads(a["flags"]) == [], "稳定课次无 flags", a["flags"] if a else None)

    b = rows.get("JXB-B@3")
    expect(b and b["status"] == "partial", "部分失败的课次状态=partial", b["status"] if b else None)
    expect(b and "unstable" in json.loads(b["flags"]), "stable=0 → unstable 标记", b["flags"] if b else None)

    c1 = rows.get("JXB-C@5")
    c2 = rows.get("JXB-C@7")
    expect(c1 and c2, "不连续节次拆成两个课次", [k for k in rows if k.startswith("JXB-C")])

    expect(filled == 1 and missing == 3, "应到回填：1 条命中、3 条缺", (filled, missing))
    expect(s["sessionsCounted"] == 1, "出勤率只计 status=ok 且有应到的课次", s["sessionsCounted"])
    expect(abs(s["rate"] - 52 / 60.0) < 1e-9, "出勤率=Σ实到/Σ应到（52/60）", round(s["rate"], 4) if s["rate"] else None)

    good, problems = check(con)
    expect(good, "一致性体检", problems)

    expect(week_of("2026-09-07") == 1 and week_of("2026-11-02") == 9, "教学周推算（锚点 2026-09-07 → 11-02 第 9 周）",
           (week_of("2026-09-07"), week_of("2026-11-02")))

    # 重复合并：不应产生重复行
    merge_day(con, D)
    n2 = con.execute("SELECT COUNT(*) FROM session").fetchone()[0]
    expect(n2 == written, "重复合并幂等", n2)

    con.close()
    try:
        os.remove(tmp)
    except Exception:
        pass
    if verbose:
        sys.stdout.write("\n自检：" + ("全部通过" if ok else "有失败项") + "\n")
    return 0 if ok else 1


# ---------------------------------------------------------------- CLI
def main(argv=None):
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    ap = argparse.ArgumentParser(description="出勤数据层（R3）")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--init", action="store_true", help="建表（幂等）")
    ap.add_argument("--selftest", action="store_true", help="跑自检（临时库，不碰真库）")
    ap.add_argument("--stats", action="store_true", help="各表行数")
    ap.add_argument("--check", action="store_true", help="一致性体检")
    ap.add_argument("--merge", action="store_true", help="合并某天节记录 → 课次")
    ap.add_argument("--date", help="配合 --merge")
    ap.add_argument("--backfill", action="store_true", help="回填 session.expected")
    ap.add_argument("--enroll", help="导入应到人数 JSON（配合 --backfill 前用）")
    ap.add_argument("--migrate-legacy", dest="migrate_legacy", action="store_true", help="旧整点 jsonl → samples_legacy")
    ap.add_argument("--jsonl", help="配合 --migrate-legacy")
    ap.add_argument("--week-of", dest="week_of_date", help="打印某天属于第几教学周")
    ap.add_argument("--sum", action="store_true", help="打印汇总（出勤率）")
    a = ap.parse_args(argv)

    if a.selftest:
        return selftest()
    if a.week_of_date:
        print("%s → 第 %d 周（锚点 %s，xnxqh=%s）" % (a.week_of_date, week_of(a.week_of_date), SEMESTER_ANCHOR, XNXQH))
        return 0

    fresh = not os.path.exists(a.db)
    con = connect(a.db)
    init_db(con)
    if a.init:
        print("[init] %s%s" % (a.db, "（新建）" if fresh else "（已存在，建表幂等）"))
    if a.enroll:
        n = import_enrollment(con, a.enroll)
        print("[enroll] 导入 %d 条" % n)
    if a.merge:
        if not a.date:
            print("[error] --merge 需要 --date YYYY-MM-DD", file=sys.stderr)
            return 1
        w, d, p = merge_day(con, a.date)
        print("[merge] %s：写 %d 个课次（其中 partial/failed %d），清理孤儿 %d" % (a.date, w, d, p))
    if a.backfill:
        f, m = backfill_expected(con)
        print("[backfill] 回填 %d 条，仍缺 %d 条（缺的要先导 enrollment）" % (f, m))
    if a.migrate_legacy:
        if not a.jsonl:
            print("[error] --migrate-legacy 需要 --jsonl", file=sys.stderr)
            return 1
        n = migrate_legacy(con, a.jsonl)
        print("[legacy] 读 %d 条 → samples_legacy" % n)
    if a.stats:
        for k, v in stats(con).items():
            print("[stats] %-14s %s" % (k, v))
    if a.check:
        ok, problems = check(con)
        print("[check] " + ("通过" if ok else "发现问题："))
        for p in problems:
            print("        - " + p)
    if a.sum:
        s = summary(con)
        rate = "—" if s["rate"] is None else "%.2f%%" % (s["rate"] * 100)
        print("[sum] 出勤率 %s（实到 %d / 应到 %d，计入 %d/%d 课次，失败 %d，无应到 %d）"
              % (rate, s["presentSum"], s["expectedSum"], s["sessionsCounted"], s["sessionsTotal"],
                 s["failed"], s["noExpected"]))
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
