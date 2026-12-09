#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""人头计数配置 A/B 对比（只读图片，不写任何生产数据）

用法（在 master 上跑）：
  /opt/face/python/bin/python3 /tmp/bench_count.py \
      --frames '/opt/reid-web/data/training/raw/2026-11-01/崇德楼32*_0.jpg' \
      --out /tmp/bench_out

配置：
  A  单配置 1x1@0.35                （保守档，空教室零误报，但远排漏检）
  B  Dual 1x1@0.35 + 2x2@0.25 + 仲裁 （当前生产默认）
  C  Dual 1x1@0.35 + 2x2@0.20 + 仲裁 （召回更激进）
  D  Dual 1x1@0.35 + 3x3@0.25 + 仲裁 （更细切图，提升远排有效分辨率）
"""
import argparse
import glob
import os
import sys
import time

import cv2
import numpy as np

sys.path.insert(0, "/opt/reid-web/tools")
from count_lib import Counter, DualCounter  # noqa: E402


def build(name, model, size):
    if name == "A":
        return Counter(model, person_cls=0, input_size=size, conf=0.35, nms=0.5, tiles=(1, 1))
    if name == "B":
        return DualCounter(model, person_cls=0, input_size=size, safe_conf=0.35,
                           recall_conf=0.25, recall_tiles=(2, 2), nms=0.5)
    if name == "C":
        return DualCounter(model, person_cls=0, input_size=size, safe_conf=0.35,
                           recall_conf=0.20, recall_tiles=(2, 2), nms=0.5)
    if name == "D":
        return DualCounter(model, person_cls=0, input_size=size, safe_conf=0.35,
                           recall_conf=0.25, recall_tiles=(3, 3), nms=0.5)
    if name == "Bc":                  # 生产配置 + 中心归属（治边界半人）
        return DualCounter(model, person_cls=0, input_size=size, safe_conf=0.35,
                           recall_conf=0.25, recall_tiles=(2, 2), nms=0.5, core_assign=True)
    if name == "Ec":                  # 更激进召回 + 中心归属
        return DualCounter(model, person_cls=0, input_size=size, safe_conf=0.35,
                           recall_conf=0.20, recall_tiles=(2, 2), nms=0.5, core_assign=True)
    if name.startswith("X"):           # X30-20 → safe 0.30 + recall 0.20（阈值扫描用）
        parts = name[1:].split("-")
        sc = float(parts[0]) / 100.0
        rc = float(parts[1]) / 100.0
        return DualCounter(model, person_cls=0, input_size=size, safe_conf=sc,
                           recall_conf=rc, recall_tiles=(2, 2), nms=0.5)
    raise SystemExit("unknown config: " + name)


def imread_cn(path):
    try:
        buf = np.fromfile(path, dtype=np.uint8)
    except OSError:
        return None
    if buf.size == 0:
        return None
    return cv2.imdecode(buf, cv2.IMREAD_COLOR)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="/opt/reid-web/data/models/head_yolov8s_960.onnx")
    ap.add_argument("--input-size", type=int, default=960, help="必须与 ONNX 导出的静态输入一致")
    ap.add_argument("--frames", required=True, help="glob，注意用引号")
    ap.add_argument("--out", default="/tmp/bench_out")
    ap.add_argument("--configs", default="A,B,C,D")
    ap.add_argument("--max-frames", type=int, default=6)
    args = ap.parse_args()

    files = sorted(glob.glob(args.frames))[: args.max_frames]
    if not files:
        print("没有匹配到图片：" + args.frames)
        return 2
    os.makedirs(args.out, exist_ok=True)
    names = [n.strip() for n in args.configs.split(",") if n.strip()]

    print("%-44s %s" % ("frame", "  ".join("%-16s" % n for n in names)), flush=True)
    rows = []
    for f in files:
        img = imread_cn(f)
        if img is None:
            print("读不到 " + f)
            continue
        cells = []
        detail = {}
        for n in names:
            c = build(n, args.model, args.input_size)
            t0 = time.time()
            r = c.count(img, cls=0)
            ms = (time.time() - t0) * 1000
            boxes = r.get("boxes") or []
            mean_score = float(np.mean([b[4] for b in boxes])) if boxes else 0.0
            label = "%d(%.2f)" % (r["count"], mean_score)
            if "countSafe" in r:
                label += " s%d/r%d" % (r["countSafe"], r["countRecall"])
            cells.append("%-16s" % label)
            detail[n] = (int(r["count"]), r.get("countSafe"), r.get("countRecall"),
                         round(mean_score, 3), round(ms, 0), boxes)
        print("%-44s %s" % (os.path.basename(f)[:44], "  ".join(cells)), flush=True)
        rows.append((f, detail))

    # 每张图存一张叠加图（用 B 配置的框），便于人工核对漏检
    for f, detail in rows:
        img = imread_cn(f)
        if img is None:
            continue
        n = "B" if "B" in detail else names[0]
        cnt, ns, nr, ms_score, ms, boxes = detail[n]
        vis = img.copy()
        for b in boxes:
            x1, y1, x2, y2 = [int(v) for v in b[:4]]
            cv2.rectangle(vis, (x1, y1), (x2, y2), (0, 255, 0), 3)
        cv2.putText(vis, "count=%d" % cnt, (30, 80), cv2.FONT_HERSHEY_SIMPLEX, 2.4, (0, 0, 255), 6)
        out = os.path.join(args.out, "B_" + os.path.basename(f))
        ok, buf = cv2.imencode(".jpg", vis)
        if ok:
            with open(out, "wb") as fh:
                fh.write(buf.tobytes())
    print("\n叠加图：%s" % args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())

