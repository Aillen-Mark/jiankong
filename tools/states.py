#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""听课状态定义与判定 —— 纯标准库，可在任何机器上跑。

这份文件是「课堂出勤 → 听课状态」延伸方向的**地基**。
它先把「听课状态」这件事在教育学/心理学上定义清楚，再谈怎么从图像里认出来。
顺序不能反：没有定义就写识别代码，等于在拟合噪声。

================================================================================
一、为什么要先定义状态
================================================================================
一个很容易犯的错：把「抬头」直接等同于「专注」，把「低头」直接等同于「分心」。
这在教育学上是站不住的，理由有三条：

1. **低头记笔记是有效学习行为，不是分心。**
   ICAP 框架（季清华）把学生的课堂参与分成四类：
     被动（Passive）—— 抬头听课、低头看书，只接收信息
     主动（Active）—— 低头写字、举手答问
     建构（Constructive）—— 与课堂内容有关的讨论、反思
     互动（Interactive）—— 小组协作、同伴互助
   「低头写字」在 ICAP 里属于**主动**参与，比「抬头听课」的被动参与更高级。
   把低头一律判成分心，会把最用功的学生标成最不认真的。

2. **抬头不等于专注，可能只是「伪专注」。**
   抬头只说明头部朝向讲台，不说明认知加工的深度。
   教育心理学上把这叫 pseudo focus（伪专注）：姿势指向了听讲，
   实际可能只是机械地坐着。Diasso 等（2025）指出抬头率与教学效果之间
   存在争议，正因如此，光看抬头率不够，必须和别的指标合看。

3. **同一��可视行为可能对应完全不同的心理状态。**
   「低头」既可能是记笔记（持续、有书写动作），也可能是玩手机
   （低头 + 屏幕反光 + 手部动作），还可能是深度思考（低头 + 静止）。
   要区分它们，靠的不是单帧的姿态，而是**时间序列上的形态**。

所以本模块的定义原则是：
   · 先定义「状态」（心理/行为层面），再定义「可观测指标」
   · 每个状态都必须写清楚：它长什么样、凭什么能认出来、会不会认错
   · 认不出来的状态，允许输出「不确定」，不允许硬猜

================================================================================
二、状态体系
================================================================================
采用两层结构：

  第一层：行为投入等级（ICAP 框架，教育学理论基础）
      engaged   —— 有明确学习行为（记笔记、回答、讨论）
      passive   —— 在场但不主动（抬头听课、低头看书）
      off       —— 脱离任务（趴桌、玩手机、走神）

  第二层：具体可观测状态（Volpe 等 2025 的 B1~B6 六分类 + 趴桌细分）
      S1  listening    专注听讲     —— B1
      S2  writing      记笔记/书写  —— B2
      S3  reading      阅读材料     —— 被动行为
      S4  interacting  主动互动     —— B3（举手、讨论）
      S5  distracted   分心         —— B4（走神、与同学交流、无关动作）
      S6  phone        玩手机       —— B6
      S7  sprawled     趴桌         —— 脱离行为
      S8  absent       不在画面     —— 离席

八个状态里，只有 S1~S7 是「在场学生」的状态，S8 表示该时段该位置无人。

================================================================================
三、时间序列：为什么单帧不够
================================================================================
这是本模块最关键的设计。文献给出的可操作判据（Nature 2026 的课堂质量评估
框架，以及国内课堂行为观察量表）都指向同一个结论：**单帧姿态不能定性，
要看时间序列的形态**。

具体规则（阈值来自文献中的实测量级，可按本地校准）：

  · 记笔记（S2）——「低头率短时尖峰」
      低头率从低位冲到 0.5 以上，**持续不超过 15 秒**就回落。
      尖峰形态 = 写完一段抬头核对板书，然后继续写。
      若整节课低头率长期维持在 0.6 以上，那不是记笔记，那是趴着。

  · 走神（S5）——「低头率持续高位」
      低头率平滑后长期 > 0.40，且没有明显的短时尖峰特征。

  · 趴桌（S7）——「头部几乎不可见」
      头框高度骤降到正常值的 40% 以下，或者该位置的人脸长期检不出。
      这是最容易被误判成「低头记笔记」的状态，必须靠头框尺寸区分。

  · 玩手机（S6）——「低头 + 局部高亮 + 手部活动」
      低头 + 该区域存在稳定的高亮矩形（屏幕反光）+ 亮度随时间波动。

  · 专注听讲（S1）——「抬头率高位 + 无其它特征」
      抬头率平滑后 > 0.60，且没有趴桌、没有持续低头的聚集。

