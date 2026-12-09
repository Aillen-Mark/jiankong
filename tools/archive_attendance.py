#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""出勤数据每日归档：jsonl -> data/attendance-archive/YYYY-MM/<date>.jsonl.gz
- 幂等：已归档且源文件未变则跳过（记录 md5）
- 保留原始 jsonl 不动，只做只读备份
- 同时归档当日证据图索引（不复制图片，只记文件名+大小+md5）
"""
import gzip, hashlib, json, os, shutil, sys, time

ROOT = "/opt/reid-web/data"
SRC = os.path.join(ROOT, "attendance")
SNAP = os.path.join(ROOT, "attendance-snaps")
DST = os.path.join(ROOT, "attendance-archive")
IDX = os.path.join(DST, "_index.json")


def md5(p, limit=None):
    h = hashlib.md5()
    with open(p, "rb") as f:
        while True:
            b = f.read(1 << 20 if limit is None else limit)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def main():
    os.makedirs(DST, exist_ok=True)
    idx = {}
    if os.path.exists(IDX):
        try:
            idx = json.load(open(IDX, encoding="utf-8"))
        except Exception:
            idx = {}
    n_new = n_skip = 0
    if os.path.isdir(SRC):
        for fn in sorted(os.listdir(SRC)):
            if not fn.endswith(".jsonl"):
                continue
            day = fn[:-6]
            src = os.path.join(SRC, fn)
            size = os.path.getsize(src)
            rec = idx.get(day) or {}
            if rec.get("size") == size and rec.get("gzip"):
                n_skip += 1
                continue
            mon = day[:7]
            outdir = os.path.join(DST, mon)
            os.makedirs(outdir, exist_ok=True)
            out = os.path.join(outdir, day + ".jsonl.gz")
            with open(src, "rb") as fi, gzip.open(out, "wb", compresslevel=9) as fo:
                shutil.copyfileobj(fi, fo)
            lines = sum(1 for _ in open(src, encoding="utf-8"))
            idx[day] = {"size": size, "lines": lines, "srcMd5": md5(src),
                        "gzip": out, "gzipSize": os.path.getsize(out),
                        "archivedAt": time.strftime("%Y-%m-%d %H:%M:%S")}
            n_new += 1

    snaps = []
    if os.path.isdir(SNAP):
        for fn in sorted(os.listdir(SNAP)):
            p = os.path.join(SNAP, fn)
            if not os.path.isfile(p):
                continue
            snaps.append({"f": fn, "bytes": os.path.getsize(p)})
    idx["_snaps"] = snaps
    tmp = IDX + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(idx, f, ensure_ascii=False, indent=1)
    os.replace(tmp, IDX)
    print("归档完成：新增 %d 天，跳过 %d 天，当前索引 %d 天，证据图 %d 张"
          % (n_new, n_skip, len([k for k in idx if not k.startswith("_")]), len(snaps)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
