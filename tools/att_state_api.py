#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把「听课状态」API 挂进 server.py 的适配层。

为什么要单独一个适配文件
------------------------
server.py 是一�� 3000 行的单文件服务，直接往里塞状态相关的代码会让它更难维护。
所以这里把所有状态相关的接口收敛到一个模块里，server.py 只需要加两行：

    # server.py 顶部（import 区）
    import att_state_api            # tools/att_state_api.py

    # server.py 的 do_GET 里（静态文件之前）
    if p.startswith("/api/state/"):
        return self.send_json(att_state_api.dispatch(ROOT, p, q))

这样：
  · 状态逻辑全部在 tools/att_state_api.py 里，改状态功能不用碰 server.py
  · server.py 的改动只有两行，风险极低
  · 状态模块不存在时（还没部署），server.py 照常工作，只是状态接口 404

它同时挂载了「应到人数基准」相关的两个接口，因为分母和状态是一件事的两面：
分母决定「缺勤几人」，状态决定「来的人是什么状态」。
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

try:
    import att_state
except Exception:  # noqa: BLE001
    att_state = None


# ---------------------------------------------------------------- 应到人数

def _enrollment_report(root, query):
    """缺分母清单：哪些课还差人数、差在哪、建议怎么补。"""
    if att_state is None:
        return {"ok": False, "error": "att_state 未加载"}
    try:
        import build_enrollment
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "build_enrollment 未加载: %s" % e}
    try:
        con = build_enrollment.connect(root)
        if con is None:
            return {"ok": False, "error": "尚未建立出勤数据库"}
        try:
            rep = build_enrollment.report(root, con)
        finally:
            con.close()
        rep["ok"] = True
        return rep
    except Exception as e:  # noqa: BLE001
        # 数据库还没建好（首次部署、或表还没初始化）时不该报 500，
        # 返回「数据未就绪」并说清原因
        return {"ok": False, "ready": False,
                "error": "%s: %s" % (type(e).__name__, e),
                "hint": "出勤数据库尚未初始化，状态采集启动后会自动建表"}


def _enrollment_catalog(root, query):
    """课程 × 班级 清单 —— 教务选课名单导入时的对照表。

    用法：把这个清单导给教务，让对方按「课程号 + 班级」填人数，
    再用 tools/build_enrollment.py --import 导回来。
    """
    if att_state is None:
        return {"ok": False, "error": "att_state 未加载"}
    try:
        import build_enrollment
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "build_enrollment 未加载: %s" % e}
    idx = build_enrollment.course_class_index(root)
    seats = build_enrollment.seat_upper(root)
    items = []
    for (kch, b), e in idx.items():
        items.append({
            "jxbjh": e["jxbjh"],
            "courseId": kch,
            "courseName": e["courseName"],
            "classNo": b,
            "className": e["className"],
            "college": e["college"],
            "rooms": e["rooms"],
            "sessions": e["sessions"],
        })
    items.sort(key=lambda x: (-x["sessions"], x["courseId"]))
    return {
        "ok": True,
        "total": len(items),
        "seatRooms": len(seats),
        "items": items,
        "howto": (
            "把这份清单交给教务，按「课程号 + 班级」填上应到人数，"
            "导出为 CSV（课程号,班级号,人数）后用 "
            "tools/build_enrollment.py --import 导回，"
            "或直接调 POST /api/att/enrollment 逐条写入。"
        ),
    }


# ---------------------------------------------------------------- 分发

def dispatch(root, path, query):
    """统一的 GET 分发。返回 (status, payload)。"""
    q = {}
    for k, v in (query or {}).items():
        q[k] = v[0] if isinstance(v, (list, tuple)) and v else v

    if path == "/api/state/enrollment-report":
        return 200, _enrollment_report(root, q)
    if path == "/api/state/enrollment-catalog":
        return 200, _enrollment_catalog(root, q)

    if att_state is None:
        return 404, {"ok": False, "error": "状态模块未部署"}

    fn = att_state.GET_ROUTES.get(path)
    if not fn:
        return 404, {"ok": False, "error": "unknown path: %s" % path}
    try:
        return fn(root, q)
    except Exception as e:  # noqa: BLE001
        return 500, {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


def dispatch_post(root, path, body):
    """POST 分发（目前只有人工修正状态结论）。"""
    if att_state is None:
        return 404, {"ok": False, "error": "状态模块未部署"}
    fn = getattr(att_state, "POST_ROUTES", {}).get(path)
    if not fn:
        return 404, {"ok": False, "error": "unknown path: %s" % path}
    try:
        return fn(root, body if isinstance(body, dict) else {})
    except Exception as e:  # noqa: BLE001
        return 500, {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
