#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""听课状态识别 —— 从教室照片提取「可观测特征」，交给 states.py 判定状态。

在服务器上跑：/opt/face/python/bin/python3（3.11 + OpenCV 4.10）

它与 tools/count_worker.py 的关系
--------------------------------
  count_worker 回答「这间教室来了多少人」（计数）
  本模块回答     「来的这些人是什么状态」（状态）
  两者共用同一批检测框（头部 YOLOv8s 的 head 框），但关注点不同：
  计数只关心框的数量，状态关心框的**几何形状**和框里的**像素特征**。

为什么要单独抽一个模块
----------------------
状态判定必须可解释、可审阅、可调参，而这需要看清楚「每个特征是怎么算出来的」。
所以这里只做**特征提取**（纯几何 + 纯像素），把判定逻辑整个交给 states.py。
好处是：换一个判定规则不用碰识别代码，改 states.py 即可；
反过来，识别侧换了模型也不影响状态定义 —— 这正是「先定义，再识别」的落地方式。

从图像里到底能测出什么（以及测不出什么）
------------------------------------------
能测：
  · 头框的**形状**  —— 头框越高大越可能是抬头，越扁越可能是趴桌
  · 头框的**位置**  —— 头顶在画面中的高度，和「讲台方向」的相对关系
  · 面部区域的**亮度与色度** —— 手机屏幕反光是局部高亮且随时间波动
  · 头框的**横向离散度** —— 相对同排邻座明显偏移，提示交头接耳

测不出（必须承认）：
  · 「在想问题」和「在看手机」在静态几何上同构 —— 只能靠时序形态和屏幕高亮去逼近
  · 情绪、认知投入 —— 单目视觉看不到，本模块不碰
  · 被前排遮挡的学生 —— 检不出就等于「不在画面」，不等于「没来」

所以这里的输出全部是**弱证据 + 明确的不确定性**，
最终结论必须由 states.summarize_series 按时序聚合给出。

用法：
    from state_features import extract_features
    feats = extract_features(img_bgr, boxes, row_bands)
    frame  = states.classify_frame(feats, img_bgr.shape[1::-1], expected=45)
