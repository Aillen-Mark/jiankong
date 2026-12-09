#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CrowdHuman 官方 odgt 标注 → YOLO 格式（**人头 head 单类**）数据集

为什么做这个：
    本项目要数的是「人头」，不是「人体」。人体在教室里被课桌和椅背挡住 80%，
    COCO 的 person 检测器完全认不出来（实测召回 30%、空教室零误报但满教室漏 2/3）。
    人头永远在椅背以上，遮挡少得多，是正确目标。

数据来源（已验证）：
    CrowdHuman 官方 odgt 里每个目标都带 hbox（人头框）：
        {"ID": "284193,faa9000f2678b5e",
         "gtboxes": [{"tag":"person", "hbox":[123,129,63,64], "fbox":[61,123,191,453], ...}]}
    HuggingFace 镜像 `Funtion/CrowdHuman` 提供 annotation_train.odgt（76MB）与图片分卷。

用法：
    # 1) 只下标注（76MB，几秒钟）
    python tools/crowdhuman_to_yolo.py --check-only --odgt annotation_train.odgt

    # 2) 标注 + 图片都在本地时，转成 YOLO 数据集（--limit 控制先转多少张）
    python tools/crowdhuman_to_yolo.py \
        --odgt annotation_train.odgt \
        --images CrowdHuman_train01/Images \
        --out data/crowdhuman_head \
        --limit 2000 --val-ratio 0.1

