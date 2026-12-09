#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""教室人脸识别 worker（部署在 master，使用 /opt/face/python）。

流程：
  1. 从课表缓存里找出当前正在上的课（按摄像头机位远近配置采样参数）
  2. 直接拉该教室后摄像头 1080p 主码流（subtype=0）
  3. YuNet 检测人脸 -> SFace 5 点对齐 -> ArcFace 提 512 维特征
  4. 与教师照片底库比对：1:1 核验课表教师，1:N 找出讲台上实际是谁
  5. 写 data/face-status.json（各教室最新结果）与 data/face-events/*.jsonl（事件）

用法（服务器）：
  /opt/face/python/bin/python3 /opt/reid-web/tools/face_worker.py \
      --root /opt/reid-web --cameras /opt/cameras.json --interval 20
"""
import argparse
import datetime as dt
import json
import os
import re
import signal
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

import cv2
import numpy as np

_TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)
try:
    from room_util import canon_room  # noqa: E402
except Exception:  # room_util.py 未同步到目标机时不要直接崩，退化为旧口径并告警
    sys.stderr.write("[warn] room_util 不可用，教室名退化为旧口径（·后 剥离 + 教学4楼→教学四楼）\n")

    def canon_room(name):
        s = (name or "").strip().replace("·后", "").replace("·前", "")
        s = s.replace("教学4楼", "教学四楼")
        return "".join(s.split())

STOP = False
DEFAULTS = {
    "stale_keep": 300,
    # 单次识别：有课表的课，整节课内低频重试，抓到一次确定身份就固定
    "retry_interval": 30,
    # 只用于无课表教室/调试；有课表的课不设次数上限
    "max_attempts": 8,
    # 无课表教室：按小时分段，每小时最多识别几次
    "unscheduled_retry": 300,
    "unscheduled_attempts": 2,
    "workers": 6,
    # 按摄像头机位远近配置采样参数（内部使用，不在页面展示）
    # 实测正脸宽度：近 48-73px / 中 34-37px / 远 26-27px；远机位阈值提高，减少误报
    # v2 采样：连续读流（避免 RTSP 缓冲返回旧帧）+ 正脸门控 + 多帧融合
    #   scan_sec  每次尝试持续读流秒数；scan_fps 每秒检测帧数
    #   min_det   质量门控的检测分下限（实测：真脸 0.87+，杂检 0.60-0.80）
    #   topk      融合时取相似度最高的几帧求平均
    #   scan_gap  两次尝试之间的空档秒数
    "profiles": {
        "near": {"min_face": 36, "burst": 6, "max_sec": 3.0, "threshold": 0.45, "lower": 0.32,
                 "scan_sec": 10.0, "scan_fps": 4.0, "min_det": 0.80, "topk": 6, "scan_gap": 4},
        "mid": {"min_face": 30, "burst": 5, "max_sec": 2.8, "threshold": 0.45, "lower": 0.32,
                "scan_sec": 14.0, "scan_fps": 3.5, "min_det": 0.80, "topk": 6, "scan_gap": 4},
        "far": {"min_face": 24, "burst": 4, "max_sec": 2.6, "threshold": 0.50, "lower": 0.36,
                "scan_sec": 18.0, "scan_fps": 3.0, "min_det": 0.80, "topk": 6, "scan_gap": 4},
    },
    # 门控放宽后的第二档检测分（严格档无样本时启用，仍远高于杂检的 0.60-0.78）
    "min_det_relaxed": 0.68,
    # 同一人脸簇的余弦相似度下限；跨人平均会把不同人糊成假身份
    "cluster_sim": 0.45,
    # 单次尝试最多做多少次特征提取（控制 CPU）
    "max_embed": 32,
    # 整节课证据池上限：按与课表教师的相似度保留最好的 N 个样本
    "pool_max": 24,
    # —— 讲台区门控（防止把台下学生认成老师）——
    # 底边排除带：脸中心落在这条线以下的一律丢弃（前排学生离机位近、位置低）
    "bottom_reject": 0.68,
    # 没有讲台标定时的兜底垂直带
    "band_top": 0.08,
    "band_bottom": 0.62,
    # 学到讲台锚点后允许的偏移（归一化）。x 必须宽——实测同一节课里老师
    # 会从讲台走到画面最左（x 0.05~0.37），锚点太窄会把真老师挡在外面。
    "zone_rx": 0.34,
    "zone_ry": 0.22,
    # 至少积累几次确认再启用锚点；太早启用容易被一次误判带偏
    "zone_min_history": 2,
    # 连续多少次"只因为出框而没样本"就自动放开锚点
    "zone_self_heal": 4,
    # 只有 >= 这个分数的高置信命中才用来更新讲台锚点
    "zone_learn_score": 0.55,
    # —— 二次确认：同一身份要在两次独立扫描里都命中，且位置基本没变 ——
    "confirm_attempts": 2,
    "confirm_shift": 0.08,
    # —— 开课延迟：课程开始后多少分钟才允许识别（老师需要进入讲课状态） ——
    "class_delay_min": 5,
    "class_end_margin_min": 1,
}


def now_str():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today():
    return dt.date.today().isoformat()


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def norm_room(s):
    return canon_room(s)


def parse_dt(s):
    try:
        return dt.datetime.strptime((s or "")[:19], "%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        return None


def atomic_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def load_podium_zone(root):
    """教室 -> 讲台锚点（归一化坐标 + 容差）。锚点由高置信命中自动学出来。"""
    path = os.path.join(root, "data", "podium-zone.json")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_podium_zone(root, zones):
    try:
        atomic_json(os.path.join(root, "data", "podium-zone.json"), zones)
    except Exception as e:  # noqa: BLE001
        log(f"讲台锚点写入失败: {e}")


def zone_gate(nx, ny, zone):
    """讲台区门控：返回 (是否通过, 原因)"""
    bottom = float(DEFAULTS.get("bottom_reject", 0.68))
    if ny > bottom:
        return False, "bottom"          # 画面底部＝前排学生
    if zone and zone.get("nx") is not None and int(zone.get("n") or 0) >= int(DEFAULTS.get("zone_min_history", 2)):
        rx = float(zone.get("rx") or DEFAULTS["zone_rx"])
        ry = float(zone.get("ry") or DEFAULTS["zone_ry"])
        if abs(nx - float(zone["nx"])) > rx or abs(ny - float(zone["ny"])) > ry:
            return False, "outside_zone"
        return True, "zone"
    top = float(DEFAULTS.get("band_top", 0.08))
    bot = float(DEFAULTS.get("band_bottom", 0.62))
    if not (top <= ny <= bot):
        return False, "outside_band"
    return True, "band"


def pick_face(faces):
    if faces is None:
        return None
    best, key = None, -1
    for f in faces:
        w, h = float(f[2]), float(f[3])
        if w <= 0 or h <= 0:
            continue
        k = w * h * (0.5 + float(f[-1]))
        if k > key:
            best, key = f, k
    return best


def frontal_metrics(f):
    """YuNet 输出 15 维：0-3 bbox，4-5 右眼，6-7 左眼，8-9 鼻尖，10-11 右嘴角，12-13 左嘴角，14 检测分"""
    x, y, w, h = [float(v) for v in f[:4]]
    if w <= 0 or h <= 0:
        return None
    re, le, nt = (f[4], f[5]), (f[6], f[7]), (f[8], f[9])
    rcm, lcm = (f[10], f[11]), (f[12], f[13])
    pts = (re, le, nt, rcm, lcm)
    inside = sum(1 for px, py in pts
                 if x - 0.2 * w <= px <= x + 1.2 * w and y - 0.2 * h <= py <= y + 1.2 * h)
    return {
        "eye_dx": abs(le[0] - re[0]) / w,
        "eye_dy": abs(le[1] - re[1]) / h,
        "nose_off": abs(nt[0] - (re[0] + le[0]) / 2.0) / w,
        "mouth_dy": ((rcm[1] + lcm[1]) / 2.0 - nt[1]) / h,
        "pts_inside": inside,
    }


def frontal_ok(m):
    """正脸门控：后脑勺/侧脸/误检在采样阶段就丢掉，不进证据、不算一次有效尝试"""
    if m is None:
        return False, "no_metrics"
    if m["pts_inside"] < 4:
        return False, f"pts={m['pts_inside']}"
    if not (0.20 <= m["eye_dx"] <= 0.55):
        return False, f"eye_dx={m['eye_dx']:.2f}"
    if m["eye_dy"] > 0.15:
        return False, f"eye_dy={m['eye_dy']:.2f}"
    if m["nose_off"] > 0.20:
        return False, f"nose_off={m['nose_off']:.2f}"
    if m["mouth_dy"] < 0.03:
        return False, f"mouth_dy={m['mouth_dy']:.2f}"
    return True, "ok"


def norm_vec(v):
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


def cluster_samples(samples, sim=0.45):
    """按特征余弦相似度贪心聚类：只能同一人的帧求平均，跨人会糊出假身份"""
    clusters = []
    for s in samples:
        for c in clusters:
            if float(c["centroid"] @ s["vec"]) >= sim:
                c["members"].append(s)
                c["centroid"] = norm_vec(
                    np.mean(np.array([m["vec"] for m in c["members"]], dtype=np.float32), axis=0))
                break
        else:
            clusters.append({"centroid": s["vec"], "members": [s]})
    for c in clusters:
        c["quality"] = float(sum(m["quality"] for m in c["members"]) / len(c["members"]))
    return clusters


class FaceEngine:
    def __init__(self, models, threshold=0.40):
        self.det = cv2.FaceDetectorYN.create(
            os.path.join(models, "face_detection_yunet_2023mar.onnx"), "", (320, 320),
            score_threshold=0.6, nms_threshold=0.3, top_k=5000)
        self.aligner = cv2.FaceRecognizerSF.create(
            os.path.join(models, "face_recognition_sface_2021dec.onnx"), "")
        self.net = cv2.dnn.readNetFromONNX(os.path.join(models, "w600k_r50.onnx"))
        self.threshold = threshold
        self.lock = threading.Lock()  # OpenCV DNN 不是线程安全的，多教室并发时串行推理

    def detect(self, img):
        h, w = img.shape[:2]
        with self.lock:
            self.det.setInputSize((w, h))
            _, faces = self.det.detect(img)
        return faces

    def embedding(self, img, face):
        with self.lock:
            aligned = self.aligner.alignCrop(img, face)
            rgb = cv2.cvtColor(aligned, cv2.COLOR_BGR2RGB).astype(np.float32)
            self.net.setInput(((rgb - 127.5) / 127.5).transpose(2, 0, 1)[None])
            v = self.net.forward().reshape(-1).astype(np.float32)
        n = float(np.linalg.norm(v))
        return v / n if n > 0 else v


class FaceDB:
    def __init__(self, path):
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
        self.meta = {k: obj.get(k) for k in ("generatedAt", "recognizer", "threshold", "report", "dim")}
        self.people = obj.get("people") or []
        self.by_xgh = {p["xgh"]: i for i, p in enumerate(self.people)}
        self.mat = np.array([p["embedding"] for p in self.people], dtype=np.float32)

    def match(self, vec):
        if not self.people:
            return None
        sims = self.mat @ vec
        i = int(np.argmax(sims))
        p = self.people[i]
        return {"xgh": p["xgh"], "xm": p["xm"], "score": round(float(sims[i]), 3)}

    def score_of(self, xgh, vec):
        i = self.by_xgh.get(xgh)
        if i is None:
            return None
        return round(float(self.mat[i] @ vec), 3)


def load_schedule(root, date):
    """优先读 server.py 的课表缓存；没有就请求本机 8090"""
    path = os.path.join(root, "data", "cache", f"schedule-{date}.json")
    try:
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
        rows = obj.get("rows") or []
        if rows:
            return rows, "cache"
    except Exception:  # noqa: BLE001
        pass
    try:
        base = os.environ.get("REID_WEB", "http://127.0.0.1:8090")
        with urllib.request.urlopen(f"{base}/api/schedule?date={date}", timeout=40) as r:
            d = json.loads(r.read().decode("utf-8"))
        return d.get("rows") or [], "api"
    except Exception as e:  # noqa: BLE001
        log(f"课表不可用: {e}")
        return [], "none"


def load_camera_cfg(path):
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    user, pwd = cfg.get("username"), cfg.get("password")
    port = cfg.get("port", 554)
    tpl = cfg.get("path") or "/cam/realmonitor?channel=1&subtype={subtype}"
    by_name = {}
    for c in cfg.get("cameras") or []:
        if c.get("position") == "后" and c.get("authConfigured", True):
            by_name[norm_room(c.get("name"))] = c
    return {"user": user, "pwd": pwd, "port": port, "path": tpl, "back": by_name}


def rtsp_url(cfg, cam):
    if cam.get("rtsp"):
        return cam["rtsp"]
    import urllib.parse
    tpl = cam.get("path") or cfg["path"]
    path = tpl.replace("{subtype}", "0").replace("{channel}", "1")
    u = cam["username"] if "username" in cam else cfg.get("user")
    p = cam["password"] if "password" in cam else cfg.get("pwd")
    auth = f"{urllib.parse.quote(str(u or ''), safe='')}:{urllib.parse.quote(str(p or ''), safe='')}@" if u else ""
    port = cam.get("port") or cfg.get("port") or 554
    return f"rtsp://{auth}{cam['ip']}:{port}{path}"


class RoomCapture:
    """每间教室保持一条 RTSP 连接，空闲 5 分钟释放"""

    def __init__(self, url, max_idle=300):
        self.url = url
        self.max_idle = max_idle
        self.cap = None
        self.last_used = 0
        self.fail = 0

    def _open(self):
        self.release()
        cap = cv2.VideoCapture(self.url, cv2.CAP_FFMPEG)
        if not cap.isOpened():
            cap.release()
            return None
        try:
            # 只留 1 帧缓冲：默认缓冲区会在不读的间隙里积压，之后读到的是旧画面
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:  # noqa: BLE001
            pass
        self.cap = cap
        self.fail = 0
        return cap

    def read_frame(self):
        if self.cap is None:
            if self._open() is None:
                self.fail += 1
                return None
        for _ in range(3):
            ok, frame = self.cap.read()
            if ok and frame is not None:
                self.last_used = time.time()
                self.fail = 0
                return frame
            self.fail += 1
            if self.fail >= 3:
                self.release()
                if self._open() is None:
                    return None
        return None

    def release(self):
        if self.cap is not None:
            try:
                self.cap.release()
            except Exception:  # noqa: BLE001
                pass
            self.cap = None

    def maybe_idle(self):
        if self.cap is not None and time.time() - self.last_used > self.max_idle:
            self.release()


def scan_samples(room_cap, engine, cfg, min_face, zone=None):
    """连续读流 scan_sec 秒，边读边检测（v2）

    为什么要连续读：旧版「读 3 秒 → 停 30 秒再读」会让 RTSP/ffmpeg 缓冲积压，
    实测 42 秒间隔的两张截图 md5 完全相同 —— 看到的是几十秒前的旧画面。
    连续读流既保证帧新鲜，又把采样占空比从约 7% 提到 80% 以上。

    严格档 min_det 收样本；过半时长仍无样本时放宽到 min_det_relaxed。
    只有过了正脸门控的框才提取特征（ArcFace 是这条链路里最贵的一步）。
    返回 (samples, stats)
    """
    t0 = time.time()
    scan_sec = float(cfg.get("scan_sec", 12.0))
    fps = max(1.0, float(cfg.get("scan_fps", 3.0)))
    min_det = float(cfg.get("min_det", 0.80))
    relaxed = float(DEFAULTS.get("min_det_relaxed", 0.68))
    max_embed = int(DEFAULTS.get("max_embed", 32))

    samples, seen, dets, gated = [], 0, 0, 0
    rejected = {}
    zone = zone or {}

    # 起手先丢掉缓冲里的陈旧帧
    for _ in range(5):
        room_cap.read_frame()

    next_detect = 0.0
    while True:
        el = time.time() - t0
        if el >= scan_sec or len(samples) >= max_embed:
            break
        frame = room_cap.read_frame()
        if frame is None:
            time.sleep(0.02)
            continue
        seen += 1
        if el < next_detect:
            continue
        next_detect = el + 1.0 / fps

        thr = min_det if (samples or el < scan_sec * 0.55) else relaxed
        faces = engine.detect(frame)
        if faces is None or len(faces) == 0:
            continue
        dets += len(faces)

        fh, fw = frame.shape[:2]
        cand = []
        for f in faces:
            w, h = float(f[2]), float(f[3])
            det = float(f[-1])
            if w < min_face or det < thr:
                continue
            m = frontal_metrics(f)
            ok, why = frontal_ok(m)
            if not ok:
                k = why.split("=")[0]
                rejected[k] = rejected.get(k, 0) + 1
                continue
            nx = (float(f[0]) + w / 2.0) / max(1, fw)
            ny = (float(f[1]) + h / 2.0) / max(1, fh)
            ok2, why2 = zone_gate(nx, ny, zone)
            if not ok2:
                rejected[why2] = rejected.get(why2, 0) + 1
                continue
            q = w * h * det * (1.0 - min(1.0, m["eye_dy"] / 0.15) * 0.35)
            cand.append((q, f, det, m, nx, ny))
        cand.sort(key=lambda z: z[0], reverse=True)
        for q, f, det, m, nx, ny in cand[:2]:   # 同一帧最多取质量最好的两张
            if len(samples) >= max_embed:
                break
            samples.append({"vec": engine.embedding(frame, f), "face": f, "frame": frame,
                            "det": det, "quality": float(q), "metrics": m,
                            "nx": nx, "ny": ny,
                            "nw": float(f[2]) / max(1, fw), "nh": float(f[3]) / max(1, fh)})
            gated += 1

    stats = {"read": seen, "det": dets, "gated": gated,
             "rejected": rejected, "sec": round(time.time() - t0, 1)}
    return samples, stats


def save_snap(root, room, frame, face, state, match, score, scheduled):
    try:
        d = os.path.join(root, "data", "face-snaps")
        os.makedirs(d, exist_ok=True)
        name = f"{room}_{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}.jpg"
        img = frame.copy()
        x, y, w, h = [int(v) for v in face[:4]]
        color = (60, 180, 60) if state == "match" else (40, 40, 220)
        cv2.rectangle(img, (x, y), (x + w, y + h), color, 2)
        label = f"{match['xgh'] if match else '-'} {score if score is not None else 0:.2f}"
        cv2.putText(img, label, (x, max(18, y - 8)), cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2)
        path = os.path.join(d, name)
        cv2.imwrite(path, img, [cv2.IMWRITE_JPEG_QUALITY, 82])
        return f"face-snaps/{name}"
    except Exception as e:  # noqa: BLE001
        log(f"截图失败: {e}")
        return None


def cleanup_snaps(root, keep=400):
    d = os.path.join(root, "data", "face-snaps")
    try:
        files = [os.path.join(d, f) for f in os.listdir(d) if f.endswith(".jpg")]
        if len(files) <= keep:
            return
        files.sort(key=os.path.getmtime)
        for f in files[:len(files) - keep]:
            os.remove(f)
    except Exception:  # noqa: BLE001
        pass


class Worker:
    def __init__(self, args):
        self.args = args
        self.root = os.path.abspath(args.root)
        self.models = os.path.join(self.root, "data", "models")
        self.face_db = FaceDB(os.path.join(self.root, "data", "face-db.json"))
        self.engine = FaceEngine(self.models, args.threshold or 0.40)
        self.cam = load_camera_cfg(args.cameras)
        self.rooms = self.load_rooms()
        self.caps = {}
        self.last_good = {}   # room -> dict(state/match/scheduled/score/ts/snap)
        self.last_event = {}  # room -> (state, match_xgh, ts)
        self.last_snap = {}   # room -> 最近一次证据截图路径
        self.attempts = {}    # (room, classKey) -> 已尝试次数
        self.last_attempt = {}  # (room, classKey) -> 上次尝试时间
        self.last_rec = {}    # (room, classKey) -> 最近一次未定结果
        self.final = {}       # (room, classKey) -> 已固定的识别结果
        self.room_final = {}  # room -> 最近一次固定结果（用于下课后展示）
        self.pool = {}        # (room, classKey) -> 整节课累积的好样本（跨尝试融合）
        self.last_score = {}  # room -> 已留证的最高融合分
        self.zones = load_podium_zone(self.root)   # room -> 讲台锚点
        self.pending = {}     # (room, classKey) -> 等待一致确认的候选
        self.zone_miss = {}   # room -> 连续因出框而没有样本的次数
        self.io_lock = threading.Lock()
        self.load_previous()
        self.started = now_str()
        os.makedirs(os.path.join(self.root, "data", "face-events"), exist_ok=True)
        log(f"底库 {len(self.face_db.people)} 人 · 引擎 {self.face_db.meta.get('recognizer')} · "
            f"监控教室 {len(self.rooms)} 间 · 单次识别 v2（连续读流 {DEFAULTS['profiles']['far']['scan_sec']:.0f}s"
            f"/次 + 正脸门控 + 讲台区门控 + 多帧融合，抓到一次确定结果即固定） · "
            f"开课后 {DEFAULTS['class_delay_min']} 分钟才开始识别 · "
            f"讲台锚点 {sum(1 for z in self.zones.values() if z.get('nx') is not None)} 间已标定 · "
            f"并发 {args.workers}")

    def load_previous(self):
        """服务重启后保留当天已产生的核验结果，避免页面立刻清空"""
        path = os.path.join(self.root, "data", "face-status.json")
        try:
            with open(path, encoding="utf-8") as f:
                obj = json.load(f)
        except Exception:  # noqa: BLE001
            return
        for room, rec in (obj.get("rooms") or {}).items():
            conclusive = rec.get("state") in ("match", "mismatch", "uncertain",
                                              "no_reference", "identified")
            # 阈值/规则收紧后，旧的"match"可能已经站不住了（比如把台下的学生认成了老师）。
            # 这类结果只保留用于展示，不再当作"已固定"，让它重新识别。
            revive = True
            if rec.get("final") and rec.get("state") in ("match", "identified", "mismatch"):
                room_cfg = None
                for _r in self.rooms:
                    if norm_room(_r["name"]) == norm_room(rec.get("room") or room):
                        room_cfg = _r["cfg"]
                        break
                thr = float((room_cfg or {}).get("threshold") or 0.50)
                try:
                    sc = float(rec.get("score") or 0)
                except Exception:  # noqa: BLE001
                    sc = 0.0
                if sc < thr:
                    log("%s 旧结论 %.3f 低于当前阈值 %.2f，作废重扫"
                        % (rec.get("room") or room, sc, thr))
                    revive = False
            exhausted = (rec.get("attempts") or 0) >= (rec.get("maxAttempts") or 10 ** 9)
            if not (rec.get("final") or conclusive or exhausted):
                continue
            if (rec.get("start") or rec.get("ts") or "")[:10] != today():
                continue
            self.last_good[room] = {
                "classId": rec.get("classId"), "state": rec.get("state"),
                "match": rec.get("match"), "score": rec.get("score"),
                "scheduledScore": rec.get("scheduledScore"), "ts": rec.get("ts"),
                "face": None, "frame": None,
                "course": rec.get("course", ""), "period": rec.get("period", ""),
                "start": rec.get("start", ""), "end": rec.get("end", ""),
                "scheduled": rec.get("scheduled"), "note": rec.get("note", ""),
            }
            if rec.get("snap"):
                self.last_snap[room] = rec["snap"]
            if not revive:
                continue
            # 重启前已经确认过的结果，直接固定，避免重新识别
            ts = rec.get("ts") or ""
            class_id = rec.get("classId")
            if class_id:
                ckey = f"class:{class_id}"
            elif ts:
                ckey = f"hour:{ts[0:4]}{ts[5:7]}{ts[8:10]}-{ts[11:13]}"
            else:
                ckey = None
            if ckey:
                saved = dict(rec)
                saved["final"] = True
                saved.setdefault("attempts", 1)
                saved.setdefault("maxAttempts", self.args.max_attempts)
                self.final[(room, ckey)] = saved
                self.room_final[room] = saved

    def load_rooms(self):
        with open(os.path.join(self.root, "data", "classrooms.json"), encoding="utf-8") as f:
            cls = json.load(f)["rooms"]
        by_norm = {norm_room(c["name"]): c for c in cls}
        ranking_path = os.path.join(self.root, "data", "back-camera-ranking.json")
        try:
            with open(ranking_path, encoding="utf-8") as f:
                ranking = json.load(f)
        except Exception:  # noqa: BLE001
            ranking = []
        selected = {p.strip().lower() for p in (self.args.profiles or "near,mid,far").split(",") if p.strip()}
        rank_to_profile = {"A": "near", "B": "mid", "C": "far"}
        out = []
        for r in ranking:
            profile = rank_to_profile.get((r.get("tier") or "").upper())
            if not profile or profile not in selected or profile not in DEFAULTS["profiles"]:
                continue
            c = by_norm.get(norm_room(r["room"]))
            if not c or not c.get("backIp"):
                continue
            cam = self.cam["back"].get(norm_room(c["name"]))
            if not cam:
                continue
            cfg = dict(DEFAULTS["profiles"][profile])
            if self.args.threshold:
                cfg["threshold"] = self.args.threshold
            if self.args.lower:
                cfg["lower"] = self.args.lower
            if self.args.min_face:
                cfg["min_face"] = self.args.min_face
            if self.args.burst:
                cfg["burst"] = self.args.burst
            if self.args.max_sec:
                cfg["max_sec"] = self.args.max_sec
            api_rooms = {norm_room(x) for x in (
                [c.get("name"), c.get("apiName")] + list(c.get("apiNames") or [])
            ) if x}
            out.append({
                "name": c["name"],
                "apiRoom": c.get("apiName") or "",
                "apiRooms": api_rooms,
                "backIp": c["backIp"],
                "profile": profile,
                "cfg": cfg,
                "cam": cam,
            })
        return out

    def room_for_status(self, name):
        return next((r for r in self.rooms if norm_room(r["name"]) == norm_room(name)), None)

    @staticmethod
    def _row_matches(r, room):
        keys = room.get("apiRooms") or set()
        if not keys and room.get("apiRoom"):
            keys = {norm_room(room["apiRoom"])}
        if not keys:
            return False
        for fld in ("jsmc", "jsbh"):
            if norm_room(r.get(fld)) in keys:
                return True
        return False

    def waiting_class(self, room, rows, now):
        """课程已开始但还没到识别时间（开课后 N 分钟内）"""
        if not room.get("apiRooms") and not room.get("apiRoom"):
            return None
        delay = dt.timedelta(minutes=int(DEFAULTS.get("class_delay_min", 5)))
        for r in rows:
            if not self._row_matches(r, room):
                continue
            s, e = parse_dt(r.get("kssj")), parse_dt(r.get("jssj"))
            if not s or not e:
                continue
            if s <= now < s + delay <= e:
                return r
        return None

    def find_class(self, room, rows, now):
        if not room.get("apiRooms") and not room.get("apiRoom"):
            return None
        candidates = []
        for r in rows:
            if not self._row_matches(r, room):
                continue
            s, e = parse_dt(r.get("kssj")), parse_dt(r.get("jssj"))
            if not s or not e:
                continue
            delay = dt.timedelta(minutes=int(DEFAULTS.get("class_delay_min", 5)))
            margin = dt.timedelta(minutes=int(DEFAULTS.get("class_end_margin_min", 1)))
            if s + delay <= now <= e - margin:
                candidates.append(r)
        if not candidates:
            return None
        return sorted(candidates, key=lambda r: r.get("kssj") or "")[-1]

    def decide(self, samples, room, cls, threshold, lower, cfg=None):
        """samples -> (state, match, scheduled, score, scheduledScore, face, frame, info)

        v2：不再「取面积最大的脸」——远机位教室里学生的框比教师大，旧逻辑会一直抓错人。
        改成：按特征相似度聚成"同一人"的簇 → 选簇（有课表时优先与课表教师最像且至少 2 帧）
        → 簇内取 topk 帧特征平均 → 再判定。实测把 0.43 抬到 0.65。
        """
        cfg = cfg or {}
        scheduled = None
        if cls:
            scheduled = {"xm": (cls.get("xm") or "").strip(), "xgh": (cls.get("jgh") or "").strip()}
        if not samples:
            return "no_face", None, scheduled, None, None, {"clusters": 0}

        sim = float(DEFAULTS.get("cluster_sim", 0.45))
        clusters = cluster_samples(samples, sim)
        has_sched = bool(scheduled and scheduled["xgh"])

        def ckey(c):
            # 先看"谁在一节课里出现得最多"——老师站在讲台，天然比路过的学生帧数多。
            # 之前按"最像课表老师"选簇，等于专门挑最像的学生，是误判的放大器。
            multi = len(c["members"]) >= 2
            if has_sched:
                sc = self.face_db.score_of(scheduled["xgh"], c["centroid"])
                return (multi, len(c["members"]), sc if sc is not None else -1.0)
            return (multi, len(c["members"]), c["quality"])

        best_c = max(clusters, key=ckey)
        members = list(best_c["members"])
        if has_sched:
            members.sort(key=lambda s: (self.face_db.score_of(scheduled["xgh"], s["vec"]) or -1.0),
                         reverse=True)
        else:
            members.sort(key=lambda s: s["quality"], reverse=True)

        topk = int(cfg.get("topk", 5))
        chosen = members[:topk]
        vec = norm_vec(np.mean(np.array([s["vec"] for s in chosen], dtype=np.float32), axis=0))

        match = self.face_db.match(vec)
        sched_score = self.face_db.score_of(scheduled["xgh"], vec) if has_sched else None

        if match is None or match["score"] < lower:
            state = "unidentified"
            match = None  # 低于提示阈值时不展示候选人姓名，避免误导
        elif has_sched:
            if match["score"] < threshold:
                state = "uncertain"
            elif match["xgh"] == scheduled["xgh"]:
                state = "match"
            else:
                state = "mismatch"
        else:
            # 没有课表（如研究生课缺口）时只做 1:N 识别，不核验
            state = "identified" if match["score"] >= threshold else "uncertain"
        if sched_score is None and has_sched:
            state = state if state == "mismatch" else "no_reference"

        def _med(key_):
            vals = [s.get(key_) for s in chosen if s.get(key_) is not None]
            return float(np.median(vals)) if vals else None

        info = {
            "clusters": len(clusters),
            "clusterSize": len(members),
            "used": len(chosen),
            "pos": [_med("nx"), _med("ny")],
            "nw": _med("nw"),
            "nh": _med("nh"),
            "bestSingle": round(float(max(
                (self.face_db.score_of(scheduled["xgh"], s["vec"]) or -1.0) for s in members)), 3)
            if has_sched else None,
            "fused": True,
        }
        return (state, match, scheduled, (match["score"] if match else None),
                sched_score, info)

    def process_room(self, room, cls, now):
        key = room["name"]
        cfg = room["cfg"]
        cap = self.caps.get(key)
        if cap is None:
            cam = room["cam"]
            cap = RoomCapture(rtsp_url(self.cam, cam), self.args.max_idle)
            self.caps[key] = cap
        zone = self.zones.get(key) or {}
        zone_on = bool(zone.get("nx") is not None
                       and int(zone.get("n") or 0) >= int(DEFAULTS.get("zone_min_history", 2)))
        samples, stats = scan_samples(cap, self.engine, cfg, cfg["min_face"], zone)
        stats["zone"] = "learned" if (zone.get("nx") is not None
                                       and int(zone.get("n") or 0) >= int(DEFAULTS.get("zone_min_history", 2))) else "band"
        # 自愈：锚点如果一直把画面全挡住（老师走出了锚点），主动放开，避免整节课瞎等
        if stats.get("gated", 0) == 0 and (stats.get("rejected") or {}).get("outside_zone"):
            n = self.zone_miss.get(key, 0) + 1
            self.zone_miss[key] = n
            if n >= int(DEFAULTS.get("zone_self_heal", 4)) and self.zones.get(key):
                log(f"{key} 讲台锚点连续 {n} 次把画面挡空，自动放开锚点重新学习")
                self.zones.pop(key, None)
                self.zone_miss[key] = 0
                with self.io_lock:
                    save_podium_zone(self.root, self.zones)
        elif stats.get("gated", 0) > 0:
            self.zone_miss[key] = 0

        # —— 整节课证据池：把每次尝试里过门控的样本累积起来，
        #    融合时用"整节课最好的一批"，而不是只看这一个 18 秒窗口。
        #    老师一节课里总会抬几次头，池子才能把这些瞬间都用上。
        sched_xgh = ((cls or {}).get("jgh") or "").strip()
        pkey = (key, self.class_key(room, cls, now))
        for k in [k for k in list(self.pool) if k[0] == key and k != pkey]:
            self.pool.pop(k, None)          # 换课了，旧池子作废
        pool = self.pool.setdefault(pkey, [])
        for s in samples:
            sc = self.face_db.score_of(sched_xgh, s["vec"]) if sched_xgh else None
            if sc is None:
                m = self.face_db.match(s["vec"])
                sc = m["score"] if m else -1.0
            pool.append({"vec": s["vec"], "quality": s["quality"], "det": s["det"], "score": sc,
                         "nx": s.get("nx"), "ny": s.get("ny"),
                         "nw": s.get("nw"), "nh": s.get("nh")})
        pool.sort(key=lambda z: (z["score"], z["quality"]), reverse=True)
        del pool[int(DEFAULTS.get("pool_max", 24)):]

        # 证据帧用本轮质量最好的那张，截图标注与当轮一致，不拿旧分打新图
        cur_best = max(samples, key=lambda s: s["quality"]) if samples else None
        face = cur_best["face"] if cur_best else None
        frame = cur_best["frame"] if cur_best else None

        # 讲台区已标定时，取脸范围已经被约束住了，可以适度降阈值找回真老师；
        # 还没标定时保持严格阈值，宁可"待确认"也不能把学生认成老师。
        eff_thr = float(cfg["threshold"]) - (0.04 if zone_on else 0.0)
        (state, match, scheduled, score, sched_score, evidence) = self.decide(
            pool, room, cls, eff_thr, cfg["lower"], cfg)
        evidence["threshold"] = round(eff_thr, 3)
        evidence["pool"] = len(pool)
        evidence["attemptSamples"] = len(samples)
        ts = now_str()
        cls_id = (cls or {}).get("id")
        course = (cls or {}).get("kcmc") or ""
        period = (cls or {}).get("jc") or ""
        start = ((cls or {}).get("kssj") or "")[:19]
        end = ((cls or {}).get("jssj") or "")[:19]

        last = self.last_good.get(key)
        stale = False
        if state in ("no_face", "unidentified") and last and last.get("classId") == cls_id:
            age = (dt.datetime.now() - parse_dt(last["ts"])).total_seconds() if parse_dt(last["ts"]) else 9999
            if 0 <= age <= self.args.stale_keep:
                state, match, score, sched_score = last["state"], last["match"], last["score"], last["scheduledScore"]
                face, frame = last["face"], last.get("frame")
                ts = last["ts"]
                stale = True

        snap = None
        if frame is not None and face is not None:
            prev = self.last_event.get(key)
            changed = not prev or prev[0] != state or prev[1] != (match or {}).get("xgh")
            old = self.last_event.get(key + ":snap")
            due = not old or (dt.datetime.now() - dt.datetime.strptime(old, "%Y-%m-%d %H:%M:%S")).total_seconds() > 300
            # 融合分创新高也留证据：跨尝试累积后最好的那一次要能看到
            improved = score is not None and score > float(self.last_score.get(key) or 0) + 1e-6
            if changed or due or improved:
                with self.io_lock:
                    snap = save_snap(self.root, key, frame, face, state, match, score, scheduled)
                    if snap:
                        self.last_event[key + ":snap"] = ts
                        if score is not None:
                            self.last_score[key] = float(score)
                        cleanup_snaps(self.root)

        # 本轮没有新截图时沿用最近一次，保证状态里始终有证据可查
        if snap:
            self.last_snap[key] = snap
        else:
            snap = self.last_snap.get(key)
        # 记录本轮状态：旧版只写了 key+":snap"、从不写 key，导致 changed 永远为真，
        # 每轮都落一张截图，400 张上限很快把真正有价值的证据挤掉
        if face is not None and frame is not None:
            self.last_event[key] = (state, (match or {}).get("xgh"))

        note = {
            "match": "课表教师本人，人脸核验通过",
            "mismatch": "讲台上是另一位教师，与课表不符",
            "uncertain": "相似度不足，暂不下结论",
            "unidentified": "人脸不在教师底库中",
            "no_reference": "底库中没有该课表教师的照片",
            "no_face": "本节未检出可识别的人脸",
        }.get(state, "")
        if state == "unidentified":
            # 旧版一律写「不在底库」，但绝大多数是背影/侧脸/太小，会误导
            if stats.get("gated", 0) == 0:
                note = "未检出可用正脸（背影/侧脸/过小），本节继续等待"
            else:
                note = "检出人脸但相似度低于提示阈值，不在教师底库或影像质量不足"
        if state == "no_face" and stats.get("rejected"):
            note = "人脸门控未通过（非正脸），本节继续等待"
        if room["profile"] == "far" and note:
            note += "（远机位，置信度仅供参考）"

        rec = {
            "room": key,
            "apiRoom": room["apiRoom"],
            "ts": ts,
            "checkedAt": now_str(),
            "state": state,
            "stale": stale,
            "classId": cls_id,
            "course": course,
            "period": period,
            "start": start,
            "end": end,
            "scheduled": scheduled,
            "match": match,
            "score": score,
            "scheduledScore": sched_score,
            "faceBox": [round(float(x), 1) for x in face[:4]] if face is not None else None,
            "detScore": round(float(face[-1]), 3) if face is not None else None,
            "snap": snap,
            "samples": len(samples),
            "frames": stats.get("read", 0),
            "scan": {k: stats.get(k) for k in ("read", "det", "gated", "sec")},
            "rejected": stats.get("rejected") or {},
            "evidence": evidence,
            "note": note,
        }
        if state in ("match", "mismatch", "uncertain", "no_reference") and not stale:
            self.last_good[key] = {
                "classId": cls_id, "state": state, "match": match, "score": score,
                "scheduledScore": sched_score, "ts": ts, "face": face, "frame": frame,
                "course": course, "period": period, "start": start, "end": end,
                "scheduled": scheduled, "note": rec["note"],
            }
        return rec

    def confirm_consistent(self, pkey, rec, has_zone=False):
        """同一身份要在多次独立扫描里都命中、且位置基本没变，才算确定

        目的：把"某个学生偶然被认成老师"这种一次性命中挡在门外。
        还没学到讲台锚点时（不知道讲台在哪），要求多一次确认。
        """
        need = int(DEFAULTS.get("confirm_attempts", 2)) + (0 if has_zone else 1)
        shift = float(DEFAULTS.get("confirm_shift", 0.08))
        pos = ((rec.get("evidence") or {}).get("pos") or [None, None])
        xgh = (rec.get("match") or {}).get("xgh")
        if not xgh or pos[0] is None:
            return False, "缺少位置信息"
        prev = self.pending.get(pkey)
        if (prev and prev.get("xgh") == xgh
                and abs(prev["nx"] - pos[0]) <= shift and abs(prev["ny"] - pos[1]) <= shift):
            prev["hits"] = int(prev.get("hits") or 1) + 1
            prev["nx"], prev["ny"] = pos[0], pos[1]
            prev["ts"] = now_str()
            if prev["hits"] >= need:
                self.pending.pop(pkey, None)
                return True, "连续 %d 次一致" % need
            return False, "第 %d/%d 次一致" % (prev["hits"], need)
        self.pending[pkey] = {"xgh": xgh, "nx": pos[0], "ny": pos[1],
                              "hits": 1, "ts": now_str()}
        return False, "首次命中 1/%d" % need

    def learn_zone(self, room_name, rec):
        """用高置信命中把讲台位置学出来，之后只在这个区域取脸"""
        score = rec.get("score")
        try:
            score = float(score)
        except Exception:  # noqa: BLE001
            return
        if score < float(DEFAULTS.get("zone_learn_score", 0.55)):
            return
        ev = rec.get("evidence") or {}
        pos = ev.get("pos") or [None, None]
        if pos[0] is None:
            return
        z = self.zones.get(room_name) or {}
        hist = list(z.get("history") or [])
        hist.append([round(pos[0], 4), round(pos[1], 4),
                     round(float(ev.get("nw") or 0.03), 4), round(float(ev.get("nh") or 0.04), 4)])
        hist = hist[-6:]
        mx = float(np.median([h[0] for h in hist]))
        my = float(np.median([h[1] for h in hist]))
        mw = float(np.median([h[2] for h in hist]))
        mh = float(np.median([h[3] for h in hist]))
        rx = min(0.40, max(0.30, mw * 10.0))
        ry = min(0.28, max(0.18, mh * 4.0))
        self.zones[room_name] = {"nx": round(mx, 4), "ny": round(my, 4),
                                 "rx": round(rx, 4), "ry": round(ry, 4),
                                 "n": len(hist), "history": hist,
                                 "updated": now_str()}
        with self.io_lock:
            save_podium_zone(self.root, self.zones)
        log(f"{room_name} 讲台锚点更新 → nx={mx:.3f} ny={my:.3f} rx={rx:.3f} ry={ry:.3f} (样本{len(hist)})")

    def write_event(self, rec):
        path = os.path.join(self.root, "data", "face-events", f"{today()}.jsonl")
        try:
            with self.io_lock:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception as e:  # noqa: BLE001
            log(f"事件写入失败: {e}")

    def retained(self, room, reason):
        """无当前课时，沿用当天最近一次已固定的结果"""
        key = room["name"]
        rf = self.room_final.get(key)
        if rf and (rf.get("start") or rf.get("ts") or "")[:10] == today():
            rec = dict(rf)
            rec["checkedAt"] = now_str()
            rec["stale"] = True
            rec["note"] = reason
            return rec
        last = self.last_good.get(key)
        if not last or (last.get("start") or last.get("ts") or "")[:10] != today():
            return None
        return {
            "room": key, "apiRoom": room["apiRoom"],
            "ts": last.get("ts"), "checkedAt": now_str(),
            "state": last.get("state"), "stale": True,
            "classId": last.get("classId"),
            "course": last.get("course", ""), "period": last.get("period", ""),
            "start": last.get("start", ""), "end": last.get("end", ""),
            "scheduled": last.get("scheduled"), "match": last.get("match"),
            "score": last.get("score"), "scheduledScore": last.get("scheduledScore"),
            "faceBox": None, "detScore": None,
            "snap": self.last_snap.get(key),
            "samples": 0, "frames": 0,
            "note": reason,
        }

    @staticmethod
    def class_key(room, cls, now):
        if cls and cls.get("id"):
            return f"class:{cls['id']}"
        return f"hour:{now.strftime('%Y%m%d-%H')}"

    def cycle(self):
        rows, src = load_schedule(self.root, today())
        now = dt.datetime.now()
        now_ts = time.time()
        if not rows:
            log(f"课表为空（{src}），本轮跳过")
            return {}
        only = set(norm_room(x) for x in (self.args.rooms or "").split(",") if x.strip())
        try:
            sh, eh = [int(x) for x in (self.args.sample_hours or "7-21").split("-")]
        except Exception:  # noqa: BLE001
            sh, eh = 7, 21
        in_hours = sh <= now.hour < eh
        status = {}
        tasks = []
        for room in self.rooms:
            if only and norm_room(room["name"]) not in only:
                continue
            cls = self.find_class(room, rows, now)
            no_schedule = not room["apiRoom"]
            ckey = self.class_key(room, cls, now)
            key = (room["name"], ckey)

            # 本节/本小时已经识别出确定结果：不再采样
            if key in self.final:
                rec = dict(self.final[key])
                rec["checkedAt"] = now_str()
                rec["stale"] = False
                status[room["name"]] = rec
                continue

            if cls is not None:
                # 有课表的课不设次数上限：整节课内持续扫，抓到一次确定结果即固定
                # v2：间隔用 scan_gap（很短），靠 scan_sec 连续读流把占空比拉满
                max_attempts = None
                retry = max(0, int(room["cfg"].get("scan_gap", 4)))
                do_sample = True
            elif self.args.always:
                max_attempts = self.args.unscheduled_attempts
                retry = self.args.unscheduled_retry
                do_sample = True
            elif no_schedule and not self.args.no_unscheduled and in_hours:
                max_attempts = self.args.unscheduled_attempts
                retry = self.args.unscheduled_retry
                do_sample = True
            else:
                do_sample = False

            if not do_sample:
                wc = self.waiting_class(room, rows, now) if not no_schedule else None
                if wc is not None:
                    status[room["name"]] = {
                        "room": room["name"], "apiRoom": room["apiRoom"],
                        "ts": now_str(), "state": "pending", "final": False, "stale": False,
                        "course": wc.get("kcmc") or "", "period": wc.get("jc") or "",
                        "start": (wc.get("kssj") or "")[:19], "end": (wc.get("jssj") or "")[:19],
                        "scheduled": {"xm": (wc.get("xm") or "").strip(),
                                      "xgh": (wc.get("jgh") or "").strip()},
                        "note": "待识别",
                    }
                    continue
                if no_schedule:
                    rec = self.retained(room, "无课表数据，显示最近一次识别结果")
                    status[room["name"]] = rec or {
                        "room": room["name"], "apiRoom": room["apiRoom"],
                        "ts": now_str(), "state": "no_schedule",
                        "note": "无课表数据，等待识别" if in_hours else f"无课表数据，非识别时段（{sh}-{eh} 点）",
                    }
                else:
                    rec = self.retained(room, "课程已结束，显示最近一次核验结果")
                    status[room["name"]] = rec or {
                        "room": room["name"], "apiRoom": room["apiRoom"],
                        "ts": now_str(), "state": "no_class", "note": "本节无课，未采样",
                    }
                continue

            attempts = self.attempts.get(key, 0)
            last_t = self.last_attempt.get(key, 0)
            if max_attempts is not None and attempts >= max_attempts:
                rec = self.last_rec.get(key)
                status[room["name"]] = rec or {
                    "room": room["name"], "apiRoom": room["apiRoom"],
                    "ts": now_str(), "state": "pending", "note": "识别次数已用完，未获得确定结果",
                }
                continue
            if attempts > 0 and (now_ts - last_t) < retry:
                rec = self.last_rec.get(key)
                wait_note = (f"等待第 {attempts + 1} 次识别" if max_attempts is None
                             else f"等待第 {attempts + 1}/{max_attempts} 次识别")
                if rec:
                    rec = dict(rec)
                    rec["checkedAt"] = now_str()
                    rec["stale"] = False
                    rec["note"] = wait_note
                else:
                    rec = {"room": room["name"], "apiRoom": room["apiRoom"],
                           "ts": now_str(), "state": "pending", "note": wait_note}
                status[room["name"]] = rec
                continue

            tasks.append((room, cls, ckey, max_attempts))

        if tasks:
            max_workers = max(1, min(self.args.workers, len(tasks)))
            with ThreadPoolExecutor(max_workers=max_workers) as ex:
                fut_map = {ex.submit(self.process_room, room, cls, now): (room, cls, ckey, max_attempts)
                           for room, cls, ckey, max_attempts in tasks}
                for fut in as_completed(fut_map):
                    room, cls, ckey, max_attempts = fut_map[fut]
                    key = (room["name"], ckey)
                    try:
                        rec = fut.result()
                    except Exception as e:  # noqa: BLE001
                        log(f"{room['name']} 处理失败: {type(e).__name__}: {e}")
                        rec = {"room": room["name"], "apiRoom": room["apiRoom"],
                               "ts": now_str(), "state": "error", "note": f"{type(e).__name__}: {e}"}
                    if cls is None and rec.get("state") == "no_face":
                        rec["state"] = "no_schedule"
                        rec["note"] = "无课表数据，未检出人脸"

                    attempts = self.attempts.get(key, 0) + 1
                    self.attempts[key] = attempts
                    self.last_attempt[key] = time.time()
                    rec["attempts"] = attempts
                    rec["maxAttempts"] = max_attempts
                    conclusive = rec.get("state") in ("match", "mismatch", "identified", "no_reference")

                    # 二次一致性确认：一次性命中不落地，避免把台下的学生认成老师
                    if rec.get("state") in ("match", "mismatch", "identified"):
                        _z = self.zones.get(room["name"]) or {}
                        ok, why = self.confirm_consistent(key, rec, bool(_z.get("nx") is not None))
                        rec["confirm"] = why
                        if ok:
                            self.learn_zone(room["name"], rec)
                        else:
                            cand = rec.get("match") or {}
                            rec["pendingState"] = rec.get("state")
                            rec["pendingMatch"] = {"xgh": cand.get("xgh"), "xm": cand.get("xm"),
                                                   "score": rec.get("score")}
                            rec["state"] = "uncertain"
                            rec["note"] = ("识别到候选（%s %.3f），%s，继续等待"
                                           % (cand.get("xm") or "—", float(rec.get("score") or 0), why))
                            conclusive = False

                    final = conclusive or (max_attempts is not None and attempts >= max_attempts)
                    rec["final"] = final
                    base_note = rec.get("note") or ""
                    if final:
                        rec["note"] = base_note + ("（单次识别完成，结果已固定）" if conclusive
                                                  else f"（已尝试 {attempts} 次，未获得确定结果）")
                        self.final[key] = rec
                        self.room_final[room["name"]] = rec
                        if rec.get("state") in ("match", "mismatch", "identified"):
                            self.write_event(rec)
                    else:
                        suffix = (f"（第 {attempts} 次，稍后重试）" if max_attempts is None
                                  else f"（第 {attempts}/{max_attempts} 次，稍后重试）")
                        rec["note"] = base_note + suffix
                        self.last_rec[key] = rec
                    status[room["name"]] = rec
                    sc = rec.get("scan") or {}
                    ev = rec.get("evidence") or {}
                    log(f"{room['name']} 第 {attempts} 次 {rec.get('state')} "
                        f"final={final} match={((rec.get('match') or {}).get('xm'))} {rec.get('score')} "
                        f"sched={((rec.get('scheduled') or {}).get('xm'))} {rec.get('scheduledScore')} "
                        f"| 读{sc.get('read')}帧 检{sc.get('det')} 过门{sc.get('gated')} "
                        f"池{ev.get('pool')} 簇{ev.get('clusters')}/{ev.get('clusterSize')} "
                        f"用{ev.get('used')} 单帧最好{ev.get('bestSingle')} "
                        f"区{sc.get('zone')} 排除{sc.get('rejected')} 确认={rec.get('confirm')}")
                    if final or cls is None:
                        cap = self.caps.get(room["name"])
                        if cap:
                            cap.release()

        for cap in self.caps.values():
            cap.maybe_idle()

        thresholds = sorted({r["cfg"]["threshold"] for r in self.rooms})
        out = {
            "updatedAt": now_str(),
            "worker": {
                "pid": os.getpid(), "startedAt": self.started, "interval": self.args.interval,
                "mode": "one-shot",
                "threshold": self.args.threshold or 0.40,
                "thresholdValues": thresholds,
                "lower": self.args.lower,
                "dbPeople": len(self.face_db.people),
                "engine": self.face_db.meta.get("recognizer"),
                "dbGeneratedAt": self.face_db.meta.get("generatedAt"),
                "rooms": len(self.rooms),
                "workers": self.args.workers,
                "retryInterval": self.args.retry_interval,
                "unscheduledRetry": self.args.unscheduled_retry,
                "unscheduledAttempts": self.args.unscheduled_attempts,
                "scheduleSource": src,
                "sampling": "scan-fuse+podium",
                "guards": {"classDelayMin": DEFAULTS["class_delay_min"],
                           "bottomReject": DEFAULTS["bottom_reject"],
                           "confirmAttempts": DEFAULTS["confirm_attempts"],
                           "zoneRooms": sum(1 for z in self.zones.values() if z.get("nx") is not None)},
                "scan": {p: {k: cfg[k] for k in ("scan_sec", "scan_fps", "min_det", "topk", "scan_gap")}
                         for p, cfg in DEFAULTS["profiles"].items()},
            },
            "rooms": status,
        }
        atomic_json(os.path.join(self.root, "data", "face-status.json"), out)
        return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="/opt/reid-web")
    ap.add_argument("--cameras", default=os.path.join("/opt", "cameras.json"))
    ap.add_argument("--interval", type=int, default=20)
    ap.add_argument("--profiles", default="near,mid,far",
                    help="按机位远近的采样档位：near,mid,far（内部参数，不展示）")
    ap.add_argument("--threshold", type=float, default=None, help="覆盖所有机位档位的核验阈值")
    ap.add_argument("--lower", type=float, default=None, help="覆盖所有机位档位的提示阈值")
    ap.add_argument("--min-face", type=int, default=0, help="覆盖所有机位档位的最小人脸宽度")
    ap.add_argument("--burst", type=int, default=0, help="覆盖所有机位档位的采样帧数")
    ap.add_argument("--max-sec", type=float, default=0, help="覆盖所有机位档位的单轮抓帧时长")
    ap.add_argument("--workers", type=int, default=DEFAULTS["workers"])
    ap.add_argument("--retry-interval", type=int, default=DEFAULTS["retry_interval"],
                    help="有课表的课，两次等待正脸的间隔（秒）")
    ap.add_argument("--max-attempts", type=int, default=DEFAULTS["max_attempts"],
                    help="无课表教室/调试用的次数上限；有课表的课不设上限")
    ap.add_argument("--unscheduled-retry", type=int, default=DEFAULTS["unscheduled_retry"],
                    help="无课表教室的识别间隔（秒）")
    ap.add_argument("--unscheduled-attempts", type=int, default=DEFAULTS["unscheduled_attempts"],
                    help="无课表教室每小时最多识别几次")
    ap.add_argument("--no-unscheduled", action="store_true", help="不采样无课表教室")
    ap.add_argument("--sample-hours", default="7-21", help="无课表教室的采样时段，如 7-21")
    ap.add_argument("--max-idle", type=int, default=300)
    ap.add_argument("--stale-keep", type=int, default=DEFAULTS["stale_keep"])
    ap.add_argument("--rooms", default="", help="只处理这些教室（逗号分隔）")
    ap.add_argument("--always", action="store_true", help="无课时也采样（调试）")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--duration", type=int, default=0, help="运行多少秒后退出（调试）")
    args = ap.parse_args()

    os.environ.setdefault(
        "OPENCV_FFMPEG_CAPTURE_OPTIONS",
        "rtsp_transport;tcp|stimeout;5000000|max_delay;500000")
    if not os.path.exists(args.cameras):
        alt = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "cameras.json")
        args.cameras = os.path.abspath(alt)

    def stop(_sig, _frm):
        global STOP
        STOP = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    w = Worker(args)
    if args.once:
        w.cycle()
        return
    t0 = time.time()
    while not STOP:
        try:
            w.cycle()
        except Exception as e:  # noqa: BLE001
            log(f"循环异常: {type(e).__name__}: {e}")
        if args.duration and time.time() - t0 >= args.duration:
            break
        for _ in range(args.interval):
            if STOP:
                break
            time.sleep(1)
    for cap in w.caps.values():
        cap.release()
    log("worker 已退出")


if __name__ == "__main__":
    main()
