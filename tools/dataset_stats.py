#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
T1-2【采集统计】盘一遍已抓到的前摄数据集：按教室 x 日期数张数，报 stale / 失败 / 覆盖率。

为什么要这一步：采集要跑 5-7 个工作日，每天都要知道「哪间教室断了、旧帧有多少、
覆盖率够不够」。没有这张表，模型训练前才发现某个楼一整天没图就晚了。

识别的文件名（两种都是本模块的采集脚本产物，纯靠文件名解析，不读图）：
  collect_front_snaps.py : {教室名}_{YYYY-MM-DD}_{jc}_{i}.jpg
  quick_snap.py          : {教室名}_{YYYYMMDD}_{HHMMSS}.jpg

统计口径：
  · stale 张数取自 `_manifest.csv` 的 stale 列（采集脚本只把新鲜帧写进数据集，
    所以正常应为 0；被丢弃的旧帧次数看 `_failed.csv` 里 stale=1 的条数）
  · 覆盖率以 `data/classrooms.json` 的 36 间为分母

用法:
    python3 tools/dataset_stats.py
    python3 tools/dataset_stats.py --dir data/attendance-dataset/quick30
    python3 tools/dataset_stats.py --dir /tmp/probe_test      # 勘察图没有日期，会记成「未识别命名」

产物:
    reports/dataset_stats.md（同时把表打到 stdout）
