#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
T0-0【前摄勘察】逐间抓一张前摄高清图，先证明「36 路前摄能不能数清人」。

为什么单独做这一步：前摄抓图链路有两个坑，踩了会白采一周数据
  1. 前摄在取流中枢里的 id 就是教室名（如 `崇德楼114`），**没有 `·前` 后缀**，
     写成 `崇德楼114·前` 直接 404；带 `·后` 的才是后摄。
  2. 中枢是「按需拉流」的：没人观看时 `/snap` 会直接把上一次缓存的帧返回
     （实测拿到过 7 天前的画面）。因此每次抓图都必须先「暖机丢一张」、等 >=2 秒，
     再抓正式帧；并用「连取两张比 MD5 + 中枢 frames 计数」判定是不是旧帧。
  另：画面里的 OSD 时间戳各教室互不一致（实测见过 2001 年 / 2026-10-27 / 2026-10-30），
  不能用它判断新旧，本脚本记录的时间一律取系统时钟。

用法:
    python3 tools/probe_front.py                                    # 36 间全抓
    python3 tools/probe_front.py --rooms 崇德楼114,厚德楼103          # 只抓两间
    python3 tools/probe_front.py --out /tmp/probe --warmup-wait 4    # 换目录、加长暖机

产物:
    {out}/{教室名}.jpg          前摄高清图（默认 reports/front_probe/）
    reports/front_probe.md      勘察表（教室 | 分辨率 | KB | 耗时 | 状态）+ 三档汇总
    reports/front_probe_failed.csv   失败清单（room,reason,elapsed_ms）

注意：抓到的画面里有学生，`--out` 指到临时目录时，测完请把图删掉，别留在项目目录里。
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
REPORT_DIR = os.path.join(ROOT, "reports")

# ---------------------------------------------------------------------------
# 公共核心：凭据 / 中枢地址 / 抓图 / 旧帧判定
# 说明：这段在 probe_front.py / quick_snap.py / collect_front_snaps.py 里各存一份，
#       目的是让每个脚本都能单独拷到服务器上跑，不依赖新增的其他文件。
# ---------------------------------------------------------------------------
USER_AGENT = "jiankong-frontsnap/1.0 (+classroom-attendance)"
WARMUP_MIN = 2.0      # 暖机后至少等 2 秒（硬要求：中枢起 ffmpeg 拉流要时间）
COMPARE_MIN = 2.0     # 两张对比帧之间至少隔 2 秒，避免把低帧率画面误判成旧帧

_SECRET_CACHE = None


def _load_secrets():
    """读项目根的 local_secrets.json（已被 .gitignore 排除）。"""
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
    """取流中枢地址：命令行 --hub > 环境变量 CAM_HUB > local_secrets.json > 本机默认值。

    该值属于 local_secrets.json 的内容，任何控制台输出 / 报告里都不打印（见 scrub）。
    """
    return (override or secret("CAM_HUB") or "http://127.0.0.1:9800").rstrip("/")


def scrub(text, base):
    """把消息里意外带出来的中枢地址抹掉，避免内网地址进日志和报告。"""
    text = str(text)
    if base and base in text:
        text = text.replace(base, "<hub>")
    return text


def quality_key(room, quality):
    """中枢 /health 里的 key：低画质就是教室名，其他画质带 @high / @medium 后缀。"""
    return room if quality == "low" else "%s@%s" % (room, quality)


def snap_url(base, room, quality):
    """抓图 URL：{hub}/snap/{urlencode(教室名)}.jpg?quality=high（前摄无 ·前 后缀）。"""
    return "%s/snap/%s.jpg?quality=%s" % (base, urllib.parse.quote(room, safe=""), quality)


def get_snap(base, room, quality, timeout):
    """抓一张图（单次请求，不重试）。返回 {ok,data,ms,err}，任何异常都兜住。"""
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
    except urllib.error.HTTPError as e:      # 注意：HTTPError 是 URLError 的子类，先捕获
        if e.code == 404:
            return fail("HTTP 404（中枢没有这个教室 id，或该路还取不到帧）")
        return fail("HTTP %d" % e.code)
    except urllib.error.URLError as e:
        return fail("连接失败: %s" % (e.reason,))
    except socket.timeout:
        return fail("超时(%ss)" % timeout)
    except Exception as e:                    # noqa: BLE001  兜底，单间失败不能崩全流程
        return fail("%s: %s" % (type(e).__name__, e))

    ms = int((time.time() - t0) * 1000)
    if not data or len(data) < 512:
        return {"ok": False, "data": b"", "ms": ms, "err": "返回内容过小(%d B)" % len(data)}
    if data[:2] != b"\xff\xd8":
        return {"ok": False, "data": b"", "ms": ms, "err": "返回的不是 JPEG"}
    return {"ok": True, "data": data, "ms": ms, "err": ""}


