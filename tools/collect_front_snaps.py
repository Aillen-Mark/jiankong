#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
T1-1【按课表自动采集】每节课开课后 N 分钟，抓几张教室**前摄**画面，攒出勤统计数据集。

硬约定（写错就是 404 / 脏数据，别改）：
  · 前摄在取流中枢里的 id = **教室名**（`崇德楼114`），没有 `·前` 后缀；后摄才是 `教室名·后`
  · URL：{CAM_HUB}/snap/{urlencode(教室名)}.jpg?quality=high
  · 中枢按需拉流：没人看时 `/snap` 返回上一次缓存的帧（实测见过 7 天前的画面）。
    所以每次抓拍先暖机丢 1 张、等 >=2 秒；连续两张 MD5 相同且中枢 frames 不增 => stale，
    重取最多 2 次，仍 stale 就记进失败清单，不把旧帧混进数据集。
  · 画面 OSD 时间戳各教室不一致（见过 2001 / 2026-10-27 / 2026-10-30），
    判断新旧一律用中枢 frames 计数 + 系统时钟，不看 OSD。

课表匹配：
  课表行字段是 `jsbh`（教室编号），教室清单字段是 `name`。
  实测 2026-10-21 的缓存里，教室名绝大多数落在 `jsmc` 而不是 `jsbh`
  （`jsbh` 只有 2 行命中，`jsmc` 有 183 行命中），所以默认 `--match-field auto`：
  先看 jsbh、再看 jsmc，并且把清单里的 `apiName`（教务写法，如「教学四楼4209」）
  也当作别名。要按任务书原文只认 `jsbh`，用 `--match-field jsbh`。

用法:
    python3 tools/collect_front_snaps.py --date 2026-10-21 --dry-run     # 只打印计划
    python3 tools/collect_front_snaps.py --date 2026-10-21               # 到点自动抓
    python3 tools/collect_front_snaps.py --rooms 崇德楼114,厚德楼103 --offset-min 5

产物:
    {out}/{教室名}_{date}_{jc}_{i}.jpg
    {out}/_manifest.csv   room,date,jc,i,file,bytes,md5,stale,ts
    {out}/_failed.csv     room,date,jc,reason,stale
    {out}/_no_camera.csv  room,reason（中枢里不存在的前摄 id）

