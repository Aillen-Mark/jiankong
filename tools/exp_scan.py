#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""线上实测：RTSP 缓冲是否导致"读到旧帧" + 连续采样下的人脸得分分布

在 master 上用 /opt/face/python 跑：
  /opt/face/python exp_scan.py --ip 10.20.4.99 --room 教学4楼4211 --xgh 617007 --sec 90
"""
import argparse
import json
import os
import sys
import time
import urllib.parse

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
try:
    from _secrets import secret as _secret  # noqa: E402
except Exception:
    def _secret(key, default=""):
        return os.environ.get(key) or default

WEB = "/opt/reid-web"
MODELS = os.path.join(WEB, "data", "models")
DB = os.path.join(WEB, "data", "face-db.json")
USER = _secret("CAM_USER", "admin")
PWD = _secret("CAM_PWD", "")


def rtsp(ip, subtype=0):
    u = urllib.parse.quote(str(USER or ""), safe="")
    p = urllib.parse.quote(str(PWD or ""), safe="")
    return f"rtsp://{u}:{p}@{ip}:554/cam/realmonitor?channel=1&subtype={subtype}"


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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ip", required=True)
    ap.add_argument("--room", default="")
    ap.add_argument("--xgh", required=True)
    ap.add_argument("--sec", type=float, default=90)
    ap.add_argument("--fps", type=float, default=5.0)
    ap.add_argument("--stale-sleep", type=float, default=40.0)
    ap.add_argument("--skip-stale", action="store_true")
    a = ap.parse_args()

    os.environ.setdefault(
        "OPENCV_FFMPEG_CAPTURE_OPTIONS",
        "rtsp_transport;tcp|stimeout;5000000|max_delay;500000")

    with open(DB, encoding="utf-8") as f:
        obj = json.load(f)
    people = obj["people"]
    mat = np.array([p["embedding"] for p in people], dtype=np.float32)
    idx = {p["xgh"]: i for i, p in enumerate(people)}
    eng = Engine()

    url = rtsp(a.ip, 0)
    out = {"room": a.room, "ip": a.ip, "url_subtype": 0}

    # ---------- 实验 A：缓冲陈旧度 ----------
    if not a.skip_stale:
        cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
        if not cap.isOpened():
            out["stale"] = {"error": "open failed"}
        else:
            for _ in range(5):
                cap.read()
            ok, f1 = cap.read()
            t1 = time.time()
            time.sleep(a.stale_sleep)
            ok2, f2 = cap.read()
            ok3, f3 = cap.read()
            time.sleep(1.0)
            ok4, f4 = cap.read()
            d12 = float(cv2.absdiff(f1, f2).mean()) if (ok and ok2) else None
            d23 = float(cv2.absdiff(f2, f3).mean()) if (ok2 and ok3) else None
            d34 = float(cv2.absdiff(f3, f4).mean()) if (ok3 and ok4) else None
            # 画面里有数字时钟的教室，差异小说明拿到的是旧帧
            out["stale"] = {"read_ok": [bool(ok), bool(ok2), bool(ok3), bool(ok4)],
                            "diff_first_to_after_sleep": d12,
                            "diff_after_sleep_1": d23,
                            "diff_after_sleep_2": d34,
                            "sleep": a.stale_sleep}
            cap.release()

    # ---------- 实验 B：连续采样得分分布 ----------
    cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
    if not cap.isOpened():
        out["scan"] = {"error": "open failed"}
        print(json.dumps(out, ensure_ascii=False))
        return
    try:
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    except Exception:  # noqa: BLE001
        pass
    frames = []
    t0 = time.time()
    nread = ndet = 0
    vectors = []
    while time.time() - t0 < a.sec:
        ok, frame = cap.read()
        if not ok:
            time.sleep(0.05)
            continue
        nread += 1
        if nread % max(1, int(round(25.0 / a.fps))) != 0:
            continue
        faces = eng.detect(frame)
        if faces is None or len(faces) == 0:
            continue
        f = max(faces, key=lambda z: float(z[2]) * float(z[3]))
        if float(f[2]) < 20:
            continue
        ndet += 1
        v = eng.embedding(frame, f)
        sims = mat @ v
        i = int(np.argmax(sims))
        rec = {"t": round(time.time() - t0, 1), "box": [int(f[2]), int(f[3])],
               "det": round(float(f[14]), 3), "top1": round(float(sims[i]), 3),
               "name": people[i]["xm"],
               "sched": round(float(sims[idx[a.xgh]]), 3) if a.xgh in idx else None}
        frames.append(rec)
        vectors.append(v)
    cap.release()

    out["scan"] = {"seconds": a.sec, "frames_read": nread, "detections": ndet,
                   "per_frame": frames}
    if vectors:
        V = np.array(vectors, dtype=np.float32)
        res = {}
        for k in (1, 2, 3, 5, 8, 12, len(vectors)):
            k = min(k, len(vectors))
            sel = vectors[:k]
            vv = np.mean(np.array(sel, dtype=np.float32), axis=0)
            vv /= np.linalg.norm(vv)
            sims = mat @ vv
            i = int(np.argmax(sims))
            res[f"first{k}"] = {"top1": round(float(sims[i]), 3), "name": people[i]["xm"],
                                "sched": round(float(sims[idx[a.xgh]]), 3) if a.xgh in idx else None}
        # 按单帧 sched 排序取最好的 k 帧平均
        order = sorted(range(len(vectors)), key=lambda j: frames[j]["sched"] or -9, reverse=True)
        for k in (2, 3, 5, 8, 12):
            k = min(k, len(vectors))
            vv = np.mean(np.array([vectors[j] for j in order[:k]], dtype=np.float32), axis=0)
            vv /= np.linalg.norm(vv)
            sims = mat @ vv
            i = int(np.argmax(sims))
            res[f"best{k}"] = {"top1": round(float(sims[i]), 3), "name": people[i]["xm"],
                               "sched": round(float(sims[idx[a.xgh]]), 3) if a.xgh in idx else None}
        out["averages"] = res
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
