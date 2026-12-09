#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全校课表与选课人数同步工具（接入研究生 SYYJSXSKB 与教务本科 JWXSKB/XNXQ）。

功能
----
1. 从研究生课表接口（getREST_SYYJSXSKB）全量拉取选课明细：
   按 PKBH 聚合，以「DISTINCT XH 学号去重数」作为真实选课人数（规避视图里 XDRS
   偶发固定为 55 的问题），保留 KRL（客容量）、BJMC、KXH、ZGH、学院、周次/节次。
2. 从教务学生课表有参接口（/REST/JWXSKB/XNXQ）按学年学期断点续传拉取全量选课明细：
   按 XKKH（选课号）聚合，计算「DISTINCT XH 学号去重数」作为真实选课应到人数，
   整理上课地点（SKDD）、星期、节次、周次、任课教师（RKJSGH）、上课班级（SKBJ）。
3. 自动关联《电子班牌_课表信息表》（schedule-*.json）和 attendance.db（session 表）：
   - 研究生课程：PKBH == jxbjh（100% 精确主键对齐）
   - 本科课程：按 (KCDM + 班级集合) -> (KCDM + 教室 + 教师 + 星期 + 节次) ->
     (KCDM + 教室 + 教师) -> (课程名 + 教室 + 教师) 多级匹配将 32 位 jxbjh
     绑定到唯一 XKKH 与精确选课人数。
4. 生成 data/enrollment.json，并直接导入 data/attendance/attendance.db 的
   enrollment 表及回填 session.expected。

用法
----
  python tools/sync_academic_data.py --root . --step all --xn 2026-2027 --xq 1
  python tools/sync_academic_data.py --root . --step grad --match
  python tools/sync_academic_data.py --root . --step ug --workers 3 --match
  python tools/sync_academic_data.py --root . --step match
