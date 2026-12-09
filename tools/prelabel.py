#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模型预标注：跑人数检测模型，把每个检出框的中心点写成 labels/*.json 的预标点

用法:
  python tools/prelabel.py --onnx data/models/count/yolox_s.onnx
  python tools/prelabel.py --onnx data/models/count/yolox_s.onnx --split test --conf 0.35
  python tools/prelabel.py --split all --limit 5          # 小样本试跑

要点:
  - 优先 `import count_lib`（tools/count_lib.py）里的 Counter；导入失败才降级为内置
    cv2.dnn.readNetFromONNX + YOLOX 解码（够用、无第三方依赖）
  - 已存在人工标注（prelabel=false）的 JSON 一律不覆盖
  - 输出: {image, points: [[x,y]...], prelabel: true, count: N, updatedAt}
"""
import argparse
import importlib
import json
import os
import sys

from datetime import datetime

# Windows 控制台默认 GBK：统一成 UTF-8 且容错，避免中文/箭头符号打印时崩掉
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATASET = os.path.join(ROOT, "data", "attendance-dataset")
DEF_RAW = os.path.join(DATASET, "raw")
DEF_LABELS = os.path.join(DATASET, "labels")
DEF_MANIFEST = os.path.join(DATASET, "manifest.csv")
DEF_ONNX = os.path.join(ROOT, "data", "models", "count", "yolox_s.onnx")
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".bmp", ".webp")

# ---------------------------------------------------------------- 可选依赖
def _need_cv2():
    try:
        import cv2  # noqa: F401
        import numpy as np  # noqa: F401
        return cv2, np
    except Exception as e:
        print(f"[错误] 需要 cv2 + numpy：{type(e).__name__}: {e}")
        print("       本机：python -m pip install opencv-python numpy")
        return None, None

def load_count_lib():
    """尝试导入 tools/count_lib.py 的 Counter；失败返回 None（不抛异常）。"""
    for mod_name in ("count_lib", "tools.count_lib"):
        try:
            mod = importlib.import_module(mod_name)
        except Exception:
            continue
        if hasattr(mod, "Counter"):
            return mod
    return None

def build_counter(mod, onnx, conf, iou, imgsz, model_type):
    """按几种常见签名尝试构造 count_lib.Counter；都不行就返回 (None, 原因)。"""
    C = mod.Counter
    attempts = [
        # tools/count_lib.py 的真实签名：Counter(model_path, person_cls, input_size, conf, nms, ...)
        ("Counter(model_path, conf, nms, input_size)", lambda: C(model_path=onnx, conf=conf, nms=iou,
                                                                input_size=imgsz)),
        ("Counter(onnx, conf, nms, input_size)", lambda: C(onnx, conf=conf, nms=iou, input_size=imgsz)),
        ("Counter(onnx, conf=, iou=, imgsz=)", lambda: C(onnx, conf=conf, iou=iou, imgsz=imgsz)),
        ("Counter(onnx, conf=, iou=)", lambda: C(onnx, conf=conf, iou=iou)),
        ("Counter(onnx, conf_thres=, nms_thres=)", lambda: C(onnx, conf_thres=conf, nms_thres=iou)),
        ("Counter(model_path=onnx)", lambda: C(model_path=onnx)),
        ("Counter(onnx)", lambda: C(onnx)),
    ]
    last = ""
    for desc, fn in attempts:
        try:
            obj = fn()
            if obj is not None and hasattr(obj, "detect"):
                return obj, desc
            last = f"{desc} 返回对象没有 detect()"
        except Exception as e:
            last = f"{desc}: {type(e).__name__}: {e}"
    return None, last

# ---------------------------------------------------------------- 内置检测器（降级版）
class BuiltinCounter:
    """最小可用人数检测器：cv2.dnn 读 ONNX，YOLOX 解码 + NMS，输出 person 框。

    兼容三种输出：
      1) YOLOX 原始三分支 (1, 5+nc, H, W) —— stride 8/16/32
      2) 已解码 (1, N, 5+nc)（官方 export 默认 decode_in_inference=True）
      3) YOLOv8 风格 (1, 4+nc, N)（自动转置）
    """

    def __init__(self, onnx, conf=0.35, iou=0.45, imgsz=640, model_type="auto", person_only=True):
        import cv2
        import numpy as np
        self.cv2, self.np = cv2, np
        self.net = cv2.dnn.readNetFromONNX(onnx)
        self.conf, self.iou, self.imgsz = float(conf), float(iou), int(imgsz)
        self.person_only = bool(person_only)
        self.swap_rb = True     # YOLO 系列训练时是 RGB，输入必须是 RGB
        self.scale = None       # None = 首帧自动标定（1.0 还是 1/255）
        name = os.path.basename(onnx).lower()
        if model_type == "auto":
            self.model_type = "yolov8" if ("yolo11" in name or "yolov8" in name or "v8" in name) else "yolox"
        else:
            self.model_type = model_type
        self.desc = f"内置解码（{self.model_type}）"

    def load(self):
        """对齐 count_lib.Counter.load()：ONNX 已在构造时读入，这里只做存在性确认。"""
        return self

    # ---- 预处理：letterbox 到 imgsz×imgsz，记录缩放/补边
    def _letterbox(self, img):
        cv2, np = self.cv2, self.np
        h, w = img.shape[:2]
        s = min(self.imgsz / float(w), self.imgsz / float(h))
        nw, nh = max(1, int(round(w * s))), max(1, int(round(h * s)))
        # 缩小用 INTER_AREA（与 tools/count_lib.py 一致），否则 1080p 缩到 640 会出现明显偏差
        interp = cv2.INTER_AREA if s < 1 else cv2.INTER_LINEAR
        resized = cv2.resize(img, (nw, nh), interpolation=interp)
        dwf, dhf = (self.imgsz - nw) / 2.0, (self.imgsz - nh) / 2.0
        left, top = int(round(dwf - 0.1)), int(round(dhf - 0.1))
        canvas = np.full((self.imgsz, self.imgsz, 3), 114, dtype=np.uint8)
        canvas[top:top + nh, left:left + nw] = resized
        return canvas, s, left, top

    # ---- 预处理缩放系数标定（1.0 vs 1/255，不同导出各不相同）
    def _raw_peak(self, out):
        """未过滤的最大 obj*cls 分数，用于判断预处理是否喂反了。"""
        np = self.np
        arrs = list(out) if isinstance(out, (list, tuple)) else [out]
        best = 0.0
        for a in arrs:
            a = np.asarray(a, dtype=np.float32)
            while a.ndim > 2 and a.shape[0] == 1:
                a = a[0]
            if a.ndim != 2 or a.shape[1] < 5:
                continue
            if a.shape[0] < a.shape[1] and a.shape[0] <= 128:
                a = a.T
            obj = a[:, 4]
            cls = a[:, 5:] if a.shape[1] > 5 else None
            if cls is None or cls.shape[1] == 0:
                sc = obj
            elif self.person_only and cls.shape[1] >= 80:
                sc = obj * cls[:, 0]
            else:
                sc = obj * cls.max(axis=1)
            best = max(best, float(np.max(sc)))
        return best

    def _calibrate(self, canvas):
        """首帧比对两种预处理的峰值分数，锁定更合适的 scale。"""
        cv2 = self.cv2
        peaks = {}
        for sc in (1.0, 1.0 / 255.0):
            blob = cv2.dnn.blobFromImage(canvas, sc, (self.imgsz, self.imgsz),
                                         swapRB=self.swap_rb, crop=False)
            self.net.setInput(blob)
            peaks[sc] = self._raw_peak(self.net.forward())
        self.scale = 1.0 if peaks[1.0] >= peaks[1.0 / 255.0] else 1.0 / 255.0
        return self.scale

    # ---- YOLOX 网格参数
    STRIDES = (8, 16, 32)
    RAW_COORD_LIMIT = 12.0   # 前 4 列绝对值都小于它 = head 原始偏移（未解码）

    def _anchors(self):
        return sum((self.imgsz // s) * (self.imgsz // s) for s in self.STRIDES)

    def _grid_decode(self, rows):
        """YOLOX head 平铺输出（8400 行 @640）-> 输入尺度像素 cx,cy,w,h。

        很多 yolox_s.onnx 导出（含 OpenCV Zoo 版本）不做 decode_in_inference，
        前 4 列是网格偏移，必须按锚点顺序还原 stride。
        """
        np = self.np
        grids, strides = [], []
        for s in self.STRIDES:
            g = self.imgsz // s
            gx, gy = np.meshgrid(np.arange(g, dtype=np.float32), np.arange(g, dtype=np.float32))
            grids.append(np.stack((gx, gy), axis=2).reshape(-1, 2))
            strides.append(np.full((g * g,), float(s), dtype=np.float32))
        grid = np.concatenate(grids, axis=0)
        st = np.concatenate(strides, axis=0)
        out = rows.astype(np.float32).copy()
        out[:, 0] = (rows[:, 0] + grid[:, 0]) * st
        out[:, 1] = (rows[:, 1] + grid[:, 1]) * st
        out[:, 2] = np.exp(np.clip(rows[:, 2], -20.0, 20.0)) * st
        out[:, 3] = np.exp(np.clip(rows[:, 3], -20.0, 20.0)) * st
        return out

    # ---- 输出 -> [(cx, cy, w, h, score)]（输入尺度像素）
    def _decode(self, out):
        np = self.np
        arrs = list(out) if isinstance(out, (list, tuple)) else [out]
        arrs = [np.asarray(a, dtype=np.float32) for a in arrs]

        # 情况 1：YOLOX 原始三分支
        if len(arrs) == 3 and all(a.ndim == 4 for a in arrs):
            rows = []
            for a, stride in zip(arrs, (8, 16, 32)):
                a = a[0]
                if a.shape[0] < a.shape[1] and a.shape[0] < a.shape[2]:
                    a = a.transpose(1, 2, 0)  # (H,W,C)
                H, W = a.shape[0], a.shape[1]
                gy, gx = np.meshgrid(np.arange(H, dtype=np.float32),
                                     np.arange(W, dtype=np.float32), indexing="ij")
                cx = (a[..., 0] + gx) * stride
                cy = (a[..., 1] + gy) * stride
                bw = np.exp(np.clip(a[..., 2], -10, 10)) * stride
                bh = np.exp(np.clip(a[..., 3], -10, 10)) * stride
                obj = a[..., 4]
                cls = a[..., 5:] if a.shape[-1] > 5 else None
                score = self._score(obj, cls)
                keep = score >= self.conf
                for x1, y1, w1, h1, sc in zip(cx[keep], cy[keep], bw[keep], bh[keep], score[keep]):
                    rows.append((float(x1), float(y1), float(w1), float(h1), float(sc)))
            return rows

        # 情况 2/3：单张量
        a = arrs[0]
        while a.ndim > 2:
            a = a[0]
        if a.ndim != 2:
            return []
        # (C, N) 转 (N, C)：通道数远小于候选数
        if a.shape[0] < a.shape[1] and a.shape[0] <= 128 and a.shape[1] > 128:
            a = a.T
        # YOLOX 未解码的平铺 head：锚点数对得上且前 4 列是小数值 -> 网格解码
        if (self.model_type != "yolov8" and a.shape[0] == self._anchors()
                and np.isfinite(a).all() and float(np.abs(a[:, :4]).max()) <= self.RAW_COORD_LIMIT):
            a = self._grid_decode(a)
        rows = []
        for r in a:
            if r.size < 5:
                continue
            if r.size == 5:                       # [cx,cy,w,h,score]
                score = r[4]
            elif self.model_type == "yolov8":     # [cx,cy,w,h,cls...]
                cls = r[4:]
                score = cls[0] if (self.person_only and cls.size >= 80) else float(cls.max())
            else:                                 # [cx,cy,w,h,obj,cls...]
                obj, cls = r[4], r[5:]
                score = self._score(obj, cls)
            if score < self.conf:
                continue
            rows.append((float(r[0]), float(r[1]), float(r[2]), float(r[3]), float(score)))
        return rows

    def _score(self, obj, cls):
        """obj 是标量或数组；cls 是类别概率（可能为 None）。person=第 0 类。"""
        np = self.np
        if cls is None or getattr(cls, "size", 0) == 0:
            return obj if np.isscalar(obj) else obj
        if self.person_only and np.shape(cls)[-1] >= 80:
            return obj * cls[..., 0]
        return obj * np.max(cls, axis=-1)

    # ---- 对外：返回原图坐标的框 [(x1,y1,x2,y2,score)]
    def detect(self, img):
        cv2, np = self.cv2, self.np
        canvas, s, dw, dh = self._letterbox(img)
        if self.scale is None:                 # 首帧标定预处理缩放系数并缓存
            self._calibrate(canvas)
        blob = cv2.dnn.blobFromImage(canvas, self.scale, (self.imgsz, self.imgsz),
                                     swapRB=self.swap_rb, crop=False)
        self.net.setInput(blob)
        rows = self._decode(self.net.forward())
        if not rows:
            return []
        boxes_xywh, scores = [], []
        for cx, cy, w, h, sc in rows:
            if w <= 1 or h <= 1:
                continue
            boxes_xywh.append([float(cx - w / 2), float(cy - h / 2), float(w), float(h)])
            scores.append(float(sc))
        if not boxes_xywh:
            return []
        idx = cv2.dnn.NMSBoxes(boxes_xywh, scores, self.conf, self.iou)
        try:
            idx = np.array(idx).reshape(-1).tolist()
        except Exception:
            idx = list(idx)
        H, W = img.shape[:2]
        out = []
        for i in idx:
            x, y, w, h = boxes_xywh[i]
            x1 = (x - dw) / s
            y1 = (y - dh) / s
            x2 = (x + w - dw) / s
            y2 = (y + h - dh) / s
            x1, y1 = max(0.0, min(W - 1.0, x1)), max(0.0, min(H - 1.0, y1))
            x2, y2 = max(0.0, min(W - 1.0, x2)), max(0.0, min(H - 1.0, y2))
            out.append((float(x1), float(y1), float(x2), float(y2), float(scores[i])))
        return out

def normalize_boxes(result):
    """把 count_lib.Counter.detect() 的各种返回格式统一成 [(x1,y1,x2,y2,score)]。"""
    boxes = result
    if isinstance(boxes, dict):
        for k in ("boxes", "bboxes", "detections", "dets"):
            if k in boxes:
                boxes = boxes[k]
                break
    if boxes is None:
        return []
    if hasattr(boxes, "tolist"):
        boxes = boxes.tolist()
    out = []
    for b in boxes:
        if isinstance(b, dict):
            v = b.get("bbox") or b.get("box") or b.get("xyxy")
            sc = b.get("score", b.get("conf", 1.0))
            b = list(v) + [sc] if v is not None else None
            if b is None:
                continue
        b = list(b)
        if len(b) >= 5:
            out.append((float(b[0]), float(b[1]), float(b[2]), float(b[3]), float(b[4])))
        elif len(b) == 4:
            out.append((float(b[0]), float(b[1]), float(b[2]), float(b[3]), 1.0))
    return out

# ---------------------------------------------------------------- 数据集
def list_images(raw_dir):
    if not os.path.isdir(raw_dir):
        return []
    names = [n for n in os.listdir(raw_dir) if os.path.splitext(n)[1].lower() in IMAGE_EXT]
    return sorted(names)

def split_filter(names, manifest, split):
    """按 manifest 的 split 过滤；manifest 缺失时返回原列表并提示。"""
    if split == "all":
        return names, "不过滤（split=all）"
    if not os.path.isfile(manifest):
        return names, f"manifest 缺失（{manifest}），不按 split 过滤"
    import csv
    import io
    keep = set()
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            with open(manifest, "r", encoding=enc) as f:
                text = f.read()
            break
        except UnicodeDecodeError:
            continue
    else:
        return names, "manifest 编码无法识别，不按 split 过滤"
    for row in csv.DictReader(io.StringIO(text)):
        if (row.get("split") or "").strip() == split:
            keep.add((row.get("image") or "").strip())
    picked = [n for n in names if n in keep]
    return picked, f"manifest split={split}：{len(picked)} 张"

def write_label(path, image_name, points, prelabel=True):
    obj = {
        "image": image_name,
        "points": points,
        "prelabel": bool(prelabel),
        "count": len(points),
        "updatedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)
    return obj

def read_label(path):
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return None

# ---------------------------------------------------------------- 主流程
def main(argv=None):
    ap = argparse.ArgumentParser(description="人数模型预标注（写 labels/*.json，prelabel=true）")
    ap.add_argument("--onnx", default=DEF_ONNX, help=f"检测模型（默认 {DEF_ONNX}）")
    ap.add_argument("--dir", default=DEF_RAW, help=f"抓拍图目录（默认 {DEF_RAW}）")
    ap.add_argument("--labels", default=DEF_LABELS, help=f"标注输出目录（默认 {DEF_LABELS}）")
    ap.add_argument("--manifest", default=DEF_MANIFEST, help=f"数据集清单（默认 {DEF_MANIFEST}）")
    ap.add_argument("--split", default="test", choices=["test", "tune", "all"], help="只处理该 split（默认 test）")
    ap.add_argument("--conf", type=float, default=0.35, help="置信度阈值（默认 0.35）")
    ap.add_argument("--iou", type=float, default=0.45, help="NMS IoU 阈值（默认 0.45）")
    ap.add_argument("--input-size", type=int, default=640, help="网络输入边长（默认 640）")
    ap.add_argument("--model-type", default="auto", choices=["auto", "yolox", "yolov8"],
                    help="模型类型（默认按文件名自动判断）")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 张（0=全部，便于试跑）")
    ap.add_argument("--overwrite", action="store_true", help="连 prelabel=true 的旧预标也重算")
    args = ap.parse_args(argv)

    cv2, np = _need_cv2()
    if cv2 is None:
        return 2
    if not os.path.isfile(args.onnx):
        print(f"[错误] 模型不存在：{args.onnx}")
        print("       先把模型放到 data/models/count/（或传 --onnx 指定）")
        return 2

    names = list_images(args.dir)
    if not names:
        print("[提示] 目录为空，请先跑 collect_front_snaps.py")
        print(f"       图片目录：{args.dir}")
        return 0
    names, filter_note = split_filter(names, args.manifest, args.split)
    if not names:
        print(f"[提示] 按 split={args.split} 过滤后没有图片（{filter_note}）")
        return 0
    if args.limit and args.limit > 0:
        names = names[:args.limit]
    os.makedirs(args.labels, exist_ok=True)

    # 检测器
    counter, how = None, ""
    mod = load_count_lib()
    if mod is not None:
        counter, how = build_counter(mod, args.onnx, args.conf, args.iou, args.input_size, args.model_type)
        if counter is None:
            print(f"[降级] count_lib.Counter 构造失败（{how}），改用内置解码")
    else:
        print("[降级] 未找到 tools/count_lib.py，使用内置 YOLOX 解码")
    if counter is None:
        try:
            counter = BuiltinCounter(args.onnx, conf=args.conf, iou=args.iou,
                                     imgsz=args.input_size, model_type=args.model_type)
            how = counter.desc
        except Exception as e:
            msg = str(e).strip().splitlines()
            print(f"[错误] 模型加载失败：{type(e).__name__}: {msg[0] if msg else e}")
            print("       OpenCV 4.x 的 ONNX 解析不支持部分 YOLO11 / YOLOv8 导出（动态 Concat 节点）。")
            print("       换 data/models/count/yolox_s.onnx，或用 opset<=12 静态导出的模型。")
            return 2

    # count_lib 是惰性加载：构造成功后还要逼它真正读一次模型，坏 ONNX 在这里就暴露
    try:
        if hasattr(counter, "load"):
            counter.load()
    except Exception as e:
        msg = str(e).strip().splitlines()
        print(f"[错误] 模型无法加载：{type(e).__name__}: {msg[0] if msg else e}")
        print("       OpenCV 4.x 的 ONNX 解析不支持部分 YOLO11 / YOLOv8 导出（动态 Concat 节点）。")
        print("       换 data/models/count/yolox_s.onnx，或用 opset<=12 静态导出的模型。")
        return 2

    print(f"[检测器] {how} | onnx={args.onnx} | conf={args.conf} | {filter_note}")

    total = len(names)
    done = skipped = failed = 0
    points_total = 0
    for i, name in enumerate(names, 1):
        stem = os.path.splitext(name)[0]
        out_path = os.path.join(args.labels, stem + ".json")
        old = read_label(out_path)
        if old is not None and old.get("prelabel") is False and not args.overwrite:
            skipped += 1
            print(f"[{i}/{total}] {name} 跳过（已有真实人工标注）")
            continue
        img_path = os.path.join(args.dir, name)
        img = None
        try:
            with open(img_path, "rb") as f:
                raw = f.read()
            if not raw:
                print(f"[{i}/{total}] {name} 解码失败（0 字节文件，抓拍没落盘？）")
                failed += 1
                continue
            # Windows 上中文路径用 imdecode 更稳（cv2.imread 会读不到）
            img = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
        except Exception as e:
            first = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
            print(f"[{i}/{total}] {name} 读取失败：{first}")
            failed += 1
            continue
        if img is None:
            print(f"[{i}/{total}] {name} 解码失败（格式不支持）")
            failed += 1
            continue
        try:
            boxes = normalize_boxes(counter.detect(img))
        except Exception as e:
            first = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
            print(f"[{i}/{total}] {name} 检测失败：{first}")
            failed += 1
            if done == 0 and failed >= 3:
                print("[中断] 连续失败且没有一张成功，检测器大概率不可用（模型/权重/opset 问题），先排查再跑。")
                return 2
            continue
        points = [[int(round((x1 + x2) / 2.0)), int(round((y1 + y2) / 2.0))] for x1, y1, x2, y2, _ in boxes]
        write_label(out_path, name, points, prelabel=True)
        done += 1
        points_total += len(points)
        print(f"[{i}/{total}] {name} 预标 {len(points)} 点")

    print("")
    print(f"[完成] 处理 {total} 张：写入 {done} 个预标文件，跳过人工标注 {skipped} 个，失败 {failed} 个")
    if done:
        print(f"       平均 {points_total / done:.1f} 点/张，标注目录：{args.labels}")
    print("       下一步：tools/label_points.html 人工核对（保存后 prelabel 变 false）")
    return 0

if __name__ == "__main__":
    sys.exit(main())
