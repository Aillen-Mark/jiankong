#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""出勤计数日检：某天的覆盖率体检 + 抽 10 节给人核对。

跑法
----
    python tools/attendance_daily_check.py --date 2026-10-30
    python tools/attendance_daily_check.py --date 2026-10-29 --sample 20 --seed 7

看什么
------
- **应抓拍课次**：当天课表里能落到 36 间改造教室的 (教室, 节次) 唯一组合。
  这是"本服务应该出数"的分母。教室命名两边不同（Excel「教学4楼4230」vs 教务
  「教学四楼4230」），统一 norm_room 后再比，与 count_worker 完全同一口径。
- **ok / 各失败状态**：no_frame（取流失败）、no_camera（不在清单/无前摄/故障）、
  model_error（模型异常）、stale（画面是旧帧）。
- **覆盖率 = ok / 应抓拍**。这个数低于 90% 就该先修链路，再看计数准不准。
- 抽 `--sample` 节课（默认 10，按 seed 可复现）生成 `reports/check_{date}.csv`：
  教室 / 节次 / 课程 / 系统人数 / 截图路径 / **真实人数（留空给人填）** / 备注。
  真值填完可以拿去做 quick_score 那样的精度统计。

口径提醒
--------
- 分母只算"有摄像头可抓"的教室：教务课表里其余几百间教室本服务不管，不计入分母，
  否则覆盖率永远是 3%，失去意义。
- 同一教室同一节次如果排了多门课（合班/排课冲突），jsonl 里只会有一条
  （去重键是 date+room+period），这里也只算 1 节，并在明细里标出"多课程"。
