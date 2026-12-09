#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""解析全校多媒体与考场监控表，构建统一教室清单 data/classrooms.json。

数据源（按优先级合并，同一物理教室去重并保留所有别名）：
  1) 《202508山师多媒体改造IP20250908(标黄)(1)(1).xlsx》：36 间改造教室（前/后 72 路）
  2) 《BC区标准化考场1.xls》（或预先导出的 data/bc-exam-rooms.json）：
     长清湖文渊楼 B/C 区 + 千佛山教学一~四楼 246 间标准化教室（云台 + 半球）
  3) 本地课表缓存（data/cache/schedule-*.json + data/semester-schedule-rooms.json +
     data/academic/ug_courses_*.json）自动建立 apiName / apiNames 别名并统计全校
     尚无摄像头覆盖的排课教室清单。

用法:
  python tools/build_classrooms.py
  python tools/build_classrooms.py --live-api   # 追加联机查询 ROSTER_API（较慢）
"""
import argparse
import collections
import datetime as dt
import json
import os
import re
import struct
import sys
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

from _secrets import headers, secret  # noqa: E402
from room_util import canon_room, room_aliases  # noqa: E402

XLSX = os.path.join(ROOT, "202508山师多媒体改造IP20250908(标黄)(1)(1).xlsx")
BC_XLS = os.path.join(ROOT, "BC区标准化考场1.xls")
BC_JSON = os.path.join(ROOT, "data", "bc-exam-rooms.json")
OUT = os.path.join(ROOT, "data", "classrooms.json")


def _load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def read_upgrade_excel():
    """读取 36 间改造教室（202508山师多媒体改造IP）。"""
    import openpyxl

    wb = openpyxl.load_workbook(XLSX)
    ws = wb["电脑IP"]
    rooms = []
    building = None
    for row in range(3, ws.max_row + 1):
        b = ws.cell(row, 2).value
        if b:
            building = str(b).strip()
        no = ws.cell(row, 3).value
        if no is None:
            continue
        size = str(ws.cell(row, 4).value or "").strip()
        front = str(ws.cell(row, 5).value or "").strip()
        back = str(ws.cell(row, 6).value or "").strip()
        highlight = False
        for c in range(1, 7):
            fg = ws.cell(row, c).fill
            try:
                if fg and fg.fgColor and str(fg.fgColor.rgb).upper() in ("FFFFFF00", "00FFFF00"):
                    highlight = True
            except Exception:
                pass
        name = "%s%s" % (building, str(no).strip())
        campus = "千佛山校区" if "教学" in (building or "") else "长清湖校区"
        rooms.append({
            "id": "%s-%s" % (building, str(no).strip()),
            "campus": campus,
            "building": building,
            "room": str(no).strip(),
            "name": name,
            "canonicalKey": canon_room(name),
            "size": "大教室" if size == "大" else "小教室",
            "sizeCode": size,
            "frontIp": front,
            "backIp": back,
            "ptzIp": back if back.startswith("10.20.4.") else "",
            "domeIps": [],
            "highlight": highlight,
            "source": "upgrade_2025",
            "authGroup": "upgrade",
            "hasCamera": bool(front or back),
            "cameraReady": bool(secret("CAM_PWD", "")),
        })
    return rooms


_IP_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


def _read_ole_workbook_stream(path):
    """纯标准库读取 .xls (OLE2 CFBF) 里的 Workbook/Book 二进制流（零外部依赖）。"""
    with open(path, "rb") as f:
        data = f.read()
    if data[:8] != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise ValueError("不是有效的 OLE2 .xls 文件: %s" % path)
    sec_shift, mini_shift = struct.unpack_from("<HH", data, 30)
    sec_sz, mini_sz = 1 << sec_shift, 1 << mini_shift
    first_dir = struct.unpack_from("<I", data, 48)[0]
    first_mini_fat, _ = struct.unpack_from("<II", data, 60)
    first_difat, num_difat = struct.unpack_from("<II", data, 68)
    mini_cutoff = struct.unpack_from("<I", data, 56)[0]

    def sec_off(sid):
        return 512 + sid * sec_sz

    fat_sids = [x for x in struct.unpack_from("<109I", data, 76) if x < 0xFFFFFFFC]
    cur_dif = first_difat
    for _ in range(num_difat):
        if cur_dif >= 0xFFFFFFFC:
            break
        vals = struct.unpack_from("<%dI" % (sec_sz // 4), data, sec_off(cur_dif))
        fat_sids.extend(x for x in vals[:-1] if x < 0xFFFFFFFC)
        cur_dif = vals[-1]

    fat = []
    for sid in fat_sids:
        fat.extend(struct.unpack_from("<%dI" % (sec_sz // 4), data, sec_off(sid)))

    def read_chain(start, total_len=None):
        out = bytearray()
        sid, seen = start, set()
        while sid < 0xFFFFFFFC and sid not in seen:
            seen.add(sid)
            off = sec_off(sid)
            out.extend(data[off:off + sec_sz])
            sid = fat[sid] if sid < len(fat) else 0xFFFFFFFE
        return bytes(out[:total_len] if total_len is not None else out)

    dir_bytes = read_chain(first_dir)
    entries, root_start, root_size = {}, 0xFFFFFFFE, 0
    for off in range(0, len(dir_bytes), 128):
        ch = dir_bytes[off:off + 128]
        if len(ch) < 128:
            break
        nl = struct.unpack_from("<H", ch, 64)[0]
        if nl < 2 or nl > 64:
            continue
        nm = ch[:nl - 2].decode("utf-16le", "ignore")
        s_sec, s_sz = struct.unpack_from("<II", ch, 116)
        if ch[66] == 5:
            root_start, root_size = s_sec, s_sz
        elif nm:
            entries[nm] = (s_sec, s_sz)

    for cand in ("Workbook", "Book", "WORKBOOK"):
        if cand in entries:
            s_sec, s_sz = entries[cand]
            if s_sz < mini_cutoff and root_start < 0xFFFFFFFC:
                mini_stream = read_chain(root_start, root_size)
                mfat_bytes = read_chain(first_mini_fat) if first_mini_fat < 0xFFFFFFFC else b""
                mfat = list(struct.unpack_from("<%dI" % (len(mfat_bytes) // 4), mfat_bytes)) if mfat_bytes else []
                out, sid = bytearray(), s_sec
                while sid < 0xFFFFFFFC and sid < len(mfat):
                    out.extend(mini_stream[sid * mini_sz:(sid + 1) * mini_sz])
                    sid = mfat[sid]
                return bytes(out[:s_sz])
            return read_chain(s_sec, s_sz)
    raise ValueError("未找到 Workbook 流")


def _parse_biff8_sst(wb, start_pos):
    recs = []
    pos = start_pos
    while pos + 4 <= len(wb):
        rt, rl = struct.unpack_from("<HH", wb, pos)
        if not recs and rt == 0x00FC:
            recs.append(wb[pos + 4:pos + 4 + rl])
        elif recs and rt == 0x003C:
            recs.append(wb[pos + 4:pos + 4 + rl])
        else:
            break
        pos += 4 + rl
    state = [0, 8]  # [rec_idx, offset]

    def read_u8():
        if state[1] >= len(recs[state[0]]):
            state[0] += 1
            state[1] = 0
        v = recs[state[0]][state[1]]
        state[1] += 1
        return v

    def read_u16():
        return read_u8() | (read_u8() << 8)

    def read_u32():
        return read_u16() | (read_u16() << 16)

    def read_chars(cch, is_unicode):
        out, rem = [], cch
        while rem > 0:
            if state[1] >= len(recs[state[0]]):
                state[0] += 1
                state[1] = 1
                is_unicode = bool(recs[state[0]][0] & 1)
            step = 2 if is_unicode else 1
            avail = (len(recs[state[0]]) - state[1]) // step
            take = min(rem, avail)
            if take == 0:
                chunk = bytes([read_u8(), read_u8()]) if is_unicode else bytes([read_u8()])
                out.append(chunk.decode("utf-16le" if is_unicode else "latin1", "ignore"))
                rem -= 1
            else:
                seg = recs[state[0]][state[1]:state[1] + take * step]
                state[1] += take * step
                out.append(seg.decode("utf-16le" if is_unicode else "latin1", "ignore"))
                rem -= take
        return "".join(out)

    cst_unique = struct.unpack_from("<I", recs[0], 4)[0]
    sst = []
    for _ in range(cst_unique):
        cch = read_u16()
        fl = read_u8()
        uni, asian, rich = bool(fl & 0x01), bool(fl & 0x04), bool(fl & 0x08)
        rt_runs = read_u16() if rich else 0
        ext_sz = read_u32() if asian else 0
        sst.append(read_chars(cch, uni))
        for _ in range(rt_runs * 4 + ext_sz):
            read_u8()
    return sst


def _read_xls_sheets_biff8(path):
    """纯 Python 读取 .xls 全部 Sheet -> [(sheet_name, [row_list, ...]), ...]。"""
    try:
        import xlrd  # 有 xlrd 时优先走 xlrd
        bk = xlrd.open_workbook(path)
        return [(s.name, [s.row_values(r) for r in range(s.nrows)]) for s in bk.sheets()]
    except ImportError:
        pass

    wb = _read_ole_workbook_stream(path)
    sheets_meta, sst = [], []
    pos, n = 0, len(wb)
    while pos + 4 <= n:
        rt, rl = struct.unpack_from("<HH", wb, pos)
        rec = wb[pos + 4:pos + 4 + rl]
        if rt == 0x0085:
            off = struct.unpack_from("<I", rec, 0)[0]
            cch, fl = rec[6], rec[7]
            nm = rec[8:8 + (cch * 2 if fl & 1 else cch)].decode("utf-16le" if fl & 1 else "latin1", "ignore")
            sheets_meta.append((nm, off))
        elif rt == 0x00FC:
            sst = _parse_biff8_sst(wb, pos)
        pos += 4 + rl

    out = []
    for nm, off in sheets_meta:
        cells = {}
        p, depth = off, 0
        while p + 4 <= n:
            rt, rl = struct.unpack_from("<HH", wb, p)
            rec = wb[p + 4:p + 4 + rl]
            p += 4 + rl
            if rt == 0x0809:
                depth += 1
            elif rt == 0x000A:
                depth -= 1
                if depth <= 0:
                    break
            elif rt == 0x00FD and len(rec) >= 10:
                r, c, _, idx = struct.unpack_from("<HHHI", rec, 0)
                if idx < len(sst):
                    cells.setdefault(r, {})[c] = sst[idx]
            elif rt == 0x0204 and len(rec) >= 8:
                r, c, _, cch = struct.unpack_from("<HHHH", rec, 0)
                cells.setdefault(r, {})[c] = rec[8:8 + cch].decode("gbk", "ignore")
            elif rt == 0x0203 and len(rec) >= 14:
                r, c, _ = struct.unpack_from("<HHH", rec, 0)
                val = struct.unpack_from("<d", rec, 6)[0]
                cells.setdefault(r, {})[c] = int(val) if float(val).is_integer() else val
            elif rt in (0x027E, 0x00BD):
                r, c0 = struct.unpack_from("<HH", rec, 0)
                cnt = 1 if rt == 0x027E else max(0, (len(rec) - 6) // 6)
                for i in range(cnt):
                    rk = struct.unpack_from("<I", rec, 4 + i * 6 + 2)[0]
                    if rk & 2:
                        v = struct.unpack("<i", struct.pack("<I", rk & ~3))[0] >> 2
                    else:
                        v = struct.unpack("<d", b"\x00" * 4 + struct.pack("<I", rk & ~3))[0]
                    if rk & 1:
                        v /= 100.0
                    cells.setdefault(r, {})[c0 + i] = int(v) if float(v).is_integer() else v
        max_r = max(cells.keys()) + 1 if cells else 0
        grid = []
        for r in range(max_r):
            row_map = cells.get(r) or {}
            max_c = max(row_map.keys()) + 1 if row_map else 0
            grid.append([row_map.get(c, None) for c in range(max_c)])
        out.append((nm, grid))
    return out


def parse_bc_xls(path=BC_XLS, save_json=BC_JSON):
    """直接解析《BC区标准化考场1.xls》（无须手工预导出 json），并在指定路径缓存结果。"""
    def _clean(v):
        if v is None:
            return ""
        if isinstance(v, float) and v.is_integer():
            return str(int(v))
        return str(v).strip()

    sheets = _read_xls_sheets_biff8(path)
    raw_cams = []
    rooms_map = collections.OrderedDict()
    for sheet_name, rows in sheets:
        campus = "长清湖校区" if "长清湖" in sheet_name else "千佛山校区"
        cam_type = "ptz" if "云台" in sheet_name else "dome"
        cur_b, cur_r = "", ""
        for r in rows[2:]:
            joined = " ".join(_clean(x) for x in r if x is not None)
            if not joined or "汇总" in joined or "没有装" in joined:
                continue
            ip = ""
            for cell in r:
                s = _clean(cell)
                if _IP_RE.match(s):
                    ip = s
                    break
            if not ip:
                continue
            if campus == "长清湖校区":
                b = _clean(r[1] if len(r) > 1 else "")
                if b:
                    if b in ("B区", "C区"):
                        b = "文渊楼" + b
                    cur_b = b
                rm_raw = _clean(r[2] if len(r) > 2 else "")
                if rm_raw:
                    cur_r = rm_raw
                else:
                    rm_raw = cur_r
                notes_src = r[4:]
            else:
                b = _clean(r[2] if len(r) > 2 else "")
                if b:
                    cur_b = b
                rm_raw = _clean(r[3] if len(r) > 3 else "")
                if rm_raw:
                    cur_r = rm_raw
                else:
                    rm_raw = cur_r
                notes_src = r[5:]

            if not cur_b or not rm_raw:
                continue
            # 清理「考务办 4233」「考务办B102」等备注前缀，保留标准化房间号与 notes
            notes = []
            exam_cnt = None
            rm_clean = re.sub(r"-\d+$", "", rm_raw).strip()
            for kw in ("考务办", "备用"):
                if kw in rm_clean:
                    notes.append(kw)
                    rm_clean = rm_clean.replace(kw, "").strip()
            if not rm_clean:
                continue
            for cell in notes_src:
                sv = _clean(cell)
                if not sv or _IP_RE.match(sv):
                    continue
                if re.fullmatch(r"\d+(?:\.0)?", sv):
                    iv = int(float(sv))
                    if 1 <= iv <= 10:
                        exam_cnt = iv if exam_cnt is None else max(exam_cnt, iv)
                else:
                    if sv not in notes:
                        notes.append(sv)

            raw_cams.append(ip)
            key = (campus, cur_b, rm_clean)
            entry = rooms_map.setdefault(key, {
                "id": "%s-%s" % (cur_b, rm_clean),
                "campus": campus,
                "building": cur_b,
                "room": rm_clean,
                "name": "%s%s" % (cur_b, rm_clean),
                "ptzIp": "",
                "ptzIps": [],
                "domeIps": [],
                "examRooms": None,
                "notes": [],
            })
            if cam_type == "ptz":
                if ip not in entry["ptzIps"]:
                    entry["ptzIps"].append(ip)
                if not entry["ptzIp"]:
                    entry["ptzIp"] = ip
            else:
                if ip not in entry["domeIps"]:
                    entry["domeIps"].append(ip)
            if exam_cnt is not None:
                entry["examRooms"] = exam_cnt if entry["examRooms"] is None else max(entry["examRooms"], exam_cnt)
            for nt in notes:
                if nt not in entry["notes"]:
                    entry["notes"].append(nt)

    rooms_list = list(rooms_map.values())
    if save_json:
        try:
            os.makedirs(os.path.dirname(save_json), exist_ok=True)
            with open(save_json, "w", encoding="utf-8") as f:
                json.dump({
                    "source": os.path.basename(path),
                    "generatedAt": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "rawCameras": len(raw_cams),
                    "roomsCount": len(rooms_list),
                    "rooms": rooms_list,
                }, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
    return rooms_list


def read_bc_rooms(refresh=False):
    """读取考场教室：优先直接解析 BC区标准化考场1.xls（失败时再回退缓存 json）。"""
    if not refresh:
        obj = _load_json(BC_JSON)
        if isinstance(obj, dict) and obj.get("rooms") and os.path.isfile(BC_XLS):
            # 若缓存比 xls 更新且结构完整直接用；否则重解析 xls
            try:
                if os.path.getmtime(BC_JSON) >= os.path.getmtime(BC_XLS):
                    return obj["rooms"]
            except OSError:
                return obj["rooms"]
        elif isinstance(obj, dict) and obj.get("rooms"):
            return obj["rooms"]
    if os.path.isfile(BC_XLS):
        return parse_bc_xls(BC_XLS, save_json=BC_JSON)
    return []


def collect_schedule_room_stats(root):
    """汇总本地全部课表缓存 + 教务选课缓存中的出现教室。"""
    counts = collections.Counter()
    cache_dir = os.path.join(root, "data", "cache")
    if os.path.isdir(cache_dir):
        for fn in sorted(os.listdir(cache_dir)):
            if not (fn.startswith("schedule-") and fn.endswith(".json")):
                continue
            obj = _load_json(os.path.join(cache_dir, fn), {}) or {}
            for r in obj.get("rows") or []:
                for fld in ("jsmc", "jsbh"):
                    v = str(r.get(fld) or "").strip()
                    if v and v != "无":
                        counts[v] += 1
                        break

    ssr = _load_json(os.path.join(root, "data", "semester-schedule-rooms.json"), {}) or {}
    if isinstance(ssr, dict):
        for k, rows in ssr.items():
            if k:
                counts[str(k).strip()] += len(rows or [])

    adir = os.path.join(root, "data", "academic")
    if os.path.isdir(adir):
        for fn in sorted(os.listdir(adir)):
            if fn.startswith("ug_courses_") and fn.endswith(".json"):
                obj = _load_json(os.path.join(adir, fn), {}) or {}
                for c in (obj.get("courses") or {}).values():
                    for rm in c.get("rooms") or []:
                        if rm:
                            counts[str(rm).strip()] += 1
    return counts


def fetch_rooms_from_live_api():
    api = secret("ROSTER_API")
    if not api:
        return set()
    hdr = headers("ROSTER_")
    names = set()
    for b in ("文渊楼", "教学一楼", "教学二楼", "教学三楼", "教学四楼", "厚德楼", "崇德楼", "明德楼", "正德楼"):
        try:
            payload = {
                "page": 1, "pagesize": 1000,
                "params": {"jsbh": [{"relation": "and", "logic": "like", "value": "%%%s%%" % b}]},
            }
            req = urllib.request.Request(api, data=json.dumps(payload).encode("utf-8"), headers=hdr, method="POST")
            with urllib.request.urlopen(req, timeout=25) as r:
                d = json.loads(r.read().decode("utf-8"))
            for row in (d.get("data") or {}).get("Rows") or []:
                for fld in ("jsmc", "jsbh"):
                    v = str(row.get(fld) or "").strip()
                    if v:
                        names.add(v)
        except Exception as e:
            print("  [warn] live api %s failed: %s" % (b, e), file=sys.stderr)
    return names


def merge_rooms(upgrade_rooms, bc_rooms, include_unconfigured=True, exam_limit=0):
    """默认保留原有教室，正数上限显式启用考场扩容。"""
    exam_ready = bool(secret("EXAM_CAM_PWD", ""))
    by_canon = {}
    used_upgrade_ips = set()
    for r in upgrade_rooms:
        by_canon[r["canonicalKey"]] = r
        if r.get("frontIp"):
            used_upgrade_ips.add(r["frontIp"])
        if r.get("backIp"):
            used_upgrade_ips.add(r["backIp"])

    merged = list(upgrade_rooms)
    if exam_limit <= 0 or (not exam_ready and not include_unconfigured):
        return merged

    added_exam = 0
    for b in bc_rooms:
        ck = canon_room(b.get("name"))
        if not ck:
            continue
        ptz_ips = [ip for ip in (b.get("ptzIps") or []) if ip not in used_upgrade_ips]
        dome_ips = [ip for ip in (b.get("domeIps") or []) if ip not in used_upgrade_ips]
        ptz_ip = ptz_ips[0] if ptz_ips else ""

        if ck in by_canon:
            if exam_ready:
                up = by_canon[ck]
                up["domeIps"] = dome_ips
                up["source"] = "upgrade+bc_exam"
                if b.get("notes"):
                    up["notes"] = b["notes"]
            continue

        if added_exam >= exam_limit:
            continue
        added_exam += 1

        front_ip = dome_ips[0] if dome_ips else ptz_ip
        back_ip = ptz_ip if dome_ips else ""
        exam_cnt = b.get("examRooms")
        if exam_cnt and int(exam_cnt) >= 2 or len(dome_ips) >= 2:
            size_label, size_code = "大教室", "大"
        elif exam_cnt == 1 or len(dome_ips) == 1:
            size_label, size_code = "小教室", "小"
        else:
            size_label, size_code = "标准教室", "标"

        rec = {
            "id": b.get("id") or ("%s-%s" % (b.get("building"), b.get("room"))),
            "campus": b.get("campus") or ("千佛山校区" if "教学" in (b.get("building") or "") else "长清湖校区"),
            "building": b.get("building") or "",
            "room": b.get("room") or "",
            "name": b.get("name") or ck,
            "canonicalKey": ck,
            "size": size_label,
            "sizeCode": size_code,
            "frontIp": front_ip,
            "backIp": back_ip,
            "ptzIp": ptz_ip,
            "domeIps": dome_ips,
            "highlight": False,
            "source": "bc_exam",
            "authGroup": "exam_bc",
            "hasCamera": bool(front_ip or back_ip or dome_ips),
            "cameraReady": exam_ready,
            "cameraRoleUnverified": True,
        }
        if b.get("notes"):
            rec["notes"] = b["notes"]
        by_canon[ck] = rec
        merged.append(rec)
    return merged


def match_schedules(rooms, sched_counts):
    """用 canon_room / room_aliases 关联全校课表里的所有教室写法。"""
    alias_to_sched = collections.defaultdict(list)
    for raw_name, cnt in sched_counts.items():
        for ak in room_aliases(raw_name):
            alias_to_sched[ak].append((raw_name, cnt))

    matched_raws = set()
    for r in rooms:
        cands = collections.Counter()
        for probe in (r.get("name"), r.get("canonicalKey"), r.get("building", "") + r.get("room", "")):
            for ak in room_aliases(probe or ""):
                for raw_name, cnt in alias_to_sched.get(ak, []):
                    cands[raw_name] += cnt
                    matched_raws.add(raw_name)
        ordered = [k for k, _ in cands.most_common()]
        r["apiName"] = ordered[0] if ordered else ""
        r["apiNames"] = ordered
        r["matched"] = bool(ordered)

    unmonitored = []
    for raw_name, cnt in sched_counts.most_common():
        if raw_name in matched_raws:
            continue
        unmonitored.append({"name": raw_name, "canonicalKey": canon_room(raw_name), "freq": cnt})
    return rooms, unmonitored


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live-api", action="store_true", help="联网用 ROSTER_API 补充反查教室名")
    policy = ap.add_mutually_exclusive_group()
    policy.add_argument("--include-unconfigured", dest="include_unconfigured", action="store_true", help="保留待配置教室（默认）")
    policy.add_argument("--ready-only", dest="include_unconfigured", action="store_false", help="只纳入已配置凭据的考场")
    ap.set_defaults(include_unconfigured=True)
    ap.add_argument("--exam-limit", type=int, default=0,
                    help="最多新增 N 间考场台账（默认 0，不新增）")
    ap.add_argument("--refresh-bc", action="store_true", help="强制从 BC区标准化考场1.xls 重解析导出")
    ap.add_argument("--out", default=OUT)
    args = ap.parse_args()

    if args.exam_limit < 0:
        ap.error("--exam-limit 必须大于等于 0")
    print("1) 读取改造教室表 & 标准化考场监控表 ...")
    upgrade_rooms = read_upgrade_excel()
    bc_rooms = read_bc_rooms(refresh=args.refresh_bc) if args.exam_limit or args.refresh_bc else []
    print("   改造教室: %d 间，考场表记录: %d 间" % (len(upgrade_rooms), len(bc_rooms)))

    rooms = merge_rooms(upgrade_rooms, bc_rooms,
                        include_unconfigured=args.include_unconfigured,
                        exam_limit=max(0, args.exam_limit))
    sched_counts = collect_schedule_room_stats(ROOT)
    if args.live_api:
        for nm in fetch_rooms_from_live_api():
            sched_counts[nm] += 1

    rooms, unmonitored = match_schedules(rooms, sched_counts)
    matched_n = sum(1 for r in rooms if r.get("matched"))

    cam_ips = set()
    for r in rooms:
        for ip in [r.get("frontIp"), r.get("backIp"), r.get("ptzIp")] + list(r.get("domeIps") or []):
            if ip:
                cam_ips.add(ip)

    buildings = sorted({r["building"] for r in rooms if r.get("building")})
    campuses = sorted({r["campus"] for r in rooms if r.get("campus")})
    by_bldg = collections.Counter(r["building"] for r in rooms)

    exam_cnt = sum(1 for r in rooms if r.get("source") == "bc_exam")
    data = {
        "generatedAt": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": ("%s + BC区标准化考场1.xls" % os.path.basename(XLSX)) if exam_cnt else os.path.basename(XLSX),
        "total": len(rooms),
        "matched": matched_n,
        "cameraIpsTotal": len(cam_ips),
        "upgradeCount": sum(1 for r in rooms if "upgrade" in (r.get("source") or "")),
        "examOnlyCount": exam_cnt,
        "readyRooms": sum(1 for r in rooms if r.get("cameraReady")),
        "campuses": campuses,
        "buildings": buildings,
        "byBuilding": dict(by_bldg),
        "rooms": rooms,
        "unmonitoredRoomsCount": len(unmonitored),
        "unmonitoredRoomsTop50": unmonitored[:50],
    }
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print("已生成 %s:" % args.out)
    print("  监控覆盖教室 %d 间（改造 %d + 考场 %d），唯一摄像头 IP %d 个" % (
        data["total"], data["upgradeCount"], data["examOnlyCount"], data["cameraIpsTotal"]))
    print("  课表已匹配 %d / %d 间；分楼栋: %s" % (matched_n, data["total"], dict(by_bldg)))
    print("  全校课表尚无摄像头教室 %d 个（含操场/实验楼/文济楼等）" % len(unmonitored))


if __name__ == "__main__":
    main()
