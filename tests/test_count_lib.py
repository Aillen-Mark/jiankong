# -*- coding: utf-8 -*-
"""tools/count_lib.py 的单元测试。

原则：能用合成图 / 合成数组验证的，一律不依赖真实照片与模型；
必须用模型的用例用 ``pytest.mark.skipif`` 在模型文件缺失时跳过。

运行::

    python -m pytest tests/test_count_lib.py -q
"""

from __future__ import annotations

import os
import sys

import numpy as np
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import count_lib  # noqa: E402

MODEL = os.path.join(ROOT, "data", "models", "count", "yolox_s.onnx")
HAS_MODEL = os.path.isfile(MODEL)
needs_model = pytest.mark.skipif(not HAS_MODEL, reason="缺少 data/models/count/yolox_s.onnx")

_DUMMY_MODEL = os.path.join(ROOT, "data", "models", "count", "__not_a_real_model__.onnx")


# ---------------------------------------------------------------------------
# 工具：造一个不加载模型的 Counter（把网络前向换成桩）
# ---------------------------------------------------------------------------
def _stub_counter(stub, **kwargs):
    """返回一个 Counter，其 ``_detect_single`` 被替换为 ``stub(crop, cls_list)``。"""
    counter = count_lib.Counter(_DUMMY_MODEL, **kwargs)
    counter._ensure_net = lambda: None  # type: ignore[assignment]
    counter._detect_single = stub  # type: ignore[assignment]
    counter.format = "stub"
    return counter


def _fixed_boxes(boxes):
    """桩：无论输入什么子图都返回固定框（子图坐标系）。"""

    def _stub(img, cls_list=None):
        return [tuple(b) for b in boxes]

    return _stub


# ---------------------------------------------------------------------------
# 1. letterbox + scale_boxes 往返
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "orig_w,orig_h",
    [(1920, 1080), (1080, 1920), (640, 480), (1280, 720), (800, 800)],
)
def test_letterbox_scale_boxes_roundtrip(orig_w, orig_h):
    """已知框经 letterbox 正变换后，再 scale_boxes 反算回来，误差应 <= 2px。"""
    img = np.zeros((orig_h, orig_w, 3), np.uint8)
    padded, ratio, (dw, dh) = count_lib.letterbox(img, (640, 640))

    assert padded.shape == (640, 640, 3), "letterbox 输出尺寸必须是目标尺寸"
    assert abs(ratio - min(640 / orig_w, 640 / orig_h)) < 1e-6

    # 原图上的已知框（留出边距，避免被 clip 影响往返精度）
    x1, y1 = orig_w * 0.2, orig_h * 0.2
    x2, y2 = orig_w * 0.6, orig_h * 0.7
    box = np.array([[x1, y1, x2, y2]], dtype=np.float32)

    # 正向：原图 -> letterbox 坐标
    lb = np.array(
        [
            [
                x1 * ratio + dw,
                y1 * ratio + dh,
                x2 * ratio + dw,
                y2 * ratio + dh,
            ]
        ],
        dtype=np.float32,
    )
    assert np.all(lb >= -0.51) and np.all(lb <= 640.51), "letterbox 坐标应落在画布内"

    back = count_lib.scale_boxes(lb, ratio, dw, dh, orig_w, orig_h)
    assert back.shape == (1, 4)
    assert np.max(np.abs(back - box)) <= 2.0, "往返误差应 <= 2px，实际 %.3f" % np.max(
        np.abs(back - box)
    )


def test_letterbox_keeps_aspect_ratio():
    """letterbox 不能把 16:9 压成 1:1：验证缩放比与填充量。"""
    img = np.zeros((1080, 1920, 3), np.uint8)
    padded, ratio, (dw, dh) = count_lib.letterbox(img, (640, 640))
    assert abs(ratio - 1.0 / 3.0) < 1e-6
    assert dw == 0 and dh == 140  # 1920/3=640 无左右填充；1080/3=360 -> 上下各 140
    # 未填充区域必须是 114 灰
    assert tuple(padded[0, 0]) == (114, 114, 114)

    # 竖图反过来：上下不留，左右各 80
    _, ratio2, (dw2, dh2) = count_lib.letterbox(np.zeros((640, 480, 3), np.uint8), (640, 640))
    assert abs(ratio2 - 1.0) < 1e-6
    assert dh2 == 0 and dw2 == 80


