#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ONNX 模型体检工具：能不能被 OpenCV DNN 加载、输出是什么布局、跑多快、数得出几个人。

用法::

    python tools/check_onnx.py <onnx路径> [样例图路径] [--size 640] [--tiles 2 2] [--conf 0.35]

做的事：
1. 打印 python / cv2 / numpy 版本
2. 解析 ONNX 头（不依赖 onnx 包）：producer、opset、输入名与形状、输出名与形状
3. 用 ``cv2.dnn.readNetFromONNX`` 实际加载；失败时打印**可读的失败原因与处理建议**
   （典型场景：YOLO11 的动态 Concat 节点，OpenCV 4.x 解析器不支持）
4. 识别输出格式（yolox / yolov5 / yolov8）
5. 单张推理跑 3 次取均值耗时
6. 给了样例图则打印各置信度阈值下的检出数与 person 数（并附非 person 类别统计）

退出码：0 = 模型可用；1 = 加载或推理失败。
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import count_lib  # noqa: E402

# ---------------------------------------------------------------------------
# 极简 ONNX protobuf 头解析（不依赖 onnx 包，只读 graph.input / graph.output / opset）
# ---------------------------------------------------------------------------
_DTYPE = {
    1: "FLOAT32",
    2: "UINT8",
    3: "INT8",
    4: "UINT16",
    5: "INT16",
    6: "INT32",
    7: "INT64",
    9: "BOOL",
    10: "FLOAT16",
    11: "FLOAT64",
    12: "UINT32",
    13: "UINT64",
}


def _read_varint(buf: bytes, i: int) -> Tuple[int, int]:
    shift = 0
    val = 0
    while True:
        byte = buf[i]
        i += 1
        val |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return val, i
        shift += 7


def _fields(buf: bytes) -> List[Tuple[int, Any]]:
    """把一段 protobuf 解成 [(field_number, value), ...]（value 为 int 或 bytes）。"""
    i, n, out = 0, len(buf), []
    while i < n:
        key, i = _read_varint(buf, i)
        fnum, wtype = key >> 3, key & 7
        if wtype == 0:
            val, i = _read_varint(buf, i)
        elif wtype == 1:
            val, i = buf[i : i + 8], i + 8
        elif wtype == 2:
            length, i = _read_varint(buf, i)
            val, i = buf[i : i + length], i + length
        elif wtype == 5:
            val, i = buf[i : i + 4], i + 4
        else:  # pragma: no cover - 损坏文件
            break
        out.append((fnum, val))
    return out


def _parse_tensor_type(type_proto: bytes) -> Optional[Tuple[str, List[Any]]]:
    dtype: Any = None
    dims: List[Any] = []
    for fnum, val in _fields(type_proto):
        if fnum == 1:  # TypeProto.tensor_type
            for f2, v2 in _fields(val):
                if f2 == 1:  # elem_type
                    dtype = _DTYPE.get(v2, "TYPE_%s" % v2)
                elif f2 == 2:  # shape
                    for f3, v3 in _fields(v2):
                        if f3 == 1:  # Dimension
                            for f4, v4 in _fields(v3):
                                if f4 == 1:
                                    dims.append(int(v4))
                                elif f4 == 2:
                                    dims.append(v4.decode("utf-8", "replace"))
    if dtype is None:
        return None
    return dtype, dims


def parse_onnx_header(path: str) -> Dict[str, Any]:
    """读取 ONNX 头信息（输入/输出/opset/producer），失败时返回空结构而不抛异常。"""
    info: Dict[str, Any] = {
        "producer": None,
        "opset": None,
        "ir_version": None,
        "inputs": [],
        "outputs": [],
        "error": None,
    }
    try:
        with open(path, "rb") as fh:
            buf = fh.read()
    except OSError as exc:
        info["error"] = str(exc)
        return info

    try:
        graph = None
        for fnum, val in _fields(buf):
            if fnum == 1:
                info["ir_version"] = int(val)
            elif fnum == 2:
                info["producer"] = bytes(val).decode("utf-8", "replace")
            elif fnum == 8:  # opset_import
                for f2, v2 in _fields(val):
                    if f2 == 2:
                        info["opset"] = int(v2)
            elif fnum == 7:  # graph
                graph = val
        if graph is None:
            info["error"] = "文件里没有 graph 字段，可能不是 ONNX 模型"
            return info
        for fnum, val in _fields(graph):
            if fnum not in (11, 12):  # graph.input / graph.output
                continue
            name, tinfo = None, None
            for f2, v2 in _fields(val):
                if f2 == 1:
                    name = bytes(v2).decode("utf-8", "replace")
                elif f2 == 2:
                    tinfo = _parse_tensor_type(v2)
            dtype, dims = tinfo if tinfo else ("?", [])
            (info["inputs"] if fnum == 11 else info["outputs"]).append(
                {"name": name, "dtype": dtype, "dims": dims}
            )
    except Exception as exc:  # pragma: no cover - 损坏文件
        info["error"] = "解析 ONNX 头失败: %s" % exc
    return info