"""
import argparse
import csv
import datetime as dt
import json
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from count_worker import (  # noqa: E402
    DEFAULTS,
    load_classrooms,
    load_json,
    load_schedule,
    log,
    norm_room,
)

STATUS_TEXT = {
    "ok": "成功",
    "no_frame": "取流失败",
    "no_camera": "无摄像头/不在清单",
    "model_error": "模型异常",
    "stale": "旧帧/画面冻结",
}
CSV_HEADERS = ["教室", "节次", "课程", "系统人数", "截图路径", "真实人数", "备注"]


def rel_to(path, root):
    """相对路径；跨盘符时退回绝对路径（Windows 上 out-dir 可能指到别的盘）。"""
    try:
        return os.path.relpath(path, root).replace("\\", "/")
    except Exception:  # noqa: BLE001
        return path.replace("\\", "/")


def resolve_room(jsbh, rooms):
    """jsbh -> 清单教室（口径与 count_worker.resolve_room 一致）。"""
    n = norm_room(jsbh)
    if not n:
        return None
    if n in rooms["by_norm"]:
        return rooms["by_norm"][n]
    for r in rooms["list"]:
        api = norm_room(r.get("apiName"))
        if api and api == n:
            return r
    return None


def expected_classes(root, date, rooms):
    """当天应抓拍的课：(教室, 节次) -> {courses:[..], start, room}"""
    rows, src = load_schedule(root, date, allow_api=False)
    exp = {}
    unmapped = 0
    for r in rows:
        room = resolve_room(r.get("jsbh"), rooms)
        if not room:
            unmapped += 1
            continue
        period = str(r.get("jc") or "")
        key = (room["name"], period)
        rec = exp.setdefault(key, {"room": room["name"], "period": period,
                                   "start": (r.get("kssj") or "")[:19],
                                   "courses": [], "teachers": []})
        course = (r.get("kcmc") or "").strip()
        if course and course not in rec["courses"]:
            rec["courses"].append(course)
        teacher = (r.get("xm") or "").strip()
        if teacher and teacher not in rec["teachers"]:
            rec["teachers"].append(teacher)
    return exp, src, len(rows), unmapped


def load_records(root, date):
    """读 data/attendance/{date}.jsonl -> {(room, period): rec}"""
    path = os.path.join(root, DEFAULTS["jsonl_dir"], f"{date}.jsonl")
    out = {}
    bad = 0
    if not os.path.isfile(path):
        return out, path, bad
    with open(path, encoding="utf-8") as f:
        for raw in f:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except Exception:  # noqa: BLE001
                bad += 1
                continue
            out[(obj.get("room"), str(obj.get("period") or ""))] = obj
    return out, path, bad


def main():
    ap = argparse.ArgumentParser(description="出勤计数日检（覆盖率 + 抽查表）")
    ap.add_argument("--root", default=".")
    ap.add_argument("--date", default="",
                    help="统计哪天 YYYY-MM-DD（默认昨天：当天课还没上完，覆盖率没意义）")
    ap.add_argument("--sample", type=int, default=10, help="抽几节生成核对表")
    ap.add_argument("--seed", type=int, default=20261030, help="抽样随机种子（可复现）")
    ap.add_argument("--out-dir", default="reports")
    ap.add_argument("--csv", default="", help="覆盖输出路径（默认 reports/check_{date}.csv）")
    args = ap.parse_args()

    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass

    root = os.path.abspath(args.root)
    date = args.date or (dt.date.today() - dt.timedelta(days=1)).isoformat()
    try:
        dt.datetime.strptime(date, "%Y-%m-%d")
    except Exception:  # noqa: BLE001
        print(f"--date 格式不对: {date}（要 YYYY-MM-DD）", file=sys.stderr)
        return 2

    rooms = load_classrooms(root)
    exp, src, n_rows, unmapped = expected_classes(root, date, rooms)
    recs, jsonl_path, bad_lines = load_records(root, date)

    # ---- 统计
    status_count = {}
    for rec in recs.values():
        st = rec.get("status") or "unknown"
        status_count[st] = status_count.get(st, 0) + 1
    expected_n = len(exp)
    ok_n = sum(1 for k in exp if (recs.get(k) or {}).get("status") == "ok")
    missing = [k for k in exp if k not in recs]
    extra = [k for k in recs if k not in exp]      # 有记录但课表里没有（--room 调试、调课等）
    coverage = (ok_n / expected_n) if expected_n else 0.0
    source_count = {}
    for rec in recs.values():
        s = rec.get("source") or "-"
        source_count[s] = source_count.get(s, 0) + 1

    print("=" * 68)
    print(f"出勤计数日检 {date}")
    print("=" * 68)
    print(f"课表：{n_rows} 条（来源 {src}）· 其中教室不在 36 间清单内 {unmapped} 条（不计入分母）")
    print(f"应抓拍课次：{expected_n} 节（教室×节次，去重后）")
    print(f"记录文件：{rel_to(jsonl_path, root)}"
          f"{'' if os.path.isfile(jsonl_path) else '（不存在）'}"
          f"{f'，其中 {bad_lines} 行无法解析' if bad_lines else ''}")
    print(f"已有记录：{len(recs)} 条 · 成功 ok：{ok_n} 节")
    print(f"覆盖率（ok / 应抓拍）：{coverage:.1%}"
          f"{'  ← 低于 90%，先修链路' if coverage < 0.9 and expected_n else ''}")
    print("-" * 68)
    print("状态分布：")
    for st in ("ok", "no_frame", "no_camera", "model_error", "stale"):
        n = status_count.get(st, 0)
        if n or st == "ok":
            print(f"  {st:<12}{STATUS_TEXT.get(st, ''):<16}{n:>5} 条")
    for st, n in status_count.items():
        if st not in ("ok", "no_frame", "no_camera", "model_error", "stale"):
            print(f"  {st:<12}{'未知状态':<16}{n:>5} 条")
    print(f"  未抓拍（应抓但没记录）  {len(missing):>5} 节")
    if extra:
        print(f"  课外记录（记录里但课表没有） {len(extra):>5} 条（调试/调课，正常可忽略）")
    print(f"取流来源：{source_count if source_count else '—'}")
    print("-" * 68)

    # ---- 抽样
    keys = sorted(exp.keys())
    if not keys:
        print("当天没有可抓拍的课（课表为空或教室未匹配），跳过抽样")
        return 0
    rnd = random.Random(args.seed)
    n_sample = max(0, min(args.sample, len(keys)))
    picked = rnd.sample(keys, n_sample) if n_sample else []
    picked.sort(key=lambda k: (k[1].zfill(2) if k[1].isdigit() else k[1], k[0]))

    out_path = args.csv or os.path.join(
        args.out_dir if os.path.isabs(args.out_dir) else os.path.join(root, args.out_dir),
        f"check_{date}.csv")
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

    rows_out = []
    for room, period in picked:
        e = exp[(room, period)]
        rec = recs.get((room, period)) or {}
        status = rec.get("status") or "missing"
        present = rec.get("present")
        snap = rec.get("snap")
        note_bits = [STATUS_TEXT.get(status, "未抓拍" if status == "missing" else status)]
        if len(e["courses"]) > 1:
            note_bits.append(f"同节次 {len(e['courses'])} 门课（合班/冲突），本条只记一次")
        if status not in ("ok", "missing") and rec.get("err"):
            note_bits.append(str(rec.get("err"))[:60])
        if status == "ok":
            note_bits.append(f"三帧 {rec.get('counts')} 置信 {rec.get('confidence')}"
                             f" 来源 {rec.get('source')}")
        rows_out.append({
            "教室": room,
            "节次": period,
            "课程": "、".join(e["courses"]) or "—",
            "系统人数": "" if present is None else present,
            "截图路径": (os.path.join(DEFAULTS["snap_dir"], snap).replace("\\", "/")
                         if snap else ""),
            "真实人数": "",
            "备注": "；".join(note_bits),
        })

    with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=CSV_HEADERS)
        wr.writeheader()
        for r in rows_out:
            wr.writerow(r)
    print(f"抽查表：{rel_to(out_path, root)}（{len(rows_out)} 节，真实人数待人工填）")
    if picked:
        print("-" * 68)
        print(f"{'教室':<16}{'节次':<5}{'课程':<28}{'系统':<6}状态")
        for r in rows_out:
            course = r["课程"]
            course = course if len(course) <= 26 else course[:25] + "…"
            print(f"{r['教室']:<16}{r['节次']:<5}{course:<28}"
                  f"{str(r['系统人数']):<6}{r['备注']}")
    print("=" * 68)
    return 0


if __name__ == "__main__":
    sys.exit(main())
