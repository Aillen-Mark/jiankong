#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""三种计数配置的快测对比（quick30 图集）。

跑法
----
    python tools/quick_compare.py
    python tools/quick_compare.py --dir data/attendance-dataset/quick30 --limit 30

输入
----
`data/attendance-dataset/quick30/` 下的图片（jpeg/png/bmp）。教室名从文件名推断：
`教学4楼4230_20261030-101500.jpg` -> `教学4楼4230`（下划线前第一段）。
也支持 `data/attendance-dataset/manifest.json` 里给 images[].file/room。

三种配置（统一 conf=0.35、nms=0.5）
----------------------------------
    C1  整图 960      tiles=1x1, input_size=960
    C2  切图 2x2@640  tiles=2x2, input_size=640
    C3  切图 3x2@640  tiles=3x2, input_size=640

输出
----
- `reports/quick_compare.html`：每张图一行，3 个画框缩略图并排（base64 内嵌，单文件可直接发人）；
  表头显示每种配置的平均耗时。
- `reports/quick_compare.csv`：`image,room,C1,C2,C3,person_C1,truth`
  - C1/C2/C3  = 三种配置的人数
  - person_C1 = C1 配置下**未做座位区过滤的原始人头框数**（用来判断座位区会不会把真人吃掉）
  - truth     = 人工真值，留空给人数；**重跑本脚本会保留已填的 truth**，不会覆盖你的工作量

口径提醒
--------
本脚本只出数，不做阈值选择：选阈值/选配置走 tools/bench_count.py，
评测用 tools/quick_score.py。
"""
import argparse
import base64
import csv
import json
import os
import sys
import time

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from count_worker import (  # noqa: E402  同目录复用降级实现与工具函数
    _FallbackCounter,
    draw_fallback,
    imread_u,
    log,
    result_stats,
)

CONFIGS = {
    "C1": {"desc": "整图 960", "tiles": (1, 1), "size": 960},
    "C2": {"desc": "切图 2x2@640", "tiles": (2, 2), "size": 640},
    "C3": {"desc": "切图 3x2@640", "tiles": (3, 2), "size": 640},
}
IMG_EXTS = (".jpg", ".jpeg", ".png", ".bmp")


def build_counter(model, tiles, size, conf, nms, overlap=0.2):
    """优先 count_lib.Counter，没有就用 count_worker 里的降级实现（同一套契约）。"""
    try:
        import count_lib
        return count_lib.Counter(model, person_cls=0, input_size=size, conf=conf,
                                 nms=nms, tiles=tiles, overlap=overlap), "count_lib"
    except Exception:  # noqa: BLE001
        return _FallbackCounter(model, person_cls=0, input_size=size, conf=conf,
                                nms=nms, tiles=tiles, overlap=overlap), "fallback"


def get_draw(impl):
    if impl == "count_lib":
        try:
            import count_lib
            if hasattr(count_lib, "draw"):
                return count_lib.draw
        except Exception:  # noqa: BLE001
            pass
    return draw_fallback


def room_of(path, manifest):
    """教室名：manifest 优先，其次文件名下划线前第一段。"""
    base = os.path.basename(path)
    if manifest and base in manifest:
        return manifest[base] or ""
    stem = os.path.splitext(base)[0]
    return stem.split("_")[0].strip()


def load_manifest(dataset_dir):
    """manifest.json 可选：{"images":[{"file":"x.jpg","room":"教学4楼4230",...}]}"""
    path = os.path.join(dataset_dir, "manifest.json")
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
    except Exception:  # noqa: BLE001
        return out
    for it in obj.get("images") or []:
        f = it.get("file") or it.get("name")
        if f:
            out[os.path.basename(f)] = it.get("room") or ""
    return out


def read_truth(csv_path):
    """重跑时保留人工填过的 truth（按 image 名对齐）。"""
    truth = {}
    if not os.path.isfile(csv_path):
        return truth
    try:
        with open(csv_path, encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                t = (row.get("truth") or "").strip()
                if t:
                    truth[row.get("image")] = t
    except Exception:  # noqa: BLE001
        pass
    return truth


def thumb_b64(img, width=340, quality=72):
    h, w = img.shape[:2]
    if w > width:
        img = cv2.resize(img, (width, max(1, int(round(h * width / w)))))
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    if not ok:
        return ""
    return "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode("ascii")


def find_images(dataset_dir, limit=0):
    if not os.path.isdir(dataset_dir):
        return []
    files = sorted(os.path.join(dataset_dir, f) for f in os.listdir(dataset_dir)
                   if f.lower().endswith(IMG_EXTS))
    return files[:limit] if limit else files


HTML_HEAD = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>出勤计数配置快测 · quick_compare</title>
<style>
 body{font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;margin:0;background:#f6f7f9;color:#1f2430}
 h1{font-size:19px;margin:18px 20px 6px}
 .meta{margin:0 20px 14px;color:#5b6472;font-size:13px;line-height:1.7}
 .meta b{color:#1f2430}
 table{border-collapse:collapse;width:calc(100% - 40px);margin:0 20px 30px;background:#fff;
       box-shadow:0 1px 3px rgba(0,0,0,.08);border-radius:6px;overflow:hidden}
 th,td{border-bottom:1px solid #eceff3;padding:8px 10px;font-size:13px;vertical-align:top}
 th{background:#fafbfc;text-align:left;font-weight:600;position:sticky;top:0}
 td.img{width:210px;font-size:12px;color:#5b6472;word-break:break-all}
 td.cell{text-align:center}
 .num{font-size:20px;font-weight:700;color:#1a7f37}
 .num.zero{color:#9aa4b2}
 .raw{font-size:11px;color:#8b95a5}
 .ms{font-size:11px;color:#5b6472}
 img{max-width:340px;border-radius:4px;display:block;margin:0 auto 3px;border:1px solid #e6e9ef}
 .warn{color:#b42318}
</style></head><body>
"""


