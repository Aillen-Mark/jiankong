#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""点标注 -> YOLO 框数据集（精简版，替代 points_to_yolo.py）

points_to_yolo.py 在服务器上跑出「缺图 84」但路径检查全都正常，属于隐蔽 bug。
这里重写一个最小实现，逻辑一眼可验：
  1. 遍历 labels/*.json，读 points（人头中心点）
  2. 用 PIL 读对应图片宽高
  3. 点 -> 框：按纵向位置透视缩放（近 42px / 远 26px）
  4. 写 labels/{train,val}/xxx.txt + images/{train,val}/ 软链/复制
  5. 生成 data.yaml
"""
import argparse
import json
import os
import random
import shutil
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

IMG_EXTS = (".jpg", ".jpeg", ".png", ".bmp")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--labels", required=True)
    ap.add_argument("--images", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--near", type=float, default=42.0, help="画面下方（近）人头框边长")
    ap.add_argument("--far", type=float, default=26.0, help="画面上方（远）人头框边长")
    ap.add_argument("--val-ratio", type=float, default=0.15)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    import numpy as np
    import cv2

    def _size(path):
        """用 cv2 读尺寸（服务器 venv 没有 Pillow；cv2.imdecode 支持中文路径）"""
        buf = np.fromfile(path, dtype=np.uint8)
        im = cv2.imdecode(buf, cv2.IMREAD_COLOR)
        if im is None:
            raise RuntimeError("decode failed")
        return im.shape[1], im.shape[0]

    # 图片索引：stem -> 实际路径
    img_index = {}
    for fn in os.listdir(args.images):
        stem, ext = os.path.splitext(fn)
        if ext.lower() in IMG_EXTS:
            img_index[stem] = os.path.join(args.images, fn)
    print("[图片] %d 张（目录 %s）" % (len(img_index), args.images))

    jsons = sorted(f for f in os.listdir(args.labels) if f.endswith(".json"))
    print("[标注] %d 份（目录 %s）" % (len(jsons), args.labels))
    if not jsons:
        print("[错误] labels 目录里没有 json")
        return 2

    for sub in ("images/train", "images/val", "labels/train", "labels/val"):
        os.makedirs(os.path.join(args.out, sub), exist_ok=True)

    rnd = random.Random(args.seed)
    n_tr = n_va = n_box = n_miss = n_empty = 0
    for fn in jsons:
        stem = os.path.splitext(fn)[0]
        src = img_index.get(stem)
        if not src:
            n_miss += 1
            if n_miss <= 3:
                print("  [缺图] %s" % stem)
            continue
        try:
            iw, ih = _size(src)
        except Exception as e:  # noqa: BLE001
            n_miss += 1
            print("  [读图失败] %s: %s" % (stem, e))
            continue
        try:
            obj = json.load(open(os.path.join(args.labels, fn), encoding="utf-8"))
        except Exception:
            continue
        pts = obj.get("points") or []
        lines = []
        for p in pts:
            if not isinstance(p, (list, tuple)) or len(p) < 2:
                continue
            cx, cy = float(p[0]), float(p[1])
            t = min(max(cy / float(ih), 0.0), 1.0)
            side = args.far + (args.near - args.far) * t
            nx, ny = cx / iw, cy / ih
            nw, nh = side / iw, side / ih
            nx = min(max(nx, 0.0), 1.0)
            ny = min(max(ny, 0.0), 1.0)
            if nw <= 0 or nh <= 0:
                continue
            lines.append("0 %.6f %.6f %.6f %.6f" % (nx, ny, nw, nh))
        split = "val" if rnd.random() < args.val_ratio else "train"
        dst_img = os.path.join(args.out, "images", split, stem + os.path.splitext(src)[1])
        dst_lab = os.path.join(args.out, "labels", split, stem + ".txt")
        try:
            if os.name == "nt":
                shutil.copyfile(src, dst_img)
            else:
                if os.path.exists(dst_img):
                    os.remove(dst_img)
                os.symlink(os.path.abspath(src), dst_img)
        except Exception:
            shutil.copyfile(src, dst_img)
        with open(dst_lab, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + ("\n" if lines else ""))
        n_box += len(lines)
        if not lines:
            n_empty += 1
        if split == "train":
            n_tr += 1
        else:
            n_va += 1

    yaml_path = os.path.join(args.out, "data.yaml")
    with open(yaml_path, "w", encoding="utf-8") as f:
        f.write("# 本教室人头检测 · 单类（由 labels_to_yolo.py 生成）\n")
        f.write("path: %s\n" % os.path.abspath(args.out))
        f.write("train: images/train\nval: images/val\nnc: 1\nnames: ['head']\n")

    stats = {"images_train": n_tr, "images_val": n_va, "boxes": n_box,
             "empty_label": n_empty, "missing": n_miss,
             "avg_heads": round(n_box / max(1, n_tr + n_va), 1),
             "box_near": args.near, "box_far": args.far}
    with open(os.path.join(args.out, "stats.json"), "w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=1)
    print("[完成] train %d / val %d · %d 个框 · 空标注 %d · 缺图 %d · 平均 %.1f 头/图"
          % (n_tr, n_va, n_box, n_empty, n_miss, stats["avg_heads"]))
    print("       %s" % yaml_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
