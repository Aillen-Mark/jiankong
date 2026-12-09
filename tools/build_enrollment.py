#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""应到人数（分母）基准构建 —— 把「缺勤 N 人 / 共 M 人」算出来的前提。

问题
----
计数给出的是「实到多少人」，要算缺勤就必须知道「应到多少人」。
服务器上 seat 表已经有 36 间改造教室的座位数，但 enrollment 表是空的，
112 个课次的 expected 全为 NULL —— 于是出勤率一条都算不出来。

两种分母来源，口径必须分清
--------------------------
  1. 座位数（seat）—— 教室的物理容量
     口径：**座位数是上限，不是实到人数**。按座位算缺勤，
     会把「这个班本来就没坐满」误判成缺勤。所以座位数只能当**校验上限**，
     用来发现「实到人数 > 座位数」的异常（说明数多了），不能直接当分母。

  2. 选课人数（enrollment）—— 这门课这个班实际有多少人
     口径：这才是出勤率真正的分母。它来自教务系统的选课名单，
     目前项目里没有这个接口，只能先人工导入。

本工具能做什么
--------------
  · 从课表把「课程 × 班级」的应到人数**汇总成一张基准表**
  · 支持从导入的选课名单（CSV/JSON）覆盖
  · 支持用「座位数」给出一个**保守上限**，标记为 source=seat_upper
  · 支持用**历史观测最高实到人数**做兜底推断，标记为 source=observed_max
    （这是推断值，不是真值，界面上必须标出来）
  · 生成一份「缺分母清单」，告诉使用方还差哪些课的数据

用法
----
  # 1. 从课表生成基准（不含任何真实人数，只是把课次清单列出来）
  python tools/build_enrollment.py --root /opt/reid-web --dry-run

  # 2. 导入教务选课名单（CSV: jxbjh,expected 或 课程号,班级,人数）
  python tools/build_enrollment.py --root /opt/reid-web --import roster.csv

  # 3. 用历史观测值兜底（把没导入的课次按最高实到人数填上）
  python tools/build_enrollment.py --root /opt/reid-web --fill-observed

  # 4. 看还缺哪些课
  python tools/build_enrollment.py --root /opt/reid-web --report