def test_scale_boxes_clips_to_image():
    """反算后必须裁剪到画面内，不出现负坐标。"""
    back = count_lib.scale_boxes(
        np.array([[-50.0, -50.0, 2000.0, 2000.0]], np.float32), 0.5, 0.0, 0.0, 640, 480
    )
    assert back[0, 0] == 0.0 and back[0, 1] == 0.0
    assert back[0, 2] == 640.0 and back[0, 3] == 480.0


# ---------------------------------------------------------------------------
# 2. 切图坐标映射
# ---------------------------------------------------------------------------
def test_tile_windows_2x2_coverage():
    """2x2 切图应覆盖整张图，且相邻块有重叠。"""
    windows = count_lib.tile_windows(1920, 1080, (2, 2), 0.2)
    assert len(windows) == 4

    xs = sorted({(w[0], w[2]) for w in windows})
    ys = sorted({(w[1], w[3]) for w in windows})
    assert xs[0][0] == 0 and xs[-1][1] == 1920, "水平方向必须无缝覆盖"
    assert ys[0][0] == 0 and ys[-1][1] == 1080, "垂直方向必须无缝覆盖"
    assert xs[0][1] > xs[1][0], "相邻子块必须重叠"
    assert ys[0][1] > ys[1][0], "相邻子块必须重叠"


def test_tile_offsets_map_back_to_original():
    """四个子块的检测框加上窗口偏移后，坐标必须还原到原图的正确位置。"""
    img = np.zeros((1080, 1920, 3), np.uint8)
    # 子图坐标固定返回一个框（每个子块各一个）
    stub_box = (100, 100, 140, 140, 0.9)
    counter = _stub_counter(_fixed_boxes([stub_box]), tiles=(2, 2), overlap=0.2)
    boxes = counter.detect(img)

    windows = count_lib.tile_windows(1920, 1080, (2, 2), 0.2)
    expected = sorted(
        (w[0] + stub_box[0], w[1] + stub_box[1], w[0] + stub_box[2], w[1] + stub_box[3])
        for w in windows
    )
    got = sorted((b[0], b[1], b[2], b[3]) for b in boxes)
    assert len(boxes) == 4
    assert got == expected, "子块坐标映射回原图后有偏差: %s != %s" % (got, expected)


# ---------------------------------------------------------------------------
# 3. 全局 NMS
# ---------------------------------------------------------------------------
def test_global_nms_dedupes_overlapping_boxes():
    """两个高度重叠的框（模拟 2x2 重叠区的同一目标）合并后只剩 1 个。"""
    overlapping = [
        (100, 100, 200, 300, 0.90),
        (104, 104, 204, 304, 0.85),  # 与原框 IoU 远高于阈值
    ]
    counter = _stub_counter(_fixed_boxes(overlapping), tiles=(1, 1))
    boxes = counter.detect(np.zeros((720, 1280, 3), np.uint8))
    assert len(boxes) == 1
    assert boxes[0][4] == pytest.approx(0.90), "应保留分数更高的那个"


def test_global_nms_keeps_separate_boxes():
    """互不重叠的框不能被误合并。"""
    separate = [(10, 10, 60, 110, 0.9), (400, 400, 450, 500, 0.8)]
    counter = _stub_counter(_fixed_boxes(separate), tiles=(1, 1))
    boxes = counter.detect(np.zeros((720, 1280, 3), np.uint8))
    assert len(boxes) == 2


# ---------------------------------------------------------------------------
# 4. 区域过滤
# ---------------------------------------------------------------------------
def test_zones_filter_by_box_center():
    """3 个框，2 个中心点在多边形内、1 个在外 -> count == 2。"""
    boxes = [
        (10, 10, 60, 80, 0.9),     # 中心 (35, 45)  -> 内
        (700, 10, 750, 80, 0.8),   # 中心 (725, 45) -> 外
        (400, 300, 450, 370, 0.7),  # 中心 (425, 335) -> 内
    ]
    counter = _stub_counter(_fixed_boxes(boxes), tiles=(1, 1))
    zones = [[(0, 0), (500, 0), (500, 500), (0, 500)]]
    result = counter.count(np.zeros((600, 800, 3), np.uint8), zones=zones)

    assert result["count"] == 2
    assert len(result["boxes"]) == 2
    assert result["boxes_all"] != result["boxes"] or len(result["boxes_all"]) == 3
    assert all(count_lib.point_in_zones((b[0] + b[2]) / 2, (b[1] + b[3]) / 2, zones)
               for b in result["boxes"])


