#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""人脸链路基准：检测质量 / 正脸门控 / ROI 放大 / 多帧平均 的实测对比

用法:
  python3 tools/bench_face.py docs/face-evidence/2026-10-26/raw/*.jpg --xgh <STUDENT_ID>
  python3 tools/bench_face.py SNAP.jpg --roi          # 额外跑 ROI 裁放对比

不改任何线上代码，只读 data/models + data/face-db.json。
"""
import argparse
import glob
import json
import os
import sys

import cv2
import numpy as np

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
MODELS = os.path.join(ROOT, "data", "models")
DB = os.path.join(ROOT, "data", "face-db.json")


class Engine:
    def __init__(self, score_thr=0.6):
        self.det = cv2.FaceDetectorYN.create(
            os.path.join(MODELS, "face_detection_yunet_2023mar.onnx"), "",
            (320, 320), score_threshold=score_thr, nms_threshold=0.3, top_k=5000)
        self.aligner = cv2.FaceRecognizerSF.create(
            os.path.join(MODELS, "face_recognition_sface_2021dec.onnx"), "")
        self.net = cv2.dnn.readNetFromONNX(os.path.join(MODELS, "w600k_r50.onnx"))

    def detect(self, img):
        h, w = img.shape[:2]
        self.det.setInputSize((w, h))
        _, faces = self.det.detect(img)
        return faces

    def embedding(self, img, face):
        aligned = self.aligner.alignCrop(img, face)
        rgb = cv2.cvtColor(aligned, cv2.COLOR_BGR2RGB).astype(np.float32)
        self.net.setInput(((rgb - 127.5) / 127.5).transpose(2, 0, 1)[None])
        v = self.net.forward().reshape(-1).astype(np.float32)
        n = float(np.linalg.norm(v))
        return v / n if n > 0 else v


def load_db(path=DB):
    with open(path, encoding="utf-8") as f:
        obj = json.load(f)
    people = obj["people"]
    mat = np.array([p["embedding"] for p in people], dtype=np.float32)
    idx = {p["xgh"]: i for i, p in enumerate(people)}
    return people, mat, idx


def frontal_metrics(f):
    """YuNet 15 维: 0-3 bbox, 4-5 右眼, 6-7 左眼, 8-9 鼻, 10-11 右嘴角, 12-13 左嘴角, 14 score"""
    x, y, w, h = [float(v) for v in f[:4]]
    re, le, nt = (f[4], f[5]), (f[6], f[7]), (f[8], f[9])
    rcm, lcm = (f[10], f[11]), (f[12], f[13])
    if w <= 0 or h <= 0:
        return None
    eye_dx = abs(le[0] - re[0]) / w
    eye_dy = abs(le[1] - re[1]) / h
    nose_off = abs(nt[0] - (re[0] + le[0]) / 2.0) / w
    mouth_dy = ((rcm[1] + lcm[1]) / 2.0 - nt[1]) / h
    # 眼睛是否落在框内（侧脸时鼻子/嘴会跑偏）
    inside = sum(1 for px, py in (re, le, nt, rcm, lcm)
                 if x - 0.15 * w <= px <= x + 1.15 * w and y - 0.15 * h <= py <= y + 1.15 * h)
    return {"eye_dx": eye_dx, "eye_dy": eye_dy, "nose_off": nose_off,
            "mouth_dy": mouth_dy, "pts_inside": inside}


def frontal_ok(m, want="far"):
    if m is None:
        return False, "no-metrics"
    if m["pts_inside"] < 4:
        return False, f"pts_inside={m['pts_inside']}"
    if not (0.22 <= m["eye_dx"] <= 0.52):
        return False, f"eye_dx={m['eye_dx']:.2f}"
    if m["eye_dy"] > 0.14:
        return False, f"eye_dy={m['eye_dy']:.2f}"
    if m["nose_off"] > 0.18:
        return False, f"nose_off={m['nose_off']:.2f}"
    if m["mouth_dy"] < 0.05:
        return False, f"mouth_dy={m['mouth_dy']:.2f}"
    return True, "ok"


def score_vec(vec, mat, idx, xgh):
    sims = mat @ vec
    i = int(np.argmax(sims))
    sched = float(sims[idx[xgh]]) if xgh in idx else None
    return float(sims[i]), i, sched


def run(path, eng, people, mat, idx, xgh, roi=False):
    img = cv2.imread(path)
    if img is None:
        print(f"!! 读不到 {path}")
        return None
    faces = eng.detect(img)
    if faces is None or len(faces) == 0:
        print(f"{os.path.basename(path):48s} 无检测")
        return None
    f = max(faces, key=lambda z: float(z[2]) * float(z[3]))
    m = frontal_metrics(f)
    ok, why = frontal_ok(m)
    vec = eng.embedding(img, f)
    top, ti, sched = score_vec(vec, mat, idx, xgh)
    line = (f"{os.path.basename(path):48s} "
            f"box={int(f[2])}x{int(f[3])} det={float(f[14]):.3f} "
            f"eye_dx={m['eye_dx']:.2f} eye_dy={m['eye_dy']:.2f} nose={m['nose_off']:.2f} "
            f"pts={m['pts_inside']} gate={'PASS' if ok else 'REJ:' + why} "
            f"top1={top:.3f}({people[ti]['xm']}) sched={sched:.3f}")
    print(line)
    out = {"path": path, "box": (float(f[2]), float(f[3])), "det": float(f[14]),
           "metrics": m, "pass": ok, "why": why, "top1": top, "top1_name": people[ti]["xm"],
           "sched": sched, "vec": vec}

    if roi:
        x, y, w, h = [float(v) for v in f[:4]]
        mx, my = 1.6 * w, 1.6 * h
        x0 = max(0, int(x - mx)); y0 = max(0, int(y - my))
        x1 = min(img.shape[1], int(x + w + mx)); y1 = min(img.shape[0], int(y + h + my))
        crop = img[y0:y1, x0:x1]
        for sc in (2, 3, 4):
            up = cv2.resize(crop, None, fx=sc, fy=sc, interpolation=cv2.INTER_LANCZOS4)
            f2s = eng.detect(up)
            if f2s is None or len(f2s) == 0:
                print(f"   ROI×{sc}: 无检测")
                continue
            f2 = max(f2s, key=lambda z: float(z[2]) * float(z[3]))
            v2 = eng.embedding(up, f2)
            t2, i2, s2 = score_vec(v2, mat, idx, xgh)
            print(f"   ROI×{sc}: box={int(f2[2])}x{int(f2[3])} det={float(f2[14]):.3f} "
                  f"top1={t2:.3f}({people[i2]['xm']}) sched={s2:.3f}")
            out[f"roi{sc}"] = {"top1": t2, "sched": s2, "box": (float(f2[2]), float(f2[3]))}
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+")
    ap.add_argument("--xgh", required=True)
    ap.add_argument("--roi", action="store_true")
    ap.add_argument("--avg", action="store_true", help="对通过门控的样本做特征平均")
    ap.add_argument("--score-thr", type=float, default=0.6)
    a = ap.parse_args()

    files = []
    for p in a.files:
        files.extend(sorted(glob.glob(p)) if any(c in p for c in "*?[") else [p])
    eng = Engine(a.score_thr)
    people, mat, idx = load_db()
    print(f"底库 {len(people)} 人 · 检测门槛 {a.score_thr} · 目标工号 {a.xgh}\n")
    got = []
    for p in files:
        r = run(p, eng, people, mat, idx, a.xgh, roi=a.roi)
        if r:
            got.append(r)
    if a.avg and got:
        for tag in ("all", "gated"):
            sel = [r for r in got if r["pass"]] if tag == "gated" else got
            if not sel:
                print(f"\n平均[{tag}] 无样本")
                continue
            v = np.mean(np.array([r["vec"] for r in sel]), axis=0)
            v /= np.linalg.norm(v)
            t, i, s = score_vec(v, mat, idx, a.xgh)
            print(f"\n平均[{tag}] n={len(sel)} → top1={t:.3f}({people[i]['xm']}) sched={s:.3f}")
        best = max((r for r in got if r["pass"]), key=lambda r: r["sched"], default=None)
        if best:
            print(f"单帧最好(过门控) → sched={best['sched']:.3f} {os.path.basename(best['path'])}")


if __name__ == "__main__":
    sys.exit(main())