把 S1（抬头率高）当作「这节课大家都专注」是危险的：
文献明确指出抬头率高也可能是被动接收、伪专注。
所以本模块同时输出「投入率」和「参与深度」，并在界面上明确区分。

================================================================================
四、诚实性约定（写代码就要守）
================================================================================
1. 本系统只能观察**行为**，不能判断**认知**。所有输出都是行为层面的描述。
2. 单帧识别出的状态一律标 low confidence，需要时间序列聚合才可信。
3. 关键状态（S1/S2）靠单帧形态确实分不开 —— 代码里必须让它们共存为候选，
   由时序特征区分，而不是在单帧上硬选一个。
4. 每个状态都要有「不可判定」的出口。宁可少判，不要瞎判。
5. 识别结果永远只是**参考证据**，不作为成绩、评优、纪律处理的依据。
   这不是免责声明，是这类系统能不能在学校里活下去的前提。

================================================================================
五、模块接口
================================================================================
    states.py 的核心是一张「状态定义表」和一套「时序判定规则」：

    STATE_SPECS    每个状态的可观测特征定义（供前端展示 + 供标注对齐）
    classify_frame 单帧 -> 候选状态 + 置信度（弱证据）
    summarize_series 时序 -> 课堂级状态统计（强证据）
    engagement_score 投入率 / 参与深度 指标

用法：
    import states
    r = states.classify_frame(boxes, image_size)
    s = states.summarize_series([r1, r2, r3, ...], expected=45)
