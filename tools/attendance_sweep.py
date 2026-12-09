#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全教室定时巡检（不依赖课表）—— 补 count_worker 的盲区

为什么需要这个：
    count_worker 只在「课表上有课、且教室落在 36 间改造清单内」时抓拍。
    但现实里经常出现课表与实况不一致：
      - 周日/节假日补课，教务课表里查不到
      - 研究生/成教课程没接进课表接口
      - 临时调课、借教室
    这些场景 count_worker 全抓不到（实测 2026-11-01 周日：288 节课里只有 3 节
    落在改造教室）。本脚本绕过课表，按固定时间点把 36 间全部巡检一遍。

与 count_worker 的关系：
    - 写**同一个** data/attendance/YYYY-MM-DD.jsonl，字段一致，接口/页面直接能读
    - 用 `source="sweep"` 区分来源，`period=""` 表示不绑定节次
    - 同一个 (date, room, period, 时刻分钟) 幂等，不会重复写
    - 抓拍/计数/写盘全部复用同一套逻辑口径，保证两条链路数据可比

用法：
    # 巡检一次（cron 调用）
    python tools/attendance_sweep.py --root /opt/reid-web --once

    # 指定教室 / 调参
    python tools/attendance_sweep.py --root /opt/reid-web --once --rooms 明德楼310,崇德楼320
    python tools/attendance_sweep.py --root /opt/reid-web --once --shots 3 --conf 0.35

    # cron：工作日+周末 每两小时巡检一次（覆盖补课与自习）
    0 8,10,12,14,16,18,20 * * * /opt/face/python/bin/python3 /opt/reid-web/tools/attendance_sweep.py --root /opt/reid-web --once >> /opt/reid-web/data/attendance/sweep.log 2>&1

资源约束（与 face-worker / count-worker 共存）：
    - 并发 2（硬上限），单次抓 3 帧取中位数
    - cv2.setNumThreads(1)
    - 建议 systemd 里再套 Nice=12 / CPUWeight=40（比 count-worker 更低）
"""
import argparse
import datetime as dt
import json
import os
import sys
import threading
import time

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import numpy as np
import cv2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from count_lib import Counter, DualCounter  # noqa: E402

DEFAULTS = {
    "model": "data/models/head_yolov8s_960.onnx",
    "input_size": 960,
    "conf": 0.35,
    "nms": 0.5,
    "shots": 3,
    "shot_gap": 3.0,
    "warmup_frames": 5,
    "workers": 2,
}

_LOCK = threading.Lock()
_INFER_LOCK = threading.Lock()
_SEEN = set()

# 写进 jsonl 的 model 字段：必须反映**实际运行配置**，别再硬编码。
# 之前写死成 "head_yolov8s_960-960-1x1@0.35"，导致看数据的人误判成「只跑了单配置」。
_MODEL_TAG = "head_yolov8s_960-960-1x1@0.35"


def _parse_tiles(s):
    """'2x2' -> (2, 2)；非法回落 (1, 1)。"""
    try:
        a, b = str(s).lower().split("x")
        return (max(1, int(a)), max(1, int(b)))
    except Exception:
        return (1, 1)


def log(msg):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default if default is not None else {}


def append_jsonl(path, record):
    """原子追加：读全量 -> 判重 -> 追加 -> 临时文件 -> os.replace。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with _LOCK:
        rows = []
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    rows = [json.loads(l) for l in f if l.strip()]
            except Exception:
                rows = []
        key = (record.get("date"), record.get("room"), record.get("period"), record.get("slot"))
        for r in rows:
            if (r.get("date"), r.get("room"), r.get("period"), r.get("slot")) == key:
                return False
        rows.append(record)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return True


def rtsp_of(cam_cfg, room_name, ip_field):
    """拼前摄 RTSP 主码流（支持单摄像头凭据/端口/路径覆盖）。"""
    import urllib.parse

    front = cam_cfg.get("_front") or {}
    cam = front.get(room_name) or {}
    if cam.get("rtsp"):
        return cam["rtsp"]
    tpl = (cam.get("path") or cam_cfg.get("path") or "/cam/realmonitor?channel=1&subtype={subtype}")
    path = tpl.replace("{subtype}", "0").replace("{channel}", "1")
    raw_u = cam["username"] if "username" in cam else cam_cfg.get("username")
    raw_p = cam["password"] if "password" in cam else cam_cfg.get("password")
    user = urllib.parse.quote(str(raw_u or ""), safe="")
    pwd = urllib.parse.quote(str(raw_p or ""), safe="")
    auth = ("%s:%s@" % (user, pwd)) if user else ""
    ip = cam.get("ip") or cam.get("host") or ip_field or ""
    port = int(cam.get("port") or cam_cfg.get("port") or 554)
    return "rtsp://%s%s:%s%s" % (auth, ip, port, path)


