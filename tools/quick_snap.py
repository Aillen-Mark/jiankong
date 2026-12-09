#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
T0-4b【快速验证抓图】按需抓若干张前摄验证图，先肉眼确认「图能不能数人」再谈模型。

和 probe_front.py 的区别：这个是**取数据集**用的，文件名带时间戳、落一份清单
`_manifest.csv`，可以反复追加抓；probe_front.py 是勘察，一间一张、出一张表。

口径（和采集脚本一致，别改）：
  · 前摄 id = 教室名（`崇德楼114`），**没有 `·前` 后缀**，写错直接 404
  · URL：{CAM_HUB}/snap/{urlencode(教室名)}.jpg?quality=high
  · 防旧帧：先暖机丢 1 张、等 >=2 秒再取正式帧；连取两张 MD5 相同且中枢 frames
    不增 => stale，重取最多 2 次；仍 stale 就记失败清单，不写脏图进数据集

用法:
    python3 tools/quick_snap.py --rooms all                          # 36 间各 1 张
    python3 tools/quick_snap.py --rooms 崇德楼114,厚德楼103 --shots 3
    python3 tools/quick_snap.py --rooms 教学4楼4230 --out /tmp/q30

产物:
    {out}/{教室名}_{YYYYMMDD_HHMMSS}.jpg
    {out}/_manifest.csv     room,file,bytes,md5,stale,ts
    {out}/_failed.csv       room,reason,stale,ts（失败/旧帧重取耗尽）
"""
import argparse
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
    except Exception:                         # noqa: BLE001  /health 只是辅助信息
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


def jpeg_size(data):
    """纯标准库读 JPEG SOF 段拿 (宽, 高)。失败返回 (0, 0)。"""
    try:
        if data[:2] != b"\xff\xd8":
            return (0, 0)
        i, n = 2, len(data)
        while i < n - 9:
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7 or marker == 0x01:
                i += 2
                continue
            seg = (data[i + 2] << 8) | data[i + 3]
            if seg < 2:
                return (0, 0)
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                          0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                h = (data[i + 5] << 8) | data[i + 6]
                w = (data[i + 7] << 8) | data[i + 8]
                return (w, h)
            i += 2 + seg
    except IndexError:
        return (0, 0)
    return (0, 0)


def capture(base, room, quality="high", shots=1, interval=5.0, warmup_wait=3.0,
            compare_gap=2.0, retries=2, timeout=30.0):
    """暖机丢首帧 -> 连拍 shots 张 -> 旧帧判定 -> 重取（最多 retries 次）。

    旧帧判定：连续两张 MD5 相同且中枢 frames 计数不增 => 旧帧，本轮作废重取；
              MD5 相同但 frames 在涨 => 画面静止（空教室），不算旧帧，只打标。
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
# 快速抓图
# ---------------------------------------------------------------------------
def load_rooms():
    with open(os.path.join(ROOT, "data", "classrooms.json"), encoding="utf-8") as f:
        return json.load(f).get("rooms") or []


def parse_rooms(arg):
    arg = (arg or "").replace("，", ",").replace(" ", ",")
    return [x for x in (p.strip() for p in arg.split(",")) if x]


def pad(text, width):
    """按显示宽度右补空格（中文按 2 列算），控制台表格才对得齐。"""
    import unicodedata
    used = 0
    for ch in text:
        used += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return text + " " * max(width - used, 0)


def ensure_csv(path, header):
    """清单追加写：文件不存在时先写表头，避免多次运行把历史记录冲掉。"""
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(header + "\n")


def append_csv(path, line):
    with open(path, "a", encoding="utf-8", newline="") as f:
        f.write(line + "\n")


def unique_path(out_dir, room, when):
    """{教室名}_{YYYYMMDD_HHMMSS}.jpg；同秒重复抓同一间时补 _2/_3 后缀。"""
    stem = "%s_%s" % (room, when)
    path = os.path.join(out_dir, stem + ".jpg")
    n = 2
    while os.path.exists(path):
        path = os.path.join(out_dir, "%s_%d.jpg" % (stem, n))
        n += 1
    return path