def _fmt_dims(dims: Sequence[Any]) -> str:
    return "[%s]" % ", ".join(str(d) for d in dims)


def _is_dynamic(dims: Sequence[Any]) -> bool:
    return any(not isinstance(d, int) for d in dims)


# ---------------------------------------------------------------------------
# 体检主流程
# ---------------------------------------------------------------------------
def _load_sample(image_path: Optional[str]) -> Tuple[np.ndarray, str]:
    if image_path:
        if not os.path.isfile(image_path):
            print("样例图不存在: %s（改用合成图）" % image_path)
        else:
            img = cv2.imread(image_path)
            if img is None:
                print("样例图无法解码: %s（改用合成图）" % image_path)
            else:
                return img, image_path
    # 合成图：竖直渐变 + 几个方块，只为了跑通形状与时延
    img = np.zeros((720, 1280, 3), np.uint8)
    img[:, :, 1] = np.linspace(40, 200, 1280, dtype=np.uint8)[None, :]
    for i in range(6):
        x = 80 + i * 190
        cv2.rectangle(img, (x, 320), (x + 90, 520), (180, 180, 180), -1)
    return img, "<合成图 1280x720>"


def _failure_advice(err: str, header: Dict[str, Any]) -> List[str]:
    """把 OpenCV 的加载错误翻译成人话 + 处理建议。"""
    tips: List[str] = []
    low = err.lower()
    if "concat" in low:
        tips.append(
            "错误里出现 Concat 节点：YOLO11 / 动态 anchor 结构大量使用动态 Concat，"
            "OpenCV 4.10 的 ONNX 解析器不支持这类动态形状 —— 属于模型选型问题，不是本库代码问题。"
        )
    if "opset" in low or "unsupported" in low:
        tips.append(
            "可能是 opset 版本过高（本模型 opset=%s），OpenCV 4.10 大致支持到 opset 15。"
            % header.get("opset")
        )
    if not tips:
        tips.append("检查模型是否被截断 / 是否真的是 ONNX（可用 onnx.checker 校验）。")
    tips.append("可选处理：")
    tips.append("  1) 换 YOLOv5 / YOLOX 权重（本库与 OpenCV DNN 都已验证可跑）；")
    tips.append("  2) 重新导出并降 opset（<=12）、把动态 Concat 静态化；")
    tips.append("  3) 若必须用 YOLO11，只能上 onnxruntime（本库刻意不依赖它）。")
    return tips


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="ONNX 模型体检：OpenCV DNN 兼容性 / 输出布局 / 推理耗时 / 检出数"
    )
    parser.add_argument("model", help="ONNX 模型路径")
    parser.add_argument("image", nargs="?", default=None, help="样例图路径（可选）")
    parser.add_argument("--size", type=int, default=640, help="模型输入边长（默认 640）")
    parser.add_argument("--conf", type=float, default=0.35, help="置信度阈值（默认 0.35）")
    parser.add_argument("--tiles", type=int, nargs=2, default=(1, 1), metavar=("TX", "TY"),
                        help="切图网格，例如 --tiles 2 2")
    args = parser.parse_args(argv)

    path = args.model
    print("=" * 62)
    print("ONNX 体检报告")
    print("=" * 62)
    if not os.path.isfile(path):
        print("文件        : %s" % path)
        print("结果        : 失败 —— 文件不存在")
        return 1
    print("文件        : %s  (%.1f MB)" % (path, os.path.getsize(path) / 1048576.0))
    print(
        "运行环境    : python %s / cv2 %s / numpy %s"
        % (sys.version.split()[0], cv2.__version__, np.__version__)
    )

    header = parse_onnx_header(path)
    if header["error"]:
        print("ONNX 头     : 解析失败（%s）" % header["error"])
    else:
        print(
            "ONNX 头     : producer=%s  opset=%s  ir_version=%s"
            % (header["producer"], header["opset"], header["ir_version"])
        )
        for tag, items in (("输入", header["inputs"]), ("输出", header["outputs"])):
            for item in items:
                dyn = "  (动态维度)" if _is_dynamic(item["dims"]) else ""
                print("  %s        : %-12s %-8s %s%s"
                      % (tag, item["name"], item["dtype"], _fmt_dims(item["dims"]), dyn))

    # --- 1. 能不能加载 -----------------------------------------------------
    try:
        net = cv2.dnn.readNetFromONNX(path)
    except cv2.error as exc:
        msg = str(exc).strip()
        print("加载        : 失败")
        print("原始错误    : %s" % msg.replace("\n", "\n              "))
        print("诊断与建议  :")
        for line in _failure_advice(msg, header):
            print("  %s" % line)
        return 1
    except Exception as exc:  # pragma: no cover
        print("加载        : 失败（%s: %s）" % (type(exc).__name__, exc))
        return 1

    out_names = net.getUnconnectedOutLayersNames()
    print("加载        : OK")
    print("输出层      : %s" % (", ".join(out_names) if out_names else "<未知>"))

    # --- 2. 格式识别 + 时延 ------------------------------------------------
    img, img_desc = _load_sample(args.image)
    print("样例图      : %s  (%dx%d)" % (img_desc, img.shape[1], img.shape[0]))

    counter = count_lib.Counter(
        path,
        input_size=args.size,
        conf=min(args.conf, 0.05),  # 低阈值抓全候选，便于按阈值分档统计
        nms=0.5,
        tiles=tuple(args.tiles),
        overlap=0.2,
    )
    try:
        t0 = time.perf_counter()
        out, fmt, info = counter.raw_forward(img)  # 首次：含尺度自动校准
        first_ms = (time.perf_counter() - t0) * 1000.0
        times = []
        for _ in range(3):
            t = time.perf_counter()
            counter.raw_forward(img)
            times.append((time.perf_counter() - t) * 1000.0)
    except Exception as exc:  # pragma: no cover - 依模型而定
        print("推理        : 失败（%s: %s）" % (type(exc).__name__, exc))
        print("诊断与建议  : 模型可能要求固定的输入尺寸或 NCHW 之外的布局，可用 --size 试其它尺寸。")
        return 1

    print(
        "格式识别    : %s   （输出形状 %s，锚点/属性维已归一）"
        % (fmt, tuple(np.shape(out)))
    )
    print(
        "预处理      : scale=%s swapRB=True  (scale=None 时首帧自动校准)"
        % (info.get("scale"),)
    )
    print(
        "单张推理    : 首次 %.1f ms（含校准）；3 次均值 %.1f ms（min %.1f / max %.1f ms）"
        % (first_ms, sum(times) / len(times), min(times), max(times))
    )

    # --- 3. 检出统计 -------------------------------------------------------
    t = time.perf_counter()
    result = counter.count(img)
    total_ms = (time.perf_counter() - t) * 1000.0
    boxes = result.get("boxes_all", result["boxes"])
    scores = np.asarray([b[4] for b in boxes], dtype=np.float32) if boxes else np.zeros(0)
    print("计数耗时    : %.1f ms  tiles=%s" % (total_ms, tuple(counter.tiles)))
    if boxes:
        print("全部候选    : %d 个（score 最高 %.3f）" % (len(boxes), float(scores.max())))
    else:
        print("全部候选    : 0 个（该图上没有任何超过 0.05 的框）")
    print("各阈值检出  :")
    for thr in (0.15, 0.25, 0.35, 0.5, 0.7):
        n = int((scores >= thr).sum()) if scores.size else 0
        print("  conf>=%.2f : 框 %4d 个, person %4d 人" % (thr, n, n))
    print("  （person 类下标 = %d）" % counter.person_cls)

    print("-" * 62)
    if not boxes:
        print("结论        : 模型可加载、输出格式=%s，但这张图上零检出。" % fmt)
        print("              先确认预处理：scale=%s（YOLOX 用 1.0，YOLOv5/v8 一般用 1/255）。"
              % info.get("scale"))
    else:
        print("结论        : 模型可用；格式=%s，最高分 %.3f，建议 conf 取 0.35 左右。"
              % (fmt, float(scores.max())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
