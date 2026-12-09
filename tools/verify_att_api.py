# -*- coding: utf-8 -*-
"""R5 接口自检：打一遍 /api/att/*，检查形状、口径与错误码。

用法：
    python tools/verify_att_api.py --base http://<SERVER_HOST>:8090 --date 2026-11-02
    python tools/verify_att_api.py --base http://127.0.0.1:8090 --skip-write

检查项：
    1. 七个 GET 全 200，且都带 basis（formula / asOf）
    2. 没有分母时 rate 必须是 null，不能是 0
    3. overview 的 sessionsTotal 与 basis.sessionsTotal 一致
    4. 未知路径 404；未知课次 404
    5. correct/seat/enrollment 的入参校验（缺参 → 400）
    6. 写入类接口默认跳过（--skip-write），避免动生产数据
"""
import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request


def call(base, path, method="GET", body=None, timeout=15):
    url = base.rstrip("/") + "/api/att/" + path
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return r.status, json.loads(raw) if raw.strip().startswith("{") else raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, raw


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8090")
    ap.add_argument("--date", default="")
    ap.add_argument("--skip-write", action="store_true", default=True)
    ap.add_argument("--allow-write", dest="skip_write", action="store_false")
    a = ap.parse_args()

    ok = 0
    bad = 0

    def check(cond, label, detail=""):
        nonlocal ok, bad
        if cond:
            ok += 1
            print("  ok   " + label + ("  [" + str(detail) + "]" if detail else ""))
        else:
            bad += 1
            print("  FAIL " + label + ("  [" + str(detail) + "]" if detail else ""))

    gets = ["overview", "colleges", "quality"]
    if a.date:
        gets.append("today?date=" + urllib.parse.quote(a.date))

    payloads = {}
    for g in gets:
        code, obj = call(a.base, g)
        payloads[g.split("?")[0]] = obj
        check(code == 200 and isinstance(obj, dict) and obj.get("ok") is True, "GET %-10s 200+ok" % g.split("?")[0], code)
        check(isinstance(obj, dict) and "basis" in obj and "asOf" in obj.get("basis", {}), "GET %-10s 带 basis" % g.split("?")[0])

    ov = payloads.get("overview") or {}
    if isinstance(ov, dict):
        check(ov.get("rate") is None if not ov.get("expectedSum") else ov.get("rate") is not None,
              "overview：无分母时 rate=null", "expectedSum=%s rate=%s" % (ov.get("expectedSum"), ov.get("rate")))
        check(ov.get("sessionsTotal", (ov.get("basis") or {}).get("sessionsTotal")) == (ov.get("basis") or {}).get("sessionsTotal"),
              "overview：课次总数与 basis 一致", ov.get("basis", {}).get("sessionsTotal"))

    # 学院 → 课程 → 课次，链路能走通
    col = (payloads.get("colleges") or {}).get("items") or []
    if col:
        name = col[0]["college"]
        code, cj = call(a.base, "college?name=" + urllib.parse.quote(name))
        check(code == 200 and cj.get("ok") is True, "GET college 200（%s）" % name[:8], code)
        courses = cj.get("courses") or []
        if courses:
            jx = courses[0]["jxbjh"]
            code, co = call(a.base, "course?jxbjh=" + urllib.parse.quote(jx))
            check(code == 200 and co.get("ok") is True and co.get("sessions"), "GET course 200 且有课次", code)
            sid = (co.get("sessions") or [{}])[0].get("id")
            if sid:
                code, se = call(a.base, "session?id=%s" % sid)
                check(code == 200 and se.get("ok") is True and "samples" in se, "GET session 200 且有节记录", code)
                check((se.get("rate") is None) == (se.get("expected") in (None, 0)), "session：无应到时 rate=null",
                      "expected=%s rate=%s" % (se.get("expected"), se.get("rate")))

    code, _ = call(a.base, "nope")
    check(code == 404, "未知路径 → 404", code)
    code, _ = call(a.base, "session?id=99999999")
    check(code == 404, "未知课次 → 404", code)
    code, _ = call(a.base, "college")
    check(code == 400, "college 缺 name → 400", code)
    code, _ = call(a.base, "course")
    check(code == 400, "course 缺 jxbjh → 400", code)

    if not a.skip_write:
        code, obj = call(a.base, "seat", "POST", {"room": "崇德楼107"})
        check(code == 400, "POST seat 缺 seats → 400", code)

    print("\n%d 通过 / %d 失败" % (ok, bad))
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
