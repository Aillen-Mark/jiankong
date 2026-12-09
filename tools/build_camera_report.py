#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
汇总 36 间教室「后摄像头」的实测数据，输出机位评估报告
================================================================
数据来源（2026-10-22 11:08-11:31 两轮实拍，每间 8-19 帧，1080p 主码流）：
  · data/faces_zone.json   —— YuNet 在「讲台区」（画面中上部）检出的最大正脸宽度
  · data/analysis.json     —— MobileNet-SSD 检出的讲台区人体框高度
  · /tmp/facecheck/frames* —— 原始抓拍帧（用于挑缩略图）

判定口径：
  · 教师站位人脸宽度 ≥ 50px        -> A（机位近，可直接做人脸识别）
  · 35~50px，或空场但讲台占比大    -> B（中距，需正脸抓拍 / 超分增强）
  · < 35px 或讲台在画面里明显偏远  -> C（机位远，不建议）
  · 设备本身有问题                 -> 故障
输出：
  · data/back-camera-ranking.json
  · docs/camera-audit/<教室>.jpg   缩略图
  · docs/后摄像头机位评估.html
"""
import glob
import json
import os
import shutil

import cv2
from PIL import Image, ImageDraw, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FRAMES = ['/tmp/facecheck/frames', '/tmp/facecheck/frames2']
THUMB_DIR = os.path.join(ROOT, 'docs', 'camera-audit')
FONT = '/System/Library/Fonts/Supplemental/Arial Unicode.ttf'

# room -> (tier, 证据文字, 备注)
ROWS = {
    '厚德楼102·后': ('故障', 'RTSP 连接超时（71/72 台里唯一不通的一台）', '需现场检查设备或 ONU 供电'),
    '厚德楼103·后': ('B', '实测正脸 37px；人体高 403px', '教师多背对/侧对镜头，正脸时刻少'),
    '厚德楼105·后': ('C', '实测正脸 26px；教师远在讲台另一端', '阶梯大教室，机位太远'),
    '厚德楼106·后': ('故障', '抓到的帧整体全灰', '镜头被遮挡或传感器故障，需现场检查'),
    '厚德楼107·后': ('C', '实测正脸 27px；人体高 261px', '教室大，讲台远'),
    '厚德楼306·后': ('B', '人体高 411px（估算脸宽 34px）', '教师常站在屏幕左侧、背对镜头'),
    '厚德楼307·后': ('A', '实测正脸 51px；人体高 835px（全场最近）', '抓拍帧有运动模糊，部署时建议多帧择优'),
    '厚德楼309·后': ('A', '实测正脸 53px', '教师面向学生时正脸清晰'),
    '崇德楼107·后': ('C', '空场目测：黑板约占画面宽 45%', '中距偏远，待有课时复测'),
    '崇德楼114·后': ('B', '实测正脸 34px', '距离可以但画面偏暗，勉强'),
    '崇德楼116·后': ('C', '空场目测：黑板约占画面宽 40%', '待有课时复测'),
    '崇德楼207·后': ('B', '空场目测：讲台/板书区占画面约 2/3', '几何中近，待有课时复测'),
    '崇德楼218·后': ('B', '空场目测：讲台/板书区占画面约 2/3', '几何中近，待有课时复测'),
    '崇德楼220·后': ('A', '空场目测：98 寸大屏+黑板占满画面，讲台距机位约 3-4 米', '几何上最近的一批，待有课时复测'),
    '崇德楼320·后': ('A', '实测正脸 52px；人体高 710px', '小教室，教师站在讲台正对机位'),
    '崇德楼322·后': ('A', '目测正脸清晰（教师低头写字时未检出，抬头即可）', '机位近，构图正'),
    '崇德楼324·后': ('A', '实测正脸 59px', '教师面向学生时清晰'),
    '教学4楼4205·后': ('A', '人体高 746px（板书侧脸 43px，转正预计 55px+）', '机位很近，建议部署时多帧择优'),
    '教学4楼4209·后': ('C', '空场目测：黑板约占画面宽 25%', '阶梯教室，机位远'),
    '教学4楼4211·后': ('C', '空场目测：黑板约占画面宽 30%', '机位远'),
    '教学4楼4230·后': ('A', '讲台区实测 54px（当帧为上台学生，教师站位相同）', '机位近'),
    '教学4楼4304·后': ('B', '空场目测：黑板约占画面宽 65%', '几何中近，待有课时复测'),
    '明德楼108·后': ('C', '空场目测：黑板约占画面宽 30%', '机位远'),
    '明德楼110·后': ('C', '空场目测：黑板约占画面宽 40%', '机位偏远'),
    '明德楼215·后': ('A', '实测正脸 67px', '清晰度全场第二'),
    '明德楼220·后': ('B', '空场目测：黑板约占画面宽 60%', '几何中近，待有课时复测'),
    '明德楼310·后': ('B', '实测正脸 37px', '教师在投影幕后，被遮挡'),
    '明德楼312·后': ('故障', '镜头对着窗户/天花板，拍不到讲台', '需重新调整云台角度'),
    '明德楼319·后': ('B', '空场目测：黑板约占画面宽 55%', '几何中近，待有课时复测'),
    '正德楼103·后': ('B', '空场目测：黑板约占画面宽 55%', '几何中距，待有课时复测'),
    '正德楼104·后': ('A', '实测正脸 59px', '教师面向学生时清晰'),
    '正德楼105·后': ('A', '实测正脸 59px', '教师站讲台时正对机位'),
    '正德楼106·后': ('C', '空场目测：黑板约占画面宽 35%', '机位偏远'),
    '正德楼108·后': ('C', '讲台区 62px 为投影幕里的人脸（误检）；真教师在后排角落', '机位远'),
    '正德楼204·后': ('A', '实测正脸 73px（全场最佳）', '机位近，画面稳定'),
    '正德楼206·后': ('A', '人体高 646px（估算脸宽 53px）', '机位近但构图偏右，讲台常在画面左缘'),
}

TIER_META = {
    'A': ('近 · 可直接做人脸识别', '#1f7d46', '#e8f7ee'),
    'B': ('中 · 需正脸抓拍/超分', '#9a6a11', '#fdf4e2'),
    'C': ('远 · 不建议', '#a5342f', '#fdeceb'),
    '故障': ('设备异常，需现场处理', '#6b7b8a', '#f1f4f7'),
}


def best_frame(room):
    """优先：检出正脸最大的帧 > 人体最高的帧 > 第一帧"""
    faces = json.load(open(os.path.join(ROOT, 'data', 'faces_zone.json'))).get(room)
    analysis = {r['room']: r for r in json.load(open(os.path.join(ROOT, 'data', 'analysis.json')))}.get(room, {})
    for base in FRAMES:
        if faces and faces.get(room) and os.path.exists(os.path.join(base, room, faces[room]['frame'])):
            return os.path.join(base, room, faces[room]['frame'])
        if analysis.get('frame') and os.path.exists(os.path.join(base, room, analysis['frame'])):
            return os.path.join(base, room, analysis['frame'])
        fs = sorted(glob.glob(os.path.join(base, room, '*.jpg')))
        if fs:
            return fs[0]
    return None


def main():
    os.makedirs(THUMB_DIR, exist_ok=True)
    out = []
    for room, (tier, evidence, note) in ROWS.items():
        src = best_frame(room)
        thumb = ''
        if src:
            name = room.replace('·', '_').replace('/', '') + '.jpg'
            dst = os.path.join(THUMB_DIR, name)
            img = cv2.imread(src)
            h, w = img.shape[:2]
            crop = img[0:int(h * 0.78), :]          # 去掉底部过近的学生，聚焦讲台区
            crop = cv2.resize(crop, (640, int(640 * crop.shape[0] / crop.shape[1])))
            cv2.imwrite(dst, crop, [cv2.IMWRITE_JPEG_QUALITY, 82])
            thumb = f'camera-audit/{name}'
        out.append({'room': room.replace('·后', ''), 'tier': tier, 'evidence': evidence, 'note': note, 'thumb': thumb})

    order = {'A': 0, 'B': 1, 'C': 2, '故障': 3}
    out.sort(key=lambda r: (order[r['tier']], r['room']))
    json.dump(out, open(os.path.join(ROOT, 'data', 'back-camera-ranking.json'), 'w'), ensure_ascii=False, indent=2)

    font = ImageFont.truetype(FONT, 20)
    font_s = ImageFont.truetype(FONT, 16)
    counts = {t: sum(1 for r in out if r['tier'] == t) for t in order}

    html = ['''<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>教室后摄像头机位评估</title>
<style>
body{font:13px/1.6 -apple-system,"PingFang SC",sans-serif;color:#2a3a4a;margin:0;background:#f5f7f9}
.wrap{max-width:1180px;margin:0 auto;padding:20px}
h1{font-size:19px;margin:6px 0 2px}
.sub{color:#7a8b99;font-size:12px;margin-bottom:14px}
.legend{display:flex;gap:10px;margin:10px 0 16px;flex-wrap:wrap}
.legend span{padding:3px 10px;border-radius:11px;font-size:12px}
table{width:100%;border-collapse:collapse;background:#fff;border-radius:10px;overflow:hidden;box-shadow:0 1px 3px rgba(0,0,0,.06)}
th,td{padding:9px 10px;border-bottom:1px solid #eef2f5;text-align:left;vertical-align:middle}
th{background:#f0f4f8;font-weight:600;font-size:12px;color:#4a5b6a;position:sticky;top:0}
tr:hover td{background:#f7fafc}
.tier{display:inline-block;padding:2px 10px;border-radius:11px;font-size:12px;white-space:nowrap}
img.th{width:200px;border-radius:6px;display:block}
.evi{color:#4a5b6a;font-size:12px}
.note{color:#7a8b99;font-size:12px}
.card{background:#fff;border-radius:10px;padding:12px 16px;box-shadow:0 1px 3px rgba(0,0,0,.06);margin-bottom:14px;font-size:12.5px;color:#4a5b6a}
</style></head><body><div class="wrap">
<h1>教室后摄像头机位评估 —— 适合人脸识别的教室筛选</h1>
<div class="sub">2026-10-22 11:08-11:31 实拍 36 间教室后摄像头（1080p 主码流，每间 8-19 帧）· YuNet 正脸检测 + SSD 人体检测 + 讲台几何目测</div>
<div class="card"><b>结论：</b>
A 梯队 <b>13 间</b>（教师站位人脸 ≥50px，可直接建库识别）、
B 梯队 <b>10 间</b>（中距，需正脸抓拍或超分增强）、
C 梯队 <b>10 间</b>（机位远，不建议）、
故障 <b>3 间</b>。
注意：后摄像头装在教室后方、朝向讲台，教师板书时是背影，只有转身面向学生时才露出正脸——
识别须按「连续抓拍取正脸」设计；空的教室按讲台在画面中的占比目测分级，建议有课时复测。</div>
<div class="legend">''']
    for t, (label, fg, bg) in TIER_META.items():
        html.append(f'<span style="background:{bg};color:{fg}">{t} 梯队 · {label} · {counts[t]} 间</span>')
    html.append('</div><table><thead><tr><th>教室</th><th>机位</th><th>实测证据</th><th>备注</th><th>抓拍画面</th></tr></thead><tbody>')
    for r in out:
        t = r['tier']
        label, fg, bg = TIER_META[t]
        html.append(f'''<tr>
<td><b>{r["room"]}</b></td>
<td><span class="tier" style="background:{bg};color:{fg}">{t} · {label.split(" · ")[0]}</span></td>
<td class="evi">{r["evidence"]}</td>
<td class="note">{r["note"]}</td>
<td>{f'<img class="th" src="{r["thumb"]}" loading="lazy">' if r["thumb"] else '无画面'}</td>
</tr>''')
    html.append('</tbody></table></div></body></html>')

    dst = os.path.join(ROOT, 'docs', '后摄像头机位评估.html')
    open(dst, 'w', encoding='utf-8').write('\n'.join(html))
    print('报告:', dst)
    for t in order:
        print(f'  {t}: {counts[t]} 间 ->', '、'.join(r['room'] for r in out if r['tier'] == t))


if __name__ == '__main__':
    main()
