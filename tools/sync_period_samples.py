# -*- coding: utf-8 -*-
"""节记录同步（R2 收尾）——把 count_worker 写进 jsonl 的「按节次采样」搬进 SQLite，并合并成课次。

背景：count_worker.py 已经在做「开课后 N 分钟、每节课一条、带 jxbjh/period」的采样（今天 151 条），
      但 R3 的 period_sample 表还没人写。这个脚本就是那座桥：

      data/attendance/<date>.jsonl（worker 写的，带 period/jxbjh）
            ↓  --sync      逐条 upsert 到 period_sample（幂等）
            ↓  --merge     合并成 session（课次）
      data/attendance/attendance.db

另外两个用途：
      --plan           由课表缓存生成「当天该拍什么」的采样计划（plan-<date>.json），并报缺口
      --periods        由课表缓存统计出 11 节的作息时间表（periods.json）

兼容 Python 3.6，只用标准库 + 同目录的 att_db.py。

    python3 tools/sync_period_samples.py --date 2026-11-02 --sync --merge
    python3 tools/sync_period_samples.py --date 2026-11-02 --plan
    python3 tools/sync_period_samples.py --periods
    python3 tools/sync_period_samples.py --all --sync --merge     # 把历史几天一次性补进来
"""
import argparse
import datetime
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import att_db  # noqa: E402

DEFAULT_DB = os.path.join(ROOT, "data", "attendance", "attendance.db")
DEFAULT_JSONL = os.path.join(ROOT, "data", "attendance")
DEFAULT_CACHE = os.path.join(ROOT, "data", "cache")
STABLE_ABS, STABLE_RATIO = 2, 0.10     # 方案 §2.2：三次计数极差 ≤ max(2 人, 10%) 记为稳定


def today():
    return datetime.date.today().strftime("%Y-%m-%d")