def grab_rtsp(url, shots, gap, warmup, size):
    """连抓 N 张（起手丢 warmup 帧），返回 BGR 帧列表。失败返回空列表。"""
    cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
    if not cap.isOpened():
        cap.release()
        return []
    try:
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    except Exception:
        pass
    frames = []
    try:
        got = 0
        deadline = time.time() + 25
        while got < warmup and time.time() < deadline:
            ok, fr = cap.read()
            if not ok:
                break
            got += 1
        for i in range(shots):
            ok, fr = cap.read()
            if not ok or fr is None:
                break
            frames.append(fr)
            if i < shots - 1:
                time.sleep(gap)
    finally:
        cap.release()
    return frames


def grab_hub(hub, room_name, shots, gap, warmup_wait):
    """取流中枢降级：暖机丢首帧后再取。"""
    import urllib.parse
    import urllib.request
    base = hub.rstrip("/")
    url = "%s/snap/%s.jpg?quality=high" % (base, urllib.parse.quote(room_name))
    frames = []
    try:
        with urllib.request.urlopen(url, timeout=25) as r:   # 暖机，丢弃
            r.read()
    except Exception:
        return []
    time.sleep(warmup_wait)
    for i in range(shots):
        try:
            with urllib.request.urlopen(url, timeout=25) as r:
                buf = r.read()
            img = cv2.imdecode(np.frombuffer(buf, np.uint8), cv2.IMREAD_COLOR)
            if img is not None:
                frames.append(img)
        except Exception:
            break
        if i < shots - 1:
            time.sleep(gap)
    return frames


