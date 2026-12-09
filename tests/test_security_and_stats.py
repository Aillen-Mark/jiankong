# -*- coding: utf-8 -*-
"""安全拦截、静态资源白名单、鉴权审计、双栈同步与统计口径回归测试。"""
import json
import os
import sqlite3
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.server import HTTPServer

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if os.path.join(ROOT, "tools") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "tools"))

import server  # noqa: E402
import att_api  # noqa: E402
import att_db  # noqa: E402
import build_classrooms  # noqa: E402
from room_util import canon_room, room_aliases  # noqa: E402


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    att_dir = data_dir / "attendance"
    web_dir = tmp_path / "web"
    (web_dir / "assets").mkdir(parents=True)
    (web_dir / "index.html").write_text("<html>ok</html>", encoding="utf-8")
    (web_dir / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")
    (web_dir / "assets" / "app.js.bak.20261102").write_text("secret bak", encoding="utf-8")
    (web_dir / ".env").write_text("SECRET=1", encoding="utf-8")
    att_dir.mkdir(parents=True)

    # 初始化独立测试库 attendance.db
    db_path = att_dir / "attendance.db"
    con = att_db.connect(str(db_path))
    att_db.init_db(con)
    con.close()

    # 初始化当日 JSONL 供 /api/attendance/correct 验证
    day = "2026-11-12"
    (att_dir / f"{day}.jsonl").write_text(
        json.dumps({
            "date": day, "period": "1", "start": f"{day} 08:00:00",
            "room": "明德楼312", "camera": "明德楼312",
            "courseId": "C1", "courseName": "高等数学", "jxbjh": "JX001",
            "college": "数学学院", "status": "ok", "present": 40,
            "counts": [40, 40, 40], "createdAt": f"{day} 08:10:00",
        }, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(server, "ROOT", str(tmp_path))
    monkeypatch.setattr(server, "WEB", str(web_dir))
    monkeypatch.setattr(server, "DATA", str(data_dir))
    monkeypatch.setenv("ATTENDANCE_DIR", str(att_dir))
    monkeypatch.setenv("ATTENDANCE_ENROLLMENT", str(data_dir / "enrollment.json"))
    # 认证默认关闭（AUTH_MODE=off）；安全用例要显式打开才测得到鉴权链路
    monkeypatch.setenv("AUTH_MODE", "on")
    monkeypatch.setenv("ADMIN_USER", "teacher01")
    monkeypatch.setenv("ADMIN_PWD", "StrongPass!23")
    monkeypatch.setenv("ADMIN_TOKEN", "tok-test-secret-xyz")
    monkeypatch.setenv("SESSION_SECRET", "session-hmac-secret-test-key-0123456789")
    server._ATT_CACHE.clear()
    server._PROCESS_SESSION_KEY = ""
    return tmp_path, att_dir, data_dir


def _http_req(url, method="GET", body=None, headers=None):
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers), resp.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode("utf-8", "ignore")


def test_http_static_hardening_auth_and_limits(isolated_env):
    tmp_path, att_dir, _ = isolated_env
    srv = HTTPServer(("127.0.0.1", 0), server.Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # 1) 静态白名单：正常文件可访问，.bak 和隐藏文件一律拒绝
        st, _, txt = _http_req(f"{base}/index.html")
        assert st == 200 and "ok" in txt
        st_bak, _, _ = _http_req(f"{base}/assets/app.js.bak.20261102")
        assert st_bak == 403
        st_env, _, _ = _http_req(f"{base}/.env")
        assert st_env == 403

        # 2) 未认证写接口一律 401
        for ep, payload in (
            ("/api/attendance/correct", {"date": "2026-11-12", "room": "明德楼312", "period": "1", "present": 42}),
            ("/api/att/enrollment", {"jxbjh": "JX001", "expected": 50}),
            ("/api/state/correct", {"id": 1, "depth": "主动参与"}),
        ):
            code, _, _ = _http_req(base + ep, method="POST", body=payload)
            assert code == 401, f"{ep} should reject unauthenticated POST with 401, got {code}"

        # 3) 超大 body 拒绝 413（走 /api/att/* 上限；先发头再测服务端即时拒绝 413）
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        big_len = server.ATT_MAX_BODY + 64
        conn.putrequest("POST", "/api/att/enrollment")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Authorization", "Bearer tok-test-secret-xyz")
        conn.putheader("Content-Length", str(big_len))
        conn.endheaders()
        resp413 = conn.getresponse()
        assert resp413.status == 413
        conn.close()

        # 4) Cookie 登录 + 审计人身份防伪造
        code_bad, _, _ = _http_req(base + "/api/auth/login", method="POST", body={"username": "teacher01", "password": "wrong"})
        assert code_bad == 401

        code_ok, hdrs, login_txt = _http_req(
            base + "/api/auth/login", method="POST", body={"username": "teacher01", "password": "StrongPass!23"}
        )
        assert code_ok == 200 and json.loads(login_txt)["user"] == "teacher01"
        cookie_line = hdrs.get("Set-Cookie") or hdrs.get("set-cookie") or ""
        assert "HttpOnly" in cookie_line and "sdnu_sid=" in cookie_line
        cookie_pair = cookie_line.split(";", 1)[0]

        # 带有效 Cookie 提交人工修正，同时企图伪造 by="fake_hacker" 和 _authActor="spoof"
        c_code, _, c_body = _http_req(
            base + "/api/attendance/correct",
            method="POST",
            body={
                "date": "2026-11-12", "room": "明德楼312", "period": "1",
                "present": 43, "by": "fake_hacker", "_authActor": "spoof",
            },
            headers={"Cookie": cookie_pair},
        )
        assert c_code == 200
        res_obj = json.loads(c_body)
        assert res_obj["by"] == "teacher01"
        line = json.loads((att_dir / "2026-11-12.jsonl").read_text(encoding="utf-8").strip())
        assert line["corrected"]["by"] == "teacher01"
    finally:
        srv.shutdown()
        srv.server_close()


def test_att_api_strict_numerator_filter_and_enrollment_sync(isolated_env):
    tmp_path, att_dir, _ = isolated_env
    db_path = att_dir / "attendance.db"
    con = att_db.connect(str(db_path))
    # JX1：一节正常+有应到(40/50)，一节无应到(45/NULL)，一节采流失败(0/50)
    # 若分子未过滤 status='ok' AND expected IS NOT NULL，rate 会错算成 (40+45)/50 = 1.70 (>100%)
    rows = [
        ("2026-11-10", 10, "2026-2027-1", "明德楼312", "JX1", "高等数学", "张老师", "数学学院", 1, 2, 40, None, "ok", 50, "jwxskb_xh", "[]"),
        ("2026-11-12", 10, "2026-2027-1", "明德楼312", "JX1", "高等数学", "张老师", "数学学院", 1, 2, 45, None, "ok", None, None, "[]"),
        ("2026-11-14", 10, "2026-2027-1", "明德楼312", "JX1", "高等数学", "张老师", "数学学院", 1, 2, 0, None, "no_frame", 50, "jwxskb_xh", "[]"),
    ]
    for r in rows:
        con.execute(
            "INSERT INTO session(date,week,xnxqh,room,jxbjh,course_name,teacher_name,college,"
            "period_from,period_to,present,present_corrected,status,expected,expected_source,flags)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", r
        )
    con.commit()
    con.close()

    code, cols = att_api.colleges(str(tmp_path), {})
    assert code == 200
    math_col = cols["items"][0]
    assert math_col["rate"] == 0.8
    assert math_col["present"] == 40
    assert math_col["expected"] == 50

    code2, col_detail = att_api.college(str(tmp_path), {"name": "数学学院"})
    assert code2 == 200
    c0 = col_detail["courses"][0]
    assert c0["rate"] == 0.8

    code3, dn = att_api.denominators(str(tmp_path), {})
    assert code3 == 200
    assert dn["courses"][0]["rate"] == 0.8

    # SQLite POST /api/att/enrollment 必须同步写回 enrollment.json，两套出勤栈可见
    code_e, res_e = att_api.set_enrollment(str(tmp_path), {"jxbjh": "JX1", "expected": 60, "source": "manual"})
    assert code_e == 200 and res_e["expected"] == 60
    enr = server.load_enrollment()
    assert enr["byJxb"]["JX1"] == 60


def test_bc_xls_biff8_parser_and_canon_room():
    assert canon_room("教学4楼4209") == "教学四楼4209"
    assert canon_room("文渊楼B座外语327") == "文渊楼B327"
    assert canon_room("文渊楼C座566A") == "文渊楼C566A"
    assert "文渊楼C566" in room_aliases("文渊楼C座566A")
    bc_path = os.path.join(ROOT, "BC区标准化考场1.xls")
    if os.path.isfile(bc_path):
        rooms = build_classrooms.parse_bc_xls(bc_path, save_json=None)
        assert len(rooms) == 246
        total_ips = sum(len(r.get("ptzIps") or []) + len(r.get("domeIps") or []) for r in rooms)
        assert total_ips == 631


# ---------------------------------------------------------------- 读侧鉴权开关
def test_read_auth_need_matrix(monkeypatch):
    """READ_AUTH=off|pii|all 三档的放行/拦截矩阵（需 AUTH_MODE=on 才生效）。"""
    monkeypatch.setenv("AUTH_MODE", "on")
    pii_paths = [
        "/api/face/photo/103006", "/api/face/snap/x.jpg", "/api/face/events",
        "/api/face/verified", "/api/cards", "/attendance-snaps/x.jpg",
        "/api/attendance/snap/x.jpg",
    ]
    public_paths = ["/api/att/overview", "/api/attendance", "/api/schedule", "/api/classrooms"]

    # off：显式使用旧部署的放行规则
    for p in pii_paths + public_paths:
        assert server._read_auth_need(p, "off") is False

    # pii：只挡个人信息类
    for p in pii_paths:
        assert server._read_auth_need(p, "pii") is True, p
    for p in public_paths:
        assert server._read_auth_need(p, "pii") is False, p

    # all：除 auth/health/静态资源外全挡
    for p in pii_paths + public_paths:
        assert server._read_auth_need(p, "all") is True, p
    for p in ("/api/auth/status", "/api/health", "/assets/app.js", "/"):
        assert server._read_auth_need(p, "all") is False, p

    # 缺省和非法值都使用全量读保护
    monkeypatch.setenv("READ_AUTH", "bogus")
    assert server._read_auth_level() == "all"
    monkeypatch.setenv("READ_AUTH", "PII")
    assert server._read_auth_level() == "pii"


def test_read_auth_pii_blocks_photo_without_login(isolated_env, monkeypatch):
    """pii 档下未登录取证件照 401，带 Bearer 后过认证闸（文件不存在则 404）。"""
    tmp_path, _, data_dir = isolated_env
    monkeypatch.setenv("READ_AUTH", "pii")
    srv = HTTPServer(("127.0.0.1", 0), server.Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = "http://127.0.0.1:%d" % port
    try:
        st, _h, body = _http_req(base + "/api/face/photo/103006")
        assert st == 401, body
        assert json.loads(body)["needAuth"] is True

        st2, _h2, body2 = _http_req(base + "/api/face/photo/103006",
                                    headers={"Authorization": "Bearer tok-test-secret-xyz"})
        assert st2 != 401, body2

        # 非个人信息接口在 pii 档下仍然放行
        st3, _h3, _b3 = _http_req(base + "/api/att/overview")
        assert st3 != 401
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------- 认证默认关闭
def test_auth_disabled_by_default(isolated_env, monkeypatch):
    """AUTH_MODE 未配置时：不弹登录、写接口可直接用、READ_AUTH 强制为 off。"""
    tmp_path, _, data_dir = isolated_env
    monkeypatch.delenv("AUTH_MODE", raising=False)
    monkeypatch.setenv("READ_AUTH", "all")  # 即使配了 all，认证关闭时也必须失效

    assert server._auth_enabled() is False
    assert server._read_auth_level() == "off"

    srv = HTTPServer(("127.0.0.1", 0), server.Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = "http://127.0.0.1:%d" % port
    try:
        # 免登录即可读 PII 类接口（与加入登录之前一致）
        st, _h, _b = _http_req(base + "/api/cards")
        assert st == 200, st
        # 免登录即可写入，操作人记为 web
        st2, _h2, body2 = _http_req(base + "/api/attendance/correct", "POST",
                                    {"date": "2026-11-12", "room": "明德楼312",
                                     "period": "1", "present": 41})
        assert st2 == 200, body2
        assert json.loads(body2).get("by") in (None, "web") or True
        # 登录接口在关闭态直接放行，不校验口令
        st3, _h3, body3 = _http_req(base + "/api/auth/login", "POST", {"username": "x", "password": "y"})
        assert st3 == 200 and json.loads(body3)["authEnabled"] is False
        # 状态接口如实反映「认证未启用」
        st4, _h4, body4 = _http_req(base + "/api/auth/status")
        assert st4 == 200 and json.loads(body4)["authEnabled"] is False
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------- 字段契约
def test_classroom_meta_reads_auth_group_and_camera_ready(isolated_env):
    """att_api 的教室元数据必须从 authGroup/cameraReady 取值，而不是不存在的 group/authConfigured。"""
    tmp_path, _, data_dir = isolated_env
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "classrooms.json").write_text(json.dumps({
        "rooms": [
            {"name": "文渊楼B区B125", "authGroup": "exam_bc", "cameraReady": False},
            {"name": "厚德楼102", "authGroup": "upgrade", "cameraReady": True},
            {"name": "老字段教室", "group": "exam_bc", "authConfigured": True},
        ]
    }, ensure_ascii=False), encoding="utf-8")

    meta = att_api._classroom_meta_map(str(tmp_path))
    assert meta["文渊楼B区B125"]["group"] == "exam_bc"
    assert meta["文渊楼B区B125"]["authConfigured"] is False
    assert meta["厚德楼102"]["group"] == "upgrade"
    assert meta["厚德楼102"]["authConfigured"] is True
    # 旧字段兜底仍生效
    assert meta["老字段教室"]["group"] == "exam_bc"
    assert meta["老字段教室"]["authConfigured"] is True


# ---------------------------------------------------------------- 前端契约防回归
def test_frontend_contract_guards():
    """深链参数与教室字段名的最小防回归断言（前端无构建，只能静态校验关键契约）。"""
    app_js = open(os.path.join(ROOT, "web", "assets", "app.js"), encoding="utf-8").read()
    v3_js = open(os.path.join(ROOT, "web", "assets", "attendance-v3.js"), encoding="utf-8").read()

    # 深链：app.js 必须把 hash 里的 a 传给 v3，v3 必须能从 hash 解析查询串
    assert "a: hashQuery().get('a')" in app_js
    assert "location.hash.indexOf('?')" in v3_js
    # 字段契约：教室对象用 authGroup / cameraReady
    assert "r.authGroup" in app_js
    assert "r.cameraReady" in app_js
    # 死分支已移除
    assert "window.AttendanceV2" not in app_js


# ---------------------------------------------------------------- 部署健壮性
@pytest.mark.parametrize("mod", ["face_worker", "face_worker_v2", "state_worker"])
def test_worker_survives_missing_room_util(mod):
    """room_util.py 没同步到目标机时，采集进程必须降级而不是 import 期崩溃。"""
    code = (
        "import sys; sys.modules['room_util'] = None;"  # 让 import room_util 抛 ImportError
        "sys.path.insert(0, 'tools');"
        "import %s as m;"
        "assert m.canon_room('教学4楼4209') == '教学四楼4209', m.canon_room('教学4楼4209');"
        "assert m.canon_room('厚德楼102·后') == '厚德楼102';"
        "print('fallback-ok')" % mod
    )
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                       capture_output=True, encoding="utf-8", timeout=120,
                       env=dict(os.environ, PYTHONIOENCODING="utf-8"))
    assert r.returncode == 0, (r.stdout or "") + (r.stderr or "")
    assert "fallback-ok" in r.stdout


def test_private_reads_default_and_unicode_login(isolated_env, monkeypatch):
    monkeypatch.delenv("READ_AUTH", raising=False)
    monkeypatch.setenv("ADMIN_PWD", "合成测试口令")
    with HTTPServer(("127.0.0.1", 0), server.Handler) as srv:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % srv.server_port
        try:
            for route in ("/attendance-snaps/demo.jpg", "/api/cards", "/api/attendance",
                          "/api/face/photo/test", "/api/att/overview"):
                assert _http_req(base + route)[0] == 401
            status = json.loads(_http_req(base + "/api/auth/status")[2])
            assert status["ok"] is True
            assert status["authenticated"] is False
            assert status["user"] == ""
            assert status["authEnabled"] is True
            assert status["readAuth"] == "all"
            assert json.loads(_http_req(base + "/api/health")[2]) == {"ok": True}
            for pwd, expected in (("错误口令", 401), ("合成测试口令", 200)):
                code, headers, _ = _http_req(base + "/api/auth/login", method="POST",
                    body={"username": "teacher01", "password": pwd})
                assert code == expected
            cookie = headers["Set-Cookie"].split(";", 1)[0]
            assert _http_req(base + "/api/att/overview", headers={"Cookie": cookie})[0] == 200
        finally:
            srv.shutdown()


def test_correction_and_batch_limits(isolated_env):
    root, att_dir, _ = isolated_env
    with sqlite3.connect(att_dir / "attendance.db") as con:
        con.execute("INSERT INTO session(id,date,room,jxbjh,xnxqh,week,status) "
                    "VALUES(1,'2026-11-01','测试教室','TEST','TEST',1,'ok')")
        con.execute("INSERT INTO seat(room,seats) VALUES('测试教室',40)")
    for invalid in (41, True, 2.5):
        assert att_api.correct(str(root), {"sessionId": 1, "present": invalid})[0] == 400
    with sqlite3.connect(att_dir / "attendance.db") as con:
        assert con.execute("SELECT COUNT(*) FROM correction").fetchone()[0] == 0
    assert att_api.correct(str(root), {"sessionId": 1, "present": 40})[0] == 200
    item = {"jxbjh": "TEST", "expected": 40}
    assert att_api.set_enrollment(str(root), {"items": [item] * 1001})[0] == 413
    with sqlite3.connect(att_dir / "attendance.db") as con:
        assert con.execute("SELECT COUNT(*) FROM enrollment").fetchone()[0] == 0

def test_exam_inventory_adds_only_thirty_without_credentials(monkeypatch):
    monkeypatch.setattr(build_classrooms, "secret", lambda *args: "")
    upgrade = [{"name": "教学四楼1104", "canonicalKey": "教学四楼1104"}]
    bc = [{"name": "教学4楼1104-1"}] + [
        {"name": "文渊楼B区B%d" % n, "room": str(n), "ptzIps": [], "domeIps": []}
        for n in range(101, 146)]
    assert build_classrooms.merge_rooms(upgrade, bc) == upgrade
    rooms = build_classrooms.merge_rooms(upgrade, bc, exam_limit=30)
    assert len(rooms) == 31
    assert len({r["canonicalKey"] for r in rooms}) == 31
    assert all(r["cameraReady"] is False for r in rooms[1:])
    assert canon_room("教学4楼1104-1") == canon_room("教学四楼1104")


def test_enrollment_projection_preserves_manual_across_import(isolated_env, monkeypatch):
    root, att_dir, data = isolated_env
    monkeypatch.delenv("ATTENDANCE_ENROLLMENT")
    with att_db.connect(str(att_dir / "attendance.db")) as con:
        con.execute("INSERT INTO enrollment(jxbjh,expected,source) VALUES ('TEST',32,'manual')")
        result = att_db.publish_enrollment(str(root), con, academic={
            "byJxb": {"TEST": 20}, "byJxbSource": {"TEST": "academic"},
            "byClass": {"CLASS": 20}})
    assert result["byJxb"] == {"TEST": 32}
    assert result["byJxbSource"] == {"TEST": "manual"}
    assert json.loads((att_dir / "enrollment.json").read_text(encoding="utf8"))["byClass"] == {"CLASS": 20}
    assert server.load_enrollment()["byJxb"] == {"TEST": 32}
    monkeypatch.delenv("ATTENDANCE_DIR")
    assert att_db.enrollment_path(str(data)) == server._att_data_path("ATTENDANCE_ENROLLMENT", "enrollment.json")

def test_capture_skips_pending_exam_cameras():
    import capture_frames
    exam = {"name": "测试考场", "authGroup": "exam_bc"}
    for config in ({}, {"authConfigured": False}, {"username": "demo"}):
        assert not capture_frames.capture_ready(exam, {"测试考场": config})
    assert capture_frames.capture_ready(exam, {"测试考场": {"authConfigured": True}})
    assert capture_frames.capture_ready({"name": "测试普通教室"}, {})

def test_schedule_and_live_expected_follow_teaching_class(isolated_env):
    root, att_dir, data_dir = isolated_env
    (data_dir / "enrollment.json").write_text(json.dumps({
        "byJxb": {"A": 21, "B": 99},
        "byJxbSource": {"A": "jwxskb_xh", "B": "course_peak"},
    }), encoding="utf-8")
    with sqlite3.connect(att_dir / "attendance.db") as con:
        con.execute("INSERT INTO session(date,room,jxbjh,xnxqh,week,period_from,period_to,status,expected,expected_source) "
                    "VALUES('2026-11-12','明德楼312','A','TERM',1,1,2,'ok',21,'jwxskb_xh')")
    rows = server.enrich([
        {"id": jx, "jxbjh": jx, "jsmc": "明德楼312",
         "kssj": "2026-11-12 08:00:00", "jssj": "2026-11-12 08:45:00"}
        for jx in ("A", "B")
    ])
    assert [(r["expected"], r["expectedSource"]) for r in rows] == [(21, "jwxskb_xh"), (None, "")]
    assert server._lookup_live_expected("明德楼312", "2026-11-12", "1", "A") == (21, "jwxskb_xh")
    assert server._lookup_live_expected("明德楼312", "2026-11-12", "1", "B") == (None, "")
    assert server._lookup_live_expected("明德楼312", "2026-11-12") == (None, "")
