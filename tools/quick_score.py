#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按配置给 quick_compare 的结果打分排名。

跑法
----
    # 1) 先跑对比，拿到 reports/quick_compare.csv
    python tools/quick_compare.py
    # 2) 人工把每行的 truth 填上真实人数（空着＝不参与统计）
    # 3) 打分
    python tools/quick_score.py
    python tools/quick_score.py --csv reports/quick_compare.csv --full-ratio 0.8

输出
----
- stdout：排名表（按 MAE 升序）
- `reports/quick_score.md`：同一张表 + 口径说明 + 落选样本清单

口径（写死在报告里，避免各人各算）
----------------------------------
- 有效样本：truth 能解析成整数的行；填错/留空的行不计入，单独列出来提醒
- MAE = Σ|预测 - 真值| / n
- 误差 ≤2 人占比 = |误差| <= 2 的样本数 / n（三档验收里"大多数课次能被人工接受"的门槛）
- 满座档平均误差：真值 >= full_ratio × 本表最大真值 的样本单独算平均绝对误差
  （大教室 100 人误差 1.5 与 30 人误差 5 是完全不同的质量，必须分开看）
- 空教室误检（硬红线）：truth=0 的样本上，任何非 0 预测都要单独点名
- person_C1：C1 配置未过座位区过滤的原始框数，用来解释"座位区吃掉多少真人数"
"""
import argparse
import csv
import os
import statistics
import sys

CONFIGS = ["C1", "C2", "C3"]
CONFIG_DESC = {"C1": "整图 960", "C2": "切图 2x2@640", "C3": "切图 3x2@640"}


def to_int(s):
    try:
        return int(str(s).strip())
    except Exception:  # noqa: BLE001
        return None


def rel_to(path, root):
    """相对路径；跨盘符（Windows 上 csv 在别的盘）时退回绝对路径，不要炸。"""
    try:
        return os.path.relpath(path, root).replace("\\", "/")
    except Exception:  # noqa: BLE001
        return path.replace("\\", "/")


def load_rows(path):
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def score(rows, full_ratio=0.8):
    """返回 {config: 指标} + 有效样本数 + 被丢弃的行。"""
    valid, dropped = [], []
    for r in rows:
        t = to_int(r.get("truth"))
        if t is None:
            dropped.append(r)
            continue
        rec = {"image": r.get("image"), "room": r.get("room"), "truth": t, "pred": {}}
        ok = False
        for k in CONFIGS:
            v = to_int(r.get(k))
            if v is not None:
                rec["pred"][k] = v
                ok = True
        if not ok:
            dropped.append(r)
            continue
        rec["person_C1"] = to_int(r.get("person_C1"))
        valid.append(rec)
    if not valid:
        return {}, 0, dropped, []

    truth_max = max(v["truth"] for v in valid)
    full_thr = full_ratio * truth_max if truth_max else 0
    out = {}
    for k in CONFIGS:
        pair = [(v["truth"], v["pred"][k]) for v in valid if k in v["pred"]]
        if not pair:
            continue
        errs = [abs(p - t) for t, p in pair]
        near = sum(1 for e in errs if e <= 2) / len(errs)
        full = [abs(p - t) for t, p in pair if t >= full_thr] if truth_max else []
        empty = [p for t, p in pair if t == 0]
        out[k] = {
            "n": len(pair),
            "mae": sum(errs) / len(errs),
            "rmse": (sum(e * e for e in errs) / len(errs)) ** 0.5,
            "within2": near,
            "fullN": len(full),
            "fullMae": (sum(full) / len(full)) if full else None,
            "emptyN": len(empty),
            "emptyFp": (sum(empty) / len(empty)) if empty else None,
            "maxErr": max(errs),
        }
    return out, len(valid), dropped, [v for v in valid if v["truth"] >= full_thr]


def fmt(v, nd=2, suffix=""):
    if v is None:
        return "—"
    if isinstance(v, float):
        return f"{v:.{nd}f}{suffix}"
    return f"{v}{suffix}"


def render_md(scores, n_valid, full_thr, full_ratio, csv_path):
    lines = []
    lines.append("# 出勤计数配置评分（quick_score）\n")
    lines.append(f"- 数据：`{csv_path}`，有效样本 **{n_valid}** 条（truth 已填且能解析）")
    lines.append(f"- 满座档门槛：真值 ≥ **{full_thr:.0f} 人**"
                 f"（= {full_ratio:.0%} × 本表最大真值）")
    lines.append("- 排名规则：MAE 升序；MAE 相同时看「误差≤2 占比」高者优先\n")
    lines.append("| 排名 | 配置 | 说明 | 样本 | MAE | RMSE | 误差≤2 占比 | 满座档 MAE | 满座样本 | 空教室误检 | 最大误差 |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|")
    order = sorted(scores.items(), key=lambda kv: (kv[1]["mae"], -kv[1]["within2"]))
    for i, (k, s) in enumerate(order, 1):
        lines.append(
            f"| {i} | **{k}** | {CONFIG_DESC.get(k, '')} | {s['n']} | "
            f"{fmt(s['mae'])} | {fmt(s['rmse'])} | {s['within2']:.0%} | "
            f"{fmt(s['fullMae'])} | {s['fullN']} | "
            f"{'—' if s['emptyFp'] is None else fmt(s['emptyFp'])}"
            f"{'' if s['emptyN'] else '（无空教室样本）'} | {fmt(s['maxErr'])} |")
    if order:
        best = order[0][0]
        lines.append(f"\n**结论**：当前样本上 `{best}`（{CONFIG_DESC.get(best, '')}）最优，"
                     f"MAE {fmt(scores[best]['mae'])} 人，误差≤2 占比 "
                     f"{scores[best]['within2']:.0%}。")
        w = scores[best]
        lines.append("")
        lines.append("验收三档对照（任务书口径，全部满足才算过关）：")
        lines.append(f"- 全局 MAE ≤ 2.0：{'✅ ' + fmt(w['mae']) if w['mae'] <= 2.0 else '❌ ' + fmt(w['mae'])}")
        lines.append(f"- 满座档相对误差 ≤ 8%："
                     + (f"{'✅' if (w['fullMae'] is not None and full_thr and w['fullMae'] / full_thr <= 0.08) else '❌'} "
                        f"{fmt(w['fullMae'])} / {full_thr:.0f} 人"))
        lines.append(f"- 空教室必须 0 人："
                     + ("—（本表无空教室样本，需单独补）" if w['emptyFp'] is None
                        else ("✅" if w['emptyFp'] == 0 else f"❌ 平均误检 {fmt(w['emptyFp'])} 人")))
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser(description="quick_compare.csv 打分排名")
    ap.add_argument("--root", default=".")
    ap.add_argument("--csv", default=os.path.join("reports", "quick_compare.csv"))
    ap.add_argument("--out", default=os.path.join("reports", "quick_score.md"))
    ap.add_argument("--full-ratio", type=float, default=0.8,
                    help="满座档门槛：真值 >= 该比例 × 最大真值")
    args = ap.parse_args()

    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass

    root = os.path.abspath(args.root)
    csv_path = args.csv if os.path.isabs(args.csv) else os.path.join(root, args.csv)
    out_path = args.out if os.path.isabs(args.out) else os.path.join(root, args.out)

    if not os.path.isfile(csv_path):
        print(f"找不到 {csv_path}，先跑 python tools/quick_compare.py", file=sys.stderr)
        return 2
    rows = load_rows(csv_path)
    if not rows:
        print(f"{csv_path} 是空的", file=sys.stderr)
        return 2

    scores, n_valid, dropped, full_rows = score(rows, args.full_ratio)
    if not scores:
        print("没有有效样本：请先在 csv 的 truth 列填真实人数（整数）", file=sys.stderr)
        print(f"当前 {len(rows)} 行，全部缺 truth 或配置列不可解析", file=sys.stderr)
        return 2

    truth_max = max((to_int(r.get("truth")) or 0) for r in rows)
    full_thr = args.full_ratio * truth_max

    order = sorted(scores.items(), key=lambda kv: (kv[1]["mae"], -kv[1]["within2"]))
    print(f"\n有效样本 {n_valid} 条（丢弃 {len(dropped)} 条缺 truth/配置不可解析）")
    print(f"满座档门槛：真值 ≥ {full_thr:.0f} 人（{args.full_ratio:.0%} × 最大真值 {truth_max}）\n")
    head = f"{'排名':<4}{'配置':<6}{'说明':<16}{'样本':>4}{'MAE':>8}{'RMSE':>8}{'≤2占比':>8}{'满座MAE':>9}{'空教室':>8}{'最大误差':>9}"
    print(head)
    print("-" * len(head))
    for i, (k, s) in enumerate(order, 1):
        print(f"{i:<4}{k:<6}{CONFIG_DESC.get(k, ''):<16}{s['n']:>4}{s['mae']:>8.2f}"
              f"{s['rmse']:>8.2f}{s['within2']:>7.0%}"
              f"{(('%.2f' % s['fullMae']) if s['fullMae'] is not None else '—'):>9}"
              f"{(('%.2f' % s['emptyFp']) if s['emptyFp'] is not None else '—'):>8}"
              f"{s['maxErr']:>9.0f}")
    best = order[0][0]
    print(f"\n最优配置：{best}（{CONFIG_DESC.get(best, '')}）MAE {scores[best]['mae']:.2f} 人")

    if dropped:
        print(f"\n未计入的 {len(dropped)} 行（truth 没填 / 配置列是空的）：")
        for r in dropped[:20]:
            print(f"  - {r.get('image')}  truth={r.get('truth')!r} "
                  f"C1={r.get('C1')!r} C2={r.get('C2')!r} C3={r.get('C3')!r}")
        if len(dropped) > 20:
            print(f"  ... 其余 {len(dropped) - 20} 行省略")

    md = render_md(scores, n_valid, full_thr, args.full_ratio,
                   rel_to(csv_path, root))
    if full_rows:
        md += "\n## 满座档样本明细\n\n| 图片 | 教室 | 真值 | " + " | ".join(CONFIGS) + " |\n"
        md += "|---|---|---|" + "---|" * len(CONFIGS) + "\n"
        for v in full_rows:
            preds = " | ".join(str(v["pred"].get(k, "—")) for k in CONFIGS)
            md += f"| {v['image']} | {v.get('room') or '—'} | {v['truth']} | {preds} |\n"
    if dropped:
        md += f"\n## 未计入的样本（{len(dropped)} 行）\n\n"
        for r in dropped[:50]:
            md += f"- `{r.get('image')}` truth=`{r.get('truth')}`\n"

    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(md)
    print(f"\n报告已写 {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