"""
import argparse
import collections
import concurrent.futures
import datetime as dt
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

from _secrets import secret  # noqa: E402
from room_util import canon_room  # noqa: E402
import att_db  # noqa: E402

PAGE_SIZE = 1000
_PRINT_LOCK = threading.Lock()


def log(msg):
    with _PRINT_LOCK:
        print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def atomic_json(path, obj):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp.%d" % threading.get_ident()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def api_post(url, headers, payload, timeout=45, retries=4):
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as r:
                obj = json.loads(r.read().decode("utf-8"))
            if str(obj.get("status")) not in ("200", "0"):
                raise RuntimeError("API status=%s msg=%s" % (obj.get("status"), obj.get("msg")))
            return obj
        except Exception as e:
            last_err = e
            wait = min(15.0, 1.5 * (2 ** attempt))
            time.sleep(wait)
    raise RuntimeError("POST %s failed after %d tries: %s" % (url, retries, last_err))


def kb_headers():
    return {
        "applyId": secret("KB_APPLY_ID"),
        "secretKey": secret("KB_SECRET_KEY"),
        "Content-Type": "application/json",
    }


def parse_jc_set(jc_str):
    """'1-4,9-10' / '3' -> {1,2,3,4,9,10}"""
    out = set()
    for part in str(jc_str or "").replace("，", ",").split(","):
        part = part.strip()
        if not part or part == "无":
            continue
        m = re.match(r"^(\d+)-(\d+)$", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a <= b and (b - a) <= 20:
                for k in range(a, b + 1):
                    out.add(str(k))
        elif part.isdigit():
            out.add(str(int(part)))
    return out


# ---------------------------------------------------------------- 1. 研究生课表 (SYYJSXSKB)

def sync_grad(root, workers=2, force=False):
    url = secret("GRAD_KB_API")
    if not url:
        raise RuntimeError("缺少 GRAD_KB_API（在 local_secrets.json 或环境变量中配置）")
    hdr = kb_headers()
    adir = os.path.join(root, "data", "academic")
    pages_dir = os.path.join(adir, "grad_pages")
    os.makedirs(pages_dir, exist_ok=True)
    out_path = os.path.join(adir, "grad_courses.json")

    first = api_post(url, hdr, {
        "page": 1, "pagesize": PAGE_SIZE,
        "order": {"PKBH": "ASC", "XH": "ASC", "XQ": "ASC", "KSJC": "ASC"},
    })
    total = int(first.get("total") or 0)
    rows1 = (first.get("data") or {}).get("Rows") or []
    atomic_json(os.path.join(pages_dir, "p0001.json"), rows1)
    n_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    log("[grad] total=%d rows, pages=%d (workers=%d)" % (total, n_pages, workers))

    todo = []
    for pg in range(2, n_pages + 1):
        pfile = os.path.join(pages_dir, "p%04d.json" % pg)
        if not force and os.path.isfile(pfile):
            continue
        todo.append(pg)

    def fetch_page(pg):
        pfile = os.path.join(pages_dir, "p%04d.json" % pg)
        d = api_post(url, hdr, {
            "page": pg, "pagesize": PAGE_SIZE,
            "order": {"PKBH": "ASC", "XH": "ASC", "XQ": "ASC", "KSJC": "ASC"},
        })
        rows = (d.get("data") or {}).get("Rows") or []
        atomic_json(pfile, rows)
        return pg, len(rows)

    if todo:
        done = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            for pg, cnt in ex.map(fetch_page, todo):
                done += 1
                if done % 5 == 0 or done == len(todo):
                    log("[grad] fetched %d/%d missing pages (last p%04d=%d)" % (done, len(todo), pg, cnt))

    # 聚合 PKBH
    agg = {}
    xhs = collections.defaultdict(set)
    slots = collections.defaultdict(set)
    raw_count = 0
    for pg in range(1, n_pages + 1):
        pfile = os.path.join(pages_dir, "p%04d.json" % pg)
        rows = load_json(pfile, []) or []
        raw_count += len(rows)
        for r in rows:
            pkbh = str(r.get("PKBH") or r.get("BJDM") or "").strip()
            if not pkbh:
                continue
            xh = str(r.get("XH") or "").strip()
            if xh:
                xhs[pkbh].add(xh)
            slots[pkbh].add((
                str(r.get("XQ") or "").strip(),
                str(r.get("KSJC") or "").strip(),
                str(r.get("JSJC") or "").strip(),
                str(r.get("QSZ") or "").strip(),
                str(r.get("ZZZ") or "").strip(),
            ))
            if pkbh not in agg:
                krl = None
                try:
                    krl = int(float(r.get("KRL"))) if r.get("KRL") else None
                except Exception:
                    krl = None
                xdrs = None
                try:
                    xdrs = int(float(r.get("XDRS"))) if r.get("XDRS") else None
                except Exception:
                    xdrs = None
                agg[pkbh] = {
                    "pkbh": pkbh,
                    "xnxqh": "%s-%s" % (r.get("KKXND") or "", r.get("KKXQM") or ""),
                    "courseId": str(r.get("KXH") or "").strip(),
                    "bjmc": str(r.get("BJMC") or "").strip(),
                    "college": str(r.get("KCKSYXDM") or "").strip(),
                    "teacherId": str(r.get("ZGH") or "").strip(),
                    "krl": krl,
                    "xdrsView": xdrs,
                }

    courses = {}
    for pkbh, info in agg.items():
        n_stu = len(xhs[pkbh])
        info["expected"] = n_stu if n_stu > 0 else info.get("xdrsView")
        info["studentCount"] = n_stu
        info["slots"] = [
            {"xq": s[0], "ksjc": s[1], "jsjc": s[2], "qsz": s[3], "zzz": s[4]}
            for s in sorted(slots[pkbh])
        ]
        courses[pkbh] = info

    out = {
        "generatedAt": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": "getREST_SYYJSXSKB",
        "apiTotal": total,
        "rowsRead": raw_count,
        "courseCount": len(courses),
        "courses": courses,
    }
    atomic_json(out_path, out)
    log("[grad] saved %s: %d courses from %d rows (apiTotal=%d)" % (out_path, len(courses), raw_count, total))
    return out


# ---------------------------------------------------------------- 2. 本科课表 (JWXSKB/XNXQ)

def sync_ug(root, xn="2026-2027", xq="1", workers=3, force=False, aggregate_only=False):
    url = secret("UG_KB_API")
    if not url:
        raise RuntimeError("缺少 UG_KB_API（在 local_secrets.json 或环境变量中配置）")
    hdr = kb_headers()
    adir = os.path.join(root, "data", "academic")
    tag = "%s-%s" % (xn, xq)
    pages_dir = os.path.join(adir, "ug_pages_%s" % tag)
    os.makedirs(pages_dir, exist_ok=True)
    out_path = os.path.join(adir, "ug_courses_%s.json" % tag)

    order = {"XKKH": "ASC", "XH": "ASC", "XQJ": "ASC", "JC": "ASC"}
    meta_file = os.path.join(pages_dir, "_meta.json")
    meta = load_json(meta_file, {}) if not force else {}

    if not aggregate_only:
        p1_file = os.path.join(pages_dir, "p0001.json")
        if force or not os.path.isfile(p1_file) or not meta.get("total"):
            first = api_post(url, hdr, {
                "page": 1, "pagesize": PAGE_SIZE, "order": order,
                "params": {"xn": xn, "xq": xq},
            })
            total = int(first.get("total") or 0)
            rows1 = (first.get("data") or {}).get("Rows") or []
            atomic_json(p1_file, rows1)
            n_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
            meta = {"xn": xn, "xq": xq, "total": total, "pages": n_pages, "pageSize": PAGE_SIZE}
            atomic_json(meta_file, meta)
        else:
            total = int(meta["total"])
            n_pages = int(meta["pages"])
        log("[ug %s] total=%d rows, pages=%d (workers=%d)" % (tag, total, n_pages, workers))

        todo = []
        for pg in range(2, n_pages + 1):
            pfile = os.path.join(pages_dir, "p%04d.json" % pg)
            if not force and os.path.isfile(pfile):
                continue
            todo.append(pg)

        if todo:
            log("[ug %s] %d pages remaining to fetch (already cached: %d)" % (tag, len(todo), n_pages - len(todo)))

            def fetch_page(pg):
                pfile = os.path.join(pages_dir, "p%04d.json" % pg)
                d = api_post(url, hdr, {
                    "page": pg, "pagesize": PAGE_SIZE, "order": order,
                    "params": {"xn": xn, "xq": xq},
                })
                rows = (d.get("data") or {}).get("Rows") or []
                atomic_json(pfile, rows)
                return pg, len(rows)

            done = 0
            t0 = time.time()
            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
                for pg, cnt in ex.map(fetch_page, todo):
                    done += 1
                    if done % 20 == 0 or done == len(todo):
                        el = max(0.1, time.time() - t0)
                        eta = (len(todo) - done) * (el / done)
                        log("[ug %s] fetched %d/%d pages (%.1f/s, ETA %.0fs, last p%04d=%d)" % (
                            tag, done, len(todo), done / el, eta, pg, cnt))
    else:
        total = int(meta.get("total") or 0)
        n_pages = int(meta.get("pages") or 0)

    # 聚合 XKKH
    existing_pages = sorted(fn for fn in os.listdir(pages_dir) if fn.startswith("p") and fn.endswith(".json"))
    agg = {}
    xhs = collections.defaultdict(set)
    slots = collections.defaultdict(set)
    teachers = collections.defaultdict(set)
    rooms = collections.defaultdict(set)
    crooms = collections.defaultdict(set)
    classes = collections.defaultdict(set)
    raw_count = 0
    for fn in existing_pages:
        rows = load_json(os.path.join(pages_dir, fn), []) or []
        raw_count += len(rows)
        for r in rows:
            xkkh = str(r.get("XKKH") or "").strip()
            if not xkkh:
                continue
            xh = str(r.get("XH") or "").strip()
            if xh:
                xhs[xkkh].add(xh)
            skdd = str(r.get("SKDD") or "").strip()
            if skdd:
                rooms[xkkh].add(skdd)
                cr = canon_room(skdd)
                if cr:
                    crooms[xkkh].add(cr)
            for t in str(r.get("RKJSGH") or "").replace(";", ",").split(","):
                t = t.strip()
                if t:
                    teachers[xkkh].add(t)
            for bj in str(r.get("SKBJ") or "").replace(",", ";").split(";"):
                bj = bj.strip()
                if bj:
                    classes[xkkh].add(bj)
            slots[xkkh].add((
                skdd,
                str(r.get("XQJ") or "").strip(),
                str(r.get("JC") or "").strip(),
                str(r.get("ZC") or "").strip(),
                str(r.get("DSZ") or "").strip(),
            ))
            if xkkh not in agg:
                agg[xkkh] = {
                    "xkkh": xkkh,
                    "xnxqh": tag,
                    "courseId": str(r.get("KCDM") or "").strip(),
                    "courseName": str(r.get("KCMC") or "").strip(),
                }

    courses = {}
    for xkkh, info in agg.items():
        n_stu = len(xhs[xkkh])
        info["expected"] = n_stu
        info["studentCount"] = n_stu
        info["teachers"] = sorted(teachers[xkkh])
        info["rooms"] = sorted(rooms[xkkh])
        info["canonRooms"] = sorted(crooms[xkkh])
        info["classes"] = sorted(classes[xkkh])
        info["slots"] = [
            {"skdd": s[0], "canonRoom": canon_room(s[0]), "xqj": s[1], "jc": s[2], "zc": s[3], "dsz": s[4]}
            for s in sorted(slots[xkkh])
        ]
        courses[xkkh] = info

    out = {
        "generatedAt": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": "REST/JWXSKB/XNXQ",
        "xnxqh": tag,
        "apiTotal": total,
        "pagesCached": len(existing_pages),
        "pagesTotal": n_pages,
        "complete": (n_pages > 0 and len(existing_pages) >= n_pages),
        "rowsRead": raw_count,
        "courseCount": len(courses),
        "courses": courses,
    }
    atomic_json(out_path, out)
    log("[ug %s] saved %s: %d courses from %d/%d pages (%d rows)" % (
        tag, out_path, len(courses), len(existing_pages), n_pages, raw_count))
    return out


# ---------------------------------------------------------------- 3. 关联匹配与回填

def match_and_backfill(root, xn="2026-2027", xq="1"):
    tag = "%s-%s" % (xn, xq)
    adir = os.path.join(root, "data", "academic")
    grad = load_json(os.path.join(adir, "grad_courses.json"), {}) or {}
    ug = load_json(os.path.join(adir, "ug_courses_%s.json" % tag), {}) or {}
    grad_courses = grad.get("courses") or {}
    ug_courses = ug.get("courses") or {}

    # 建本科索引便于快速匹配 ROSTER jxbjh
    idx_kcdm_cls = {}            # (kcdm, tuple(sorted(classes))) -> [xkkh]
    idx_kcdm_room_t = collections.defaultdict(list)   # (kcdm, croom, jgh) -> [course]
    idx_kcdm_room = collections.defaultdict(list)     # (kcdm, croom) -> [course]
    idx_name_room_t = collections.defaultdict(list)   # (kcmc, croom, t) -> [course]
    idx_name_room = collections.defaultdict(list)     # (kcmc, croom) -> [course]

    for c in ug_courses.values():
        kcdm = c.get("courseId") or ""
        kcmc = c.get("courseName") or ""
        cls_key = tuple(sorted(c.get("classes") or []))
        if kcdm and cls_key:
            idx_kcdm_cls[(kcdm, cls_key)] = c
        for rm in (c.get("canonRooms") or []):
            if kcdm:
                idx_kcdm_room[(kcdm, rm)].append(c)
                for t in (c.get("teachers") or []):
                    idx_kcdm_room_t[(kcdm, rm, t)].append(c)
            if kcmc:
                idx_name_room[(kcmc, rm)].append(c)

    # 收集本地已知的所有教学班元信息：来自 cache/schedule-*.json + attendance.db session
    roster_meta = {}  # jxbjh -> {courseId, courseName, rooms, teachers, classes, periods, weekdays, catalog}
    cache_dir = os.path.join(root, "data", "cache")
    if os.path.isdir(cache_dir):
        for fn in sorted(os.listdir(cache_dir)):
            if not (fn.startswith("schedule-") and fn.endswith(".json")):
                continue
            rows = (load_json(os.path.join(cache_dir, fn), {}) or {}).get("rows") or []
            for r in rows:
                jx = str(r.get("jxbjh") or "").strip()
                if not jx:
                    continue
                m = roster_meta.setdefault(jx, {
                    "jxbjh": jx,
                    "courseId": str(r.get("kch") or "").strip(),
                    "courseName": str(r.get("kcmc") or "").strip(),
                    "catalog": str(r.get("catalog") or "").strip(),
                    "teachers": set(),
                    "teacherNames": set(),
                    "rooms": set(),
                    "classes": set(),
                    "weekdays": set(),
                    "periods": set(),
                })
                if r.get("jgh"):
                    m["teachers"].add(str(r["jgh"]).strip())
                if r.get("xm"):
                    m["teacherNames"].add(str(r["xm"]).strip())
                rn = (r.get("jsmc") or r.get("jsbh") or "").strip()
                if rn:
                    m["rooms"].add(canon_room(rn))
                for b in str(r.get("bjh") or "").split(","):
                    if b.strip():
                        m["classes"].add(b.strip())
                if r.get("xqj"):
                    m["weekdays"].add(str(r["xqj"]).strip())
                if r.get("jc"):
                    m["periods"].add(str(r["jc"]).strip())

    # 补上 semester-schedule-rooms.json 里的 jxbjh
    ssr = load_json(os.path.join(root, "data", "semester-schedule-rooms.json"), {}) or {}
    if isinstance(ssr, dict):
        for rows in ssr.values():
            for r in (rows or []):
                jx = str(r.get("jxbjh") or "").strip()
                if not jx or jx in roster_meta:
                    continue
                roster_meta[jx] = {
                    "jxbjh": jx,
                    "courseId": str(r.get("kch") or "").strip(),
                    "courseName": str(r.get("kcmc") or "").strip(),
                    "catalog": str(r.get("catalog") or "").strip(),
                    "teachers": {str(r.get("jgh") or "").strip()} - {""},
                    "teacherNames": {str(r.get("xm") or "").strip()} - {""},
                    "rooms": {canon_room(r.get("jsmc") or r.get("jsbh") or "")} - {""},
                    "classes": {b.strip() for b in str(r.get("bjh") or "").split(",") if b.strip()},
                    "weekdays": {str(r.get("xqj") or "").strip()} - {""},
                    "periods": {str(r.get("jc") or "").strip()} - {""},
                }

    # 补上 attendance.db session 表里已有但不在上述缓存的 jxbjh
    db_path = att_db.attendance_db_path(root)
    if os.path.isfile(db_path):
        con = att_db.connect(db_path)
        for sr in con.execute(
            "SELECT jxbjh, MAX(course_id) cid, MAX(course_name) cname, MAX(teacher_id) tid,"
            " MAX(teacher_name) tname, MAX(room) room, GROUP_CONCAT(DISTINCT period_from) ps"
            " FROM session WHERE jxbjh IS NOT NULL AND jxbjh<>'' GROUP BY jxbjh"
        ):
            jx = str(sr["jxbjh"]).strip()
            m = roster_meta.setdefault(jx, {
                "jxbjh": jx,
                "courseId": "", "courseName": "", "catalog": "",
                "teachers": set(), "teacherNames": set(), "rooms": set(),
                "classes": set(), "weekdays": set(), "periods": set(),
            })
            if not m["courseId"] and sr["cid"]:
                m["courseId"] = sr["cid"]
            if not m["courseName"] and sr["cname"]:
                m["courseName"] = sr["cname"]
            if sr["tid"]:
                m["teachers"].add(sr["tid"])
            if sr["tname"]:
                m["teacherNames"].add(sr["tname"])
            if sr["room"]:
                m["rooms"].add(canon_room(sr["room"]))
        con.close()

    def score_ug_cand(cand, meta):
        sc = 0
        # weekday + period match
        for sl in cand.get("slots") or []:
            jset = parse_jc_set(sl.get("jc"))
            if sl.get("xqj") in meta["weekdays"] and (meta["periods"] & jset):
                sc += 20
            elif sl.get("xqj") in meta["weekdays"]:
                sc += 6
            if sl.get("canonRoom") in meta["rooms"]:
                sc += 8
        # class overlap
        ov = len(set(cand.get("classes") or []) & meta["classes"])
        sc += ov * 10
        # teacher overlap
        if set(cand.get("teachers") or []) & meta["teachers"]:
            sc += 15
        return sc

    by_jxb = {}
    match_stats = collections.Counter()

    # A. 先把所有研究生 PKBH 直接写入（哪怕当前本地还没采到它）
    for pkbh, gc in grad_courses.items():
        if gc.get("expected") and int(gc["expected"]) > 0:
            by_jxb[pkbh] = {
                "expected": int(gc["expected"]),
                "source": "syyjsxskb_xh",
                "xkkh": pkbh,
                "krl": gc.get("krl"),
            }
            match_stats["grad_direct_pkbh"] += 1

    # B. 匹配 ROSTER/session 里的全部 jxbjh
    for jx, meta in roster_meta.items():
        if jx in grad_courses and grad_courses[jx].get("expected"):
            match_stats["roster_grad_hit"] += 1
            continue
        kcdm = meta["courseId"]
        kcmc = meta["courseName"]
        cls_key = tuple(sorted(meta["classes"]))

        hit = None
        how = ""
        # 1) 课程号 + 完整班级号集合
        if kcdm and cls_key and (kcdm, cls_key) in idx_kcdm_cls:
            hit = idx_kcdm_cls[(kcdm, cls_key)]
            how = "kcdm+classes"
        # 2) 课程号 + 规范教室 + 教师工号
        if not hit and kcdm:
            cands = []
            for rm in meta["rooms"]:
                for t in meta["teachers"]:
                    cands.extend(idx_kcdm_room_t.get((kcdm, rm, t), []))
            if cands:
                uniq = {c["xkkh"]: c for c in cands}.values()
                hit = max(uniq, key=lambda c: score_ug_cand(c, meta))
                how = "kcdm+room+teacher"
        # 3) 课程号 + 规范教室
        if not hit and kcdm:
            cands = []
            for rm in meta["rooms"]:
                cands.extend(idx_kcdm_room.get((kcdm, rm), []))
            if cands:
                uniq = {c["xkkh"]: c for c in cands}.values()
                hit = max(uniq, key=lambda c: score_ug_cand(c, meta))
                how = "kcdm+room"
        # 4) 课程名称 + 规范教室（兜底：针对 attendance.db 里缺失 course_id / teacher_id 的历史课次）
        if not hit and kcmc:
            cands = []
            for rm in meta["rooms"]:
                cands.extend(idx_name_room.get((kcmc, rm), []))
            if cands:
                uniq = {c["xkkh"]: c for c in cands}.values()
                hit = max(uniq, key=lambda c: score_ug_cand(c, meta))
                how = "kcmc+room"

        if hit and int(hit.get("expected") or 0) > 0:
            by_jxb[jx] = {
                "expected": int(hit["expected"]),
                "source": "jwxskb_xh",
                "xkkh": hit["xkkh"],
                "matchBy": how,
            }
            match_stats["ug_" + how] += 1
        else:
            match_stats["unmatched_roster"] += 1

    # C. 生成 data/enrollment.json 与按房间/课程回退映射
    by_class = {}
    for c in ug_courses.values():
        bjs = c.get("classes") or []
        if len(bjs) == 1 and int(c.get("expected") or 0) > 0:
            bj = bjs[0]
            by_class[bj] = max(by_class.get(bj, 0), int(c["expected"]))

    enr_json = {
        "generatedAt": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": "syyjsxskb+jwxskb",
        "xnxqh": tag,
        "byJxb": {k: v["expected"] for k, v in by_jxb.items()},
        "byJxbSource": {k: v["source"] for k, v in by_jxb.items()},
        "byXkkh": {k: int(v["expected"]) for k, v in ug_courses.items() if v.get("expected")},
        "byClass": by_class,
        "stats": dict(match_stats),
    }

    # D. 写入 SQLite enrollment 并回填 session.expected（不覆盖人工录入 manual / roster_csv）
    imported = 0
    backfilled = 0
    if os.path.isfile(db_path):
        con = att_db.connect(db_path)
        att_db.init_db(con)
        now_s = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for jx, v in by_jxb.items():
            # 查询现有人工录入，避免覆盖
            old = con.execute("SELECT expected,source FROM enrollment WHERE jxbjh=?", (jx,)).fetchone()
            if old and old["source"] in ("manual", "roster_csv", "enrollment") and old["expected"]:
                expected, source = old["expected"], old["source"]
            else:
                expected, source = int(v["expected"]), v["source"]
                con.execute(
                    "INSERT OR REPLACE INTO enrollment(jxbjh,xnxqh,expected,source,imported_at)"
                    " VALUES(?,?,?,?,?)", (jx, tag, expected, source, now_s))
                imported += 1
            cur = con.execute(
                "UPDATE session SET expected=?, expected_source=?"
                " WHERE jxbjh=? AND (expected IS NULL OR expected_source IS NULL"
                " OR expected_source NOT IN ('manual','roster_csv','enrollment'))",
                (expected, source, jx))
            backfilled += cur.rowcount or 0
        # 顺手补齐 session 里缺失的 course_id/teacher_id
        for jx, meta in roster_meta.items():
            if meta["courseId"] or meta["teachers"]:
                tid = sorted(meta["teachers"])[0] if meta["teachers"] else ""
                con.execute(
                    "UPDATE session SET course_id=COALESCE(NULLIF(course_id,''), ?),"
                    " teacher_id=COALESCE(NULLIF(teacher_id,''), ?)"
                    " WHERE jxbjh=?",
                    (meta["courseId"], tid, jx),
                )
        enr_json = att_db.publish_enrollment(root, con, academic=enr_json)
        s = att_db.summary(con)
        log("[match] SQLite imported=%d enrollment rows, backfilled=%d sessions | summary: %s" % (
            imported, backfilled, s))
        con.close()

    else:
        enr_json = att_db.publish_enrollment(root, academic=enr_json)

    log("[match] match_stats=%s" % dict(match_stats))
    return enr_json


def main():
    ap = argparse.ArgumentParser(description="全校研究生/本科选课与课表同步工具")
    ap.add_argument("--root", default=ROOT)
    ap.add_argument("--step", default="all", choices=("all", "grad", "ug", "ug_agg", "match"))
    ap.add_argument("--xn", default="2026-2027")
    ap.add_argument("--xq", default="1")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--match", action="store_true", help="跑完 grad/ug 后立即执行匹配与回填")
    args = ap.parse_args()

    root = os.path.abspath(args.root)
    if args.step in ("all", "grad"):
        sync_grad(root, workers=min(2, args.workers), force=args.force)
    if args.step in ("all", "ug"):
        sync_ug(root, xn=args.xn, xq=args.xq, workers=args.workers, force=args.force)
    elif args.step == "ug_agg":
        sync_ug(root, xn=args.xn, xq=args.xq, aggregate_only=True)
    if args.step in ("all", "match") or args.match:
        match_and_backfill(root, xn=args.xn, xq=args.xq)


if __name__ == "__main__":
    main()