"""
import argparse
import csv
import datetime
import io
import json
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

XNXQH = os.environ.get("XNXQH", "2026-2027-1")


def db_path(root, db=None):
    if db:
        return db
    return os.path.join(root, "data", "attendance", "attendance.db")


def connect(root, readonly=False, db=None):
    path = db_path(root, db)
    d = os.path.dirname(path)
    if not readonly and d and not os.path.isdir(d):
        os.makedirs(d)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


# ---------------------------------------------------------------- 课表维度

def course_class_index(root):
    """从课表缓存建立「课程号 × 班级号」的清单。

    课表接口的字段对应关系：
      kch  -> 课程号        bjh  -> 班级号（逗号分隔的多个）
      kcmc -> 课程名        bjmc -> 班级名（逗号分隔的多个）
      yxmc -> 学院
    """
    cache = os.path.join(root, "data", "cache")
    if not os.path.isdir(cache):
        return {}
    idx = {}
    for fn in sorted(os.listdir(cache)):
        if not (fn.startswith("schedule-") and fn.endswith(".json")):
            continue
        obj = load_json(os.path.join(cache, fn)) or {}
        for r in obj.get("rows") or []:
            kch = (r.get("kch") or "").strip()
            bjh_raw = (r.get("bjh") or "").strip()
            bjmc_raw = (r.get("bjmc") or "").strip()
            if not kch:
                continue
            bjh = [x.strip() for x in bjh_raw.split(",") if x.strip()]
            bjmc = [x.strip() for x in bjmc_raw.split(",") if x.strip()]
            for i, b in enumerate(bjh):
                key = (kch, b)
                e = idx.setdefault(key, {
                    "jxbjh": "%s|%s" % (kch, b),
                    "courseId": kch,
                    "courseName": (r.get("kcmc") or "").strip(),
                    "classNo": b,
                    "className": bjmc[i] if i < len(bjmc) else b,
                    "college": (r.get("yxmc") or "").strip(),
                    "rooms": set(),
                    "sessions": 0,
                })
                e["rooms"].add((r.get("jsbh") or "").strip())
                e["sessions"] += 1
    for e in idx.values():
        e["rooms"] = sorted(x for x in e["rooms"] if x)
    return idx


# ---------------------------------------------------------------- 座位上限

def seat_upper(root):
    """教室座位数（作为实到人数的物理上限）。"""
    seats = load_json(os.path.join(root, "data", "seat-counts.json"), {}) or {}
    out = {}
    for k, v in seats.items():
        if isinstance(v, dict):
            v = v.get("seats")
        try:
            if v:
                out[k.strip()] = int(v)
        except Exception:  # noqa: BLE001
            continue
    return out


# ---------------------------------------------------------------- 导入名单

def parse_roster_csv(text):
    """解析选课名单 CSV。

    支持两种格式：
      1) jxbjh,expected —— 直接对应 enrollment 表的键
      2) 课程号,班级号,人数 —— 更接近教务系统的导出
    返回 [{jxbjh, expected, source, courseId, classNo}]
    """
    out = []
    reader = csv.reader(io.StringIO(text))
    header = None
    for row in reader:
        if not row or not any((c or "").strip() for c in row):
            continue
        cells = [(c or "").strip() for c in row]
        if header is None:
            low = [c.lower() for c in cells]
            if any("expected" in c or "人数" in c or "应到" in c for c in cells):
                header = low
                continue
            header = []
        # 找人数列
        n = None
        for c in cells:
            try:
                if c and c.replace(".", "").isdigit() and int(c) > 0:
                    n = int(c)
                    break
            except Exception:  # noqa: BLE001
                continue
        if n is None:
            continue
        if len(cells) >= 2 and "|" in cells[0]:
            jxbjh = cells[0]
            course = jxbjh.split("|")[0]
            klass = jxbjh.split("|")[1] if "|" in jxbjh else ""
        elif len(cells) >= 3:
            course, klass = cells[0], cells[1]
            jxbjh = "%s|%s" % (course, klass)
        elif len(cells) >= 2:
            jxbjh = cells[0]
            course = jxbjh.split("|")[0] if "|" in jxbjh else ""
            klass = jxbjh.split("|")[1] if "|" in jxbjh else ""
        else:
            continue
        out.append({"jxbjh": jxbjh, "expected": n,
                    "source": "roster_csv",
                    "courseId": course, "classNo": klass})
    return out


def import_enrollment(con, items, source="roster_csv"):
    n = 0
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for it in items:
        j = (it.get("jxbjh") or "").strip()
        e = it.get("expected")
        if not j or not e or int(e) <= 0:
            continue
        con.execute(
            "INSERT OR REPLACE INTO enrollment(jxbjh,xnxqh,expected,source,imported_at)"
            " VALUES(?,?,?,?,?)",
            (j, it.get("xnxqh") or XNXQH, int(e), it.get("source") or source, now))
        n += 1
    con.commit()
    return n


# ---------------------------------------------------------------- 观测兜底

def observed_max(con):
    """每个 (room, jxbjh) 历史上观测到的最高实到人数。

    这是**推断值**：一个课次最高只来了这么多人，说明这门课这个班
    实际注册人数大概就是这个量级（多数课总有人请假）。
    但它系统性地偏低（请假高峰时会偏低更多），所以只能标为
    source=observed_max，界面上要明确标成「推断」，不能当成真值用。
    """
    rows = con.execute(
        "SELECT room, jxbjh, MAX(COALESCE(present_corrected, present)) m, COUNT(*) n"
        " FROM session WHERE status='ok' AND present IS NOT NULL"
        " GROUP BY room, jxbjh").fetchall()
    return {(r["room"], r["jxbjh"]): (r["m"], r["n"]) for r in rows}


def fill_observed(con, root):
    """用观测最高值给还没有分母的 session 兜底。

    兜底的来源标记为 observed_max，并且**不回填 enrollment 表**
    （那是真值表，不该塞推断值），只填 session.expected 并标 expected_source。
    """
    obs = observed_max(con)
    seats = seat_upper(root)
    filled = 0
    still_missing = 0
    rows = con.execute(
        "SELECT id, room, jxbjh, expected FROM session WHERE expected IS NULL").fetchall()
    for r in rows:
        key = (r["room"], r["jxbjh"])
        val = None
        src = None
        if key in obs:
            m, n = obs[key]
            if n >= 2 and m:      # 只看过一次课就下结论太草率
                val, src = m, "observed_max"
        if val is None:
            # 再退一步：用座位数当上限（明确标记为上限而非分母）
            s = seats.get((r["room"] or "").strip())
            if s:
                val, src = s, "seat_upper"
        if val:
            con.execute("UPDATE session SET expected=?, expected_source=? WHERE id=?",
                        (int(val), src, r["id"]))
            filled += 1
        else:
            still_missing += 1
    con.commit()
    return filled, still_missing


def backfill_expected(con):
    """session.expected <- enrollment（按 jxbjh 的 course|class 形式）。"""
    rows = con.execute("SELECT id,jxbjh,expected FROM session WHERE expected IS NULL").fetchall()
    filled = 0
    missing = 0
    for r in rows:
        jxbjh = (r["jxbjh"] or "")
        e = con.execute("SELECT expected,source FROM enrollment WHERE jxbjh=?",
                        (jxbjh,)).fetchone()
        if not e:
            # session 的 jxbjh 是教务的「教学班号」，与 course|class 可能不同，
            # 退而用「本课次所在教室的座位数」之外没有可靠来源，只能标缺
            missing += 1
            continue
        if e["expected"]:
            con.execute("UPDATE session SET expected=?, expected_source=? WHERE id=?",
                        (int(e["expected"]), e["source"] or "enrollment", r["id"]))
            filled += 1
    con.commit()
    return filled, missing


# ---------------------------------------------------------------- 报告

def report(root, con):
    """生成「缺分母清单」：哪些课还差人数，以及差在哪。"""
    idx = course_class_index(root)
    seats = seat_upper(root)
    sess = con.execute(
        "SELECT jxbjh, room, COUNT(*) n, MAX(present) mp,"
        " SUM(CASE WHEN expected IS NOT NULL THEN 1 ELSE 0 END) with_exp"
        " FROM session GROUP BY jxbjh, room").fetchall()

    need = []
    have = 0
    for r in sess:
        if r["with_exp"]:
            have += 1
            continue
        need.append({
            "jxbjh": r["jxbjh"],
            "room": r["room"],
            "sessions": r["n"],
            "maxObserved": r["mp"],
            "seatUpper": seats.get((r["room"] or "").strip()),
        })
    need.sort(key=lambda x: -x["sessions"])

    # 课程号 × 班级 的维度（更贴近教务选课名单的粒度）
    courses = []
    for (kch, b), e in idx.items():
        courses.append({
            "courseId": kch,
            "courseName": e["courseName"],
            "classNo": b,
            "className": e["className"],
            "college": e["college"],
            "rooms": e["rooms"],
            "sessions": e["sessions"],
        })
    courses.sort(key=lambda x: -x["sessions"])

    return {
        "sessionsWithExpected": have,
        "sessionsMissing": len(need),
        "missingList": need,
        "courseClassIndex": courses,
        "seatRooms": len(seats),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=ROOT)
    ap.add_argument("--db", default="", help="直接指定数据库文件路径（调试/离线用）")
    ap.add_argument("--import", dest="import_path", default="", help="导入选课名单 CSV/JSON")
    ap.add_argument("--fill-observed", action="store_true", help="用历史观测最高值兜底")
    ap.add_argument("--backfill", action="store_true", help="用 enrollment 表回填 session")
    ap.add_argument("--report", action="store_true", help="打印缺分母清单")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--out", default="", help="把课程×班级清单导出为 JSON")
    args = ap.parse_args()

    con = connect(args.root, db=args.db or None)
    if con is None:
        print("找不到数据库: %s" % db_path(args.root, args.db))
        return 1

    if args.import_path:
        path = args.import_path
        if path.endswith(".json"):
            data = load_json(path, {})
            items = ([{"jxbjh": k, "expected": v} for k, v in data.items()]
                     if isinstance(data, dict) else data)
        else:
            with open(path, encoding="utf-8") as f:
                items = parse_roster_csv(f.read())
        if args.dry_run:
            print("解析到 %d 条，未写入（dry-run）" % len(items))
            for it in items[:10]:
                print("  %s -> %s" % (it["jxbjh"], it["expected"]))
        else:
            n = import_enrollment(con, items)
            print("导入 %d 条选课人数" % n)

    if args.backfill:
        filled, missing = backfill_expected(con)
        print("回填 session：填了 %d 条，仍缺 %d 条" % (filled, missing))

    if args.fill_observed:
        filled, missing = fill_observed(con, args.root)
        print("观测兜底：填了 %d 条，仍缺 %d 条" % (filled, missing))

    if args.report or args.out:
        rep = report(args.root, con)
        print()
        print("=== 应到人数覆盖情况 ===")
        print("已有分母的课次：%d" % rep["sessionsWithExpected"])
        print("缺分母的课次：  %d" % rep["sessionsMissing"])
        print("座位数覆盖教室：%d 间" % rep["seatRooms"])
        if rep["missingList"]:
            print()
            print("缺口最大的课（教学班号 / 教室 / 课次 / 历史最高实到 / 座位上限）：")
            for m in rep["missingList"][:15]:
                print("  %-24s %-14s %3d 次  最高 %-4s 座位 %-5s" % (
                    m["jxbjh"][:24], m["room"][:14], m["sessions"],
                    m["maxObserved"], m["seatUpper"]))
        if args.out:
            with open(args.out, "w", encoding="utf-8") as f:
                json.dump(rep, f, ensure_ascii=False, indent=1)
            print()
            print("已导出 %s" % args.out)

    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