def load_rows(jsonl_path):
    rows = []
    if not os.path.exists(jsonl_path):
        return rows
    with open(jsonl_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    return rows


def is_period_row(r):
    return bool(str(r.get("period") or "").strip()) and bool(str(r.get("jxbjh") or "").strip())


def stable_of(counts, present):
    if not counts or len(counts) < 2:
        return None
    spread = max(counts) - min(counts)
    limit = max(STABLE_ABS, STABLE_RATIO * (present if present else max(counts)))
    return spread <= limit


def to_sample(r):
    counts = [int(x) for x in (r.get("counts") or []) if isinstance(x, (int, float))]
    present = r.get("present")
    present = int(present) if isinstance(present, (int, float)) else None
    return {
        "date": r.get("date") or (r.get("createdAt") or "")[:10],
        "period": int(r["period"]),
        "room": r.get("room") or "",
        "scheduled": 1 if r.get("jxbjh") else 0,
        "jxbjh": r.get("jxbjh") or None,
        "status": r.get("status") or "unknown",
        "counts": counts,
        "present": present,
        "stable": stable_of(counts, present),
        "det_score": r.get("confidence"),
        "snap": r.get("snap") or "",
        "sampled_at": r.get("createdAt") or "",
        "model": r.get("model") or "",
    }


def _num_cn(s):
    table = {"一": "1", "二": "2", "三": "3", "四": "4", "五": "5", "六": "6", "七": "7", "八": "8", "九": "9", "十": "10"}
    for k in sorted(table, key=len, reverse=True):
        s = s.replace(k + "楼", table[k] + "楼")
    return s


from room_util import canon_room, room_aliases  # noqa: E402


def norm_room(name):
    c = canon_room(name)
    if c:
        return c
    s = (name or "").strip().replace(" ", "")
    s = _num_cn(s)
    if "楼" in s:
        head, tail = s.split("楼", 1)
        s = head + "楼" + tail.replace("-", "")
    return s


def load_alias(root):
    """教室名 → 规范清单名字（覆盖改造教室、文渊楼B/C区、教学一~四楼等全校别名）。"""
    path = os.path.join(root, "data", "classrooms.json")
    m = {}
    if not os.path.exists(path):
        return m
    data = json.load(open(path, encoding="utf-8"))
    for r in data.get("rooms", []):
        name = r.get("name")
        if not name:
            continue
        keys = [name, r.get("apiName") or "", r.get("canonicalKey") or ""] + list(r.get("apiNames") or [])
        for k in keys:
            k = (k or "").strip()
            if not k:
                continue
            m.setdefault(k, name)
            m.setdefault(norm_room(k), name)
            for ak in room_aliases(k):
                m.setdefault(ak, name)
    return m


# ---------------------------------------------------------------- 计划 / 作息
def build_plan(cache_path, date, alias=None):
    """从课表缓存生成当天采样计划（只保留我们有摄像头的教室）；返回 (plan_dict, periods_dict)。"""
    with open(cache_path, encoding="utf-8") as f:
        data = json.load(f)
    rows = data.get("rows") or []
    items = []
    starts = {}
    seen = set()
    dropped = 0
    for r in rows:
        raw_room = r.get("jsmc") or ""
        jx = r.get("jxbjh") or ""
        jc = r.get("jc")
        start = r.get("kssj") or ""
        if not raw_room or not jx or not start:
            continue
        room = raw_room
        if alias is not None:
            room = alias.get(raw_room) or alias.get(norm_room(raw_room))
            if not room:
                dropped += 1
                continue
        try:
            period = int(str(jc).split("-")[0])
        except Exception:
            continue
        if start[:10] != date:
            continue
        key = (room, jx, period)
        if key in seen:
            continue
        seen.add(key)
        items.append({
            "room": room, "jxbjh": jx, "period": period, "start": start,
            "course": r.get("kcmc") or "", "teacher": r.get("xm") or "", "college": r.get("yxmc") or "",
        })
        prev = starts.get(period)
        if not prev or start[11:16] < prev:
            starts[period] = start[11:16]
    plan = {
        "date": date,
        "generatedAt": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "items": items,
        "count": len(items),
        "rooms": len(set(i["room"] for i in items)),
        "droppedNoCamera": dropped,
    }
    return plan, {"periods": starts} if starts else {"periods": {}}


def cmd_plan(args):
    cache = os.path.join(args.cache, "schedule-%s.json" % args.date)
    if not os.path.exists(cache):
        print("[plan] 没有课表缓存：%s（worker 也是读这个文件）" % cache)
        return 2
    alias = load_alias(args.root)
    plan, periods = build_plan(cache, args.date, alias)
    out = os.path.join(args.jsonl_dir, "plan-%s.json" % args.date)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=1)
    print("[plan] %s：%d 条课次、%d 间教室（另有 %d 条在无摄像头的教室，已忽略）→ %s"
          % (args.date, plan["count"], plan["rooms"], plan["droppedNoCamera"], out))

    con = att_db.connect(args.db)
    att_db.init_db(con)
    have = set()
    for r in con.execute("SELECT room, jxbjh, period FROM period_sample WHERE date=?", (args.date,)):
        have.add((r["room"], r["jxbjh"], r["period"]))
    con.close()

    now = datetime.datetime.now()
    due = [i for i in plan["items"]
           if datetime.datetime.strptime(i["start"], "%Y-%m-%d %H:%M:%S") + datetime.timedelta(minutes=args.offset) <= now]
    missing_due = [i for i in due if (i["room"], i["jxbjh"], i["period"]) not in have]
    missing = [i for i in plan["items"] if (i["room"], i["jxbjh"], i["period"]) not in have]
    print("[plan] 已到点 %d / 计划 %d；已采到点的 %d，缺 %d（未到点的 %d 条不计）"
          % (len(due), plan["count"], len(due) - len(missing_due), len(missing_due), plan["count"] - len(due)))
    for m in missing_due[:10]:
        print("        缺 %s 第%d节 %s %s" % (m["room"], m["period"], m["course"], m["teacher"]))
    if len(missing_due) > 10:
        print("        …")
    if not missing_due:
        print("[plan] 到点的节次全部有记录 ✓")
    return 0


def cmd_periods(args):
    days = sorted(f for f in os.listdir(args.cache) if f.startswith("schedule-") and f.endswith(".json"))
    if not days:
        print("[periods] 没有课表缓存")
        return 2
    merged = {}
    for f in days[-5:]:
        _, p = build_plan(os.path.join(args.cache, f), f[9:19])
        for k, v in p["periods"].items():
            if k not in merged or v < merged[k]:
                merged[k] = v
    out = os.path.join(args.jsonl_dir, "periods.json")
    payload = {
        "generatedAt": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": "课表缓存 kssj 的最早开始时间（%s 起）" % (days[-5] if len(days) >= 5 else days[0]),
        "periods": {str(k): merged[k] for k in sorted(merged, key=int)},
    }
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    print("[periods] %d 节 → %s" % (len(merged), out))
    for k in sorted(merged, key=int):
        print("   第%-2s节 %s" % (k, merged[k]))
    return 0