def read_health(base, timeout):
    """读 /health 返回 cameras 字典；取不到返回 None（调用方降级成纯 MD5 判定）。"""
    try:
        req = urllib.request.Request(base + "/health", headers={"User-Agent": USER_AGENT})
        resp = urllib.request.urlopen(req, timeout=timeout)
        try:
            body = resp.read()
        finally:
            resp.close()
        data = json.loads(body.decode("utf-8"))
        cams = data.get("cameras")
        return cams if isinstance(cams, dict) else None
    except Exception:                         # noqa: BLE001  /health 只是辅助信息，失败不阻塞
        return None


def frames_of(cams, key):
    """取中枢某路累计产帧数：它是「有没有在出新帧」的硬证据，比 MD5 可靠。"""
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
    """纯标准库读 JPEG 的 SOF 段拿 (宽, 高)，不解码像素。失败返回 (0, 0)。"""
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
            # SOF0/1/2/3/5/6/7/9/10/11/13/14/15 都带尺寸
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
    """抓一间教室的正式帧：暖机丢首帧 -> 连拍 -> 旧帧判定 -> 重取。

    旧帧判定（这条必须落在代码里，不能只写在注释里）：
      · 同一教室连续两张 MD5 相同，且中枢 /health 的 frames 计数没有增长
        => 中枢没在产新帧，拿到的是缓存旧帧 => 本轮作废，重取（最多 retries 次）
      · MD5 相同但 frames 在涨 => 画面本身静止（空教室 / 黑屏 / 定格），不算旧帧，
        只在 static 上打标，交给人眼判断

    返回：
      {ok, shots:[{i,data,md5,bytes,ms,stale,static}], attempts, stale,
       reason, elapsed_ms, frames_advance}
      ok=False 时 stale=True 表示是「旧帧重取耗尽」而非网络错误。
    """
    key = quality_key(room, quality)
    shots = max(int(shots), 1)
    t_start = time.time()
    reason, give_up_stale = "", False
    attempts, stale_hits, advance = 0, 0, None

    for attempt in range(max(int(retries), 0) + 1):
        attempts = attempt + 1
        # 重取时把暖机时间再拉长，等中枢把流彻底拉起来
        wait = max(float(warmup_wait), WARMUP_MIN) + attempt * 2.0

        # ---- 1) 暖机：请求一次并丢弃（唤醒中枢按需拉流）----
        warm = get_snap(base, room, quality, timeout)
        if not warm["ok"]:
            reason = "暖机失败: " + warm["err"]
            time.sleep(2.0)
            continue
        time.sleep(wait)

        # ---- 2) 取第一张正式帧，同时记下中枢此刻的产帧数 ----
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

        # ---- 3) 对照帧：只抓 1 张时补一张（连取 2 张、只用后一张）----
        ctrl = None
        if len(taken) == 1:
            time.sleep(max(float(compare_gap), COMPARE_MIN))
            ctrl = get_snap(base, room, quality, timeout)
            if not ctrl["ok"]:
                reason = "对照帧失败: " + ctrl["err"]
                time.sleep(2.0)
                continue
        h2 = frames_of(read_health(base, timeout), key)

        # ---- 4) 旧帧判定 ----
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

        # ---- 5) 收下画面（shots==1 时用后一张对照帧作正式帧）----
        static = bool(same and advance is not None and advance > 0)
        official = taken if len(taken) >= 2 else [ctrl]
        out = []
        for i, f in enumerate(official, 1):
            out.append({"i": i, "data": f["data"], "md5": md5hex(f["data"]),
                        "bytes": len(f["data"]), "ms": f["ms"],
                        "stale": 0, "static": 1 if static else 0})
        return {"ok": True, "shots": out, "attempts": attempts, "stale": False,
                "reason": "", "elapsed_ms": int((time.time() - t_start) * 1000),
                "frames_advance": advance,
                "note": "画面静止(中枢有产新帧)" if static else ""}

    return {"ok": False, "shots": [], "attempts": attempts, "stale": give_up_stale,
            "reason": reason or "未知失败", "elapsed_ms": int((time.time() - t_start) * 1000),
            "frames_advance": advance, "note": "旧帧重取 %d 次仍失败" % stale_hits if stale_hits else ""}


