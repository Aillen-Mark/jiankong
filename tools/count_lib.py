"""课堂出勤人数统计核心库（OpenCV DNN + ONNX，零重依赖）。

只依赖 ``opencv-python`` 与 ``numpy``，不依赖 torch / onnxruntime / ultralytics，
可在生产环境 ``/opt/face/python/bin/python3``（python 3.11 + cv2 4.10 headless）直接运行。

对外 API
--------
- :func:`letterbox`   保持长宽比缩放 + 灰边填充，返回 ``(img, ratio, (dw, dh))``
- :func:`scale_boxes` 把 letterbox 坐标系下的框反算回原图像素坐标
- :class:`Counter`    检测 / 计数主体（线程安全）
- :func:`draw`        可视化：绿框 + score + 左上角人数 + 蓝色区域多边形
- :func:`detect_format` / :func:`_detect_format`  纯函数形式的输出格式识别

三种 ONNX 输出布局（自动识别，无需人工指定）
--------------------------------------------
1. ``yolox``  : ``(1, N, 85)``  ``[cx, cy, w, h, obj, cls0..cls79]``
   **实测**：OpenCV Zoo 的 ``yolox_s.onnx`` 输出的是 head 的 **原始输出**，
   cx/cy 是网格内偏移、w/h 是 log 尺度，obj 与 cls 已过 sigmoid。
   必须做 ``(x + grid) * stride`` 与 ``exp(w) * stride`` 解码后才得到输入尺度像素坐标。
   本库会自动识别这种“原始输出”并解码；若拿到的是已解码的绝对坐标版本，
   同样能用（判据见 :func:`_needs_grid_decode`）。
2. ``yolov5`` : ``(1, N, 5+nc)`` ``[cx, cy, w, h, obj, cls...]``，坐标已是输入尺度像素。
3. ``yolov8`` : ``(1, 4+nc, N)`` 无 obj 列，坐标已是输入尺度像素，需要先转置。

预处理尺度（scale）
-------------------
OpenCV Zoo 的 ``yolox_s.onnx`` 吃 **0-255** 的 RGB（不除 255）；
YOLOv5 / YOLOv8 官方导出一般吃 **0-1** 的 RGB。
``Counter(scale=None)`` 为默认值：首帧用两种尺度各跑一次，挑 objectness 峰值明显更高的
那个并锁定，避免“模型换了一批、预处理没跟着换”导致的静默零检出。
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import cv2
import numpy as np

__all__ = [
    "Counter",
    "letterbox",
    "scale_boxes",
    "tile_windows",
    "draw",
    "detect_format",
    "point_in_zones",
    "FORMAT_YOLOX",
    "FORMAT_YOLOV5",
    "FORMAT_YOLOV8",
]

# ---------------------------------------------------------------------------
# 类型别名
# ---------------------------------------------------------------------------
Box = Tuple[int, int, int, int, float]          # (x1, y1, x2, y2, score)
Zone = Sequence[Sequence[float]]                # [(x, y), ...]
Zones = Optional[Sequence[Zone]]
Format = str

FORMAT_YOLOX = "yolox"
FORMAT_YOLOV5 = "yolov5"
FORMAT_YOLOV8 = "yolov8"

#: YOLOX 三个特征层的 stride
_YOLOX_STRIDES: Tuple[int, ...] = (8, 16, 32)
#: 原始 head 输出的坐标绝对值上限；超过即认为已经是输入尺度像素坐标
_YOLOX_RAW_COORD_LIMIT = 12.0
_PAD_COLOR = (114, 114, 114)


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def _norm_size(size: Union[int, Sequence[int]]) -> Tuple[int, int]:
    """把 ``640`` / ``(640, 640)`` / ``[640, 640]`` 统一成 ``(w, h)``。"""
    if isinstance(size, (int, np.integer)):
        return int(size), int(size)
    seq = list(size)
    if len(seq) == 1:
        return int(seq[0]), int(seq[0])
    if len(seq) < 2:
        raise ValueError(f"input_size 非法: {size!r}")
    return int(seq[0]), int(seq[1])


def _as_bgr(img: np.ndarray) -> np.ndarray:
    """接受灰度 / BGR / BGRA，统一成 uint8 BGR；其它 dtype 做钳位转换。"""
    if img is None:
        raise ValueError("输入图像为 None")
    arr = np.asarray(img)
    if arr.dtype != np.uint8:
        arr = np.clip(arr, 0, 255).astype(np.uint8)
    if arr.ndim == 2:
        return cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)
    if arr.ndim == 3 and arr.shape[2] == 4:
        return cv2.cvtColor(arr, cv2.COLOR_BGRA2BGR)
    if arr.ndim == 3 and arr.shape[2] == 3:
        return arr
    raise ValueError(f"不支持的图像形状: {arr.shape}")


def letterbox(
    img: np.ndarray,
    new_shape: Union[int, Sequence[int]] = (640, 640),
    color: Sequence[int] = _PAD_COLOR,
) -> Tuple[np.ndarray, float, Tuple[int, int]]:
    """保持长宽比缩放并填充灰边（YOLO 标准预处理）。

    绝不能直接 ``cv2.resize`` 到 640x640：16:9 的 1080p 会被横向压扁，
    检测框与反算坐标会整体错位。

    Args:
        img: 输入图像（任意 dtype / 通道，内部会转 BGR）。
        new_shape: 目标尺寸，``int`` 或 ``(w, h)``。
        color: 填充色，默认 YOLO 灰 (114, 114, 114)。

    Returns:
        ``(padded, ratio, (dw, dh))``：
        ``ratio`` 为缩放比；``(dw, dh)`` 为左 / 上填充像素数（整数，便于精确反算）。
    """
    src = _as_bgr(img)
    new_w, new_h = _norm_size(new_shape)
    h, w = src.shape[:2]
    if h <= 0 or w <= 0:
        raise ValueError(f"非法图像尺寸: {src.shape}")

    ratio = min(new_w / float(w), new_h / float(h))
    resized_w = max(1, int(round(w * ratio)))
    resized_h = max(1, int(round(h * ratio)))
    interp = cv2.INTER_AREA if ratio < 1 else cv2.INTER_LINEAR
    resized = cv2.resize(src, (resized_w, resized_h), interpolation=interp)

    dw = (new_w - resized_w) / 2.0
    dh = (new_h - resized_h) / 2.0
    left, right = int(round(dw - 0.1)), int(round(dw + 0.1))
    top, bottom = int(round(dh - 0.1)), int(round(dh + 0.1))
    padded = cv2.copyMakeBorder(
        resized, top, bottom, left, right, cv2.BORDER_CONSTANT, value=list(color)[:3]
    )
    return padded, float(ratio), (left, top)


def scale_boxes(
    boxes: Union[np.ndarray, Sequence[Sequence[float]]],
    ratio: float,
    dw: float,
    dh: float,
    orig_w: int,
    orig_h: int,
) -> np.ndarray:
    """把 letterbox 坐标系下的 ``xyxy`` 框反算回原图像素坐标并裁剪到画面内。

    Args:
        boxes: ``(N, 4)`` 的 ``[x1, y1, x2, y2]``（letterbox 坐标）。
        ratio: :func:`letterbox` 返回的缩放比。
        dw: 左侧填充像素数。
        dh: 顶部填充像素数。
        orig_w: 原图宽。
        orig_h: 原图高。

    Returns:
        ``(N, 4)`` float32 数组，已裁剪到 ``[0, orig_w] x [0, orig_h]``。
    """
    arr = np.asarray(boxes, dtype=np.float32)
    if arr.size == 0:
        return arr.reshape(0, 4)
    arr = arr.reshape(-1, 4).astype(np.float32, copy=True)
    if ratio <= 0:
        raise ValueError(f"ratio 必须为正数，收到 {ratio!r}")
    arr[:, [0, 2]] = (arr[:, [0, 2]] - float(dw)) / float(ratio)
    arr[:, [1, 3]] = (arr[:, [1, 3]] - float(dh)) / float(ratio)
    # 注意：fancy index (arr[:, [0, 2]]) 返回的是副本，不能直接 out= 回写
    arr[:, [0, 2]] = np.clip(arr[:, [0, 2]], 0.0, float(orig_w))
    arr[:, [1, 3]] = np.clip(arr[:, [1, 3]], 0.0, float(orig_h))
    return arr


# ---------------------------------------------------------------------------
# 切图
# ---------------------------------------------------------------------------
def _axis_windows(length: int, n: int, overlap: float) -> List[Tuple[int, int]]:
    """把一维长度 ``length`` 切成 ``n`` 段，相邻段重叠比例为 ``overlap``（相对子块尺寸）。"""
    if n <= 1 or length <= 0:
        return [(0, max(0, int(length)))]
    overlap = float(min(max(overlap, 0.0), 0.9))
    tile = length / (1.0 + (n - 1) * (1.0 - overlap))
    tile = max(1.0, min(float(length), tile))
    step = (length - tile) / float(n - 1)
    out: List[Tuple[int, int]] = []
    for i in range(n):
        start = int(round(i * step))
        end = int(round(start + tile))
        end = min(int(length), end)
        start = max(0, end - int(round(tile)))
        out.append((start, end))
    return out


def core_regions(
    windows: Sequence[Tuple[int, int, int, int]], width: int, height: int
) -> List[Tuple[float, float, float, float]]:
    """把重叠切图窗口收缩成互不重叠的「核心区」。

    切图最难受的地方是边界：一个人正好跨在两块上，两块各看到半个人，
    于是出现"两边各算一个"（重复）或"都当不成人"（漏检）。
    靠 IoU-NMS 补救只能治重复，治不了"半个人被判成别的东西"。

    更彻底的做法是**按中心归属**：每个目标的全图中心只会落在一个核心区里，
    只接受"中心在本块核心区"的检测。核心区 = 本块减去与邻居的重叠带，
    重叠带按中线对半分。这样：
      · 同一个目标不可能被两块都接受（消除跨块重复，无需依赖 IoU 阈值）
      · 也不会两边都丢（核心区并集覆盖全图）
    """
    out: List[Tuple[float, float, float, float]] = []
    if not windows:
        return out
    # 按行/列分组，用「重叠带中线」切分，而不是两两邻居配对
    # （两两配对会把同一列上下两块也当成左右邻居，实测把核心区压成 1/4，召回直接崩）
    xs = sorted({w[0] for w in windows})
    ys = sorted({w[1] for w in windows})
    col = []
    for i, x0 in enumerate(xs):
        x1 = max(w[2] for w in windows if w[0] == x0)
        lo = 0.0 if i == 0 else (max(w[2] for w in windows if w[0] == xs[i - 1]) + x0) / 2.0
        hi = float(width) if i == len(xs) - 1 else (x1 + xs[i + 1]) / 2.0
        col.append((lo, hi))
    row = []
    for i, y0 in enumerate(ys):
        y1 = max(w[3] for w in windows if w[1] == y0)
        lo = 0.0 if i == 0 else (max(w[3] for w in windows if w[1] == ys[i - 1]) + y0) / 2.0
        hi = float(height) if i == len(ys) - 1 else (y1 + ys[i + 1]) / 2.0
        row.append((lo, hi))

    for (x0, y0, _x1, _y1) in windows:
        cx0, cx1 = col[xs.index(x0)]
        cy0, cy1 = row[ys.index(y0)]
        out.append((cx0, cy0, cx1, cy1))
    return out


def tile_windows(
    width: int, height: int, tiles: Sequence[int] = (1, 1), overlap: float = 0.2
) -> List[Tuple[int, int, int, int]]:
    """生成切图窗口 ``[(x0, y0, x1, y1), ...]``（原图像素坐标）。

    ``tiles=(2, 2)`` 时把原图切成 2x2 块，相邻块在水平 / 垂直方向各重叠 ``overlap``
    （占子块尺寸的比例）；``tiles=(1, 1)`` 返回整图一个窗口。
    """
    if len(tiles) < 2:
        tiles = (tiles[0] if tiles else 1, 1)
    tx, ty = max(1, int(tiles[0])), max(1, int(tiles[1]))
    xs = _axis_windows(int(width), tx, overlap)
    ys = _axis_windows(int(height), ty, overlap)
    return [(x0, y0, x1, y1) for (y0, y1) in ys for (x0, x1) in xs]


# ---------------------------------------------------------------------------
# 输出格式识别 / 归一化
# ---------------------------------------------------------------------------
def _squeeze_batch(out: Any) -> np.ndarray:
    """去掉 batch 维，返回 ``(N, C)`` 或 ``(C, N)`` 的 2D float32 数组。"""
    arr = np.asarray(out)
    if arr.ndim < 2:
        raise ValueError(f"模型输出维度不足: shape={arr.shape}")
    while arr.ndim > 2 and arr.shape[0] == 1:
        arr = arr[0]
    if arr.ndim != 2:
        raise ValueError(f"无法识别的输出形状 {arr.shape}：期望 (1,N,C)、(N,C) 或 (1,C,N)")
    return np.ascontiguousarray(arr, dtype=np.float32)


def _to_nc(arr: np.ndarray) -> Tuple[np.ndarray, bool]:
    """把 2D 输出整理成 ``(N, C)``；返回 ``(数组, 是否发生过转置)``。"""
    r, c = arr.shape
    if r >= c:
        return arr, False
    if r <= 512 < c:  # (C, N) 布局：C 很小、N 很大
        return np.ascontiguousarray(arr.T), True
    return arr, False


def _anchor_count(input_size: Union[int, Sequence[int]]) -> int:
    """YOLOX 在给定输入尺寸下的锚点总数（640 -> 6400+1600+400 = 8400）。"""
    w, h = _norm_size(input_size)
    return sum((w // s) * (h // s) for s in _YOLOX_STRIDES)


def _needs_grid_decode(
    det: np.ndarray, n_anchor: int, input_size: Union[int, Sequence[int], None]
) -> bool:
    """判断 ``(N, C)`` 的前 4 列是“head 原始偏移”还是“输入尺度像素坐标”。"""
    coords = det[:, :4]
    if not np.isfinite(coords).all():
        raise ValueError("模型输出前 4 列包含 NaN/Inf，无法解析")
    if float(np.abs(coords).max()) > _YOLOX_RAW_COORD_LIMIT:
        return False
    if input_size is not None:
        return int(n_anchor) == int(_anchor_count(input_size))
    return True


def _detect_format(
    out_array: Any, input_size: Union[int, Sequence[int], None] = None
) -> Format:
    """识别 ONNX 输出布局，返回 ``"yolox" | "yolov5" | "yolov8"``。

    纯函数、可单测；判据：
    - 尾维（或转置后）属性数 ``C == 4 + nc``（含 84）→ ``yolov8``（无 obj 列）
    - ``C == 5 + nc``（含 85）→ 前 4 列若是小数值（网格偏移 / log 尺度）→ ``yolox``，
      否则（输入尺度像素）→ ``yolov5``
    """
    squeezed = _squeeze_batch(out_array)
    det, transposed = _to_nc(squeezed)
    n, c = det.shape
    if c < 5:
        raise ValueError(f"无法识别的输出布局 {tuple(np.shape(out_array))}：属性维只有 {c} 列")
    # (C, N) 布局（C 小、N 大）是 YOLOv8/v11 的导出格式：属性维 = 4 + nc，无 obj 列。
    # 必须用 transposed 标志判定，才能覆盖 nc=1 的单类模型（如 CrowdHuman person），此时 C 恰为 5。
    if transposed:
        return FORMAT_YOLOV8
    if c == 84:
        # 4 + 80：YOLOv8 系列（YOLOv8/YOLO11 导出都是 4+nc）
        return FORMAT_YOLOV8
    if c >= 6:
        return FORMAT_YOLOX if _needs_grid_decode(det, n, input_size) else FORMAT_YOLOV5
    raise ValueError(
        f"无法识别的输出布局 {tuple(np.shape(out_array))}：属性维 {c} 列既不等于 4+nc 也不等于 5+nc"
    )


detect_format = _detect_format  # 公开别名


def _decode_yolox_boxes(
    raw: np.ndarray, input_size: Union[int, Sequence[int]]
) -> np.ndarray:
    """YOLOX head 原始输出 → 输入尺度下的 ``[cx, cy, w, h]``。"""
    w_in, h_in = _norm_size(input_size)
    grids: List[np.ndarray] = []
    strides: List[np.ndarray] = []
    total = 0
    for stride in _YOLOX_STRIDES:
        gh, gw = h_in // stride, w_in // stride
        xv, yv = np.meshgrid(
            np.arange(gw, dtype=np.float32), np.arange(gh, dtype=np.float32)
        )
        grids.append(np.stack((xv, yv), axis=2).reshape(-1, 2))
        strides.append(np.full((gh * gw,), float(stride), dtype=np.float32))
        total += gh * gw
    if total != raw.shape[0]:
        raise ValueError(
            f"YOLOX 原始输出锚点数 {raw.shape[0]} 与输入 {w_in}x{h_in} 的期望锚点数 {total} 不符，"
            f"无法做网格解码（该模型可能不是 YOLOX，或 input_size 传错）"
        )
    grid = np.concatenate(grids, axis=0)
    stride_arr = np.concatenate(strides, axis=0)
    out = np.empty_like(raw, dtype=np.float32)
    out[:, 0] = (raw[:, 0] + grid[:, 0]) * stride_arr
    out[:, 1] = (raw[:, 1] + grid[:, 1]) * stride_arr
    out[:, 2] = np.exp(np.clip(raw[:, 2], -20.0, 20.0)) * stride_arr
    out[:, 3] = np.exp(np.clip(raw[:, 3], -20.0, 20.0)) * stride_arr
    return out


def _validate_dets(
    boxes: np.ndarray, scores: np.ndarray, fmt: Format, input_size: Union[int, Sequence[int]]
) -> None:
    """兜底校验：解析出来的分数与框尺寸必须合理，否则抛清晰异常，绝不静默返回 0 人。"""
    if not np.isfinite(boxes).all() or not np.isfinite(scores).all():
        raise ValueError(f"格式 {fmt} 解析出 NaN/Inf，模型输出或格式识别有误")
    if scores.size:
        smax = float(np.max(scores))
        if smax > 1.001:
            raise ValueError(
                f"格式 {fmt} 解析出的 score 最大值 {smax:.3f} 超出 [0,1]，"
                f"模型输出可能是未过 sigmoid 的 logits，请在导出时加上 sigmoid 或调整 _normalize_output"
            )
        w_in, h_in = _norm_size(input_size)
        bw = boxes[:, 2]
        bh = boxes[:, 3]
        if float(np.median(bw)) > 4.0 * w_in or float(np.median(bh)) > 4.0 * h_in:
            raise ValueError(
                f"格式 {fmt} 解析出的框尺寸中位数 ({np.median(bw):.0f}x{np.median(bh):.0f}) "
                f"远超输入 {w_in}x{h_in}，坐标反算有误"
            )


def _normalize_output(
    out: Any, input_size: Union[int, Sequence[int]]
) -> Tuple[np.ndarray, Format]:
    """把任意受支持布局的输出归一成 ``(N, 6)``：``[cx, cy, w, h, score, cls]``。"""
    fmt = _detect_format(out, input_size)
    det, _ = _to_nc(_squeeze_batch(out))
    n, c = det.shape

    if fmt == FORMAT_YOLOV8:
        boxes = det[:, :4]
        cls_scores = det[:, 4:]
        cls_ids = np.argmax(cls_scores, axis=1)
        scores = cls_scores[np.arange(n), cls_ids]
    else:
        boxes = det[:, :4]
        if fmt == FORMAT_YOLOX:
            boxes = _decode_yolox_boxes(boxes, input_size)
        obj = det[:, 4]
        cls_scores = det[:, 5:]
        cls_ids = np.argmax(cls_scores, axis=1)
        scores = obj * cls_scores[np.arange(n), cls_ids]

    boxes = boxes.astype(np.float32, copy=False)
    scores = scores.astype(np.float32, copy=False)
    _validate_dets(boxes, scores, fmt, input_size)
    dets = np.concatenate(
        [boxes, scores.reshape(-1, 1), cls_ids.reshape(-1, 1).astype(np.float32)], axis=1
    )
    return dets.astype(np.float32, copy=False), fmt


# ---------------------------------------------------------------------------
# NMS / 区域
# ---------------------------------------------------------------------------
def _nms_indices(
    boxes_xyxy: np.ndarray, scores: np.ndarray, score_thr: float, nms_thr: float
) -> List[int]:
    """``cv2.dnn.NMSBoxes`` 封装，统一返回 ``List[int]``（按分数降序）。"""
    boxes_xyxy = np.asarray(boxes_xyxy, dtype=np.float32).reshape(-1, 4)
    scores = np.asarray(scores, dtype=np.float32).reshape(-1)
    if boxes_xyxy.shape[0] == 0:
        return []
    xywh = np.stack(
        [
            boxes_xyxy[:, 0],
            boxes_xyxy[:, 1],
            boxes_xyxy[:, 2] - boxes_xyxy[:, 0],
            boxes_xyxy[:, 3] - boxes_xyxy[:, 1],
        ],
        axis=1,
    )
    idx = cv2.dnn.NMSBoxes(
        xywh.tolist(), scores.tolist(), float(score_thr), float(nms_thr)
    )
    if idx is None:
        return []
    flat = np.asarray(idx).ravel()
    if flat.size == 0:
        return []
    order = flat.astype(int).tolist()
    order.sort(key=lambda i: float(scores[i]), reverse=True)
    return order


def _center(box: Sequence[float]) -> Tuple[float, float]:
    return (float(box[0]) + float(box[2])) / 2.0, (float(box[1]) + float(box[3])) / 2.0


def _same_head(
    a: Sequence[float],
    b: Sequence[float],
    iou_thr: float = 0.35,
    ios_thr: float = 0.55,
    center_ratio: float = 0.48,
) -> bool:
    """判断两个候选框是否对应同一个学生头部（处理切图半头、发髻/帽兜嵌套框）。"""
    ix1 = max(float(a[0]), float(b[0]))
    iy1 = max(float(a[1]), float(b[1]))
    ix2 = min(float(a[2]), float(b[2]))
    iy2 = min(float(a[3]), float(b[3]))
    iw = max(0.0, ix2 - ix1)
    ih = max(0.0, iy2 - iy1)
    inter = iw * ih
    area_a = max(1.0, (float(a[2]) - float(a[0])) * (float(a[3]) - float(a[1])))
    area_b = max(1.0, (float(b[2]) - float(b[0])) * (float(b[3]) - float(b[1])))
    if inter > 0.0:
        iou = inter / (area_a + area_b - inter)
        if iou >= iou_thr:
            return True
        ios = inter / min(area_a, area_b)
        if ios >= ios_thr:
            return True
    acx, acy = (float(a[0]) + float(a[2])) * 0.5, (float(a[1]) + float(a[3])) * 0.5
    bcx, bcy = (float(b[0]) + float(b[2])) * 0.5, (float(b[1]) + float(b[3])) * 0.5
    dist = float(np.hypot(acx - bcx, acy - bcy))
    min_dim = max(
        4.0,
        min(
            float(a[2]) - float(a[0]),
            float(a[3]) - float(a[1]),
            float(b[2]) - float(b[0]),
            float(b[3]) - float(b[1]),
        ),
    )
    return dist < center_ratio * min_dim


def _containment_nms(
    candidates: Sequence[Box],
    iou_thr: float = 0.35,
    ios_thr: float = 0.55,
    center_ratio: float = 0.48,
) -> List[Box]:
    """带包含率 (IoS) 与中心距抑制的 NMS，消除切块边缘半头与局部嵌套重框。"""
    if not candidates:
        return []
    ordered = sorted(candidates, key=lambda b: float(b[4]), reverse=True)
    kept: List[Box] = []
    for b in ordered:
        if any(_same_head(b, k, iou_thr=iou_thr, ios_thr=ios_thr, center_ratio=center_ratio) for k in kept):
            continue
        kept.append((int(b[0]), int(b[1]), int(b[2]), int(b[3]), float(b[4])))
    return kept


def _perspective_filter(
    boxes: Sequence[Box],
    img_w: int,
    img_h: int,
    min_conf_exempt: float = 0.55,
) -> List[Box]:
    """基于教室透视几何先验的异常框过滤：
    1) 剔除极端长宽比（桌沿条纹、灯管、立柱残影：w/h < 0.38 或 > 1.95）
    2) 剔除监控 OSD 时间戳/通道名角落的误报
    3) 2x2 切图放大前景时，前排桌面的拳头/握笔手/水杯盖/衣领常产生 18~36px 的低分小框，
       与所在行 (y) 的正常人头尺寸 (55~95px) 严重不符；用稳健线性透视拟合 + 物理下限剔除。
    """
    if not boxes or img_w <= 0 or img_h <= 0:
        return list(boxes)

    # 先收集高置信度框拟合透视尺度 s(y) = a * y + b
    anchors_y: List[float] = []
    anchors_s: List[float] = []
    for b in boxes:
        bw = float(b[2] - b[0])
        bh = float(b[3] - b[1])
        if bw <= 4 or bh <= 4:
            continue
        ar = bw / bh
        if 0.45 <= ar <= 1.75 and float(b[4]) >= 0.36:
            anchors_y.append((float(b[1]) + float(b[3])) * 0.5)
            anchors_s.append(float(np.sqrt(bw * bh)))

    use_line = False
    slope, intercept = 0.0, 0.0
    if len(anchors_y) >= 6 and (max(anchors_y) - min(anchors_y)) > 0.12 * img_h:
        slope, intercept = np.polyfit(
            np.asarray(anchors_y, dtype=np.float32),
            np.asarray(anchors_s, dtype=np.float32),
            1,
        )
        if slope > -0.02:
            use_line = True

    out: List[Box] = []
    for b in boxes:
        x1, y1, x2, y2, sc = int(b[0]), int(b[1]), int(b[2]), int(b[3]), float(b[4])
        bw = float(x2 - x1)
        bh = float(y2 - y1)
        if bw < 6.0 or bh < 6.0:
            continue
        ar = bw / bh
        if ar < 0.38 or ar > 1.95:
            continue
        cx = (x1 + x2) * 0.5
        cy = (y1 + y2) * 0.5
        s = float(np.sqrt(bw * bh))

        # 监控画面顶角/底角 OSD 字符区低分小框过滤
        if cy < 0.055 * img_h and (cx < 0.32 * img_w or cx > 0.72 * img_w) and sc < 0.50:
            continue
        if cy > 0.93 * img_h and cx > 0.68 * img_w and sc < 0.50:
            continue

        # 透视物理下限：1080p 下 y>0.37H 的中前排人头尺度不应小于物理下限
        y_norm = cy / float(img_h)
        scale_ref = float(img_h) / 1080.0
        if y_norm > 0.37 and sc < min_conf_exempt:
            phys_floor = (14.0 + 38.0 * max(0.0, y_norm - 0.20)) * scale_ref
            if s < phys_floor:
                continue
            if use_line:
                expected_s = max(12.0 * scale_ref, slope * cy + intercept)
                min_ratio = 0.58 if sc < 0.40 else 0.48
                if s < min_ratio * expected_s or (s > 2.35 * expected_s and sc < 0.45):
                    continue

        out.append((x1, y1, x2, y2, sc))
    return out


def point_in_zones(x: float, y: float, zones: Sequence[Zone]) -> bool:
    """点是否落在任一多边形内部（含边界）；``zones`` 为空视为不过滤。"""
    for poly in zones or []:
        pts = np.asarray(poly, dtype=np.float32).reshape(-1, 2)
        if pts.shape[0] < 3:
            continue
        if cv2.pointPolygonTest(pts.reshape(-1, 1, 2), (float(x), float(y)), False) >= 0:
            return True
    return False


def _filter_zones(boxes: Sequence[Box], zones: Zones) -> List[Box]:
    """只保留框中心点落在任一多边形内的框；``zones`` 为 None / 空列表则原样返回。"""
    if not zones:
        return list(boxes)
    out: List[Box] = []
    for b in boxes:
        cx, cy = _center(b)
        if point_in_zones(cx, cy, zones):
            out.append(b)
    return out


# ---------------------------------------------------------------------------
# Counter
# ---------------------------------------------------------------------------
class Counter:
    """YOLO 系列 ONNX 人数计数器（线程安全）。

    Args:
        model_path: ONNX 模型路径。
        person_cls: 默认要数的类别下标（COCO 里 person=0）。
        input_size: 模型输入尺寸，``int`` 或 ``(w, h)``。
        conf: 置信度阈值（obj * cls）。
        nms: NMS 的 IoU 阈值。
        tiles: 切图网格 ``(tx, ty)``；``(2, 2)`` 表示 2x2 切块分别推理。
        overlap: 相邻子块重叠比例（相对子块尺寸），仅 ``tiles`` 非 (1,1) 时生效。
        max_det: 单帧最多保留的框数量，防止异常图把内存打爆。
        scale: 预处理缩放系数。**默认 1/255**（ultralytics 导出的 ONNX 通常不带
            归一化层，需要外部 /255）。传 ``None`` 则首帧自动比对 (1/255, 1.0) 后锁定
            —— 注意自动标定在「空教室 / 低照度」这类低响应画面上容易选错，生产环境
            请显式指定。YOLOX 一类需要 0-255 输入的模型请显式传 ``scale=1.0``。
            OpenCV Zoo YOLOX 用 ``1.0``（0-255 输入），YOLOv5/v8 官方导常用 ``1/255``。
        mean: 可选的均值（BGR 顺序三元组），默认不过均值。
        swap_rb: 是否 BGR→RGB（默认 True，YOLO 系列全部需要）。
        warmup: 构造时是否立刻加载并预热（默认 False，首次 ``detect`` 时惰性加载）。

    线程安全：``detect`` / ``count`` / ``raw_forward`` 内部用 ``threading.Lock`` 串行化，
    OpenCV DNN 的 ``Net`` 对象本身不是线程安全的。
    """

    def __init__(
        self,
        model_path: str,
        person_cls: int = 0,
        input_size: Union[int, Sequence[int]] = 640,
        conf: float = 0.35,
        nms: float = 0.5,
        tiles: Sequence[int] = (1, 1),
        overlap: float = 0.2,
        max_det: int = 2000,
        *,
        core_assign: bool = False,
        scale: Optional[float] = 1.0 / 255.0,
        mean: Optional[Sequence[float]] = None,
        swap_rb: bool = True,
        warmup: bool = False,
    ) -> None:
        self.model_path = str(model_path)
        self.person_cls = int(person_cls)
        self.input_size: Tuple[int, int] = _norm_size(input_size)
        self.conf = float(conf)
        self.nms = float(nms)
        self.tiles: Tuple[int, int] = (max(1, int(tiles[0])), max(1, int(tiles[1])))
        self.overlap = float(min(max(overlap, 0.0), 0.9))
        self.max_det = max(1, int(max_det))
        # 切图时按「框中心落在本块核心区」归属，消除边界半人的重复/漏检
        self.core_assign = bool(core_assign)

        self.swap_rb = bool(swap_rb)
        self.mean = (
            None if mean is None else np.asarray(mean, dtype=np.float32).reshape(1, 1, 3)
        )
        self.scale: Optional[float] = None if scale is None else float(scale)

        self._net: Optional[cv2.dnn.Net] = None
        self._lock = threading.Lock()
        self.format: Optional[Format] = None
        if warmup:
            self.load()

    # -- 模型加载 ---------------------------------------------------------
    def load(self) -> "Counter":
        """加载模型（幂等）。"""
        with self._lock:
            self._ensure_net()
        return self

    def _ensure_net(self) -> "cv2.dnn.Net":
        """惰性加载（调用方必须已持有 self._lock）。"""
        if self._net is not None:
            return self._net
        if not os.path.isfile(self.model_path):
            raise FileNotFoundError(f"模型文件不存在: {self.model_path}")
        try:
            self._net = cv2.dnn.readNetFromONNX(self.model_path)
        except cv2.error as exc:  # pragma: no cover - 依模型而定
            raise RuntimeError(
                "OpenCV DNN 无法加载该 ONNX 模型: {}\n"
                "常见原因：YOLO11 / 动态 Concat 节点的 ONNX 不被 OpenCV 4.x 的解析器支持。\n"
                "处理办法：换 YOLOv5 / YOLOX 权重，或降 opset(<=12) 静态化后重新导出。\n"
                "原始错误: {}".format(self.model_path, exc)
            ) from exc
        return self._net

    # -- 预处理 -----------------------------------------------------------
    def _blob(
        self, img: np.ndarray, scale: float
    ) -> Tuple[np.ndarray, float, Tuple[int, int]]:
        """letterbox → RGB → 可选均值 / 缩放 → NCHW blob。"""
        padded, ratio, pad = letterbox(img, self.input_size, _PAD_COLOR)
        x = padded.astype(np.float32)
        if self.swap_rb:
            x = x[:, :, ::-1]
        if self.mean is not None:
            x = x - self.mean
        if scale != 1.0:
            x = x * float(scale)
        blob = np.ascontiguousarray(x.transpose(2, 0, 1))[None, ...]
        return blob, ratio, pad

    def _forward_net(
        self, img: np.ndarray, scale: float
    ) -> Tuple[np.ndarray, float, Tuple[int, int]]:
        """单次网络前向（调用方必须已持有 self._lock）。"""
        net = self._ensure_net()
        blob, ratio, pad = self._blob(img, scale)
        net.setInput(blob)
        names = net.getUnconnectedOutLayersNames()
        outs = net.forward(names) if names else net.forward()
        if isinstance(outs, (list, tuple)):
            if not outs:
                raise RuntimeError("模型没有输出层")
            out = outs[0]
        else:
            out = outs
        return np.asarray(out), ratio, pad

    @staticmethod
    def _raw_peak(out: np.ndarray) -> float:
        """预处理尺度自校准用信号：objectness（或分数）峰值。"""
        arr = _squeeze_batch(out)
        det, _ = _to_nc(arr)
        if det.shape[1] >= 6:
            return float(np.max(det[:, 4]))
        if det.shape[1] > 4:
            return float(np.max(det[:, 4:]))
        return 0.0

    def _calibrate(self, img: np.ndarray) -> float:
        """首帧自动挑选预处理尺度。

        坑：不能按"峰值更高就选它"来判。错误的尺度（1.0 喂给已经内置归一化的
        导出模型）会让输出整体**饱和**到 1.0，峰值反而最高——实测同一帧
        scale=1/255 得到 30 个合理检出、scale=1.0 得到 4113 个全 1.0 的假检出。
        因此判据改为「峰值贴满 1.0 即视为该尺度不可信」，优先选未饱和的那个，
        且默认偏向 1/255（ultralytics 导出的 ONNX 通常不带归一化层，需要外部 /255）。
        """
        peaks: Dict[float, float] = {}
        for cand in (1.0 / 255.0, 1.0):
            try:
                out, _, _ = self._forward_net(img, cand)
            except Exception:  # pragma: no cover - 极端模型
                continue
            peaks[cand] = self._raw_peak(out)
        alt = peaks.get(1.0 / 255.0, 0.0)
        base = peaks.get(1.0, 0.0)
        SATURATED = 0.995

        if alt > 0.05 and alt < SATURATED:
            chosen = 1.0 / 255.0            # 正常响应，且未饱和
        elif base > 0.05 and base < SATURATED:
            chosen = 1.0                    # 只有 1.0 未饱和时才用它
        elif alt > 0.05:
            chosen = 1.0 / 255.0            # 两者都饱和时取更保守的 1/255
        elif base > 0.05:
            chosen = 1.0
        else:
            chosen = 1.0 / 255.0            # 完全无响应，兜底
        self.scale = chosen
        return chosen

    def _forward(
        self, img: np.ndarray
    ) -> Tuple[np.ndarray, Format, Dict[str, Any]]:
        """前向 + 格式识别，返回 ``(输出, 格式, 预处理信息)``。"""
        if self.scale is None:
            self._calibrate(img)
        assert self.scale is not None
        out, ratio, pad = self._forward_net(img, self.scale)
        fmt = _detect_format(out, self.input_size)
        self.format = fmt
        info: Dict[str, Any] = {
            "ratio": ratio,
            "dw": pad[0],
            "dh": pad[1],
            "input_size": self.input_size,
            "orig_shape": img.shape[:2],
            "scale": self.scale,
        }
        return out, fmt, info

    # -- 对外推理接口 -----------------------------------------------------
    def raw_forward(self, img_bgr: np.ndarray) -> Tuple[np.ndarray, Format, Dict[str, Any]]:
        """裸前向，返回 ``(输出数组, 识别到的格式名, 预处理缩放信息)``。"""
        img = _as_bgr(img_bgr)
        with self._lock:
            return self._forward(img)

    def _resolve_cls(self, cls: Optional[Union[int, Sequence[int]]]) -> List[int]:
        if cls is None:
            return [int(self.person_cls)]
        if isinstance(cls, (int, np.integer)):
            return [int(cls)]
        return [int(c) for c in cls]

    def _detect_single(
        self, img: np.ndarray, cls_list: Optional[Sequence[int]] = None
    ) -> List[Box]:
        """单块推理 → 该块坐标系下的框（调用方必须已持有 self._lock）。"""
        if cls_list is None:
            cls_list = [int(self.person_cls)]
        out, fmt, info = self._forward(img)
        dets, _ = _normalize_output(out, self.input_size)
        if dets.shape[0] == 0:
            return []

        mask = dets[:, 4] >= self.conf
        if cls_list:
            mask &= np.isin(dets[:, 5].astype(np.int32), np.asarray(cls_list, np.int32))
        dets = dets[mask]
        if dets.shape[0] == 0:
            return []

        cx, cy, bw, bh = dets[:, 0], dets[:, 1], dets[:, 2], dets[:, 3]
        xyxy = np.stack(
            [cx - bw / 2.0, cy - bh / 2.0, cx + bw / 2.0, cy + bh / 2.0], axis=1
        )
        keep = _nms_indices(xyxy, dets[:, 4], 0.0, self.nms)
        if not keep:
            return []
        dets = dets[keep]
        xyxy = xyxy[keep]

        h, w = img.shape[:2]
        xyxy = scale_boxes(xyxy, info["ratio"], info["dw"], info["dh"], w, h)
        boxes: List[Box] = []
        for row, sc in zip(xyxy, dets[:, 4]):
            x1, y1, x2, y2 = [int(round(v)) for v in row]
            if x2 - x1 < 2 or y2 - y1 < 2:
                continue
            boxes.append((x1, y1, x2, y2, float(sc)))
        return boxes

    def detect(
        self,
        img_bgr: np.ndarray,
        cls: Optional[Union[int, Sequence[int]]] = None,
    ) -> List[Box]:
        """检测并返回 ``[(x1, y1, x2, y2, score), ...]``，坐标为**原图像素坐标**。

        Args:
            img_bgr: BGR 图像（也接受灰度 / BGRA）。
            cls: ``None`` 用 ``person_cls``；``int`` 或 ``list`` 指定类别。

        Returns:
            按 score 降序、已做全局 NMS、长度不超过 ``max_det`` 的框列表（int 坐标）。
        """
        img = _as_bgr(img_bgr)
        cls_list = self._resolve_cls(cls)
        h, w = img.shape[:2]
        candidates: List[Box] = []
        wins = tile_windows(w, h, self.tiles, self.overlap)
        cores = core_regions(wins, w, h) if (self.core_assign and len(wins) > 1) else None
        with self._lock:
            for ti, (x0, y0, x1, y1) in enumerate(wins):
                crop = img[y0:y1, x0:x1]
                if crop.shape[0] < 8 or crop.shape[1] < 8:
                    continue
                core = cores[ti] if cores else None
                for b in self._detect_single(crop, cls_list):
                    gb = (
                        int(b[0]) + x0,
                        int(b[1]) + y0,
                        int(b[2]) + x0,
                        int(b[3]) + y0,
                        float(b[4]),
                    )
                    if core is not None:
                        cx = (gb[0] + gb[2]) / 2.0
                        cy = (gb[1] + gb[3]) / 2.0
                        if not (core[0] <= cx <= core[2] and core[1] <= cy <= core[3]):
                            continue      # 中心不在本块核心区 → 交给相邻瓦片
                    candidates.append(gb)
            boxes = self._global_nms(candidates)
        return boxes[: self.max_det]

    def _global_nms(self, candidates: Sequence[Box]) -> List[Box]:
        """跨子块的全局 NMS：重叠区域的同一目标只保留一个。

        分块检测的固有问题：同一目标被相邻两个子块各检一次时，两次得到的框
        都不是完整的（各自被瓦片边界裁掉一部分），实测 IoU 只有 0.35~0.50，
        用默认 0.5 阈值**合并不掉**，表现为系统性重复计数（实测 3x2 切图在一帧
        3 人的画面上多出 2 个重复框）。因此只要用了切图，跨块合并一律收紧到
        0.35；同一子块内部的重复已在 _detect_single 里按 self.nms 处理过，
        这里只负责"跨块"这一层，收紧不会误合并相邻两个真人（实测相邻座位
        IoU < 0.3）。
        """
        if not candidates:
            return []
        arr = np.asarray([c[:4] for c in candidates], dtype=np.float32)
        scores = np.asarray([c[4] for c in candidates], dtype=np.float32)
        thr = float(self.nms)
        is_tiled = tuple(getattr(self, "tiles", (1, 1))) != (1, 1)
        if is_tiled:
            thr = min(thr, 0.35)
        keep = _nms_indices(arr, scores, 0.0, thr)
        out = [tuple(candidates[i]) for i in keep]  # type: ignore[misc]
        if is_tiled and len(out) > 1:
            out = _containment_nms(out, iou_thr=thr, ios_thr=0.58, center_ratio=0.45)
        return out

    def count(
        self,
        img_bgr: np.ndarray,
        zones: Zones = None,
        cls: Optional[Union[int, Sequence[int]]] = None,
    ) -> Dict[str, Any]:
        """数人数。

        Args:
            img_bgr: BGR 图像。
            zones: 多边形区域列表 ``[[(x, y), ...], ...]``（原图像素坐标）；
                只保留**框中心点**落在任一多边形内的框。``None`` / 空列表不过滤。
            cls: 同 :meth:`detect`。

        Returns:
            ``{"count", "boxes", "ms", "input_shape", "format", "tiles", ...}``
            （额外带 ``boxes_all`` 与 ``image_shape`` 便于可视化与排查）。
        """
        t0 = time.perf_counter()
        img = _as_bgr(img_bgr)
        boxes = self.detect(img, cls=cls)
        kept = _filter_zones(boxes, zones)
        ms = (time.perf_counter() - t0) * 1000.0
        h, w = img.shape[:2]
        return {
            "count": int(len(kept)),
            "boxes": kept,
            "ms": round(ms, 2),
            "input_shape": self.input_size,
            "format": self.format or "unknown",
            "tiles": tuple(self.tiles),
            "boxes_all": boxes,
            "image_shape": (int(w), int(h)),
        }


# ---------------------------------------------------------------------------
# 可视化
# ---------------------------------------------------------------------------
def draw(
    img_bgr: np.ndarray,
    result: Dict[str, Any],
    zones: Zones = None,
    *,
    thickness: int = 2,
    show_score: bool = True,
    show_outside: bool = True,
) -> np.ndarray:
    """把 :meth:`Counter.count` 的结果画到图上并返回新图（不修改入参）。

    - 绿框：计入人数的框，左上角标注 score
    - 灰框：被 zones 过滤掉的框（``show_outside=True`` 且结果里带 ``boxes_all``）
    - 蓝线：zones 多边形
    - 左上角：人数与耗时

    Args:
        img_bgr: 原图。
        result: ``Counter.count()`` 的返回值。
        zones: 与 count 时相同的多边形列表（用于画蓝线）。
        thickness: 线宽。
        show_score: 是否画每个框的 score。
        show_outside: 是否用灰框画出被区域过滤掉的框。

    Returns:
        画好的 BGR 图像（新数组）。
    """
    canvas = _as_bgr(img_bgr).copy()
    inside = {tuple(b) for b in result.get("boxes", [])}
    all_boxes = result.get("boxes_all", result.get("boxes", []))

    if show_outside:
        for b in all_boxes:
            if tuple(b) in inside:
                continue
            cv2.rectangle(
                canvas, (int(b[0]), int(b[1])), (int(b[2]), int(b[3])), (128, 128, 128), 1
            )

    for b in result.get("boxes", []):
        x1, y1, x2, y2 = int(b[0]), int(b[1]), int(b[2]), int(b[3])
        cv2.rectangle(canvas, (x1, y1), (x2, y2), (0, 255, 0), thickness)
        if show_score and len(b) > 4:
            label = "%.2f" % float(b[4])
            ty = max(y1 - 4, 12)
            cv2.putText(
                canvas, label, (x1 + 1, ty), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 255, 0), 1,
                cv2.LINE_AA,
            )

    for poly in zones or []:  # 蓝色区域多边形
        pts = np.asarray(poly, dtype=np.int32).reshape(-1, 1, 2)
        if pts.shape[0] >= 2:
            cv2.polylines(canvas, [pts], True, (255, 0, 0), thickness, cv2.LINE_AA)

    count = int(result.get("count", len(result.get("boxes", []))))
    texts = ["count: %d" % count]
    if result.get("ms") is not None:
        texts[0] += "   %.0f ms" % float(result["ms"])
    if result.get("format"):
        texts[0] += "   %s" % result["format"]
    if result.get("tiles") and tuple(result["tiles"]) != (1, 1):
        texts[0] += "   tiles=%dx%d" % tuple(result["tiles"])

    font, scale, ft = cv2.FONT_HERSHEY_SIMPLEX, 0.8, 2
    (tw, th), base = cv2.getTextSize(texts[0], font, scale, ft)
    pad = 6
    cv2.rectangle(canvas, (0, 0), (tw + 2 * pad, th + base + 2 * pad), (0, 0, 0), -1)
    cv2.putText(
        canvas, texts[0], (pad, th + pad), font, scale, (0, 255, 0), ft, cv2.LINE_AA
    )
    return canvas


# ---------------------------------------------------------------------------
# 双配置仲裁（远排召回 vs 空教室误报的折中）
# ---------------------------------------------------------------------------
class DualCounter:
    """两套配置各跑一次，用启发式规则仲裁。

    背景（2026-10-31 实测，7 间教室同一时刻对比）：
        保守 1x1@0.35：空教室全部报 0，但远排小目标漏检严重（崇德楼116 真值 3 报 1）
        召回 2x2@0.25：远排补得回来（同教室报 3，完全命中），但空教室偶发把
                      椅背当头（正德楼104 关灯空教室报 1）
        更细 3x2@0.20：误检爆炸（同教室报 11，框落在空桌沿上），不可用

    仲裁规则：
        召回配置只报 1 个、且保守配置报 0  → 判为误检，取 0
        其余情况                          → 用召回配置的结果

    已知代价：
        如果某间教室「确实只有 1 个人」且保守配置恰好漏检，会被压成 0。
        需要更保守可把 arbitrate 设 False，或调小 arbitrate_max。
    """

    def __init__(
        self,
        model_path,
        person_cls=0,
        input_size=960,
        safe_conf=0.35,
        recall_conf=0.25,
        recall_tiles=(2, 2),
        nms=0.5,
        arbitrate=True,
        arbitrate_max=1,
        core_assign=True,
        perspective_filter=True,
        cross_scale_rescue=True,
    ):
        raw_safe_conf = min(float(safe_conf), 0.18) if cross_scale_rescue else float(safe_conf)
        raw_recall_conf = min(float(recall_conf), 0.20) if cross_scale_rescue else float(recall_conf)
        self.safe = Counter(model_path, person_cls=person_cls, input_size=input_size,
                            conf=raw_safe_conf, nms=nms, tiles=(1, 1))
        self.recall_c = Counter(model_path, person_cls=person_cls, input_size=input_size,
                                conf=raw_recall_conf, nms=nms, tiles=recall_tiles,
                                core_assign=core_assign)
        self.core_assign = bool(core_assign)
        self.perspective_filter = bool(perspective_filter)
        self.cross_scale_rescue = bool(cross_scale_rescue)
        self.arbitrate = bool(arbitrate)
        self.arbitrate_max = int(arbitrate_max)
        self.safe_conf = float(safe_conf)
        self.recall_conf = float(recall_conf)
        self.recall_tiles = tuple(recall_tiles)
        self.model_path = model_path
        self.input_size = input_size

    def _fuse_boxes(
        self,
        raw_safe: Sequence[Box],
        raw_recall: Sequence[Box],
        w: int,
        h: int,
    ) -> Tuple[List[Box], List[Box], Dict[str, int]]:
        """跨尺度融合：
        1. 主分支保留 2x2 切图中 score >= recall_conf 的框；
        2. 接缝挽回 (seam rescue)：1x1 全图在瓦片边界 (x≈W/2 或 y≈H/2) 处完整看到但被 2x2 切断漏检的框；
        3. 远排双尺度共识挽回 (far-row consensus)：2x2 中 [0.20, recall_conf) 的弱响应若与 1x1 达成空间共识则挽回；
        4. 包含率 NMS + 透视先验过滤（剔除前排桌面握笔手、拳头、杯盖等尺度异常小框）。
        """
        safe_hi = [b for b in raw_safe if float(b[4]) >= self.safe_conf]
        rec_hi = [b for b in raw_recall if float(b[4]) >= self.recall_conf]

        fused: List[Box] = list(rec_hi)
        seam_rescued = 0
        far_rescued = 0

        if self.cross_scale_rescue and w > 0 and h > 0:
            # 1) 瓦片接缝补漏：2x2 在 x=W/2 或 y=H/2 附近可能把跨缝人头切成两半导致核心区归属后漏检
            seam_x = 0.08 * w
            seam_y = 0.08 * h
            seam_thr = max(0.30, self.recall_conf)
            for sb in raw_safe:
                if float(sb[4]) < seam_thr:
                    continue
                cx, cy = _center(sb)
                near_seam = (abs(cx - 0.5 * w) <= seam_x) or (abs(cy - 0.5 * h) <= seam_y)
                if near_seam and not any(_same_head(sb, rb) for rb in fused):
                    fused.append(sb)
                    seam_rescued += 1

            # 2) 远排弱目标双尺度共识挽回：后排 (cy < 0.44H) 在 2x2 得分 [0.20, recall_conf)，且 1x1 也有对应响应
            for rb in raw_recall:
                sc = float(rb[4])
                if sc >= self.recall_conf or sc < 0.20:
                    continue
                _, cy = _center(rb)
                if cy < 0.44 * h and not any(_same_head(rb, fb) for fb in fused):
                    if any(_same_head(rb, sb, iou_thr=0.25, ios_thr=0.45, center_ratio=0.55) for sb in raw_safe):
                        fused.append(rb)
                        far_rescued += 1

        fused = _containment_nms(fused, iou_thr=0.35, ios_thr=0.55, center_ratio=0.48)
        raw_after_nms = len(fused)
        if self.perspective_filter and w > 0 and h > 0:
            fused = _perspective_filter(fused, w, h)
            safe_hi = _perspective_filter(safe_hi, w, h)
        persp_filtered = max(0, raw_after_nms - len(fused))
        stats = {
            "seamRescued": seam_rescued,
            "farRescued": far_rescued,
            "perspectiveFiltered": persp_filtered,
        }
        return safe_hi, fused, stats

    def count(self, img_bgr, zones=None, cls=None):
        """返回与 Counter.count 同结构的字典，额外带仲裁与跨尺度融合诊断字段。"""
        t0 = time.perf_counter()
        img = _as_bgr(img_bgr)
        h, w = img.shape[:2]
        raw_safe = self.safe.detect(img, cls=cls)
        raw_recall = self.recall_c.detect(img, cls=cls)

        safe_boxes_all, recall_boxes_all, fuse_stats = self._fuse_boxes(raw_safe, raw_recall, w, h)
        safe_kept = _filter_zones(safe_boxes_all, zones)
        recall_kept = _filter_zones(recall_boxes_all, zones)

        n_safe = int(len(safe_kept))
        n_recall = int(len(recall_kept))
        arbitrated = False
        final = n_recall
        if self.arbitrate and n_safe == 0 and 0 < n_recall <= self.arbitrate_max:
            final = 0
            arbitrated = True

        ms = (time.perf_counter() - t0) * 1000.0
        out = {
            "count": final,
            "boxes": [] if arbitrated else recall_kept,
            "boxes_all": [] if arbitrated else recall_boxes_all,
            "ms": round(ms, 2),
            "input_shape": self.recall_c.input_size,
            "format": self.recall_c.format or "unknown",
            "tiles": self.recall_tiles,
            "image_shape": (int(w), int(h)),
            "countSafe": n_safe,
            "countRecall": n_recall,
            "arbitrated": arbitrated,
            "dual": {
                "safe": {"conf": self.safe_conf, "tiles": (1, 1), "count": n_safe},
                "recall": {"conf": self.recall_conf, "tiles": self.recall_tiles, "count": n_recall},
                "fuse": fuse_stats,
            },
        }
        return out

    def count_frames(self, frames: Sequence[np.ndarray], zones: Zones = None, cls=None) -> Dict[str, Any]:
        """多帧空间共识 + 中位数选帧：
        对连拍的多帧（如 3 帧）逐帧计数，返回中位数对应的代表帧结果（保证代表帧框数 == 最终 count），
        并在 >=3 帧时剔除仅在单帧孤立闪现的低分伪影框 (<0.30)。
        """
        if not frames:
            return {"count": 0, "boxes": [], "boxes_all": [], "ms": 0.0, "frameIndex": -1, "frameCounts": []}
        results = [self.count(f, zones=zones, cls=cls) for f in frames]
        if len(results) >= 3:
            for idx, r in enumerate(results):
                other_boxes = [b for j, r2 in enumerate(results) if j != idx for b in r2.get("boxes", [])]
                filtered_boxes: List[Box] = []
                for b in r.get("boxes", []):
                    if float(b[4]) >= 0.30 or any(_same_head(b, ob, iou_thr=0.25, ios_thr=0.45, center_ratio=0.60) for ob in other_boxes):
                        filtered_boxes.append(b)
                r["boxes"] = filtered_boxes
                r["count"] = len(filtered_boxes)

        counts = [int(r["count"]) for r in results]
        order = sorted(range(len(results)), key=lambda i: (counts[i], -self._mean_score(results[i]["boxes"])))
        med_pos = len(order) // 2
        best_idx = order[med_pos]
        chosen = dict(results[best_idx])
        chosen["frameIndex"] = int(best_idx)
        chosen["frameCounts"] = counts
        chosen["ms"] = round(sum(float(r.get("ms", 0.0)) for r in results), 2)
        return chosen

    @staticmethod
    def _mean_score(boxes: Sequence[Box]) -> float:
        if not boxes:
            return 0.0
        return float(sum(float(b[4]) for b in boxes)) / float(len(boxes))

    def detect(self, img_bgr, cls=None):
        """对外暴露跨尺度融合与透视过滤后的检测框（仲裁发生在计数层）。"""
        img = _as_bgr(img_bgr)
        h, w = img.shape[:2]
        raw_safe = self.safe.detect(img, cls=cls)
        raw_recall = self.recall_c.detect(img, cls=cls)
        _, recall_boxes_all, _ = self._fuse_boxes(raw_safe, raw_recall, w, h)
        return recall_boxes_all