def test_zones_none_keeps_all():
    """zones 为 None / 空列表时不过滤。"""
    boxes = [(10, 10, 60, 80, 0.9), (700, 10, 750, 80, 0.8)]
    counter = _stub_counter(_fixed_boxes(boxes), tiles=(1, 1))
    img = np.zeros((600, 800, 3), np.uint8)
    assert counter.count(img)["count"] == 2
    assert counter.count(img, zones=[])["count"] == 2


def test_point_in_zones_multipolygon():
    """多个多边形取并集。"""
    zones = [
        [(0, 0), (100, 0), (100, 100), (0, 100)],
        [(200, 200), (300, 200), (300, 300), (200, 300)],
    ]
    assert count_lib.point_in_zones(50, 50, zones) is True
    assert count_lib.point_in_zones(250, 250, zones) is True
    assert count_lib.point_in_zones(150, 150, zones) is False


# ---------------------------------------------------------------------------
# 5. 输出格式识别
# ---------------------------------------------------------------------------
def _make_raw_yolox(n=8400, nc=80, seed=0):
    """造一份 yolox 原始 head 输出：坐标是网格偏移/log 尺度，obj+cls 已 sigmoid。"""
    rng = np.random.default_rng(seed)
    arr = np.zeros((1, n, 5 + nc), np.float32)
    arr[0, :, :4] = rng.normal(0.0, 1.0, (n, 4)).astype(np.float32)  # 小数值
    arr[0, :, 4] = rng.random(n).astype(np.float32) * 0.01
    arr[0, :, 5:] = rng.random((n, nc)).astype(np.float32) * 0.01
    return arr


def _make_v5(n=8400, nc=80, seed=0):
    """造一份 yolov5 输出：坐标已是输入尺度像素。"""
    rng = np.random.default_rng(seed)
    arr = np.zeros((1, n, 5 + nc), np.float32)
    arr[0, :, 0] = rng.uniform(0, 640, n)
    arr[0, :, 1] = rng.uniform(0, 640, n)
    arr[0, :, 2] = rng.uniform(4, 300, n)
    arr[0, :, 3] = rng.uniform(4, 300, n)
    arr[0, :, 4] = rng.uniform(0, 1, n)
    arr[0, :, 5:] = rng.uniform(0, 1, (n, nc))
    return arr


def test_detect_format_yolov5_absolute_coords():
    """(1, 8400, 85) 且坐标为输入尺度像素 -> yolov5。"""
    arr = _make_v5()
    assert arr.shape == (1, 8400, 85)
    assert count_lib._detect_format(arr, 640) == count_lib.FORMAT_YOLOV5


def test_detect_format_yolox_raw_head():
    """(1, 8400, 85) 且前 4 列是网格偏移/log 尺度 -> yolox（需要网格解码）。"""
    arr = _make_raw_yolox()
    assert count_lib._detect_format(arr, 640) == count_lib.FORMAT_YOLOX


def test_detect_format_yolov8_transposed():
    """(1, 84, 8400) -> yolov8，需要先转置成 (8400, 84)。"""
    arr = np.zeros((1, 84, 8400), np.float32)
    arr[0, :4, :] = np.random.default_rng(1).uniform(0, 640, (4, 8400))
    arr[0, 4:, :] = np.random.default_rng(2).random((80, 8400))
    assert count_lib._detect_format(arr, 640) == count_lib.FORMAT_YOLOV8

    dets, fmt = count_lib._normalize_output(arr, 640)
    assert fmt == count_lib.FORMAT_YOLOV8
    assert dets.shape == (8400, 6), "转置后必须得到 (N, 6)"


