# -*- coding: utf-8 -*-
"""课次合并的单元测试（方案 R2/R3 的验收项之一）。

两种跑法都行：
    python tests/test_session_merge.py      # 不依赖 pytest
    pytest tests/test_session_merge.py -q   # 有 pytest 时

覆盖：
    · 连续节次合并成一个课次，实到取各节最大值
    · 节次断开 → 拆成两个课次
    · 中间某节失败 → status=partial，仍保留已有最大值
    · 计数不稳定（stable=0）→ flags 含 unstable
    · 各节波动 >20% → flags 含 fluctuation
    · 重复合并幂等，不产生重复课次
    · 应到回填只认 enrollment，不编分母
"""
import os
import sys
import json
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))

try:
    import tools.att_db as A  # noqa: E402
except Exception:                                   # 远端没有包结构时，按文件路径加载
    import importlib.util
    _cands = [
        os.environ.get("ATT_DB_PATH", ""),
        os.path.join(os.path.dirname(_HERE), "tools", "att_db.py"),
        os.path.join(_HERE, "att_db.py"),
        "/tmp/att_db.py",
    ]
    _p = next((p for p in _cands if p and os.path.exists(p)), None)
    if not _p:
        raise
    _spec = importlib.util.spec_from_file_location("att_db", _p)
    A = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(A)


def _fresh():
    path = os.path.join(tempfile.mkdtemp(prefix="attdb-test-"), "t.db")
    con = A.connect(path)
    A.init_db(con)
    return con


def _sample(con, date, period, room, jx, status="ok", counts=None, present=None, stable=1):
    A.add_period_sample(con, date, period, room, True, jx, status, counts or [], present, stable,
                        0.7, "s.jpg", date + " 08:00:00")


def test_merge_contiguous_takes_max():
    con = _fresh()
    d = "2026-11-03"
    _sample(con, d, 1, "崇德楼107", "J1", present=50)
    _sample(con, d, 2, "崇德楼107", "J1", present=52)
    con.commit()
    A.merge_day(con, d)
    rows = con.execute("SELECT * FROM session").fetchall()
    assert len(rows) == 1, rows
    assert rows[0]["present"] == 52
    assert rows[0]["period_from"] == 1 and rows[0]["period_to"] == 2
    assert rows[0]["status"] == "ok"
    con.close()


def test_merge_splits_on_gap():
    con = _fresh()
    d = "2026-11-03"
    _sample(con, d, 1, "崇德楼107", "J1", present=40)
    _sample(con, d, 3, "崇德楼107", "J1", present=42)   # 中间缺第 2 节
    con.commit()
    A.merge_day(con, d)
    assert con.execute("SELECT COUNT(*) FROM session").fetchone()[0] == 2
    con.close()


def test_partial_when_one_period_fails():
    con = _fresh()
    d = "2026-11-03"
    _sample(con, d, 3, "厚德楼102", "J2", present=30)
    _sample(con, d, 4, "厚德楼102", "J2", status="camera_broken", present=None, stable=None)
    con.commit()
    A.merge_day(con, d)
    r = con.execute("SELECT * FROM session").fetchone()
    assert r["status"] == "partial"
    assert r["present"] == 30
    con.close()


def test_unstable_flag():
    con = _fresh()
    d = "2026-11-03"
    _sample(con, d, 1, "明德楼110", "J3", present=60, stable=0)
    con.commit()
    A.merge_day(con, d)
    r = con.execute("SELECT flags FROM session").fetchone()
    assert "unstable" in json.loads(r["flags"])
    con.close()


def test_fluctuation_flag():
    con = _fresh()
    d = "2026-11-03"
    _sample(con, d, 1, "明德楼110", "J4", present=60)
    _sample(con, d, 2, "明德楼110", "J4", present=40)   # 差 33%
    con.commit()
    A.merge_day(con, d)
    r = con.execute("SELECT flags FROM session").fetchone()
    assert "fluctuation" in json.loads(r["flags"])
    con.close()


def test_merge_is_idempotent():
    con = _fresh()
    d = "2026-11-03"
    _sample(con, d, 1, "崇德楼107", "J1", present=50)
    _sample(con, d, 2, "崇德楼107", "J1", present=52)
    con.commit()
    A.merge_day(con, d)
    n1 = con.execute("SELECT COUNT(*) FROM session").fetchone()[0]
    A.merge_day(con, d)
    n2 = con.execute("SELECT COUNT(*) FROM session").fetchone()[0]
    assert n1 == n2 == 1
    con.close()


def test_backfill_only_from_enrollment():
    con = _fresh()
    d = "2026-11-03"
    _sample(con, d, 1, "崇德楼107", "J1", present=50)
    _sample(con, d, 1, "厚德楼102", "J2", present=30)
    con.commit()
    A.merge_day(con, d)
    con.execute("INSERT INTO enrollment(jxbjh,xnxqh,expected,source,imported_at) VALUES('J1',?,60,'enrollment','x')",
                (A.XNXQH,))
    con.commit()
    filled, missing = A.backfill_expected(con)
    assert (filled, missing) == (1, 1)
    s = A.summary(con)
    assert s["sessionsCounted"] == 1          # 只有 J1 计入
    assert abs(s["rate"] - 50 / 60.0) < 1e-9
    con.close()


def test_week_anchor():
    assert A.week_of("2026-09-07") == 1
    assert A.week_of("2026-11-02") == 9


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    ok = 0
    for fn in fns:
        try:
            fn()
            print("ok   " + fn.__name__)
            ok += 1
        except AssertionError as e:
            print("FAIL " + fn.__name__ + "  " + str(e))
    print("\n%d/%d 通过" % (ok, len(fns)))
    sys.exit(0 if ok == len(fns) else 1)
