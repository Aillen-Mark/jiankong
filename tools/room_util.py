# -*- coding: utf-8 -*-
"""全校教室命名归一化与别名解析（Python 3.6+ 标准库）。

统一以下各系统间的教室命名差异：
  - 《202508山师多媒体改造IP》：教学4楼4209 / 厚德楼102
  - 《BC区标准化考场1.xls》：文渊楼B区 B125 / 文渊楼C区 C104 / 教学四楼 考务办4233 / 1104-1
  - 电子班牌/教务/研究生课表：教学四楼4209 / 文渊楼B座外语327 / 文渊楼B座数学201 /
    文渊楼B区543 / 长清B137 / 长清湖B125 / 文渊楼C座566A / 教学四楼4233
"""
import re

_CN_FLOOR = {
    "一": "1", "二": "2", "三": "3", "四": "4", "五": "5",
    "六": "6", "七": "7", "八": "8", "九": "9", "十": "10",
}

_CAMPUS_PREFIX_RE = re.compile(r"^(长清湖校区|长清校区|千佛山校区|长清湖|长清)")


def _norm_cn_floor(s):
    for cn, d in _CN_FLOOR.items():
        s = s.replace("教学" + cn + "楼", "教学" + d + "楼")
    return s


def norm_room_legacy(name):
    """兼容既有 count_worker/face_worker 的基准键（保留「教学四楼」统一口径）。"""
    s = (name or "").replace("·后", "").replace("·前", "")
    s = s.replace("教学4楼", "教学四楼").replace(" ", "").strip()
    return s


def canon_room(name):
    """把同一间物理教室的多种写法归一化为唯一键（仅用于匹配/合并，不替代展示名）。

    示例：
      '教学4楼4209' / '教学四楼4209'         -> '教学四楼4209'
      '教学四楼考务办4233' / '教学四楼4233'  -> '教学四楼4233'
      '文渊楼B区B125' / '文渊楼B座外语327' /
      '文渊楼B座数学201' / '长清B125'        -> '文渊楼B125' / '文渊楼B327' / '文渊楼B201'
      '文渊楼C区C566' / '文渊楼C座566'       -> '文渊楼C566'
    """
    s = (name or "").strip().replace("·后", "").replace("·前", "")
    s = re.sub(r"(?<=\d)-\d+$", "", s.strip())  # BC 表的 1104-1 按主教室 1104 归并
    s = re.sub(r"[\s\-_]+", "", s)
    if not s:
        return ""
    s = s.replace("教学4楼", "教学四楼")
    s = s.replace("考务办", "")

    # 长清湖文渊楼：文渊楼B区B125 / 文渊楼B座外语327 / 文渊楼B座数学201 / 文渊楼B区543 / 长清B137
    m = re.match(
        r"^(?:长清湖?|长清)?文渊楼([ABCDE])(?:区|座)?(?:外语|数学|中文|物理|化学|历史|地理|生科|政法)?([ABCDE]?\d+[A-Za-z]?)$",
        s,
    )
    if m:
        sec, code = m.group(1), m.group(2)
        if not code[0].isalpha():
            code = sec + code
        return "文渊楼" + code.upper()

    m2 = re.match(r"^(?:长清湖|长清)([ABCDE]\d+[A-Za-z]?)$", s)
    if m2:
        return "文渊楼" + m2.group(1).upper()

    m3 = re.match(r"^文渊楼([ABCDE]\d+[A-Za-z]?)$", s)
    if m3:
        return "文渊楼" + m3.group(1).upper()

    return s


def room_aliases(name):
    """返回一组等价匹配键（含精确规范键，以及去掉末尾单字母如 566A->566 的宽松键）。"""
    c = canon_room(name)
    if not c:
        return []
    out = [c]
    alt = norm_room_legacy(name)
    if alt and alt not in out:
        out.append(alt)
    # 教务处偶见把 C566 写成 文渊楼C座566A / C505A / C508A / C569A
    m = re.match(r"^(.+\d{3,4})([A-Za-z])$", c)
    if m:
        stripped = m.group(1)
        if stripped not in out:
            out.append(stripped)
    return out


class RoomResolver(object):
    """基于 classrooms.json 构建双向别名索引，支持 O(1) 解析任何课表/考场/监控名。"""

    def __init__(self, rooms):
        self.rooms = list(rooms or [])
        self.exact = {}
        self.canon = {}
        for r in self.rooms:
            nm = (r.get("name") or "").strip()
            if not nm:
                continue
            self.exact[nm] = r
            for k in [nm, r.get("apiName") or "", r.get("canonicalKey") or ""] + list(r.get("apiNames") or []) + list(r.get("aliases") or []):
                k = (k or "").strip()
                if not k:
                    continue
                self.exact.setdefault(k, r)
                for ak in room_aliases(k):
                    self.canon.setdefault(ak, r)

    def resolve(self, raw_name):
        s = (raw_name or "").strip()
        if not s:
            return None
        hit = self.exact.get(s)
        if hit:
            return hit
        for ak in room_aliases(s):
            hit = self.canon.get(ak)
            if hit:
                return hit
        return None