# ---------------------------------------------------------------- 同步
def enrich_sessions(con, date, rows):
    """把 jsonl 里的课程/教师/学院写进 session（R5 的学院维度要靠它）。返回覆盖的课次数。"""
    info = {}
    for r in rows:
        jx = r.get("jxbjh")
        if not jx:
            continue
        info.setdefault(jx, {
            "course_id": r.get("courseId") or "",
            "course_name": r.get("courseName") or "",
            "teacher_id": r.get("teacherId") or "",
            "teacher_name": r.get("teacherName") or "",
            "college": r.get("college") or "",
        })
    n = 0
    for jx, v in info.items():
        cur = con.execute(
            "UPDATE session SET course_id=?, course_name=?, teacher_id=?, teacher_name=?, college=?"
            " WHERE date=? AND jxbjh=? AND (course_name IS NULL OR course_name='')",
            (v["course_id"], v["course_name"], v["teacher_id"], v["teacher_name"], v["college"], date, jx))
        n += cur.rowcount or 0
    con.commit()
    return n


def coverage(con, date):
    total = con.execute("SELECT COUNT(*) FROM session WHERE date=?", (date,)).fetchone()[0]
    with_course = con.execute(
        "SELECT COUNT(*) FROM session WHERE date=? AND course_name IS NOT NULL AND course_name<>''", (date,)).fetchone()[0]
    with_college = con.execute(
        "SELECT COUNT(*) FROM session WHERE date=? AND college IS NOT NULL AND college<>''", (date,)).fetchone()[0]
    return {"sessions": total, "withCourse": with_course, "withCollege": with_college}


# 标准 11 节作息（用于无课表巡检记录反推节次）
_DEFAULT_PERIOD_WINDOWS = [
    (1, "07:50", "08:50"),
    (2, "08:50", "09:50"),
    (3, "10:00", "10:55"),
    (4, "10:55", "12:00"),
    (5, "13:50", "14:50"),
    (6, "14:50", "15:50"),
    (7, "16:00", "16:55"),
    (8, "16:55", "18:00"),
    (9, "18:50", "19:45"),
    (10, "19:45", "20:40"),
    (11, "20:40", "21:40"),
]


def _infer_period_from_hm(hm):
    hm = (hm or "").strip()[:5]
    if len(hm) != 5 or ":" not in hm:
        return None
    for p, s, e in _DEFAULT_PERIOD_WINDOWS:
        if s <= hm <= e:
            return p
    return None


def _match_schedule_for_unlinked(rows, cache_path, date, alias):
    """对缺少 period/jxbjh 的巡检记录（sweep）尝试按 (room, 时间) 关联课表，或标记为无课表在用。"""
    sched_by_room = {}
    if os.path.exists(cache_path):
        try:
            with open(cache_path, encoding="utf-8") as f:
                srows = (json.load(f) or {}).get("rows") or []
            for sr in srows:
                raw_room = sr.get("jsmc") or ""
                room = (alias.get(raw_room) or alias.get(norm_room(raw_room)) or raw_room) if alias else raw_room
                if not room:
                    continue
                sched_by_room.setdefault(norm_room(room), []).append(sr)
        except Exception:
            pass

    scheduled_rows = []
    unscheduled_rows = []
    for r in rows:
        if is_period_row(r):
            scheduled_rows.append(r)
            continue
        room = r.get("room") or ""
        nroom = norm_room(room)
        hm = (r.get("slot") or "").strip()[:5]
        if not hm:
            ca = (r.get("createdAt") or "").strip()
            if len(ca) >= 16:
                hm = ca[11:16]
        if not hm or not nroom:
            continue
        matched = False
        for sr in sched_by_room.get(nroom, []):
            kssj = (sr.get("kssj") or "")[11:16]
            jssj = (sr.get("jssj") or "")[11:16]
            if kssj and jssj and kssj <= hm <= jssj and sr.get("jxbjh") and sr.get("jc"):
                r_copy = dict(r)
                r_copy["period"] = str(sr.get("jc")).split("-")[0]
                r_copy["jxbjh"] = sr.get("jxbjh")
                r_copy["courseId"] = r.get("courseId") or sr.get("kch") or sr.get("id") or ""
                r_copy["courseName"] = r.get("courseName") or sr.get("kcmc") or ""
                r_copy["teacherId"] = r.get("teacherId") or sr.get("jgh") or ""
                r_copy["teacherName"] = r.get("teacherName") or sr.get("xm") or ""
                r_copy["college"] = r.get("college") or sr.get("yxmc") or ""
                scheduled_rows.append(r_copy)
                matched = True
                break
        if not matched and r.get("status") == "ok" and isinstance(r.get("present"), (int, float)) and int(r.get("present")) > 0:
            p_num = _infer_period_from_hm(hm)
            if p_num is not None:
                r_copy = dict(r)
                r_copy["period"] = p_num
                r_copy["jxbjh"] = ""
                unscheduled_rows.append(r_copy)
    return scheduled_rows, unscheduled_rows


