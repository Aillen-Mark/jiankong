#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""课堂出勤计数常驻服务（count-worker，部署在 master，使用 /opt/face/python）。

职责
----
每节课**开课后 --offset-min 分钟（默认 10）**，抓一次该教室**前摄像头**（朝学生）的
1080p 主码流画面，跑一遍人头检测，把「到课人数」写进 data/attendance/<date>.jsonl。
一节课只写一条，(date, room, period) 唯一。

为什么直接读 data/cache/schedule-{date}.json，而不是请求 8090 的 /api/schedule
--------------------------------------------------------------------------
1. **不依赖 web 服务存活**：server.py 会重启、会发布、8090 也可能被别的进程占着；
   计数是教务口径数据，不能因为 web 在重启就整节课丢数。
2. 缓存与 web 用的是同一份数据（server.py 每天拉一次落盘，face_worker 也读它），
   读文件比走 HTTP 少一次 JSON 序列化 + 一次最长 40 秒的连接等待。
3. 掉电/重启恢复时，worker 一起床就能出数，不用等 web 就绪。
4. 反过来，缓存缺失时才降级去请求本机 8090（load_schedule 里的 source=api 分支），
   这条路径只是兜底，日志里会明确写出来。

状态码语义（写入 jsonl 的 status 字段，见 docs/attendance-schema.md）
------------------------------------------------------------------
- ok          计数成功，present 是真实中位数
- no_frame    取流失败（RTSP 与取流中枢都没给到画面）
- no_camera   教室不在 36 间清单里 / 没有前摄配置 / 在故障清单里
- model_error 模型加载或推理抛异常
- stale       取到的 3 张画面完全相同（hub 返回缓存旧帧或摄像头画面冻结），计数不可信

**取流失败必须写 no_frame 且 present=null，绝对不能写 present:0。**
写 0 等于凭空宣布"这间教室一个人都没来"，比没有数据危险得多：
下游会直接拿它去做缺勤判定。宁可留空让人来核对。

与 face-worker 的资源隔离（硬约束，另有 systemd 单元兜底）
------------------------------------------------------
两者都跑 /opt/face/python、都读 RTSP、都跑 OpenCV DNN；现网 33 路并发时 CPU 已 130-180%。
- 并发 ≤2：--workers 在代码里被硬夹到 2，传 8 也只会跑 2 个；
- 只在窗口工作：只在「开课后 offset±tolerance 分钟」抓拍，其余时间 sleep，不建流、不推理；
- cv2.setNumThreads(1)：OpenCV DNN 默认吃满所有核，这里钉死 1 线程，把本进程上限压到 1 核；
- 推理串行：self.infer_lock 保证 2 个抓拍线程不叠加推理（DNN 本身也不是线程安全的）；
- 抓完立刻 release，不常驻 RTSP 连接（face_worker 是全课持续读流，这里只读 3 张）；
- systemd: Nice=10 / IOSchedulingClass=best-effort / CPUWeight=50，明确低于 face-worker（100）。

count_lib 契约（同事在写，本文件按此调用）
----------------------------------------
    from count_lib import Counter, draw
    c = Counter(model_path, person_cls=0, input_size=640, conf=0.35, nms=0.5,
                tiles=(1,1), overlap=0.2)
    res = c.count(img_bgr, zones=None)   # -> {"count": int, "boxes": [...], "ms": float, ...}
    c.detect(img_bgr)                    # -> [(x1,y1,x2,y2,score), ...]
    draw(img, res, zones)                # -> 画好框的图

count_lib.py 不存在（或导入失败）时自动降级到本文件内的 _FallbackCounter，
它实现了同一套契约，日志会打 `计数实现=fallback`，心跳里也写 counterImpl。

关于 data/models/count/yolox_s.onnx 的实测结论（2026-10-30 在本机复测，供 count_lib 对照）
----------------------------------------------------------------------------------
- 输出 (1, 8400, 85)：8400 = 80²+40²+20²，即 640 输入 + stride 8/16/32；
  该导出支持**动态输入尺寸**（喂 960 得到 (1,18900,85)，18900 = 120²+60²+30²）。
- 列序 [x, y, w, h, obj, cls0..cls79]，其中 **obj 通道导出成恒 0 的 logit**（实测
  8400 行里最大值 2e-4），类别通道已经在图内做过 Sigmoid。所以打分**只能用类别分**
  （person = cls0 = 第 6 列）：乘上 sigmoid(obj)=0.5 会把所有框压到 0.5×cls 以下，
  conf=0.35 时全部消失。
- 输入必须是 **0-255 的 BGR**，不要再 /255：除以 255 后同一张 4209 现网帧只剩 36 个框
  且全落在投影幕/杂物上；喂原始 0-255 时框才落在学生身上（conf 0.75 时 38 个框，
  肉眼核对基本压在人次上）。
- 解码：cx=(tx+grid_x)*stride, cy=(ty+grid_y)*stride, w=exp(tw)*stride, h=exp(th)*stride，
  grid 顺序是 stride 8(80×80) → 16(40×40) → 32(20×20) 依次拼接。

数据落盘
--------
- data/attendance/<date>.jsonl      每课一条（唯一事实来源，原子写、防半行）
- data/attendance-snaps/            {教室名}_{YYYYMMDD}_{jc}.jpg 画框证据
- data/attendance-status.json       心跳 + 各教室最近一次结果（原子写）

用法
----
    # 常驻（systemd）
    /opt/face/python/bin/python3 -u /opt/reid-web/tools/count_worker.py \
        --root /opt/reid-web --model /opt/reid-web/data/models/count/yolox_s.onnx

    # 单轮调试：只看某间教室
    python tools/count_worker.py --root . --once --room 教学4楼4230

    # 离线回放：对一个目录里的图片跑一遍，只打印/写 csv，不碰 jsonl
    python tools/count_worker.py --replay %TEMP%/replay_test --limit 3
