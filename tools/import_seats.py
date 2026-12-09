# -*- coding: utf-8 -*-
"""座位数导入（R1）—— 把 seat_entry.html 导出的 seat-counts.json 写进 SQLite 的 seat 表。

兼容 Python 3.6（只用标准库：json / sqlite3 / argparse / os / sys）。

用法：
    # 1) 先看会写什么（不落盘）
    python3 tools/import_seats.py --json data/seat-counts.json --dry-run

    # 2) 真正导入（表不存在会自动建，可反复执行）
    python3 tools/import_seats.py --json data/seat-counts.json

    # 3) 体检：库里已有多少间、还缺哪几间
    python3 tools/import_seats.py --check

约定：
    · 教室清单以 data/classrooms.json 为准（36 间），JSON 里多出来的教室会被拒绝
    · status=na（无法拍摄）也允许留空座位数，但会单独列为「未录」
    · 座位数范围 1..600；不合法的条目一律不写库，并以退出码 2 报告
    · 本脚本只动 seat 表，不碰 session / enrollment / 原始抓拍
"""
import argparse
import json
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_JSON = os.path.join(ROOT, "data", "seat-counts.json")
DEFAULT_DB = os.path.join(ROOT, "data", "attendance", "attendance.db")
DEFAULT_ROOMS = os.path.join(ROOT, "data", "classrooms.json")

SEAT_MIN, SEAT_MAX = 1, 600


def _force_utf8_when_piped():
    """被管道/文件接走时统一输出 UTF-8（Windows 控制台默认 cp936，会把中文输出成乱码）；
    真在控制台里跑就保留系统默认编码。兼容 Python 3.6。"""
    try:
        if sys.stdout.isatty():
            return
        enc = (getattr(sys.stdout, "encoding", "") or "").lower().replace("-", "")
        if enc in ("utf8", "utf8mb4"):
            return
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            return
        import io
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    except Exception:
        pass

DDL = """
CREATE TABLE IF NOT EXISTS seat (
  room        TEXT PRIMARY KEY,
  seats       INTEGER,
  updated_by  TEXT,
  updated_at  TEXT
);
"""


def load_rooms(path):
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return [r["name"] for r in data.get("rooms", [])]


def load_export(path):
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    # 兼容两种格式：
    #   ① seat_entry.html 导出：{"rooms":[{"room":...,"seats":...}, ...]}
    #   ② server.py 契约：      {"教室名": 120, ...}
    if isinstance(data, dict) and "rooms" in data:
        return data["rooms"]
    if isinstance(data, dict):
        return [{"room": k, "seats": v, "status": "done" if isinstance(v, int) else "todo"}
                for k, v in data.items()]
    return data


def validate(known, items):
    """返回 (ok_rows, errors, unknown)。ok_rows 只含 status=done 且有合法座位数的条目。"""
    known_set = set(known)
    ok_rows, errors, unknown = [], [], []
    for it in items:
        room = (it.get("room") or "").strip()
        if not room:
            errors.append(("(空教室名)", "缺少 room 字段"))
            continue
        if room not in known_set:
            unknown.append(room)
            continue
        status = it.get("status") or "todo"
        seats = it.get("seats")
        if status == "na":
            continue
        if status != "done":
            continue
        try:
            n = int(seats)
        except (TypeError, ValueError):
            errors.append((room, "座位数不是整数：%r" % (seats,)))
            continue
        if n < SEAT_MIN or n > SEAT_MAX:
            errors.append((room, "座位数超出 %d–%d：%d" % (SEAT_MIN, SEAT_MAX, n)))
            continue
        ok_rows.append((room, n, status, it.get("updatedAt") or ""))
    return ok_rows, errors, unknown


def connect(db_path, readonly=False):
    if readonly:
        uri = "file:%s?mode=ro" % db_path.replace("\\", "/")
        return sqlite3.connect(uri, uri=True)
    d = os.path.dirname(db_path)
    if d and not os.path.isdir(d):
        os.makedirs(d)
    return sqlite3.connect(db_path)


