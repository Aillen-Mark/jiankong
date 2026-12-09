#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""课堂行为评分 worker —— 定时抓学生席画面 → 打分 → data/behavior/<教室号>-<日期>.json

页面 /behavior（#/behavior）读的就是 data/behavior/*.json，本 worker 负责持续生产这些文件。

口径与 2026-11-03 那批人工结果一致：
  · 摄像头：前摄（面向学生席），与听课状态 worker 同一路
  · 帧数：默认 10 帧，间隔 0.8s（连续抓帧，避免 RTSP 缓冲拿到旧画面）
  · 模型：behavior.py 的 YOLO person 检测 + 座位时序分类（不是头部检测）

选教室策略：
  1) --rooms 指定则只跑这些教室
  2) 否则优先跑「此刻有课」的教室（按课表缓存）
  3) 再按 --all-rooms 用游标轮转补齐，保证没课表的教室也有当天数据

用法（生产用 /opt/head-train/venv，那个环境才有 torch/ultralytics）：
  /opt/head-train/venv/bin/python3 tools/behavior_worker.py --root /opt/reid-web --once
  /opt/head-train/venv/bin/python3 tools/behavior_worker.py --once --rooms 厚德楼106 --device cuda
"""
import argparse
import datetime as dt
import json
import os
import shutil
import sys
import tempfile
import time

ROOT_DEFAULT = "/opt/reid-web"
_TOOLS = os.path.join(ROOT_DEFAULT, "tools")
if _TOOLS not in sys.path:
    sys.path.insert(0, _TOOLS)

import behavior  # noqa: E402

# 复用听课状态 worker 的摄像头配置与抓帧逻辑（同一路前摄、同一套 RTSP 参数）
from state_worker import (  # noqa: E402
    capture_rtsp,
    load_camera_cfg,
    load_schedule,
    norm_room,
    parse_dt,
    rtsp_url,
    today,
)


def log(msg):
    sys.stdout.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    sys.stdout.flush()


# ---------------------------------------------------------------- 模型缓存
_MODEL = None
_ORIG_LOAD_MODEL = behavior.load_model


def _cached_load_model(weights=None):
    """behavior.analyze_images 每次都会 load_model；一次运行要跑多间教室，
    这里缓存住，避免每间教室重新加载一次 YOLO。"""
    global _MODEL
    if _MODEL is None:
        _MODEL = _ORIG_LOAD_MODEL(weights)
    return _MODEL


behavior.load_model = _cached_load_model


# ---------------------------------------------------------------- 工具
def room_key(room_name, date):
    """教室名 → 结果键：取数字部分，与既有 key 口径一致（教学4楼4230 → 4230-日期）。"""
    digits = "".join(ch for ch in (room_name or "") if ch.isdigit())
    return "%s-%s" % (digits or (room_name or "room"), date)


def cursor_state(root):
    p = os.path.join(root, "data", "behavior", ".cursor.json")
    try:
        with open(p, encoding="utf-8") as f:
            return p, int(json.load(f).get("idx") or 0)
    except Exception:  # noqa: BLE001
        return p, 0


def save_cursor(p, idx):
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"idx": int(idx), "ts": time.strftime("%Y-%m-%d %H:%M:%S")}, f)
    except Exception:  # noqa: BLE001
        pass


def rooms_with_class(rows, now):
    """课表里此刻正在上课的教室名（已归一化）。"""
    out = []
    for r in rows:
        s, e = parse_dt(r.get("kssj")), parse_dt(r.get("jssj"))
        if not s or not e or not (s <= now <= e):
            continue
        for fld in ("jsmc", "jsbh"):
            nm = norm_room(r.get(fld))
            if nm and nm not in out:
                out.append(nm)
    return out


# ---------------------------------------------------------------- 单间分析
def analyze_room(root, cfg, room_name, cam, date, args):
    """抓帧 → behavior.analyze_images → 落盘。返回 (ok, msg)。"""
    frames, err = capture_rtsp(rtsp_url(cfg, cam), args.frames, args.gap,
                               warmup=3, tag=room_name)
    if not frames or len(frames) < args.min_frames:
        return False, "抓帧不足(%s/%d)" % (err or "ok", len(frames))

    tmp = tempfile.mkdtemp(prefix="beh_")
    paths = []
    try:
        for i, fr in enumerate(frames):
            p = os.path.join(tmp, "%s_f%d.jpg" % (room_key(room_name, date), i))
            if behavior.imwrite(p, fr, quality=88):
                paths.append(p)
        if len(paths) < args.min_frames:
            return False, "落图不足(%d)" % len(paths)

        result = behavior.analyze_images(paths, conf=args.conf, imgsz=args.imgsz,
                                         device=args.device)
        if not isinstance(result, dict) or result.get("error"):
            return False, "分析失败(%s)" % (result or {}).get("error")

        # 空教室不落盘：否则页面会被一堆 real_seats=0 / on_task=None 的假 0 分刷掉
        real = result.get("real_seats") or 0
        if real < args.min_seats:
            return False, "空场跳过(真实座位=%s < %s)" % (real, args.min_seats)

        key = room_key(room_name, date)
        result["key"] = key
        meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
        meta.update({
            "room": room_name,
            "date": date,
            "captured_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "source": "behavior_worker",
            "device": args.device,
            "frames": len(paths),
        })
        result["meta"] = meta
        behavior.save_result(key, result)
        return True, "nframes=%s 真实座位=%s 站立=%s on_task=%s" % (
            result.get("nframes"), result.get("real_seats"),
            result.get("standing_count"), result.get("overall_on_task"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser(description="课堂行为评分 worker")
    ap.add_argument("--root", default=ROOT_DEFAULT)
    ap.add_argument("--cameras", default="/opt/cameras.json")
    ap.add_argument("--date", default="")
    ap.add_argument("--rooms", default="", help="逗号分隔；留空则按课表/轮转挑选")
    ap.add_argument("--max-rooms", type=int, default=6, help="单次最多分析几间（默认 6）")
    ap.add_argument("--all-rooms", action="store_true", help="课表没课也用游标轮转补齐")
    ap.add_argument("--frames", type=int, default=10)
    ap.add_argument("--min-frames", type=int, default=6)
    ap.add_argument("--min-seats", type=int, default=1,
                    help="真实座位数低于此值视为空场，不写结果（默认 1）")
    ap.add_argument("--gap", type=float, default=0.8)
    ap.add_argument("--imgsz", type=int, default=1920)
    ap.add_argument("--conf", type=float, default=0.25)
    ap.add_argument("--device", default="cuda", help="cuda 或 cpu")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--interval", type=int, default=600)
    args = ap.parse_args()

    root = args.root
    date = args.date or today()
    cfg = load_camera_cfg(root)
    cams = cfg.get("cameras") or {}
    if not cams:
        log("没有可用的前摄配置（%s），退出" % args.cameras)
        return 0
    log("课堂行为评分 worker 启动：%d 间可分析教室，日期 %s，设备 %s" % (len(cams), date, args.device))

    while True:
        now = dt.datetime.now()
        rows, src = load_schedule(root, date)
        log("课表 %s：%d 行（来源 %s）" % (date, len(rows), src))

        targets = []
        only = [norm_room(x) for x in (args.rooms or "").split(",") if x.strip()]
        if only:
            targets = [r for r in only if r in cams]
            log("按 --rooms 指定 %d 间" % len(targets))
        else:
            cls_rooms = rooms_with_class(rows, now)
            targets = [r for r in cls_rooms if r in cams][:args.max_rooms]
            log("此刻有课且可分析：%d 间" % len(targets))
            if args.all_rooms and len(targets) < args.max_rooms:
                cpath, idx = cursor_state(root)
                names = sorted(cams.keys())
                need = args.max_rooms - len(targets)
                for k in range(need):
                    nm = names[(idx + k) % len(names)]
                    if nm not in targets:
                        targets.append(nm)
                save_cursor(cpath, (idx + need) % max(1, len(names)))
                log("轮转补齐后共 %d 间" % len(targets))

        if not targets:
            log("本次没有需要分析的教室（无课；可加 --all-rooms）")
        ok = fail = 0
        for room_name in targets:
            cam = cams.get(room_name)
            if not cam:
                continue
            t0 = time.time()
            try:
                good, msg = analyze_room(root, cfg, room_name, cam, date, args)
            except Exception as e:  # noqa: BLE001
                good, msg = False, "异常 %s: %s" % (type(e).__name__, e)
            if good:
                ok += 1
                log("  ✓ %s（%.1fs）%s" % (room_name, time.time() - t0, msg))
            else:
                fail += 1
                log("  ✗ %s %s" % (room_name, msg))
        log("本轮完成：成功 %d / 失败 %d" % (ok, fail))

        if args.once:
            return 0
        time.sleep(max(30, args.interval))


if __name__ == "__main__":
    sys.exit(main())