def main():
    ap = argparse.ArgumentParser(
        description="T0-4b 快速验证抓图：抓前摄验证图并落 _manifest.csv")
    ap.add_argument("--rooms", required=True,
                    help="必填：教室名逗号分隔，或 all 表示 36 间全抓")
    ap.add_argument("--out", default=os.path.join("data", "attendance-dataset", "quick30"),
                    help="输出目录，默认 data/attendance-dataset/quick30")
    ap.add_argument("--shots", type=int, default=1, help="每间抓几张，默认 1")
    ap.add_argument("--interval", type=float, default=5.0, help="多张之间的间隔秒数，默认 5")
    ap.add_argument("--timeout", type=float, default=30.0, help="单次请求超时秒数，默认 30")
    ap.add_argument("--warmup-wait", type=float, default=3.0, help="暖机后等待秒数，默认 3（>=2）")
    ap.add_argument("--compare-gap", type=float, default=2.0,
                    help="只抓 1 张时补的对照帧间隔秒数，默认 2")
    ap.add_argument("--retries", type=int, default=2, help="旧帧/失败重取次数，默认 2")
    ap.add_argument("--quality", default="high", choices=("low", "medium", "high"))
    ap.add_argument("--hub", default="", help="中枢地址，缺省按 CAM_HUB 读（不打印）")
    ap.add_argument("--between", type=float, default=0.5, help="两间教室之间的间隔秒数，默认 0.5")
    args = ap.parse_args()

    base = hub_base(args.hub)
    out_dir = args.out if os.path.isabs(args.out) else os.path.join(ROOT, args.out)
    os.makedirs(out_dir, exist_ok=True)
    manifest = os.path.join(out_dir, "_manifest.csv")
    failed_csv = os.path.join(out_dir, "_failed.csv")
    ensure_csv(manifest, "room,file,bytes,md5,stale,ts")
    ensure_csv(failed_csv, "room,reason,stale,ts")

    all_rooms = load_rooms()
    want = parse_rooms(args.rooms)
    if not want:
        print("--rooms 为空。用法：--rooms all 或 --rooms 崇德楼114,厚德楼103")
        return 2
    if len(want) == 1 and want[0].lower() == "all":
        targets = all_rooms
    else:
        known = set(r["name"] for r in all_rooms)
        order = dict((n, i) for i, n in enumerate(want))
        targets = [r for r in all_rooms if r["name"] in order]
        targets.sort(key=lambda r: order.get(r["name"], 999))
        unknown = [n for n in want if n not in known]
        if unknown:
            print("警告：%s 不在 data/classrooms.json 里，这些教室无法抓（前摄 id 必须与教室名完全一致）"
                  % "、".join(unknown))
    if not targets:
        print("没有可抓的教室，退出。")
        return 2

    print("=" * 78)
    print("T0-4b 快速抓图：%d 间 x %d 张  画质=%s  输出=%s"
          % (len(targets), max(args.shots, 1), args.quality, out_dir))
    print("前摄 id = 教室名（无 ·前 后缀）；中枢地址按 CAM_HUB 读取，不打印")
    print("=" * 78)

    ok_files, fail_rooms, stale_drop = 0, 0, 0
    for idx, room in enumerate(targets, 1):
        name = room["name"]
        res = capture(base, name, quality=args.quality, shots=args.shots,
                      interval=args.interval, warmup_wait=args.warmup_wait,
                      compare_gap=args.compare_gap, retries=args.retries,
                      timeout=args.timeout)
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        if not res["ok"]:
            fail_rooms += 1
            if res["stale"]:
                stale_drop += 1
            print("[%2d/%2d] FAIL %s %dms  原因: %s"
                  % (idx, len(targets), pad(name, 12), res["elapsed_ms"], res["reason"]))
            reason = str(res["reason"]).replace("\n", " ").replace(",", "；")
            append_csv(failed_csv, "%s,%s,%d,%s" % (name, reason, 1 if res["stale"] else 0, ts))
            if args.between > 0 and idx < len(targets):
                time.sleep(args.between)
            continue

        for shot in res["shots"]:
            when = time.strftime("%Y%m%d_%H%M%S")
            path = unique_path(out_dir, name, when)
            try:
                with open(path, "wb") as f:
                    f.write(shot["data"])
            except (IOError, OSError) as e:
                print("[%2d/%2d] FAIL %s 写文件失败: %s" % (idx, len(targets), pad(name, 12), e))
                append_csv(manifest, "%s,,0,,0,%s" % (name, ts))
                continue
            w, h = jpeg_size(shot["data"])
            append_csv(manifest, "%s,%s,%d,%s,%d,%s"
                       % (name, os.path.basename(path), shot["bytes"], shot["md5"],
                          shot["stale"], ts))
            ok_files += 1
            print("[%2d/%2d] OK   %s %s  %dx%d  %dKB  %dms%s"
                  % (idx, len(targets), pad(name, 12), os.path.basename(path), w, h,
                     shot["bytes"] // 1024, shot["ms"],
                     "（画面静止）" if shot.get("static") else ""))
        if args.between > 0 and idx < len(targets):
            time.sleep(args.between)

    print("-" * 78)
    print("完成：写入 %d 张，失败教室 %d 间（其中旧帧重取耗尽 %d 间）。"
          % (ok_files, fail_rooms, stale_drop))
    print("清单：%s" % manifest)
    print("失败：%s" % failed_csv)
    print("图里有学生，看完请清理不需要的图。")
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
