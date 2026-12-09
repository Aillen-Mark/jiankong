#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""座位区叠加渲染：把 data/seat-zones.json 的多边形画到对应教室图上

用法:
  python tools/render_zones.py
  python tools/render_zones.py --zones data/seat-zones.json --images reports/front_probe --out reports/zones
  python tools/render_zones.py --list-missing

输出: reports/zones/{教室名}.jpg（实线蓝框 + 半透明填充 + 教室名与顶点数）

中文文字说明: cv2.putText 不支持中文，优先用 Pillow 画中文；Pillow 不在时退化为
ASCII 标签（ROOM/P1 + 顶点数），并在控制台打印 教室 -> 标签 的对照。
"""
import argparse
import json
import os
import sys

# Windows 控制台默认 GBK：统一成 UTF-8 且容错，避免中文/箭头符号打印时崩掉
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DEF_ZONES = os.path.join(ROOT, "data", "seat-zones.json")
DEF_IMAGES = os.path.join(ROOT, "reports", "front_probe")
DEF_OUT = os.path.join(ROOT, "reports", "zones")
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".bmp")
FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\simsun.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]
BLUE = (255, 0, 0)       # BGR 蓝
FILL = (255, 96, 0)      # 半透明填充色（BGR）

# ---------------------------------------------------------------- 载入
def load_zones(path):
    """返回 (zones{room:[poly,...]}, problems[])"""
    problems = []
    if not os.path.isfile(path):
        return {}, [f"座位区文件不存在：{path}"]
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            obj = json.load(f)
    except Exception as e:
        return {}, [f"座位区 JSON 解析失败：{type(e).__name__}: {e}"]
    if not isinstance(obj, dict):
        return {}, ["seat-zones.json 顶层必须是 dict：{教室名: [[[x,y],...], ...]}"]

    zones = {}
    for room, polys in obj.items():
        if not isinstance(polys, list):
            problems.append(f"{room}: 值不是多边形列表，已跳过")
            continue
        clean = []
        for pi, poly in enumerate(polys, 1):
            pts = []
            for p in poly or []:
                try:
                    pts.append([int(round(float(p[0]))), int(round(float(p[1])))])
                except (TypeError, ValueError, IndexError):
                    problems.append(f"{room} 第 {pi} 个多边形有非法顶点 {p!r}，已跳过该顶点")
            if len(pts) < 3:
                if pts:
                    problems.append(f"{room} 第 {pi} 个多边形只有 {len(pts)} 个顶点（<3），已跳过")
                continue
            clean.append(pts)
        if clean:
            zones[room] = clean
        else:
            problems.append(f"{room}: 没有可用多边形")
    return zones, problems

def list_images(images_dir):
    out = []
    for d, _sub, files in os.walk(images_dir):
        for n in files:
            if os.path.splitext(n)[1].lower() in IMAGE_EXT:
                out.append(os.path.join(d, n))
    return sorted(out)

def match_images(room, images):
    """教室名 -> 图片：先精确同名，再前缀（文件名以 教室名_ 开头），最后子串。"""
    exact, prefix, contains = [], [], []
    for p in images:
        stem = os.path.splitext(os.path.basename(p))[0]
        if stem == room:
            exact.append(p)
        elif stem.startswith(room + "_") or stem.startswith(room + "-"):
            prefix.append(p)
        elif room in stem:
            contains.append(p)
    return exact + prefix + contains

def rel_display(path):
    """尽量显示成相对仓库根的路径；跨盘符（或跨挂载点）时退回绝对路径。"""
    try:
        return os.path.relpath(path, ROOT)
    except ValueError:
        return os.path.abspath(path)


# ---------------------------------------------------------------- 绘制
def _font(size):
    """返回 (ImageFont, True) 或 (None, False)"""
    try:
        from PIL import ImageFont
    except Exception:
        return None, False
    for fp in FONT_CANDIDATES:
        if os.path.isfile(fp):
            try:
                return ImageFont.truetype(fp, size), True
            except Exception:
                continue
    try:
        return ImageFont.load_default(), True
    except Exception:
        return None, False

def draw_text_pil(cv_img, texts, cv2, np):
    """texts: [(x, y, 文本, 字号)] —— 用 Pillow 画中文，失败返回原图。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    rgb = cv2.cvtColor(cv_img, cv2.COLOR_BGR2RGB)
    pil = Image.fromarray(rgb)
    drw = ImageDraw.Draw(pil)
    ok = False
    for x, y, text, size in texts:
        font, has = _font(size)
        if not has:
            return None
        try:
            bbox = drw.textbbox((x, y), text, font=font)
        except Exception:
            bbox = (x, y, x + len(text) * size // 2, y + size)
        # 半透明底衬，保证在深色/浅色背景上都看得清
        pad = max(3, size // 6)
        drw.rectangle([bbox[0] - pad, bbox[1] - pad, bbox[2] + pad, bbox[3] + pad],
                      fill=(0, 0, 0))
        drw.text((x, y), text, font=font, fill=(255, 255, 255))
        ok = True
    if not ok:
        return None
    return cv2.cvtColor(np.array(pil), cv2.COLOR_RGB2BGR)

def render_room(img, room, polys, cv2, np, label_style="auto"):
    """在图上画多边形。返回 (img, used_ascii_label)"""
    h, w = img.shape[:2]
    overlay = img.copy()
    for poly in polys:
        pts = np.array(poly, dtype=np.int32)
        cv2.fillPoly(overlay, [pts], FILL)
    img = cv2.addWeighted(overlay, 0.25, img, 0.75, 0)

    for pi, poly in enumerate(polys, 1):
        pts = np.array(poly, dtype=np.int32)
        cv2.polylines(img, [pts], True, BLUE, 2, cv2.LINE_AA)   # 实线蓝框
        for (x, y) in poly:
            cv2.circle(img, (x, y), 4, BLUE, -1, cv2.LINE_AA)

    size = max(18, int(h / 42))
    texts = [(int(w * 0.015) + 4, int(h * 0.02) + 4,
              f"{room}  ·  {len(polys)} 个区域  ·  共 {sum(len(p) for p in polys)} 顶点", size)]
    small = max(14, int(size * 0.75))
    for pi, poly in enumerate(polys, 1):
        x, y = poly[0]
        texts.append((int(x) + 6, int(y) + 4, f"P{pi} {len(poly)}点", small))

    if label_style in ("auto", "cn"):
        out = draw_text_pil(img, texts, cv2, np)
        if out is not None:
            return out, False
        if label_style == "cn":
            print("[警告] Pillow 中文渲染不可用，退回 ASCII 标签")

    # 退化：cv2.putText（仅 ASCII）
    cv2.putText(img, f"{sum(len(p) for p in polys)} pts / {len(polys)} zones", (10, size + 8),
                cv2.FONT_HERSHEY_SIMPLEX, size / 34.0, (255, 255, 255), 2, cv2.LINE_AA)
    for pi, poly in enumerate(polys, 1):
        x, y = poly[0]
        cv2.putText(img, f"P{pi}:{len(poly)}", (int(x) + 6, int(y) + size // 2),
                    cv2.FONT_HERSHEY_SIMPLEX, small / 34.0, (255, 255, 255), 2, cv2.LINE_AA)
    return img, True

def safe_name(s):
    bad = '\\/:*?"<>|\r\n\t'
    out = "".join("_" if ch in bad else ch for ch in str(s)).strip(" .")
    return out or "unnamed"

def imread_unicode(path, cv2, np):
    try:
        with open(path, "rb") as f:
            buf = np.frombuffer(f.read(), dtype=np.uint8)
        return cv2.imdecode(buf, cv2.IMREAD_COLOR)
    except Exception:
        return None

def imwrite_unicode(path, img, cv2):
    ext = os.path.splitext(path)[1] or ".jpg"
    ok, buf = cv2.imencode(ext, img, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
    if not ok:
        return False
    with open(path, "wb") as f:
        f.write(buf.tobytes())
    return True

# ---------------------------------------------------------------- 主流程
def main(argv=None):
    ap = argparse.ArgumentParser(description="把 seat-zones.json 的多边形叠加到教室图上")
    ap.add_argument("--zones", default=DEF_ZONES, help=f"座位区 JSON（默认 {DEF_ZONES}）")
    ap.add_argument("--images", default=DEF_IMAGES, help=f"教室图片目录（默认 {DEF_IMAGES}）")
    ap.add_argument("--out", default=DEF_OUT, help=f"输出目录（默认 {DEF_OUT}）")
    ap.add_argument("--list-missing", action="store_true", help="额外列出 有图没区域 / 有区域没图")
    ap.add_argument("--label", default="auto", choices=["auto", "cn", "ascii"],
                    help="文字标签：cn 中文（PIL）/ ascii（cv2）/ auto（默认）")
    ap.add_argument("--all", action="store_true", help="同一教室多张图时全部渲染（默认只渲第一张）")
    args = ap.parse_args(argv)

    try:
        import cv2
        import numpy as np
    except Exception as e:
        print(f"[错误] 需要 cv2 + numpy：{type(e).__name__}: {e}")
        return 2

    zones, problems = load_zones(args.zones)
    for p in problems:
        print(f"[警告] {p}")
    if not zones:
        print("[提示] 目录为空，请先跑 collect_front_snaps.py / 用 tools/zone_editor.html 画区域")
        print(f"       座位区文件：{args.zones}")
        return 0
    if not os.path.isdir(args.images):
        print(f"[提示] 图片目录不存在：{args.images}")
        print("       目录为空，请先跑 collect_front_snaps.py")
        return 0
    images = list_images(args.images)
    if not images:
        print(f"[提示] 目录为空，请先跑 collect_front_snaps.py（{args.images} 里没有图片）")
        return 0

    os.makedirs(args.out, exist_ok=True)
    ascii_rooms = []
    rendered = 0

    for room in sorted(zones):
        polys = zones[room]
        matched = match_images(room, images)
        if not matched:
            print(f"[跳过] {room}：图目录里没有对应图片")
            continue
        targets = matched if args.all else matched[:1]
        for k, img_path in enumerate(targets):
            img = imread_unicode(img_path, cv2, np)
            if img is None:
                print(f"[跳过] {img_path} 读取失败")
                continue
            out_img, ascii_used = render_room(img, room, polys, cv2, np, args.label)
            if ascii_used and room not in ascii_rooms:
                ascii_rooms.append(room)
            if k == 0:
                out_path = os.path.join(args.out, safe_name(room) + ".jpg")
            else:
                stem = os.path.splitext(os.path.basename(img_path))[0]
                out_path = os.path.join(args.out, f"{safe_name(room)}__{safe_name(stem)}.jpg")
            if imwrite_unicode(out_path, out_img, cv2):
                rendered += 1
                h, w = out_img.shape[:2]
                print(f"[渲染] {room} <- {os.path.basename(img_path)} "
                      f"({len(polys)} 多边形 / {sum(len(p) for p in polys)} 顶点) -> "
                      f"{rel_display(out_path)}  {w}x{h}")
            else:
                print(f"[失败] 写不出 {out_path}")

    if ascii_rooms:
        print(f"[提示] 以下教室的中文名用 ASCII 标签代替（--label ascii，或 Pillow 不可用）：{'、'.join(ascii_rooms)}")

    if args.list_missing:
        print("")
        # 有图但没画区域
        matched_names = set()
        for room in zones:
            for p in match_images(room, images):
                matched_names.add(p)
        no_zone = [p for p in images if p not in matched_names]
        print(f"[有图但没画区域] {len(no_zone)} 张")
        for p in no_zone[:50]:
            print(f"  - {rel_display(p)}")
        if len(no_zone) > 50:
            print(f"  … 其余 {len(no_zone) - 50} 张省略")
        # 有区域但没图
        no_img = [r for r in sorted(zones) if not match_images(r, images)]
        print(f"[有区域但没图] {len(no_img)} 间")
        for r in no_img:
            print(f"  - {r}（{len(zones[r])} 个多边形）")

    print("")
    print(f"[完成] 渲染 {rendered} 张，输出目录 {args.out}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
