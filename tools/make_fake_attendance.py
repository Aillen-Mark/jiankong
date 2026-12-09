#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成假出勤数据，用于接口自测（不碰真实 data/ 目录）。

产物（--out DIR，默认 %TEMP%\\att_fake）：
  DIR/YYYY-MM-DD.jsonl      每天一条明细，字段与线上 data/attendance/*.jsonl 一致
  DIR/snaps/*.jpg           截图占位（1x1 JPEG，够前端 <img> 与 /attendance-snaps/ 用）
  DIR/enrollment.json       应到人数（byJxb + byClass）
  DIR/seat-counts.json      座位数（{"教室名": 120}，契约口径）
  DIR/seat-zones.json       座位区多边形占位（无数值，不参与容量）
  DIR/README.txt            怎么把服务指过来

用法：
  python tools/make_fake_attendance.py --days 3 --rooms 5 --out %TEMP%\\att_fake
  set ATTENDANCE_DIR=%TEMP%\\att_fake
  python server.py --port 8099

Python 3.6 兼容（本机可以是 3.11）。
"""
import argparse
import base64
import datetime as dt
import json
import os
import random
import sys

# 1x1 白点 JPEG（87 字节），占位截图用它，浏览器能正常显示
TINY_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQEAYABgAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0a"
    "HBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPDIyNP/AABEIAAEAAQMBIgACEQEDEQH/xAAfAAAB"
    "BQEBAQEBAQAAAAAAAAABAgMEBQYHCAkKC//EALUQAAIBAwMCBAMFBQQEAAABfQECAwAEEQUSITFB"
    "BhNRYQcicRQygZGhCCNCscEVUtHwJDNicoIJChYXGBkaJSYnKCkqNDU2Nzg5OkNERUZHSElKU1RV"
    "VldYWVpjZGVmZ2hpanN0dXZ3eHl6g4SFhoeIiYqSk5SVlpeYmZqio6Slpqeoqaqys7S1tre4ubrC"
    "w8TFxsfIycrS09TV1tfY2drh4uPk5ebn6Onq8fLz9PX29/j5+v/aAAwDAQACEQMRAD8A/v4ooooA"
    "/9k=")

BUILDINGS = ["教学4楼", "崇德楼", "厚德楼", "教学2楼"]
COURSES = [
    ("S009130", "数据结构"),
    ("S009210", "高等数学"),
    ("S009330", "大学英语"),
    ("S009410", "操作系统"),
    ("S009520", "计算机网络"),
    ("S009610", "线性代数"),
]
COLLEGES = [
    "信息科学与工程学院",
    "数学与统计学院",
    "外国语学院",
    "物理与电子科学学院",
]
TEACHERS = [
    ("613060", "谭艳艳", 0),
    ("622026", "王志强", 1),
    ("611014", "李慧", 2),
    ("617004", "张海涛", 3),
    ("618005", "陈静", 0),
    ("619040", "刘洋", 1),
    ("620078", "赵敏", 2),
    ("621028", "孙鹏", 3),
]
STATUS_POOL = ["ok"] * 17 + ["no_frame"] * 1 + ["model_error"] * 1 + ["stale"] * 1
PERIODS = [("1", "08:00:00"), ("2", "08:55:00"), ("3", "10:10:00"),
           ("4", "11:05:00"), ("5", "14:00:00"), ("6", "14:55:00"),
           ("7", "16:10:00"), ("8", "17:05:00")]


def make_rooms(n):
    out = []
    for i in range(n):
        b = BUILDINGS[i % len(BUILDINGS)]
        num = 102 + (i * 7) % 300
        out.append({"name": "%s%d" % (b, num), "capacity": 60 + (i % 4) * 40})
    return out


def one_day(rooms, rnd, date_iso):
    rows = []
    for room in rooms:
        # 每间教室当天挑 2 个课节上课
        picks = rnd.sample(PERIODS, 2)
        picks.sort(key=lambda p: p[1])
        for period, clock in picks:
            course = COURSES[rnd.randrange(len(COURSES))]
            teacher = TEACHERS[rnd.randrange(len(TEACHERS))]
            college = COLLEGES[teacher[2]]
            status = STATUS_POOL[rnd.randrange(len(STATUS_POOL))]
            cap = room["capacity"]
            if status == "ok":
                present = max(0, min(cap, int(cap * rnd.uniform(0.45, 0.98))))
            else:
                present = 0
            start = "%s %s" % (date_iso, clock)
            rows.append({
                "date": date_iso,
                "period": period,
                "start": start,
                "room": room["name"],
                "camera": room["name"],
                "courseId": course[0],
                "courseName": course[1],
                "teacherId": teacher[0],
                "teacherName": teacher[1],
                "college": college,
                "jxbjh": "%s-%s" % (course[0], period),
                "bjh": ["%s01" % (2019000 + rnd.randrange(900) + 1)],
                "status": status,
                "source": "rtsp" if rnd.random() < 0.85 else "hub",
                "present": present,
                "counts": [max(0, present - 2), present, present + 1] if status == "ok" else [],
                "confidence": round(rnd.uniform(0.55, 0.97), 2) if status == "ok" else None,
                "seats": {"total": cap, "occupied": present},
                "zonesUsed": True,
                "snap": "%s_%s-%s.jpg" % (room["name"], date_iso.replace("-", ""),
                                          clock.replace(":", "")[:4]),
                "model": "yolov8n-seat",
                "algoVersion": "v1",
                "createdAt": start,
                "corrected": None,
            })
    rows.sort(key=lambda r: (r["start"], r["room"]))
    return rows


def write_jsonl(path, rows):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def main(argv=None):
    ap = argparse.ArgumentParser(description="生成假出勤数据（自测用）")
    ap.add_argument("--days", type=int, default=14, help="生成最近多少天（默认 14）")
    ap.add_argument("--rooms", type=int, default=10, help="教室数量（默认 10）")
    ap.add_argument("--out", default=os.path.join(
        os.environ.get("TEMP") or os.environ.get("TMP") or "/tmp", "att_fake"),
        help="输出目录（默认 %%TEMP%%\\att_fake）")
    ap.add_argument("--end", default="", help="最后一天 YYYY-MM-DD（默认今天）")
    ap.add_argument("--seed", type=int, default=20261030, help="随机种子（保证可复现）")
    ap.add_argument("--clean", action="store_true", help="先清空输出目录里的 *.jsonl 与 snaps/")
    args = ap.parse_args(argv)

    out = os.path.abspath(os.path.expandvars(os.path.expanduser(args.out)))
    snaps = os.path.join(out, "snaps")
    os.makedirs(snaps, exist_ok=True)
    if args.clean:
        for fn in os.listdir(out):
            if fn.endswith(".jsonl") or fn in ("corrections.log", "enrollment.json",
                                               "seat-counts.json", "seat-zones.json"):
                os.remove(os.path.join(out, fn))
        for fn in os.listdir(snaps):
            os.remove(os.path.join(snaps, fn))

    end = dt.date.today()
    if args.end:
        end = dt.datetime.strptime(args.end, "%Y-%m-%d").date()
    days = max(1, args.days)
    rooms = make_rooms(max(1, args.rooms))

    dates = [(end - dt.timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    enrollment = {"byJxb": {}, "byClass": {}, "source": "make_fake_attendance.py",
                  "updatedAt": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    seat_counts = {}
    seat_zones = {}
    snap_written = set()
    total = 0
    for date_iso in dates:
        rnd = random.Random("%s|%s" % (args.seed, date_iso))
        rows = one_day(rooms, rnd, date_iso)
        write_jsonl(os.path.join(out, "%s.jsonl" % date_iso), rows)
        total += len(rows)
        for r in rows:
            # 应到人数按教室容量给（>= 实到，rate 落在 0~1 之间，像真的）
            enrollment["byJxb"][r["jxbjh"]] = r["seats"]["total"]
            for b in r["bjh"]:
                enrollment["byClass"][b] = 30
            snap = os.path.join(snaps, r["snap"])
            if snap not in snap_written:
                with open(snap, "wb") as f:
                    f.write(TINY_JPEG)
                snap_written.add(snap)
    for room in rooms:
        # 契约口径：座位数来自 data/seat-counts.json（{"教室名": 120}）
        seat_counts[room["name"]] = room["capacity"]
        # seat-zones.json 是座位区多边形，这里给个矩形占位（没有数字，不参与容量计算）
        seat_zones[room["name"]] = [[[0, 0], [640, 0], [640, 360], [0, 360]]]

    write_json(os.path.join(out, "enrollment.json"), enrollment)
    write_json(os.path.join(out, "seat-counts.json"), seat_counts)
    write_json(os.path.join(out, "seat-zones.json"), seat_zones)
    with open(os.path.join(out, "README.txt"), "w", encoding="utf-8") as f:
        f.write("假出勤数据（自测用，可整目录删除）\n")
        f.write("日期范围: %s ~ %s，共 %d 天 / %d 条记录\n" % (dates[0], dates[-1], len(dates), total))
        f.write("\n用法:\n  set ATTENDANCE_DIR=%s\n  python server.py --port 8099\n" % out)
        f.write("  curl \"http://127.0.0.1:8099/api/attendance?date=%s\"\n" % dates[-1])

    print("out      : %s" % out)
    print("dates    : %s ~ %s（%d 天）" % (dates[0], dates[-1], len(dates)))
    print("records  : %d 条" % total)
    print("snaps    : %d 张 -> %s" % (len(snap_written), snaps))
    print("enroll   : %d 个教学班 / %d 个班级" % (len(enrollment["byJxb"]), len(enrollment["byClass"])))
    print("seatCount: %d 间教室有座位数" % len(seat_counts))
    print("")
    print("set ATTENDANCE_DIR=%s" % out)
    print("python server.py --port 8099")
    print("curl \"http://127.0.0.1:8099/api/attendance?date=%s\"" % dates[-1])
    return 0


if __name__ == "__main__":
    sys.exit(main())
