#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据集分层抽样：从 raw 目录抽 test / tune，按教室 + 时段（jc）分层

用法:
  python tools/split_dataset.py                       # 默认 100 test + 30 tune
  python tools/split_dataset.py --test 60 --tune 20   # 小规模自测
  python tools/split_dataset.py --dry-run             # 只看统计不写 manifest

规则:
  1. 文件名 `{教室名}_{YYYY-MM-DD}_{jc}_{i}.jpg`；同一 (room,date,jc) 的连拍是一组，整组进同一个 split
  2. 分层：按 (教室, 时段) 分层，层内按 (教室, 时段) 权重做最大余数分配配额
  3. 随机种子固定 42（random.Random(42)），可复现
  4. data/attendance-dataset/quick30/ 下的图一律不得进入 manifest
  5. 写 manifest.csv 前，已有文件先备份为 manifest.csv.bak.YYYYMMDD
  6. 脚本内部断言：同一 (room,date,period) 的所有图 split 必须相同，否则 raise
"""
import argparse
import csv
import math
import os
import random
import re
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
DEF_RAW = os.path.join(DATASET, "raw")
DEF_QUICK = os.path.join(DATASET, "quick30")
DEF_MANIFEST = os.path.join(DATASET, "manifest.csv")

IMAGE_EXT = (".jpg", ".jpeg", ".png", ".bmp")
# 教室名本身可能带下划线，日期段是锚点，所以 room 用贪婪匹配
NAME_RE = re.compile(r"^(?P<room>.+)_(?P<date>\d{4}-\d{2}-\d{2})_(?P<period>[^_]+)_(?P<idx>\d+)$")

# ---------------------------------------------------------------- 文件名解析
def parse_name(filename):
    """`厚德楼103_2026-10-21_3_1.jpg` -> (room, date, period, idx)；解析不了返回 None。"""
    stem = os.path.splitext(os.path.basename(filename))[0]
    m = NAME_RE.match(stem)
    if not m:
        return None
    return m.group("room"), m.group("date"), m.group("period"), m.group("idx")

def group_key(filename):
    """分组键 (room, date, period)。解析失败时退化为整文件名单独成组（保证不混入其它组）。"""
    p = parse_name(filename)
    if p is None:
        return (os.path.splitext(os.path.basename(filename))[0], "", "")
    return (p[0], p[1], p[2])

# ---------------------------------------------------------------- 断言
def assert_no_leak(assign, meta):
    """硬断言：同一 (room,date,period) 的所有图必须落在同一个 split。

    assign: {image: split}
    meta:   {image: (room,date,period)}
    """
    seen = {}
    for img, split in assign.items():
        key = meta[img]
        if key in seen and seen[key] != split:
            raise AssertionError(
                "跨集合泄漏：同一节课 (room,date,period)=%s 同时出现在 %s 与 %s（图片 %s）"
                % (str(key), seen[key], split, img))
        seen[key] = split
    return True

def assert_disjoint(test_set, tune_set):
    both = set(test_set) & set(tune_set)
    if both:
        raise AssertionError("test/tune 有重叠图片：%s" % sorted(both)[:5])
    return True

# ---------------------------------------------------------------- 抽样
def largest_remainder(total, weights):
    """最大余数法分配配额。weights: {层: 图片数}"""
    if total <= 0 or not weights:
        return {k: 0 for k in weights}
    s = float(sum(weights.values()))
    if s <= 0:
        return {k: 0 for k in weights}
    raw = {k: total * v / s for k, v in weights.items()}
    alloc = {k: int(math.floor(raw[k])) for k in weights}
    left = total - sum(alloc.values())
    order = sorted(weights, key=lambda k: (-(raw[k] - alloc[k]), -weights[k], str(k)))
    for k in order[:max(0, left)]:
        alloc[k] += 1
    return alloc

def pick_groups(groups, sizes, target, rng, taken):
    """按 (教室, 时段) 分层挑组，整组进出。groups 必须已排序保证可复现。

    做法：
      1) 每层配额 = 最大余数法（权重 = 层内图片数）
      2) 层内只取「不超过配额」的组，避免每层都多取一张导致总量爆掉
      3) 剩余缺口按「未达配额最多的层」轮流补，保证教室/时段分布不被个别大层吃掉
    """
    avail = [g for g in groups if g not in taken]
    if target <= 0 or not avail:
        return []
    strata = {}
    for g in avail:
        strata.setdefault((g[0], g[2]), []).append(g)  # 分层键 = (教室, 时段)
    order = sorted(strata)
    for k in order:
        rng.shuffle(strata[k])

    weights = {k: sum(sizes[g] for g in strata[k]) for k in order}
    quota = largest_remainder(target, weights)

    # 每层至少 1 组（配额装得下时），保证小教室/冷门时段也能进测试集
    min_one = {k: min(sizes[g] for g in strata[k]) for k in order}
    want = dict(quota)
    if sum(min_one.values()) <= target:
        for k in order:
            want[k] = max(want.get(k, 0), min_one[k])

    chosen, used, filled, ptr = [], set(), {k: 0 for k in order}, {k: 0 for k in order}
    for k in order:
        for g in strata[k]:
            if filled[k] + sizes[g] > want[k]:
                continue
            chosen.append(g)
            used.add(g)
            filled[k] += sizes[g]

    # 缺口补齐：优先补「未达配额最多」的层（同分按随机优先级，保证可复现且不偏袒首字母）
    prio_order = list(order)
    rng.shuffle(prio_order)
    prio = {k: i for i, k in enumerate(prio_order)}
    total = sum(sizes[g] for g in chosen)
    guard = 0
    while total < target and guard < 10000:
        guard += 1
        best = None
        for k in order:
            while ptr[k] < len(strata[k]) and strata[k][ptr[k]] in used:
                ptr[k] += 1
            if ptr[k] >= len(strata[k]):
                continue
            score = (want[k] - filled[k], -prio[k])
            if best is None or score > best[0]:
                best = (score, k)
        if best is None:
            break
        k = best[1]
        g = strata[k][ptr[k]]
        chosen.append(g)
        used.add(g)
        filled[k] += sizes[g]
        total += sizes[g]
    return chosen


def perfect_fit(chosen, all_groups, sizes, target, taken=()):
    """一换一微调：尽量让张数正好等于 target（组是原子的，整除不了时留最小偏差）。"""
    chosen = list(chosen)
    blocked = set(taken) | set(chosen)
    for _ in range(64):
        diff = sum(sizes[g] for g in chosen) - target
        if diff == 0 or not chosen:
            break
        pool = [g for g in all_groups if g not in blocked]
        if not pool:
            break
        pick = None
        # 优先精确解：sizes[g1] - sizes[g2] == diff
        for g1 in sorted(chosen):
            for g2 in pool:
                if sizes[g1] - sizes[g2] == diff:
                    pick = (g1, g2)
                    break
            if pick:
                break
        if pick is None:
            # 退一步：只要偏差变小就换
            for g1 in sorted(chosen):
                for g2 in pool:
                    nd = sizes[g1] - sizes[g2]
                    if 0 < abs(diff - nd) < abs(diff):
                        pick = (g1, g2)
                        break
                if pick:
                    break
        if pick is None:
            break
        chosen.remove(pick[0])
        chosen.append(pick[1])
        blocked = set(taken) | set(chosen)
    return chosen

# ---------------------------------------------------------------- 扫描 / 写出
def scan_raw(raw_dir, exclude_dirs):
    """返回 (images[], excluded[], unparsed[])。跳过 quick30 等排除目录下的图。"""
    images, excluded, unparsed = [], [], []
    if not os.path.isdir(raw_dir):
        return images, excluded, unparsed
    excl_names = set()
    for d in exclude_dirs:
        if os.path.isdir(d):
            for n in os.listdir(d):
                if os.path.splitext(n)[1].lower() in IMAGE_EXT:
                    excl_names.add(n)
    for dirpath, _dirnames, filenames in os.walk(raw_dir):
        for n in filenames:
            if os.path.splitext(n)[1].lower() not in IMAGE_EXT:
                continue
            low = os.path.abspath(os.path.join(dirpath, n)).lower()
            if any(low.startswith(os.path.abspath(d).lower() + os.sep) for d in exclude_dirs if d):
                excluded.append(n)
                continue
            if n in excl_names:
                excluded.append(n)
                continue
            images.append(n)
            if parse_name(n) is None:
                unparsed.append(n)
    return sorted(set(images)), sorted(excluded), sorted(unparsed)

def backup_manifest(path):
    """已有 manifest 备份为 manifest.csv.bak.YYYYMMDD（重名加序号）。"""
    day = datetime.now().strftime("%Y%m%d")
    dst = f"{path}.bak.{day}"
    i = 2
    while os.path.exists(dst):
        dst = f"{path}.bak.{day}-{i}"
        i += 1
    # 用复制而不是改名：写 manifest 失败时原文件还在
    with open(path, "rb") as src, open(dst, "wb") as out:
        out.write(src.read())
    return dst

def write_manifest(path, rows):
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["image", "room", "date", "period", "split"])
        for r in rows:
            w.writerow([r["image"], r["room"], r["date"], r["period"], r["split"]])

def main(argv=None):
    ap = argparse.ArgumentParser(description="数据集分层抽样：生成 manifest.csv（test/tune）")
    ap.add_argument("--raw", default=DEF_RAW, help=f"抓拍图目录（默认 {DEF_RAW}）")
    ap.add_argument("--out", default=DEF_MANIFEST, help=f"manifest 输出路径（默认 {DEF_MANIFEST}）")
    ap.add_argument("--test", type=int, default=100, help="测试集张数（默认 100）")
    ap.add_argument("--tune", type=int, default=30, help="调参集张数（默认 30）")
    ap.add_argument("--seed", type=int, default=42, help="随机种子（默认 42，固定）")
    ap.add_argument("--exclude-dir", action="append", default=None,
                    help=f"额外排除目录（可多次；默认含 {DEF_QUICK} 与 raw 兄弟目录 quick30）")
    ap.add_argument("--dry-run", action="store_true", help="只打印统计，不写 manifest")
    args = ap.parse_args(argv)

    exclude_dirs = [DEF_QUICK, os.path.join(os.path.dirname(os.path.abspath(args.raw)), "quick30")]
    for d in (args.exclude_dir or []):
        exclude_dirs.append(d)
    # 去重（忽略大小写）
    seen, uniq = set(), []
    for d in exclude_dirs:
        k = os.path.abspath(d).lower()
        if k not in seen:
            seen.add(k)
            uniq.append(os.path.abspath(d))
    exclude_dirs = uniq

    images, excluded, unparsed = scan_raw(args.raw, exclude_dirs)
    if not images:
        print("[提示] 目录为空，请先跑 collect_front_snaps.py")
        print(f"       raw 目录：{args.raw}")
        print(f"       期望文件名：厚德楼103_2026-10-21_3_1.jpg")
        return 0

    print(f"[扫描] raw={args.raw}")
    print(f"       可用图片 {len(images)} 张（排除 {len(excluded)} 张：quick30 等）")
    if unparsed:
        print(f"[警告] {len(unparsed)} 张文件名不符合约定（各自单独成组）：{unparsed[:3]}")

    # 分组
    groups = {}
    for n in images:
        groups.setdefault(group_key(n), []).append(n)
    group_list = sorted(groups)                       # 排序保证可复现
    sizes = {g: len(groups[g]) for g in group_list}
    print(f"[分组] {len(group_list)} 组 (room,date,jc)，每组 "
          f"{min(sizes.values())}~{max(sizes.values())} 张")

    rng = random.Random(args.seed)
    test_groups = pick_groups(group_list, sizes, args.test, rng, set())
    test_groups = perfect_fit(test_groups, group_list, sizes, args.test)
    tune_groups = pick_groups(group_list, sizes, args.tune, rng, set(test_groups))
    tune_groups = perfect_fit(tune_groups, group_list, sizes, args.tune, set(test_groups))
    tune_groups = [g for g in tune_groups if g not in set(test_groups)]
    tune_groups = [g for g in tune_groups if g not in set(test_groups)]

    assign, meta = {}, {}
    for sp, gs in (("test", test_groups), ("tune", tune_groups)):
        for g in gs:
            for n in groups[g]:
                assign[n] = sp
                meta[n] = g

    # ---------------- 断言区（必须通过） ----------------
    assert_no_leak(assign, meta)
    assert_disjoint([n for n in assign if assign[n] == "test"],
                    [n for n in assign if assign[n] == "tune"])
    assert all(sp in ("test", "tune") for sp in assign.values()), "split 只能是 test/tune"
    leak_quick = [n for n in assign if n in set(excluded)]
    assert not leak_quick, "quick30 图片混进了 manifest：%s" % leak_quick[:5]
    # ---------------- 断言区结束 ----------------

    rows = []
    for n in sorted(assign, key=lambda x: (assign[x], group_key(x), x)):
        room, date, period = meta[n]
        rows.append({"image": n, "room": room, "date": date, "period": period, "split": assign[n]})

    n_test = sum(1 for r in rows if r["split"] == "test")
    n_tune = sum(1 for r in rows if r["split"] == "tune")
    print(f"[抽样] test {n_test} 张 / {len(test_groups)} 组（目标 {args.test}）")
    print(f"       tune {n_tune} 张 / {len(tune_groups)} 组（目标 {args.tune}）")
    print(f"       未入选 {len(images) - len(rows)} 张，seed={args.seed}")

    # 各教室分布（便于查看分层是否合理）
    dist = {}
    for r in rows:
        d = dist.setdefault(r["room"], {"test": 0, "tune": 0})
        d[r["split"]] += 1
    print("[分布] " + "；".join(f"{k}: test {v['test']} / tune {v['tune']}" for k, v in sorted(dist.items())))

    print("跨集合泄漏检查通过")

    if args.dry_run:
        print("[dry-run] 未写 manifest")
        return 0

    if os.path.isfile(args.out):
        bak = backup_manifest(args.out)
        print(f"[备份] {args.out} -> {bak}")
    write_manifest(args.out, rows)
    print(f"[写出] {args.out}（{len(rows)} 行）")
    return 0

if __name__ == "__main__":
    sys.exit(main())