def test_detect_format_yolov8_nc_layout():
    """(1, 8400, 84) 已经是 (N, 4+nc)，格式仍是 yolov8。"""
    arr = np.zeros((1, 8400, 84), np.float32)
    arr[0, :, :4] = np.random.default_rng(3).uniform(0, 640, (8400, 4))
    arr[0, :, 4:] = np.random.default_rng(4).random((8400, 80))
    assert count_lib._detect_format(arr, 640) == count_lib.FORMAT_YOLOV8


def test_detect_format_rejects_garbage():
    """识别不了要抛清晰异常，不能静默返回。"""
    with pytest.raises(ValueError):
        count_lib._detect_format(np.zeros((1, 10, 3), np.float32), 640)


def test_normalize_yolox_decodes_to_pixel_coords():
    """yolox 原始输出解码后，坐标必须落在 640 输入尺度内。"""
    arr = _make_raw_yolox(n=8400)
    dets, fmt = count_lib._normalize_output(arr, 640)
    assert fmt == count_lib.FORMAT_YOLOX
    assert dets.shape == (8400, 6)
    # 解码到 640 输入尺度：原始 head 输出本来就会溢出画面，允许 [-160, 800]（≈4 个 stride）
    assert dets[:, 0].min() > -160 and dets[:, 0].max() < 640 + 160
    assert dets[:, 1].min() > -160 and dets[:, 1].max() < 640 + 160
    # 解码必须真的生效：坐标在 640 尺度上铺开，而不是原始输出那种 ~1.0 的小数值
    assert dets[:, 0].std() > 50 and dets[:, 0].max() > 400
    # 宽高必须是指针量级（像素），而不是原始输出里 exp 前的 ~1.0…… 这里验证解码确实生效了
    assert dets[:, 2].min() > 0 and dets[:, 3].min() > 0
    assert dets[:, 2].mean() > 4.0 and dets[:, 3].mean() > 4.0


# ---------------------------------------------------------------------------
# 6. 空输入容错（需要真实模型）
# ---------------------------------------------------------------------------
@needs_model
def test_count_zero_image_returns_zero():
    """全零输入不抛异常，返回 count == 0 且结构完整。"""
    counter = count_lib.Counter(MODEL, input_size=640, conf=0.35)
    result = counter.count(np.zeros((480, 640, 3), np.uint8))
    assert isinstance(result, dict)
    for key in ("count", "boxes", "ms", "input_shape", "format", "tiles"):
        assert key in result, "结果缺少字段 %s" % key
    assert result["count"] == 0
    assert result["boxes"] == []
    assert result["input_shape"] == (640, 640)
    assert result["format"] in (
        count_lib.FORMAT_YOLOX,
        count_lib.FORMAT_YOLOV5,
        count_lib.FORMAT_YOLOV8,
    )


@needs_model
def test_raw_forward_format_and_timing():
    """真实模型：raw_forward 返回 (输出, 格式, 预处理信息)，格式为 yolox。"""
    counter = count_lib.Counter(MODEL, input_size=640)
    out, fmt, info = counter.raw_forward(np.zeros((360, 640, 3), np.uint8))
    assert fmt == count_lib.FORMAT_YOLOX
    assert tuple(np.shape(out)) == (1, 8400, 85)
    assert info["input_size"] == (640, 640)
    assert info["orig_shape"] == (360, 640)
    assert 0 < info["ratio"] <= 1.0


@needs_model
def test_detect_returns_int_boxes_in_original_coords():
    """detect 返回原图像素坐标的整型框；空结果时是空列表而不是异常。"""
    counter = count_lib.Counter(MODEL, input_size=640, conf=0.9)  # 高阈值 -> 基本必为空
    boxes = counter.detect(np.zeros((720, 1280, 3), np.uint8))
    assert isinstance(boxes, list)
    for b in boxes:
        assert len(b) == 5
        assert all(isinstance(v, int) for v in b[:4])
        assert 0 <= b[0] < b[2] <= 1280
        assert 0 <= b[1] < b[3] <= 720