只用标准库，兼容 Python 3.6（服务器系统 python3 就是 3.6）。
"""
import argparse
import datetime
import hashlib
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# ---------------------------------------------------------------------------
# 公共核心：凭据 / 中枢地址 / 抓图 / 旧帧判定（与 probe_front.py 同一份，便于单文件部署）
# ---------------------------------------------------------------------------
USER_AGENT = "jiankong-frontsnap/1.0 (+classroom-attendance)"
WARMUP_MIN = 2.0
COMPARE_MIN = 2.0

_SECRET_CACHE = None


def _load_secrets():
    global _SECRET_CACHE
    if _SECRET_CACHE is None:
        try:
            with open(os.path.join(ROOT, "local_secrets.json"), encoding="utf-8") as f:
                _SECRET_CACHE = json.load(f)
        except (IOError, OSError, ValueError):
            _SECRET_CACHE = {}
        if not isinstance(_SECRET_CACHE, dict):
            _SECRET_CACHE = {}
    return _SECRET_CACHE


def secret(key, default=""):
    """取值顺序与 tools/_secrets.py 一致：环境变量 > local_secrets.json > 默认值。"""
    val = os.environ.get(key)
    if val:
        return val
    val = _load_secrets().get(key)
    return default if val in (None, "") else val


def hub_base(override=""):
    """取流中枢地址：--hub > 环境变量 CAM_HUB > local_secrets.json > 本机默认值（不打印）。"""
    return (override or secret("CAM_HUB") or "http://127.0.0.1:9800").rstrip("/")


def scrub(text, base):
    text = str(text)
    if base and base in text:
        text = text.replace(base, "<hub>")
    return text


def quality_key(room, quality):
    return room if quality == "low" else "%s@%s" % (room, quality)


def snap_url(base, room, quality):
    return "%s/snap/%s.jpg?quality=%s" % (base, urllib.parse.quote(room, safe=""), quality)


def get_snap(base, room, quality, timeout):
    """抓一张图（单次请求）。返回 {ok,data,ms,err}，所有异常都兜住。"""
    url = snap_url(base, room, quality)
    t0 = time.time()

    def fail(msg):
        return {"ok": False, "data": b"", "ms": int((time.time() - t0) * 1000),
                "err": scrub(msg, base)}

    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        resp = urllib.request.urlopen(req, timeout=timeout)
        try:
            data = resp.read()
        finally:
            resp.close()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return fail("HTTP 404（中枢没有这个教室 id，或该路还取不到帧）")
        return fail("HTTP %d" % e.code)
    except urllib.error.URLError as e:
        return fail("连接失败: %s" % (e.reason,))
    except socket.timeout:
        return fail("超时(%ss)" % timeout)
    except Exception as e:                    # noqa: BLE001
        return fail("%s: %s" % (type(e).__name__, e))

    ms = int((time.time() - t0) * 1000)
    if not data or len(data) < 512:
        return {"ok": False, "data": b"", "ms": ms, "err": "返回内容过小(%d B)" % len(data)}
    if data[:2] != b"\xff\xd8":
        return {"ok": False, "data": b"", "ms": ms, "err": "返回的不是 JPEG"}
    return {"ok": True, "data": data, "ms": ms, "err": ""}


def read_health(base, timeout):
    try:
        req = urllib.request.Request(base + "/health", headers={"User-Agent": USER_AGENT})
        resp = urllib.request.urlopen(req, timeout=timeout)
        try:
            body = resp.read()
        finally:
            resp.close()
        cams = json.loads(body.decode("utf-8")).get("cameras")
        return cams if isinstance(cams, dict) else None
    except Exception:                         # noqa: BLE001
        return None


def frames_of(cams, key):
    if not cams:
        return None
    entry = cams.get(key)
    if not isinstance(entry, dict):
        return None
    val = entry.get("frames")
    return val if isinstance(val, int) else None


def md5hex(data):
    return hashlib.md5(data).hexdigest()


def capture(base, room, quality="high", shots=1, interval=5.0, warmup_wait=3.0,
            compare_gap=2.0, retries=2, timeout=30.0):
    """暖机丢首帧 -> 连拍 shots 张 -> 旧帧判定 -> 重取（最多 retries 次）。

    旧帧判定：连续两张 MD5 相同且中枢 frames 计数不增 => 旧帧，本轮作废重取；
              MD5 相同但 frames 在涨 => 画面静止（多半空教室），不算旧帧，只打标。
    """
    key = quality_key(room, quality)
    shots = max(int(shots), 1)
    t_start = time.time()
    reason, give_up_stale = "", False
    attempts, stale_hits, advance = 0, 0, None

    for attempt in range(max(int(retries), 0) + 1):
        attempts = attempt + 1
        wait = max(float(warmup_wait), WARMUP_MIN) + attempt * 2.0

        warm = get_snap(base, room, quality, timeout)
        if not warm["ok"]:
            reason = "暖机失败: " + warm["err"]
            time.sleep(2.0)
            continue
        time.sleep(wait)

        first = get_snap(base, room, quality, timeout)
        if not first["ok"]:
            reason = "抓图失败: " + first["err"]
            time.sleep(2.0)
            continue
        h1 = frames_of(read_health(base, timeout), key)

        taken, chain_ok = [first], True
        for i in range(1, shots):
            time.sleep(max(float(interval), 1.0))
            f = get_snap(base, room, quality, timeout)
            if not f["ok"]:
                reason = "抓图失败(第%d张): %s" % (i + 1, f["err"])
                chain_ok = False
                break
            taken.append(f)
        if not chain_ok:
            time.sleep(2.0)
            continue

        ctrl = None
        if len(taken) == 1:
            time.sleep(max(float(compare_gap), COMPARE_MIN))
            ctrl = get_snap(base, room, quality, timeout)
            if not ctrl["ok"]:
                reason = "对照帧失败: " + ctrl["err"]
                time.sleep(2.0)
                continue
        h2 = frames_of(read_health(base, timeout), key)

        if len(taken) >= 2:
            a, b = taken[-2], taken[-1]
        else:
            a, b = taken[0], ctrl
        same = md5hex(a["data"]) == md5hex(b["data"])
        if h1 is not None and h2 is not None:
            advance = h2 - h1
        stale = same and (advance is None or advance <= 0)
        if stale:
            stale_hits += 1
            reason = "旧帧: 连续两帧 MD5 相同且中枢无新帧(frames %s -> %s)" % (h1, h2)
            time.sleep(2.0)
            give_up_stale = (attempt >= int(retries))
            continue

        static = bool(same and advance is not None and advance > 0)
        official = taken if len(taken) >= 2 else [ctrl]
        out = []
        for i, f in enumerate(official, 1):
            out.append({"i": i, "data": f["data"], "md5": md5hex(f["data"]),
                        "bytes": len(f["data"]), "ms": f["ms"],
                        "stale": 0, "static": 1 if static else 0})
        return {"ok": True, "shots": out, "attempts": attempts, "stale": False, "reason": "",
                "elapsed_ms": int((time.time() - t_start) * 1000),
                "frames_advance": advance,
                "note": "画面静止(中枢有产新帧)" if static else ""}

    return {"ok": False, "shots": [], "attempts": attempts, "stale": give_up_stale,
            "reason": reason or "未知失败",
            "elapsed_ms": int((time.time() - t_start) * 1000), "frames_advance": advance,
            "note": "旧帧重取 %d 次仍失败" % stale_hits if stale_hits else ""}


# ---------------------------------------------------------------------------
# 课表 / 计划
# ---------------------------------------------------------------------------
def load_rooms():
    with open(os.path.join(ROOT, "data", "classrooms.json"), encoding="utf-8") as f:
        return json.load(f).get("rooms") or []


def build_lookup(rooms):
    """教室名 -> 教室名 的查表，同时收录 apiName（教务写法，如「教学四楼4209」）。"""
    lookup = {}
    for r in rooms:
        name = (r.get("name") or "").strip()
        if not name:
            continue
        lookup[name] = name
        api = (r.get("apiName") or "").strip()
        if api and api not in lookup:
            lookup[api] = name
    return lookup


def schedule_path(date):
    return os.path.join(ROOT, "data", "cache", "schedule-%s.json" % date)


def load_schedule(date):
    path = schedule_path(date)
    if not os.path.exists(path):
        return None, path
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return (data.get("rows") or []), path


def match_room(row, lookup, match_field):
    """返回 (教室名, 命中的字段名)。match_field 取 auto / jsbh / jsmc。"""
    fields = ("jsbh",) if match_field == "jsbh" else \
             ("jsmc",) if match_field == "jsmc" else ("jsbh", "jsmc")
    for field in fields:
        val = (row.get(field) or "").strip()
        if not val:
            continue
        hit = lookup.get(val)
        if hit:
            return hit, field
        # 少数行会把多个教室塞在一个单元格里，用分隔符拆开再试
        for sep in (",", "，", "/", "、"):
            if sep in val:
                for part in val.split(sep):
                    part = part.strip()
                    if part in lookup:
                        return lookup[part], field
    return None, ""


def build_plan(rows, lookup, match_field="auto", offset_min=10):
    """生成拍摄计划：按 (教室, 开始时间) 去重，按计划时间排序。

    去重键用 (教室名, kssj) 而不是任务书原文的 (jsbh, kssj)：实测同一 jsbh（如
    「经济学院楼14」）会横跨多个不同教室，用 jsbh 去重会把不同教室的课合并成一条。
    """
    plan, seen = [], set()
    stat = {"rows": len(rows), "hit_jsbh": 0, "hit_jsmc": 0, "bad_time": 0, "dup": 0}
    for row in rows:
        room, field = match_room(row, lookup, match_field)
        if not room:
            continue
        # 原始命中统计（与 match_field 无关），用于提示 jsbh / jsmc 的分布差异
        if (row.get("jsbh") or "").strip() in lookup:
            stat["hit_jsbh"] += 1
        if (row.get("jsmc") or "").strip() in lookup:
            stat["hit_jsmc"] += 1
        kssj = (row.get("kssj") or "").strip()
        try:
            dt = datetime.datetime.strptime(kssj, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            stat["bad_time"] += 1
            continue
        key = (room, kssj)
        if key in seen:
            stat["dup"] += 1
            continue
        seen.add(key)
        jc = (row.get("jc") or "").strip() or "0"
        plan_ts = time.mktime((dt + datetime.timedelta(minutes=offset_min)).timetuple())
        plan.append({"room": room, "jc": jc, "kssj": kssj, "jssj": (row.get("jssj") or "").strip(),
                     "kcmc": (row.get("kcmc") or "").strip(), "xm": (row.get("xm") or "").strip(),
                     "field": field, "plan_ts": plan_ts,
                     "plan_time": (dt + datetime.timedelta(minutes=offset_min)).strftime(
                         "%Y-%m-%d %H:%M:%S")})
    plan.sort(key=lambda x: (x["plan_ts"], x["room"], x["jc"]))
    return plan, stat


def parse_rooms(arg):
    arg = (arg or "").replace("，", ",").replace(" ", ",")
    return [x for x in (p.strip() for p in arg.split(",")) if x]


def ensure_csv(path, header):
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(header + "\n")


def append_csv(path, line):
    with open(path, "a", encoding="utf-8", newline="") as f:
        f.write(line + "\n")


def wait_until(ts):
    """分段睡眠到指定时间戳，保证 Ctrl+C 能及时响应。"""
    while True:
        left = ts - time.time()
        if left <= 0:
            return
        time.sleep(min(left, 5.0))


def pad(text, width):
    """按显示宽度右补空格（中文按 2 列算），控制台表格才对得齐。"""
    import unicodedata
    used = 0
    for ch in text:
        used += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return text + " " * max(width - used, 0)


def check_cameras(base, rooms, out_dir, timeout):
    """启动体检：36 路前摄 id 是否都在中枢 /health 里，缺的写 _no_camera.csv。"""
    cams = read_health(base, timeout)
    path = os.path.join(out_dir, "_no_camera.csv")
    if not cams:
        print("警告：读不到中枢 /health，跳过前摄 id 校验（继续按教室清单抓）")
        return None
    missing = [r["name"] for r in rooms if r["name"] not in cams]
    ids = sorted(k for k in cams if "@" not in k and not k.endswith("·后"))
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write("room,reason\n")
        for name in missing:
            f.write("%s,%s\n" % (name, "中枢 /health 里没有该前摄 id"))
    print("中枢体检：前摄 id 命中 %d / %d（中枢共 %d 路基础 id）"
          % (len(rooms) - len(missing), len(rooms), len(ids)))
    if missing:
        print("  缺失 %d 间，已写入 %s：%s" % (len(missing), path, "、".join(missing)))
    return set(r["name"] for r in rooms) - set(missing)


def main():
    ap = argparse.ArgumentParser(
        description="T1-1 按课表自动采集前摄画面（暖机防旧帧 + 失败重试 + 清单落盘）")
    ap.add_argument("--date", default=time.strftime("%Y-%m-%d"), help="采集日期，默认今天")
    ap.add_argument("--offset-min", type=int, default=10, help="开课后几分钟抓，默认 10")
    ap.add_argument("--shots", type=int, default=3, help="每节课抓几张，默认 3")
    ap.add_argument("--interval", type=float, default=5.0, help="张与张之间间隔秒数，默认 5")
    ap.add_argument("--out", default=os.path.join("data", "attendance-dataset", "raw"),
                    help="输出目录，默认 data/attendance-dataset/raw")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划，不发任何请求")
    ap.add_argument("--rooms", default="", help="只采这些教室，逗号分隔（可选）")
    ap.add_argument("--match-field", default="auto", choices=("auto", "jsbh", "jsmc"),
                    help="课表匹配字段：auto(先 jsbh 再 jsmc) / jsbh / jsmc，默认 auto")
    ap.add_argument("--grace-min", type=int, default=15,
                    help="计划时间已过这么多分钟就跳过（避免补采出偏画面），默认 15")
    ap.add_argument("--timeout", type=float, default=30.0, help="单次请求超时秒数，默认 30")
    ap.add_argument("--warmup-wait", type=float, default=3.0, help="暖机后等待秒数，默认 3（>=2）")
    ap.add_argument("--compare-gap", type=float, default=2.0,
                    help="只抓 1 张时补的对照帧间隔秒数，默认 2")
    ap.add_argument("--retries", type=int, default=2, help="旧帧/失败重取次数，默认 2")
    ap.add_argument("--quality", default="high", choices=("low", "medium", "high"))
    ap.add_argument("--hub", default="", help="中枢地址，缺省按 CAM_HUB 读（不打印）")
    args = ap.parse_args()

    rooms = load_rooms()
    lookup = build_lookup(rooms)
    rows, sched_file = load_schedule(args.date)
    if rows is None:
        print("没找到课表缓存：%s" % sched_file)
        print("课表缓存由 server.py 拉取并写入 data/cache/（页面按该日期打开一次即可预热），"
              "或从服务器 /opt/reid-web/data/cache/ 拷同名文件过来。")
        return 2

    plan, stat = build_plan(rows, lookup, args.match_field, args.offset_min)
    want = parse_rooms(args.rooms)
    if want:
        known = set(r["name"] for r in rooms)
        unknown = [x for x in want if x not in known]
        if unknown:
            print("提示：这些教室名不在 data/classrooms.json 里，将被忽略：%s" % "、".join(unknown))
        plan = [p for p in plan if p["room"] in set(want)]

    print("=" * 78)
    print("T1-1 前摄采集　日期=%s　偏移=%d 分钟　每节 %d 张 / 间隔 %.0fs　画质=%s"
          % (args.date, args.offset_min, max(args.shots, 1), args.interval, args.quality))
    print("课表：%s（%d 行）；命中 jsbh %d 行 / jsmc %d 行；匹配模式=%s"
          % (os.path.relpath(sched_file, ROOT), stat["rows"], stat["hit_jsbh"],
             stat["hit_jsmc"], args.match_field))
    if stat["hit_jsbh"] * 5 < stat["hit_jsmc"]:
        print("注意：课表里教室名多数落在 jsmc 而不是 jsbh（jsbh 多为「经济学院楼14」这类编号），"
              "默认 auto 已兼容；要严格按 jsbh 过滤请加 --match-field jsbh（计划会大幅变少）。")
    if stat["dup"]:
        print("已按 (教室, 开始时间) 去重 %d 行" % stat["dup"])
    print("计划课次：%d　涉及教室：%d" % (len(plan), len(set(p["room"] for p in plan))))
    print("=" * 78)

    if not plan:
        print("没有可采集的课次（课表里没有改造教室的课，或 --rooms 过滤后为空），退出。")
        return 1

    # ---------------- dry-run：只打印计划，不发请求 ----------------
    if args.dry_run:
        for i, p in enumerate(plan, 1):
            print("[%3d] %s 第%-3s节 计划 %s  %s %s"
                  % (i, pad(p["room"], 12), p["jc"], p["plan_time"], p["kcmc"], p["xm"]))
            names = " ".join("%s_%s_%s_%d.jpg" % (p["room"], args.date, p["jc"], k)
                             for k in range(1, max(args.shots, 1) + 1))
            print("      文件名: %s" % names)
        total = len(plan) * max(args.shots, 1)
        print("-" * 78)
        print("dry-run：计划 %d 课次 x %d 张 = %d 张图，未发出任何请求。"
              % (len(plan), max(args.shots, 1), total))
        print("首课 %s，末课 %s" % (plan[0]["plan_time"], plan[-1]["plan_time"]))
        return 0

    # ---------------- 正式采集 ----------------
    base = hub_base(args.hub)
    out_dir = args.out if os.path.isabs(args.out) else os.path.join(ROOT, args.out)
    os.makedirs(out_dir, exist_ok=True)
    manifest = os.path.join(out_dir, "_manifest.csv")
    failed_csv = os.path.join(out_dir, "_failed.csv")
    ensure_csv(manifest, "room,date,jc,i,file,bytes,md5,stale,ts")
    ensure_csv(failed_csv, "room,date,jc,reason,stale")

    available = check_cameras(base, rooms, out_dir, args.timeout)

    ok_shots, ok_lessons, failed, skipped = 0, 0, 0, 0
    try:
        for idx, p in enumerate(plan, 1):
            room, jc = p["room"], p["jc"]
            now = time.time()
            if now > p["plan_ts"] + args.grace_min * 60:
                skipped += 1
                print("[%3d/%3d] SKIP %s 第%-3s节 计划 %s 已超过 %d 分钟，不补采"
                      % (idx, len(plan), pad(room, 12), jc, p["plan_time"], args.grace_min))
                continue
            if p["plan_ts"] > now:
                wait_until(p["plan_ts"])
            if available is not None and room not in available:
                failed += 1
                print("[%3d/%3d] FAIL %s 第%-3s节 中枢无此前摄 id（见 _no_camera.csv）"
                      % (idx, len(plan), pad(room, 12), jc))
                append_csv(failed_csv, "%s,%s,%s,%s,%d"
                           % (room, args.date, jc, "中枢无此前摄 id", 0))
                continue

            t0 = time.time()
            res = capture(base, room, quality=args.quality, shots=args.shots,
                          interval=args.interval, warmup_wait=args.warmup_wait,
                          compare_gap=args.compare_gap, retries=args.retries,
                          timeout=args.timeout)
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            if not res["ok"]:
                failed += 1
                print("[%3d/%3d] FAIL %s 第%-3s节 %dms  %s"
                      % (idx, len(plan), pad(room, 12), jc, res["elapsed_ms"], res["reason"]))
                reason = str(res["reason"]).replace("\n", " ").replace(",", "；")
                append_csv(failed_csv, "%s,%s,%s,%s,%d"
                           % (room, args.date, jc, reason, 1 if res["stale"] else 0))
                continue

            wrote = 0
            for shot in res["shots"]:
                fname = "%s_%s_%s_%d.jpg" % (room, args.date, jc, shot["i"])
                path = os.path.join(out_dir, fname)
                try:
                    with open(path, "wb") as f:
                        f.write(shot["data"])
                except (IOError, OSError) as e:
                    print("[%3d/%3d] WARN %s 写文件失败 %s: %s"
                          % (idx, len(plan), pad(room, 12), fname, e))
                    continue
                append_csv(manifest, "%s,%s,%s,%d,%s,%d,%s,%d,%s"
                           % (room, args.date, jc, shot["i"], fname, shot["bytes"],
                              shot["md5"], shot["stale"], ts))
                wrote += 1
            ok_shots += wrote
            if wrote:
                ok_lessons += 1
            print("[%3d/%3d] OK   %s 第%-3s节 %d 张 %dms%s"
                  % (idx, len(plan), pad(room, 12), jc, wrote, int((time.time() - t0) * 1000),
                     "（画面静止）" if res.get("note") else ""))
    except KeyboardInterrupt:
        print("\n收到中断，收尾汇总 ...")

    print("-" * 78)
    print("完成：成功课次 %d / %d，写入 %d 张；失败 %d 课次；跳过 %d 课次（超时未采）"
          % (ok_lessons, len(plan), ok_shots, failed, skipped))
    print("清单：%s" % manifest)
    print("失败：%s" % failed_csv)
    print("目录：%s（图里有学生，只用于校内出勤统计，注意保管）" % out_dir)
    return 0


def _run():
    """入口兜底：管道被下游提前关闭（如 `| Select-Object -First 20`）时安静退出。"""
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
