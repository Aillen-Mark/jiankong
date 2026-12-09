#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成教师人脸特征库 data/face-db.json。

检测：YuNet（OpenCV 官方，1080p 画面里稳定）
对齐：SFace alignCrop（按 5 点关键点对齐到 112x112）
识别：ArcFace w600k_r50（InsightFace，512 维，区分度优于 SFace）

底库自检会输出：本人 top-1 命中率、同人最低分、异人最高分 / P99，
用于确定核验阈值（默认 0.40）。

用法：
    python3 tools/build_face_db.py --photos data/teacher-photos --models data/models
"""
import argparse
import datetime as dt
import json
import os

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DET_MODEL = "face_detection_yunet_2023mar.onnx"
ALIGN_MODEL = "face_recognition_sface_2021dec.onnx"
ARC_MODEL = "w600k_r50.onnx"

# 实拍 vs 证件照的核验阈值（余弦）。底库异人最高约 0.35，实拍同人约 0.45-0.62。
DEFAULT_THRESHOLD = 0.40


def pick_face(faces):
    """取面积最大的脸（讲台教师离后摄像头最近，通常是最大的脸）"""
    if faces is None:
        return None
    best, best_key = None, -1
    for f in faces:
        w, h = float(f[2]), float(f[3])
        if w <= 0 or h <= 0:
            continue
        key = w * h * (0.5 + float(f[-1]))
        if key > best_key:
            best, best_key = f, key
    return best


class FaceEngine:
    def __init__(self, models, recognizer="arcface"):
        self.det = cv2.FaceDetectorYN.create(
            os.path.join(models, DET_MODEL), "", (320, 320),
            score_threshold=0.7, nms_threshold=0.3, top_k=5000)
        self.aligner = cv2.FaceRecognizerSF.create(os.path.join(models, ALIGN_MODEL), "")
        self.recognizer = recognizer
        if recognizer == "arcface":
            self.net = cv2.dnn.readNetFromONNX(os.path.join(models, ARC_MODEL))
            self.dim = 512
        elif recognizer == "sface":
            self.net = None
            self.dim = 128
        else:
            raise SystemExit("--recognizer 只支持 arcface / sface")

    def detect(self, img):
        h, w = img.shape[:2]
        self.det.setInputSize((w, h))
        _, faces = self.det.detect(img)
        return faces

    def embedding(self, img, face):
        aligned = self.aligner.alignCrop(img, face)  # 112x112 BGR
        if self.recognizer == "sface":
            v = self.aligner.feature(aligned).reshape(-1).astype(np.float32)
        else:
            rgb = cv2.cvtColor(aligned, cv2.COLOR_BGR2RGB).astype(np.float32)
            blob = ((rgb - 127.5) / 127.5).transpose(2, 0, 1)[None]
            self.net.setInput(blob)
            v = self.net.forward().reshape(-1).astype(np.float32)
        n = float(np.linalg.norm(v))
        return v / n if n > 0 else v

    def embed_image(self, img):
        face = pick_face(self.detect(img))
        if face is None:
            return None, None
        return self.embedding(img, face), face


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--photos", default=os.path.join(ROOT, "data", "teacher-photos"))
    ap.add_argument("--models", default=os.path.join(ROOT, "data", "models"))
    ap.add_argument("--out", default=os.path.join(ROOT, "data", "face-db.json"))
    ap.add_argument("--recognizer", default="arcface", choices=["arcface", "sface"])
    ap.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    args = ap.parse_args()

    engine = FaceEngine(args.models, args.recognizer)
    with open(os.path.join(args.photos, "manifest.json"), encoding="utf-8") as f:
        manifest = json.load(f)

    people, failed = [], []
    for p in manifest.get("people") or []:
        path = os.path.join(args.photos, p["file"])
        img = cv2.imread(path)
        if img is None:
            failed.append({**p, "reason": "无法读取图片"})
            continue
        feat, face = engine.embed_image(img)
        if feat is None:
            failed.append({**p, "reason": "未检出人脸"})
            continue
        people.append({
            "xgh": p["xgh"],
            "xm": p["xm"],
            "file": p["file"],
            "detScore": round(float(face[-1]), 4),
            "faceBox": [round(float(x), 1) for x in face[:4]],
            "embedding": [round(float(x), 6) for x in feat],
        })

    mat = np.array([p["embedding"] for p in people], dtype=np.float32)
    sims = mat @ mat.T
    hits, same, diff = 0, [], []
    for i, p in enumerate(people):
        top = int(np.argmax(sims[i]))
        if people[top]["xgh"] == p["xgh"]:
            hits += 1
        same.append(float(sims[i, i]))
        for j in range(len(people)):
            if j != i:
                diff.append(float(sims[i, j]))
    report = {
        "people": len(people),
        "failed": len(failed),
        "top1Self": f"{hits}/{len(people)}",
        "selfMin": round(min(same), 4) if same else None,
        "impostorMax": round(max(diff), 4) if diff else None,
        "impostorP99": round(float(np.percentile(diff, 99)), 4) if diff else None,
    }

    out = {
        "generatedAt": dt.datetime.now().isoformat(timespec="seconds"),
        "detector": f"YuNet ({DET_MODEL})",
        "aligner": f"SFace alignCrop ({ALIGN_MODEL})",
        "recognizer": ("ArcFace w600k_r50" if args.recognizer == "arcface" else "SFace 2021dec"),
        "metric": "cosine (embeddings L2-normalized)",
        "threshold": args.threshold,
        "dim": len(people[0]["embedding"]) if people else 0,
        "report": report,
        "failed": failed,
        "people": sorted(people, key=lambda x: x["xgh"]),
    }
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)
    print(json.dumps(report, ensure_ascii=False, indent=1))
    if failed:
        print("失败：" + "、".join(f"{x['xm']}({x['xgh']}):{x['reason']}" for x in failed))
    print(f"已写入 {args.out}（{os.path.getsize(args.out) / 1024:.0f} KB）")


if __name__ == "__main__":
    main()
