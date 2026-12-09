#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""听课状态采集 worker —— 在 master 上跑，用 /opt/face/python（3.11 + OpenCV 4.10）

它做什么：
  1. 按课表找出「本节有课、且教室装了前摄像头」的课
  2. 抓一组连续帧（比计数 worker 抓得更密 —— 状态要靠时序形态判定）
  3. 每帧跑头部检测（复用 count_lib 的 Counter，模型与计数链路完全一致）
     + 人脸检测（YuNet），提取可观测特征
  4. 交给 tools/states.py 做时序聚合，得到课堂级的听课状态结论
  5. 写 data/attendance/states-YYYY-MM-DD.jsonl，同时存一张带标注的示意图

为什么单独一个 worker 而不并进 count_worker：
  · 两条链路的采样密度不同：计数抓 3 张取中位数就够，状态需要连续帧看形态
  · 两条链路的失败模式不同：计数失败 = 人数不可信，状态失败 = 状态不可信
  · 状态识别还在调参期，独立跑互不影响
  但**检测模型、摄像头、课表来源完全共用**，数据口径一致、可对照。

关键口径说明：
  · 「记笔记」与「趴桌」在单帧上不可分，靠时序形态区分（见 states.py）
  · 抬头 ≠ 专注（可能是伪专注），界面会分开呈现
  · 输出只是行为观察结果，不作为考核依据

用法（服务器）：
  /opt/face/python/bin/python3 tools/state_worker.py \
      --root /opt/reid-web --cameras /opt/cameras.json --interval 90

调试：
  --once              只跑一轮
  --rooms 崇德楼114   只处理这几间
  --frames 24         每节课抓多少帧（默认 24，间隔约 2 秒覆盖 48 秒）
  --dry-run           只打印不写盘
