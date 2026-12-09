#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
汇总「这学期会在 33 间可用改造教室上课的老师」名单，输出 Excel。
数据：电子班牌课表接口（2026-2027-1 学期，按教室号精确过滤）。
"""
import json
import os
import sys
from collections import defaultdict

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'tools'))
try:
    from room_util import RoomResolver, canon_room  # noqa: E402
except Exception:  # room_util.py 缺失时退化为最小实现，保证脚本仍能出表
    sys.stderr.write("[warn] room_util 不可用，教室名退化为旧口径\n")

    def canon_room(name):
        s = (name or "").strip().replace("·后", "").replace("·前", "")
        s = s.replace("教学4楼", "教学四楼")
        return "".join(s.split())

    class RoomResolver(object):
        """最小替代：只按 name / apiName 精确匹配，再按 canon_room 归一等值匹配。"""

        def __init__(self, rooms):
            self.rooms = list(rooms or [])

        def resolve(self, raw_name):
            s = (raw_name or "").strip()
            if not s:
                return None
            for r in self.rooms:
                if s in (r.get("name"), r.get("apiName")):
                    return r
            c = canon_room(s)
            for r in self.rooms:
                if canon_room(r.get("name")) == c:
                    return r
            return None

OUT = os.path.join(ROOT, '本学期改造教室任课教师名单.xlsx')

FAULTY = {'厚德楼102': '摄像头离线（RTSP 超时）',
          '厚德楼106': '摄像头画面全灰（镜头被挡/传感器故障）',
          '明德楼312': '镜头对着窗户，拍不到讲台'}

# 36 间改造教室（以 classrooms.json 为准，按规范化别名全量归并课表键）
cj = json.load(open(os.path.join(ROOT, 'data', 'classrooms.json'), encoding='utf-8'))
resolver = RoomResolver(cj['rooms'])
ALL = [r['name'] for r in cj['rooms']]
USABLE = [r for r in ALL if r not in FAULTY]

WEEK_CN = {'1': '一', '2': '二', '3': '三', '4': '四', '5': '五', '6': '六', '7': '日'}

raw_rows_by_room = json.load(open(os.path.join(ROOT, 'data', 'semester-schedule-rooms.json'), encoding='utf-8'))
rows_by_room = defaultdict(list)
for k, v in raw_rows_by_room.items():
    r_obj = resolver.resolve(k)
    dst = r_obj['name'] if r_obj else k
    rows_by_room[dst].extend(v)
rows_by_room = dict(rows_by_room)


def course_list(rows, limit=5):
    seen, out = set(), []
    for r in rows:
        c = (r.get('kcmc') or '').strip()
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return '、'.join(out[:limit]) + ('等' if len(out) > limit else '')


def weeks_of(rows):
    out = []
    for r in rows:
        z = (r.get('kkzc') or '').split(':')[0].strip()
        if z and z not in out:
            out.append(z)
    return '；'.join(out[:4]) + ('等' if len(out) > 4 else '')


# ---------- 教师 -> 教室
t_rooms = defaultdict(lambda: defaultdict(list))
t_info = {}
for room, rows in rows_by_room.items():
    for r in rows:
        jgh = (r.get('jgh') or '').strip()
        if not jgh:
            continue
        t_rooms[jgh][room].append(r)
        t_info[jgh] = {'name': (r.get('xm') or '').strip(), 'college': (r.get('yxmc') or '').strip()}

teachers = []
for jgh, rooms in t_rooms.items():
    all_rows = [r for v in rooms.values() for r in v]
    n_courses = len({r.get('kcmc') for r in all_rows if r.get('kcmc')})
    teachers.append({
        'jgh': jgh, 'name': t_info[jgh]['name'], 'college': t_info[jgh]['college'],
        'n_rooms': len(rooms), 'rooms': '、'.join(sorted(rooms)),
        'n_courses': n_courses, 'n_sessions': len(all_rows), 'courses': course_list(all_rows, 6),
    })
teachers.sort(key=lambda t: (-t['n_rooms'], -t['n_sessions'], t['jgh']))

# ---------- 教室 -> 教师
room_teachers = {}
for room in sorted(rows_by_room):
    per = defaultdict(list)
    for r in rows_by_room[room]:
        jgh = (r.get('jgh') or '').strip()
        if jgh:
            per[jgh].append(r)
    room_teachers[room] = sorted(per.items(), key=lambda kv: -len(kv[1]))

no_record = [r for r in USABLE if r not in rows_by_room]

# ---------- 样式
thin = Side(style='thin', color='DDE4EA')
border = Border(left=thin, right=thin, top=thin, bottom=thin)
head_fill = PatternFill('solid', fgColor='1B7FC4')
head_font = Font(color='FFFFFF', bold=True, size=11)
wrap = Alignment(vertical='center', wrap_text=True)
center = Alignment(horizontal='center', vertical='center', wrap_text=True)


def write_sheet(ws, headers, data, widths, wrap_cols=()):
    ws.append(headers)
    for c in range(1, len(headers) + 1):
        cell = ws.cell(1, c)
        cell.fill, cell.font, cell.border, cell.alignment = head_fill, head_font, border, center
    for row in data:
        ws.append(row)
    for i, wdt in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = wdt
    for row in ws.iter_rows(min_row=2, max_row=ws.max_row, max_col=len(headers)):
        for cell in row:
            cell.border = border
            if cell.column in wrap_cols:
                cell.alignment = wrap
            elif isinstance(cell.value, (int, float)) or cell.column <= 2:
                cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
            else:
                cell.alignment = Alignment(vertical='center', wrap_text=True)
    ws.freeze_panes = 'A2'


wb = Workbook()

ws = wb.active
ws.title = '教师名单'
data = [[t['jgh'], t['name'], t['college'], t['n_rooms'], t['rooms'], t['n_courses'], t['n_sessions'], t['courses']]
        for t in teachers]
write_sheet(ws, ['教工号', '姓名', '学院/单位', '上课教室数', '教室列表', '课程数', '本学期节次记录数', '主要课程'],
            data, [11, 11, 28, 11, 36, 9, 16, 44], wrap_cols=(3, 5, 8))

ws2 = wb.create_sheet('按教室汇总')
data2 = []
for room, pairs in room_teachers.items():
    for jgh, rs in pairs:
        data2.append([room, jgh, t_info[jgh]['name'], t_info[jgh]['college'],
                      len({r.get('kcmc') for r in rs if r.get('kcmc')}), len(rs),
                      course_list(rs, 4), weeks_of(rs)])
data2.sort(key=lambda x: (x[0], -x[5]))
write_sheet(ws2, ['教室', '教工号', '姓名', '学院/单位', '课程数', '节次记录数', '课程', '周次'],
            data2, [15, 11, 11, 28, 9, 12, 40, 26], wrap_cols=(4, 7, 8))

ws3 = wb.create_sheet('课表明细')
data3 = []
for room in sorted(rows_by_room):
    for r in sorted(rows_by_room[room], key=lambda x: (x.get('kssj') or '')):
        wd = WEEK_CN.get(str(r.get('xqj') or ''), str(r.get('xqj') or ''))
        data3.append([room, r.get('kcmc'), r.get('kch'), r.get('xm'), r.get('jgh'), r.get('yxmc'),
                      r.get('bjmc'), r.get('kssj'), r.get('jssj'), f"第{r.get('jc')}节",
                      f"周{wd}", (r.get('kkzc') or '').split(':')[0], r.get('dsz')])
write_sheet(ws3, ['教室', '课程', '课程号', '教师', '教工号', '学院', '班级', '开始时间', '结束时间', '节次', '星期', '周次', '单双周'],
            data3, [15, 32, 12, 10, 11, 26, 22, 18, 18, 8, 7, 13, 8], wrap_cols=(2, 6, 7))

ws4 = wb.create_sheet('覆盖说明')
note_rows = [
    ['项目', '说明'],
    ['统计范围', '2026-2027-1 学期全量课表（电子班牌接口，按教室号精确过滤，共 %d 条记录）' % sum(len(v) for v in rows_by_room.values())],
    ['教室口径', '36 间改造教室，剔除 3 间摄像头故障 = 33 间：' + '；'.join(f'{k}（{v}）' for k, v in FAULTY.items())],
    ['有课表记录：13 间', '崇德楼107/114/116/207/220/320/322、教学四楼4205/4209/4211/4230/4304、正德楼204 —— 名单见前三个工作表'],
    ['无课表记录：20 间', '、'.join(no_record)],
    ['无记录的原因', '这 20 间教室在教务系统本学期没有任何排课（已用楼名模糊检索核实：厚德楼仅有 203/204/319 有课、明德楼仅 113/308/323、正德楼仅 204/208/212，均不在改造清单内）。这些教室可能主要用于研究生/继续教育等未接入本接口的课表。'],
    ['数据建议', '若需要这 20 间的教师名单，需要找教务/研究生院补一份数据源，或由监控识别数据反向积累。'],
    ['识别提醒', '后摄像头在教室后方朝向讲台：教师板书时是背影，只有转身面向学生才露出正脸。识别须按「连续抓拍取正脸」设计，并使用 1080p 主码流。'],
    ['A 梯队机位', '厚德楼307/309、崇德楼220/320/322/324、教学4楼4205/4230、明德楼215、正德楼104/105/204/206 —— 详见 docs/后摄像头机位评估.html'],
]
for r in note_rows:
    ws4.append(r)
ws4.column_dimensions['A'].width = 22
ws4.column_dimensions['B'].width = 110
for row in ws4.iter_rows(min_row=1, max_col=2):
    for cell in row:
        cell.alignment = Alignment(vertical='top', wrap_text=True)
ws4['A1'].fill, ws4['B1'].fill = head_fill, head_fill
ws4['A1'].font = ws4['B1'].font = head_font

wb.save(OUT)
print('已生成', OUT)
print('教师 %d 人，教室 %d 间有课，%d 间无记录' % (len(teachers), len(rows_by_room), len(no_record)))