def main():
    ap = argparse.ArgumentParser(description="全教室定时巡检（不依赖课表）")
    ap.add_argument("--root", default="/opt/reid-web")
    ap.add_argument("--model", default="")
    ap.add_argument("--input-size", type=int, default=DEFAULTS["input_size"])
    ap.add_argument("--conf", type=float, default=DEFAULTS["conf"])
    ap.add_argument("--no-dual", action="store_true", help="关闭双配置仲裁")
    ap.add_argument("--save-raw", action="store_true",
                    help="同时保存原始帧到 data/training/raw/<日期>/，供后续标注训练")
    ap.add_argument("--raw-quality", type=int, default=92, help="原图 JPEG 质量")
    ap.add_argument("--dual-recall-conf", type=float, default=0.25)
    ap.add_argument("--dual-recall-tiles", default="2x2")
    ap.add_argument("--no-core-assign", action="store_true",
                    help="关闭切图核心区归属（退回跨块 IoU-NMS；默认开，实测误检 27→5）")
    ap.add_argument("--nms", type=float, default=DEFAULTS["nms"])
    ap.add_argument("--shots", type=int, default=DEFAULTS["shots"])
    ap.add_argument("--shot-gap", type=float, default=DEFAULTS["shot_gap"])
    ap.add_argument("--warmup-frames", type=int, default=DEFAULTS["warmup_frames"])
    ap.add_argument("--workers", type=int, default=DEFAULTS["workers"])
    ap.add_argument("--rooms", default="", help="逗号分隔教室名；空=全部 36 间")
    ap.add_argument("--hub", default="", help="取流中枢（RTSP 失败时降级用）")
    ap.add_argument("--once", action="store_true", help="只巡检一轮")
    ap.add_argument("--slot", default="", help="时刻标记（默认按当前 HH:MM），用于幂等")
    args = ap.parse_args()

    root = os.path.abspath(args.root)
    model = args.model or os.path.join(root, DEFAULTS["model"])
    if not os.path.exists(model):
        log("[错误] 模型不存在：%s" % model)
        return 2
    cv2.setNumThreads(1)

    rooms_all = load_json(os.path.join(root, "data", "classrooms.json"), {}).get("rooms") or []
    zones_map = load_json(os.path.join(root, "data", "seat-zones.json"), {})
    if not isinstance(zones_map, dict):
        zones_map = {}
    seats_map = load_json(os.path.join(root, "data", "seat-counts.json"), {})
    if not seats_map:
        seats_map = load_json(os.path.join(root, "data", "seat-counts.proposed.json"), {})
    if not isinstance(seats_map, dict):
        seats_map = {}
    cam_cfg = load_json(os.path.join(root, "data", "cameras.json"), {})
    if not cam_cfg:
        cam_cfg = load_json("/opt/cameras.json", {})
    # 前摄索引：cameras[] 里 position=="前" 的条目，按教室名索引
    front = {}
    for c in (cam_cfg.get("cameras") or []):
        if (c.get("position") or "前") != "前":
            continue
        nm = c.get("name") or c.get("id") or ""
        if nm:
            front[nm] = c
    cam_cfg["_front"] = front
    log("前摄配置 %d 路" % len(front))
    if not rooms_all:
        log("[错误] 读不到 classrooms.json")
        return 2

    want = [x.strip() for x in args.rooms.split(",") if x.strip()] if args.rooms else None
    rooms = [r for r in rooms_all if (not want or r["name"] in want)]
    log("巡检 %d 间教室 · 模型 %s@%s · 并发 %d" % (len(rooms), os.path.basename(model), args.conf, args.workers))

    # 与 count_worker 保持同一套口径：双配置仲裁
    #   保守 1x1@conf（空教室零误报）+ 召回 2x2@0.25（远排补得回来）
    #   仲裁：召回只报 1 且保守报 0 -> 判误检取 0
    if getattr(args, "no_dual", False):
        counter = Counter(model, person_cls=0, input_size=args.input_size,
                          conf=args.conf, nms=args.nms, tiles=(1, 1))
        log("计数配置=单配置 1x1@%s" % args.conf)
    else:
        counter = DualCounter(model, person_cls=0, input_size=args.input_size,
                              safe_conf=args.conf, recall_conf=args.dual_recall_conf,
                              recall_tiles=_parse_tiles(args.dual_recall_tiles),
                              nms=args.nms,
                              core_assign=not getattr(args, "no_core_assign", False))
        log("计数配置=DualCounter（安全 1x1@%s + 召回 %s@%s，仲裁开，核心区归属=%s）"
            % (args.conf, args.dual_recall_tiles, args.dual_recall_conf,
               "关" if getattr(args, "no_core_assign", False) else "开"))
    # 记录本次实际用的模型/尺寸/阈值组合（写进每条 jsonl 的 model 字段）
    global _MODEL_TAG
    _base = os.path.splitext(os.path.basename(model))[0]
    if getattr(args, "no_dual", False):
        _cfg = "1x1@%.2f" % args.conf
    else:
        _cfg = "dual1x1@%.2f+%s@%.2f" % (args.conf, args.dual_recall_tiles, args.dual_recall_conf)
    _MODEL_TAG = "%s-%d-%s" % (_base, args.input_size, _cfg)
    log("model 字段=%s" % _MODEL_TAG)
    now = dt.datetime.now()
    date = now.strftime("%Y-%m-%d")
    slot = args.slot or now.strftime("%H:%M")
    out_path = os.path.join(root, "data", "attendance", date + ".jsonl")
    snap_dir = os.path.join(root, "data", "attendance-snaps")
    os.makedirs(snap_dir, exist_ok=True)

    from concurrent.futures import ThreadPoolExecutor

    results = []
    max_w = max(1, min(6, args.workers))

    def work(room):
        name = room["name"]
        cam = (cam_cfg.get("_front") or {}).get(name) or {}
        if cam.get("authConfigured") is False or (not cam and room.get("authGroup") == "exam_bc" and not room.get("cameraReady")):
            rec = build(room, date, slot, "no_camera", None, [], 0.0, "", None, "rtsp",
                        "考场摄像头待配置账号密码（EXAM_CAM_PWD），跳过抓拍", 0, seats_map, False)
            with _LOCK:
                results.append(rec)
            return
        ip = room.get("frontIp") or ""
        t0 = time.time()
        frames = []
        source = "rtsp"
        if ip:
            frames = grab_rtsp(rtsp_of(cam_cfg, name, ip), args.shots,
                               args.shot_gap, args.warmup_frames, args.input_size)
        if not frames and args.hub:
            frames = grab_hub(args.hub, name, args.shots, args.shot_gap, 2.0)
            source = "hub"
        if not frames:
            rec = build(room, date, slot, "no_frame", None, [], 0.0, "", None, source,
                        "抓流失败", (time.time() - t0) * 1000, seats_map, False)
            with _LOCK:
                results.append(rec)
            log("  %-12s no_frame" % name)
            return
        room_zones = zones_map.get(name)
        counts = []
        frame_res = []
        scores = []
        best = None
        best_score = 0.0
        present = 0
        if hasattr(counter, "count_frames"):
            # 多帧融合：空间共识 + 剔除单帧孤立伪影；代表帧的框数 == count
            with _INFER_LOCK:
                fused = counter.count_frames(frames, zones=room_zones, cls=0)
            counts = [int(x) for x in (fused.get("frameCounts") or [])]
            present = int(fused.get("count") or 0)
            fi = fused.get("frameIndex")
            if fi is None or fi < 0 or fi >= len(frames):
                fi = 0
            best = (frames[fi], fused)
            fboxes = fused.get("boxes") or []
            best_score = float(np.mean([b[4] for b in fboxes])) if fboxes else 0.0
        else:
            with _INFER_LOCK:
                for fr in frames:
                    r = counter.count(fr, zones=room_zones, cls=0)
                    counts.append(int(r["count"]))
                    sc = float(np.mean([b[4] for b in r["boxes"]])) if r["boxes"] else 0.0
                    scores.append(sc)
                    frame_res.append((fr, r))
            present = int(sorted(counts)[len(counts) // 2]) if counts else 0
            if frame_res:
                med_idx = min(range(len(counts)),
                              key=lambda i: (abs(counts[i] - present), -scores[i], i))
                best = frame_res[med_idx]
                best_score = scores[med_idx]
        snap_name = ""
        if getattr(args, "save_raw", False) and frames:
            raw_dir = os.path.join(root, "data", "training", "raw", date)
            os.makedirs(raw_dir, exist_ok=True)
            q = int(getattr(args, "raw_quality", 92))
            for fi, frm in enumerate(frames):
                rp = os.path.join(raw_dir, "%s_%s_%s_%d.jpg" % (
                    name, date.replace("-", ""), slot.replace(":", ""), fi))
                okr, bufr = cv2.imencode(".jpg", frm, [int(cv2.IMWRITE_JPEG_QUALITY), q])
                if okr:
                    with open(rp, "wb") as f:
                        f.write(bufr.tobytes())
        if best:
            fr, r = best
            vis = fr.copy()
            for b in r["boxes"]:
                x1, y1, x2, y2 = [int(v) for v in b[:4]]
                cv2.rectangle(vis, (x1, y1), (x2, y2), (0, 255, 0), 3)
            cv2.putText(vis, "count=%d" % present, (30, 80),
                        cv2.FONT_HERSHEY_SIMPLEX, 2.5, (0, 0, 255), 6)
            snap_name = "%s_%s_%s.jpg" % (name, date.replace("-", ""), slot.replace(":", ""))
            ok, buf = cv2.imencode(".jpg", vis)
            if ok:
                p = os.path.join(snap_dir, snap_name)
                with open(p, "wb") as f:
                    f.write(buf.tobytes())
        rec = build(room, date, slot, "ok", present, counts, round(best_score, 3),
                    snap_name, None, source, "", (time.time() - t0) * 1000,
                    seats_map, bool(room_zones))
        with _LOCK:
            results.append(rec)
        log("  %-12s present=%-4d counts=%s %.0fms" % (name, present, counts, (time.time() - t0) * 1000))

    with ThreadPoolExecutor(max_workers=max_w) as ex:
        list(ex.map(work, rooms))

    written = sum(1 for rec in results if append_jsonl(out_path, rec))
    ok_n = sum(1 for r in results if r["status"] == "ok")
    present_sum = sum(r["present"] or 0 for r in results if r["status"] == "ok")
    log("本轮完成：%d 间 · ok %d · 写入 %d 条 · 在座合计 %d 人" % (len(results), ok_n, written, present_sum))
    log("落盘：%s" % out_path)
    return 0


def build(room, date, slot, status, present, counts, confidence, snap, extra, source, err, ms,
          seats_map=None, zones_used=False):
    now = dt.datetime.now()
    room_name = room["name"]
    seat_total = None
    if isinstance(seats_map, dict) and room_name in seats_map:
        try:
            seat_total = int(seats_map[room_name])
        except Exception:
            seat_total = None
    return {
        "date": date,
        "period": "",
        "slot": slot,
        "start": "",
        "room": room_name,
        "camera": room_name,
        "courseId": "", "courseName": "", "teacherId": "", "teacherName": "",
        "college": "", "jxbjh": "", "bjh": [],
        "status": status,
        "source": source,
        "present": present,
        "counts": counts,
        "confidence": confidence,
        "seats": {"total": seat_total, "occupied": present},
        "zonesUsed": bool(zones_used),
        "snap": snap,
        "model": _MODEL_TAG,
        "algoVersion": "sweep-v1",
        "createdAt": now.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsedMs": int(ms),
        "corrected": None,
        "err": err,
    }


if __name__ == "__main__":
    sys.exit(main())