# ---------------------------------------------------------------------------
# 7. draw 不修改原图
# ---------------------------------------------------------------------------
def test_draw_does_not_mutate_input():
    img = np.zeros((300, 400, 3), np.uint8)
    result = {"count": 1, "boxes": [(10, 10, 100, 200, 0.9)], "ms": 12.3,
              "format": "yolox", "tiles": (1, 1), "boxes_all": [(10, 10, 100, 200, 0.9)]}
    out = count_lib.draw(img, result, zones=[[(0, 0), (400, 0), (400, 300), (0, 300)]])
    assert out is not img
    assert int(img.sum()) == 0, "draw 不能修改入参图像"
    assert int(out.sum()) > 0


# ---------------------------------------------------------------------------
# 8. 包含率 NMS、透视先验过滤与 DualCounter 跨尺度融合
# ---------------------------------------------------------------------------
def test_containment_nms_suppresses_nested_half_head():
    """嵌套在大框内部的发髻/帽兜小框（IoU < 0.35 但 IoS > 0.55）必须被抑制。"""
    big_head = (760, 480, 828, 552, 0.86)
    nested_part = (791, 481, 825, 523, 0.27)  # IoU ~ 0.29, IoS ~ 0.95
    neighbor_head = (850, 480, 915, 550, 0.82)
    kept = count_lib._containment_nms([big_head, nested_part, neighbor_head])
    assert len(kept) == 2
    assert big_head in kept and neighbor_head in kept


def test_perspective_filter_removes_foreground_tiny_fp():
    """前排 (y > 400 in 1080p) 桌面上的握笔手/拳头等尺度异常小框应被透视先验剔除，后排真小框保留。"""
    anchors = [
        (200, 200, 232, 234, 0.72),
        (500, 220, 534, 256, 0.75),
        (800, 350, 852, 404, 0.80),
        (1100, 380, 1155, 438, 0.82),
        (400, 620, 476, 702, 0.88),
        (900, 660, 982, 746, 0.90),
    ]
    back_row_small_true = (650, 180, 678, 210, 0.28)
    front_desk_hand_fp = (1413, 527, 1451, 563, 0.29)  # y~545 处仅 37px 的手部误检
    collar_fp = (853, 681, 875, 699, 0.27)             # y~690 处仅 20px 的衣领误检
    boxes = anchors + [back_row_small_true, front_desk_hand_fp, collar_fp]
    kept = count_lib._perspective_filter(boxes, 1920, 1080)
    assert back_row_small_true in kept, "后排小目标真值必须保留"
    assert front_desk_hand_fp not in kept, "前排桌面握笔手误检应被过滤"
    assert collar_fp not in kept, "前排衣领极小框误检应被过滤"


def test_dual_counter_seam_and_farrow_rescue():
    """DualCounter 应默认开启 core_assign，并利用 1x1 全图挽回 2x2 接缝漏检与后排双尺度共识目标。"""
    dc = count_lib.DualCounter(_DUMMY_MODEL)
    assert dc.core_assign is True
    # 模拟 1920x1080 下：
    # 1) 常规前排目标 (400, 500, 470, 575, 0.85)
    # 2) 跨 x=960 接缝的目标：1x1 检出 0.42，2x2 漏检
    # 3) 后排弱目标 (300, 210, 328, 240, 0.22)：2x2 得分 0.22 (<0.25)，但 1x1 也有 0.21 共识
    safe_boxes = [
        (400, 500, 470, 575, 0.85),
        (932, 420, 988, 480, 0.42),
        (301, 211, 329, 241, 0.21),
    ]
    recall_boxes = [
        (400, 500, 470, 575, 0.88),
        (300, 210, 328, 240, 0.22),
    ]
    dc.safe._ensure_net = lambda: None  # type: ignore[assignment]
    dc.recall_c._ensure_net = lambda: None  # type: ignore[assignment]
    dc.safe.detect = lambda img, cls=None: list(safe_boxes)  # type: ignore[assignment]
    dc.recall_c.detect = lambda img, cls=None: list(recall_boxes)  # type: ignore[assignment]

    res = dc.count(np.zeros((1080, 1920, 3), np.uint8))
    assert res["count"] == 3
    assert res["dual"]["fuse"]["seamRescued"] == 1
    assert res["dual"]["fuse"]["farRescued"] == 1

