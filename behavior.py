"""课堂行为识别 —— 核心分析库（worker 用）

被 face_worker 或独立 behavior_worker 调用：
    import behavior
    result = behavior.analyze_images(paths)
    behavior.save_result("4211-2026-10-26", result)

技术路线：检测框几何 + 帧间差分（不依赖 pose 关键点）。
详见 behavior_proto/README.md 的路线对比。

独立运行：
    python behavior.py --in <图片目录> --key <教室-日期>
"""
import json
import os
import statistics

import cv2
import numpy as np

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
BEHAVIOR_DIR = os.path.join(DATA, "behavior")
MODELS = os.path.join(DATA, "models")

# 讲台区：画面中部偏上、横向左侧。后摄朝讲台时教师站位在此范围。
PODIUM = {"y0": 0.05, "y1": 0.55, "x0": 0.05, "x1": 0.60}
PERSON = 0  # COCO person
KPT_CONF = 0.30  # 保留兼容，本路线不用关键点


def imread(path):
    """中文路径安全读图。"""
    buf = np.fromfile(path, dtype=np.uint8)
    if buf.size == 0:
        return None
    return cv2.imdecode(buf, cv2.IMREAD_COLOR)


def imwrite(path, img, quality=90):
    ext = os.path.splitext(path)[1] or ".jpg"
    ok, buf = cv2.imencode(ext, img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if ok:
        buf.tofile(path)
    return ok


def load_model(weights=None):
    """加载 YOLO detection 模型。默认找 data/models/yolov8n.pt。"""
    from ultralytics import YOLO
    if weights is None:
        for p in (os.path.join(MODELS, "yolov8n.pt"),
                  os.path.join(ROOT, "yolov8n.pt"),
                  os.path.join(ROOT, "..", "attendance_proto", "yolov8n.pt")):
            if os.path.isfile(p):
                weights = p
                break
    if weights is None:
        weights = "yolov8n.pt"  # 让 ultralytics 自动下载
    return YOLO(weights)


def detect(model, img, conf=0.25, imgsz=1920, device="cpu", iou=0.5):
    r = model.predict(img, conf=conf, iou=iou, imgsz=imgsz,
                      classes=[PERSON], verbose=False, device=device)[0]
    out = []
    if r.boxes is None:
        return out
    for b in r.boxes:
        x1, y1, x2, y2 = [float(v) for v in b.xyxy[0].tolist()]
        out.append({"x1": x1, "y1": y1, "x2": x2, "y2": y2,
                    "conf": round(float(b.conf[0]), 3)})
    return out


def in_podium(box, shape, zone=PODIUM):
    h, w = shape[:2]
    cx = (box["x1"] + box["x2"]) / 2.0 / w
    cy = (box["y1"] + box["y2"]) / 2.0 / h
    return zone["x0"] <= cx <= zone["x1"] and zone["y0"] <= cy <= zone["y1"]


def classify_box(box, shape, podium_zone=PODIUM):
    """用 person 框几何做粗分类。后脑视角下唯一可靠的单帧判据。

    能分：站立(高窄框) / 趴桌候选(超宽框) / 坐姿 / 讲台区
    分不出：抬头/低头/玩手机（坐姿内部状态，框几何无差异）
    """
    h, w = shape[:2]
    bw = box["x2"] - box["x1"]
    bh = box["y2"] - box["y1"]
    if bh <= 0:
        return "异常", 0.3, {}
    ar = bw / bh
    fh = bh / h
    info = {"ar": round(ar, 2), "fh": round(fh, 3), "w": int(bw), "h": int(bh)}
    if in_podium(box, shape, podium_zone):
        return "讲台区", 0.6, info
    if ar < 0.45 and fh > 0.28:
        return "站立", 0.7, info
    if ar > 1.3 and fh < 0.20:
        return "趴桌候选", 0.5, info
    return "坐姿", 0.7, info


def cluster_slots(frames, dist_thresh=None):
    """全局聚类建固定座位槽（所有帧中心点一起聚类，不漂移）。"""
    if not frames:
        return []
    if dist_thresh is None:
        all_w = sorted(b["x2"] - b["x1"] for fr in frames for b in fr["boxes"])
        med_w = all_w[len(all_w) // 2] if all_w else 80
        dist_thresh = med_w * 0.65
    pts = []
    for fi, fr in enumerate(frames):
        for b in fr["boxes"]:
            cx = (b["x1"] + b["x2"]) / 2.0
            cy = (b["y1"] + b["y2"]) / 2.0
            pts.append((cx, cy, fi, b))
    pts.sort(key=lambda p: (p[1], p[0]))
    clusters = []
    for p in pts:
        best, best_d = None, dist_thresh
        for i, c in enumerate(clusters):
            d = ((p[0] - c["cx"]) ** 2 + (p[1] - c["cy"]) ** 2) ** 0.5
            if d < best_d:
                best, best_d = i, d
        if best is not None:
            clusters[best]["pts"].append(p)
            n = len(clusters[best]["pts"])
            clusters[best]["cx"] = sum(x[0] for x in clusters[best]["pts"]) / n
            clusters[best]["cy"] = sum(x[1] for x in clusters[best]["pts"]) / n
        else:
            clusters.append({"pts": [p], "cx": p[0], "cy": p[1]})
    slots = []
    for c in clusters:
        frames_set = set(p[2] for p in c["pts"])
        boxes_map = {p[2]: p[3] for p in c["pts"]}
        slots.append({"cx": round(c["cx"], 1), "cy": round(c["cy"], 1),
                      "frames": frames_set, "boxes": boxes_map})
    return slots


def classify_slot(slot, nframes, min_streak=3):
    """座位事件判定（自适应去抖：连续≥min_streak帧缺席+在座≥min_streak帧才算事件）。"""
    fs = sorted(slot["frames"])
    present = [1 if i in slot["frames"] else 0 for i in range(nframes)]
    cnt = len(fs)
    # 开头连续 0 的帧数
    head_zeros = 0
    for p in present:
        if p == 0:
            head_zeros += 1
        else:
            break
    tail_zeros = 0
    for p in reversed(present):
        if p == 0:
            tail_zeros += 1
        else:
            break
    if cnt == 0:
        etype = "空槽"
    elif cnt == nframes:
        etype = "全程在座"
    elif head_zeros >= min_streak and cnt >= min_streak:
        etype = "迟到入场"
    elif tail_zeros >= min_streak and cnt >= min_streak:
        etype = "早退离座"
    elif cnt <= 2:
        etype = "短暂出现"
    else:
        etype = "间歇在座"
    return {"type": etype, "present": present, "count": cnt,
            "first": fs[0] if fs else -1, "last": fs[-1] if fs else -1,
            "head_zeros": head_zeros, "tail_zeros": tail_zeros,
            "cx": slot["cx"], "cy": slot["cy"]}


def slot_idle_frames(slot, shape):
    """计算座位槽各在座帧是否 idle（持续静止）。

    idle = 相邻在座帧框中心位移 < 阈值。教育学上对应 passive disengagement
    （走神风险）：身体长时间完全静止，既非书写也非听讲反应。
    返回 {fi: True/False}，仅在 in-slot 帧上判定。
    """
    fs = sorted(slot["frames"])
    if len(fs) < 2:
        return {fs[0]: True} if fs else {}
    widths = [slot["boxes"][f]["x2"] - slot["boxes"][f]["x1"] for f in fs]
    med_w = sorted(widths)[len(widths) // 2]
    thresh = max(med_w * 0.10, 5.0)  # 框宽 10% 或至少 5 像素
    idle = {}
    for i, f in enumerate(fs):
        prev = fs[i - 1] if i > 0 else fs[i + 1]
        b1, b2 = slot["boxes"][prev], slot["boxes"][f]
        d = abs((b1["x1"] + b1["x2"]) / 2 - (b2["x1"] + b2["x2"]) / 2) + \
            abs((b1["y1"] + b1["y2"]) / 2 - (b2["y1"] + b2["y2"]) / 2)
        idle[f] = d < thresh
    return idle


def classify_engagement(slot, nframes, shape, min_streak=3):
    """个体学习投入状态（持续时长加权，基于 on-task/off-task 框架）。

    教育心理学依据：
      Gettinger(1986)、Fisher(1980)：on-task 时长预测学业成绩。
      Hofer(2007)：off-task 分主动(disruptive)与被动(passive disengagement)。

    后脑视角约束（已实测验证）：
      坐姿内部"写字 vs 发呆"框位移无差异 → idle 不硬判脱离，仅标"低活跃"。
      可靠脱离信号：站立 / 离座 / 持续趴桌(睡眠风险)。

    状态：
      在任务      坐姿 + 有活动（非 idle）
      低活跃      坐姿 + 持续静止（可能写字 or 走神，行为不可分，仅标注）
      睡眠风险    持续趴桌 ≥min_streak帧
      主动脱离    站立为主
      离座        缺席
      不确定      短暂或检测不清
    """
    idle_map = slot_idle_frames(slot, shape)
    present = [1 if i in slot["frames"] else 0 for i in range(nframes)]

    states = []
    for fi in range(nframes):
        if fi not in slot["boxes"]:
            states.append("离座")
            continue
        lab = classify_box(slot["boxes"][fi], shape)[0]
        if lab == "站立":
            states.append("站立")
        elif lab == "趴桌候选":
            states.append("趴桌")
        elif lab == "坐姿":
            states.append("低活跃" if idle_map.get(fi, False) else "在任务")
        else:
            states.append("不确定")

    # 持续趴桌 ≥min_streak → 睡眠风险；短暂趴桌(捡东西)归回在任务
    i = 0
    while i < nframes:
        if states[i] == "趴桌":
            j = i
            while j < nframes and states[j] == "趴桌":
                j += 1
            label = "睡眠风险" if (j - i) >= min_streak else "在任务"
            for k in range(i, j):
                states[k] = label
            i = j
        else:
            i += 1

    durations = {}
    for s in states:
        durations[s] = durations.get(s, 0) + 1
    in_seat = sum(present)
    on_task = durations.get("在任务", 0) + durations.get("低活跃", 0)
    on_task_ratio = round(on_task / in_seat, 3) if in_seat else 0

    if in_seat == 0:
        dominant = "离座"
    elif durations.get("睡眠风险", 0) >= min_streak:
        dominant = "睡眠风险"
    elif durations.get("站立", 0) >= min_streak:
        dominant = "主动脱离"
    elif on_task >= min_streak:
        dominant = "在任务" if durations.get("低活跃", 0) < on_task * 0.7 else "低活跃"
    else:
        dominant = "不确定"

    return {
        "state": dominant,
        "durations": durations,
        "on_task_ratio": on_task_ratio,
        "frame_states": states,
        "cx": slot["cx"], "cy": slot["cy"],
    }


def analyze_images(paths, conf=0.25, imgsz=1920, device="cpu", weights=None):
    """多帧座位分析主入口。paths = 图片路径列表。返回结果 dict。"""
    model = load_model(weights)
    nframes = len(paths)
    if not nframes:
        return {"error": "无输入图片"}

    # 逐帧检测
    frames = []
    for p in paths:
        img = imread(p)
        if img is None:
            continue
        boxes = detect(model, img, conf=conf, imgsz=imgsz, device=device, iou=0.5)
        boxes = [b for b in boxes
                 if not in_podium(b, img.shape) and (b["y2"] - b["y1"]) >= 25]
        frames.append({"path": p, "file": os.path.basename(p),
                       "boxes": boxes, "shape": img.shape})
    if not frames:
        return {"error": "所有图片读取失败"}
    nframes = len(frames)
    shape = frames[0]["shape"]
    min_streak = max(2, int(nframes * 0.3))
    seat_thresh = max(2, int(nframes * 0.2))

    # 单帧分类
    per_frame = []
    for fr in frames:
        labels = [classify_box(b, fr["shape"])[0] for b in fr["boxes"]]
        per_frame.append({"file": fr["file"], "total": len(fr["boxes"]),
                          "labels": labels,
                          "counts": {l: labels.count(l) for l in set(labels)}})

    # 座位事件
    slots = cluster_slots(frames)
    seat_results = [classify_slot(s, nframes, min_streak) for s in slots]
    events = {}
    for r in seat_results:
        events[r["type"]] = events.get(r["type"], 0) + 1
    real_seats = sum(1 for r in seat_results if r["count"] >= seat_thresh)

    # 站立多帧确认
    standing_events = []
    for slot in slots:
        stand_streak = max_streak = 0
        stand_frames = []
        for fi in range(nframes):
            if fi in slot["boxes"]:
                lab = classify_box(slot["boxes"][fi], shape)[0]
                if lab == "站立":
                    stand_streak += 1
                    stand_frames.append(fi)
                    max_streak = max(max_streak, stand_streak)
                else:
                    stand_streak = 0
            else:
                stand_streak = 0
        if max_streak >= 2:
            standing_events.append({"cx": slot["cx"], "cy": slot["cy"],
                                    "max_streak": max_streak, "frames": stand_frames})

    att = [f["total"] for f in per_frame]
    stand_s = [sum(1 for l in f["labels"] if l == "站立") for f in per_frame]
    lying_s = [sum(1 for l in f["labels"] if l == "趴桌候选") for f in per_frame]

    # 个体学习投入状态 + 群体 on-task 曲线（基于 on-task/off-task 框架）
    engagements = [classify_engagement(s, nframes, shape, min_streak) for s in slots]
    on_task_series, risk_series, active_series = [], [], []
    for fi in range(nframes):
        ot = rk = ac = 0
        for e in engagements:
            if fi < len(e["frame_states"]):
                s = e["frame_states"][fi]
                if s in ("在任务", "低活跃"):
                    ot += 1
                elif s == "睡眠风险":
                    rk += 1
                elif s == "站立":
                    ac += 1
        on_task_series.append(ot)
        risk_series.append(rk)
        active_series.append(ac)
    judged = [e for e in engagements if e["state"] != "不确定"]
    overall_on_task = round(sum(e["on_task_ratio"] for e in judged) / len(judged), 3) if judged else None
    on_task_count = sum(1 for e in engagements if e["state"] in ("在任务", "低活跃"))
    risk_count = sum(1 for e in engagements if e["state"] == "睡眠风险")
    active_count = sum(1 for e in engagements if e["state"] == "主动脱离")
    uncertain_count = sum(1 for e in engagements if e["state"] == "不确定")

    return {
        "nframes": nframes, "min_streak": min_streak, "seat_thresh": seat_thresh,
        "shape": [shape[1], shape[0]], "per_frame": per_frame,
        "seats": seat_results, "seat_summary": events,
        "total_slots": len(seat_results), "real_seats": real_seats,
        "standing_events": standing_events, "standing_count": len(standing_events),
        "engagements": engagements,
        "engagement_summary": {
            "在任务": on_task_count, "睡眠风险": risk_count,
            "主动脱离": active_count, "不确定": uncertain_count,
        },
        "overall_on_task": overall_on_task,
        "metrics": {
            "attendance_series": att,
            "attendance_median": int(statistics.median(att)) if att else 0,
            "attendance_min": min(att) if att else 0,
            "attendance_max": max(att) if att else 0,
            "standing_series": stand_s, "lying_series": lying_s,
            "on_task_series": on_task_series,
            "risk_series": risk_series,
            "active_series": active_series,
            "on_task_median": int(statistics.median(on_task_series)) if on_task_series else 0,
            "risk_median": int(statistics.median(risk_series)) if risk_series else 0,
        },
    }


def save_result(key, result):
    """保存分析结果到 data/behavior/<key>.json。"""
    os.makedirs(BEHAVIOR_DIR, exist_ok=True)
    key = key.replace("/", "_").replace("\\", "_")
    path = os.path.join(BEHAVIOR_DIR, key + ".json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2, default=str)
    return path


if __name__ == "__main__":
    import argparse
    import glob
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="input", required=True)
    ap.add_argument("--key", required=True, help="结果键名，如 4211-2026-10-26")
    ap.add_argument("--imgsz", type=int, default=1920)
    ap.add_argument("--conf", type=float, default=0.25)
    args = ap.parse_args()
    paths = sorted(glob.glob(os.path.join(args.input, "*.jpg")))
    if not paths:
        print("无图片: %s" % args.input)
    result = analyze_images(paths, conf=args.conf, imgsz=args.imgsz)
    path = save_result(args.key, result)
    print("保存到 %s" % path)
    print("  %d帧 %d槽 真实座位%d 站立%d" % (
        result["nframes"], result["total_slots"],
        result["real_seats"], result["standing_count"]))
    es = result.get("engagement_summary", {})
    print("  学习投入: 在任务%d 睡眠风险%d 主动脱离%d 不确定%d" % (
        es.get("在任务", 0), es.get("睡眠风险", 0),
        es.get("主动脱离", 0), es.get("不确定", 0)))
    ot = result.get("overall_on_task")
    if ot is not None:
        print("  整体 on-task 占比: %.0f%%（正常区间75-90%%，<60%%需干预）" % (ot * 100))