def sync_date(con, args, date):
    path = os.path.join(args.jsonl_dir, "%s.jsonl" % date)
    rows = load_rows(path)
    if not rows:
        print("[sync] %s：没有 jsonl" % date)
        return 0, 0
    alias = load_alias(args.root)
    cache_path = os.path.join(args.cache, "schedule-%s.json" % date)
    per, unsched = _match_schedule_for_unlinked(rows, cache_path, date, alias)
    sched_keys = set()
    for r in per:
        s = to_sample(r)
        sched_keys.add((s["date"], s["period"], s["room"]))
        att_db.add_period_sample(con, s["date"], s["period"], s["room"], True, s["jxbjh"], s["status"],
                                 s["counts"], s["present"], s["stable"], s["det_score"], s["snap"],
                                 s["sampled_at"], model=s["model"])
    for r in unsched:
        s = to_sample(r)
        if (s["date"], s["period"], s["room"]) in sched_keys:
            continue
        att_db.add_period_sample(con, s["date"], s["period"], s["room"], False, None, s["status"],
                                 s["counts"], s["present"], s["stable"], s["det_score"], s["snap"],
                                 s["sampled_at"], model=s["model"])
    con.commit()
    written, degraded, purged = att_db.merge_day(con, date)
    enriched = enrich_sessions(con, date, per)
    cov = coverage(con, date)
    pct = (100.0 * cov["withCourse"] / cov["sessions"]) if cov["sessions"] else 0.0
    print("[sync] %s：jsonl %d 条 → 节记录 %d 条；合并课次 %d（partial/failed %d，孤儿 %d）；补课程信息 %d"
          % (date, len(rows), len(per), written, degraded, purged, enriched))
    print("[sync] %s：课次 %d，有课程 %d（%.1f%%），有学院 %d"
          % (date, cov["sessions"], cov["withCourse"], pct, cov["withCollege"]))
    return len(per), written


def main(argv=None):
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    ap = argparse.ArgumentParser(description="节记录同步 / 采样计划（R2）")
    ap.add_argument("--root", default=os.environ.get("ATT_ROOT", ROOT), help="工程根目录（默认脚本所在仓库）")
    ap.add_argument("--db", default="")
    ap.add_argument("--jsonl-dir", default="")
    ap.add_argument("--cache", default="")
    ap.add_argument("--date", default=today())
    ap.add_argument("--all", action="store_true", help="同步目录下所有 <date>.jsonl")
    ap.add_argument("--sync", action="store_true", help="jsonl → period_sample")
    ap.add_argument("--merge", action="store_true", help="合并成 session")
    ap.add_argument("--plan", action="store_true", help="生成当天采样计划并报缺口")
    ap.add_argument("--periods", action="store_true", help="生成 11 节作息表 periods.json")
    ap.add_argument("--offset", type=int, default=10, help="开课后多少分钟算「已到点」（与 worker 的 --offset-min 一致）")
    a = ap.parse_args(argv)
    a.db = a.db or os.path.join(a.root, "data", "attendance", "attendance.db")
    a.jsonl_dir = a.jsonl_dir or os.path.join(a.root, "data", "attendance")
    a.cache = a.cache or os.path.join(a.root, "data", "cache")

    if a.plan:
        return cmd_plan(a)
    if a.periods:
        return cmd_periods(a)

    con = att_db.connect(a.db)
    att_db.init_db(con)
    try:
        if a.all:
            days = sorted(f[:-6] for f in os.listdir(a.jsonl_dir)
                          if f.endswith(".jsonl") and len(f) == 16 and f[:2] == "20")
            if not days:
                print("[sync] %s 下没有 <date>.jsonl" % a.jsonl_dir)
                return 1
            for d in days:
                sync_date(con, a, d)
        elif a.sync or a.merge:
            if a.sync:
                sync_date(con, a, a.date)
            elif a.merge:
                w, d, p = att_db.merge_day(con, a.date)
                print("[merge] %s：写 %d 个课次（partial/failed %d，孤儿 %d）" % (a.date, w, d, p))
        s = att_db.stats(con)
        print("[stats] " + " · ".join("%s=%s" % (k, v) for k, v in s.items()))
        if a.sync or a.merge or a.all:
            sm = att_db.summary(con)
            rate = "—" if sm["rate"] is None else "%.2f%%" % (sm["rate"] * 100)
            print("[sum] 出勤率 %s（实到 %d / 应到 %d，计入 %d/%d 课次）"
                  % (rate, sm["presentSum"], sm["expectedSum"], sm["sessionsCounted"], sm["sessionsTotal"]))
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
