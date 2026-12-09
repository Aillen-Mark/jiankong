#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""直接用 count_lib 预标（绕开 prelabel.py 的构造兼容层）

prelabel.py 内置了多套检测器签名兼容（L70-76），实际选中的那套没吃
--input-size，导致 960 的 head 模型被喂 640 图 → Reshape 报错。
这里直接用 DualCounter 显式指定 input_size，简单可靠。

用法：
    python tools/prelabel_simple.py \
        --model data/models/head_yolov8s_960.onnx \
        --dir data/training/raw/2026-11-01 \
        --labels data/training/labels/2026-11-01 \
        --input-size 960 --conf 0.30
"""
import argparse
import json
import os
import sys
import time

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import numpy as np
import cv2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from count_lib import Counter, DualCounter  # noqa: E402


def imread_u(path):
    try:
        buf = np.fromfile(path, dtype=np.uint8)
    except Exception:
        return None
    if buf.size == 0:
        return None
    return cv2.imdecode(buf, cv2.IMREAD_COLOR)


def main():
    ap = argparse.ArgumentParser(description="用 count_lib 直接预标")
    ap.add_argument("--model", required=True)
    ap.add_argument("--dir", required=True)
    ap.add_argument("--labels", required=True)
    ap.add_argument("--input-size", type=int, default=960)
    ap.add_argument("--conf", type=float, default=0.30)
    ap.add_argument("--dual", action="store_true", default=True)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--overwrite", action="store_true")
    args = ap.parse_args()

    if not os.path.exists(args.model):
        print("[错误] 模型不存在：%s" % args.model)
        return 2
    os.makedirs(args.labels, exist_ok=True)

    if args.dual:
        counter = DualCounter(args.model, person_cls=0, input_size=args.input_size,
                              safe_conf=args.conf, recall_conf=0.25, recall_tiles=(2, 2))
        mode = "dual(1x1@%.2f+2x2@0.25)" % args.conf
    else:
        counter = Counter(args.model, person_cls=0, input_size=args.input_size, conf=args.conf)
        mode = "single(1x1@%.2f)" % args.conf

    files = sorted(f for f in os.listdir(args.dir) if f.lower().endswith((".jpg", ".jpeg", ".png")))
    if args.limit:
        files = files[: args.limit]
    print("[预标] %d 张 · 模型 %s · %s" % (len(files), os.path.basename(args.model), mode))

    n_ok = n_skip = n_fail = n_pts = 0
    t0 = time.time()
    for i, fn in enumerate(files, 1):
        stem = os.path.splitext(fn)[0]
        out_path = os.path.join(args.labels, stem + ".json")
        if os.path.exists(out_path) and not args.overwrite:
            try:
                d = json.load(open(out_path, encoding="utf-8"))
                if d.get("prelabel") is False:
                    n_skip += 1
                    continue
            except Exception:
                pass
        img = imread_u(os.path.join(args.dir, fn))
        if img is None:
            n_fail += 1
            print("  [%d/%d] %s 读图失败" % (i, len(files), fn))
            continue
        try:
            r = counter.count(img, cls=0)
        except Exception as e:  # noqa: BLE001
            n_fail += 1
            print("  [%d/%d] %s 检测失败：%s" % (i, len(files), fn, str(e)[:80]))
            continue
        pts = [[round((b[0] + b[2]) / 2.0, 1), round((b[1] + b[3]) / 2.0, 1)]
               for b in r.get("boxes") or []]
        rec = {"image": fn, "points": pts, "prelabel": True,
               "count": len(pts), "conf": args.conf,
               "updatedAt": time.strftime("%Y-%m-%d %H:%M:%S")}
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False)
        n_ok += 1
        n_pts += len(pts)
        if i % 10 == 0 or i == len(files):
            el = time.time() - t0
            print("  [%d/%d] 已写 %d 份 / %d 点 · %.0fs" % (i, len(files), n_ok, n_pts, el))
    print("[完成] 成功 %d / 跳过(已人工标) %d / 失败 %d · 共 %d 点 · %.0fs"
          % (n_ok, n_skip, n_fail, n_pts, time.time() - t0))
    print("       输出：%s" % args.labels)
    return 0


if __name__ == "__main__":
    sys.exit(main())
