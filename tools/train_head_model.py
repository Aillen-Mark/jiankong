#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""训练「人头检测」模型并导出 ONNX（单类 head）

背景：
    `data/models/count/` 里现成的 COCO/CrowdHuman **person** 模型在教室里不可用
    （实测：满教室漏 2/3、空教室零误报；CrowdHuman person 版反而把空桌椅当人，
    空教室报 79~178 人）。原因是"坐着的人体"被课桌椅背挡掉大半，与训练分布不符。
    人头永远在椅背以上，才是可数的目标。

前置：
    1) 标注：tools/crowdhuman_to_yolo.py 产出 data/crowdhuman_head/（nc=1, names=['head']）
       或用真实教室图 + tools/label_points.html 人工标（推荐，域更匹配）
    2) 环境：pip install ultralytics（本机已装 8.4.193 + torch 2.15）

用法：
    # 有 GPU（推荐，服务器 2×RTX 2080 Ti）：
    python tools/train_head_model.py --data data/crowdhuman_head/data.yaml \
        --model yolov8s.pt --epochs 80 --imgsz 960 --batch 16 --device 0

    # 只有 CPU（本机 16 核，慢，先小规模验证流水线）：
    python tools/train_head_model.py --data data/crowdhuman_head/data.yaml \
        --model yolov8n.pt --epochs 10 --imgsz 640 --batch 8 --device cpu --limit-ok

产出：
    runs/head/weights/best.pt
    data/models/count/head_<model>_<imgsz>.onnx      ← 给 count_lib / count_worker 用
    runs/head/report.json                             ← 训练指标与导出信息
"""
import argparse
import json
import os
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def main():
    ap = argparse.ArgumentParser(description="训练人头检测模型并导出 ONNX")
    ap.add_argument("--data", default="data/crowdhuman_head/data.yaml")
    ap.add_argument("--model", default="yolov8s.pt", help="yolov8n/s/m 起步（n 最快、s 平衡）")
    ap.add_argument("--epochs", type=int, default=80)
    ap.add_argument("--imgsz", type=int, default=960, help="训练/推理尺寸；单人头很小，960 或 1280 更好")
    ap.add_argument("--batch", type=int, default=16)
    ap.add_argument("--device", default="", help="0 / 0,1 / cpu；空则自动")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--project", default="runs")
    ap.add_argument("--name", default="head")
    ap.add_argument("--export-dir", default="data/models/count")
    ap.add_argument("--no-export", action="store_true")
    ap.add_argument("--limit-ok", action="store_true", help="允许在 CPU 上小规模跑（仅验证流水线）")
    args = ap.parse_args()

    if not os.path.exists(args.data):
        print("[错误] 数据集配置不存在：%s" % args.data)
        print("       先生成：python tools/crowdhuman_to_yolo.py --odgt ... --images ...")
        return 2

    import torch
    from ultralytics import YOLO

    use_cuda = torch.cuda.is_available()
    device = args.device or ("0" if use_cuda else "cpu")
    if device == "cpu" and not args.limit_ok:
        print("[警告] 检测到只有 CPU。全量训练会非常慢（5000 张 × 80 epoch ≈ 十几个小时）。")
        print("       建议到服务器（2×RTX 2080 Ti）上跑；只想验证流水线请加 --limit-ok")
        return 3
    print("[环境] torch %s · cuda=%s · device=%s" % (torch.__version__, use_cuda, device))

    model = YOLO(args.model)
    print("[训练] %s -> %s（epochs=%d imgsz=%d batch=%d）"
          % (args.model, args.name, args.epochs, args.imgsz, args.batch))
    results = model.train(
        data=args.data,
        epochs=args.epochs,
        imgsz=args.imgsz,
        batch=args.batch,
        device=device,
        workers=args.workers,
        project=args.project,
        name=args.name,
        exist_ok=True,
        # 小目标友好：不缩小 mosaic、提高 copy_paste 增强
        mosaic=0.8,
        scale=0.6,
        translate=0.15,
        hsv_h=0.015,
        hsv_s=0.5,
        hsv_v=0.4,
        patience=max(10, args.epochs // 4),
        verbose=True,
    )

    best = os.path.join(args.project, args.name, "weights", "best.pt")
    report = {
        "model_base": args.model,
        "epochs": args.epochs,
        "imgsz": args.imgsz,
        "device": device,
        "data": args.data,
        "best_pt": best,
        "exists": os.path.exists(best),
    }
    if hasattr(results, "results_dict"):
        report["metrics"] = {k: (float(v) if isinstance(v, (int, float)) else v)
                             for k, v in results.results_dict.items()}

    if os.path.exists(best) and not args.no_export:
        net = YOLO(best)
        # 训练尺寸 = 导出尺寸，避免"训练 960、推理 640"导致的召回塌陷
        onnx_path = net.export(format="onnx", imgsz=args.imgsz, opset=12,
                               dynamic=False, simplify=False)
        target = os.path.join(
            args.export_dir,
            "head_%s_%d.onnx" % (os.path.splitext(os.path.basename(args.model))[0], args.imgsz),
        )
        os.makedirs(args.export_dir, exist_ok=True)
        try:
            if os.path.exists(target):
                os.remove(target)
            os.replace(onnx_path, target)
        except Exception:
            import shutil
            shutil.move(onnx_path, target)
        report["onnx"] = target
        report["onnx_mb"] = round(os.path.getsize(target) / 1024.0 / 1024.0, 1)
        print("[导出] %s（%.1f MB）" % (target, report["onnx_mb"]))

    try:
        with open(os.path.join(args.project, args.name, "report.json"), "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
    except Exception:
        pass

    print("\n[完成] 下一步验证：")
    print("  python tools/check_onnx.py %s" % report.get("onnx", "<onnx>"))
    print("  python tools/count_worker.py --once --date <日期> --room <教室> --model %s"
          % report.get("onnx", "<onnx>"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
