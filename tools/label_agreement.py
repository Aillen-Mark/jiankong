#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""标注一致性校验：比对两次独立标注（两个人标的目录）的人数差

用法:
  python tools/label_agreement.py --labels data/attendance-dataset/labels --second data/attendance-dataset/labels_b
  python tools/label_agreement.py --labels A --second B --threshold 1 --sample 30 --seed 42
  python tools/label_agreement.py --labels A --second B --out reports/label_agreement.md

输出:
  一致比例（|差| <= threshold）、不一致清单（文件名 / 两次人数 / 差值）、总览
  验收判据默认按「随机抽 30 张，两人人数差 ≤1 的比例 ≥95%」判定，--sample 0 表示全量比对

退出码: 0=达到判据；1=未达到；2=参数/目录问题
"""
import argparse
import json
import os
import random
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

def load_dir(path):
    """读目录下所有 .json，返回 (data{stem: 人数}, warning[])。"""
    data, warns = {}, []
    if not os.path.isdir(path):
        return data, [f"目录不存在：{path}"]
    for name in sorted(os.listdir(path)):
        if not name.lower().endswith(".json"):
            continue
        stem = os.path.splitext(name)[0]
        fp = os.path.join(path, name)
        try:
            with open(fp, "r", encoding="utf-8-sig") as f:
                obj = json.load(f)
        except Exception as e:
            warns.append(f"{name} 解析失败：{type(e).__name__}: {e}")
            continue
        pts = obj.get("points") or []
        cnt = obj.get("count")
        if cnt is None:
            cnt = len(pts)
            warns.append(f"{name} 缺 count 字段，用 len(points)={len(pts)}")
        try:
            cnt = int(cnt)
        except (TypeError, ValueError):
            warns.append(f"{name} count 非法（{cnt!r}），跳过")
            continue
        if pts and cnt != len(pts):
            warns.append(f"{name} count={cnt} 与 len(points)={len(pts)} 不一致（按 count 计）")
        data[stem] = cnt
    return data, warns

def main(argv=None):
    ap = argparse.ArgumentParser(description="两次独立标注的人数一致性校验")
    ap.add_argument("--labels", default=DEF_LABELS, help=f"第一次标注目录（默认 {DEF_LABELS}）")
    ap.add_argument("--second", required=True, default=None, help="第二次标注目录（必填）")
    ap.add_argument("--threshold", type=int, default=1, help="人数差容忍阈值（默认 1，即 |差|<=1 视为一致）")
    ap.add_argument("--sample", type=int, default=0,
                    help="随机抽样 N 张比对（默认 0=全量；验收要求口径为 30）")
    ap.add_argument("--seed", type=int, default=42, help="抽样随机种子（默认 42）")
    ap.add_argument("--require", type=float, default=0.95, help="一致率验收线（默认 0.95）")
    ap.add_argument("--out", default=None, help="可选：把报告写成 Markdown 文件")
    ap.add_argument("--show", type=int, default=50, help="不一致清单最多打印多少条（默认 50）")
    args = ap.parse_args(argv)

    if not args.second:
        print("[错误] 需要 --second DIR（第二个人的标注目录）")
        return 2
    if not os.path.isdir(args.labels) or not os.path.isdir(args.second):
        print("[提示] 目录为空，请先跑 collect_front_snaps.py 生成抓拍，再人工/预标出两份标注")
        print(f"       A={args.labels}")
        print(f"       B={args.second}")
        return 2

    a, wa = load_dir(args.labels)
    b, wb = load_dir(args.second)
    if not a or not b:
        print("[提示] 目录为空，请先跑 collect_front_snaps.py（或标注目录里还没有 JSON）")
        print(f"       A 有 {len(a)} 个标注，B 有 {len(b)} 个标注")
        return 2

    common = sorted(set(a) & set(b))
    only_a = sorted(set(a) - set(b))
    only_b = sorted(set(b) - set(a))
    if not common:
        print("[提示] 两份标注没有任何同名文件，无法比对")
        print(f"       A 示例：{only_a[:3]}；B 示例：{only_b[:3]}")
        return 2

    sampled_note = ""
    picked = common
    if args.sample and args.sample > 0 and args.sample < len(common):
        rng = random.Random(args.seed)
        picked = sorted(rng.sample(common, args.sample))
        sampled_note = f"（随机抽样 {args.sample} 张，seed={args.seed}）"

    rows = []
    for stem in picked:
        d = b[stem] - a[stem]
        rows.append((stem, a[stem], b[stem], d))

    agree = [r for r in rows if abs(r[3]) <= args.threshold]
    disagree = sorted([r for r in rows if abs(r[3]) > args.threshold],
                      key=lambda r: (-abs(r[3]), r[0]))
    n = len(rows)
    ratio = len(agree) / n if n else 0.0
    mad = sum(abs(r[3]) for r in rows) / n if n else 0.0
    max_abs = max((abs(r[3]) for r in rows), default=0)
    exact = sum(1 for r in rows if r[3] == 0)
    passed = ratio >= args.require

    print("")
    print(f"[标注一致性] A={args.labels}")
    print(f"              B={args.second}")
    print(f"[共同文件] {len(common)} 个{sampled_note}；仅 A 有 {len(only_a)} 个；仅 B 有 {len(only_b)} 个")
    print(f"[阈值] |人数差| <= {args.threshold} 视为一致")
    print(f"[一致率] {len(agree)}/{n} = {ratio * 100:.1f}%")
    print(f"[总览] 完全一致 {exact}/{n} = {exact / n * 100:.1f}%；平均绝对差 {mad:.2f}；最大差 {max_abs}")
    verdict = "通过 ✓" if passed else "未通过 ✗"
    print(f"[验收判据] 一致率 >= {args.require * 100:.0f}% -> {verdict}")

    if disagree:
        print("")
        print(f"[不一致清单] {len(disagree)} 条（差值从大到小，最多显示 {args.show} 条）")
        print(f"  {'文件':<48} {'A':>4} {'B':>4} {'差':>5}")
        for stem, ca, cb, d in disagree[:args.show]:
            print(f"  {stem[:47]:<48} {ca:>4} {cb:>4} {d:>+5}")
        if len(disagree) > args.show:
            print(f"  … 其余 {len(disagree) - args.show} 条省略（用 --show 调整）")
    else:
        print("")
        print("[不一致清单] 无")

    if only_a or only_b:
        print("")
        if only_a:
            print(f"[仅 A 有] {len(only_a)} 个：{', '.join(only_a[:5])}{' …' if len(only_a) > 5 else ''}")
        if only_b:
            print(f"[仅 B 有] {len(only_b)} 个：{', '.join(only_b[:5])}{' …' if len(only_b) > 5 else ''}")

    all_warns = wa + wb
    if all_warns:
        print("")
        print(f"[警告] {len(all_warns)} 条标注数据问题（前 5）：")
        for w in all_warns[:5]:
            print(f"  - {w}")

    if args.out:
        d = os.path.dirname(os.path.abspath(args.out))
        if d:
            os.makedirs(d, exist_ok=True)
        L = []
        L.append("# 标注一致性报告")
        L.append("")
        L.append(f"- 标注 A：`{args.labels}`")
        L.append(f"- 标注 B：`{args.second}`")
        L.append(f"- 共同文件：{len(common)}（仅 A {len(only_a)}，仅 B {len(only_b)}）{sampled_note}")
        L.append(f"- 阈值：|人数差| ≤ {args.threshold}")
        L.append(f"- 一致率：**{len(agree)}/{n} = {ratio * 100:.1f}%**（判据 ≥{args.require * 100:.0f}% → "
                 f"{'通过' if passed else '未通过'}）")
        L.append(f"- 完全一致：{exact}/{n} = {exact / n * 100:.1f}%；平均绝对差 {mad:.2f}；最大差 {max_abs}")
        L.append(f"- 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        L.append("")
        L.append("## 不一致清单")
        L.append("")
        if disagree:
            L.append("| 文件 | A | B | 差 |")
            L.append("| --- | --- | --- | --- |")
            for stem, ca, cb, d in disagree:
                L.append(f"| `{stem}` | {ca} | {cb} | {d:+d} |")
        else:
            L.append("无")
        L.append("")
        with open(args.out, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(L))
        print("")
        print(f"[输出] {args.out}")

    return 0 if passed else 1

if __name__ == "__main__":
    sys.exit(main())
