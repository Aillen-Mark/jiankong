#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A0 基线评测：把任意检测配置与「弱真值标签」逐图对比

指标（对齐任务卡 A0）：
    MAE              每张图 |检出数 - 标签数| 的平均
    ≤2 人占比         误差 ≤2 的图占多少
    平均相对误差       mean(|diff| / max(标签数,1))
    漏检 / 误检       按框匹配算：标签框未匹配=漏检，检出框未匹配=误检
    按区域            按人头中心的 y 三等分（远/中/近）分别统计漏检、误检
    按教室            每间教室的 MAE，从差到好排序

用法：
    /opt/face/python/bin/python3 tools/baseline_eval.py \
        --frames '/opt/reid-web/data/training/raw/2026-11-02/*.jpg' \
        --labels /opt/reid-web/data/training/autolabel/labels \
        --config B --out reports/A0_baseline.md
"""
import argparse
import glob
import json
import math
import os
import sys

import cv2
import numpy as np

sys.path.insert(0, "/opt/reid-web/tools")
from count_lib import DualCounter  # noqa: E402

M960 = "/opt/reid-web/data/models/head_yolov8s_960.onnx"
M1280 = "/opt/head-train/models_ft/head_yolov8s_1280.onnx"


def imread_cn(p):
    buf = np.fromfile(p, dtype=np.uint8)
    return cv2.imdecode(buf, cv2.IMREAD_COLOR) if buf.size else None


def build(name):
    if name == "A":       # 单配置 1x1@0.35
        from count_lib import Counter
        return Counter(M960, person_cls=0, input_size=960, conf=0.35, nms=0.5, tiles=(1, 1))
    if name == "B":       # 生产：960 dual 0.35/0.25
        return DualCounter(M960, person_cls=0, input_size=960, safe_conf=0.35,
                           recall_conf=0.25, recall_tiles=(2, 2), nms=0.5)
    if name == "Bc":      # 生产 + 核心区归属
        return DualCounter(M960, person_cls=0, input_size=960, safe_conf=0.35,
                           recall_conf=0.25, recall_tiles=(2, 2), nms=0.5, core_assign=True)
    if name == "C2":      # 960 高召回
        return DualCounter(M960, person_cls=0, input_size=960, safe_conf=0.25,
                           recall_conf=0.15, recall_tiles=(2, 2), nms=0.5, core_assign=True)
    if name == "C3":      # 1280 高召回
        return DualCounter(M1280, person_cls=0, input_size=1280, safe_conf=0.25,
                           recall_conf=0.15, recall_tiles=(2, 2), nms=0.5, core_assign=True)
    raise SystemExit("unknown config " + name)


def iou(a, b):
    x1 = max(a[0], b[0]); y1 = max(a[1], b[1])
    x2 = min(a[2], b[2]); y2 = min(a[3], b[3])
    iw = max(0.0, x2 - x1); ih = max(0.0, y2 - y1)
    inter = iw * ih
    ua = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / ua if ua > 0 else 0.0


def same_target(a, b):
    if iou(a, b) > 0.3:
        return True
    ca = ((a[0] + a[2]) / 2.0, (a[1] + a[3]) / 2.0)
    cb = ((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0)
    d = math.hypot(ca[0] - cb[0], ca[1] - cb[1])
    sa = min(a[2] - a[0], a[3] - a[1])
    sb = min(b[2] - b[0], b[3] - b[1])
    return d < 0.5 * max(sa, sb)


def zone_of(cy, h):
    t = cy / float(h)
    return "远排(上1/3)" if t < 1 / 3.0 else ("中排" if t < 2 / 3.0 else "近排(下1/3)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--frames", required=True)
    ap.add_argument("--labels", required=True)
    ap.add_argument("--config", default="B")
    ap.add_argument("--out", default="")
    ap.add_argument("--max-frames", type=int, default=0)
    args = ap.parse_args()

    files = sorted(glob.glob(args.frames))
    if args.max_frames:
        files = files[: args.max_frames]
    c = build(args.config)

    rows = []
    zone_fn = {"远排(上1/3)": 0, "中排": 0, "近排(下1/3)": 0}
    zone_fp = {"远排(上1/3)": 0, "中排": 0, "近排(下1/3)": 0}

    for f in files:
        stem = os.path.splitext(os.path.basename(f))[0]
        lp = os.path.join(args.labels, stem + ".json")
        if not os.path.exists(lp):
            continue
        meta = json.load(open(lp, encoding="utf-8"))
        gts = [tuple(b["box"]) for b in meta.get("boxes", [])]
        img = imread_cn(f)
        if img is None:
            continue
        H, W = img.shape[:2]
        r = c.count(img, cls=0)
        dets = [tuple(float(v) for v in b[:4]) for b in (r.get("boxes") or [])]

        used = [False] * len(dets)
        fn = 0
        for g in gts:
            hit = -1
            for i, d in enumerate(dets):
                if used[i]:
                    continue
                if same_target(g, d):
                    hit = i
                    break
            if hit >= 0:
                used[hit] = True
            else:
                fn += 1
                zone_fn[zone_of((g[1] + g[3]) / 2.0, H)] += 1
        fp = 0
        for i, d in enumerate(dets):
            if not used[i]:
                fp += 1
                zone_fp[zone_of((d[1] + d[3]) / 2.0, H)] += 1

        n_gt, n_det = len(gts), len(dets)
        rows.append({
            "stem": stem, "room": stem.split("_")[0], "slot": stem.split("_")[-1],
            "gt": n_gt, "det": n_det, "diff": n_det - n_gt,
            "abs": abs(n_det - n_gt), "fn": fn, "fp": fp,
        })

    if not rows:
        print("没有可评测的图（检查 --labels 路径）")
        return 2

    n = len(rows)
    mae = sum(r["abs"] for r in rows) / n
    within2 = sum(1 for r in rows if r["abs"] <= 2) / n * 100
    mre = sum(abs(r["diff"]) / max(r["gt"], 1) for r in rows) / n * 100
    bias = sum(r["diff"] for r in rows) / n
    tfn = sum(r["fn"] for r in rows)
    tfp = sum(r["fp"] for r in rows)

    by_room = {}
    for r in rows:
        by_room.setdefault(r["room"], []).append(r)
    room_stat = sorted(((k, sum(x["abs"] for x in v) / len(v), len(v)) for k, v in by_room.items()),
                       key=lambda x: -x[1])

    L = []
    L.append("# A0 基线评测（配置 %s）\n" % args.config)
    L.append("样本：%d 张；标签：%s（集成共识弱真值）\n" % (n, args.labels))
    L.append("| 指标 | 值 |\n|---|---|")
    L.append("| MAE（人/张） | **%.2f** |" % mae)
    L.append("| 误差 ≤2 人占比 | **%.0f%%** |" % within2)
    L.append("| 平均相对误差 | %.1f%% |" % mre)
    L.append("| 系统偏差（检出-标签） | %+.2f 人/张 |" % bias)
    L.append("| 漏检框 / 误检框 | %d / %d |" % (tfn, tfp))
    L.append("")
    L.append("## 按区域（人头中心的画面纵向三等分）\n")
    L.append("| 区域 | 漏检 | 误检 |\n|---|---|---|")
    for z in ("远排(上1/3)", "中排", "近排(下1/3)"):
        L.append("| %s | %d | %d |" % (z, zone_fn[z], zone_fp[z]))
    L.append("")
    L.append("## 按教室（MAE，差→好）\n")
    L.append("| 教室 | MAE | 样本数 |\n|---|---|---|")
    for k, v, cnt in room_stat:
        L.append("| %s | %.2f | %d |" % (k, v, cnt))
    L.append("")
    L.append("## 误差最大的 10 张\n")
    L.append("| 图 | 标签 | 检出 | 差 | 漏检 | 误检 |\n|---|---|---|---|---|---|")
    for r in sorted(rows, key=lambda x: -x["abs"])[:10]:
        L.append("| %s | %d | %d | %+d | %d | %d |"
                 % (r["stem"], r["gt"], r["det"], r["diff"], r["fn"], r["fp"]))
    txt = "\n".join(L) + "\n"

    if args.out:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        open(args.out, "w", encoding="utf-8").write(txt)
        print("写入 %s" % args.out)
    print(txt)
    return 0


if __name__ == "__main__":
    sys.exit(main())
