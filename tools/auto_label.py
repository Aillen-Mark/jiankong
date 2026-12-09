#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自动标注：多配置「集成共识」生成弱真值标签（替代人工点图）

思路（为什么这样能当基线）：
    单个配置的检出 = 模型自己的判断，拿它当标签就是自证（伪标签自训练的坑）。
    但**三个互补配置的共识**不一样：
        C1 生产配置  960 dual 0.35/0.25（保守，误检少）
        C2 高召回    960 dual 0.25/0.15
        C3 另一模型  1280 dual 0.25/0.15（换了输入尺度，错误模式不同）
    同一个位置被 ≥2 个配置检出 → 大概率是真的人头；
    只有一个配置检出 → 记成「候选」，默认不写进标签（可在报告里单列）。

    这样得到的标签仍然不是人工真值，但它的偏差是**跨配置随机**的，
    比任何单一模型自证都更接近真值；再配合少量 AI 视觉复核即可当 A0 基线用。

输出：
    <out>/labels/<name>.txt    YOLO 格式（cls cx cy w h，归一化）
    <out>/labels/<name>.json   每个框的支持度、来源配置、候选框
    <out>/index.jsonl          每张图的统计（共识数 / 候选数 / 各配置原始计数）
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
from count_lib import Counter, DualCounter  # noqa: E402

M960 = "/opt/reid-web/data/models/head_yolov8s_960.onnx"
M1280 = "/opt/head-train/models_ft/head_yolov8s_1280.onnx"


def imread_cn(path):
    buf = np.fromfile(path, dtype=np.uint8)
    return cv2.imdecode(buf, cv2.IMREAD_COLOR) if buf.size else None


def build(name):
    if name == "C1":
        return DualCounter(M960, person_cls=0, input_size=960, safe_conf=0.35,
                           recall_conf=0.25, recall_tiles=(2, 2), nms=0.5, core_assign=True)
    if name == "C2":
        return DualCounter(M960, person_cls=0, input_size=960, safe_conf=0.25,
                           recall_conf=0.15, recall_tiles=(2, 2), nms=0.5, core_assign=True)
    if name == "C3":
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
    """同一个头的判据：IoU>0.3，或中心距离 < 较大框短边的一半（治切图半框）"""
    if iou(a, b) > 0.3:
        return True
    ca = ((a[0] + a[2]) / 2.0, (a[1] + a[3]) / 2.0)
    cb = ((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0)
    d = math.hypot(ca[0] - cb[0], ca[1] - cb[1])
    sa = min(a[2] - a[0], a[3] - a[1])
    sb = min(b[2] - b[0], b[3] - b[1])
    return d < 0.5 * max(sa, sb)


def main():
    ap = argparse.ArgumentParser(description="三配置集成共识标注")
    ap.add_argument("--frames", required=True, help="glob，记得加引号")
    ap.add_argument("--out", default="/opt/reid-web/data/training/autolabel")
    ap.add_argument("--max-frames", type=int, default=0)
    ap.add_argument("--min-support", type=int, default=2)
    ap.add_argument("--configs", default="C1,C2,C3")
    args = ap.parse_args()

    files = sorted(glob.glob(args.frames))
    if args.max_frames:
        files = files[: args.max_frames]
    if not files:
        print("没有匹配到图片")
        return 2

    lab_dir = os.path.join(args.out, "labels")
    os.makedirs(lab_dir, exist_ok=True)
    idx_path = os.path.join(args.out, "index.jsonl")
    names = [n.strip() for n in args.configs.split(",") if n.strip()]
    counters = {n: build(n) for n in names}

    stats = []
    for i, f in enumerate(files, 1):
        img = imread_cn(f)
        if img is None:
            print("跳过（读不到）", f)
            continue
        H, W = img.shape[:2]
        clusters = []          # [{"box":.., "sup":set(配置), "score":..}]
        per_cfg = {}
        for n in names:
            r = counters[n].count(img, cls=0)
            boxes = r.get("boxes") or []
            per_cfg[n] = int(r["count"])
            for b in boxes:
                bb = tuple(float(v) for v in b[:4])
                hit = None
                for cl in clusters:
                    if same_target(bb, cl["box"]):
                        hit = cl
                        break
                if hit is None:
                    clusters.append({"box": bb, "sup": {n}, "score": float(b[4])})
                else:
                    hit["sup"].add(n)
                    if float(b[4]) > hit["score"]:
                        hit["score"] = float(b[4])
                        hit["box"] = bb

        keep = [c for c in clusters if len(c["sup"]) >= args.min_support]
        cand = [c for c in clusters if len(c["sup"]) < args.min_support]

        stem = os.path.splitext(os.path.basename(f))[0]
        with open(os.path.join(lab_dir, stem + ".txt"), "w", encoding="utf-8") as fh:
            for c in keep:
                x1, y1, x2, y2 = c["box"]
                cx = (x1 + x2) / 2.0 / W; cy = (y1 + y2) / 2.0 / H
                bw = (x2 - x1) / W; bh = (y2 - y1) / H
                fh.write("0 %.6f %.6f %.6f %.6f\n" % (cx, cy, bw, bh))
        with open(os.path.join(lab_dir, stem + ".json"), "w", encoding="utf-8") as fh:
            json.dump({
                "frame": f, "w": W, "h": H, "configs": per_cfg,
                "kept": len(keep), "candidates": len(cand),
                "boxes": [{"box": [round(v, 1) for v in c["box"]], "sup": sorted(c["sup"]),
                           "score": round(c["score"], 3)} for c in keep],
                "cand_boxes": [{"box": [round(v, 1) for v in c["box"]], "sup": sorted(c["sup"]),
                                "score": round(c["score"], 3)} for c in cand],
            }, fh, ensure_ascii=False)

        row = {"frame": f, "stem": stem, "kept": len(keep), "candidates": len(cand),
               "configs": per_cfg}
        stats.append(row)
        with open(idx_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        print("[%d/%d] %-42s 共识=%-4d 候选=%-3d 各配置=%s"
              % (i, len(files), stem[:42], len(keep), len(cand),
                 "/".join(str(per_cfg[n]) for n in names)), flush=True)

    if stats:
        tot_k = sum(s["kept"] for s in stats)
        print("\n完成 %d 张，共识框合计 %d，平均 %.1f 个/张"
              % (len(stats), tot_k, tot_k / len(stats)))
    print("输出目录：%s" % args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