"""
import argparse
import csv
import json
import os
import re
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORT_DIR = os.path.join(ROOT, "reports")
IMG_EXT = (".jpg", ".jpeg", ".png")

# 两种采集脚本的文件名，用正则解析（教室名里不会有下划线，但用 .+ 更稳）
RE_T11 = re.compile(r"^(?P<room>.+)_(?P<date>\d{4}-\d{2}-\d{2})_(?P<jc>\d+)_(?P<i>\d+)$")
RE_QUICK = re.compile(r"^(?P<room>.+)_(?P<stamp>\d{8})_(?P<hms>\d{6})(?:_(?P<dup>\d+))?$")


def parse_name(filename):
    """解析文件名 -> (教室, 日期 YYYY-MM-DD, 节次, 序号)；解析不了返回 None。

    {教室名}_{YYYY-MM-DD}_{jc}_{i}.jpg   -> (教室, 日期, jc, i)
    {教室名}_{YYYYMMDD}_{HHMMSS}.jpg     -> (教室, 日期, "", HHMMSS)
    {教室名}_{YYYYMMDD}_{HHMMSS}_{n}.jpg -> 同一秒重抓的补号，仍按同一天计数
    其他命名（例如勘察图「教室名.jpg」）返回 None，统计里单列为「命名无法解析」。
    """
    stem, ext = os.path.splitext(filename)
    if ext.lower() not in IMG_EXT:
        return None
    m = RE_T11.match(stem)
    if m:
        return (m.group("room"), m.group("date"), m.group("jc"), m.group("i"))
    m = RE_QUICK.match(stem)
    if m:
        s = m.group("stamp")
        return (m.group("room"), "%s-%s-%s" % (s[:4], s[4:6], s[6:8]), "", m.group("hms"))
    return None


def read_csv_rows(path):
    """按 utf-8-sig / utf-8 / gbk 依次尝试读 CSV，返回 (header, rows)。"""
    if not os.path.exists(path):
        return [], []
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            with open(path, "r", encoding=enc, newline="") as f:
                reader = csv.reader(f)
                rows = [r for r in reader if r and any((c or "").strip() for c in r)]
            if not rows:
                return [], []
            header = [(c or "").strip().lower() for c in rows[0]]
            return header, rows[1:]
        except (UnicodeDecodeError, OSError):
            continue
    return [], []


def col(header, name):
    try:
        return header.index(name)
    except ValueError:
        return -1


def cell(row, idx):
    return (row[idx] if 0 <= idx < len(row) else "").strip()


def load_manifest(path):
    """读 _manifest.csv -> {总数, stale 数, 按 (教室, 日期) 计数}，字段名兼容两种表结构。"""
    header, rows = read_csv_rows(path)
    out = {"rows": 0, "stale": 0, "by_key": {}, "has": False}
    if not header:
        return out
    out["has"] = True
    i_room = col(header, "room")
    i_date = col(header, "date")
    i_stale = col(header, "stale")
    i_ts = col(header, "ts")
    i_file = col(header, "file")
    for row in rows:
        out["rows"] += 1
        room = cell(row, i_room)
        date = cell(row, i_date)
        if not date and i_ts >= 0:
            date = cell(row, i_ts)[:10]
        if not date and i_file >= 0:
            parsed = parse_name(cell(row, i_file))
            date = parsed[1] if parsed else ""
        if cell(row, i_stale) in ("1", "true", "True", "yes"):
            out["stale"] += 1
        if room:
            key = (room, date or "-")
            out["by_key"][key] = out["by_key"].get(key, 0) + 1
    return out


def count_images(directory):
    """扫目录，返回 (计数 {(教室,日期): n}, 未识别文件名列表)。"""
    counter, unparsed = {}, []
    try:
        names = sorted(os.listdir(directory))
    except (IOError, OSError):
        return counter, unparsed
    for name in names:
        path = os.path.join(directory, name)
        if not os.path.isfile(path):
            continue
        if os.path.splitext(name)[1].lower() not in IMG_EXT:
            continue
        parsed = parse_name(name)
        if not parsed:
            unparsed.append(name)
            continue
        room, date = parsed[0], parsed[1]
        key = (room, date)
        counter[key] = counter.get(key, 0) + 1
    return counter, unparsed


def load_room_names():
    try:
        with open(os.path.join(ROOT, "data", "classrooms.json"), encoding="utf-8") as f:
            return [r.get("name") for r in (json.load(f).get("rooms") or []) if r.get("name")]
    except (IOError, OSError, ValueError):
        return []


def build_matrix(counter):
    rooms = sorted(set(k[0] for k in counter))
    dates = sorted(set(k[1] for k in counter))
    return rooms, dates


def render_markdown(target_dir, counter, unparsed, manifest, failed_rows, failed_stale,
                    nocam_rows, room_names):
    rooms, dates = build_matrix(counter)
    total = sum(counter.values())
    lines = []
    lines.append("# T1-2 采集统计")
    lines.append("")
    lines.append("- 统计目录：`%s`" % target_dir)
    lines.append("- 生成时间（系统时钟）：%s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    lines.append("- 图片总数（按文件名解析成功）：%d" % total)
    lines.append("- 覆盖教室数：%d / %d" % (len(rooms), len(room_names) or len(rooms)))
    lines.append("- 覆盖日期数：%d（%s）"
                 % (len(dates), "、".join(dates) if dates else "无"))
    lines.append("")
    lines.append("## 教室 x 日期 张数")
    lines.append("")
    head = ["教室"] + dates + ["合计"]
    lines.append("| " + " | ".join(head) + " |")
    lines.append("|" + "---|" * len(head))
    col_total = [0] * len(dates)
    for room in rooms:
        cells = [room]
        row_sum = 0
        for j, d in enumerate(dates):
            n = counter.get((room, d), 0)
            col_total[j] += n
            row_sum += n
            cells.append(str(n) if n else "-")
        cells.append(str(row_sum))
        lines.append("| " + " | ".join(cells) + " |")
    tail = ["合计"] + [str(x) for x in col_total] + [str(total)]
    lines.append("| " + " | ".join(tail) + " |")
    lines.append("")

    lines.append("## 质量与完整性")
    lines.append("")
    lines.append("| 指标 | 数值 | 说明 |")
    lines.append("|---|---|---|")
    if manifest["has"]:
        ratio = (manifest["stale"] * 100.0 / manifest["rows"]) if manifest["rows"] else 0.0
        lines.append("| stale 张数 | %d / %d（%.1f%%） | 取自 `_manifest.csv` 的 stale=1；"
                     "采集脚本只收新鲜帧，正常应为 0 |" % (manifest["stale"], manifest["rows"], ratio))
    else:
        lines.append("| stale 张数 | 无 `_manifest.csv` | 该目录没有采集清单，stale 无从统计 |")
    lines.append("| `_failed.csv` 条数 | %d | 抓图失败 / 旧帧重取耗尽的课次 |" % failed_rows)
    lines.append("| 其中旧帧丢弃 | %d | `_failed.csv` 里 stale=1 的条数（被挡住没进数据集） |"
                 % failed_stale)
    lines.append("| `_no_camera.csv` 条数 | %d | 中枢里查不到前摄 id 的教室 |" % nocam_rows)
    lines.append("| 命名无法解析的图 | %d | 勘察图（如 `教室名.jpg`）会落在这里 |" % len(unparsed))
    lines.append("")

    lines.append("## 覆盖情况")
    lines.append("")
    lines.append("**已覆盖（%d 间）**：%s" % (len(rooms), "、".join(rooms) or "无"))
    lines.append("")
    missing = [n for n in room_names if n not in rooms]
    lines.append("**未覆盖（%d 间）**：%s" % (len(missing), "、".join(missing) or "无"))
    lines.append("")
    if unparsed:
        sample = "、".join(unparsed[:10])
        lines.append("未识别命名的文件示例：%s%s"
                     % (sample, "…" if len(unparsed) > 10 else ""))
        lines.append("")
    lines.append("## 判读建议")
    lines.append("")
    lines.append("1. 单日单间张数应为「课次数 x shots」；明显偏少的教室先查 `_failed.csv` 的原因列。")
    lines.append("2. stale 一直为 0 且 `_failed.csv` 里 stale 丢弃数很高，说明暖机逻辑在起作用，"
                 "不是数据没问题——那批课次的数据是缺的。")
    lines.append("3. 课表里没排课的教室不会有图（教务数据缺口），这些教室得靠人工/换时段补。")
    lines.append("")
    return "\n".join(lines), total, rooms, dates


def main():
    ap = argparse.ArgumentParser(description="T1-2 采集统计：教室 x 日期张数 + stale / 失败 / 覆盖率")
    ap.add_argument("--dir", default=os.path.join("data", "attendance-dataset", "raw"),
                    help="数据集目录，默认 data/attendance-dataset/raw")
    ap.add_argument("--report", default=os.path.join(REPORT_DIR, "dataset_stats.md"),
                    help="Markdown 报告路径，默认 reports/dataset_stats.md")
    args = ap.parse_args()

    target = args.dir if os.path.isabs(args.dir) else os.path.join(ROOT, args.dir)
    target = os.path.abspath(target)          # 统一成绝对路径，报告里才看得懂
    if not os.path.isdir(target):
        print("目录不存在：%s" % target)
        print("先跑采集（collect_front_snaps.py / quick_snap.py），或用 --dir 指定已有目录。")
        return 1

    counter, unparsed = count_images(target)
    manifest = load_manifest(os.path.join(target, "_manifest.csv"))

    f_header, f_rows = read_csv_rows(os.path.join(target, "_failed.csv"))
    i_stale = col(f_header, "stale")
    failed_stale = sum(1 for r in f_rows if cell(r, i_stale) in ("1", "true", "True", "yes"))

    n_header, n_rows = read_csv_rows(os.path.join(target, "_no_camera.csv"))

    room_names = load_room_names()
    md, total, rooms, dates = render_markdown(
        target, counter, unparsed, manifest, len(f_rows), failed_stale, len(n_rows), room_names)

    print(md)

    report = args.report if os.path.isabs(args.report) else os.path.join(ROOT, args.report)
    try:
        os.makedirs(os.path.dirname(os.path.abspath(report)), exist_ok=True)
        with open(report, "w", encoding="utf-8", newline="\n") as f:
            f.write(md + "\n")
        print("报告已写入：%s" % report)
    except (IOError, OSError) as e:
        print("报告写入失败：%s" % e)
        return 1
    return 0


def _run():
    """入口兜底：管道被下游提前关闭时安静退出。"""
    try:
        return main()
    except BrokenPipeError:
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except Exception:                     # noqa: BLE001
            pass
        return 0
    except KeyboardInterrupt:
        print("\n已中断")
        return 130


if __name__ == "__main__":
    raise SystemExit(_run())