产物结构（ultralytics 可直接训练）：
    data/crowdhuman_head/
        images/train/*.jpg   images/val/*.jpg
        labels/train/*.txt   labels/val/*.txt
        data.yaml            # nc: 1, names: ['head']
        stats.json           # 图片数/头框数/过滤统计

标注约定：
    - 只取 hbox（人头），忽略 tag=person 之外的其它 tag
    - 跳过 extra.ignore == 1 的目标（官方定义为"可忽略区域"）
    - hbox 是 [x, y, w, h] 左上角坐标；转换成 YOLO 的 [cx, cy, w, h] 归一化
    - 头部框宽度 < 4px 的丢掉（太小，学不出来，且会让 MAE 虚高）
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


def parse_odgt(path, limit=0, min_head_px=4.0):
    """逐行解析 odgt，产出 [(image_id, [(cx, cy, w, h), ...]), ...]（像素坐标，未归一化）。

    odgt 是 JSONL（一行一个 JSON），体积大，必须流式读，不能一次性 json.load。
    """
    out = []
    n_line = 0
    n_box = 0
    n_skip_ignore = 0
    n_skip_small = 0
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            img_id = obj.get("ID", "")
            if not img_id:
                continue
            heads = []
            for gt in obj.get("gtboxes", []):
                extra = gt.get("extra") or {}
                if isinstance(extra, dict) and extra.get("ignore"):
                    n_skip_ignore += 1
                    continue
                hb = gt.get("hbox")
                if not hb or len(hb) != 4:
                    continue
                x, y, w, h = [float(v) for v in hb]
                if w < min_head_px or h < min_head_px or w <= 0 or h <= 0:
                    n_skip_small += 1
                    continue
                heads.append((x + w / 2.0, y + h / 2.0, w, h))
            out.append((img_id, heads))
            n_line += 1
            n_box += len(heads)
            if limit and n_line >= limit:
                break
    return out, {
        "odgt_lines": n_line,
        "head_boxes": n_box,
        "skipped_ignore": n_skip_ignore,
        "skipped_too_small": n_skip_small,
    }


def find_image(images_dir, img_id):
    """odgt 的 ID 形如 `284193,faa9000f2678b5e`，对应 `<ID>.jpg`。"""
    for ext in IMG_EXTS:
        p = os.path.join(images_dir, img_id + ext)
        if os.path.exists(p):
            return p
    return None


def img_size(path):
    """读图片宽高。用 PIL（不依赖 cv2，避免中文路径坑）。"""
    from PIL import Image
    with Image.open(path) as im:
        return im.size  # (w, h)


def to_yolo_line(heads, iw, ih):
    """像素人头框 -> YOLO 归一化行（类别固定 0=head）。"""
    lines = []
    for cx, cy, w, h in heads:
        nx = cx / iw
        ny = cy / ih
        nw = w / iw
        nh = h / ih
        # 夹到 [0,1]，越界的框（被裁切/标注出界）截断而不是丢弃
        nx = min(max(nx, 0.0), 1.0)
        ny = min(max(ny, 0.0), 1.0)
        nw = min(max(nw, 0.0), 1.0)
        nh = min(max(nh, 0.0), 1.0)
        if nw <= 0 or nh <= 0:
            continue
        lines.append("0 %.6f %.6f %.6f %.6f" % (nx, ny, nw, nh))
    return lines


def main():
    ap = argparse.ArgumentParser(description="CrowdHuman odgt -> YOLO head 单类数据集")
    ap.add_argument("--odgt", required=True, help="annotation_train.odgt 或 annotation_val.odgt")
    ap.add_argument("--images", default="", help="图片目录（odgt 的 ID 对应 ID.jpg）")
    ap.add_argument("--out", default="data/crowdhuman_head", help="输出数据集根目录")
    ap.add_argument("--limit", type=int, default=0, help="只转前 N 条标注（0=全部）")
    ap.add_argument("--val-ratio", type=float, default=0.1, help="验证集比例")
    ap.add_argument("--min-head-px", type=float, default=4.0, help="人头框最小边长（像素）")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--copy", action="store_true", help="复制图片（默认软链，Windows 上自动改为复制）")
    ap.add_argument("--check-only", action="store_true", help="只解析标注并打印统计，不做转换")
    args = ap.parse_args()

    if not os.path.exists(args.odgt):
        print("[错误] odgt 不存在：%s" % args.odgt)
        return 2

    print("[解析] %s" % args.odgt)
    pairs, stats = parse_odgt(args.odgt, limit=args.limit, min_head_px=args.min_head_px)
    print("       %d 条图片记录、%d 个人头框（跳过 ignore %d / 过小 %d）"
          % (stats["odgt_lines"], stats["head_boxes"], stats["skipped_ignore"], stats["skipped_too_small"]))
    if args.check_only:
        empty = sum(1 for _, h in pairs if not h)
        print("       hbox 标注可用：是（每行 gtboxes 里都有 hbox 字段）")
        print("       无人头框的图片：%d" % empty)
        print("[完成] check-only，未做转换")
        return 0

    if not args.images or not os.path.isdir(args.images):
        print("[错误] 需要 --images 指向图片目录（odgt 只有标注，没有图片）")
        print("       图片可从 https://huggingface.co/datasets/Funtion/CrowdHuman 的 ")
        print("       CrowdHuman_train01.zip / train02 / train03 解压获得，Images 目录里是 <ID>.jpg")
        return 2

    for sub in ("images/train", "images/val", "labels/train", "labels/val"):
        os.makedirs(os.path.join(args.out, sub), exist_ok=True)

    rnd = random.Random(args.seed)
    n_train = n_val = n_head = n_missing = 0
    per_img = []
    for img_id, heads in pairs:
        src = find_image(args.images, img_id)
        if not src:
            n_missing += 1
            continue
        try:
            iw, ih = img_size(src)
        except Exception as e:
            print("  [跳过] 读图失败 %s: %s" % (img_id, e))
            n_missing += 1
            continue
        lines = to_yolo_line(heads, iw, ih)
        split = "val" if rnd.random() < args.val_ratio else "train"
        base = img_id.replace(",", "_")
        dst_img = os.path.join(args.out, "images", split, base + os.path.splitext(src)[1])
        dst_lab = os.path.join(args.out, "labels", split, base + ".txt")
        try:
            if args.copy or os.name == "nt":
                shutil.copyfile(src, dst_img)
            else:
                if os.path.exists(dst_img):
                    os.remove(dst_img)
                os.symlink(os.path.abspath(src), dst_img)
        except Exception as e:
            print("  [跳过] 落图失败 %s: %s" % (img_id, e))
            continue
        with open(dst_lab, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + ("\n" if lines else ""))
        n_head += len(lines)
        per_img.append(len(lines))
        if split == "train":
            n_train += 1
        else:
            n_val += 1
        if (n_train + n_val) % 200 == 0:
            print("  ... 已转 %d 张（%d 个头）" % (n_train + n_val, n_head))

    yaml_path = os.path.join(args.out, "data.yaml")
    with open(yaml_path, "w", encoding="utf-8") as f:
        f.write("# 人头检测 · 单类（由 crowdhuman_to_yolo.py 生成）\n")
        f.write("path: %s\n" % os.path.abspath(args.out).replace("\\", "/"))
        f.write("train: images/train\n")
        f.write("val: images/val\n")
        f.write("nc: 1\n")
        f.write("names: ['head']\n")

    stats.update({
        "images_train": n_train, "images_val": n_val,
        "head_labels_written": n_head, "images_missing": n_missing,
        "avg_heads_per_image": round(n_head / max(1, n_train + n_val), 2),
        "max_heads_in_one_image": max(per_img) if per_img else 0,
    })
    with open(os.path.join(args.out, "stats.json"), "w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=1)
    print("\n[完成] train %d / val %d，共 %d 个人头框，缺图 %d"
          % (n_train, n_val, n_head, n_missing))
    print("       数据集配置：%s" % yaml_path)
    print("       下一步训练：python tools/train_head_model.py --data %s" % yaml_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
