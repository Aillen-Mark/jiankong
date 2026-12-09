#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
从刷卡记录反推「读卡设备 -> 教室」对照表
================================================
刷卡接口只给 deviceid（一卡通设备的内部编号），没有教室名。
但每条记录都带「持卡人姓名(工号)」和刷卡时间，而课表接口有工号、教室、上课时间，
于是可以对同一天的记录做一次投票：

    某教师 T 在 D 日 hh:mm 于设备 X 上插卡
    课表里 T 在 D 日 hh:mm 前后有一门课，教室为 R
    -> 设备 X 投 R 一票

同一设备累积多天、多次投票，去掉票数过低的，得到 deviceid -> 教室 的映射。
结论写入 data/device-rooms.json，供 server.py 做「刷卡教室」推断。

用法:
    python3 tools/build_device_map.py                 # 最近 7 天
    python3 tools/build_device_map.py --days 14
    python3 tools/build_device_map.py --start 2026-10-15 --end 2026-10-21
"""
import argparse
import collections
import datetime as dt
import json
import os
import re
import sys
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
from _secrets import headers as _sec_headers, secret as _secret  # noqa: E402

OUT = os.path.join(ROOT, "data", "device-rooms.json")

SCH_API = _secret("ROSTER_API")
SCH_HEADERS = _sec_headers("ROSTER_")
SCH_HEADERS["Content-Type"] = "application/json"
CARD_API = _secret("CARD_API")
CARD_HEADERS = _sec_headers("CARD_")
CARD_HEADERS["Content-Type"] = "application/json"

WINDOW_BEFORE_MIN = 45   # 允许提前 45 分钟插卡
PERSON_RE = re.compile(r"^(.*)\((\d+)\)$")


def parse_dt(s):
    """兼容 Python 3.6（服务器上没有 datetime.fromisoformat）"""
    try:
        return dt.datetime.strptime((s or "")[:19], "%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        return None


def post(url, headers, payload, timeout=60):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_schedule(date):
    payload = {
        "page": 1,
        "pagesize": 1000,
        "params": {
            "kssj": [
                {"relation": "and", "logic": ">=", "value": f"{date} 00:00:00"},
                {"relation": "and", "logic": "<=", "value": f"{date} 23:59:59"},
            ]
        },
    }
    rows, page = [], 1
    while page <= 6:
        payload["page"] = page
        d = post(SCH_API, SCH_HEADERS, payload)
        batch = (d.get("data") or {}).get("Rows") or []
        rows.extend(batch)
        if len(batch) < 1000:
            break
        page += 1
    return rows


def fetch_cards(date):
    payload = {
        "page": 1,
        "pagesize": 1000,
        "order": {"skjlid": "ASC"},
        "params": {
            "sktzsj": [
                {"relation": "and", "logic": ">=", "value": f"{date} 00:00:00",
                 "format": "to_timestamp(sktzsj,'YYYY-MM-DD HH24:MI:SS')"},
                {"relation": "and", "logic": "<=", "value": f"{date} 23:59:59",
                 "format": "to_timestamp(sktzsj,'YYYY-MM-DD HH24:MI:SS')"},
            ]
        },
    }
    rows, page = [], 1
    while page <= 3:
        payload["page"] = page
        d = post(CARD_API, CARD_HEADERS, payload)
        batch = (d.get("data") or {}).get("Rows") or []
        rows.extend(batch)
        if len(batch) < 1000:
            break
        page += 1
    return rows


def parse_person(s):
    m = PERSON_RE.match(s or "")
    if not m:
        return (s or "").strip(), ""
    return m.group(1).strip(), m.group(2).strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--start")
    ap.add_argument("--end")
    args = ap.parse_args()

    today = dt.date.today()
    if args.start and args.end:
        d0 = dt.datetime.strptime(args.start, "%Y-%m-%d").date()
        d1 = dt.datetime.strptime(args.end, "%Y-%m-%d").date()
    else:
        d1 = today - dt.timedelta(days=1)
        d0 = d1 - dt.timedelta(days=args.days - 1)
    days = [(d0 + dt.timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)]

    votes = collections.defaultdict(collections.Counter)
    seen_days = collections.defaultdict(set)
    total_swipes = matched_swipes = 0

    for date in days:
        try:
            sch = fetch_schedule(date)
            cards = fetch_cards(date)
        except Exception as e:  # noqa: BLE001
            print(f"  [{date}] 拉取失败: {e}")
            continue
        by_teacher = collections.defaultdict(list)
        for r in sch:
            if r.get("jgh") and r.get("jsbh"):
                by_teacher[r["jgh"]].append(r)
        n = 0
        for c in cards:
            if c.get("skqqm") != "1" or c.get("sqskjgm") != "1":
                continue
            total_swipes += 1
            name, jgh = parse_person(c.get("iccardjlid"))
            if not jgh:
                continue
            t = (c.get("sktzsj") or "")[:19]
            cand = []
            for r in by_teacher.get(jgh, []):
                start, end = (r.get("kssj") or "")[:19], (r.get("jssj") or "")[:19]
                if not start:
                    continue
                # 插卡时间落在 [开课前 45 分钟, 下课前]
                d0, d1 = parse_dt(start), parse_dt(t)
                if d0 and d1 and 0 <= (d0 - d1).total_seconds() <= WINDOW_BEFORE_MIN * 60:
                    cand.append(r)
                elif start <= t <= end:
                    cand.append(r)
            if not cand:
                continue
            matched_swipes += 1
            n += 1
            for r in cand:
                votes[c["deviceid"]][r["jsbh"]] += 1.0 / len(cand)
                seen_days[c["deviceid"]].add(date)
        print(f"  [{date}] 课表 {len(sch)} 条，刷卡 {len(cards)} 条，可回推 {n} 次")

    devices = {}
    for dev, cnt in votes.items():
        room, v = cnt.most_common(1)[0]
        total = sum(cnt.values())
        devices[dev] = {
            "room": room,
            "votes": round(v, 2),
            "total": round(total, 2),
            "ratio": round(v / total, 3),
            "days": len(seen_days[dev]),
            "alts": [{"room": r, "votes": round(x, 2)} for r, x in cnt.most_common(4)[1:]],
        }

    data = {
        "generatedAt": dt.datetime.now().isoformat(timespec="seconds"),
        "days": days,
        "windowBeforeMin": WINDOW_BEFORE_MIN,
        "summary": {
            "devices": len(devices),
            "swipes": total_swipes,
            "matchedSwipes": matched_swipes,
            "strong": sum(1 for d in devices.values() if d["votes"] >= 2 and d["ratio"] >= 0.6),
        },
        "devices": devices,
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    s = data["summary"]
    print(f"已生成 {OUT}")
    print(f"  设备 {s['devices']} 个，插卡 {s['swipes']} 次，可回推 {s['matchedSwipes']} 次，高置信 {s['strong']} 个")
    top = sorted(devices.items(), key=lambda kv: -kv[1]["votes"])[:10]
    for dev, v in top:
        print(f"  {dev} -> {v['room']}  {v['votes']}/{v['total']} ({v['ratio']:.0%}) {v['days']} 天")


if __name__ == "__main__":
    main()