def main():
    ap = argparse.ArgumentParser(description="三种计数配置快测对比（quick30）")
    ap.add_argument("--root", default=".")
    ap.add_argument("--dir", default=os.path.join("data", "attendance-dataset", "quick30"))
    ap.add_argument("--out-dir", default="reports")
    ap.add_argument("--model", default=os.path.join("data", "models", "count", "yolox_s.onnx"))
    ap.add_argument("--conf", type=float, default=0.35)
    ap.add_argument("--nms", type=float, default=0.5)
    ap.add_argument("--overlap", type=float, default=0.2)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--no-html", action="store_true", help="只出 csv，不生成 html")
    args = ap.parse_args()

    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    cv2.setNumThreads(1)

    root = os.path.abspath(args.root)
    dataset_dir = args.dir if os.path.isabs(args.dir) else os.path.join(root, args.dir)
    out_dir = args.out_dir if os.path.isabs(args.out_dir) else os.path.join(root, args.out_dir)
    model = args.model if os.path.isabs(args.model) else os.path.join(root, args.model)
    os.makedirs(out_dir, exist_ok=True)
    csv_path = os.path.join(out_dir, "quick_compare.csv")
    html_path = os.path.join(out_dir, "quick_compare.html")

    images = find_images(dataset_dir, args.limit)
    if not images:
        log(f"目录里没有图片: {dataset_dir}")
        log("提示：把待测图放进该目录（或 --dir 指到别处）")
        return 2
    log(f"图集 {len(images)} 张 · 模型 {os.path.basename(model)} · conf {args.conf} nms {args.nms}")

    counters, impls = {}, {}
    for name, cfg in CONFIGS.items():
        counters[name], impls[name] = build_counter(model, cfg["tiles"], cfg["size"],
                                                    args.conf, args.nms, args.overlap)
    impl = "count_lib" if any(v == "count_lib" for v in impls.values()) else "fallback"
    draw = get_draw(impl)
    log(f"计数实现={impl}（{'/'.join(f'{k}:{v}' for k, v in impls.items())}）")

    manifest = load_manifest(dataset_dir)
    truth_old = read_truth(csv_path)

    rows, stats = [], {k: {"ms": [], "cnt": []} for k in CONFIGS}
    t_all = time.time()
    for i, path in enumerate(images, 1):
        img = imread_u(path)
        base = os.path.basename(path)
        room = room_of(path, manifest)
        if img is None:
            log(f"  {i}/{len(images)} {base} 读取失败，跳过")
            rows.append({"image": base, "room": room, "C1": "", "C2": "", "C3": "",
                         "person_C1": "", "truth": truth_old.get(base, ""), "_skip": True})
            continue
        cell, counts, raw_c1 = {}, {}, ""
        for name, cfg in CONFIGS.items():
            try:
                t0 = time.time()
                res = counters[name].count(img)
                el = (time.time() - t0) * 1000.0
                n, sc, raw_n = result_stats(res)
                counts[name] = n
                stats[name]["ms"].append(el)
                stats[name]["cnt"].append(n)
                if name == "C1":
                    raw_c1 = raw_n
                try:
                    cell[name] = {"count": n, "ms": round(el, 0),
                                  "raw": raw_n, "score": round(sc, 3),
                                  "b64": thumb_b64(draw(img, res, None))}
                except Exception as e:  # noqa: BLE001
                    log(f"  {base} {name} 画框失败: {e}")
                    cell[name] = {"count": n, "ms": round(el, 0), "raw": raw_n,
                                  "score": round(sc, 3), "b64": ""}
            except Exception as e:  # noqa: BLE001
                log(f"  {base} {name} 计数失败: {type(e).__name__}: {e}")
                counts[name] = None
                cell[name] = {"count": None, "ms": 0, "raw": "", "score": 0.0, "b64": ""}
        log(f"  {i}/{len(images)} {base} room={room} "
            + " ".join(f"{k}={v}" for k, v in counts.items())
            + f"  (C1 raw {raw_c1})")
        rows.append({"image": base, "room": room,
                     "C1": "" if counts.get("C1") is None else counts["C1"],
                     "C2": "" if counts.get("C2") is None else counts["C2"],
                     "C3": "" if counts.get("C3") is None else counts["C3"],
                     "person_C1": raw_c1, "truth": truth_old.get(base, ""),
                     "_cell": cell})

    # ---- csv（truth 保留人工填写值）
    with open(csv_path, "w", encoding="utf-8", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=["image", "room", "C1", "C2", "C3",
                                           "person_C1", "truth"])
        wr.writeheader()
        for r in rows:
            wr.writerow({k: r.get(k, "") for k in wr.fieldnames})
    log(f"已写 {csv_path}")

    def avg(v):
        return round(sum(v) / len(v), 1) if v else 0.0

    if not args.no_html:
        avg_ms = {k: avg(v["ms"]) for k, v in stats.items()}
        head = ["<h1>出勤计数 · 三配置快测（quick_compare）</h1>",
                '<div class="meta">',
                f"图集：<b>{os.path.basename(dataset_dir)}</b> · {len(images)} 张 · "
                f"模型 <b>{os.path.basename(model)}</b> · conf <b>{args.conf}</b> · "
                f"nms <b>{args.nms}</b> · 实现 <b>{impl}</b><br>",
                "平均耗时："
                + " · ".join(f"<b>{k}</b> {CONFIGS[k]['desc']} <b>{avg_ms[k]} ms</b>"
                             for k in CONFIGS) + "<br>",
                "<code>person_C1</code> = C1 未做座位区过滤的原始人头框数；"
                "<code>truth</code> 请在 <code>reports/quick_compare.csv</code> 里人工填，"
                "填完跑 <code>python tools/quick_score.py</code> 出排名。",
                "</div>",
                "<table><thead><tr><th>图片 / 教室</th>"]
        for k in CONFIGS:
            head.append(f"<th>{k} · {CONFIGS[k]['desc']}<br><span class='raw'>"
                        f"平均 {avg_ms[k]} ms</span></th>")
        head.append("</tr></thead><tbody>")
        body = []
        for r in rows:
            cell = r.get("_cell") or {}
            body.append("<tr>")
            body.append(f"<td class='img'><b>{r['image']}</b><br>{r.get('room') or '—'}"
                        f"<br>truth=<b>{r.get('truth') or '待填'}</b></td>")
            for k in CONFIGS:
                c = cell.get(k) or {}
                if r.get("_skip"):
                    body.append("<td class='cell'>—</td>")
                    continue
                # C1 的原始框数放在 C1 格子里，方便对照"座位区吃掉了多少"
                raw = f"<br><span class='raw'>raw {c.get('raw')}</span>" if k == "C1" else ""
                zero = " zero" if (c.get("count") in (0, None)) else ""
                img_html = (f"<img src='{c.get('b64')}' alt='{k}'>" if c.get("b64") else
                            "<div class='warn'>无图</div>")
                body.append(f"<td class='cell'>{img_html}"
                            f"<div class='num{zero}'>{c.get('count') if c.get('count') is not None else '—'}</div>"
                            f"<div class='ms'>{c.get('ms')} ms</div>{raw}</td>")
            body.append("</tr>")
        html = (HTML_HEAD + "\n".join(head) + "\n" + "\n".join(body)
                + "\n</tbody></table></body></html>\n")
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(html)
        log(f"已写 {html_path}（单文件，可直接发给同事）")

    # 控制台小结
    log(f"完成 {len(images)} 张，用时 {time.time() - t_all:.1f}s")
    for k in CONFIGS:
        v = stats[k]["cnt"]
        if v:
            log(f"  {k} {CONFIGS[k]['desc']}: 平均 {avg(stats[k]['ms'])}ms/张，"
                f"计数 min {min(v)} / 中位 {int(np.median(v))} / max {max(v)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