"""
import argparse
import datetime as dt
import json
import os
import re
import signal
import sys
import time
import urllib.request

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

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import att_db
import states          # noqa: E402
import state_features  # noqa: E402

STOP = False

DEFAULTS = {
    # 采样帧数与间隔。状态判定看的是「低头率的时序形态」，
    # 采样太稀会漏掉尖峰，太密会拖慢 IO。默认 24 帧 × 2 秒 ≈ 48 秒。
    "frames": 24,
    "shot_gap": 2.0,
    "warmup": 3,
    # 头部检测模型（与 count_worker 共用同一个，保证两个口径一致）
    "model": "data/models/head_yolov8s_960.onnx",
    "input_size": 960,
    "conf": 0.35,
    "nms": 0.5,
    "tiles": (1, 1),
    # 采样时段（小时）
    "sample_hours": "7-21",
    # 距离开课多久开始采样（等学生坐定）
    "class_delay_min": 8,
    # 采样频率上限：同一节课最多采几轮
    "max_rounds": 2,
    "round_gap_min": 6,
}


# ---------------------------------------------------------------- 工具

def now_str():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today():
    return dt.date.today().isoformat()


def log(msg):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def norm_room(s):
    return canon_room(s)


def parse_dt(s):
    try:
        return dt.datetime.strptime((s or "")[:19], "%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        return None


def ensure_dir(path):
    if path and not os.path.isdir(path):
        os.makedirs(path, exist_ok=True)


def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def append_jsonl(path, obj):
    """原子追加：整文件重写 + os.replace，避免半行 JSON。"""
    ensure_dir(os.path.dirname(path))
    lines = []
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            for raw in f:
                raw = raw.rstrip("\n")
                if not raw.strip():
                    continue
                try:
                    json.loads(raw)
                    lines.append(raw)
                except Exception:  # noqa: BLE001
                    continue
    lines.append(json.dumps(obj, ensure_ascii=False))
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)


def load_schedule(root, date):
    path = os.path.join(root, "data", "cache", "schedule-%s.json" % date)
    obj = load_json(path)
    if obj and obj.get("rows"):
        return obj["rows"], "cache"
    try:
        base = os.environ.get("REID_WEB", "http://127.0.0.1:8090")
        with urllib.request.urlopen("%s/api/schedule?date=%s" % (base, date), timeout=40) as r:
            d = json.loads(r.read().decode("utf-8"))
        return d.get("rows") or [], "api"
    except Exception as e:  # noqa: BLE001
        log("课表不可用: %s" % e)
        return [], "none"


def load_camera_cfg(root):
    """读摄像头配置，只取「前」摄像头（面向学生席的那一路）。"""
    for p in (os.path.join(root, "data", "cameras.json"), "/opt/cameras.json"):
        cfg = load_json(p)
        if cfg:
            break
    else:
        return {"cameras": {}, "user": "", "pwd": "", "port": 554,
                "path": "/cam/realmonitor?channel=1&subtype={subtype}"}
    front = {}
    for c in cfg.get("cameras") or []:
        if c.get("position") == "前" and c.get("authConfigured", True):
            front[norm_room(c.get("name"))] = c
    return {
        "cameras": front,
        "user": cfg.get("username") or "",
        "pwd": cfg.get("password") or "",
        "port": cfg.get("port", 554),
        "path": cfg.get("path") or "/cam/realmonitor?channel=1&subtype={subtype}",
    }


def rtsp_url(cfg, cam):
    if cam.get("rtsp"):
        return cam["rtsp"]
    import urllib.parse
    path = (cam.get("path") or cfg["path"]).replace("{subtype}", "0").replace("{channel}", "1")
    u = cam["username"] if "username" in cam else cfg["user"]
    p = cam["password"] if "password" in cam else cfg["pwd"]
    port = cam.get("port") or cfg["port"]
    auth = "%s:%s@" % (urllib.parse.quote(str(u or ""), safe=""),
                      urllib.parse.quote(str(p or ""), safe="")) if u else ""
    return "rtsp://%s%s:%s%s" % (auth, cam["ip"], port, path)


# ---------------------------------------------------------------- 抓帧

def capture_rtsp(url, shots, gap, warmup=3, tag=""):
    """直连 RTSP 抓若干帧，返回 (frames, err)。

    刻意连续抓而不是隔几秒抓一次：RTSP 缓冲会积压，
    间隔太长容易拿到旧画面，时序形态也就跟着失真。
    """
    cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
    if not cap.isOpened():
        cap.release()
        return [], "rtsp_open_failed"
    try:
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    except Exception:  # noqa: BLE001
        pass
    frames = []
    for _ in range(max(0, warmup)):
        ok, _f = cap.read()
        if not ok:
            break
    t0 = time.time()
    for i in range(int(shots)):
        if STOP:
            break
        ok, fr = cap.read()
        if ok and fr is not None:
            frames.append(fr)
        if gap:
            time.sleep(gap)
    cap.release()
    ms = (time.time() - t0) * 1000.0
    if not frames:
        return [], "no_frames"
    log("%s 抓帧 %d/%d（%.0fms）" % (tag, len(frames), shots, ms))
    return frames, ""


def capture_hub(hub_base, room_id, shots, gap, warm_gap=2.5, tag=""):
    """经取流中枢抓帧。"""
    if not hub_base:
        return [], "hub_not_configured"
    import urllib.parse
    url = "%s/snap/%s.jpg?quality=high" % (hub_base, urllib.parse.quote(room_id))
    frames = []
    for i in range(int(shots)):
        try:
            with urllib.request.urlopen(url, timeout=20) as r:
                buf = r.read()
            arr = np.frombuffer(buf, dtype=np.uint8)
            img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if img is not None:
                frames.append(img)
        except Exception:  # noqa: BLE001
            pass
        if i == 0:
            time.sleep(warm_gap)
        elif gap:
            time.sleep(gap)
    if not frames:
        return [], "no_frames"
    log("%s 中枢抓帧 %d/%d" % (tag, len(frames), shots))
    return frames, ""


# ---------------------------------------------------------------- 主流程

class StateWorker:
    def __init__(self, args):
        self.args = args
        self.root = os.path.abspath(args.root)
        self.cfg = dict(DEFAULTS)
        if args.frames:
            self.cfg["frames"] = args.frames
        self.out_dir = os.path.join(self.root, "data", "attendance")
        self.snap_dir = os.path.join(self.root, "data", "attendance", "state-snaps")
        ensure_dir(self.out_dir)
        ensure_dir(self.snap_dir)
        self.cam_cfg = load_camera_cfg(self.root)
        self.counter = None
        self.rounds = {}
        self.done = set()
        self._init_counter()

    def _init_counter(self):
        """复用 count_lib 的头部检测器，和计数链路用同一个模型。"""
        try:
            from count_lib import Counter
            model = self.cfg["model"]
            if not os.path.isabs(model):
                model = os.path.join(self.root, model)
            if not os.path.isfile(model):
                log("头部模型不存在: %s" % model)
                return
            self.counter = Counter(model, person_cls=0,
                                   input_size=self.cfg["input_size"],
                                   conf=self.cfg["conf"], nms=self.cfg["nms"],
                                   tiles=tuple(self.cfg["tiles"]))
            log("头部检测模型: %s" % os.path.basename(model))
        except Exception as e:  # noqa: BLE001
            log("检测器初始化失败: %s" % e)
            self.counter = None

    def find_class(self, room_name, rows, now):
        nr = norm_room(room_name)
        for r in rows:
            if norm_room(r.get("jsmc")) != nr and norm_room(r.get("jsbh")) != nr:
                continue
            s, e = parse_dt(r.get("kssj")), parse_dt(r.get("jssj"))
            if s and e and s <= now <= e:
                return r
        return None

    def class_key(self, cls):
        if cls:
            return cls.get("id") or ("%s_%s" % (cls.get("kcmc"), cls.get("kssj")))
        return "none"

    def analyze(self, frames, expected=None):
        """核心：帧序列 -> 课堂级状态结论。"""
        per_frame = []
        detail_frames = []
        for fr in frames:
            try:
                res = self.counter.count(fr)
            except Exception as e:  # noqa: BLE001
                log("检测失败: %s" % e)
                break
            boxes = res.get("boxes") or []
            feats = state_features.extract_features(fr, boxes, expected)
            f = states.classify_frame(feats, (fr.shape[1], fr.shape[0]), expected)
            per_frame.append(f)
            detail_frames.append((fr, feats, f))

        if not per_frame:
            return None, None
        fps = 1.0 / float(self.cfg["shot_gap"] or 2.0)
        summary = states.summarize_series(per_frame, expected=expected, fps=fps)
        score = states.engagement_score(summary)
        summary["engagement"] = score
        return summary, detail_frames

    def save_annotated(self, room, key, detail_frames, summary):
        """存一张带状态标注的示意图。"""
        if not detail_frames:
            return None
        # 选「低头率最高」的那一帧做示意：状态最有看头
        best = max(detail_frames, key=lambda t: t[2]["ratios"].get("headDownRate", 0))
        fr, feats, f = best
        img = state_features.annotate_states(fr, feats, f)
        mix = summary.get("stateMix") or {}
        top = sorted(mix.items(), key=lambda kv: -kv[1])[:3]
        lines = ["%s" % key[:40]]
        for k, v in top:
            if v > 0.02:
                lines.append("%s %.0f%%" % (states.STATE_SPECS[k]["label"], v * 100))
        cv2.rectangle(img, (0, 0), (360, 24 * len(lines) + 8), (0, 0, 0), -1)
        for i, t in enumerate(lines):
            cv2.putText(img, t, (10, 20 + i * 24), cv2.FONT_HERSHEY_SIMPLEX, 0.55,
                        (255, 255, 255), 1, cv2.LINE_AA)
        name = "%s_%s.jpg" % (room, re.sub(r"[^0-9A-Za-z]", "", key)[:36])
        path = os.path.join(self.snap_dir, name)
        try:
            cv2.imwrite(path, img, [cv2.IMWRITE_JPEG_QUALITY, 85])
            return "attendance/state-snaps/%s" % name
        except Exception:  # noqa: BLE001
            return None

    def cycle(self):
        date = self.args.date or today()
        rows, src = load_schedule(self.root, date)
        if not rows:
            log("课表为空（%s）" % src)
            return
        if self.counter is None:
            return

        only = set(norm_room(x) for x in (self.args.rooms or "").split(",") if x.strip())
        now = dt.datetime.now()
        try:
            sh, eh = [int(x) for x in (self.cfg["sample_hours"] or "7-21").split("-")]
        except Exception:  # noqa: BLE001
            sh, eh = 7, 21
        if not (sh <= now.hour < eh):
            return

        by_room = {}
        for r in rows:
            seen_k = set()
            for fld in ("jsmc", "jsbh"):
                nk = norm_room(r.get(fld))
                if nk and nk not in seen_k:
                    seen_k.add(nk)
                    by_room.setdefault(nk, []).append(r)

        hub = os.environ.get("CAM_HUB", "")
        for rname, cam in self.cam_cfg["cameras"].items():
            if only and norm_room(rname) not in only:
                continue
            cls = None
            for r in by_room.get(norm_room(rname), []):
                s, e = parse_dt(r.get("kssj")), parse_dt(r.get("jssj"))
                if s and e and s <= now <= e:
                    cls = r
                    break
            if cls is None:
                continue

            st = parse_dt(cls.get("kssj"))
            if st and (now - st).total_seconds() < self.cfg["class_delay_min"] * 60:
                continue

            key = self.class_key(cls)
            if key in self.done:
                continue
            n = self.rounds.get(key, 0)
            if n >= self.cfg["max_rounds"]:
                continue
            self.rounds[key] = n + 1

            # 抓帧：优先走中枢（省服务器带宽），失败再直连 RTSP
            frames, err = capture_hub(hub, rname, self.cfg["frames"],
                                      self.cfg["shot_gap"], tag=rname)
            if not frames:
                url = rtsp_url(self.cam_cfg, cam)
                frames, err = capture_rtsp(url, self.cfg["frames"],
                                           self.cfg["shot_gap"],
                                           self.cfg["warmup"], tag=rname)
            if not frames:
                log("[%s] 抓帧失败: %s" % (rname, err))
                continue

            expected = self.expected_of(cls)
            summary, detail = self.analyze(frames, expected)
            if not summary:
                continue

            snap = self.save_annotated(rname, key, detail, summary)
            # 字段名与 att_state.upsert_session 对齐：
            # 写 jsonl 时就用规范名（courseName/teacherName/courseId/teacherId），
            # 不要用课表原始名（kcmc/xm/kch/jgh）——那会让数据层拿到 None。
            rec = {
                "date": date,
                "ts": now_str(),
                "room": rname,
                "classId": cls.get("id"),
                "courseName": cls.get("kcmc"),
                "courseId": cls.get("kch"),
                "teacherName": cls.get("xm"),
                "teacherId": cls.get("jgh"),
                "college": cls.get("yxmc"),
                "className": cls.get("bjmc"),
                "classNo": cls.get("bjh"),
                "period": cls.get("jc"),
                "start": cls.get("kssj"),
                "end": cls.get("jssj"),
                "expected": expected,
                "stateMix": summary.get("stateMix"),
                "levelMix": summary.get("levelMix"),
                "headUpRate": summary.get("headUpRate"),
                "headDownRate": summary.get("headDownRate"),
                "sprawlRate": summary.get("sprawlRate"),
                "phoneRate": summary.get("phoneRate"),
                "patterns": summary.get("patterns"),
                "engagementRate": summary.get("engagementRate"),
                "engagementScore": summary.get("engagement"),
                "depth": summary.get("depth"),
                "durationSec": summary.get("durationSec"),
                "frames": summary.get("frames"),
                "confidence": summary.get("confidence"),
                "note": summary.get("note"),
                "snap": snap,
                "round": self.rounds[key],
            }
            log("[%s] %s 抬头 %.0f%% 低头 %.0f%% 投入分 %s 状态 %s" % (
                rname, cls.get("kcmc") or "",
                (summary.get("headUpRate") or 0) * 100,
                (summary.get("headDownRate") or 0) * 100,
                (summary.get("engagement") or {}).get("score"),
                summary.get("depth")))

            if not self.args.dry_run:
                append_jsonl(os.path.join(self.out_dir, "states-%s.jsonl" % date), rec)
            if (summary.get("confidence") or 0) >= 0.5 and summary.get("frames", 0) >= 10:
                self.done.add(key)

    def expected_of(self, cls):
        """应到人数：优先 enrollment.json 按 jxbjh，再退到 seat-counts.json（按规范化教室名）。"""
        jx = str((cls or {}).get("jxbjh") or "").strip()
        if jx:
            enr = load_json(att_db.enrollment_path(os.path.join(self.root, "data")), {}) or {}
            ev = (enr.get("byJxb") or {}).get(jx)
            if ev:
                try:
                    return int(ev)
                except Exception:  # noqa: BLE001
                    pass
        room = norm_room((cls or {}).get("jsmc") or (cls or {}).get("jsbh"))
        seats = load_json(os.path.join(self.root, "data", "seat-counts.json"), {}) or {}
        norm_seats = {norm_room(k): v for k, v in seats.items()} if isinstance(seats, dict) else {}
        v = norm_seats.get(room)
        if isinstance(v, dict):
            v = v.get("seats")
        if v:
            try:
                return int(v)
            except Exception:  # noqa: BLE001
                pass
        return None

    def run(self):
        while not STOP:
            try:
                self.cycle()
            except Exception as e:  # noqa: BLE001
                log("本轮出错: %s" % e)
                import traceback
                traceback.print_exc()
            if self.args.once:
                break
            time.sleep(max(10, self.args.interval))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="/opt/reid-web")
    ap.add_argument("--cameras", default=os.path.join("/opt", "cameras.json"))
    ap.add_argument("--interval", type=int, default=90)
    ap.add_argument("--frames", type=int, default=0)
    ap.add_argument("--date", default="")
    ap.add_argument("--rooms", default="")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    def stop(_sig, _frm):
        global STOP
        STOP = True
        log("收到停止信号")
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    log("听课状态采集 worker 启动")
    log("  状态定义：tools/states.py（先定义状态，再识别）")
    log("  输出：%s/data/attendance/states-*.jsonl" % args.root)
    StateWorker(args).run()


if __name__ == "__main__":
    main()
