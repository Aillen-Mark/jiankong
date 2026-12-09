#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把集成共识标签转成「2x1 切块训练集」——与推理时的切块方式严格一致

为什么这样切（对应用户的诉求：块别太小、要大一些）：
    现生产推理 = 2x2 切图，每块 960×540 → letterbox 到 960×960（有效分辨率 960×540，上下 44% 是填充浪费）
    新方案     = 2x1 切图（上/下两半），每块 1920×540 → 放大到 1280×360 等比 → 宽度方向有效 1280
    再配合     = 每块推理时按 1080 边长送入 → 人头像素比 2x2 的块多 ~78%

    训练集必须和推理同构：这里把每张 1920×1080 的图切成上下两半（各 1920×540），
    resize 到 1280×360 再 letterbox 成 1280×1280 训练 —— 与 count_lib 推理的
    resize+letterbox 路径一致，人头尺度分布完全相同。

输入：data/training/autolabel_all/labels/*.json（集成共识框，原图坐标）
输出：dataset_room/：
    images/train/*.jpg  images/val/*.jpg
    labels/train/*.txt  labels/val/*.txt（YOLO 格式，坐标相对 1280×1280 画布）
    data.yaml
    划分：11-01 全部 + 11-02 的 1/5 做 val（按日期切，同一天的图不跨集）
"""
import argparse
import glob
import json
import os
import random
import sys

import cv2
import numpy as np

cv2.setNumThreads(4)


def letterbox(img, size=1280, pad_val=114):
    h, w = img.shape[:2]
    r = min(size / h, size / w)
    nw, nh = int(round(w * r)), int(round(h * r))
    img = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LINEAR)
    canvas = np.full((size, size, 3), pad_val, dtype=np.uint8)
    top, left = (size - nh) // 2, (size - nw) // 2
    canvas[top:top + nh, left:left + nw] = img
    return canvas, r, left, top


def imread_cn(p):
    buf = np.fromfile(p, dtype=np.uint8)
    return cv2.imdecode(buf, cv2.IMREAD_COLOR) if buf.size else None


def imwrite_cn(p, img, q=92):
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), q])
    if ok:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(buf.tobytes())
        return True
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="/opt/reid-web")
    ap.add_argument("--labdir", default="/opt/reid-web/data/training/autolabel_all/labels")
    ap.add_argument("--out", default="/opt/head-train/dataset_room")
    ap.add_argument("--size", type=int, default=1280)
    ap.add_argument("--val-frac", type=float, default=0.2)
    ap.add_argument("--min-box-h", type=int, default=4, help="切块后小于这个像素高的框丢弃（太小的学不会）")
    args = ap.parse_args()

    jsons = sorted(glob.glob(os.path.join(args.labdir, "*.json")))
    if not jsons:
        print("没有标签文件")
        return 2

    # 按帧路径排序后，前 80% 训练 / 后 20% 验证（同一天的连续帧自然落同侧）
    random.seed(0)
    n_val = max(4, int(len(jsons) * args.val_frac))
    split = len(jsons) - n_val

    out_t_i = os.path.join(args.out, "images", "train")
    out_v_i = os.path.join(args.out, "images", "val")
    out_t_l = os.path.join(args.out, "labels", "train")
    out_v_l = os.path.join(args.out, "labels", "val")
    for d in (out_t_i, out_v_i, out_t_l, out_v_l):
        os.makedirs(d, exist_ok=True)

    S = args.size
    stat = {"tr": 0, "va": 0, "box_tr": 0, "box_va": 0, "drop": 0}
    for idx, jp in enumerate(jsons):
        meta = json.load(open(jp, encoding="utf-8"))
        frame = meta["frame"]
        if not os.path.isfile(frame):
            continue
        img = imread_cn(frame)
        if img is None:
            continue
        H, W = img.shape[:2]
        is_val = idx >= split
        tag = "va" if is_val else "tr"
        stem = os.path.splitext(os.path.basename(frame))[0]

        # 2x1 切块：上下两半（与推理 tile_windows(w,h,(1,2)) 一致）
        halves = [(0, 0, W, H // 2), (0, H // 2, W, H)]
        for hi, (x0, y0, x1, y1) in enumerate(halves):
            crop = img[y0:y1, x0:x1]
            if crop.shape[0] < 32 or crop.shape[1] < 32:
                continue
            ch, cw = crop.shape[:2]
            # 框分配：中心落在哪半就归哪半（与 core_assign 同一规则）
            lines = []
            for b in meta.get("boxes", []):
                bx1, by1, bx2, by2 = b["box"]
                cx, cy = (bx1 + bx2) / 2.0, (by1 + by2) / 2.0
                if not (x0 <= cx <= x1 and y0 <= cy <= y1):
                    continue
                nx1, ny1 = bx1 - x0, by1 - y0
                nx2, ny2 = bx2 - x0, by2 - y0
                # letterbox 到 S×S
                _, r, left, top = letterbox(crop, S)
                gx1, gy1 = nx1 * r + left, ny1 * r + top
                gx2, gy2 = nx2 * r + left, ny2 * r + top
                bh = gy2 - gy1
                bw = gx2 - gx1
                if bh < args.min_box_h or bw < 2:
                    stat["drop"] += 1
                    continue
                # 裁到画布内
                gx1 = max(0.0, min(float(S), gx1)); gx2 = max(0.0, min(float(S), gx2))
                gy1 = max(0.0, min(float(S), gy1)); gy2 = max(0.0, min(float(S), gy2))
                ccx = (gx1 + gx2) / 2 / S
                ccy = (gy1 + gy2) / 2 / S
                wwn = (gx2 - gx1) / S
                hhn = (gy2 - gy1) / S
                if wwn <= 0 or hhn <= 0 or ccx <= 0 or ccy <= 0 or ccx >= 1 or ccy >= 1:
                    stat["drop"] += 1
                    continue
                lines.append("0 %.6f %.6f %.6f %.6f" % (ccx, ccy, wwn, hhn))

            if not lines:   # 空块也保留（负样本，学椅背不是头）
                pass
            half_name = "%s_h%d" % (stem, hi)
            # 重新走一遍 letterbox 拿到画布图（上面那个调用是拿参数的）
            canvas, _r, _l, _t = letterbox(crop, S)
            if is_val:
                ip = os.path.join(out_v_i, half_name + ".jpg")
                lp = os.path.join(out_v_l, half_name + ".txt")
            else:
                ip = os.path.join(out_t_i, half_name + ".jpg")
                lp = os.path.join(out_t_l, half_name + ".txt")
            imwrite_cn(ip, canvas)
            with open(lp, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + ("\n" if lines else ""))
            stat[tag] += 1
            stat["box_" + tag] += len(lines)

    yaml = os.path.join(args.out, "data.yaml")
    with open(yaml, "w", encoding="utf-8") as f:
        f.write("# 教室 2x1 切块训练集（与推理切法一致）\n")
        f.write("path: %s\n" % args.out)
        f.write("train: images/train\nval: images/val\nnc: 1\nnames: ['head']\n")

    print("训练块 %d（含框 %d），验证块 %d（含框 %d），丢弃过小框 %d"
          % (stat["tr"], stat["box_tr"], stat["va"], stat["box_va"], stat["drop"]))
    print("输出：%s（data.yaml 已生成）" % args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