"""
import json

# ==============================================================================
# 一、状态定义表
# ==============================================================================

#: 第一层：行为投入等级（ICAP 框架）
LEVEL_ENGAGED = "engaged"    # 有主动学习行为
LEVEL_PASSIVE = "passive"    # 在场但被动接收
LEVEL_OFF = "off"            # 脱离任务
LEVEL_ABSENT = "absent"      # 不在画面

#: 第二层：具体状态
S_LISTENING = "listening"      # S1 专注听讲
S_WRITING = "writing"          # S2 记笔记 / 书写
S_READING = "reading"          # S3 阅读材料
S_INTERACTING = "interacting"  # S4 主动互动
S_DISTRACTED = "distracted"    # S5 分心
S_PHONE = "phone"              # S6 玩手机
S_SPRAWLED = "sprawled"        # S7 趴桌
S_ABSENT = "absent"            # S8 不在画面

#: 状态定义表：这是「先定义」的载体，界面上的说明文案也直接取这里
STATE_SPECS = {
    S_LISTENING: {
        "code": "S1",
        "label": "专注听讲",
        "level": LEVEL_PASSIVE,
        "levelLabel": "被动投入",
        "observable": "头部抬起、视线朝向讲台或教师方向，坐姿端正",
        "howToTell": "抬头姿态且该位置未见书写/屏幕高亮特征",
        "pitfall": "抬头只代表朝向讲台，可能只是「伪专注」——被动接收不等于深度加工",
        "weight": 1.0,
        "color": "#2e9e6b",
    },
    S_WRITING: {
        "code": "S2",
        "label": "记笔记",
        "level": LEVEL_ENGAGED,
        "levelLabel": "主动投入",
        "observable": "头部低垂朝向桌面，手部有书写动作",
        "howToTell": "低头率的短时尖峰：冲到高位后 15 秒内回落",
        "pitfall": "与「趴桌」仅凭单帧难以区分，必须靠时序形态和头框尺寸",
        "weight": 1.0,
        "color": "#3a7bd5",
    },
    S_READING: {
        "code": "S3",
        "label": "阅读材料",
        "level": LEVEL_PASSIVE,
        "levelLabel": "被动投入",
        "observable": "头部低垂但不趴桌，偶有翻页动作",
        "howToTell": "持续中度低头，头框高度正常，无屏幕高亮",
        "pitfall": "与记笔记动���相近，教材/讲义场景较难细分",
        "weight": 0.8,
        "color": "#5b8fd6",
    },
    S_INTERACTING: {
        "code": "S4",
        "label": "主动互动",
        "level": LEVEL_ENGAGED,
        "levelLabel": "主动投入",
        "observable": "举手、起身、转向同伴、身体明显偏离正坐姿态",
        "howToTell": "头框横向偏移明显大于同排其他人，或连续帧位置迁移",
        "pitfall": "短暂转头看同学也可能是认真听讲，需结合持续时长",
        "weight": 1.0,
        "color": "#7b5cd5",
    },
    S_DISTRACTED: {
        "code": "S5",
        "label": "分心走神",
        "level": LEVEL_OFF,
        "levelLabel": "脱离任务",
        "observable": "视线游移、无关动作、与同学低声交谈、玩转笔等",
        "howToTell": "抬头率显著低于班级均值，或检出无关动作",
        "pitfall": "与「思考型低头」难分，判定为分心需谨慎，不宜直接追责",
        "weight": 0.0,
        "color": "#d9843a",
    },
    S_PHONE: {
        "code": "S6",
        "label": "玩手机",
        "level": LEVEL_OFF,
        "levelLabel": "脱离任务",
        "observable": "头部低垂朝向手中设备，屏幕在面部下方形成局部高亮",
        "howToTell": "低头 + 设备区域稳定高亮矩形 + 亮度随时间波动",
        "pitfall": "看纸质资料时若光线反射也可能产生高亮，需结合波动特征",
        "weight": 0.0,
        "color": "#c0392b",
    },
    S_SPRAWLED: {
        "code": "S7",
        "label": "趴桌",
        "level": LEVEL_OFF,
        "levelLabel": "脱离任务",
        "observable": "头部贴近桌面或埋在臂弯，几乎看不到面部",
        "howToTell": "头框高度骤降至常态 40% 以下，且人脸长期检不出",
        "pitfall": "极易与「低头记笔记」混淆 —— 这是本系统最主要的误判风险",
        "weight": 0.0,
        "color": "#8e44ad",
    },
    S_ABSENT: {
        "code": "S8",
        "label": "不在画面",
        "level": LEVEL_ABSENT,
        "levelLabel": "离席",
        "observable": "座位区域无人",
        "howToTell": "该位置连续多帧无人头框",
        "pitfall": "可能是被遮挡而非离席，需结合同排其他人的可见性判断",
        "weight": 0.0,
        "color": "#95a5a6",
    },
}

# ==============================================================================
# 二、可观测特征的定义
# ==============================================================================
# 这些是「从图像里量什么」的约定。前端图例、标注工具、识别实现都以此为准，
# 避免出现「训练时一个定义、界面另一个说法」。

FEATURES = {
    "headUp": {
        "label": "抬头",
        "desc": "头部朝向讲台。量化：头框上沿到图像上沿的距离占头高的比例",
        "unit": "ratio",
    },
    "headDownRate": {
        "label": "低头率",
        "desc": "低头人数占应到人数的比例。低于 0.4 视为常态",
        "unit": "ratio",
    },
    "headHeightRatio": {
        "label": "头框高度比",
        "desc": "当前头框高度 / 该位置常态头框高度。低于 0.4 提示趴桌",
        "unit": "ratio",
    },
    "screenGlow": {
        "label": "屏幕高亮",
        "desc": "面部下方区域的亮度与色度特征。稳定高亮 + 波动提示手机",
        "unit": "bool",
    },
    "lateralOffset": {
        "label": "横向偏移",
        "desc": "相对同排相邻学生的横向偏移量。显著偏移提示交头接耳",
        "unit": "px",
    },
    "duration": {
        "label": "持续时长",
        "desc": "同一状态连续保持的秒数。短时尖峰与持续高位含义不同",
        "unit": "s",
    },
}

# ==============================================================================
# 三、阈值（文献量级，需按本地数据校准）
# ==============================================================================

THRESHOLDS = {
    # 低头率
    "down_normal": 0.40,       # 低于此值：不判为低头走神
    "down_high": 0.60,         # 高于此值且持续：疑似趴桌/沉睡
    # 记笔记尖峰
    "note_peak": 0.50,         # 尖峰高度门槛
    "note_max_dur": 15.0,      # 尖峰最长持续秒数，超过就不是记笔记
    # 趴桌
    "sprawl_head_ratio": 0.40,  # 头框高度比低于此值 -> 疑似趴桌
    "sprawl_min_count": 2,      # 全班趴桌人数达到此数 -> 标记为「集体趴桌」
    # 专注
    "focus_headup": 0.60,      # 抬头率高于此值 -> 听讲态候选
    # 参与深度分档（文献中 engagement rate 的口径）
    "depth_engaged": 0.70,     # engaged 类行为占比
    "depth_passive": 0.40,     # passive 类行为占比
}

# ==============================================================================
# 四、单帧分类
# ==============================================================================


def _clamp(v, lo=0.0, hi=1.0):
    return max(lo, min(hi, v))


def classify_frame(boxes, frame_size=None, expected=None):
    """单帧 -> 状态候选。

    单帧只给**弱证据**：返回每个状态的候选分，而不是唯一判定。
    原因见文件头：「低头记笔记」和「趴桌」在单帧上本来就分不开，
    硬选一个必然有一半是错的。

    参数
        boxes      : [{x,y,w,h, headUp?, headHeightRatio?, screenGlow?,
                       lateralOffset?, score?}]
                    由识别侧提供；缺失的字段按「未知」处理（不打分、不扣分）
        frame_size : (w, h)，用于把绝对坐标换算成比例
        expected   : 应到人数，用于算比例类指标

    返回
        {"total": 检出人数,
         "states": {state: 候选分},
         "ratios": {label: 比例},
         "features": {...}}
    """
    boxes = boxes or []
    total = len(boxes)
    states = {k: 0.0 for k in STATE_SPECS}
    states[S_ABSENT] = 0.0

    fw, fh = (frame_size or (0, 0))
    n_down = 0
    n_up = 0
    n_glow = 0
    n_spread = 0
    n_offset = 0

    for b in boxes:
        # --- 趴桌：头框高度异常小（相对常态）---
        hratio = b.get("headHeightRatio")
        if hratio is not None and hratio < THRESHOLDS["sprawl_head_ratio"]:
            n_spread += 1
            states[S_SPRAWLED] += 1.0
            continue

        # --- 抬头 / 低头 ---
        # 优先用识别侧给出的显式判定（相对同排基准算出来的，���靠）
        head_up = b.get("headUp")
        head_down = b.get("headDown")
        if head_up is None and fw and fh and b.get("h"):
            # 兜底：没有显式判定时，用头框下沿相对位置粗估
            bottom_ratio = (b["y"] + b["h"]) / float(fh or 1)
            head_up = bottom_ratio <= 0.72
        if head_down is None:
            head_down = (not head_up)

        glow = bool(b.get("screenGlow"))
        offset = b.get("lateralOffset") or 0
        row_gap = b.get("rowGap") or 0

        if glow:
            n_glow += 1
            states[S_PHONE] += 1.0
            continue

        # 交头接耳：横向偏离**座位网格**要明显才算。
        # 不能用「偏离本排中位位置」—— 坐在最靠边的同学本来就偏离中位，
        # 那样会把一排的边缘同学全判成交头接耳（实测中一整排被误判）。
        # gridResidual 已经归一化成「几个身位」，直接跟阈值比。
        residual = b.get("gridResidual")
        if residual is None:
            residual = (offset / row_gap) if row_gap > 0 else 0.0
        if residual > 0.55:
            n_offset += 1
            states[S_INTERACTING] += 1.0
            continue

        if head_up:
            n_up += 1
            states[S_LISTENING] += 1.0
        elif head_down:
            n_down += 1
            # 单帧的低分头可能是记笔记、阅读、走神 —— 三个都留候选
            states[S_WRITING] += 0.6
            states[S_READING] += 0.4
            states[S_DISTRACTED] += 0.3
        else:
            n_down += 1
            states[S_WRITING] += 0.6
            states[S_READING] += 0.4
            states[S_DISTRACTED] += 0.3

    # 归一化成比例
    den = float(total) if total else 1.0
    # geometryKnown：是否拿到了可靠的头部几何信息（有脸 = 抬头这类强信号）。
    # 没有它时结论要打折，因为只能靠位置粗估。
    geometry_known = any(b.get("hasFace") is not None for b in boxes) and bool(boxes)
    ratios = {
        "headUpRate": _clamp(n_up / den),
        "headDownRate": _clamp(n_down / den),
        "phoneRate": _clamp(n_glow / den),
        "sprawlRate": _clamp(n_spread / den),
        "interactRate": _clamp(n_offset / den),
        "detected": total,
        "expected": expected,
        "geometryKnown": geometry_known,
    }
    if expected:
        ratios["attendanceRate"] = _clamp(total / float(expected))
    else:
        ratios["attendanceRate"] = None

    # 候选分归一化到 0~1
    for k in states:
        states[k] = _clamp(states[k] / den) if total else 0.0

    return {
        "total": total,
        "states": states,
        "ratios": ratios,
        "features": {
            "headUpRate": ratios["headUpRate"],
            "headDownRate": ratios["headDownRate"],
            "phoneRate": ratios["phoneRate"],
            "sprawlRate": ratios["sprawlRate"],
        },
    }


# ==============================================================================
# 五、时序聚合
# ==============================================================================


def _median(vals):
    v = sorted(x for x in vals if x is not None)
    if not v:
        return None
    n = len(v)
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2.0


def _smooth(vals, window=5):
    """滑动平均，抑制单帧噪声。窗口取奇数，至少 1。"""
    if not vals:
        return []
    w = max(1, int(window))
    if w <= 1 or len(vals) < 3:
        return list(vals)
    out = []
    half = w // 2
    for i in range(len(vals)):
        lo = max(0, i - half)
        hi = min(len(vals), i + half + 1)
        chunk = vals[lo:hi]
        out.append(sum(chunk) / float(len(chunk)))
    return out


def summarize_series(frames, expected=None, fps=2.0, thresholds=None):
    """时序 -> 课堂级听课状态结论。

    参数
        frames   : classify_frame 的输出列表，按时间顺序
        expected : 应到人数
        fps      : 采样帧率（每秒几帧），用于把帧数换算成秒
        thresholds: 覆盖默认阈值

    返回课堂级结论：
        {
          "attendance": {检出/应到/出勤率},
          "stateMix":   {状态: 占比},
          "levelMix":   {投入等级: 占比},
          "headUpRate": 平滑后抬头率,
          "headDownRate": 平滑后低头率,
          "patterns":   ["记笔记尖峰", "集体趴桌", ...],
          "engagementRate": 投入率,
          "depth":      "主动/被动/脱离" 之一,
          "confidence": 0~1,
          "note":       口径说明,
        }
    """
    th = dict(THRESHOLDS)
    if thresholds:
        th.update(thresholds)

    if not frames:
        return {
            "attendance": {"detected": 0, "expected": expected, "rate": None},
            "stateMix": {}, "levelMix": {},
            "headUpRate": None, "headDownRate": None,
            "patterns": [], "engagementRate": None, "depth": None,
            "confidence": 0.0, "note": "没有可用帧",
        }

    n = len(frames)
    dur = n / float(fps or 1.0)

    up = [f["ratios"].get("headUpRate", 0.0) for f in frames]
    down = [f["ratios"].get("headDownRate", 0.0) for f in frames]
    glow = [f["ratios"].get("phoneRate", 0.0) for f in frames]
    spread = [f["ratios"].get("sprawlRate", 0.0) for f in frames]

    up_s = _smooth(up, 5)
    down_s = _smooth(down, 5)
    glow_s = _smooth(glow, 3)
    spread_s = _smooth(spread, 3)

    # ---- 时序形态：记笔记尖峰 vs 低头走神 ----
    # 判据：低头率冲高后**必须回落**才算记笔记。
    #
    # 这里有个容易踩的坑：不能只看「这段低头持续时间短」。
    # 整节课一直低头（低头率恒为 1.0）的那一段，同样满足「持续 10 秒 < 15 秒」，
    # 会被误判成记笔记 —— 但实际上「低头后不再抬头」恰恰说明不是记笔记
    # （记笔记是低头写→抬头核对板书→再低头 的循环）。
    #
    # 所以尖峰的定义必须包含回落：段尾之后的低头率要明显低于段内峰值。
    note_segments = []
    i = 0
    while i < n:
        if down_s[i] >= th["note_peak"]:
            j = i
            while j < n and down_s[j] >= th["note_peak"]:
                j += 1
            seg_len_s = (j - i) / float(fps or 1.0)
            peak = max(down_s[i:j])
            # 段后的低头率（往后看几帧作为"是否回落"的证据）
            tail = down_s[j:j + max(1, int(fps * 3))]
            after = min(tail) if tail else down_s[-1]
            # 回落幅度：峰值 - 段后最低点
            drop = peak - after
            note_segments.append({"start": i, "end": j, "seconds": seg_len_s,
                                  "peak": peak, "after": after, "drop": drop})
            i = j
        else:
            i += 1

    # 尖峰 = 持续时间够短 **且** 之后确实回落了
    # 回落门槛取峰值的一个比例：跌回峰值的 60% 以下算回落
    spike_segments = [s for s in note_segments
                      if s["seconds"] <= th["note_max_dur"]
                      and s["peak"] >= th["note_peak"]
                      and s["drop"] >= s["peak"] * 0.4]
    # 持续不低头（含整节课一直低头） -> 走神
    sustained_ratio = sum(s["seconds"] for s in note_segments
                           if not (s["seconds"] <= th["note_max_dur"]
                                   and s["drop"] >= s["peak"] * 0.4)) / (dur or 1.0)

    # ---- 状态占比 ----
    # 聚合方式：以「各帧候选分的均值」为主，再用时序形态修正几处关键区分。
    state_scores = {}
    for k in STATE_SPECS:
        vals = [f["states"].get(k, 0.0) for f in frames]
        state_scores[k] = sum(vals) / float(n)

    # 记笔记 vs 趴桌 vs 走神：靠时序修正
    if spike_segments:
        # 存在短时尖峰 -> 把「低头」的一部分判给记笔记
        spike_cover = sum(s["seconds"] for s in spike_segments) / (dur or 1.0)
        state_scores[S_WRITING] = min(1.0, state_scores[S_WRITING] + spike_cover * 0.5)
    if sustained_ratio > 0.3:
        # 大部分时间都低头且不是尖峰 -> 更像走神而不是记笔记
        state_scores[S_DISTRACTED] = min(1.0, state_scores[S_DISTRACTED] + sustained_ratio * 0.4)
        state_scores[S_WRITING] = max(0.0, state_scores[S_WRITING] - sustained_ratio * 0.4)

    # 趴桌：看平滑后趴桌率的持续水平
    sprawl_med = _median(spread_s)
    if sprawl_med is not None and sprawl_med >= 0.05:
        state_scores[S_SPRAWLED] = min(1.0, state_scores[S_SPRAWLED] + sprawl_med)

    # 低头率整体高位 -> 听讲态打折（因为低头的人不是听讲）
    down_med = _median(down_s)
    up_med = _median(up_s)
    if down_med is not None and up_med is not None:
        if down_med > th["down_normal"]:
            state_scores[S_LISTENING] *= max(0.0, 1.0 - (down_med - th["down_normal"]))
        if up_med >= th["focus_headup"]:
            state_scores[S_LISTENING] = min(1.0, state_scores[S_LISTENING] + 0.15)

    # 归一化：占比最高的几个状态
    tot = sum(state_scores.values())
    if tot > 0:
        state_mix = {k: v / tot for k, v in state_scores.items()}
    else:
        state_mix = {k: 0.0 for k in state_scores}

    level_mix = {}
    for k, v in state_mix.items():
        spec = STATE_SPECS.get(k) or {}
        lv = spec.get("level") or LEVEL_ABSENT
        level_mix[lv] = level_mix.get(lv, 0.0) + v

    # ---- 投入率与参与深度 ----
    # 投入率 = (主动投入 + 被动投入中「面向教学」的部分) / 总数
    # 参考文献口径：engagement rate = 专注听讲 + 记笔记 的时间占比
    engaged_rate = state_mix.get(S_LISTENING, 0) + state_mix.get(S_WRITING, 0) \
        + state_mix.get(S_INTERACTING, 0) + state_mix.get(S_READING, 0) * 0.5

    depth = None
    if level_mix:
        if level_mix.get(LEVEL_ENGAGED, 0) >= th["depth_engaged"]:
            depth = "主动投入"
        elif level_mix.get(LEVEL_ENGAGED, 0) >= th["depth_passive"]:
            depth = "偏主动"
        elif level_mix.get(LEVEL_PASSIVE, 0) >= 0.5:
            depth = "被动投入"
        else:
            depth = "脱离任务较多"

    # ---- 模式标签 ----
    patterns = []
    if spike_segments:
        patterns.append({
            "key": "note_spike",
            "label": "记笔记尖峰",
            "desc": "低头率出现短时冲高后回落，符合记笔记的行为形态",
            "segments": len(spike_segments),
            "coverSec": round(sum(s["seconds"] for s in spike_segments), 1),
        })
    if sustained_ratio > 0.3:
        patterns.append({
            "key": "sustained_down",
            "label": "持续低头",
            "desc": "低头状态长时间维持且无短时回落，更可能是走神而非记笔记",
            "coverSec": round(sustained_ratio * dur, 1),
        })
    if sprawl_med is not None and sprawl_med >= th["sprawl_min_count"] / 100.0:
        patterns.append({
            "key": "group_s_sprawled",
            "label": "集体趴桌",
            "desc": "全班趴桌比例偏高，建议关注课堂状态",
            "rate": round(sprawl_med, 3),
        })
    glow_med = _median(glow_s)
    if glow_med is not None and glow_med >= 0.03:
        patterns.append({
            "key": "phone_use",
            "label": "疑似玩手机",
            "desc": "检出低头区域存在稳定屏幕高亮",
            "rate": round(glow_med, 3),
        })
    if up_med is not None and up_med >= th["focus_headup"]:
        patterns.append({
            "key": "high_headup",
            "label": "抬头率偏高",
            "desc": "抬头率高于 %.0f%%，多数学生面向讲台；注意抬头不等于深度投入" % (th["focus_headup"] * 100),
            "rate": round(up_med, 3),
        })

    # ---- 置信度 ----
    conf = 0.3
    if n >= 10:
        conf += 0.25
    elif n >= 5:
        conf += 0.15
    if expected:
        det = frames[-1]["ratios"].get("detected", 0)
        if expected and det / float(expected) >= 0.7:
            conf += 0.15
    # 头框几何信息缺失会显著削弱结论（headUp 只能靠位置粗估）
    if not frames[0]["ratios"].get("geometryKnown"):
        conf -= 0.1
    conf = _clamp(conf)

    detected = frames[-1]["ratios"].get("detected", 0)
    return {
        "attendance": {
            "detected": detected,
            "expected": expected,
            "rate": _clamp(detected / float(expected)) if expected else None,
        },
        "stateMix": {k: round(v, 4) for k, v in state_mix.items()},
        "levelMix": {k: round(v, 4) for k, v in level_mix.items()},
        "headUpRate": round(up_med, 4) if up_med is not None else None,
        "headDownRate": round(down_med, 4) if down_med is not None else None,
        "sprawlRate": round(sprawl_med, 4) if sprawl_med is not None else None,
        "phoneRate": round(glow_med, 4) if glow_med is not None else None,
        "patterns": patterns,
        "engagementRate": round(engaged_rate, 4),
        "depth": depth,
        "durationSec": round(dur, 1),
        "frames": n,
        "confidence": round(conf, 2),
        "note": ("本结论基于行为观察，反映的是可观测姿态而非认知状态；"
                 "「记笔记」与「趴桌」在单帧上不可分，此处依据时间序列形态区分。"
                 "结果仅作教学参考，不作为考核依据。"),
    }


def engagement_score(summary):
    """把课堂级结论压成 0~100 的投入分，并给出等级。

    刻意**不**把「趴桌/玩手机」直接换算成扣分项的具体数值：
    权重（STATE_SPECS 里的 weight）只表达教育学上的相对重要性，
    真正的分档留给使用方按本校口径设置。
    """
    mix = summary.get("stateMix") or {}
    if not mix:
        return {"score": None, "grade": None, "note": "无状态数据"}

    total_w = 0.0
    acc = 0.0
    for k, spec in STATE_SPECS.items():
        w = spec.get("weight")
        if w is None:
            continue
        share = mix.get(k, 0.0)
        total_w += share * 1.0
        acc += share * w
    if total_w <= 0:
        return {"score": None, "grade": None, "note": "无可计入状态"}

    raw = acc / total_w * 100.0
    score = round(max(0.0, min(100.0, raw)), 1)

    if score >= 75:
        grade = "良好"
    elif score >= 60:
        grade = "一般"
    elif score >= 45:
        grade = "偏低"
    else:
        grade = "需关注"
    return {"score": score, "grade": grade,
            "note": "投入分按状态权重加权，仅反映行为层面的参与情况"}


def state_catalog():
    """导出完整状态目录，供前端展示和标注工具使用。"""
    return {
        "states": [
            {
                "key": k,
                "code": v["code"],
                "label": v["label"],
                "level": v["level"],
                "levelLabel": v["levelLabel"],
                "observable": v["observable"],
                "howToTell": v["howToTell"],
                "pitfall": v["pitfall"],
                "weight": v["weight"],
                "color": v["color"],
            }
            for k, v in STATE_SPECS.items()
        ],
        "features": FEATURES,
        "thresholds": THRESHOLDS,
        "levels": {
            LEVEL_ENGAGED: {"label": "主动投入", "desc": "有明确学习行为（ICAP 主动/建构/互动）"},
            LEVEL_PASSIVE: {"label": "被动投入", "desc": "在场但以接收信息为主"},
            LEVEL_OFF: {"label": "脱离任务", "desc": "与课堂任务无关的行为"},
            LEVEL_ABSENT: {"label": "离席", "desc": "不在画面"},
        },
    }


# ==============================================================================
# 六、自检
# ==============================================================================


def _selftest():
    ok = True

    def check(name, cond, detail=""):
        nonlocal ok
        if not cond:
            ok = False
        print("  %s %s%s" % ("PASS" if cond else "FAIL", name,
                              ("  <- " + detail) if detail and not cond else ""))

    print("场景 1：状态目录完整")
    cat = state_catalog()
    check("8 个状态", len(cat["states"]) == 8, str(len(cat["states"])))
    check("每个状态都有判定依据", all(s["howToTell"] for s in cat["states"]))
    check("每个状态都写了易混点", all(s["pitfall"] for s in cat["states"]))

    print("场景 2：单帧 —— 全部抬头")
    boxes = [{"x": 100 + i * 60, "y": 200, "w": 40, "h": 50, "headUp": True} for i in range(10)]
    f = classify_frame(boxes, (1920, 1080), expected=10)
    check("抬头率 100%", abs(f["ratios"]["headUpRate"] - 1.0) < 1e-6,
          str(f["ratios"]["headUpRate"]))
    check("听讲态候选最高", f["states"][S_LISTENING] == max(f["states"].values()))

    print("场景 3：单帧 —— 全部低头且头框正常（可能是记笔记）")
    boxes = [{"x": 100 + i * 60, "y": 700, "w": 40, "h": 50, "headUp": False,
              "headHeightRatio": 1.0} for i in range(10)]
    f = classify_frame(boxes, (1920, 1080), expected=10)
    check("低头率 100%", abs(f["ratios"]["headDownRate"] - 1.0) < 1e-6)
    check("记笔记有候选", f["states"][S_WRITING] > 0)
    check("听讲态为 0", f["states"][S_LISTENING] == 0.0)

    print("场景 4：单帧 —— 头框极小（趴桌）")
    boxes = [{"x": 100 + i * 60, "y": 900, "w": 40, "h": 12, "headUp": False,
              "headHeightRatio": 0.2} for i in range(10)]
    f = classify_frame(boxes, (1920, 1080), expected=10)
    check("趴桌率 100%", abs(f["ratios"]["sprawlRate"] - 1.0) < 1e-6)
    check("判为趴桌而非记笔记", f["states"][S_SPRAWLED] > f["states"][S_WRITING])

    print("场景 5：单帧 —— 屏幕高亮（玩手机）")
    boxes = [{"x": 100 + i * 60, "y": 700, "w": 40, "h": 50, "headUp": False,
              "headHeightRatio": 1.0, "screenGlow": True} for i in range(10)]
    f = classify_frame(boxes, (1920, 1080), expected=10)
    check("识别为玩手机", f["states"][S_PHONE] > 0.5)
    check("不算成听讲", f["states"][S_LISTENING] == 0.0)

    print("场景 6：时序 —— 短时低头尖峰应判为「记笔记」")
    # 20 帧：前 10 帧抬头，后 5 帧低头（尖峰），再 5 帧抬头
    series = []
    for i in range(20):
        up = i < 8 or i > 13
        boxes = [{"x": 100 + j * 60, "y": 200 if up else 700, "w": 40, "h": 50,
                  "headUp": up, "headHeightRatio": 1.0} for j in range(10)]
        series.append(classify_frame(boxes, (1920, 1080), expected=10))
    s = summarize_series(series, expected=10, fps=2.0)
    check("检出记笔记尖峰", any(p["key"] == "note_spike" for p in s["patterns"]),
          str([p["key"] for p in s["patterns"]]))
    check("记笔记占比高于分心", s["stateMix"][S_WRITING] > s["stateMix"][S_DISTRACTED],
          "writing=%s distracted=%s" % (s["stateMix"][S_WRITING], s["stateMix"][S_DISTRACTED]))

    print("场景 7：时序 —— 长时间低头应判为「走神」而非记笔记")
    series = []
    for i in range(20):
        boxes = [{"x": 100 + j * 60, "y": 700, "w": 40, "h": 50,
                  "headUp": False, "headHeightRatio": 1.0} for j in range(10)]
        series.append(classify_frame(boxes, (1920, 1080), expected=10))
    s = summarize_series(series, expected=10, fps=2.0)
    check("检出持续低头", any(p["key"] == "sustained_down" for p in s["patterns"]),
          str([p["key"] for p in s["patterns"]]))
    check("分心占比高于记笔记", s["stateMix"][S_DISTRACTED] > s["stateMix"][S_WRITING],
          "writing=%s distracted=%s" % (s["stateMix"][S_WRITING], s["stateMix"][S_DISTRACTED]))

    print("场景 8：时序 —— 集体趴桌")
    series = []
    for i in range(10):
        boxes = [{"x": 100 + j * 60, "y": 900, "w": 40, "h": 12,
                  "headUp": False, "headHeightRatio": 0.2} for j in range(10)]
        series.append(classify_frame(boxes, (1920, 1080), expected=10))
    s = summarize_series(series, expected=10, fps=2.0)
    check("检出集体趴桌", any(p["key"] == "group_s_sprawled" for p in s["patterns"]),
          str([p["key"] for p in s["patterns"]]))

    print("场景 9：投入分")
    s = summarize_series(series, expected=10, fps=2.0)
    e = engagement_score(s)
    check("投入分可计算", e["score"] is not None)
    check("趴桌多的课得分低", e["score"] < 60, str(e["score"]))

    print("场景 10：空输入不崩")
    s = summarize_series([], expected=10)
    check("空序列有结论", s["confidence"] == 0.0 and s["patterns"] == [])
    e = engagement_score(s)
    check("空序列无分数", e["score"] is None)

    print()
    print("自检%s" % ("全部通过" if ok else "存在失败项"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(_selftest())