def cmd_check(args, known):
    if not os.path.exists(args.db):
        print("[check] 数据库不存在：%s" % args.db)
        print("[check] 还没有导入过任何座位数（0/%d）" % len(known))
        return 2
    con = connect(args.db, readonly=True)
    try:
        cur = con.execute("SELECT room, seats, updated_by, updated_at FROM seat ORDER BY room")
        rows = cur.fetchall()
    except sqlite3.OperationalError as e:
        print("[check] seat 表还不存在（%s）→ 0/%d" % (e, len(known)))
        return 2
    finally:
        con.close()
    got = {r[0]: r[1] for r in rows}
    missing = [r for r in known if r not in got or got.get(r) in (None, 0)]
    print("[check] 已录入 %d/%d 间" % (len(known) - len(missing), len(known)))
    if missing:
        print("[check] 还缺：" + "、".join(missing))
    if rows:
        vals = [r[1] for r in rows if r[1]]
        if vals:
            vals.sort()
            mid = vals[len(vals) // 2]
            print("[check] 座位数 中位 %d · 最小 %d · 最大 %d" % (mid, vals[0], vals[-1]))
    return 0 if not missing else 2


def main(argv=None):
    _force_utf8_when_piped()
    ap = argparse.ArgumentParser(description="把 seat-counts.json 导入 SQLite 的 seat 表（R1）")
    ap.add_argument("--json", default=DEFAULT_JSON, help="seat_entry.html 导出的 JSON")
    ap.add_argument("--db", default=DEFAULT_DB, help="SQLite 文件（默认 data/attendance/attendance.db）")
    ap.add_argument("--rooms", default=DEFAULT_ROOMS, help="教室清单（默认 data/classrooms.json）")
    ap.add_argument("--by", default="seat_entry", help="录入人，写进 updated_by")
    ap.add_argument("--dry-run", action="store_true", help="只校验，不写库")
    ap.add_argument("--check", action="store_true", help="只体检：库里已录多少、还缺哪几间")
    ap.add_argument("--strict", action="store_true", help="要求 36 间全部录完才写库（否则退出码 2）")
    args = ap.parse_args(argv)

    if not os.path.exists(args.rooms):
        print("[error] 找不到教室清单：%s" % args.rooms)
        return 1
    known = load_rooms(args.rooms)

    if args.check:
        return cmd_check(args, known)

    if not os.path.exists(args.json):
        print("[error] 找不到导入文件：%s" % args.json)
        print("        先在 tools/seat_entry.html 里录完，点「导出 seat-counts.json」，放到 data/ 下")
        return 1

    items = load_export(args.json)
    ok_rows, errors, unknown = validate(known, items)

    covered = set(r[0] for r in ok_rows)
    missing = [r for r in known if r not in covered]

    print("[read] %s" % args.json)
    print("[plan] 教室清单 %d 间 · 可导入 %d 间 · 缺 %d 间" % (len(known), len(ok_rows), len(missing)))
    if missing:
        print("[plan] 还缺：" + "、".join(missing))
    if unknown:
        print("[warn] JSON 里有 %d 间不在教室清单里（已忽略）：%s" % (len(unknown), "、".join(unknown)))
    for room, why in errors:
        print("[bad ] %s：%s" % (room, why))

    if args.strict and (missing or errors):
        print("[stop] --strict：还有 %d 间未录、%d 条不合法，未写库" % (len(missing), len(errors)))
        return 2
    if errors:
        print("[stop] 有 %d 条不合法，未写库（修好后重跑）" % len(errors))
        return 2

    if args.dry_run:
        print("[dry ] 通过校验，未写库。去掉 --dry-run 就会写入 %s" % args.db)
        for room, n, _st, _t in ok_rows[:8]:
            print("        %s = %d 座" % (room, n))
        if len(ok_rows) > 8:
            print("        …")
        return 0

    con = connect(args.db)
    try:
        con.executescript(DDL)
        now = _now()
        con.executemany(
            "INSERT OR REPLACE INTO seat(room, seats, updated_by, updated_at) VALUES(?,?,?,?)",
            [(room, n, args.by, t or now) for room, n, _st, t in ok_rows],
        )
        con.commit()
        cnt = con.execute("SELECT COUNT(*) FROM seat").fetchone()[0]
    finally:
        con.close()

    print("[done] 写入 %s：seat 表现有 %d 行（本次提交 %d 间）" % (args.db, cnt, len(ok_rows)))
    if cnt < len(known):
        print("[next] 还差 %d 间：继续在 seat_entry.html 里录，再跑一次本脚本（可重复导入）" % (len(known) - cnt))
    return 0 if not (args.strict and cnt < len(known)) else 2


def _now():
    import datetime
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


if __name__ == "__main__":
    sys.exit(main())