# ---------------------------------------------------------------------------
# 勘察专用
# ---------------------------------------------------------------------------
FULL_W, FULL_H = 1920, 1080      # quality=high 应为 1080p 主码流
MIN_BYTES_OK = 80 * 1024         # 1080p 实测 300KB 上下；< 80KB 多半糊了 / 全黑


def load_rooms(path=None):
    with open(path or os.path.join(ROOT, "data", "classrooms.json"), encoding="utf-8") as f:
        return json.load(f).get("rooms") or []


def parse_rooms(arg):
    """逗号（半角/全角/空格）分隔的教室名列表；空 -> None 表示全部。"""
    if not arg:
        return None
    arg = arg.replace("，", ",").replace(" ", ",")
    return [x for x in (p.strip() for p in arg.split(",")) if x]


def pad(text, width):
    """按显示宽度右补空格（中文按 2 列算），控制台表格才对得齐。"""
    import unicodedata
    used = 0
    for ch in text:
        used += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return text + " " * max(width - used, 0)


def grade_capture(res):
    """三档分级：可用 / 视野需人工确认 / 失败。"""
    if not res["ok"]:
        return "失败"
    w, h = res["width"], res["height"]
    if w >= FULL_W and h >= FULL_H and res["bytes"] >= MIN_BYTES_OK:
        return "可用"
    return "视野需人工确认"


