#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""点标注（label_points.html 产出）→ YOLO 框标注（单类 head）

为什么需要这一步：
    `tools/label_points.html` 标的是**人头中心点**（人群计数领域的主流标法，标得快、
    歧义少）。但 YOLO 训练需要**框**。所以要把点扩成框。

框大小怎么定：
    人头在 1080p 教室画面里大约 40–75px（近处大、后排小）。本脚本按「点所在行的
    竖直位置」做透视缩放：越靠画面上方（越远），框越小。这比全场用同一尺寸更贴近
    真实投影关系，也让模型学到尺度分布。

    也可以用 --box-size 固定尺寸（最省事，适合先跑通流水线）。

用法：
    # 固定 48px 框（最省事）
    python tools/points_to_yolo.py --labels data/attendance-dataset/labels \
        --images data/attendance-dataset/raw --out data/classroom_head --box-size 48

    # 按纵向位置透视缩放（42px 近 → 26px 远，更像真实投影）
    python tools/points_to_yolo.py --labels ... --images ... --out ... \
        --persp 42,26

产物：
    data/classroom_head/images/{train,val}/*.jpg   （软链或复制）
    data/classroom_head/labels/{train,val}/*.txt
    data/classroom_head/data.yaml                  （nc=1, names=['head']）
    data/classroom_head/stats.json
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


def find_image(images_dir, stem):
    for ext in IMG_EXTS:
        p = os.path.join(images_dir, stem + ext)
        if os.path.exists(p):
            return p
    return None


def img_size(path):
    from PIL import Image
    with Image.open(path) as im:
        return im.size


def main():
    ap = argparse.ArgumentParser(description="点标注 -> YOLO 框标注（head 单类）")
    ap.add_argument("--labels", required=True, help="label_points.html 导出的 labels 目录（每个 json 一份）")
    ap.add_argument("--images", required=True, help="对应图片目录")
    ap.add_argument("--out", default="data/classroom_head")
    ap.add_argument("--box-size", type=float, default=48.0,
                    help="固定框边长（像素）。与 --persp 二选一")
    ap.add_argument("--persp", default="", help="透视缩放：'近,远' 例如 42,26；给了就忽略 --box-size")
    ap.add_argument("--val-ratio", type=float, default=0.15)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--copy", action="store_true")
    args = ap.parse_args()

    if not os.path.isdir(args.labels):
        print("[错误] labels 目录不存在：%s" % args.labels)
        return 2
    if not os.path.isdir(args.images):
        print("[错误] images 目录不存在：%s" % args.images)
        return 2

    near = far = None
    if args.persp:
        try:
            near, far = [float(x) for x in args.persp.split(",")[:2]]
        except ValueError:
            print("[错误] --persp 格式应为 '近,远'，例如 42,26")
            return 2

    os.makedirs(os.path.join(args.out, "images/train"), exist_ok=True)
    os.makedirs(os.path.join(args.out, "images/val"), exist_ok=True)
    os.makedirs(os.path.join(args.out, "labels/train"), exist_ok=True)
    os.makedirs(os.path.join(args.out, "labels/val"), exist_ok=True)

    rnd = random.Random(args.seed)
    files = sorted(f for f in os.listdir(args.labels) if f.endswith(".json"))
    if not files:
        print("[错误] labels 目录里没有 .json，先跑 label_points.html 标注")
        return 2

    n_img = n_val = n_head = n_missing = n_empty = 0
    per_img = []
    for fn in files:
        stem = os.path.splitext(fn)[0]
        try:
            with open(os.path.join(args.labels, fn), encoding="utf-8") as f:
                obj = json.load(f)
        except Exception as e:
            print("  [跳过] 读标注失败 %s: %s" % (fn, e))
            continue
        pts = obj.get("points") or []
        src = find_image(args.images, stem)
        if not src:
            n_missing += 1
            continue
        try:
            iw, ih = img_size(src)
        except Exception:
            n_missing += 1
            continue
        if not pts:
            n_empty += 1
        lines = []
        for p in pts:
            if not isinstance(p, (list, tuple)) or len(p) < 2:
                continue
            cx, cy = float(p[0]), float(p[1])
            if near is not None:
                # 透视缩放：y=0 时取远值，y=ih 时取近值
                t = min(max(cy / float(ih), 0.0), 1.0)
                side = far + (near - far) * t
            else:
                side = args.box_size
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
            if args.copy or os.name == "nt":
                shutil.copyfile(src, dst_img)
            else:
                if os.path.exists(dst_img):
                    os.remove(dst_img)
                os.symlink(os.path.abspath(src), dst_img)
        except Exception as e:
            print("  [跳过] 落图失败 %s: %s" % (stem, e))
            continue
        with open(dst_lab, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + ("\n" if lines else ""))
        n_head += len(lines)
        per_img.append(len(lines))
        if split == "train":
            n_img += 1
        else:
            n_val += 1

    yaml_path = os.path.join(args.out, "data.yaml")
    with open(yaml_path, "w", encoding="utf-8") as f:
        f.write("# 本教室人头检测 · 单类（由 points_to_yolo.py 生成）\n")
        f.write("path: %s\n" % os.path.abspath(args.out).replace("\\", "/"))
        f.write("train: images/train\nval: images/val\nnc: 1\nnames: ['head']\n")

    stats = {
        "labels_json": len(files),
        "images_train": n_img, "images_val": n_val,
        "head_boxes": n_head, "empty_label_images": n_empty, "missing_images": n_missing,
        "box": ("persp %g->%g" % (near, far)) if near else ("fixed %g" % args.box_size),
        "avg_heads_per_image": round(n_head / max(1, n_img + n_val), 2),
        "max_heads_in_one_image": max(per_img) if per_img else 0,
    }
    with open(os.path.join(args.out, "stats.json"), "w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=1)

    print("[完成] train %d / val %d，%d 个人头框，空标注图 %d，缺图 %d"
          % (n_img, n_val, n_head, n_empty, n_missing))
    print("       框尺寸：%s" % stats["box"])
    print("       配置：%s" % yaml_path)
    print("       下一步：python tools/train_head_model.py --data %s --model yolov8s.pt --epochs 80 --imgsz 960" % yaml_path)
    if n_head < 300:
        print("[提醒] 头框总数 < 300，训练容易欠拟合；建议标到 300 张图以上（约 3000+ 个头）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
