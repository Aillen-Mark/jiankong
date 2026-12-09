# -*- coding: utf-8 -*-
"""课堂出勤统计接口的单元测试（pytest）。

覆盖用户点名的四条硬要求：
  1) 口径：rate = Σpresent / Σexpected（不是对每节课的 rate 求平均）
     —— 构造 2 门课 3 节课，手算结果与接口输出逐项对照
  2) corrected 生效，且 corrected.orig 永远是「最初的系统值」（多次修正不覆盖）
  3) status != ok 的记录不进 present/expected 合计，只进 skipped
  4) 截图名防路径穿越

全部用临时目录里的假数据，不读写真实 data/attendance。
运行：python -m pytest tests/test_attendance_stats.py -q
"""
import datetime as dt
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import server  # noqa: E402


# ---------------------------------------------------------------- 假数据
def rec(date, room, period, start, course, present, status="ok",
        teacher="613060", college="信息科学与工程学院", jxbjh="", snap=""):
    """造一条与线上 data/attendance/*.jsonl 同构的记录"""
    return {
        "date": date, "period": period, "start": start, "room": room, "camera": room,
        "courseId": "C-" + course, "courseName": course,
        "teacherId": teacher, "teacherName": "谭艳艳", "college": college,
        "jxbjh": jxbjh, "bjh": ["2026001"], "status": status, "source": "rtsp",
        "present": present, "counts": [present, present, present], "confidence": 0.9,
        "seats": {"total": 120, "occupied": present}, "zonesUsed": True,
        "snap": snap, "model": "yolov8n-seat", "algoVersion": "v1",
        "createdAt": start, "corrected": None,
    }


def write_day(base, date, records):
    path = os.path.join(str(base), "%s.jsonl" % date)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    server._ATT_CACHE.clear()
    return path


