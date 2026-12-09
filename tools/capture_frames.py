#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""课堂画面采集（只存图，不推理、不写考勤）—— 给「加强训练」攒真实帧

为什么要单独一个脚本：
    attendance_sweep.py --save-raw 会顺带做推理（6-7 秒/帧），一天只能跑 7 轮；
    而训练集需要**更多时间点、更多密度分布**（满员/稀疏/空场/上下课流动），
    所以这里只做「抓一帧 + 落盘」，一轮 36 间教室 40 秒左右。

与生产的关系：
    - **不写** data/attendance/**.jsonl，不影响出勤数据与页面
    - 只读 RTSP，并发 4，cv2 单线程，Nice 由 cron 套
    - 输出目录与 attendance_sweep --save-raw 一致：data/training/raw/<日期>/
      文件名：<教室>_<YYYYMMDD>_<HHMM>.jpg（与 sweep 的 slot 命名兼容）

护栏（防止把磁盘塞满）：
    --max-per-day 1000   当天最多 1000 张
    --max-total   12000  该目录累计上限（约 4GB）
    --min-free-gb 20     剩余空间不足 20GB 直接退出
    同一教室相邻轮次若画面几乎一致（dHash 汉明距离 < 8），跳过不存

用法：
    python tools/capture_frames.py --root /opt/reid-web --once --dry-run
    python tools/capture_frames.py --root /opt/reid-web --once

cron（root）——每 30 分钟一轮，错开整点巡检：
    5,35 8-19 * * * cd /opt/reid-web && /usr/bin/nice -n 15 /opt/face/python/bin/python3 \
      tools/capture_frames.py --root /opt/reid-web --once >> /opt/reid-web/data/training/capture.log 2>&1
"""
import argparse
import datetime as dt
import json
import os
import shutil
import sys
import threading
import time

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from attendance_sweep import grab_rtsp, grab_hub, rtsp_of, load_json  # noqa: E402

cv2.setNumThreads(1)

_LOCK = threading.Lock()
_STAT = {"saved": 0, "dup": 0, "fail": 0}


def log(msg):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def capture_ready(room, front_cameras):
    """考场前摄须有已配置的通道，普通教室沿用既有配置。"""
    cam = front_cameras.get(room.get("name"), {})
    if room.get("authGroup") == "exam_bc":
        return cam.get("authConfigured") is True
    return cam.get("authConfigured") is not False


def dhash(img):
    """8x8 差分哈希：用来判「和上一次几乎是同一帧」"""
    try:
        g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        g = cv2.resize(g, (9, 8), interpolation=cv2.INTER_AREA)
        diff = g[:, 1:] > g[:, :-1]
        bits = 0
        for i, v in enumerate(diff.flatten()[:64]):
            if v:
                bits |= 1 << i
        return bits
    except Exception:
        return 0


def hamming(a, b):
    x = a ^ b
    return bin(x).count("1")


def count_frames(path, suffix=".jpg"):
    n = 0
    for _dirpath, _dirnames, files in os.walk(path):
        n += sum(1 for f in files if f.endswith(suffix))
    return n


def main():
    ap = argparse.ArgumentParser(description="课堂画面采集（只存图）")
    ap.add_argument("--root", default="/opt/reid-web")
    ap.add_argument("--out", default="", help="默认 <root>/data/training/raw")
    ap.add_argument("--once", action="store_true", help="只跑一轮（cron 用）")
    ap.add_argument("--shots", type=int, default=1)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--warmup-frames", type=int, default=4)
    ap.add_argument("--quality", type=int, default=92)
    ap.add_argument("--rooms", default="", help="只抓这些教室（逗号分隔，调试用）")
    ap.add_argument("--hub", default="http://<SERVER_HOST>:9800")
    ap.add_argument("--max-per-day", type=int, default=1000)
    ap.add_argument("--max-total", type=int, default=12000)
    ap.add_argument("--min-free-gb", type=float, default=20.0)
    ap.add_argument("--dedup-hamming", type=int, default=8)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    root = args.root
    out_base = args.out or os.path.join(root, "data", "training", "raw")
    today = dt.date.today().isoformat()
    out_dir = os.path.join(out_base, today)

    # ---- 护栏 1：磁盘
    try:
        free_gb = shutil.disk_usage(out_base if os.path.isdir(out_base) else root).free / (1024 ** 3)
    except Exception:
        free_gb = 999.0
    if free_gb < args.min_free_gb:
        log("磁盘剩余 %.1fGB < %.1fGB，跳过采集" % (free_gb, args.min_free_gb))
        return 0

    # ---- 护栏 2：累计 / 当日数量
    total = count_frames(out_base)
    day_n = count_frames(out_dir) if os.path.isdir(out_dir) else 0
    if total >= args.max_total:
        log("累计 %d 张已达上限 %d，跳过（清掉旧数据或调 --max-total）" % (total, args.max_total))
        return 0
    if day_n >= args.max_per_day:
        log("今日已采 %d 张，达上限 %d" % (day_n, args.max_per_day))
        return 0

    # ---- 教室与摄像头
    rooms = load_json(os.path.join(root, "data", "classrooms.json"), {}).get("rooms") or []
    cam_cfg = load_json(os.path.join(root, "data", "cameras.json"), {}) or load_json("/opt/cameras.json", {})
    front = {}
    for c in (cam_cfg.get("cameras") or []):
        if str(c.get("position") or "") == "前" and c.get("name"):
            front[str(c["name"])] = c
    cam_cfg["_front"] = front
    if not rooms:
        log("[错误] 读不到 classrooms.json")
        return 2

    want = [x.strip() for x in args.rooms.split(",") if x.strip()] if args.rooms else None
    rooms = [r for r in rooms if (not want or r.get("name") in want)]

    rooms = [r for r in rooms if capture_ready(r, front)]

    now = dt.datetime.now()
    slot = now.strftime("%H%M")
    os.makedirs(out_dir, exist_ok=True)
    hash_file = os.path.join(out_base, "_dhash.json")
    last_hash = {}
    if os.path.exists(hash_file):
        try:
            last_hash = json.load(open(hash_file, encoding="utf-8"))
        except Exception:
            last_hash = {}

    log("采集开始 · %d 间教室 · slot=%s · 已有 今日%d/累计%d 张 · 磁盘余 %.1fGB"
        % (len(rooms), slot, day_n, total, free_gb))
    if args.dry_run:
        for r in rooms[:5]:
            log("  [dry] %s -> %s" % (r.get("name"), os.path.join(out_dir, "%s_%s_%s.jpg"
                                                                    % (r.get("name"), today.replace("-", ""), slot))))
        log("  [dry] 共 %d 间（只打印前 5 间）" % len(rooms))
        return 0

    sem = threading.Semaphore(max(1, min(6, args.workers)))
    manifest = os.path.join(root, "data", "training", "capture-%s.jsonl" % today)
    mlock = threading.Lock()

    def work(room):
        name = str(room.get("name") or "")
        if not name:
            return
        fname = "%s_%s_%s.jpg" % (name, today.replace("-", ""), slot)
        path = os.path.join(out_dir, fname)
        if os.path.exists(path):
            with _LOCK:
                _STAT["dup"] += 1
            return
        with sem:
            t0 = time.time()
            frames = []
            ip = room.get("frontIp") or ""
            if ip:
                frames = grab_rtsp(rtsp_of(cam_cfg, name, ip), args.shots, 1.0,
                                   args.warmup_frames, 0) or []
            if not frames:
                frames = grab_hub(args.hub, name, args.shots, 1.0, 2.0) or []
            if not frames:
                with _LOCK:
                    _STAT["fail"] += 1
                return
            img = frames[-1]
            h = dhash(img)
            prev = last_hash.get(name)
            if prev is not None and args.dedup_hamming > 0 and hamming(h, int(prev)) < args.dedup_hamming:
                with _LOCK:
                    _STAT["dup"] += 1
                    last_hash[name] = h
                return
            ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), args.quality])
            if not ok:
                with _LOCK:
                    _STAT["fail"] += 1
                return
            with open(path, "wb") as f:
                f.write(buf.tobytes())
            with _LOCK:
                _STAT["saved"] += 1
                last_hash[name] = h
            with mlock:
                try:
                    with open(manifest, "a", encoding="utf-8") as mf:
                        mf.write(json.dumps({
                            "date": today, "slot": slot, "room": name, "file": fname,
                            "w": int(img.shape[1]), "h": int(img.shape[0]),
                            "ms": int((time.time() - t0) * 1000),
                            "createdAt": now.strftime("%Y-%m-%d %H:%M:%S"),
                        }, ensure_ascii=False) + "\n")
                except Exception:
                    pass

    threads = [threading.Thread(target=work, args=(r,)) for r in rooms]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    try:
        tmp = hash_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(last_hash, f)
        os.replace(tmp, hash_file)
    except Exception:
        pass

    log("本轮完成：存 %d · 跳过(重复/已存在) %d · 失败 %d · 今日累计 %d 张"
        % (_STAT["saved"], _STAT["dup"], _STAT["fail"], count_frames(out_dir)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
