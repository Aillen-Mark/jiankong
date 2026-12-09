#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从学校 PostgreSQL（一卡通照片视图 v_ykt_new_photo）拉取教师证件照。

数据库只允许校内服务器访问，本机需先建 SSH 隧道：
    ssh -f -N -L 15432:<DB_HOST>:5432 sdnu

凭据走环境变量，不写进代码：
    export PGPASSWORD='...'
    export YKT_PGHOST=127.0.0.1 YKT_PGPORT=15432
    export YKT_PGUSER=ssd_stm YKT_PGDATABASE=datav

用法：
    python3 tools/fetch_teacher_photos.py \
        --ids-from data/semester-schedule-rooms.json \
        --out data/teacher-photos
"""
import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def teacher_ids_from_schedule(path):
    """从课表原始数据里取去重后的 (工号, 姓名)"""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    people = {}
    for records in data.values():
        for r in records:
            jgh = (r.get("jgh") or "").strip()
            xm = (r.get("xm") or "").strip()
            if jgh:
                people[jgh] = xm
    return people


def psql(sql):
    env = dict(os.environ)
    cmd = [
        "psql",
        "-h", env.get("YKT_PGHOST", "127.0.0.1"),
        "-p", env.get("YKT_PGPORT", "15432"),
        "-U", env.get("YKT_PGUSER", "ssd_stm"),
        "-d", env.get("YKT_PGDATABASE", "datav"),
        "-At", "-F", "|", "-v", "ON_ERROR_STOP=1", "-c", sql,
    ]
    return subprocess.check_output(cmd, env=env, stderr=subprocess.STDOUT)


def sql_quote(s):
    return "'" + s.replace("'", "''") + "'"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ids-from", default=os.path.join(ROOT, "data", "semester-schedule-rooms.json"))
    ap.add_argument("--out", default=os.path.join(ROOT, "data", "teacher-photos"))
    ap.add_argument("--limit", type=int, default=0, help="只取前 N 人（调试用）")
    args = ap.parse_args()

    if not os.environ.get("PGPASSWORD"):
        sys.exit("请先设置 PGPASSWORD（数据库密码）")
    if not shutil.which("psql"):
        sys.exit("本机没有 psql，请先安装 PostgreSQL 客户端")

    people = teacher_ids_from_schedule(args.ids_from)
    ids = sorted(people)
    if args.limit:
        ids = ids[:args.limit]
    print(f"教师 {len(ids)} 人，查询 v_ykt_new_photo ...")

    sql = (
        "SELECT DISTINCT ON (xgh) xgh, xm, "
        "coalesce(moditime::text,''), "
        "replace(encode(oriphoto,'base64'), E'\\n', '') "
        "FROM v_ykt_new_photo "
        f"WHERE xgh IN ({','.join(sql_quote(i) for i in ids)}) "
        "AND oriphoto IS NOT NULL "
        "ORDER BY xgh, moditime DESC NULLS LAST"
    )
    raw = psql(sql)
    os.makedirs(args.out, exist_ok=True)

    import base64

    found, missing, manifest = 0, [], []
    for line in raw.decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        parts = line.split("|")
        if len(parts) != 4:
            print(f"  跳过异常行: {line[:80]!r}")
            continue
        xgh, xm, moditime, b64 = parts
        try:
            blob = base64.b64decode(b64)
        except Exception as e:  # noqa: BLE001
            print(f"  {xgh} {xm} base64 解码失败: {e}")
            continue
        path = os.path.join(args.out, f"{xgh}.jpg")
        with open(path, "wb") as f:
            f.write(blob)
        manifest.append({
            "xgh": xgh,
            "xm": xm or people.get(xgh, ""),
            "file": os.path.basename(path),
            "bytes": len(blob),
            "moditime": moditime,
        })
        found += 1

    seen = {m["xgh"] for m in manifest}
    missing = [{"xgh": i, "xm": people[i]} for i in ids if i not in seen]

    meta = {
        "generatedAt": dt.datetime.now().isoformat(timespec="seconds"),
        "source": "v_ykt_new_photo (PostgreSQL datav)",
        "requested": len(ids),
        "found": found,
        "missing": missing,
        "people": sorted(manifest, key=lambda x: x["xgh"]),
    }
    with open(os.path.join(args.out, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)

    print(f"完成：{found}/{len(ids)} 张，输出目录 {args.out}")
    if missing:
        print("缺失：" + "、".join(f"{m['xm']}({m['xgh']})" for m in missing))


if __name__ == "__main__":
    main()
