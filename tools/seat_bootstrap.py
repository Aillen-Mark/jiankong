# -*- coding: utf-8 -*-
"""座位数「预填」生成器（R1 辅助）—— 在没有现场数据时，给出一份**可核对的初值**。

⚠️ 这不是实测座位数。规则写在页面上也写在输出文件里：
   座位初值 = max(画面可见座位数, 4 天到课峰值 × 1.05)，向上取到 4 的倍数
   · 到课峰值：/opt/reid-web/data/attendance/*.jsonl 里每间教室的最大 present（客观事实，硬下限）
   · 画面可见座位：人工/模型从「空教室抓拍」里数出来的（粗估，±1 排）
   两个都是**下限**，所以结果只会偏小、不会偏大；验收前必须现场核一遍。

用法：
    python tools/seat_bootstrap.py --max room-max.json
输出：
    data/seat-counts.proposed.json   契约格式 {"教室名": 120}，确认后改名即生效
    data/seat-counts.evidence.json   逐间证据（峰值/可见数/初值/置信度/依据帧）
    data/seat-counts.tool.json       seat_entry.html 可导入的格式
"""
import argparse
import json
import math
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 从「空教室抓拍」里数出来的可见座位数（粗估，±1 排）。None = 画面看不清，只用峰值推。
VISUAL = {
    "厚德楼102": 48, "厚德楼103": 30, "厚德楼105": 54, "厚德楼106": 24,
    "厚德楼107": 30, "厚德楼306": 40, "厚德楼307": 28, "厚德楼309": 48,
    "崇德楼107": 48, "崇德楼114": 40, "崇德楼116": 40, "崇德楼207": 30,
    "崇德楼218": 40, "崇德楼220": 25, "崇德楼320": 24, "崇德楼322": 30,
    "崇德楼324": 40, "教学4楼4205": 30, "教学4楼4209": 56, "教学4楼4211": 48,
    "教学4楼4230": 32, "教学4楼4304": 28, "明德楼108": 30, "明德楼110": 60,
    "明德楼215": 24, "明德楼220": 25, "明德楼310": 40, "明德楼312": 49,
    "明德楼319": 22, "正德楼103": 32, "正德楼104": 30, "正德楼105": 30,
    "正德楼106": 60, "正德楼108": 60, "正德楼204": 30, "正德楼206": 30,
}


def round4(n):
    return int(math.ceil(n / 4.0) * 4)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--max", required=True, help="每间教室到课峰值的 JSON（ssh 从服务器算出来）")
    ap.add_argument("--frames", default="", help="可选的帧清单 manifest.json（记录依据帧）")
    a = ap.parse_args()

    mx = json.load(open(a.max, encoding="utf-8"))["rooms"]
    cls = json.load(open(os.path.join(ROOT, "data", "classrooms.json"), encoding="utf-8"))["rooms"]
    frames = {}
    if a.frames and os.path.exists(a.frames):
        for t in json.load(open(a.frames, encoding="utf-8")):
            frames[t["room"]] = t

    evidence, contract, tool = {}, {}, {"source": "tools/seat_bootstrap.py", "rooms": []}
    for r in cls:
        name = r["name"]
        m = mx.get(name, {}).get("max", 0)
        v = VISUAL.get(name)
        base = max(m * 1.05, v or 0)
        seats = round4(base) if base > 0 else None
        conf = "低" if (v is None or m == 0) else ("中" if abs((v or 0) - m) <= 12 else "低")
        evidence[name] = {
            "room": name, "building": r.get("building"), "size": r.get("size"),
            "peakObserved": m, "peakSamples": mx.get(name, {}).get("n"),
            "visibleSeats": v, "proposed": seats, "confidence": conf,
            "frame": (frames.get(name) or {}).get("at", ""),
            "method": "max(可见座位, 峰值×1.05) 上取整到 4",
        }
        if seats:
            contract[name] = seats
            tool["rooms"].append({
                "room": name, "building": r.get("building"), "size": r.get("size") or "",
                "seats": seats, "status": "todo",   # 预填但仍标待核
                "note": "预填：峰值 %d 人 / 画面可见 %s 座" % (m, v if v is not None else "—"),
                "sample": "", "sampleAt": (frames.get(name) or {}).get("at", ""), "samplePresent": m,
                "updatedAt": "",
            })

    os.makedirs(os.path.join(ROOT, "data"), exist_ok=True)
    for fn, obj in (("seat-counts.proposed.json", contract),
                    ("seat-counts.evidence.json", evidence),
                    ("seat-counts.tool.json", tool)):
        with open(os.path.join(ROOT, "data", fn), "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)

    print("%-14s %5s %6s %6s %4s" % ("教室", "峰值", "可见", "初值", "置信"))
    for k in sorted(evidence):
        e = evidence[k]
        print("%-14s %5d %6s %6s %4s" % (k, e["peakObserved"], e["visibleSeats"] if e["visibleSeats"] is not None else "—",
                                         e["proposed"] or "—", e["confidence"]))
    print("\n写入 data/seat-counts.{proposed,evidence,tool}.json")
    print("提示：proposed 是契约格式，确认后改名为 seat-counts.json 才会被 server.py 读取")
    return 0


if __name__ == "__main__":
    sys.exit(main())