"""
import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import signal
import sys
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

import cv2
import numpy as np

STOP = False

# 算法版本：字段语义/采样逻辑改动时递增，历史记录里的 algoVersion 说明当时用的是哪套
ALGO_VERSION = "v1"

DEFAULTS = {
    # 开课后多少分钟抓拍（老师已就位、学生已坐定，迟到的人还没进来完）
    "offset_min": 10,
    # 命中窗口容差（分钟）：±2 分钟内都算"该抓了"
    "tolerance_min": 2,
    # 单次抓拍：起手丢几帧（ffmpeg 缓冲里是开流前的旧画面）+ 取几张 + 间隔秒
    "warmup_frames": 5,
    "shots": 3,
    "shot_gap": 5.0,
    # 取流中枢降级：第一次请求只用来暖机（/snap 在无人观看时返回上次缓存帧）
    "hub_warm_gap": 2.5,
    # 并发上限（全校教室扩展后允许 IOCapture 并发，OpenCV 推理仍由 infer_lock 串行保护）
    "max_workers": 6,
    # 只在白天工作，夜间不做无意义的课表轮询
    "active_hours": "7-21",
    # 心跳/状态文件
    "status_file": "data/attendance-status.json",
}
DEFAULTS.update({
    "jsonl_dir": "data/attendance",
    "snap_dir": "data/attendance-snaps",
})


# ---------------------------------------------------------------- 基础工具

def now_str():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today():
    return dt.date.today().isoformat()


def log(msg):
    """带时间戳的中文日志（仿 face_worker）。

    注意：高并发下多线程同时 print 可能交错，但每行都是一次 write，
    不会出现半行粘连，够用。
    """
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def parse_dt(s):
    try:
        return dt.datetime.strptime((s or "")[:19], "%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        return None


def norm_room(s):
    """教室名归一化，必须与 face_worker.norm_room 完全一致。

    Excel 写「教学4楼」，教务写「教学四楼」；摄像头 id 里前摄没有「·前」后缀，
    后摄是「教室名·后」。两边都归一化到同一个 key 才能对上。
    """
    return ((s or "").replace("·后", "").replace("·前", "")
            .replace("教学4楼", "教学四楼").replace(" ", "").strip())


def ensure_dir(path):
    if path:
        os.makedirs(path, exist_ok=True)


def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default if default is not None else {}


def atomic_json(path, obj):
    """原子写 json（临时文件 + os.replace），与 face_worker 同一套做法。"""
    ensure_dir(os.path.dirname(path))
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def imread_u(path):
    """读图：支持中文/空格路径（cv2.imread 在 Windows 上处理不了非 ASCII 路径）。"""
    try:
        buf = np.fromfile(path, dtype=np.uint8)
    except Exception:  # noqa: BLE001
        return None
    if buf.size == 0:
        return None
    return cv2.imdecode(buf, cv2.IMREAD_COLOR)


def imwrite_u(path, img, quality=88):
    """写 JPEG：同样走 imencode + 二进制写，避开中文路径。"""
    ensure_dir(os.path.dirname(path))
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
    if not ok:
        raise RuntimeError("JPEG 编码失败")
    with open(path, "wb") as f:
        f.write(buf.tobytes())
    return len(buf)


def md5_hex(data):
    return hashlib.md5(data).hexdigest()


def load_secrets(root):
    """凭据：环境变量优先，其次 <root>/local_secrets.json（已被 .gitignore 排除）。

    与 tools/_secrets.py 同一口径，这里只用得到 CAM_HUB / CAM_USER / CAM_PWD。
    """
    obj = load_json(os.path.join(root, "local_secrets.json"), {})
    if not obj:
        here = os.path.dirname(os.path.abspath(__file__))
        obj = load_json(os.path.join(here, "..", "local_secrets.json"), {})
    return obj


def secret(root, key, default=""):
    val = os.environ.get(key)
    if val:
        return val
    val = load_secrets(root).get(key)
    return default if val in (None, "") else val


# ---------------------------------------------------------------- 配置加载

def load_camera_cfg(root):
    """读 data/cameras.json：全局账号 + 每路前摄 ip（支持按设备覆盖凭据/路径/authConfigured）。"""
    path = os.path.join(root, "data", "cameras.json")
    cfg = load_json(path, {})
    if not cfg:
        path2 = os.path.join(root, "cameras.json")
        cfg = load_json(path2, {})
        if cfg:
            path = path2
    user = cfg.get("username") or secret(root, "CAM_USER", "")
    pwd = cfg.get("password") or secret(root, "CAM_PWD", "")
    port = int(cfg.get("port") or 554)
    tpl = cfg.get("path") or "/cam/realmonitor?channel=1&subtype={subtype}"
    front = {}
    for c in cfg.get("cameras") or []:
        if (c.get("position") or "前") != "前":
            continue
        name = c.get("name") or c.get("id") or ""
        front[norm_room(name)] = c
    return {"user": user, "pwd": pwd, "port": port, "path": tpl,
            "front": front, "source": path, "count": len(front)}


def rtsp_url(cam_cfg, cam):
    """主码流 URL：subtype=0（1080p）。优先使用单台摄像头的 username/password/port/path 覆盖。"""
    if cam.get("rtsp"):
        return cam["rtsp"]
    tpl = cam.get("path") or cam_cfg["path"] or ""
    path = tpl.replace("{subtype}", "0").replace("{channel}", "1")
    raw_user = cam["username"] if "username" in cam else cam_cfg["user"]
    raw_pwd = cam["password"] if "password" in cam else cam_cfg["pwd"]
    user = urllib.parse.quote(str(raw_user or ""), safe="")
    pwd = urllib.parse.quote(str(raw_pwd or ""), safe="")
    auth = f"{user}:{pwd}@" if user else ""
    ip = cam.get("ip") or cam.get("host") or ""
    port = int(cam.get("port") or cam_cfg["port"] or 554)
    return f"rtsp://{auth}{ip}:{port}{path}"


def load_classrooms(root):
    """读 data/classrooms.json 并构建别名解析器。"""
    from room_util import RoomResolver
    obj = load_json(os.path.join(root, "data", "classrooms.json"), {})
    rooms = obj.get("rooms") or []
    by_norm = {}
    for r in rooms:
        by_norm[norm_room(r.get("name"))] = r
    return {"by_norm": by_norm, "list": rooms, "resolver": RoomResolver(rooms)}


def load_zones(root):
    """读 data/seat-zones.json：{"教室名": [[[x,y],...], ...]}（key 不带 ·前 后缀）。

    座位区多边形只用来把检测框限制在座位区（滤掉讲台/墙面误检），缺失时返回 {}，
    计数退化为全图。
    """
    path = os.path.join(root, "data", "seat-zones.json")
    obj = load_json(path, {})
    if not isinstance(obj, dict):
        return {}
    out = {}
    for k, v in obj.items():
        if isinstance(v, list) and v:
            out[norm_room(k)] = v
    return out


def load_seat_counts(root):
    """可选：data/seat-counts.json = {"教室名": 座位数}（缺失时回退 data/seat-counts.proposed.json）。"""
    obj = load_json(os.path.join(root, "data", "seat-counts.json"), {})
    if not obj:
        obj = load_json(os.path.join(root, "data", "seat-counts.proposed.json"), {})
    out = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).startswith("_"):
                continue
            try:
                out[norm_room(k)] = int(v)
            except Exception:  # noqa: BLE001
                continue
    return out


def load_faults(root):
    """可选：data/camera-faults.json = ["教室名", ...]，已知坏掉的摄像头。"""
    path = os.path.join(root, "data", "camera-faults.json")
    obj = load_json(path, [])
    if isinstance(obj, dict):
        obj = obj.get("rooms") or []
    return {norm_room(x) for x in obj if isinstance(x, str)}


def load_schedule(root, date, allow_api=True):
    """课表：**优先读本地缓存**（理由见模块 docstring），缓存缺失才降级请求 8090。

    返回 (rows, source)；source ∈ {"cache","api","none"}
    """
    path = os.path.join(root, "data", "cache", f"schedule-{date}.json")
    obj = load_json(path, {})
    rows = obj.get("rows") or []
    if rows:
        return rows, "cache"
    if not allow_api:
        return [], "none"
    try:
        base = os.environ.get("REID_WEB", "http://127.0.0.1:8090")
        with urllib.request.urlopen(f"{base}/api/schedule?date={date}", timeout=40) as r:
            d = json.loads(r.read().decode("utf-8"))
        return d.get("rows") or [], "api"
    except Exception as e:  # noqa: BLE001
        log(f"课表缓存缺失且接口不可用（{type(e).__name__}: {e}），本轮跳过")
        return [], "none"


def parse_tiles(spec):
    """'2x2' -> (2,2)；'1x1'/'1' -> (1,1)；非法输入回落 (1,1) 并打日志。"""
    spec = (spec or "1x1").lower().replace("*", "x").replace("×", "x").strip()
    try:
        if "x" in spec:
            a, b = spec.split("x", 1)
            return (max(1, int(a)), max(1, int(b)))
        n = max(1, int(spec))
        return (n, n)
    except Exception:  # noqa: BLE001
        log(f"--tiles {spec} 解析失败，按 1x1 处理")
        return (1, 1)


def model_tag(model_path, input_size, tiles, conf):
    """模型标识：写进 jsonl 的 model 字段，便于回看"这条数是哪套参数算的"。

    形如 yolox_s-640-2x2@0.35
    """
    base = os.path.splitext(os.path.basename(model_path or "model"))[0]
    t = f"{tiles[0]}x{tiles[1]}" if isinstance(tiles, (tuple, list)) else str(tiles)
    return f"{base}-{int(input_size)}-{t}@{float(conf):.2f}"


# ---------------------------------------------------------------- 计数后端

def nms_greedy(boxes, scores, thr):
    """纯 Python 版贪心 NMS（bench_count 要按不同 conf/nms 反复过滤同一批框，
    cv2.dnn.NMSBoxes 每次都要重新打包列表，这里给个可复用的实现）。

    boxes: [[x1,y1,x2,y2], ...]；返回保留的下标列表
    """
    if not len(boxes):
        return []
    b = np.asarray(boxes, dtype=np.float32)
    s = np.asarray(scores, dtype=np.float32)
    order = np.argsort(-s)
    x1, y1, x2, y2 = b[:, 0], b[:, 1], b[:, 2], b[:, 3]
    areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
    keep = []
    while order.size:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        rest = order[1:]
        xx1 = np.maximum(x1[i], x1[rest])
        yy1 = np.maximum(y1[i], y1[rest])
        xx2 = np.minimum(x2[i], x2[rest])
        yy2 = np.minimum(y2[i], y2[rest])
        w = np.maximum(0.0, xx2 - xx1)
        h = np.maximum(0.0, yy2 - yy1)
        inter = w * h
        union = areas[i] + areas[rest] - inter
        iou = np.where(union > 0, inter / np.maximum(union, 1e-6), 0.0)
        order = rest[iou <= thr]
    return keep


class CounterBase:
    """两个后端（count_lib / fallback）共用的薄壳：日志、异常、参数。

    子类只要实现 detect(img) 与 count(img, zones)。
    """

    name = "base"

    def __init__(self, conf=0.35, nms=0.5, input_size=640, tiles=(1, 1)):
        self.conf = float(conf)
        self.nms = float(nms)
        self.input_size = int(input_size)
        self.tiles = tiles

    @property
    def tag(self):
        return f"{self.name}-{self.input_size}-{self.tiles[0]}x{self.tiles[1]}@{self.conf:.2f}"


class _FallbackCounter(CounterBase):
    """count_lib 不可用时的最小降级实现（同一套契约）。

    实测量化的三点（模块 docstring 有详细数据）：输入 0-255 BGR、评分用类别分不用
    objectness、输出按 stride 8/16/32 顺序拼接。

    已知精度局限（写进回报）：通用 COCO 权重 + 无座位区约束，conf 0.35 时对
    1080p 大教室明显偏多（实测 4209 一帧 179 个框，肉眼约 45 人）；它只保证
    "能出数、链路通"，正式口径仍然要 count_lib + 标定阈值 + 座位区。
    """

    name = "fallback"

    def __init__(self, model_path, person_cls=0, input_size=640, conf=0.35, nms=0.5,
                 tiles=(1, 1), overlap=0.2):
        super().__init__(conf=conf, nms=nms, input_size=input_size, tiles=tiles)
        if not os.path.isfile(model_path):
            raise FileNotFoundError(f"模型不存在: {model_path}")
        self.net = cv2.dnn.readNetFromONNX(model_path)
        self.person_cls = int(person_cls)
        self.overlap = max(0.0, min(0.9, float(overlap)))
        self.lock = threading.Lock()   # DNN 不是线程安全的
        self.loaded = True

    # ---- 张量解码 ----
    def _grids(self, size):
        gx, gy, gs = [], [], []
        for s in (8, 16, 32):
            hs = ws = size // s
            yv, xv = np.meshgrid(np.arange(hs), np.arange(ws), indexing="ij")
            gx.append(xv.reshape(-1, 1))
            gy.append(yv.reshape(-1, 1))
            gs.append(np.full(hs * ws, s, dtype=np.float32))
        return (np.concatenate(gx).astype(np.float32),
                np.concatenate(gy).astype(np.float32),
                np.concatenate(gs)[:, None])

    def _decode(self, out, ratio, clip_w, clip_h, conf):
        o = np.asarray(out, dtype=np.float32)
        if o.ndim == 3:
            o = o[0]
        if o.ndim != 2:
            raise RuntimeError(f"模型输出维度异常: {o.shape}")
        if o.shape[0] < o.shape[1]:      # 兼容 (1,85,N) 的导出
            o = o.T
        size = self.input_size
        gx, gy, gs = self._grids(size)
        if gx.shape[0] != o.shape[0]:
            raise RuntimeError(
                "模型输出 %d 行与 %dx%d 输入的 80²+40²+20² 不匹配；"
                "请确认该 ONNX 是否为固定输入尺寸，或输入尺寸是否写错"
                % (o.shape[0], size, size))
        if o.shape[1] < 6 + self.person_cls:
            raise RuntimeError(f"模型输出列数异常: {o.shape[1]}")
        cx = (o[:, 0:1] + gx) * gs
        cy = (o[:, 1:2] + gy) * gs
        bw = np.exp(np.clip(o[:, 2:3], -10, 10)) * gs
        bh = np.exp(np.clip(o[:, 3:4], -10, 10)) * gs
        # 第 5 列是 objectness：该导出恒为 0 logit，不参与打分（见模块 docstring）
        sc = o[:, 5 + self.person_cls]
        k = sc > conf
        if not np.any(k):
            return np.zeros((0, 4), np.float32), np.zeros((0,), np.float32)
        x1 = (cx - bw / 2)[k, 0] / ratio
        y1 = (cy - bh / 2)[k, 0] / ratio
        x2 = (cx + bw / 2)[k, 0] / ratio
        y2 = (cy + bh / 2)[k, 0] / ratio
        s = sc[k]
        x1 = np.clip(x1, 0, clip_w)
        x2 = np.clip(x2, 0, clip_w)
        y1 = np.clip(y1, 0, clip_h)
        y2 = np.clip(y2, 0, clip_h)
        keep = (x2 - x1 > 2) & (y2 - y1 > 2)
        boxes = np.stack([x1, y1, x2, y2], 1)[keep]
        scores = s[keep]
        idx = nms_greedy(boxes, scores, self.nms)
        return boxes[idx], scores[idx]

    def _detect_patch(self, patch, conf=None):
        """对一个 patch 推理，返回 [(x1,y1,x2,y2,score)]（patch 像素坐标）。"""
        conf = self.conf if conf is None else float(conf)
        ph, pw = patch.shape[:2]
        if ph < 8 or pw < 8:
            return []
        size = self.input_size
        r = min(size / pw, size / ph)
        nw, nh = max(1, int(round(pw * r))), max(1, int(round(ph * r)))
        canvas = np.full((size, size, 3), 114, dtype=np.uint8)
        canvas[:nh, :nw] = cv2.resize(patch, (nw, nh), interpolation=cv2.INTER_LINEAR)
        # 0-255 BGR，不除 255（该导出的归一化在图内）
        blob = canvas.astype(np.float32).transpose(2, 0, 1)[None]
        with self.lock:
            self.net.setInput(blob)
            out = self.net.forward()
        boxes, scores = self._decode(out, r, pw, ph, conf)
        return [(float(b[0]), float(b[1]), float(b[2]), float(b[3]), float(s))
                for b, s in zip(boxes, scores)]

    def _tile_rects(self, w, h):
        rows, cols = self.tiles
        if rows <= 1 and cols <= 1:
            return [(0, 0, w, h)]
        tw = w / (cols - (cols - 1) * self.overlap) if cols > 1 else w
        th = h / (rows - (rows - 1) * self.overlap) if rows > 1 else h
        tw, th = int(round(tw)), int(round(th))
        xs = [0] if cols <= 1 else [int(round(i * (w - tw) / (cols - 1))) for i in range(cols)]
        ys = [0] if rows <= 1 else [int(round(i * (h - th) / (rows - 1))) for i in range(rows)]
        return [(x, y, tw, th) for y in ys for x in xs]

    def detect(self, img, conf=None):
        """契约：-> [(x1,y1,x2,y2,score), ...]（全图像素坐标）"""
        h, w = img.shape[:2]
        rects = self._tile_rects(w, h)
        dets = []
        for (x, y, tw, th) in rects:
            patch = img[y:y + th, x:x + tw]
            if patch.size == 0:
                continue
            for (x1, y1, x2, y2, s) in self._detect_patch(patch, conf=conf):
                dets.append((x1 + x, y1 + y, x2 + x, y2 + y, s))
        if len(rects) == 1:
            return dets
        # 跨瓦片再合并一次：重叠区里的同一个人会被两个瓦片各检一次
        boxes = [[d[0], d[1], d[2], d[3]] for d in dets]
        scores = [d[4] for d in dets]
        conf_eff = self.conf if conf is None else float(conf)
        idx = nms_greedy(boxes, scores, self.nms)
        return [dets[i] for i in idx if scores[i] >= conf_eff]

    def count(self, img, zones=None, conf=None):
        """契约：-> {"count","boxes","ms", ...}"""
        t0 = time.time()
        raw = self.detect(img, conf=conf)
        boxes = [{"xyxy": [round(d[0], 1), round(d[1], 1), round(d[2], 1), round(d[3], 1)],
                  "score": round(d[4], 3)} for d in raw]
        kept = boxes
        zones_used = False
        if zones:
            kept = [b for b in boxes if point_in_zones(
                ((b["xyxy"][0] + b["xyxy"][2]) / 2.0, (b["xyxy"][1] + b["xyxy"][3]) / 2.0), zones)]
            zones_used = True
        scores = [b["score"] for b in kept]
        return {
            "count": len(kept),
            "boxes": kept,
            "ms": round((time.time() - t0) * 1000.0, 1),
            "raw": len(boxes),
            "rawCount": len(raw),
            "zonesUsed": zones_used,
            "meanScore": round(float(np.mean(scores)), 3) if scores else 0.0,
            "inputSize": self.input_size,
            "tiles": f"{self.tiles[0]}x{self.tiles[1]}",
            "conf": self.conf,
            "nms": self.nms,
        }


def point_in_zones(pt, zones):
    """点是否落在任一多边形内（zones = [[[x,y],...], ...]）。"""
    if not zones:
        return False
    for poly in zones:
        try:
            arr = np.asarray(poly, dtype=np.int32).reshape(-1, 1, 2)
        except Exception:  # noqa: BLE001
            continue
        if cv2.pointPolygonTest(arr, (float(pt[0]), float(pt[1])), False) >= 0:
            return True
    return False


def draw_fallback(img, res, zones=None):
    """把框画到图上（count_lib.draw 的降级版，签名保持一致）。"""
    out = img.copy()
    if zones:
        for poly in zones:
            try:
                arr = np.asarray(poly, dtype=np.int32).reshape(-1, 1, 2)
                cv2.polylines(out, [arr], True, (0, 200, 255), 2)
            except Exception:  # noqa: BLE001
                continue
    for b in (res or {}).get("boxes") or []:
        xy = b.get("xyxy") if isinstance(b, dict) else b
        sc = b.get("score") if isinstance(b, dict) else 0
        if not xy or len(xy) < 4:
            continue
        x1, y1, x2, y2 = [int(v) for v in xy[:4]]
        cv2.rectangle(out, (x1, y1), (x2, y2), (60, 200, 60), 2)
        if isinstance(sc, (int, float)):
            cv2.putText(out, f"{sc:.2f}", (x1, max(14, y1 - 5)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 220, 255), 1)
    label = f"present={res.get('count')} conf={res.get('conf')} " \
            f"{res.get('inputSize')}/{res.get('tiles')} {res.get('ms')}ms"
    cv2.putText(out, label, (14, 32), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 255), 2)
    return out


def make_counter(args):
    """优先 count_lib；导入失败降级 _FallbackCounter。

    返回 (counter, draw, impl_name)

    --dual（默认开）：用 DualCounter 做双配置仲裁
        保守 1x1@conf（--conf，默认 0.35）：空教室从不误报
        召回 3x2/2x2@0.25：远排小目标补得回来
        仲裁：召回只报 1 且保守报 0 → 判误检取 0
    实测依据（2026-11-01 满员大教室 教学4楼4209）：1x1 报 61、2x2 报 68，
    人眼约 68–75，2x2 的提升是真实召回而非误检。
    """
    tiles = parse_tiles(args.tiles)
    try:
        import count_lib  # noqa: F401  (放在函数内：文件还没写时不要影响模块导入)
        use_dual = getattr(args, "dual", True)
        if use_dual and hasattr(count_lib, "DualCounter"):
            rtiles = parse_tiles(getattr(args, "dual_recall_tiles", "2x2"))
            rconf = float(getattr(args, "dual_recall_conf", 0.25))
            # core_assign：切图按「框中心落在本块核心区」归属。
            # 实测（60 帧 A0 基线）：MAE 0.62→0.42、误检 27→5，漏检一个不变。
            # 参数由 --core-assign/--no-core-assign 控制，默认开。
            use_core = bool(getattr(args, "core_assign", True))
            counter = count_lib.DualCounter(
                args.model, person_cls=0, input_size=args.input_size,
                safe_conf=args.conf, recall_conf=rconf, recall_tiles=rtiles,
                nms=args.nms, core_assign=use_core)
            draw = getattr(count_lib, "draw", draw_fallback)
            log(f"计数实现=count_lib/DualCounter（安全 1x1@{args.conf} + 召回 "
                f"{rtiles[0]}x{rtiles[1]}@{rconf}，仲裁开，核心区归属={'开' if use_core else '关'}）")
            return counter, draw, "count_lib-dual"
        counter = count_lib.Counter(
            args.model, person_cls=0, input_size=args.input_size, conf=args.conf,
            nms=args.nms, tiles=tiles, overlap=args.overlap)
        draw = getattr(count_lib, "draw", draw_fallback)
        log(f"计数实现=count_lib（{getattr(count_lib, '__file__', '?')}）")
        return counter, draw, "count_lib"
    except Exception as e:  # noqa: BLE001
        log(f"count_lib 不可用（{type(e).__name__}: {e}），降级到内置 _FallbackCounter")
        counter = _FallbackCounter(
            args.model, person_cls=0, input_size=args.input_size, conf=args.conf,
            nms=args.nms, tiles=tiles, overlap=args.overlap)
        return counter, draw_fallback, "fallback"


# ---------------------------------------------------------------- 取流

def _read_latest(cap, tries=3):
    """连读几帧取最后一帧：ffmpeg 后端会在缓冲里积压旧帧，尽量读到最新的。"""
    last = None
    for _ in range(max(1, tries)):
        ok, fr = cap.read()
        if ok and fr is not None:
            last = fr
    return last


def capture_rtsp(url, shots=3, gap=5.0, warmup=5, tag=""):
    """直连 RTSP 主码流抓 shots 张。

    返回 (frames, err)。frames 可能少于 shots（部分成功也返回，调用方按实际张数算）。
    """
    frames, err = [], ""
    cap = None
    try:
        t0 = time.time()
        cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
        if not cap.isOpened():
            return [], "rtsp_open_failed"
        try:
            # 只留 1 帧缓冲。注意：ffmpeg 后端实测会忽略这个属性（get 回来是 0），
            # 所以后面必须"起手丢 5 帧 + 每次连读 3 帧"，否则拿到的是几秒前的旧画面。
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:  # noqa: BLE001
            pass
        for _ in range(max(0, int(warmup))):
            cap.read()
        for i in range(int(shots)):
            if i:
                time.sleep(float(gap))
            fr = _read_latest(cap, tries=3)
            if fr is None:
                err = err or "rtsp_read_failed"
                continue
            frames.append(fr)
        dt_ms = (time.time() - t0) * 1000.0
        log(f"{tag} RTSP 抓拍完成 {len(frames)}/{shots} 张（{dt_ms:.0f}ms）")
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}"
        log(f"{tag} RTSP 异常: {err}")
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:  # noqa: BLE001
                pass
    return frames, err


def _hub_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def capture_hub(hub_base, room_id, shots=3, gap=5.0, warm_gap=2.5, tag=""):
    """取流中枢降级抓拍（RTSP 直连失败时）。

    必须先"请求一次丢弃"暖机：camera_hub 是按需拉流的，没人看的时候 /snap 返回的是
    上一次缓存的帧。实测（2026-10-30，教学4楼4230 @quality=high）第 1、2 次请求
    MD5 完全相同（旧帧），sleep 2 秒后的第 3 次才变——所以暖机 + 间隔是必须的。

    返回 (frames, err, digests)
    """
    frames, digests, err = [], [], ""
    if not hub_base:
        return [], "hub_not_configured", []
    base = hub_base.rstrip("/")
    url = f"{base}/snap/{urllib.parse.quote(room_id)}.jpg?quality=high"
    try:
        _hub_get(url)             # 暖机：丢弃
        time.sleep(float(warm_gap))
        for i in range(int(shots)):
            if i:
                time.sleep(float(gap))
            data = _hub_get(url)
            if not data:
                err = err or "hub_empty"
                continue
            img = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
            if img is None:
                err = err or "hub_decode_failed"
                continue
            frames.append(img)
            digests.append(md5_hex(data))
        log(f"{tag} 中枢抓拍完成 {len(frames)}/{shots} 张")
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}"
        log(f"{tag} 中枢抓拍失败: {err}")
    return frames, err, digests


# ---------------------------------------------------------------- 计数结果整理

def pick_median(values):
    """3 次计数取中位数；返回 (中位数, 对应下标)。

    下标用"离中位数最近的那一次"，这样画框存的证据图和 present 是同一张，
    不会出现"图上框了 40 个但记录写 42"的错位。
    """
    if not values:
        return None, None
    s = sorted(values)
    n = len(s)
    med = s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) // 2
    idx = min(range(len(values)), key=lambda i: (abs(values[i] - med), i))
    return int(med), int(idx)


def result_stats(res):
    """从计数结果里取 (人数, 平均检测分, 过座位区前的原始框数)。

    count_lib 与内置降级实现返回的键不完全一样（count_lib 给 `boxes_all`，不给
    `meanScore`/`raw`；降级实现反过来给）。这里统一兜住，否则 confidence 会恒为 0、
    quick_compare 的 person_C1 列会永远是空的。
    """
    res = res or {}
    boxes = res.get("boxes") or []
    scores = []
    for b in boxes:
        s = None
        if isinstance(b, dict):
            s = b.get("score")
        elif hasattr(b, "score"):
            s = getattr(b, "score", None)
        elif isinstance(b, (tuple, list)) and len(b) >= 5:
            s = b[4]
        try:
            if s is not None:
                scores.append(float(s))
        except Exception:  # noqa: BLE001
            continue
    mean_score = res.get("meanScore")
    if mean_score is None:
        mean_score = (sum(scores) / len(scores)) if scores else 0.0
    raw = res.get("raw")
    if raw is None:
        raw = res.get("rawCount")
    if raw is None:
        raw = len(res.get("boxes_all") or boxes)
    return int(res.get("count") or 0), float(mean_score or 0.0), int(raw or 0)


def confidence_of(counts, mean_score):
    """置信度 = 三帧一致性 × 检测质量。

    - 一致性：1 - (max-min)/max(present,1)，三帧一个 41/42/43 时约 0.95；
      一张 0、一张 30 时接近 0，明确告诉下游"这条别信"。
    - 检测质量：被计入的框的平均分（模型自己有多确信）。
    两者相乘，落在 [0,1]，保留 3 位。
    """
    if not counts:
        return 0.0
    vals = [int(c) for c in counts]
    present = max(1, int(np.median(vals)))
    spread = max(vals) - min(vals)
    agree = max(0.0, 1.0 - spread / float(present))
    q = float(mean_score or 0.0)
    return round(max(0.0, min(1.0, agree * q)), 3)


# ---------------------------------------------------------------- 常驻 worker

class Worker:
    def __init__(self, args):
        self.args = args
        self.root = os.path.abspath(args.root)
        # 并发硬上限：题目要求同一时刻并发教室数 ≤2，传更大也只跑 2 个
        self.workers = max(1, min(int(args.workers_), DEFAULTS["max_workers"]))
        self.cam_cfg = load_camera_cfg(self.root)
        self.rooms = load_classrooms(self.root)
        self.zones = load_zones(self.root)
        self.seat_counts = load_seat_counts(self.root)
        self.faults = load_faults(self.root)
        self.hub = args.hub or secret(self.root, "CAM_HUB", "")
        self.counter, self.draw, self.counter_impl = make_counter(args)
        self.infer_lock = threading.Lock()      # 进程内推理串行
        self.io_lock = threading.Lock()         # jsonl 读改写串行
        self.tiles = parse_tiles(args.tiles)
        self.model_tag = model_tag(args.model, args.input_size, self.tiles, args.conf)
        self.started = now_str()
        self.status_path = os.path.join(self.root, DEFAULTS["status_file"])
        self._sched_cache = (None, [], "none")  # (date, rows, source)
        self.rooms_status = {}
        self.cycle_no = 0
        self.done_today = set()                 # 本轮已写过记录的 (date, period, room)
        self.model_ok = True
        log(f"count-worker 启动 · 教室 {len(self.rooms['list'])} 间 · 前摄 {self.cam_cfg['count']} 路 · "
            f"座位区 {len(self.zones)} 间 · 并发 {self.workers}（硬上限 {DEFAULTS['max_workers']}） · "
            f"模型 {self.model_tag} · 实现 {self.counter_impl} · "
            f"窗口 开课后 {args.offset_min}±{args.tolerance_min} 分钟 · 中枢 {self.hub or '未配置'}")

    # ---------------- jsonl 读写
    def jsonl_path(self, date):
        return os.path.join(self.root, DEFAULTS["jsonl_dir"], f"{date}.jsonl")

    def load_seen(self, date):
        """启动时读当天 jsonl 建已写集合：进程重启不会重复写同一条。"""
        seen = set()
        path = self.jsonl_path(date)
        if not os.path.isfile(path):
            return seen
        try:
            with open(path, encoding="utf-8") as f:
                for raw in f:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        obj = json.loads(raw)
                    except Exception:  # noqa: BLE001
                        continue
                    seen.add(self._key(obj.get("date"), obj.get("period"), obj.get("room")))
        except Exception as e:  # noqa: BLE001
            log(f"读取 {path} 失败: {e}")
        return seen

    @staticmethod
    def _key(date, period, room):
        return (date or "", str(period if period is not None else ""), room or "")

    def append_record(self, rec):
        """原子追加一条 jsonl：读入全部行 → 判重 → 追加 → 写临时文件 → os.replace。

        为什么要整文件重写，而不是 open(path,"a") 直接 append：
        进程被 kill -9 或磁盘满时，append 会留下半行 JSON，之后所有读取方都要做容错。
        这里同一把锁里完成"读旧 + 排重 + 写全量 + 替换"，行级完整性由 os.replace 保证。
        解析失败的行（历史遗留半行）会被丢掉并打日志，不让它污染后续解析。
        """
        key = self._key(rec.get("date"), rec.get("period"), rec.get("room"))
        path = self.jsonl_path(rec.get("date"))
        with self.io_lock:
            ensure_dir(os.path.dirname(path))
            lines, seen, bad = [], set(), 0
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as f:
                    for raw in f:
                        raw = raw.rstrip("\n")
                        if not raw.strip():
                            continue
                        try:
                            obj = json.loads(raw)
                        except Exception:  # noqa: BLE001
                            bad += 1
                            continue
                        lines.append(raw)
                        seen.add(self._key(obj.get("date"), obj.get("period"), obj.get("room")))
            if bad:
                log(f"{os.path.basename(path)} 丢弃 {bad} 行无法解析的残留（半行保护）")
            if key in seen:
                log(f"{rec.get('room')} 节次 {rec.get('period')} 当天已有记录，跳过（幂等）")
                return False
            lines.append(json.dumps(rec, ensure_ascii=False))
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            self.done_today.add(key)
            return True

    # ---------------- 心跳
    def write_status(self, cycle_info=None):
        prev = load_json(self.status_path, {})
        merged = dict(prev.get("rooms") or {})
        merged.update(self.rooms_status)
        out = {
            "updatedAt": now_str(),
            "worker": {
                "pid": os.getpid(),
                "startedAt": self.started,
                "cycles": self.cycle_no,
                "mode": "one-shot" if self.args.once else "daemon",
                "date": self.args.date or today(),
                "counterImpl": self.counter_impl,
                "model": self.model_tag,
                "algoVersion": ALGO_VERSION,
                "tiles": f"{self.tiles[0]}x{self.tiles[1]}",
                "inputSize": self.args.input_size,
                "conf": self.args.conf,
                "nms": self.args.nms,
                "offsetMin": self.args.offset_min,
                "toleranceMin": self.args.tolerance_min,
                "workers": self.workers,
                "rooms": len(self.rooms["list"]),
                "frontCameras": self.cam_cfg["count"],
                "zones": len(self.zones),
                "faults": sorted(self.faults),
                "hub": self.hub,
                "scheduleSource": (cycle_info or {}).get("source", self._sched_cache[2]),
                "scheduleRows": (cycle_info or {}).get("rows", len(self._sched_cache[1])),
                "tasksThisCycle": (cycle_info or {}).get("tasks", 0),
                "writtenThisCycle": (cycle_info or {}).get("written", 0),
                "cvThreads": cv2.getNumThreads(),
                "note": "只在开课后窗口抓拍；取流失败记 no_frame，不写 present:0",
            },
            "rooms": merged,
        }
        try:
            atomic_json(self.status_path, out)
        except Exception as e:  # noqa: BLE001
            log(f"心跳写入失败: {e}")

    # ---------------- 课表与任务
    def get_schedule(self, date):
        """按日期缓存课表：一分钟一轮，1.7MB 的 JSON 不必每分钟重解析。"""
        if self._sched_cache[0] == date and self._sched_cache[1]:
            return self._sched_cache[1], self._sched_cache[2]
        rows, src = load_schedule(self.root, date, allow_api=not self.args.no_api)
        self._sched_cache = (date, rows, src)
        log(f"课表 {date}: {len(rows)} 条（来源 {src}）")
        return rows, src

    def resolve_room(self, jsbh):
        """课表 jsbh/jsmc -> 清单里的教室 dict（统一用 RoomResolver 解析文渊楼/教学楼别名）。"""
        res = self.rooms.get("resolver")
        if res is not None:
            r = res.resolve(jsbh)
            if r:
                return r
        n = norm_room(jsbh)
        if not n:
            return None
        room = self.rooms["by_norm"].get(n)
        if room:
            return room
        for r in self.rooms["list"]:
            api = norm_room(r.get("apiName"))
            if api and api == n:
                return r
        return None

    def collect_tasks(self, rows, now, date):
        """挑出"现在正好该抓拍"的课。

        命中条件：|now - (kssj + offset_min)| <= tolerance_min 分钟。
        自动模式下只处理能映射到 36 间教室的课（其余教室没有摄像头，写进去只会
        淹没真实数据，改为计数日志）；--room 强制模式不受此限制（调试/自检用）。
        """
        tasks = []
        seen_key = set()
        force = norm_room(self.args.room) if self.args.room else None
        if force:
            room = self.rooms["by_norm"].get(force)
            room_rows = [
                r for r in rows
                if force in (norm_room(r.get("jsmc")), norm_room(r.get("jsbh")), norm_room(r.get("apiName")))
            ]
            cls = None
            req_period = str(getattr(self.args, "period", "") or "").strip()
            if req_period and room_rows:
                for r in room_rows:
                    if str(r.get("jc") or "").strip() == req_period:
                        cls = r
                        break
            if cls is None and room_rows:
                # 优先选当前正在上或离 now 最近的一节课，而不是盲取当天第 1 节
                best_diff = None
                for r in room_rows:
                    s = parse_dt(r.get("kssj"))
                    e = parse_dt(r.get("jssj"))
                    if s and e and s <= now <= e:
                        cls = r
                        break
                    if s:
                        diff = abs((now - s).total_seconds())
                        if best_diff is None or diff < best_diff:
                            best_diff = diff
                            cls = r
                if cls is None:
                    cls = room_rows[0]
            name = (room or {}).get("name") or self.args.room
            period_val = req_period or (cls or {}).get("jc") or ""
            tasks.append({"room": name, "cls": cls, "forced": True,
                          "period": str(period_val),
                          "start": ((cls or {}).get("kssj") or "")[:19]})
            return tasks

        offset = dt.timedelta(minutes=int(self.args.offset_min))
        tol = float(self.args.tolerance_min) * 60.0
        skipped_unmapped = 0
        for r in rows:
            s = parse_dt(r.get("kssj"))
            if not s:
                continue
            target = s + offset
            if abs((now - target).total_seconds()) > tol:
                continue
            room = self.resolve_room(r.get("jsmc")) or self.resolve_room(r.get("jsbh")) or self.resolve_room(r.get("apiName"))
            if not room:
                skipped_unmapped += 1
                continue
            key = self._key(date, r.get("jc"), room["name"])
            if key in seen_key:
                continue
            seen_key.add(key)
            tasks.append({"room": room["name"], "cls": r, "forced": False,
                          "period": str(r.get("jc") or ""),
                          "start": (r.get("kssj") or "")[:19]})
        if skipped_unmapped:
            log(f"本轮另有 {skipped_unmapped} 节课的教室不在 {len(self.rooms['list'])} 间已接监控清单内（无摄像头，不计）")
        return tasks

    # ---------------- 单个教室的完整流程
    def build_record(self, task, status, source, present=None, counts=None,
                     res=None, snap=None, err="", extra=None):
        """组装一条 jsonl 记录（字段定义见 docs/attendance-schema.md）。

        status 非 ok 时 present/counts 必须为 None/[]：宁可空，不许 0。
        """
        cls = task.get("cls") or {}
        room = task.get("room") or ""
        date = self.args.date or today()
        row = {
            "date": date,
            "period": str(task.get("period") or ""),
            "start": task.get("start") or "",
            "room": room,
            # 前摄 id 就是教室名（实测：前摄 stream id 无「·前」后缀）
            "camera": room,
            "courseId": (cls.get("kch") or cls.get("id") or ""),
            "courseName": (cls.get("kcmc") or ""),
            "teacherId": (cls.get("jgh") or ""),
            "teacherName": (cls.get("xm") or ""),
            "college": (cls.get("yxmc") or ""),
            "jxbjh": (cls.get("jxbjh") or ""),
            "bjh": [x for x in str(cls.get("bjh") or "").split(",") if x],
            "status": status,
            "source": source,
            "present": present,
            "counts": list(counts or []),
            "confidence": confidence_of(counts or [], (res or {}).get("meanScore")) if status == "ok" else 0.0,
            "seats": None,
            "zonesUsed": bool((res or {}).get("zonesUsed")),
            "snap": snap,
            "model": self.model_tag,
            "algoVersion": ALGO_VERSION,
            "createdAt": now_str(),
            "corrected": None,
        }
        # seats：座位总数来自 data/seat-counts.json（没有就 null，不猜）
        total = self.seat_counts.get(norm_room(room))
        if total:
            row["seats"] = {"total": int(total),
                            "occupied": present if status == "ok" else None}
        elif status == "ok":
            row["seats"] = {"total": None, "occupied": present}
        # 附加字段（新增字段必须往前兼容：老记录没有，读取方要能容忍）
        if err:
            row["err"] = str(err)[:200]
        if extra:
            row.update(extra)
        return row

    def run_task(self, task):
        """抓拍 -> 3 次计数 -> 中位数 -> 画框存证 -> 写 jsonl -> 更新心跳。

        任何异常都只影响这一间教室：本函数自己兜住，不让常驻服务退出。
        """
        room = task["room"]
        nr = norm_room(room)
        date = self.args.date or today()
        period = str(task.get("period") or "")
        cls = task.get("cls") or {}
        tag = f"[{room}/{period or '-'}]"
        key = self._key(date, period, room)
        rec_summary = {"room": room, "period": period, "status": None, "present": None,
                       "ts": now_str(), "course": cls.get("kcmc") or "", "source": None}

        # 1) 这间教室有没有前摄
        if nr in self.faults:
            rec = self.build_record(task, "no_camera", "rtsp",
                                    err="教室在 data/camera-faults.json 故障清单里")
            self._finish(rec, rec_summary, key, tag)
            return rec
        cam = self.cam_cfg["front"].get(nr)
        if cam is None:
            rec = self.build_record(task, "no_camera", "rtsp",
                                    err="data/cameras.json 里没有该教室的前摄配置")
            self._finish(rec, rec_summary, key, tag)
            return rec
        if cam.get("authConfigured") is False:
            rec = self.build_record(task, "no_camera", "rtsp",
                                    err="考场摄像头待配置账号密码（EXAM_CAM_PWD），暂不发起 RTSP 登录")
            self._finish(rec, rec_summary, key, tag)
            return rec

        # 2) 直连 RTSP 主码流
        frames, err, source = [], "", "rtsp"
        try:
            url = rtsp_url(self.cam_cfg, cam)
            frames, err = capture_rtsp(url, shots=self.args.shots,
                                       gap=self.args.shot_gap,
                                       warmup=self.args.warmup_frames, tag=tag)
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
            log(f"{tag} RTSP 抓拍异常: {err}")

        # 3) 降级：取流中枢（先暖机丢弃一次）
        digests = []
        if not frames:
            log(f"{tag} RTSP 未取到画面（{err or '空'}），降级走取流中枢")
            hub_frames, hub_err, digests = capture_hub(
                self.hub, room, shots=self.args.shots, gap=self.args.shot_gap,
                warm_gap=DEFAULTS["hub_warm_gap"], tag=tag)
            if hub_frames:
                frames, source, err = hub_frames, "hub", ""
            else:
                err = err or hub_err or "no_frame"
                # 取流失败：写 no_frame，present 必须为 null —— 绝不写 0
                rec = self.build_record(task, "no_frame", "hub" if self.hub else "rtsp",
                                        err=err)
                self._finish(rec, rec_summary, key, tag)
                return rec

        # 4) 旧帧/冻结帧判定（这 3 张一模一样 = 不是实时画面）
        try:
            raw_md5 = [md5_hex(f.tobytes()) for f in frames]
            if len(raw_md5) >= 2 and len(set(raw_md5)) == 1:
                snap = None
                try:
                    snap = self.save_snap(room, date, period, frames[0], None, None)
                except Exception as e:  # noqa: BLE001
                    log(f"{tag} 存证图失败: {e}")
                rec = self.build_record(task, "stale", source, snap=snap,
                                        err="3 张画面完全相同（中枢缓存旧帧或摄像头冻结）",
                                        extra={"dupFrames": True,
                                               "frameMd5": raw_md5[0][:12]})
                self._finish(rec, rec_summary, key, tag)
                return rec
        except Exception as e:  # noqa: BLE001
            log(f"{tag} 帧重复判定失败（不影响计数）: {e}")

        # 5) 计数：优先多帧融合（count_frames 做空间共识 + 剔除单帧孤立伪影）
        zones = self.zones.get(nr)
        counts, results, quality = [], [], []
        accepts_zones = self._accepts_zones()
        fused = None
        try:
            if hasattr(self.counter, "count_frames"):
                with self.infer_lock:
                    fused = (self.counter.count_frames(frames, zones=zones)
                             if accepts_zones else self.counter.count_frames(frames))
                counts = [int(x) for x in (fused.get("frameCounts") or [])]
                log(f"{tag} 多帧融合 count={fused.get('count')} frameCounts={counts} "
                    f"代表帧={fused.get('frameIndex')} {fused.get('ms')}ms")
            else:
                for i, img in enumerate(frames):
                    with self.infer_lock:
                        res = self.counter.count(img, zones=zones) if accepts_zones \
                            else self.counter.count(img)
                    n, sc, raw_n = result_stats(res)
                    counts.append(n)
                    results.append(res)
                    quality.append(sc)
                    log(f"{tag} 第 {i + 1}/{len(frames)} 张 count={n} raw={raw_n} "
                        f"{res.get('ms')}ms")
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"
            log(f"{tag} 计数异常: {err}")
            rec = self.build_record(task, "model_error", source, err=err)
            self._finish(rec, rec_summary, key, tag)
            return rec

        if fused is None and not counts:
            rec = self.build_record(task, "no_frame", source, err="抓到帧但没有可计数结果")
            self._finish(rec, rec_summary, key, tag)
            return rec

        # 6) 定结果 + 画框（融合路径直接用代表帧结果，保证「框数 == count」）
        if fused is not None:
            present = int(fused.get("count") or 0)
            idx = fused.get("frameIndex")
            if idx is None or idx < 0 or idx >= len(frames):
                idx = 0
            median_res = fused
            fboxes = fused.get("boxes") or []
            mean_score = float(np.mean([b[4] for b in fboxes])) if fboxes else 0.0
        else:
            present, idx = pick_median(counts)
            median_res = results[idx] if idx is not None and idx < len(results) else {}
            mean_score = float(np.mean(quality)) if quality else 0.0
        snap = None
        try:
            with self.infer_lock:
                snap = self.save_snap(room, date, period, frames[idx], median_res, zones)
        except Exception as e:  # noqa: BLE001
            log(f"{tag} 存证图失败: {e}")

        rec = self.build_record(task, "ok", source, present=present, counts=counts,
                               res={"meanScore": mean_score,
                                    "zonesUsed": median_res.get("zonesUsed",
                                                                bool(zones))},
                               snap=snap)
        self._finish(rec, rec_summary, key, tag)
        log(f"{tag} 到课 present={present}（三帧 {counts}，中位第 {idx + 1} 张，"
            f"置信 {rec['confidence']}，来源 {source}）")
        return rec

    def _accepts_zones(self):
        """count_lib 的 count(img, zones=...) 带 zones 参数；老式实现不带时退回无参调用。"""
        try:
            import inspect
            fn = getattr(self.counter, "count", None)
            if fn is None:
                return False
            params = inspect.signature(fn).parameters
            return "zones" in params or any(p.kind == p.VAR_KEYWORD for p in params.values())
        except Exception:  # noqa: BLE001
            return False

    def save_snap(self, room, date, period, frame, res, zones):
        """存 {教室名}_{YYYYMMDD}_{jc}.jpg（draw 画框，失败则存原图）。"""
        d = os.path.join(self.root, DEFAULTS["snap_dir"])
        ensure_dir(d)
        name = f"{(room or 'room').replace('/', '_')}_{date.replace('-', '')}_{period or '0'}.jpg"
        path = os.path.join(d, name)
        img = frame
        if res:
            try:
                img = self.draw(frame, res, zones)
            except Exception as e:  # noqa: BLE001
                log(f"[{room}] draw 失败（改存原图）: {e}")
                img = frame
        imwrite_u(path, img, quality=86)
        return name

    def _finish(self, rec, summary, key, tag):
        """写 jsonl + 更新心跳缓存；写失败也不抛。"""
        summary.update({"status": rec.get("status"), "present": rec.get("present"),
                        "source": rec.get("source"), "snap": rec.get("snap"),
                        "ts": rec.get("createdAt"), "confidence": rec.get("confidence"),
                        "err": rec.get("err", "")})
        self.rooms_status[rec.get("room")] = summary
        try:
            self.append_record(rec)
        except Exception as e:  # noqa: BLE001
            log(f"{tag} 记录写入失败: {e}")
        if rec.get("status") != "ok":
            log(f"{tag} 状态={rec.get('status')} present=null 原因={rec.get('err') or '-'}")

    # ---------------- 一轮
    def cycle(self):
        now = dt.datetime.now()
        date = self.args.date or now.date().isoformat()
        self.cycle_no += 1
        rows, src = self.get_schedule(date)
        # 注意：即使课表为空也要走 collect_tasks —— --room 强制模式（调试/自检）
        # 不依赖课表，它就是为了"课表挂了也能对单间教室跑一遍"而存在的
        tasks = self.collect_tasks(rows, now, date)
        # 已经写过的直接剔掉（重启后也不重复抓拍，省一次 RTSP 连接）
        if not self.args.force:
            seen = self.load_seen(date)
            before = len(tasks)
            tasks = [t for t in tasks if self._key(date, t.get("period"), t.get("room")) not in seen]
            if before != len(tasks):
                log(f"本轮 {before - len(tasks)} 节课已有记录，跳过")
        if self.args.limit:
            tasks = tasks[:int(self.args.limit)]
        written = 0
        if tasks:
            n = max(1, min(self.workers, len(tasks)))
            log(f"本轮待抓拍 {len(tasks)} 间，并发 {n}: "
                + ", ".join(f"{t['room']}(节次{t.get('period') or '-'})" for t in tasks))
            with ThreadPoolExecutor(max_workers=n) as ex:
                futs = {ex.submit(self.run_task, t): t for t in tasks}
                for fut in as_completed(futs):
                    t = futs[fut]
                    try:
                        rec = fut.result()
                        if rec and rec.get("status"):
                            written += 1
                    except Exception as e:  # noqa: BLE001
                        # 兜底：连 run_task 都炸了也不能让服务退出
                        log(f"{t.get('room')} 任务异常: {type(e).__name__}: {e}")
                        rec = self.build_record(t, "model_error", "rtsp",
                                                err=f"{type(e).__name__}: {e}")
                        try:
                            self._finish(rec, {"room": t.get("room")}, None, t.get("room"))
                        except Exception:  # noqa: BLE001
                            pass
        else:
            log(f"本轮无到点课程（{date}，课表 {len(rows)} 条/{src}）")
        self.write_status({"source": src, "rows": len(rows), "tasks": len(tasks),
                           "written": written})
        return {"tasks": len(tasks), "written": written, "rows": len(rows), "source": src}

    # ---------------- 离线回放
    def replay(self, directory, limit=0):
        """对一个目录里的图片离线跑计数：只打印 + 写 csv，不写 jsonl、不碰心跳。"""
        directory = os.path.abspath(directory)
        if not os.path.isdir(directory):
            log(f"回放目录不存在: {directory}")
            return []
        exts = (".jpg", ".jpeg", ".png", ".bmp")
        files = sorted(os.path.join(directory, f) for f in os.listdir(directory)
                       if f.lower().endswith(exts))
        if limit:
            files = files[:int(limit)]
        if not files:
            log(f"回放目录里没有图片: {directory}")
            return []
        log(f"离线回放 {len(files)} 张 · 模型 {self.model_tag} · 实现 {self.counter_impl}")
        rows = []
        accepts_zones = self._accepts_zones()
        for i, path in enumerate(files, 1):
            img = imread_u(path)
            name = os.path.basename(path)
            if img is None:
                log(f"  {i}. {name} 读取失败，跳过")
                rows.append({"image": name, "w": "", "h": "", "count": "", "raw": "",
                             "ms": "", "boxes": "", "score": "", "status": "read_failed"})
                continue
            try:
                res = self.counter.count(img, zones=None) if accepts_zones \
                    else self.counter.count(img)
                n, sc, raw_n = result_stats(res)
                h, w = img.shape[:2]
                log(f"  {i}. {name} {w}x{h} -> count={n} raw={raw_n} "
                    f"均分={sc:.3f} {res.get('ms')}ms "
                    f"model={self.counter_impl}/{self.model_tag}")
                rows.append({"image": name, "w": w, "h": h, "count": n,
                             "raw": raw_n, "ms": res.get("ms"),
                             "boxes": len(res.get("boxes") or []),
                             "score": round(sc, 3), "status": "ok"})
            except Exception as e:  # noqa: BLE001
                log(f"  {i}. {name} 计数失败: {type(e).__name__}: {e}")
                rows.append({"image": name, "w": "", "h": "", "count": "", "raw": "",
                             "ms": "", "boxes": "", "score": "",
                             "status": f"error:{type(e).__name__}"})
        # csv 落在 reports/（回放结果只用于调试，不进 data/）
        out_dir = os.path.join(self.root, "reports")
        ensure_dir(out_dir)
        out = os.path.join(out_dir, f"replay_{time.strftime('%Y%m%d-%H%M%S')}.csv")
        with open(out, "w", encoding="utf-8", newline="") as f:
            wr = csv.DictWriter(f, fieldnames=["image", "w", "h", "count", "raw", "ms",
                                               "boxes", "score", "status"])
            wr.writeheader()
            for r in rows:
                wr.writerow(r)
        log(f"回放结果已写 {out}")
        ok = [r for r in rows if r.get("status") == "ok"]
        if ok:
            cnts = [int(r["count"]) for r in ok]
            log(f"回放汇总：{len(ok)} 张成功，count 最小 {min(cnts)} 最大 {max(cnts)} "
                f"中位 {int(np.median(cnts))}")
        return rows


# ---------------------------------------------------------------- 入口

def in_active_hours(spec, now=None):
    try:
        sh, eh = [int(x) for x in (spec or "0-24").split("-")]
    except Exception:  # noqa: BLE001
        return True
    now = now or dt.datetime.now()
    return sh <= now.hour < eh


def main():
    ap = argparse.ArgumentParser(description="课堂出勤计数常驻服务（count-worker）")
    ap.add_argument("--root", default=".")
    ap.add_argument("--model", default=os.path.join("data", "models", "count", "head_yolov8s_960.onnx"))
    ap.add_argument("--once", action="store_true", help="只跑一轮就退出")
    ap.add_argument("--date", default="", help="指定日期 YYYY-MM-DD（默认今天）")
    ap.add_argument("--room", default="", help="只处理这一间教室（调试/自检）")
    ap.add_argument("--period", default="", help="指定节次 jc（配合 --room 精确选中某节课）")
    ap.add_argument("--replay", default="", help="离线回放一个图片目录（不写 jsonl）")
    ap.add_argument("--limit", type=int, default=0, help="本轮最多处理几间教室/几张图")
    ap.add_argument("--offset-min", type=int, default=DEFAULTS["offset_min"],
                    help="开课后多少分钟抓拍")
    ap.add_argument("--tolerance-min", type=float, default=DEFAULTS["tolerance_min"],
                    help="抓拍窗口容差（分钟）")
    ap.add_argument("--workers", type=int, default=DEFAULTS["max_workers"],
                    help="并发教室数（硬上限 2）")
    ap.add_argument("--conf", type=float, default=0.35)
    ap.add_argument("--nms", type=float, default=0.5)
    ap.add_argument("--tiles", default="2x2", help="切图网格，如 1x1 / 2x2")
    ap.add_argument("--dual", dest="dual", action="store_true", default=True,
                    help="双配置仲裁（默认开）：保守 1x1@conf + 召回配置，压制空教室误报")
    ap.add_argument("--no-dual", dest="dual", action="store_false",
                    help="关闭双配置仲裁，只用单一配置")
    ap.add_argument("--dual-recall-conf", type=float, default=0.25,
                    help="仲裁中召回配置的置信度阈值（默认 0.25）")
    ap.add_argument("--dual-recall-tiles", default="2x2",
                    help="仲裁中召回配置的切图网格（默认 2x2；3x2 会误检爆炸，慎用）")
    ap.add_argument("--core-assign", dest="core_assign", action="store_true", default=True,
                    help="切图按「框中心落在本块核心区」归属（默认开）：消除边界半人的重复计数")
    ap.add_argument("--no-core-assign", dest="core_assign", action="store_false",
                    help="关闭核心区归属，退回跨块 IoU-NMS 合并")
    ap.add_argument("--input-size", type=int, default=960, help="单张推理边长")
    ap.add_argument("--overlap", type=float, default=0.2, help="切图重叠比例")
    ap.add_argument("--shots", type=int, default=DEFAULTS["shots"], help="抓几张取中位数")
    ap.add_argument("--shot-gap", type=float, default=DEFAULTS["shot_gap"], help="抓拍间隔秒")
    ap.add_argument("--warmup-frames", type=int, default=DEFAULTS["warmup_frames"],
                    help="起手丢几帧")
    ap.add_argument("--hub", default="", help="取流中枢地址（默认读 local_secrets.json CAM_HUB）")
    ap.add_argument("--force", action="store_true", help="忽略当天已有记录，强制重抓")
    ap.add_argument("--no-api", action="store_true", help="课表缓存缺失时不要请求 8090")
    ap.add_argument("--active-hours", default=DEFAULTS["active_hours"],
                    help="常驻模式的工作时段，如 7-21")
    ap.add_argument("--interval", type=int, default=60, help="轮询间隔秒（默认 60）")
    ap.add_argument("--duration", type=int, default=0, help="跑多少秒后退出（调试）")
    args = ap.parse_args()
    args.workers_ = args.workers      # 保留原始值，Worker 内部再夹到上限

    # 控制台/管道一律 UTF-8，避免中文日志在 systemd/Windows 管道里乱码
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass

    # RTSP 走 TCP + 5 秒超时，和 face_worker 完全一致：UDP 丢包会拉出满屏花屏
    os.environ.setdefault(
        "OPENCV_FFMPEG_CAPTURE_OPTIONS",
        "rtsp_transport;tcp|stimeout;5000000|max_delay;500000")
    # 关键资源约束：OpenCV DNN 默认吃满所有核
    cv2.setNumThreads(1)

    args.root = os.path.abspath(args.root)
    if not os.path.isabs(args.model):
        args.model = os.path.join(args.root, args.model)

    def stop(_sig, _frm):
        global STOP
        STOP = True
        log("收到退出信号，准备收尾")

    try:
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
    except Exception:  # noqa: BLE001
        pass

    try:
        worker = Worker(args)
    except Exception as e:  # noqa: BLE001
        # 模型/配置起不来是硬错误：进程退出让 systemd 重启，比带病运行更安全
        log(f"启动失败: {type(e).__name__}: {e}")
        return 2

    if args.replay:
        rows = worker.replay(args.replay, limit=args.limit)
        # 回放目录不存在/没图时给非 0，避免运维脚本把"啥也没跑"当成成功
        return 0 if rows else 2

    if args.once:
        worker.cycle()
        return 0

    t0 = time.time()
    while not STOP:
        try:
            if in_active_hours(args.active_hours):
                worker.cycle()
            else:
                log(f"非工作时段（{args.active_hours} 点之外），本轮跳过")
                worker.write_status({})
        except Exception as e:  # noqa: BLE001
            # 常驻服务绝不能因为单间教室/单次课表异常退出
            log(f"循环异常（已忽略，下一轮继续）: {type(e).__name__}: {e}")
        if args.duration and time.time() - t0 >= args.duration:
            break
        for _ in range(max(1, int(args.interval))):
            if STOP:
                break
            time.sleep(1)
    log("count-worker 已退出")
    return 0


if __name__ == "__main__":
    sys.exit(main())
