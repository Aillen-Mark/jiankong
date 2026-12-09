#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""人数模型评测：MAE / RMSE / 分档 / 分教室 / Top20 最大误差

用法:
  python tools/eval_count.py --pred pred.csv --split test
  python tools/eval_count.py --baseline zero --split test     # 全 0 基线（自检用）
  python tools/eval_count.py --baseline mean --split test     # 调参集真值均值基线（自检用）

约定:
  - 真值来自 labels 目录下 `{图片同名}.json` 的 count 字段（缺 count 时退化为 len(points)）
  - 图片集合来自 manifest.csv 的 split 列（test / tune）
  - 报告写 reports/eval_*.md，明细写同名 .csv（image,pred,truth,err）

自检判据: zero 基线的 MAE 必须严格等于真值均值（脚本结尾会自动核对并打印）。
"""
import argparse
import csv
import io
import json
import math
import os
import sys

from datetime import datetime

# Windows 控制台默认 GBK：统一成 UTF-8 且容错，避免中文/箭头符号打印时崩掉
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATASET = os.path.join(ROOT, "data", "attendance-dataset")
DEF_LABELS = os.path.join(DATASET, "labels")
DEF_MANIFEST = os.path.join(DATASET, "manifest.csv")
DEF_REPORTS = os.path.join(ROOT, "reports")

EMPTY_HINT = "目录为空，请先跑 collect_front_snaps.py"

# 人数档（按真值分档）：档名, 下界, 上界（None = 无上界）
BUCKETS = [("0", 0, 0), ("1-15", 1, 15), ("16-30", 16, 30), ("31-60", 31, 60), ("61+", 61, None)]

# ---------------------------------------------------------------- 基础 IO
def read_text(path):
    """按常见编码逐个尝试读取文本（manifest / labels 可能是 utf-8-sig 或 gbk）。"""
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            with open(path, "r", encoding=enc) as f:
                return f.read()
        except UnicodeDecodeError:
            continue
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()

def read_csv_rows(path):
    """读 CSV 为字典列表，列名去掉首尾空白。"""
    text = read_text(path)
    rows = []
    for row in csv.DictReader(io.StringIO(text)):
        clean = {}
        for k, v in row.items():
            if k is None:
                continue
            clean[str(k).strip()] = (v or "").strip() if isinstance(v, str) else v
        rows.append(clean)
    return rows

def fmt_num(x, nd=2):
    """数字格式化：整数不带小数点。"""
    if x is None:
        return "-"
    if isinstance(x, float) and abs(x - round(x)) < 1e-9:
        return str(int(round(x)))
    return f"{x:.{nd}f}"

def slugify(s):
    out = []
    for ch in str(s):
        out.append(ch if (ch.isalnum() or ch in "-_") else "_")
    return "".join(out)[:80] or "run"


def rel_display(path):
    """尽量显示成相对仓库根的路径；跨盘符（Linux 上跨挂载）时退回绝对路径。"""
    try:
        return os.path.relpath(path, ROOT)
    except ValueError:
        return os.path.abspath(path)

# ---------------------------------------------------------------- 数据载入
def load_manifest(path, split):
    """返回 (rows, problems)。rows 只保留指定 split。"""
    problems = []
    if not os.path.isfile(path):
        return [], [f"manifest 不存在：{path}"]
    try:
        all_rows = read_csv_rows(path)
    except Exception as e:  # 坏文件也不崩
        return [], [f"manifest 读取失败：{type(e).__name__}: {e}"]
    rows = []
    for r in all_rows:
        img = r.get("image", "")
        if not img:
            continue
        if split and r.get("split", "") != split:
            continue
        rows.append({
            "image": img,
            "room": r.get("room", "") or "",
            "date": r.get("date", "") or "",
            "period": r.get("period", "") or "",
            "split": r.get("split", ""),
        })
    if not rows:
        problems.append(f"manifest 中 split={split} 的行数为 0")
    return rows, problems

def room_of(row):
    """教室名：优先 manifest 的 room 列，缺失时从文件名解析。"""
    room = (row.get("room") or "").strip()
    if room:
        return room
    stem = os.path.splitext(os.path.basename(row["image"]))[0]
    return stem.split("_")[0] or "未知教室"

def load_truth(rows, labels_dir):
    """读真值。返回 (truth{image:int}, missing[img], mismatched[(img,count,len)])"""
    truth, missing, mismatched = {}, [], []
    for row in rows:
        img = row["image"]
        stem = os.path.splitext(os.path.basename(img))[0]
        path = os.path.join(labels_dir, stem + ".json")
        if not os.path.isfile(path):
            missing.append(img)
            continue
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                obj = json.load(f)
        except Exception:
            missing.append(img)
            continue
        pts = obj.get("points") or []
        cnt = obj.get("count")
        if cnt is None:
            cnt = len(pts)
            mismatched.append((img, None, len(pts)))
        else:
            try:
                cnt = int(cnt)
            except (TypeError, ValueError):
                missing.append(img)
                continue
            if len(pts) and int(cnt) != len(pts):
                mismatched.append((img, int(cnt), len(pts)))
        truth[img] = cnt
    return truth, missing, mismatched

def load_pred(path):
    """读 pred.csv（image,count）。返回 {image: float}"""
    pred = {}
    for r in read_csv_rows(path):
        img = r.get("image", "")
        if not img:
            continue
        try:
            pred[img] = float(r.get("count", "") or 0)
        except (TypeError, ValueError):
            pred[img] = 0.0
    return pred

# ---------------------------------------------------------------- 指标
def mae_rmse(errs):
    """errs: [(pred, truth)] 或 [绝对误差]。返回 (mae, rmse)。"""
    if not errs:
        return 0.0, 0.0
    abss = []
    for e in errs:
        if isinstance(e, (int, float)):
            abss.append(abs(float(e)))
        else:
            abss.append(abs(float(e[0]) - float(e[1])))
    mae = sum(abss) / len(abss)
    rmse = math.sqrt(sum(a * a for a in abss) / len(abss))
    return mae, rmse

def bucket_of(count):
    for name, lo, hi in BUCKETS:
        if count >= lo and (hi is None or count <= hi):
            return name
    return BUCKETS[-1][0]

def compute_stats(items):
    """items: [(image, pred, truth, room)] -> dict"""
    n = len(items)
    pairs = [(p, t) for _, p, t, _ in items]
    mae, rmse = mae_rmse(pairs)
    diff = [abs(p - t) for p, t in pairs]
    le1 = sum(1 for d in diff if d <= 1.0 + 1e-9)
    le2 = sum(1 for d in diff if d <= 2.0 + 1e-9)
    eq = sum(1 for d in diff if d <= 1e-9)
    return {
        "n": n,
        "mae": mae,
        "rmse": rmse,
        "le1": le1 / n if n else 0.0,
        "le2": le2 / n if n else 0.0,
        "exact": eq / n if n else 0.0,
    }

def group_by(items, key_fn):
    groups = {}
    for it in items:
        groups.setdefault(key_fn(it), []).append(it)
    return groups

# ---------------------------------------------------------------- 报告
def build_report(ctx, items, missing_labels, missing_pred, mismatched, extra_notes):
    """生成 Markdown 报告文本。"""
    stats = compute_stats(items)
    lines = []
    a = lines.append

    a(f"# 人数评测报告 · split={ctx['split']}")
    a("")
    a("## 基本信息")
    a("")
    a("| 项 | 值 |")
    a("| --- | --- |")
    a(f"| 预测来源 | {ctx['source']} |")
    a(f"| 数据集清单 | `{ctx['manifest']}`（split={ctx['split']}） |")
    a(f"| 标注真值目录 | `{ctx['labels']}` |")
    a(f"| split 图片数 | {ctx['rows_total']} |")
    a(f"| 有效样本数 | {stats['n']} |")
    a(f"| 缺真值 | {len(missing_labels)} |")
    a(f"| 缺预测 | {len(missing_pred)} |")
    a(f"| 生成时间 | {ctx['now']} |")
    a(f"| 生成脚本 | `tools/eval_count.py` |")
    a("")
    if extra_notes:
        for note in extra_notes:
            a(f"> {note}")
        a("")

    a("## 核心指标")
    a("")
    a("| 指标 | 值 |")
    a("| --- | --- |")
    a(f"| MAE（平均绝对误差） | **{stats['mae']:.3f}** |")
    a(f"| RMSE（均方根误差） | **{stats['rmse']:.3f}** |")
    a(f"| 完全命中占比 | {stats['exact'] * 100:.1f}% |")
    a(f"| 误差 ≤1 人占比 | {stats['le1'] * 100:.1f}% |")
    a(f"| 误差 ≤2 人占比 | {stats['le2'] * 100:.1f}% |")
    a("")

    # 分档
    a("## 按人数档（真值）分组")
    a("")
    a("| 人数档 | 样本数 | 占比 | MAE |")
    a("| --- | --- | --- | --- |")
    by_bucket = group_by(items, lambda it: bucket_of(int(round(it[2]))))
    for name, _, _ in BUCKETS:
        sub = by_bucket.get(name, [])
        if not sub:
            a(f"| {name} | 0 | 0.0% | - |")
            continue
        st = compute_stats(sub)
        a(f"| {name} | {st['n']} | {st['n'] / stats['n'] * 100:.1f}% | {st['mae']:.3f} |")
    a("")

    # 分教室
    a("## 按教室分组")
    a("")
    a("| 教室 | 样本数 | MAE | RMSE | 误差 ≤1 占比 |")
    a("| --- | --- | --- | --- | --- |")
    by_room = group_by(items, lambda it: it[3])
    for room in sorted(by_room, key=lambda r: (-len(by_room[r]), r)):
        st = compute_stats(by_room[room])
        a(f"| {room} | {st['n']} | {st['mae']:.3f} | {st['rmse']:.3f} | {st['le1'] * 100:.1f}% |")
    a("")

    # Top20
    a("## 误差最大的 20 张")
    a("")
    ranked = sorted(items, key=lambda it: (-abs(it[1] - it[2]), it[0]))
    top = ranked[:20]
    if not top:
        a("（无样本）")
    else:
        a("| # | 图片 | 预测 | 真值 | 误差 | 教室 |")
        a("| --- | --- | --- | --- | --- | --- |")
        for i, (img, p, t, room) in enumerate(top, 1):
            err = p - t
            a(f"| {i} | `{img}` | {fmt_num(p)} | {fmt_num(t)} | {err:+.0f}（{abs(err):.0f}） | {room} |")
    a("")

    # 数据问题
    a("## 数据完整性")
    a("")
    if missing_labels:
        a(f"- **缺真值 {len(missing_labels)} 张**（未参与指标）: " + "、".join(f"`{x}`" for x in missing_labels[:10])
          + ("…" if len(missing_labels) > 10 else ""))
    if missing_pred:
        a(f"- **缺预测 {len(missing_pred)} 张**（未参与指标）: " + "、".join(f"`{x}`" for x in missing_pred[:10])
          + ("…" if len(missing_pred) > 10 else ""))
    if mismatched:
        a(f"- **count ≠ len(points) 的标注 {len(mismatched)} 个**（前 10）: " + "、".join(
            f"`{os.path.basename(m)}`(count={c}, points={n})" for m, c, n in mismatched[:10]))
    if not (missing_labels or missing_pred or mismatched):
        a("- 无异常：真值、预测、点数一致性检查全部通过。")
    a("")

    # 自检
    if ctx.get("selfcheck_lines"):
        a("## 自检")
        a("")
        for s in ctx["selfcheck_lines"]:
            a(s)
        a("")
    return "\n".join(lines) + "\n"

def write_detail_csv(path, items, missing_labels, missing_pred, truth, pred_map):
    """明细 CSV：image,pred,truth,err（缺预测/真值的行也保留，err 留空）。"""
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["image", "pred", "truth", "err"])
        for img, p, t, _room in items:
            w.writerow([img, fmt_num(p), fmt_num(t), f"{p - t:+.0f}"])
        for img in missing_pred:
            if img in truth:
                w.writerow([img, "", fmt_num(truth[img]), ""])
        for img in missing_labels:
            p = pred_map.get(img)
            w.writerow([img, "" if p is None else fmt_num(p), "", ""])

# ---------------------------------------------------------------- 主流程
def main(argv=None):
    ap = argparse.ArgumentParser(
        description="人数模型评测（MAE/RMSE/分档/分教室/Top20 误差）",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pred", default=None, help="预测结果 CSV（列 image,count）")
    ap.add_argument("--split", default="test", choices=["test", "tune"], help="评测哪个 split（默认 test）")
    ap.add_argument("--labels", default=DEF_LABELS, help=f"标注目录（默认 {DEF_LABELS}）")
    ap.add_argument("--manifest", default=DEF_MANIFEST, help=f"数据集清单（默认 {DEF_MANIFEST}）")
    ap.add_argument("--out", default=None, help="报告路径（默认 reports/eval_<来源>_<split>_<时间>.md）")
    ap.add_argument("--out-csv", default=None, help="明细 CSV 路径（默认与报告同名 .csv）")
    ap.add_argument("--baseline", default=None, choices=["zero", "mean"],
                    help="基线模式：zero=全部预测当 0；mean=全部预测当调参集真值均值")
    ap.add_argument("--name", default=None, help="预测来源显示名（默认取文件名）")
    args = ap.parse_args(argv)

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    problems = []

    # 1) 清单
    rows, mprobs = load_manifest(args.manifest, args.split)
    problems.extend(mprobs)
    if not rows:
        print(f"[提示] {EMPTY_HINT}")
        for p in problems:
            print(f"       · {p}")
        print("       造数据流程：抓拍 -> tools/split_dataset.py 生成 manifest -> 标注 -> 本脚本")
        return 0

    # 2) 真值
    if not os.path.isdir(args.labels):
        print(f"[提示] 标注目录不存在：{args.labels}（{EMPTY_HINT}）")
        return 0
    truth, missing_labels, mismatched = load_truth(rows, args.labels)
    if not truth:
        print(f"[提示] {len(rows)} 张图都没有对应标注 JSON（{EMPTY_HINT}）")
        print(f"       标注目录：{args.labels}")
        return 0

    # 3) 预测
    extra_notes = []
    pred_map = {}
    if args.baseline:
        if args.split == "tune":
            tune_rows = rows
        else:
            tune_rows, _ = load_manifest(args.manifest, "tune")
        tune_truth, _, _ = load_truth(tune_rows, args.labels) if tune_rows else ({}, [], [])
        if args.baseline == "zero":
            value = 0.0
            source = "baseline:zero（所有预测当 0）"
        else:
            if tune_truth:
                value = sum(tune_truth.values()) / len(tune_truth)
                source = f"baseline:mean（调参集真值均值 {value:.2f}，基于 tune {len(tune_truth)} 张）"
            else:
                value = sum(truth.values()) / len(truth)
                source = f"baseline:mean（tune 无真值，退化为本 split 真值均值 {value:.2f}，基于 {len(truth)} 张）"
                extra_notes.append("tune 集没有标注真值，mean 基线退化为当前 split 的均值——仅用于脚本自检，不能当作正式基线。")
        pred_map = {r["image"]: value for r in rows}
        extra_notes.append(f"基线模式：{source}；无需 --pred。")
    else:
        if not args.pred:
            print("[错误] 需要 --pred pred.csv，或改用 --baseline zero|mean")
            return 2
        if not os.path.isfile(args.pred):
            print(f"[错误] 预测文件不存在：{args.pred}")
            return 2
        pred_map = load_pred(args.pred)
        source = args.name or os.path.basename(args.pred)
        extra = [r["image"] for r in rows if r["image"] not in pred_map]
        if extra:
            extra_notes.append(f"pred.csv 有 {len(extra)} 张本 split 的图没有预测，已从指标中剔除。")

    # 4) 组装样本
    items, missing_pred = [], []
    for r in rows:
        img = r["image"]
        if img not in truth:
            continue
        if img not in pred_map:
            missing_pred.append(img)
            continue
        items.append((img, float(pred_map[img]), float(truth[img]), room_of(r)))

    if not items:
        print("[提示] 没有任何样本同时具备真值与预测，无法评测。")
        return 0

    # 5) 自检（zero 基线 MAE 必须等于真值均值）
    selfcheck_lines = []
    if args.baseline == "zero":
        st = compute_stats(items)
        truth_mean = sum(it[2] for it in items) / len(items)
        ok = abs(st["mae"] - truth_mean) < 1e-9
        selfcheck_lines.append(
            f"- zero 基线判据：MAE={st['mae']:.6f}，真值均值={truth_mean:.6f} → "
            f"**{'通过 ✓' if ok else '不通过 ✗'}**")
        print(f"[自检] zero 基线 MAE={st['mae']:.6f}，真值均值={truth_mean:.6f} "
              f"→ {'通过 ✓' if ok else '不通过 ✗'}")
        if not ok:
            print("[自检] 评测脚本自身有问题，先修脚本再谈模型精度。")
    if mismatched:
        print(f"[警告] {len(mismatched)} 个标注的 count != len(points)，已按 count 计算："
              f"{os.path.basename(mismatched[0][0])} 等")

    # 6) 输出路径
    reports_dir = DEF_REPORTS
    base = f"eval_{slugify(args.name or ('baseline_' + args.baseline if args.baseline else os.path.splitext(os.path.basename(args.pred))[0]))}" \
           f"_{args.split}_{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    out_md = args.out
    if not out_md:
        out_md = os.path.join(reports_dir, base + ".md")
    elif out_md.endswith(("/", "\\")):
        out_md = os.path.join(out_md, base + ".md")
    out_csv = args.out_csv or os.path.splitext(out_md)[0] + ".csv"
    for p in (out_md, out_csv):
        d = os.path.dirname(os.path.abspath(p))
        if d:
            os.makedirs(d, exist_ok=True)

    # 7) 报告
    ctx = {
        "split": args.split,
        "source": source,
        "manifest": rel_display(args.manifest),
        "labels": rel_display(args.labels),
        "rows_total": len(rows),
        "now": now,
        "selfcheck_lines": selfcheck_lines,
    }
    text = build_report(ctx, items, missing_labels, missing_pred, mismatched, extra_notes)
    with open(out_md, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    write_detail_csv(out_csv, items, missing_labels, missing_pred, truth, pred_map)

    st = compute_stats(items)
    print(f"[完成] 样本 {st['n']} 张 | MAE {st['mae']:.3f} | RMSE {st['rmse']:.3f} "
          f"| ≤1 人 {st['le1'] * 100:.1f}% | ≤2 人 {st['le2'] * 100:.1f}%")
    print(f"[输出] {out_md}")
    print(f"[输出] {out_csv}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