def main():
    ap = argparse.ArgumentParser(
        description="T0-0 前摄勘察：逐间抓一张前摄高清图，输出勘察表与失败清单")
    ap.add_argument("--out", default=os.path.join("reports", "front_probe"),
                    help="图片目录（相对项目根，或绝对路径），默认 reports/front_probe")
    ap.add_argument("--rooms", default="", help="只抓这些教室，逗号分隔；缺省=教室清单全部 36 间")
    ap.add_argument("--timeout", type=float, default=30.0, help="单次请求超时秒数，默认 30")
    ap.add_argument("--warmup-wait", type=float, default=3.0,
                    help="暖机丢首帧后等待秒数，默认 3（不小于 2）")
    ap.add_argument("--compare-gap", type=float, default=2.0,
                    help="两张对比帧的最小间隔秒数，默认 2")
    ap.add_argument("--retries", type=int, default=2, help="旧帧 / 失败重取次数，默认 2")
    ap.add_argument("--quality", default="high", choices=("low", "medium", "high"),
                    help="画质档位，默认 high(1080p)")
    ap.add_argument("--hub", default="", help="中枢地址，缺省按 CAM_HUB 读（不打印）")
    ap.add_argument("--between", type=float, default=0.5, help="两间教室之间的间隔秒数，默认 0.5")
    ap.add_argument("--report", default=os.path.join(REPORT_DIR, "front_probe.md"))
    ap.add_argument("--failed", default=os.path.join(REPORT_DIR, "front_probe_failed.csv"))
    args = ap.parse_args()

    base = hub_base(args.hub)
    out_dir = args.out if os.path.isabs(args.out) else os.path.join(ROOT, args.out)
    os.makedirs(out_dir, exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(args.report)), exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(args.failed)), exist_ok=True)

    all_rooms = load_rooms()
    want = parse_rooms(args.rooms)
    if want:
        known = set(r["name"] for r in all_rooms)
        unknown = [x for x in want if x not in known]
        if unknown:
            print("提示：以下教室名不在 data/classrooms.json 里，仍会尝试抓取：%s" % ",".join(unknown))
        targets = [r for r in all_rooms if r["name"] in set(want)]
        # 保持 --rooms 的给定顺序，便于按需复测
        order = dict((n, i) for i, n in enumerate(want))
        targets.sort(key=lambda r: order.get(r["name"], 999))
    else:
        targets = list(all_rooms)

    print("=" * 78)
    print("T0-0 前摄勘察：%d 间教室  画质=%s  暖机等待=%.1fs  超时=%.0fs"
          % (len(targets), args.quality, max(args.warmup_wait, WARMUP_MIN), args.timeout))
    print("前摄 id = 教室名（无 ·前 后缀）；取流中枢地址按 CAM_HUB 读取，不打印")
    print("图片目录：%s" % out_dir)
    print("=" * 78)

    rows, failed = [], []
    for idx, room in enumerate(targets, 1):
        name = room["name"]
        res = capture(base, name, quality=args.quality, shots=1, interval=args.compare_gap,
                      warmup_wait=args.warmup_wait, compare_gap=args.compare_gap,
                      retries=args.retries, timeout=args.timeout)
        item = {"room": name, "ok": res["ok"], "stale": res["stale"],
                "reason": res["reason"], "elapsed_ms": res["elapsed_ms"],
                "attempts": res["attempts"], "bytes": 0, "width": 0, "height": 0,
                "md5": "", "file": "", "static": 0, "note": res.get("note", "")}
        if res["ok"]:
            shot = res["shots"][-1]
            w, h = jpeg_size(shot["data"])
            path = os.path.join(out_dir, "%s.jpg" % name)
            try:
                with open(path, "wb") as f:
                    f.write(shot["data"])
            except (IOError, OSError) as e:
                item["ok"] = False
                item["reason"] = "写文件失败: %s" % e
                path = ""
            if item["ok"]:
                item.update({"bytes": shot["bytes"], "width": w, "height": h,
                             "md5": shot["md5"], "file": path,
                             "static": shot.get("static", 0)})
        item["grade"] = grade_capture(item)
        rows.append(item)

        if item["ok"]:
            print("[%2d/%2d] OK   %s %dx%d  %4dKB  %5dms  %s"
                  % (idx, len(targets), pad(name, 12), item["width"], item["height"],
                     item["bytes"] // 1024, item["elapsed_ms"], item["grade"]
                     + ("（重取%d次）" % (item["attempts"] - 1) if item["attempts"] > 1 else "")))
        else:
            failed.append(item)
            print("[%2d/%2d] FAIL %s %dms  原因: %s"
                  % (idx, len(targets), pad(name, 12), item["elapsed_ms"], item["reason"]))
        if args.between > 0 and idx < len(targets):
            time.sleep(args.between)

    # ---- 汇总 ----
    good = [r for r in rows if r["grade"] == "可用"]
    gray = [r for r in rows if r["grade"] == "视野需人工确认"]
    bad = [r for r in rows if r["grade"] == "失败"]
    avg_ms = int(sum(r["elapsed_ms"] for r in rows) / len(rows)) if rows else 0

    print("-" * 78)
    print("汇总：可用 %d / 视野需人工确认 %d / 失败 %d（共 %d 间，单间平均 %.1fs）"
          % (len(good), len(gray), len(bad), len(rows), avg_ms / 1000.0))
    if gray:
        print("  视野需人工确认：%s" % "、".join(r["room"] + "(%dx%d)" % (r["width"], r["height"])
                                          for r in gray))
    if bad:
        print("  失败：%s" % "、".join(r["room"] for r in bad))
    print("  提醒：抓图成功不等于视野够用，座位区是否全可见、人头是否 >=40px 必须人眼看图。")

    # ---- 写报告 ----
    write_report(args.report, rows, args, base)
    write_failed_csv(args.failed, rows)
    print("报告：%s" % args.report)
    print("失败清单：%s（%d 条）" % (args.failed, len(bad)))
    print("图片在 %s，含学生画面，测完请及时清理。" % out_dir)
    return 0