"""
import os
import sys
import threading

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import states  # noqa: E402

#: 全局人脸检测器（懒加载）。同一进程只建一次，避免反复加载 ONNX。
_FACES = threading.local()

# ---------------------------------------------------------------- 可调参数

DEFAULTS = {
    # ------------------------------------------------------------------
    # 抬头判定：以「头框里有没有脸」为主信号，几何为辅
    # ------------------------------------------------------------------
    # 为什么不能只看头框位置：教室有透视，后排学生的头框天然比前排低。
    # 固定阈值（如下沿 <= 0.72 画面高）会把整排后排误判成抬头
    # （实测中后排 8 人全被判为抬头，低头率算成 0）。
    #
    # 真正的行为信号在头框内部：
    #   抬头 -> 看得见脸（面部朝向镜头/黑板）-> 框内能检出人脸
    #   低头 -> 只露头顶（朝桌面）-> 框内检不到人脸
    # 项目里已有 YuNet 人脸模型，直接复用，不引入新依赖。
    #
    # 几何信号只用于两个场景：
    #   1. 远处小头框 YuNet 检不到脸时，用「相对同排基准的偏离」作弱证据
    #   2. 判定趴桌（头框高度塌陷）—— 这个几何信号是可靠的
    "face_in_head_ratio": 0.45,   # 脸有多少比例落在头框内才算「这个头有脸」
    # 无脸可用时的几何兜底
    "up_margin": 0.35,      # 比本排基准高多少个头高算「明显抬头」
    "down_margin": 0.30,    # 比本排基准低多少个头高算「明显低头」
    "up_bottom_abs": 0.72,  # 兜底：画面绝对比例
    "min_row_size": 3,      # 一排少于这个数就不用相对判据（样本太少）
    # 趴桌判定：头框高度 / 该位置常态高度 低于此值
    "sprawl_ratio": 0.45,
    # 屏幕高亮判定
    "glow_bright_thr": 205,     # 亮度阈值（0-255）
    "glow_saturation_max": 90,  # 手机屏幕偏蓝/白，饱和度不会很高
    "glow_min_area": 0.25,      # 面部下方区域中，高亮像素占比下限
    # 交头接耳：横向偏离「该排座位网格」超过多少个身位算异常
    "lateral_grid_k": 0.55,
    # 逐行分组时，纵向聚类的容差（相对头框高度）
    "row_tol": 1.6,
}


# ---------------------------------------------------------------- 几何工具

def _median(vals):
    v = sorted(x for x in vals if x is not None)
    if not v:
        return None
    n = len(v)
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2.0


def _to_box(b):
    """把检测框统一成 dict{x,y,w,h,score}。

    count_lib 返回的是 (x1, y1, x2, y2, score) 元组，
    但不同代码路径（降级实现）可能给 dict，这里都兼容。
    """
    if isinstance(b, dict):
        if "w" in b and "h" in b:
            return {"x": int(b["x"]), "y": int(b["y"]), "w": int(b["w"]),
                    "h": int(b["h"]), "score": float(b.get("score") or 0.0)}
        return {"x": int(b["x1"]), "y": int(b["y1"]),
                "w": int(b["x2"] - b["x1"]), "h": int(b["y2"] - b["y1"]),
                "score": float(b.get("score") or 0.0)}
    if isinstance(b, (list, tuple)) and len(b) >= 4:
        x1, y1, x2, y2 = [int(v) for v in b[:4]]
        score = float(b[4]) if len(b) >= 5 and b[4] is not None else 0.0
        return {"x": x1, "y": y1, "w": max(0, x2 - x1), "h": max(0, y2 - y1), "score": score}
    return None


def group_rows(boxes, tol=None):
    """把检测框按「排」分组。

    教室里的学生是按排坐的，同一排的头框在图像上的纵坐标接近，
    不同排之间有明显落差（透视）。按纵坐标聚类即可还原排结构，
    有了排结构才能算「相对同排邻座的横向偏移」。

    返回 [[box, ...], ...]，按排从上到下。
    """
    tol = tol if tol is not None else DEFAULTS["row_tol"]
    if not boxes:
        return []
    heights = [b["h"] for b in boxes if b["h"] > 0]
    base_h = _median(heights) or 20
    thresh = max(8.0, base_h * tol)

    ordered = sorted(boxes, key=lambda b: b["y"])
    rows = []
    cur = [ordered[0]]
    cur_y = ordered[0]["y"] + ordered[0]["h"] / 2.0
    for b in ordered[1:]:
        yc = b["y"] + b["h"] / 2.0
        if abs(yc - cur_y) <= thresh:
            cur.append(b)
            # 用组内中位数更新锚点，避免一点点漂移
            cur_y = sum(x["y"] + x["h"] / 2.0 for x in cur) / float(len(cur))
        else:
            rows.append(cur)
            cur = [b]
            cur_y = yc
    rows.append(cur)
    return rows


def _screen_glow(img, box):
    """检测面部下方是否有「屏幕高亮」。

    做法：取头框下方一小块区域（模拟手机屏在脸下的位置），
    统计其中「亮且不饱和」的像素占比。手机屏幕是白/蓝色的高亮面，
    在教室的暖色调环境里非常显眼。

    注意这是启发式：纸质资料的反光也可能触发。所以返回的是「疑似」，
    上层还要看它随时间是否波动（静止的灯不会闪）。
    """
    h, w = img.shape[:2]
    x, y, bw, bh = box["x"], box["y"], box["w"], box["h"]
    # 面部下方区域：紧贴头框下沿，向下延伸约 0.8 倍头高，宽度取头框宽
    ry = y + bh
    rh = max(4, int(bh * 0.8))
    rx = x
    rw = bw
    ry = max(0, min(h - 1, ry))
    rh = max(1, min(h - ry, rh))
    rx = max(0, min(w - 1, rx))
    rw = max(1, min(w - rx, rw))
    if rh < 3 or rw < 3:
        return False, 0.0

    roi = img[ry:ry + rh, rx:rx + rw]
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    bright = (hsv[:, :, 2] >= DEFAULTS["glow_bright_thr"])
    low_sat = (hsv[:, :, 1] <= DEFAULTS["glow_saturation_max"])
    ratio = float((bright & low_sat).sum()) / float(bright.size)
    return bool(ratio >= DEFAULTS["glow_min_area"]), ratio


# ---------------------------------------------------------------- 人脸检测

class FaceBoxDetector:
    """YuNet 人脸检测（复用项目里已有的模型）。

    存在的意义只有一个：**判断头框里有没有脸**。
    抬头看得见脸，低头只露头顶 —— 这是区分两者的最强信号，
    比任何几何阈值都可靠（几何阈值会被教室透视干扰）。

    模型缺失或加载失败时返回 None，调用方自动退回几何弱证据。
    """

    def __init__(self, models_dir=None, score=0.6):
        self.det = None
        self.lock = threading.Lock()
        models_dir = models_dir or os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "data", "models")
        path = os.path.join(models_dir, "face_detection_yunet_2023mar.onnx")
        if not os.path.isfile(path):
            return
        try:
            self.det = cv2.FaceDetectorYN.create(
                path, "", (320, 320), score_threshold=score,
                nms_threshold=0.3, top_k=5000)
        except Exception:  # noqa: BLE001
            self.det = None

    @property
    def available(self):
        return self.det is not None

    def detect(self, img):
        if self.det is None:
            return []
        h, w = img.shape[:2]
        try:
            with self.lock:
                self.det.setInputSize((w, h))
                _, faces = self.det.detect(img)
        except Exception:  # noqa: BLE001
            return []
        # YuNet 返回的是 numpy 数组（没人脸时也可能是 None 或空数组）。
        # 不能写 `faces or []` —— 对多元素数组做布尔判断会抛
        # "truth value of an array is ambiguous"。
        if faces is None:
            return []
        out = []
        for f in faces:
            x, y, fw, fh = [int(v) for v in f[:4]]
            out.append({"x": x, "y": y, "w": fw, "h": fh, "score": float(f[14])})
        return out


def _face_in_head(face, head, min_ratio=0.45):
    """脸有多少比例落在头框里 -> 判断这个头框是否「有脸」。

    低头时只看得见头顶，检测不到脸；抬头时脸在头框中央，
    所以脸的中心落在头框内、且覆盖比例够高，就算「这个头抬起来了」。
    """
    ix1 = max(face["x"], head["x"])
    iy1 = max(face["y"], head["y"])
    ix2 = min(face["x"] + face["w"], head["x"] + head["w"])
    iy2 = min(face["y"] + face["h"], head["y"] + head["h"])
    iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
    inter = iw * ih
    area = max(1.0, face["w"] * face["h"])
    return (inter / area) >= min_ratio


def _row_grid(row):
    """拟合一排的座位网格。

    交头接耳的判定不能只看「偏离本排中位位置」—— 坐在最边上的同学
    本来就偏离中位，那样会把边缘同学全判成交头接耳。

    正确做法是拟合这一排的等间距座位网格，再看每个人的实际位置
    偏离他那个座位有多远。
    """
    cx = sorted(b["x"] + b["w"] / 2.0 for b in row)
    if len(cx) < 3:
        return None
    gaps = [cx[i + 1] - cx[i] for i in range(len(cx) - 1)]
    step = _median(gaps)
    if not step or step <= 1:
        return None
    return {"origin": cx[0], "step": step, "n": len(cx)}


def _grid_residual(grid, center_x):
    """实际位置偏离最近座位格有多远（以格距为单位）。"""
    if not grid:
        return 0.0
    k = round((center_x - grid["origin"]) / grid["step"])
    slot = grid["origin"] + k * grid["step"]
    return abs(center_x - slot) / grid["step"]


# ---------------------------------------------------------------- 主入口

def extract_features(img_bgr, boxes, expected=None, cfg=None, faces=None):
    """从图像 + 检测框提取状态特征。

    参数
        img_bgr  : BGR 图像
        boxes    : 检测框（count_lib 的 (x1,y1,x2,y2,score) 或 dict 均可）
        expected : 应到人数
        cfg      : 覆盖默认参数
        faces    : 人脸框。传 None 时会尝试用 YuNet 现场检测；
                   传 [] 表示「明确知道没有脸」（跳过检测）。

    返回 features 列表，元素结构与 states.classify_frame 的入参一致：
        {x, y, w, h, headUp, headDown, headHeightRatio, screenGlow,
         lateralOffset, rowGap, hasFace, score}
    """
    cfg = dict(DEFAULTS)
    if cfg:
        cfg.update(cfg)

    h, w = img_bgr.shape[:2]
    fh = float(h) if h else 1.0

    norm = []
    # 显式判空：boxes 可能是 numpy 数组，`or []` 会触发歧义错误
    for b in (boxes if boxes is not None else []):
        nb = _to_box(b)
        if nb and nb["w"] > 0 and nb["h"] > 0:
            norm.append(nb)
    if not norm:
        return []

    # ---- 人脸检测：判断「框里有没有脸」的首选信号 ----
    if faces is None:
        # 线程局部缓存：每个线程各持一个检测器实例。
        # 注意 threading.local() 不是 dict，只能用属性访问，不能用 .get()
        det = getattr(_FACES, "det", None)
        if det is None:
            det = FaceBoxDetector()
            _FACES.det = det
        faces = det.detect(img_bgr) if det.available else []
    faces = [_to_box(f) for f in (faces if faces is not None else [])]
    faces = [f for f in faces if f]

    # 常态头框高度：用于算每个框相对常态的「塌陷程度」
    heights = [b["h"] for b in norm]
    base_h = _median(heights) or 1.0

    # 排分组 -> 每排基准高度、座位网格、中位 x
    rows = group_rows(norm, cfg["row_tol"])
    row_info = []
    for row in rows:
        bottoms = [b["y"] + b["h"] for b in row]
        row_info.append({
            "boxes": row,
            "size": len(row),
            "base_bottom": _median(bottoms) or 0.0,
            "base_h": _median([bb["h"] for bb in row]) or base_h,
            "grid": _row_grid(row),
        })

    feats = []
    for b in norm:
        x, y, bw, bh = b["x"], b["y"], b["w"], b["h"]
        bottom = y + bh

        cur_row = None
        for ri in row_info:
            if b in ri["boxes"]:
                cur_row = ri
                break

        # --- 主信号：头框里有脸吗 ---
        has_face = False
        for f in faces:
            if _face_in_head(f, b, cfg["face_in_head_ratio"]):
                has_face = True
                break

        # --- 趴桌：头框相对常态塌陷（几何信号，可靠）---
        head_ratio = bh / base_h
        sprawled = head_ratio < cfg["sprawl_ratio"]

        # --- 抬头 / 低头 ---
        # 有可用人脸信号时：有脸 -> 抬头；无脸 -> 低头
        # 人脸信号不可用（模型缺失/远处太小）时，退回「相对同排」的弱证据
        head_up = None
        head_down = None
        if faces:
            head_up = bool(has_face)
            head_down = not head_up
        elif cur_row and cur_row["size"] >= cfg["min_row_size"]:
            base_b = cur_row["base_bottom"]
            row_h = cur_row["base_h"]
            delta = (base_b - bottom) / float(row_h)   # 正数 = 高于基准（抬头）
            if delta >= cfg["up_margin"]:
                head_up, head_down = True, False
            elif delta <= -cfg["down_margin"]:
                head_up, head_down = False, True
            else:
                head_up = (bottom / fh) <= cfg["up_bottom_abs"] and bh >= row_h * 0.9
                head_down = not head_up
        else:
            head_up = (bottom / fh) <= cfg["up_bottom_abs"]
            head_down = not head_up

        # --- 屏幕高亮 ---
        glow, glow_ratio = _screen_glow(img_bgr, b)

        # --- 横向偏移：相对座位网格的残差 ---
        residual = 0.0
        if cur_row and cur_row["grid"]:
            residual = _grid_residual(cur_row["grid"], x + bw / 2.0)
        row_gap = (cur_row["grid"]["step"] if cur_row and cur_row["grid"] else 0.0)

        feats.append({
            "x": x, "y": y, "w": bw, "h": bh,
            "score": b["score"],
            "headUp": head_up,
            "headDown": head_down,
            "hasFace": has_face,
            "headHeightRatio": round(head_ratio, 3),
            "screenGlow": glow,
            "screenGlowRatio": round(glow_ratio, 3),
            "lateralOffset": round(residual * (row_gap or 0), 1),
            "gridResidual": round(residual, 3),
            "rowGap": round(row_gap, 1),
            "bottomRatio": round(bottom / fh, 3),
            "baseHeight": round(base_h, 1),
            "sprawled": sprawled,
        })
    return feats


def analyze_image(img_bgr, boxes, expected=None, cfg=None):
    """一步到位：图像 + 检测框 -> 单帧状态结论。"""
    feats = extract_features(img_bgr, boxes, expected, cfg)
    frame = states.classify_frame(feats, (img_bgr.shape[1], img_bgr.shape[0]), expected)
    frame["features_detail"] = feats
    return frame


def annotate_states(img_bgr, feats, frame, states_in=None):
    """画状态示意图：头框按状态着色，角上写抬头率/低头率。

    颜色沿用 states.STATE_SPECS 的定义，保证图例和界面一致。
    """
    img = img_bgr.copy()
    mix = frame.get("states") or {}
    # 找出每个框最可能的状态
    for f in feats:
        # 用与 classify_frame 相同的优先级给框着色
        if f.get("headHeightRatio", 1.0) < states.THRESHOLDS["sprawl_head_ratio"]:
            key = states.S_SPRAWLED
        elif f.get("screenGlow"):
            key = states.S_PHONE
        elif f.get("lateralOffset", 0) > (f.get("rowGap") or 0) * 1.9:
            key = states.S_INTERACTING
        elif f.get("headUp"):
            key = states.S_LISTENING
        else:
            key = states.S_WRITING
        spec = states.STATE_SPECS.get(key) or {}
        color = _hex_to_bgr(spec.get("color", "#888888"))
        cv2.rectangle(img, (f["x"], f["y"]), (f["x"] + f["w"], f["y"] + f["h"]), color, 2)

    r = frame.get("ratios") or {}
    lines = [
        "up=%.0f%%  down=%.0f%%  n=%d" % (
            (r.get("headUpRate") or 0) * 100, (r.get("headDownRate") or 0) * 100,
            r.get("detected") or 0),
    ]
    cv2.rectangle(img, (0, 0), (520, 26 * len(lines) + 8), (0, 0, 0), -1)
    for i, t in enumerate(lines):
        cv2.putText(img, t, (10, 22 + i * 26), cv2.FONT_HERSHEY_SIMPLEX, 0.6,
                    (255, 255, 255), 1, cv2.LINE_AA)
    return img


def _hex_to_bgr(h):
    h = (h or "#888888").lstrip("#")
    try:
        r = int(h[0:2], 16)
        g = int(h[2:4], 16)
        b = int(h[4:6], 16)
    except Exception:  # noqa: BLE001
        r = g = b = 128
    return (b, g, r)


# ---------------------------------------------------------------- 演示

def _demo():
    """用合成图演示特征提取（不需要摄像头，可离线跑）。

    构造两类学生：
      · 前排 8 人「抬头」-> 头框里有脸
      · 后排 8 人「低头记笔记」-> 头框里没脸（只露头顶）
    期望：抬头率 0.5，低头率 0.5，且后排不被误判成交头接耳。
    """
    import json
    import numpy as np
    img = np.full((1080, 1920, 3), 60, dtype=np.uint8)
    boxes = []
    faces = []
    # 前排：抬头（框大、位置高、框内有脸）
    for i in range(8):
        x = 200 + i * 120
        boxes.append((x, 380, x + 70, 380 + 80, 0.9))
        faces.append((x + 20, 400, x + 50, 430, 0.95))
    # 后排：低头记笔记（位置低、无脸）
    for i in range(8):
        x = 260 + i * 120
        boxes.append((x, 700, x + 66, 700 + 74, 0.85))
    feats = extract_features(img, boxes, expected=16, faces=faces)
    frame = states.classify_frame(feats, (1920, 1080), expected=16)
    print("检出 %d 个，特征 %d 条" % (frame["total"], len(feats)))
    print("抬头率 %.2f  低头率 %.2f" % (frame["ratios"]["headUpRate"], frame["ratios"]["headDownRate"]))
    print("前排样本（应有脸=抬头）：")
    for f in feats[:3]:
        print("  %s" % json.dumps({k: f[k] for k in
                                   ("x", "y", "headUp", "headDown", "hasFace",
                                    "headHeightRatio", "gridResidual")}, ensure_ascii=False))
    print("后排样本（应无脸=低头）：")
    for f in feats[8:11]:
        print("  %s" % json.dumps({k: f[k] for k in
                                   ("x", "y", "headUp", "headDown", "hasFace",
                                    "headHeightRatio", "gridResidual")}, ensure_ascii=False))
    print("状态候选：")
    for k, v in sorted(frame["states"].items(), key=lambda kv: -kv[1]):
        if v > 0:
            print("  %s %-12s %.3f" % (states.STATE_SPECS[k]["code"],
                                        states.STATE_SPECS[k]["label"], v))


if __name__ == "__main__":
    import json
    _demo()