def write_json(path, obj):
    with open(str(path), "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """把出勤模块指到临时目录，并清掉进程内缓存"""
    base = tmp_path / "attendance"
    snaps = base / "snaps"
    snaps.mkdir(parents=True)
    monkeypatch.setenv("ATTENDANCE_DIR", str(base))
    monkeypatch.setenv("ATTENDANCE_SNAP_DIR", str(snaps))
    monkeypatch.setenv("ATTENDANCE_ENROLLMENT", str(base / "enrollment.json"))
    monkeypatch.setenv("SEAT_ZONES", str(base / "seat-zones.json"))
    server._ATT_CACHE.clear()
    server._ATT_CAP_CACHE["map"] = {}
    server._ATT_CAP_CACHE["ts"] = 0.0
    return {"base": base, "snaps": snaps}


# ---------------------------------------------------------------- 1. 单日明细
def test_day_rows_sorted_and_summary(env):
    date = "2026-11-10"
    write_day(env["base"], date, [
        rec(date, "教学4楼4230", "3", "2026-11-10 10:10:00", "数据结构", 42, snap="a.jpg"),
        rec(date, "教学4楼4230", "1", "2026-11-10 08:00:00", "数据结构", 30, snap="b.jpg"),
        rec(date, "教学4楼4230", "5", "2026-11-10 14:00:00", "高等数学", 0, status="no_frame"),
    ])
    out = server.attendance_day(date)
    assert out["date"] == date
    assert out["total"] == 3
    starts = [r["start"] for r in out["rows"]]
    assert starts == sorted(starts), "rows 必须按 start 升序"
    s = out["summary"]
    assert s["ok"] == 2 and s["no_frame"] == 1
    assert s["presentSum"] == 72          # 42 + 30，no_frame 不计
    assert s["avgPresent"] == 36.0        # 72 / 2 条 ok
    assert s["coverage"] == round(2 / 3.0, 4)
    for r in out["rows"]:
        assert "present" in r and "presentOrig" in r and "status" in r
        assert "confidence" in r and "snapUrl" in r
    assert out["rows"][0]["snapUrl"] == "/attendance-snaps/b.jpg"

    # 过滤：只看 ok
    only_ok = server.attendance_day(date, status="ok")
    assert only_ok["total"] == 2 and all(r["status"] == "ok" for r in only_ok["rows"])
    # 过滤：房间
    assert server.attendance_day(date, room="教学4楼4230")["total"] == 3
    assert server.attendance_day(date, room="不存在的教室")["total"] == 0


def test_day_empty_dir_is_not_an_error(env):
    out = server.attendance_day("2026-01-01")
    assert out["total"] == 0
    assert out["summary"]["coverage"] is None   # 分母 0 -> null
    assert out["summary"]["avgPresent"] is None


# ---------------------------------------------------------------- 2. 统计口径
def test_rate_is_sum_present_over_sum_expected(env):
    """2 门课 3 节课：

    数据结构 第1节  10 / 20 = 0.5
    数据结构 第2节  20 / 20 = 1.0
    高等数学 第3节  10 / 60 ≈ 0.1667
    --------------------------------------------------
    Σpresent = 40，Σexpected = 100  ->  rate = 0.4   （正确口径）
    对单节 rate 求平均         ->  (0.5 + 1 + 0.1667) / 3 ≈ 0.5556 （错误口径，必须不相等）
    """
    date = "2026-11-10"
    write_json(env["base"] / "enrollment.json",
               {"byJxb": {"J1": 20, "J2": 20, "J3": 60}, "source": "test", "updatedAt": ""})
    write_day(env["base"], date, [
        rec(date, "教学4楼4230", "1", "2026-11-10 08:00:00", "数据结构", 10, jxbjh="J1"),
        rec(date, "教学4楼4230", "2", "2026-11-10 08:55:00", "数据结构", 20, jxbjh="J2"),
        rec(date, "教学4楼4230", "3", "2026-11-10 10:10:00", "高等数学", 10, jxbjh="J3"),
    ])

    school = server.attendance_stats("week", "school")
    assert school["grain"] == "week" and school["level"] == "school"
    assert school["coverage"] == 1.0
    assert len(school["rows"]) == 1
    row = school["rows"][0]
    assert row["college"] == "信息科学与工程学院"
    assert row["sessions"] == 3
    assert row["presentSum"] == 40
    assert row["expectedSum"] == 100
    assert row["rate"] == 0.4
    mean_of_rates = (10 / 20.0 + 20 / 20.0 + 10 / 60.0) / 3.0
    assert abs(row["rate"] - mean_of_rates) > 0.1, "口径被写成对 rate 求平均了"

    # 学院视角：每门课一行
    college = server.attendance_stats("week", "college", college="信息科学与工程学院")
    by_course = dict((r["course"], r) for r in college["rows"])
    assert by_course["数据结构"]["presentSum"] == 30
    assert by_course["数据结构"]["expectedSum"] == 40
    assert by_course["数据结构"]["rate"] == 0.75            # 30/40
    assert by_course["高等数学"]["presentSum"] == 10
    assert by_course["高等数学"]["expectedSum"] == 60
    assert by_course["高等数学"]["rate"] == round(10 / 60.0, 4)   # 10/60
    assert college["summary"]["rate"] == 0.4

    # 课程视角：按时间桶的趋势
    course = server.attendance_stats("week", "course", course="数据结构")
    assert len(course["rows"]) == 1
    assert course["rows"][0]["sessions"] == 2
    assert course["rows"][0]["presentSum"] == 30
    assert course["rows"][0]["expectedSum"] == 40
    assert course["rows"][0]["rate"] == 0.75

    # 参数校验
    with pytest.raises(server.AttError):
        server.attendance_stats("week", "course")


def test_week_bucket_reuses_existing_helpers(env):
    """分桶必须复用 bucket_of()，不另算一套"""
    date = "2026-11-10"
    write_json(env["base"] / "enrollment.json", {"byJxb": {"J1": 20}})
    write_day(env["base"], date, [
        rec(date, "教学4楼4230", "1", "2026-11-10 08:00:00", "数据结构", 10, jxbjh="J1"),
    ])
    out = server.attendance_stats("week", "school")
    d = dt.date(2026, 11, 10)
    iso = d.isocalendar()
    expect_key = "%04d-W%02d" % (iso[0], iso[1])
    assert out["buckets"][0]["key"] == expect_key
    # 与现有函数逐字对齐
    bkey, _label, _rng = server.bucket_of(date, "week", {}, "")
    assert out["buckets"][0]["key"] == bkey
    assert out["buckets"][0]["teachingWeek"] == server.teaching_week(date, out["buckets"][0]["semester"])

    # month / semester 桶也要能跑
    m = server.attendance_stats("month", "school")
    assert m["buckets"][0]["key"] == "2026-11"
    s = server.attendance_stats("semester", "school")
    assert s["buckets"], "semester 应该至少有一个桶"
    assert s["grain"] == "semester"


# ---------------------------------------------------------------- 3. 修正
def test_correct_effective_and_keeps_original(env):
    date = "2026-11-10"
    write_day(env["base"], date, [
        rec(date, "教学4楼4230", "3", "2026-11-10 10:10:00", "数据结构", 42),
    ])
    first = server.attendance_correct({"date": date, "room": "教学4楼4230",
                                       "period": "3", "present": 40, "by": "张老师"})
    assert first["ok"] is True and first["present"] == 40 and first["orig"] == 42

    row = server.attendance_day(date)["rows"][0]
    assert row["present"] == 40
    assert row["presentOrig"] == 42
    assert row["corrected"] is True
    assert row["correctedBy"] == "张老师"

    # 二次修正：orig 必须仍是最初的系统值 42
    second = server.attendance_correct({"date": date, "room": "教学4楼4230",
                                        "period": "3", "present": 38, "by": "李老师"})
    assert second["present"] == 38 and second["orig"] == 42
    row2 = server.attendance_day(date)["rows"][0]
    assert row2["present"] == 38
    assert row2["presentOrig"] == 42

    # 审计日志：两次一条一行
    log_path = os.path.join(str(env["base"]), "corrections.log")
    with open(log_path, encoding="utf-8") as f:
        lines = [ln for ln in f.read().splitlines() if ln.strip()]
    assert len(lines) == 2
    assert "orig=42" in lines[0] and "present=40" in lines[0]
    assert "orig=42" in lines[1] and "present=38" in lines[1]

    # 原子写回：不留临时文件
    leftovers = [fn for fn in os.listdir(str(env["base"])) if fn.endswith(".tmp")]
    assert leftovers == []

    # 统计口径跟着修正值走
    write_json(env["base"] / "enrollment.json", {"byJxb": {"J1": 100}})
    write_day(env["base"], date, [
        rec(date, "教学4楼4230", "3", "2026-11-10 10:10:00", "数据结构", 42, jxbjh="J1"),
    ])
    server.attendance_correct({"date": date, "room": "教学4楼4230",
                               "period": "3", "present": 50, "by": "张老师"})
    stats = server.attendance_stats("week", "school")
    assert stats["summary"]["presentSum"] == 50
    assert stats["summary"]["expectedSum"] == 100
    assert stats["summary"]["rate"] == 0.5


def test_correct_validates_input(env):
    date = "2026-11-10"
    # 契约口径：座位数来自 seat-counts.json 的 {"教室名": 120}
    write_json(env["base"] / "seat-counts.json", {"教学4楼4230": 60})
    server._ATT_CAP_CACHE["map"] = {}
    server._ATT_CAP_CACHE["ts"] = 0.0
    write_day(env["base"], date, [rec(date, "教学4楼4230", "3", "2026-11-10 10:10:00", "数据结构", 42)])

    # date 必须是 YYYY-MM-DD（顺带挡路径穿越）
    for bad in ("../../etc/passwd", "2026-11-10/../../x", "20261110", ""):
        with pytest.raises(server.AttError) as ei:
            server.attendance_correct({"date": bad, "room": "教学4楼4230", "period": "3",
                                       "present": 10, "by": "t"})
        assert ei.value.code == 400

    # present 必须非负整数，且不超过座位容量
    for bad_present in (-1, "abc", None, True, 3.5):
        with pytest.raises(server.AttError):
            server.attendance_correct({"date": date, "room": "教学4楼4230", "period": "3",
                                       "present": bad_present, "by": "t"})
    with pytest.raises(server.AttError):
        server.attendance_correct({"date": date, "room": "教学4楼4230", "period": "3",
                                   "present": 61, "by": "t"})   # 容量 60
    ok = server.attendance_correct({"date": date, "room": "教学4楼4230", "period": "3",
                                    "present": 60, "by": "t"})
    assert ok["present"] == 60 and ok["capacity"] == 60

    # 既没有 seat-counts 也没有 seats.total 时，用 1000 兜底
    server._ATT_CAP_CACHE["map"] = {}
    server._ATT_CAP_CACHE["ts"] = 0.0
    os.remove(os.path.join(str(env["base"]), "seat-counts.json"))
    bare = rec(date, "教学4楼4230", "3", "2026-11-10 10:10:00", "数据结构", 42)
    bare["seats"] = None
    write_day(env["base"], date, [bare])
    assert server.att_capacity_of("教学4楼4230") is None
    with pytest.raises(server.AttError):
        server.attendance_correct({"date": date, "room": "教学4楼4230", "period": "3",
                                   "present": 1001, "by": "t"})
    ok2 = server.attendance_correct({"date": date, "room": "教学4楼4230", "period": "3",
                                     "present": 1000, "by": "t"})
    assert ok2["present"] == 1000 and ok2["capacity"] == 1000

    # 没有这行记录 -> 404
    with pytest.raises(server.AttError) as ei:
        server.attendance_correct({"date": date, "room": "教学4楼9999", "period": "3",
                                   "present": 10, "by": "t"})
    assert ei.value.code == 404

    # period 字段缺失 -> 400；period 显式传空串（调试行）-> 允许
    with pytest.raises(server.AttError):
        server.attendance_correct({"date": date, "room": "教学4楼4230", "present": 10, "by": "t"})
    debug = rec(date, "教学4楼4230", "", "", "数据结构", 7)
    write_day(env["base"], date, [debug])
    ok3 = server.attendance_correct({"date": date, "room": "教学4楼4230", "period": "",
                                     "present": 5, "by": "t"})
    assert ok3["present"] == 5 and ok3["orig"] == 7
    assert server.attendance_day(date)["rows"][0]["present"] == 5


def test_capacity_falls_back_to_record_seats_total(env):
    """seat-counts 缺失时，用该行 seats.total（worker 标定值）当上限，而不是直接 1000"""
    date = "2026-11-10"
    row = rec(date, "教学4楼4230", "3", "2026-11-10 10:10:00", "数据结构", 42)
    row["seats"] = {"total": 50, "occupied": 42}
    write_day(env["base"], date, [row])
    assert server.att_capacity_of("教学4楼4230") is None
    with pytest.raises(server.AttError):
        server.attendance_correct({"date": date, "room": "教学4楼4230", "period": "3",
                                   "present": 51, "by": "t"})
    ok = server.attendance_correct({"date": date, "room": "教学4楼4230", "period": "3",
                                    "present": 50, "by": "t"})
    assert ok["present"] == 50 and ok["capacity"] == 50


def test_null_present_and_unknown_status(env):
    """契约第三节：present=null 不按 0 计；未知 status 一律当不可用（绝不当 ok）"""
    date = "2026-11-10"
    write_json(env["base"] / "enrollment.json", {"byJxb": {"J1": 50, "J2": 50, "J3": 50}})
    ok_row = rec(date, "教学4楼4230", "1", "2026-11-10 08:00:00", "数据结构", 30, jxbjh="J1")
    null_row = rec(date, "教学4楼4230", "2", "2026-11-10 08:55:00", "数据结构", None, jxbjh="J2")
    weird = rec(date, "教学4楼4230", "3", "2026-11-10 10:10:00", "数据结构", 77, jxbjh="J3")
    weird["status"] = "gpu_oom"        # 契约里没有的新状态
    write_day(env["base"], date, [ok_row, null_row, weird])

    day = server.attendance_day(date)
    assert len(day["rows"]) == 3
    assert day["rows"][1]["present"] is None
    assert day["summary"]["presentSum"] == 30        # null 与未知状态都不进 presentSum
    assert day["summary"]["coverage"] == round(2 / 3.0, 4)   # 2 条 ok / 3 条

    stats = server.attendance_stats("week", "school")
    s = stats["summary"]
    assert s["presentSum"] == 30
    assert s["expectedSum"] == 50
    assert s["rate"] == 0.6
    assert s["skipped"] == 1                          # 只有未知状态算 skip
    assert s["noPresent"] == 1                        # ok 但 present=null 单独计数，不按 0
    assert s["statusCount"]["gpu_oom"] == 1
    assert s["sessions"] == 3


# ---------------------------------------------------------------- 4. status 过滤
def test_status_not_ok_excluded_but_counted(env):
    date = "2026-11-10"
    write_json(env["base"] / "enrollment.json", {"byJxb": {"J1": 50, "J2": 50, "J3": 50}})
    write_day(env["base"], date, [
        rec(date, "教学4楼4230", "1", "2026-11-10 08:00:00", "数据结构", 30, jxbjh="J1"),
        rec(date, "教学4楼4230", "2", "2026-11-10 08:55:00", "数据结构", 0, status="no_frame", jxbjh="J2"),
        rec(date, "教学4楼4230", "3", "2026-11-10 10:10:00", "数据结构", 0, status="model_error", jxbjh="J3"),
    ])
    out = server.attendance_stats("week", "school")
    s = out["summary"]
    assert s["sessions"] == 3
    assert s["presentSum"] == 30
    assert s["expectedSum"] == 50       # 只算 ok 那条的 50，另外两条不进分母
    assert s["rate"] == 0.6
    assert s["skipped"] == 2
    assert s["statusCount"]["ok"] == 1
    assert s["statusCount"]["no_frame"] == 1
    assert s["statusCount"]["model_error"] == 1
    assert s["coverage"] == round(1 / 3.0, 4)
    assert out["coverage"] == round(1 / 3.0, 4)


def test_missing_expected_gives_null_rate(env):
    date = "2026-11-10"
    # 不写 enrollment.json：应到人数未知
    write_day(env["base"], date, [
        rec(date, "教学4楼4230", "1", "2026-11-10 08:00:00", "数据结构", 30, jxbjh="J1"),
    ])
    out = server.attendance_stats("week", "school")
    s = out["summary"]
    assert s["expectedSum"] == 0
    assert s["rate"] is None            # 分母 0 -> null，不是 0.0
    assert s["noExpected"] == 1
    assert out["rows"][0]["rate"] is None
    assert out["rows"][0]["ratePct"] is None
    row = server.attendance_day(date)["rows"][0]
    assert row["expected"] is None
    assert row["present"] == 30


# ---------------------------------------------------------------- 5. 防路径穿越
def test_snap_path_rejects_traversal(env):
    bad = [
        "../../local_secrets.json",
        "..\\..\\local_secrets.json",
        "../attendance/2026-11-10.jsonl",
        "/etc/passwd",
        "C:\\Windows\\win.ini",
        "sub/dir.jpg",
        "sub\\dir.jpg",
        "x.php",
        "x.jpg.php",
        ".jpg",
        "",
        "a b.jpg",
    ]
    for name in bad:
        with pytest.raises(server.AttError) as ei:
            server.attendance_snap_path(name)
        assert ei.value.code == 403, name

    good = "教学4楼4230_20261110-1010.jpg"
    path = server.attendance_snap_path(good)
    assert os.path.dirname(path) == os.path.realpath(str(env["snaps"]))
    assert os.path.basename(path) == good
    assert server.attendance_snap_path("a_b-c.1.JPG").endswith("a_b-c.1.JPG")
    # URL 编码过的中文名也要能过（unquote 之后仍受白名单约束）
    import urllib.parse
    encoded = urllib.parse.quote(good)
    assert server.attendance_snap_path(encoded) == path
    with pytest.raises(server.AttError):
        server.attendance_snap_path(urllib.parse.quote("../../local_secrets.json"))