def write_report(path, rows, args, base):
    out_dir = args.out if os.path.isabs(args.out) else os.path.join(ROOT, args.out)
    out_dir = os.path.abspath(out_dir)
    lines = []
    lines.append("# T0-0 前摄勘察报告")
    lines.append("")
    lines.append("- 生成时间（系统时钟）：%s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    lines.append("- 教室数：%d（`data/classrooms.json`%s）"
                 % (len(rows), "，--rooms 过滤" if args.rooms else " 全部"))
    lines.append("- 抓图口径：`/snap/{教室名}.jpg?quality=%s`，前摄 id 无 `·前` 后缀" % args.quality)
    lines.append("- 防旧帧：每次先暖机丢 1 张、等 %.1fs 后取正式帧；"
                 "连取两张 MD5 相同且中枢 frames 不增即判 stale，重取最多 %d 次"
                 % (max(args.warmup_wait, WARMUP_MIN), args.retries))
    lines.append("- 取流中枢地址按 `CAM_HUB` 读取，本报告不记录（属 local_secrets.json 内容）")
    lines.append("- 时间一律取系统时钟：各教室画面 OSD 时间戳互不一致，不能用来判断新旧")
    lines.append("")
    lines.append("## 逐间结果")
    lines.append("")
    lines.append("| 教室 | 分辨率 | KB | 耗时 | 状态 |")
    lines.append("|---|---|---|---|---|")
    for r in rows:
        if r["ok"]:
            status = r["grade"]
            extras = []
            if r["static"]:
                extras.append("画面静止")
            if r["attempts"] > 1:
                extras.append("重取%d次" % (r["attempts"] - 1))
            if extras:
                status += "（%s）" % "、".join(extras)
        else:
            status = "失败：%s" % r["reason"]
        res_txt = "%dx%d" % (r["width"], r["height"]) if r["ok"] else "-"
        kb_txt = "%d" % (r["bytes"] // 1024) if r["ok"] else "-"
        lines.append("| %s | %s | %s | %dms | %s |"
                     % (r["room"], res_txt, kb_txt, r["elapsed_ms"], status))
    lines.append("")

    good = [r for r in rows if r["grade"] == "可用"]
    gray = [r for r in rows if r["grade"] == "视野需人工确认"]
    bad = [r for r in rows if r["grade"] == "失败"]
    avg_ms = int(sum(r["elapsed_ms"] for r in rows) / len(rows)) if rows else 0
    lines.append("## 三档汇总")
    lines.append("")
    lines.append("| 档位 | 数量 | 判定 |")
    lines.append("|---|---|---|")
    lines.append("| 可用 | %d | >=%dx%d 且 >=%dKB，画质达标 |"
                 % (len(good), FULL_W, FULL_H, MIN_BYTES_OK // 1024))
    lines.append("| 视野需人工确认 | %d | 抓到了图，但分辨率 / 体积不达标，需人眼确认视野 |" % len(gray))
    lines.append("| 失败 | %d | 404 / 超时 / 旧帧重取耗尽 |" % len(bad))
    lines.append("")
    lines.append("- 单间平均耗时 %.1fs（含暖机等待）；按此估算，跑满 36 间约 %.1f 分钟"
                 % (avg_ms / 1000.0, 36 * avg_ms / 60000.0))
    for title, group in (("可用", good), ("视野需人工确认", gray), ("失败", bad)):
        lines.append("")
        lines.append("**%s（%d 间）**：%s" % (title, len(group),
                                          "、".join(r["room"] for r in group) or "无"))
    lines.append("")
    lines.append("## 人工确认清单（必须做）")
    lines.append("")
    lines.append("1. 逐张看 `%s/` 下的图：座位区是否完整可见、后排人头是否可辨（>=40px）。"
                 % out_dir)
    lines.append("2. 把「视野不足 / 全黑 / 镜头被挡」的教室记下来，这些教室后续只能出低置信结果。")
    lines.append("3. 抓图时中枢会为每间按需起一路 1080p 拉流，空闲 120 秒才回收；"
                 "全量勘察会把负载顶起来，生产时段建议分批 `--rooms` 跑。")
    lines.append("4. 图里有学生人脸：本报告只保留表格，图片用完就删；要复看随时重抓，"
                 "建议 `--out docs/camera-audit/front`（该路径已被 .gitignore 排除）。")
    lines.append("")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines))


def write_failed_csv(path, rows):
    bad = [r for r in rows if not r["ok"]]
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write("room,reason,elapsed_ms\n")
        for r in bad:
            reason = str(r["reason"]).replace("\n", " ").replace(",", "；")
            f.write("%s,%s,%d\n" % (r["room"].replace(",", "；"), reason, r["elapsed_ms"]))


def _run():
    """入口兜底：管道被下游提前关闭（如 `| Select-Object -First 20`）时安静退出，不报错。"""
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
