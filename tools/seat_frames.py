# -*- coding: utf-8 -*-
"""把 36 间教室的「最佳抓拍帧」拉下来，拼成带标签的对照表，供人工/AI 逐间数座位。

用法：
    python tools/seat_frames.py                 # 拉全量 → %TEMP%/seat-frames/ 与 9 张 2x2 对照表
    python tools/seat_frames.py --per 2         # 每张表 2 间（更大更清楚）
    python tools/seat_frames.py --rooms 崇德楼107,明德楼110

输入：data/fixtures/attendance-2026-11-01.trim.json 里每间教室「识别人数最多」的抓拍
输出：<tmp>/seat-frames/<room>.jpg + <tmp>/seat-sheets/sheet-N.png + manifest.json
"""
import argparse
import io
import json
import os
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:
    print("需要 Pillow：pip install pillow")
    sys.exit(1)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = "http://<SERVER_HOST>:8090"
TMP = os.path.join(os.environ.get("TEMP") or "/tmp", "seat-frames")
SHEETS = os.path.join(os.environ.get("TEMP") or "/tmp", "seat-sheets")


def load_targets(only=None, mode="max"):
    rows = json.load(open(os.path.join(ROOT, "data", "fixtures", "attendance-2026-11-01.trim.json"), encoding="utf-8"))["rows"]
    best = {}
    for r in rows:
        if r.get("status") != "ok" or not r.get("snapUrl"):
            continue
        cur = best.get(r["room"])
        p = int(r["present"] or 0)
        # mode=max：人最多的一帧（看得到使用情况）；mode=min：人最少的一帧（数座位最清楚）
        better = (cur is None) or (p > cur["present"] if mode == "max" else p < cur["present"])
        if better:
            best[r["room"]] = {"room": r["room"], "url": BASE + r["snapUrl"], "at": r["createdAt"], "present": p}
    out = [best[k] for k in sorted(best)]
    if only:
        want = set(x.strip() for x in only.split(",") if x.strip())
        out = [x for x in out if x["room"] in want]
    return out


def fetch(t):
    path = os.path.join(TMP, t["room"] + ".jpg")
    if os.path.exists(path) and os.path.getsize(path) > 10240:
        t["file"] = path
        return t
    req = urllib.request.Request(t["url"], headers={"User-Agent": "seat-frames/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read()
    with open(path, "wb") as f:
        f.write(data)
    t["file"] = path
    return t


def sheet(items, idx, per, cell_w=960, cell_h=540, label_h=30):
    cols = 2
    rows = (len(items) + cols - 1) // cols
    W, H = cell_w * cols, (cell_h + label_h) * rows
    canvas = Image.new("RGB", (W, H), (18, 27, 36))
    draw = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 20)
        small = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 15)
    except Exception:
        font = small = ImageFont.load_default()
    for i, t in enumerate(items):
        c, r = i % cols, i // cols
        x, y = c * cell_w, r * (cell_h + label_h)
        try:
            im = Image.open(t["file"]).convert("RGB")
            im.thumbnail((cell_w, cell_h), Image.LANCZOS)
            canvas.paste(im, (x + (cell_w - im.width) // 2, y + label_h + (cell_h - im.height) // 2))
        except Exception as e:
            draw.text((x + 10, y + label_h + 10), "load error: %s" % e, fill=(255, 120, 120), font=small)
        draw.rectangle([x, y, x + cell_w, y + label_h], fill=(13, 42, 68))
        draw.text((x + 10, y + 5), "%s   识别 %d 人   %s" % (t["room"], t["present"], t["at"][11:16]), fill=(255, 255, 255), font=font)
    out = os.path.join(SHEETS, "sheet-%d.png" % idx)
    canvas.save(out, quality=92)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--per", type=int, default=4)
    ap.add_argument("--rooms", default="")
    ap.add_argument("--mode", choices=["max", "min"], default="max", help="max=人最多的一帧；min=人最少的一帧（数座位用）")
    a = ap.parse_args()
    global TMP, SHEETS
    base_tmp = os.environ.get("TEMP") or "/tmp"
    TMP = os.path.join(base_tmp, "seat-frames-" + a.mode)
    SHEETS = os.path.join(base_tmp, "seat-sheets-" + a.mode)
    os.makedirs(TMP, exist_ok=True)
    os.makedirs(SHEETS, exist_ok=True)
    targets = load_targets(a.rooms or None, a.mode)
    with ThreadPoolExecutor(max_workers=8) as ex:
        targets = list(ex.map(fetch, targets))
    ok = [t for t in targets if t.get("file")]
    print("抓拍：%d 间（失败 %d）" % (len(ok), len(targets) - len(ok)))
    made = []
    for i in range(0, len(ok), a.per):
        made.append(sheet(ok[i:i + a.per], i // a.per + 1, a.per))
    json.dump(targets, open(os.path.join(TMP, "manifest.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    for m in made:
        print(m)
    print("帧目录：" + TMP)


if __name__ == "__main__":
    main()
