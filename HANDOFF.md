# HANDOFF.md — 项目交接文档

## 本地复核与上线验收（2026-11-23）

- 默认只读保护为 `READ_AUTH=all`。上线前在服务环境配置管理员凭据，核对匿名读业务数据及截图返回 401、登录后可读、健康检查仅返回存活状态。代理如果单独托管截图目录，也要纳入访问控制。发布完整代码和 tools 目录。
- 本地重建台账用 `python tools/build_classrooms.py`，默认只保留 36 间改造教室。
- 在生产项目目录核对 SQLite 与 JSON 分母数量、逐教学班数值和来源，并检查正常课次中具有名单分母的比例。已有教务缓存时可先在副本上运行 `python tools/sync_academic_data.py --step match`，核对后再安排生产回填。未知分母的课次保留 null。
- 计数模型先冻结现版本，由人工对靠窗逆光、后排小目标和空教室分层标注 50–80 张独立画面。15:00、人工确认 38 人的原图单独保留在回归集，记录日期、教室及文件 SHA-256，避免同一时段相邻帧混入训练集。使用现有 tools/label_points.html 标人头中心，再用 tools/eval_count.py 对同一留出集比较。检查两类漏检及空教室误检，人工核实后再决定是否替换模型。


> 写给零上下文的新会话。读完这一份就能接手。
> 最后更新：**2026-11-09**（「零」章节已刷新为最新：出勤模块 9 天实绩、v3 前端、听课状态模块、代码清理；其后的「一～九」是教师识别主系统，仍有效）
> 工作目录：`/Users/apple/Desktop/jiankong`
> 文件逐个说明（每个文件干什么、谁生成、能否删、是否涉密）见 [`项目文件说明.md`](项目文件说明.md)
> git：已有仓库（`85d4ee6 初始提交`），但只含代码与文档；`data/`、凭据、模型、备份均被 `.gitignore` 排除，改前仍先备份。

---

# 零、会话交接（**2026-11-09 最新，先读这一节**）

> 给完全没有上下文的新会话。读完这一节能接手出勤统计模块。
> 「一～九」是**教师身份识别主系统**的交接（仍然有效），与本节是两件并行的东西。

## 0.1 三十秒版

山东师大教改项目新增子系统：**每节课抓一张教室前摄像头画面 → 数出学生人头数 →
按课程/学院/周月学期汇总**。已上线运行 9 天，另有一套「听课状态」模块并行在跑。

**三条最重要的结论**：

1. **必须数人头（head），不能数人体（person）**。人体在教室里被课桌椅挡掉大半，
   所有现成 person 模型全部失效（实测空教室报 79~217 人）。
2. **生产前端是 v3**（`attendance-v3.js`），不是 `app.js` 里那套旧的 `renderAttendance`。
   改错版本等于白改——`app.js` 的 ROUTES 是三级兜底 V3→V2→renderAttendance。
3. **应到人数（分母）至今没导入**，397 个课次全部只有实到人数，出勤率算不出来。

## 0.2 线上信息

| 项 | 值 |
|---|---|
| 服务器 | `ssh <SSH_USER>@<SERVER_HOST>`（hostname=master，2×RTX 2080 Ti 各 11GB，56 核，188G） |
| 页面 | `http://<SERVER_HOST>:8090` |
| 生产代码 | `/opt/reid-web/` |
| 训练环境 | `/opt/head-train/`（独立 venv，**不碰 /opt/face/python**） |
| 四个服务 | reid-web(8090) / camera-hub(9800) / face-worker / count-worker |

**注意**：`server.py`、`web/assets/style.css` 等文件是 `600` 权限、属主 root。
直接 `scp` 覆盖会失败，必须走 `/tmp` 中转 + `sudo cp`。

## 0.3 当前生产在跑什么（**改代码前必读**）

### 前端：四套资源并存，但只有三套在跑

`web/index.html` 加载：

```html
<link href="/assets/style.css">
<link href="/assets/insight.css">
<link href="/assets/attendance.css">        ← 兜底（v3 挂了才用）
<link href="/assets/attendance-v3.css">     ← #/attendance 在跑
<link href="/assets/attendance-state.css">  ← #/engagement 在跑

<script src="/assets/attendance-v3.js">     ← #/attendance 在跑
<script src="/assets/attendance-state.js">  ← #/engagement 在跑
<script src="/assets/app.js">               ← 主壳 + 其他所有页面
```

**`app.js` 里的路由兜底链**（改这里要注意）：

```javascript
attendance: (view) => (window.AttendanceV3
  ? window.AttendanceV3.mount(...)     // ← 实际走这条
  : renderAttendance(view)),           // ← 兜底，v3 加载失败才用
```

**已于 2026-11-09 清理**：`attendance-v2.js/css`、`attendance-v2.html`、
`attendance-v3.html`、两个设计稿原型（共 291KB 死文件）已删除，备份在
`_cleanup_20261109-1130/`（本地）和 `/tmp/cleanup_bak/`（服务器）。

**死文件与备份警告**：原 `web/app.js` 已不存在；历史 `.bak.*` 文件（如 `app.js.bak.20261026` 等）已统一移至 `_backup_before_sync_20261109-1120/web_bak/`，且 `server.py` 静态目录已禁止下载 `.bak` 及非白名单文件。真正生效的入口是 `web/assets/app.js` 与 `web/assets/attendance-v3.js`。

### 后端：两套 API 并存

```
/api/attendance/*   ← 出勤（live / sample / stats / snap / correct）
/api/att/*          ← v3 聚合接口（来自 tools/att_api.py，server.py 里 import）
/api/state/*        ← 听课状态（tools/att_state_api.py）
```

### 菜单上三个出勤相关页

```
课堂出勤
├── 课堂出勤总览      attendance-v3.js        #/attendance
├── 听课状态分析      attendance-state.js     #/engagement
└── 课堂行为评分      （新，behavior.py）     在跑
```

## 0.4 已经完成了什么

### ① 自训人头检测模型（地基）

| 项 | 值 |
|---|---|
| 数据 | CrowdHuman 官方 head 标注：15,000 图 / **337,649 个头框** |
| 训练 | yolov8s @ 960，72 epoch（早停），5000 张图 / 99,815 框 |
| 指标 | **mAP50 0.828 · Recall 0.768 · Precision 0.860** |
| 产物 | `data/models/head_yolov8s_960.onnx`（43MB，输入 960，输出 `(1,5,18900)` 单类） |
| 推理 | 只用 `cv2.dnn`，**不需要 torch/onnxruntime** |

### ② 双配置仲裁（DualCounter）

```
安全 1x1@0.35   —— 空教室零误报，但远排小目标漏检（真值 3 报 1）
召回 2x2@0.25   —— 远排补得回来（同教室报 3），空教室偶发把椅背当头
3x2@0.20        —— ❌ 绝对不能用（空桌沿当人头，真值 3 报 11）

仲裁：召回只报 1 且安全报 0 → 判误检取 0；其余取召回结果
```

实测：满员大教室 4209 人眼 68–75，安全报 56、召回报 67、仲裁取 **67**。
代价：单帧 6–7 秒，单间 34–40 秒。

### ③ 两条采集链路

| 链路 | 触发 | 覆盖 |
|---|---|---|
| `count_worker` | 课表匹配（开课后 10±2 分钟） | 只有课表有课且在 36 间改造教室的 |
| `attendance_sweep` | cron 每小时整点 | **全部 36 间，不看课表** |

### ④ 运行实绩（2026-11-01 ~ 11-09，9 天）

```
11-01  281 条      11-02  411 条      11-03  277 条      11-04  445 条
累计    397 课次 · 实到 13,969 人次 · 采集成功率 100.0% · 0 个课次采集失败
```

### ⑤ 数据存储与归档

```
/opt/reid-web/data/attendance/YYYY-MM-DD.jsonl       每日明细（原子写）
/opt/reid-web/data/attendance-snaps/                 带框证据图（保留 30 天）
/opt/reid-web/data/attendance-archive/YYYY-MM/*.gz   每日 gzip + _index.json（含 md5）
/opt/reid-web/data/training/raw/<日期>/              训练原图（未画框）
/opt/reid-web/data/training/dataset_v1/              YOLO 数据集（84 张 / 1767 框）
```

## 0.5 当前卡在哪

### A. 应到人数（分母）**至今未导入** —— 最优先

```
页面口径行：实到 ÷ 应到，计 0/397 课次，应到未导入 397
```

课表接口 26 个字段**没有选课人数**。所以：
- 出勤率算不出来（页面显示「应到未导入」）
- 现有的比率都是「**上座率**」= 当前人数 / 近 14 天该教室峰值
- 样本不足 3 天时**直接不给比率**（只有 1 天数据会算出永远 100%，是假数）

`tools/build_enrollment.py` 已写好，等 `data/enrollment.json` 喂数据。
需要向教务处要选课人数（与课表同网关，有申请先例）。

### B. 精度：两类系统性漏检（模型能力问题，调参缓解不了）

| 场景 | 人眼 | 模型 | |
|---|---|---|---|
| 满员课堂（38 人） | 38–40 | 38 | ✅ |
| 残课（3 人） | 3 | 3 | ✅ |
| 空教室 ×7 | 0 | 0 | ✅ |
| 超大教室（68–75） | 68–75 | 67 | ⚠️ 少 1–8 |
| **靠窗逆光零星人** | 2–3 | **0** | ❌ 全漏 |
| **后排极小目标** | — | 漏 | ❌ |

### C. 伪标签自训练**已验证无效**

用现有模型预标 84 张（1767 框）微调 20 epoch：

```
val 集：旧模型 241 个检出 → 新模型 235 个
明德楼215：旧 2 → 新 0（原本能检出，训完检不出）
```

**不采用，生产仍用原模型。** 伪标签只重复模型自己的判断，漏的目标本来就没标签。

### D. 标注是唯一瓶颈

要真正提精度必须人工标「模型漏掉的人头」。工具都好了（`tools/label_points.html`），
但**这活需要人**。

## 0.6 下一步计划（按优先级）

1. **要选课人数**（分母）→ 出勤率才能成立，页面 397 课次才能算出比率
2. **人工标注漏检样本**（50–80 张「该有人却报 0」的图）→ 真标签重训
   - 回归验证必须用 15:00 那张 38 人的图，**确认不比现在差**
3. **补 20 间教室课表**（研究生院/继教院）
4. **画 36 间座位区** `data/seat-zones.json` → 进一步压制误检
5. 观察满员大教室的长期精度（目前只有 1–2 个样本）

## 0.7 踩过的坑（**绝对不要再踩**）

### 代码结构类（本轮新增，最容易踩）

1. **有效前端仅在 `web/assets/`**
   旧 `web/app.js` 与 `.bak.*` 均已移出发布目录，`server.py` 禁止直接下载 `.bak` 文件；真正生效的是 `web/assets/app.js` 与 `web/assets/attendance-v3.js`。

2. **`#/attendance` 实际走 v3，不是 `app.js` 的 `renderAttendance`**
   `app.js` 的 ROUTES 是三级兜底 `V3 → V2 → renderAttendance`。改旧版等于白改。
   已在 11-09 删掉 v2，但兜底链还在。

3. **服务器核心文件是 600 权限、属主 root**
   `server.py`、`web/assets/style.css` 直接 `scp` 会 Permission denied。
   必须 `/tmp` 中转 + `sudo cp`。

4. **两套 API 并存**
   `/api/attendance/*`（我的）与 `/api/att/*`（v3 聚合）。改接口前先确认页面调的是哪个。

5. **`build_device_map.py` 有两份**
   根目录（7.2KB，10-22）和 `tools/`（7.5KB，更新）。改错会出问题。

### 课表与配置类

6. **教室名在 `jsmc` 不是 `jsbh`**
   `jsbh` 常是「马院楼11」这种楼栋编号。`count_worker` 原来只认 `jsbh` →
   **2026-10-31 全天 0 条记录**。已修。

7. **`/opt/reid-web/local_secrets.json` 必须存在**
   缺了它 `ROSTER_API` 是空字符串，课表刷新报 `unknown url type: ''`，
   **整站用过期缓存**（影响教师判定和人脸核验，不只是出勤）。

8. **`/api/schedule` 的 `room` 是房间号不是教室名**
   `room='00201'` vs `name='明德楼312'`，`apiName` 又是空的 → 「该教室今日课表」
   **一直是 0 节**。已修：enrich 补 `roomName = jsmc`。

9. **摄像头 id：前摄 = 教室名（无后缀），后摄 = `教室名·后`**
   写 `教室名·前` 会 404。

10. **RTSP 的 path 是模板** `/cam/realmonitor?channel=1&subtype={subtype}`
    必须替换 `{subtype}`→0、`{channel}`→1，否则 DESCRIBE 404（会静默降级到 hub）。

### 模型与推理类

11. **预处理 scale 必须 1/255**
    用 1.0 会让输出饱和到 1.0，**一张图报 1244 人**。

12. **`count_lib` 识别不了单类模型 `(1,5,8400)`**
    原来 `if c == 84` 硬编码。已改为 `transposed` 判据。

13. **跨瓦片 NMS 阈值 0.5 合并不掉重复**
    同一人被相邻瓦片各检一次，IoU 只有 0.35–0.50。切图场景收紧到 0.35。

14. **3x2 切图绝对不能用**（空桌沿当人头，真值 3 报 11）。用 2x2。

15. **ONNX 导出必须 opset 12 + 静态形状**
    YOLO11 的动态 Concat 在 OpenCV 4.10 里加载失败；导 ONNX 要先 `pip install onnx`。

16. **训练尺寸必须等于推理尺寸**（训练 960 就传 `--input-size 960`）。

### 环境与运维类

17. **服务器出口只通国内 CDN**
    `pytorch.org` / `huggingface.co` / `github.com` **全部超时**。
    能用的：pypi 清华源、阿里云 pytorch-wheels。清华源的 torch 是 `2.6.0+cu124`，
    **自带 CUDA**。

18. **不要在 `/opt/face/python` 里装 torch/ultralytics**
    会升级 numpy，**face-worker 当场挂**。训练用 `/opt/head-train/venv`。

19. **服务器 venv 里没有 Pillow**
    读图尺寸用 `cv2.imdecode + np.fromfile`。

20. **`cv2.imread/imwrite` 处理不了中文路径**（Windows）
    一律用 `np.fromfile + cv2.imdecode` / `cv2.imencode + open('wb')`。

21. **`/snap/<id>.jpg` 会返回旧帧**
    中枢按需拉流，冷启动首帧可能是几天前的。生产走 RTSP 直连；
    降级用 `/snap` 时必须先暖机丢首帧。

### 数据与展示类

22. **「数据陈旧」必须显式标出**
    卡片显示的是最近一次采样，可能和实时画面差几小时。已加：超过 90 分钟标
    「数据陈旧（Nh 前）」。

23. **无课时不要冒充当前人数**
    原来是「此刻没有正在上的课」+ 大字 9 人（上午的数据），自相矛盾。
    已改：无课时大字显示「— 本节无课」。

24. **基线样本不足时不给比率**
    只有 1 天数据时峰值就是当天值，算出永远 100%。样本 <3 天时 `rate=null`。

25. **手动采样（--force）抓的是「该教室第一节课」**
    `count_worker --force` 取课表第一条匹配的课，时间戳却写当前时刻。
    查询时时间窗口内找不到会退回按节次匹配（已加兜底），
    但**根治要让 worker 支持 `--period` 参数**（尚未做）。

### 训练类

26. **伪标签自训练无效**（已实测，见 0.5-C）。

27. **小数据集（<100 张）训 20 epoch 会过拟合**
    必须：低 epoch、小学习率、**且必须做 val 集回归对比**。

## 0.8 新会话 5 分钟接手清单

```bash
# 1) 服务状态（期望 4 个 active）
ssh <SSH_USER>@<SERVER_HOST> 'systemctl is-active reid-web camera-hub face-worker count-worker'

# 2) 今天有多少数据
curl -s "http://<SERVER_HOST>:8090/api/attendance?date=$(date +%F)" | head -c 300

# 3) 某间教室按当前课程取数
curl -s "http://<SERVER_HOST>:8090/api/attendance/live?room=明德楼312" | head -c 400

# 4) v3 聚合接口（页面实际用的）
curl -s "http://<SERVER_HOST>:8090/api/att/overview?grain=week" | head -c 400

# 5) 采集日志
ssh <SSH_USER>@<SERVER_HOST> 'tail -20 /opt/reid-web/data/attendance/sweep.log'
```

**动手前必须知道的五条**：

1. **不要换掉 `head_yolov8s_960.onnx`**，除非新模型 val 回归严格优于它
   （基准：15:00 那张 38 人的图）。
2. **改前端先确认改的是 v3**（`attendance-v3.js`），不是 `app.js` 的旧版。
3. **不要用 3x2 切图、不要用 `scale=1.0`、不要只认 `jsbh`**。
4. **`count_worker` 与 `attendance_sweep` 口径必须一致**（都走 `DualCounter`）。
5. **显示口径不能撒谎**：没分母叫「上座率」，样本不足不给比率，数据陈旧要标出来。

## 0.9 本地与服务器的同步方式

本地 `E:\DeepSeekHarness\score\jiankong` 已与服务器一致（2026-11-09 同步）。

**从服务器拉最新**（`server.py` 等 600 权限文件要 sudo 中转）：

```bash
# 普通文件
scp <SSH_USER>@<SERVER_HOST>:/opt/reid-web/server.py .
# 600 权限文件：先 sudo cp 到 /tmp 再拉
ssh <SSH_USER>@<SERVER_HOST> 'echo <sudo密码> | sudo -S cp /opt/reid-web/server.py /tmp/s.py && sudo chmod 644 /tmp/s.py'
scp <SSH_USER>@<SERVER_HOST>:/tmp/s.py ./server.py
```

**推回服务器**：

```bash
scp server.py <SSH_USER>@<SERVER_HOST>:/tmp/
ssh <SSH_USER>@<SERVER_HOST> 'echo <sudo密码> | sudo -S cp /tmp/server.py /opt/reid-web/ && sudo systemctl restart reid-web'
# 前端不需要重启，刷新即可
```

## 0.10 关键文件地图

```
server.py                        后端（3112 行，含 attendance / att / state 三套接口）
behavior.py / behavior_api.py    课堂行为评分（11-03 新增）
tools/count_lib.py               Counter / DualCounter / letterbox / zones / NMS
tools/count_worker.py            按课表抓拍的常驻服务
tools/attendance_sweep.py        全教室定时巡检（不依赖课表）+ --save-raw
tools/att_api.py                 v3 聚合接口（/api/att/*）
tools/att_db.py / att_state.py   出勤与状态的存储层
tools/states.py / state_features.py  听课状态判定规则
tools/state_worker.py            听课状态 worker
tools/capture_frames.py          帧采集（cron 每半点）
tools/sync_period_samples.py     时段采样同步
tools/prelabel_simple.py         用 count_lib 直接预标
tools/labels_to_yolo.py          点标注 → YOLO 框
tools/train_head_model.py        训练 + 自动导出 ONNX
tools/archive_attendance.py      每日 gzip 归档
tools/label_points.html          人工点标注页
web/assets/attendance-v3.js      ← #/attendance 实际在跑的前端
web/assets/attendance-state.js   ← #/engagement 听课状态前端
docs/服务器训练一页纸.md           在 GPU 服务器上跑训练的照抄版
docs/本教室标注操作流程.md         300 张标注的完整流程
docs/人头模型训练手册.md           训练全流程
reports/M0_decision.md            模型选型与配置演进依据（第 9 节是双配置仲裁）
```

---

**以下为原交接文档（教师身份识别主系统，仍然有效）**


## 一、这个项目是什么

山东师范大学教改项目（2018T13）的演示系统：基于课表、一卡通刷卡、教室监控、教师照片，做「教师身份识别 + 课堂教学行为判定」。

当前技术栈：

- 后端 `server.py`：纯 Python 标准库，跑在 master 的 **Python 3.6.9**
- 前端 `web/`：原生 JS，无构建
- 取流中枢 `camera_hub.py`：ffmpeg RTSP → MJPEG，跑在 master
- 人脸 worker `face_worker.py`：跑在 master 的 **/opt/face/python（3.11 + OpenCV 4.10）**

线上地址：**http://<SERVER_HOST>:8090**

| 服务 | 端口 | 代码/配置 | 说明 |
|---|---|---|---|
| `reid-web.service` | 8090 | `/opt/reid-web/server.py` | 页面 + 课表/刷卡/人脸 API + 融合判定 |
| `camera-hub.service` | 9800 | `/opt/camera_hub.py` + `/opt/cameras.json` | 72 路摄像头按需取流，支持三档画质 |
| `face-worker.service` | — | `/opt/reid-web/tools/face_worker.py` | 33 间教室人脸识别，单次识别 |

服务器：`ssh sdnu-root`（root@<SERVER_HOST>）或 `ssh sdnu`（<SSH_USER>，sudo 密码已知）。
三个服务都已 `enabled`，开机自启。

---

## 二、这一轮（2026-10-22）在做什么

项目书原本要求「多媒体使用日志 + 行人重识别 ReID + 一卡通」三方判定，但中控日志、PRLF 模型权重、完整课表都拿不到。经过确认，系统改为**更贴合当前数据条件的简化闭环**：

> **课表教师 T + 刷卡工号 C + 人脸识别 F，三方比对，不依赖多媒体日志。**

用户明确要求：

1. 人脸识别不要一直跑，**每节课识别成功一次就固定**；
2. 老师背对板书不是错误，系统应在整节课里等他回头再识别；
3. 前端**不要出现 A/B/C 教室分类**（那只是内部筛机位的叫法，不是系统概念）；
4. 不要求 100% 照搬项目书的「是否使用多媒体」流程；
5. 监控视频太模糊，新增「画质」设置，可切流畅 480P / 标清 720P / 高清 1080P。

---

## 三、已经完成了什么

### 1. 真实数据接入

| 数据 | 来源 | 现状 |
|---|---|---|
| 课表 | `电子班牌_课表信息表` | 真实接口，按天缓存 |
| 刷卡 | `学生行为分析系统_多媒体教室刷卡信息` | 真实接口，插卡/拔卡/持卡人/设备/时长 |
| 教师照片 | PostgreSQL 视图 `v_ykt_new_photo` | 67 位课表教师 67/67 有照片 |
| 摄像头 | 36 间教室 × 前后 = 72 路 | 71 路可用，3 间故障 |

- 课表接口单次约 14 秒、限频 20 次/秒；刷卡接口按日同步（当天数据白天经常为空）。
- 刷卡只给 `deviceid`，教室名是 `tools/build_device_map.py` 用「教师+时间」投票推断的；运行时保留 241 台高置信设备，低置信不展示教室名。
- 36 间改造教室中，**只有 13 间在本学期教务课表里有排课**；另外 20 间查不到课表（研究生/成教数据没接进来），只能做 1:N 人脸识别。

### 2. 人脸识别

- 模型：**YuNet 检测 + SFace 5 点对齐 + ArcFace w600k_r50（512 维）**，用 `cv2.dnn` 直接跑 ONNX，不依赖 onnxruntime/insightface。
- 底库：`data/face-db.json`，67 人；自检 67/67 top-1，异人最高 0.347。
- 覆盖：**33 间教室**（36 − 3 间摄像头故障）。
- 阈值：近/中距机位 **0.40**，远机位 **0.44**；最小人脸 36/30/24px（内部机位参数，不在页面展示）。
- 采样策略（**v2，2026-10-26 上线**，见坑 #37–#41）：
  - 有课表的课：**连续读流 10/14/18 秒（近/中/远）；次间隔 4 秒**，整节课持续扫，**抓到一次确定结果即固定**，无次数上限。
  - 每轮流程：连续读帧 → YuNet 检测 → **正脸门控**（5 点几何校验）→ 只对过门的框跑 ArcFace → **按相似度聚类选簇** → 簇内取 topk=6 帧特征平均 → 判定。
  - 无课表教室：7:00–21:00 每小时最多识别 **2 次**，每次间隔 300 秒（不变）。
  - 并发 6 间教室；OpenCV DNN 推理有全局锁，房间多时会自然降帧，不会爆。
- **关键实测（2026-10-26 第 3 节，连续采 120 秒 / 470 帧）**：
  - 崔春龙真脸：框 24–28px、检测分 **0.874–0.918**、单帧相似度 0.36–0.59；
  - 学生/误检：框 30–59px、检测分 **0.601–0.799**、相似度 0.03–0.13 → **检测分 0.85 是干净的分界线**；
  - 融合效果：单帧最好 0.589 → **best3/best5 平均 0.656/0.649**；全部 470 帧平均只因掺入劣质帧反而降到 0.415。
  - 结论：**识别率低不是阈值问题，是"读到旧帧 + 按面积选错脸"**；融合后 0.6+，0.44 阈值不用降。
- 状态写入：
  - `data/face-status.json`：各教室最新结果（新增 `scan`/`evidence`/`rejected` 字段，便于追原因）；
  - `data/face-events/YYYY-MM-DD.jsonl`：每节课一条事件（只在确定结果时写）；
  - `data/face-snaps/`：证据截图，保留最近 400 张（v2 起只在状态变化或 300 秒落一张）。
- 实测案例：2026-10-22 第 8 节教学四楼4230，课表蔡亮亮《班级组织与管理》，实拍连续指向**包丹丹**（0.42–0.62，蔡亮亮 0.04），投影内容也是包丹丹的《中外教育史》——人脸与课表不符；按新规则应判「代课」，需教务核实。
- 实测案例：2026-10-26 第 3 节教学4楼4230 陈莉《学前比较教育》，v1 前 29 次全是背影/侧脸（−0.026~0.042），第 31 次才蒙到 0.663；**同一时刻 v2 第一次尝试就 0.656 固定**。4211 崔春龙同理：v1 第 29 次 0.494，v2 第一次 0.607。

### 3. 联合判定（核心业务逻辑）

`server.py` 的 `fuse_status()` 把三路结果合成最终 `status`：

设 `T` = 课表教师，`C` = 本教室本时段刷卡工号，`F` = 人脸识别工号。

| 最终判定 | 条件 | 说明 |
|---|---|---|
| 正常上课 | `C=T ∧ F=T` | 刷卡、人脸、课表三者一致 |
| 正常上课（仅刷卡） | `C=T ∧ F未知` | 整节课没抓到可信人脸，按刷卡降级 |
| 正常上课（未刷卡） | `C缺失 ∧ F=T` | 人脸确认是课表教师，但没插卡 |
| 借卡上课 | `C≠T ∧ F=T` | 课表教师本人在讲台，用了别人的卡 |
| 代课 | `F≠T ∧ F有身份` | 讲台不是课表教师，无论刷谁的卡 |
| 待核实 | 无刷卡且无可信人脸；或 `C≠T ∧ F未知` | **不判缺课** |

**关键口径：`C=F` 不等于正常，必须 `C=F=T`。** 例如课表李四、张三代课、张三刷自己的卡且人脸也是张三，应判「代课」，不是正常。

- 原刷卡判定保留在 `cardStatus` 字段（正常/借卡/代课/未刷卡/无刷卡数据），仅作追溯。
- 不再输出「未使用多媒体」和「缺课」；这是主动取舍，不是漏做。

### 4. 前端

| 页面 | 变化 |
|---|---|
| 实时查询 `#/live` | 表格新增「刷卡 / 人脸」证据列；判定列显示融合结果；人脸浮层和卡片显示课表教师、讲台识别、刷卡人、最终判定 |
| 历史 `#/history` | 判定列改为融合结果 |
| 统计 `#/stats` | 环形图改为 6 类：正常、正常（未刷卡）、正常（仅刷卡）、借卡、代课、待核实 |
| 课表 `#/schedule` | 判定列同步 |
| 人脸 `#/face` | 人脸状态、事件、截图；显示识别次数与「已固定/已结束」 |
| 规则 `#/rules` | 已重写为上面 6 条联合规则 |
| 教学运行统计 `#/insight` | 新增（2026-10-26）：**顶部标签栏**第三个入口，**宏观统计**（不只人脸）。独立视觉层 `web/assets/insight.css`（`.fx-*` 前缀，不复用 panel/kpi/table/badge）。内容：深色概览条（课次/课程/教师/教室/学院/监控规模）、按周/月/学期切换、学院×时间课次热力矩阵（手写 SVG）、时间桶趋势（柱＝课次，线＝插卡教师占比）、学院课次排行（本科/研究生分色）、逐日运行明细、按学院汇总表、时间桶汇总表。接口 `/api/stats/school?grain=...`；课表缓存补齐 `/api/stats/sync?from=&to=`（后台线程、可查进度）。原 `/api/face/stats` 保留未用 |
| 核验记录 `#/verified` | 所有人脸核验成功记录；筛选：**学期 / 教学周（第1–18周）/ 年 / 学院 / 月份** / 结论 / 教室 / 日期 / 关键字；导出 CSV 与当前筛选一致，列含 日期·年·教学周·月份·学期·学院·教室·课程·课表教师·讲台识别·相似度·结论。接口 `/api/face/verified`、`/api/face/verified.csv`（参数 `semester` `week` `year` `college` `month` `state` `room` `dates`）。学院由 工号→课表 yxmc 映射（`teacher_college_map()`，带 5 分钟缓存）；教学周按 `SEMESTER_ANCHOR` 起算（`2026-2027-1 = 2026-08-31`）|

### 5. 监控画质

- 顶栏新增「画质」下拉，localStorage 持久化；**只影响实时视频（MJPEG）**，不影响首页/截图墙抓拍。
- 三档：

| 档位 | 来源 | 输出 |
|---|---|---|
| 流畅 480P | 子码流 subtype=1 | 586×480 |
| 标清 720P | 主码流 subtype=0 | 1280×720 |
| 高清 1080P | 主码流 subtype=0 | 1920×1080 |

- 中枢接口：`/stream/<id>?quality=low|medium|high`、`/snap/<id>.jpg?quality=...`；变体内部 key 是 `教室@high`，`server.py /api/streams` 会过滤 `@`，不要把变体当教室。
- 高清单路约 300KB/帧、6fps；多路同时开高清会明显增加带宽/CPU。

---

## 四、当前卡在哪（数据/模型缺口，不是代码问题）

1. **20 间教室没有课表**：只有 13 间有本学期排课；其余 20 间实拍到在上课，但教务接口零记录（研究生/成教）。→ 只能 1:N，无法 1:1 核验课表教师。
2. **教师底库只有 67 人**：课表教师全覆盖，但代课老师、其他学院教师不在底库时会显示「人脸未识别」。→ 需要扩到全校教师照片。
3. **没有中控开关机日志**：所以不判「缺课」、不输出「未使用多媒体」；这是按用户要求主动放弃的分支。
4. **刷卡接口按日同步**：当天白天经常没有数据，判定会退化为「仅刷卡 / 待核实」。
5. **读卡设备覆盖约一半**：约 55% 的课当天没有刷卡记录。
6. **设备→教室映射靠投票**：241 台高置信，低票数不显示教室名；要精确需多媒体平台设备台账。
7. **3 间摄像头故障**：厚德楼102（离线）、厚德楼106（画面全灰）、明德楼312（镜头对窗/天花板）。
8. **原项目书 PRLF ReID 未复现**：项目文件里只有算法描述和流程图，没有 PRLF 权重与 SDNU2019 数据集；当前用人脸识别替代。老师整节课不回头时仍可能抓不到脸。
9. **单次识别不跟踪换人**：一节课内如果中途换老师，系统不会重新识别；这是“识别一次即固定”的代价。
10. **历史日期没有人脸证据**：按新口径大量显示「仅刷卡 / 待核实」，不是判定失败；只有接入人脸后的当天数据才有完整融合结果。
11. **没有权限/审计**：页面没有登录、角色、操作审计；人脸照片属于个人信息，正式上线需补。
12. **技术栈不同**：项目书是 C#/.NET/SQL Server，当前是 Python/原生 JS；若验收要求原栈需说明。

---

## 五、下一步计划（按优先级）

1. **验证下一节真实课堂**：观察 `#/live` 是否在整节课内抓到一次正脸，并按 T/C/F 输出正常/借卡/代课/仅刷卡/待核实；重点检查 4230 这类“课表与实际授课人不一致”的教室。
2. **扩教师底库到全校**：重跑 `fetch_teacher_photos.py` + `build_face_db.py`；底库扩容后用异人最高分重新标阈值。
3. **补 20 间教室课表**（研究生院/继续教育学院），重跑 `build_teacher_roster.py`、`build_face_db.py`。
4. **要设备台账**（设备号 ↔ 教室），替换投票推断的 `data/device-rooms.json`。
5. **要中控日志/实时刷卡**：如果以后要做「缺课」和「未使用多媒体」，这是前置条件；不做则维持「待核实」。
6. **复标远机位/可靠性**：远机位正脸 26–27px，建议有课时复测；必要时加人体/存在性检测。
7. **修 3 间故障摄像头**（现场）。
8. **工程化**：`git init`、密钥外置（server.py 两个 secretKey、cameras.json 密码、PG 密码）、加登录/审计、服务监控告警。
9. **可选**：如果拿到 PRLF 权重和 SDNU2019 数据集，可在同一单次识别接口后替换人脸模型；否则明确“人脸识别替代”口径。

---

## 六、踩过的坑（绝对不要再踩）

### 接口类

1. 刷卡接口按时间过滤**必须带** `"format":"to_timestamp(sktzsj,'YYYY-MM-DD HH24:MI:SS')"`（字段名写进 format），否则 PostgreSQL 报 `timestamp >= character varying`。
2. 课表/刷卡接口限频 20 次/秒；课表单页 1000 条、全天约 3 页、单次约 14 秒。不要全量拉，带教室/时间过滤。
3. `sqskjgm`：1=插卡成功、**0=拔卡正常**、255=异常。不要把 0 当失败。
4. `iccardjlid` 是「姓名(工号)」，**部分老卡只有姓名没有工号**；匹配教师先用工号，工号缺失退化到姓名。
5. 刷卡接口**当天数据不实时**，上午查可能最新只到前一天 22:30；当天显示「待核实/仅刷卡」是正常的。

### 环境/部署类

6. master 系统 Python 是 **3.6.9**：没有 `datetime.fromisoformat`、没有 pip/distutils。`server.py`/`camera_hub.py` 必须用 3.6 兼容写法；统一 `parse_dt()`。
7. 不要动系统 Python。人脸 worker 用 `/opt/face/python`（python-build-standalone 3.11.17 + numpy 1.26.4 + opencv-python-headless 4.10.0.84）。
8. 服务器 pip 直连 pypi 会卡：wheel 在本机下载后 `scp`，用 `--no-index --find-links` 安装。
9. 服务器 rsync 很老，**不支持 `--info=NAME`**；部署一律 `scp`。
10. 本机 OpenCV 在 `/Users/apple/.workbuddy/binaries/python/envs/default`，用 4.10.0.84；5.0 移除了 `CascadeClassifier`。
11. 模型/照片不要放 `/tmp`（重启会丢）：放 `data/models/`、`data/teacher-photos/`。
12. 部署要分清四个目标：
    - `server.py` / `web/**` → `/opt/reid-web/`，`systemctl restart reid-web`
    - `tools/face_worker.py` → `/opt/reid-web/tools/`，`systemctl restart face-worker`
    - `tools/camera_hub.py` → `/opt/camera_hub.py`，`systemctl restart camera-hub`
    - `data/face-db.json` / 模型 / 照片只在底库更新时传

### 数据/业务类

13. 教室名：Excel 写「教学4楼」，教务写「教学四楼」；**36 间里只有 13 间有课表**，查不到不一定是 bug。
14. 刷卡 `deviceid` 没有教室名；投票映射**必须过滤低置信**（<2 票或最高票<50%），否则教室名张冠李戴。
15. **「缺课」不要用回**：没刷卡可能没开多媒体、没插卡、没人脸。当前口径是「待核实」或「正常上课（仅刷卡）」，不判缺课。
16. 后摄像头朝讲台：教师板书时是背影；必须整节课低频等待正脸，不要识别一次失败就下结论。
17. `/snap/<id>.jpg` 在无人观看时可能返回旧帧；做分析直接走 RTSP，别信 `/snap` 时间戳。
18. 正德楼108 讲台区 62px「人脸」是投影幕里的视频人脸，误检；筛教室时注意。
19. 崇德楼218/324、正德楼104 等不在本学期课表里，但教室在用；教室清单以 `data/classrooms.json` 为准。

### 人脸识别类


20. ArcFace 用 `cv2.dnn.readNetFromONNX` 直接跑，**不需要 onnxruntime/insightface**；模型在 `data/models/`（w600k_r50 166MB）。
21. 实拍必须用后摄像头 **1080p 主码流 subtype=0**；YuNet → SFace `alignCrop` → ArcFace。
22. 阈值：近/中距 **0.40**、远 **0.44**；最小人脸 36/30/24px；底库异人最高 0.347。扩库后必须复标。
23. 教师照片视图只允许校内服务器访问，本机拉取要先建隧道：
    `ssh -f -N -L 15432:<DB_HOST>:5432 sdnu`
    凭据用环境变量 `PGPASSWORD`、`YKT_PGHOST/PGPORT/PGUSER/PGDATABASE`，**不要写进代码/日志**。
24. worker 状态里 `face-status.json` 的 `snap` 会沿用最近一次截图，属正常。
25. 33 间并发 6 路拉流，实测 CPU 约 130–180%、RSS 0.9–1.5GB；OpenCV DNN 有全局锁，不要盲目加 workers。

### 联合判定类（这一轮新增，最重要）

26. **`C = F` 不等于正常**：必须 `C = F = T`。`C = F ≠ T` 是代课。
27. **「正常上课（仅刷卡）」是降级**：整节课没抓到可信人脸，按刷卡判正常，但标注人脸未确认；不要把它说成“人脸核验通过”。
28. **「待核实」不是缺课**：无刷卡且无人脸、或刷卡人不是课表教师且人脸未确认，都落到待核实。
29. **历史日期没有人脸**：按新口径会大量显示「仅刷卡 / 待核实」，不要当成 bug；只有接入人脸后的当天数据才有完整融合结果。
30. **前端不要出现 A/B/C 教室分类**：A/B/C 只是内部筛摄像头的机位评估叫法，页面/API 都不能展示。worker 内部用 `near/mid/far` 配置参数，但状态不返回分类字段。
31. **不要恢复持续识别**：用户明确要求“识别成一次就固定”。有课表的课整节课每 30 秒等一次正脸，抓到即停；无课表教室每小时最多 2 次。
32. **一节课内换人不跟踪**：单次识别固定后不会重新识别；这是主动取舍，不要当成 bug 修。

### 画质类

33. `camera_hub.py` 画质参数：`?quality=low|medium|high`，默认 low；low 子码流 480P，medium/high 主码流 720P/1080P。
34. 画质变体内部 key 是 `教室@high`；`server.py /api/streams` 会过滤 `@`，不要让变体出现在教室列表。
35. 前端画质存 localStorage，只影响实时视频；高清 1080P 单路约 300KB/帧、6fps，多路会明显增加负载。
36. 改 `camera_hub.py` 后必须 `scp` 到 `/opt/camera_hub.py` 并 `systemctl restart camera-hub`；改 `server.py` 后 `systemctl restart reid-web`。

### 采样 v2 类（2026-10-26 上线，最容易被"优化"回旧逻辑）

37. **RTSP 缓冲会返回旧帧，这是识别率低的第一主因**：旧版"读 3 秒 → 停 30 秒再读"，实测**相隔 42 秒的两张证据截图 md5 完全相同**（`be9f358…` 出现 3 次）。也就是说"第 21 次识别"可能还在看十几分钟前的画面。**必须连续读流**（v2 每次扫 10/14/18 秒，间隔 4 秒），并在 `_open()` 里设 `CAP_PROP_BUFFERSIZE=1`、起手丢弃 5 帧。
38. **`pick_face()` 按「面积×检测分」选脸是错的**：远机位教室里学生的框比讲台教师大，旧逻辑会一直抓学生。实测同一教室：教师真脸 24–28px / 检测分 0.87–0.92；学生与误检 30–59px / 检测分 0.60–0.80。v2 改成「过门控 → 只跟课表教师算 1:1 相似度 → 聚类选簇」，**不要改回最大面积**。
39. **必须多帧融合**：单帧最好 0.589，best3/best5 平均 **0.656/0.649**。但**不能把不同人的帧一起平均**（会糊出假身份），所以先按余弦 ≥0.45 聚类，只在成员最多的簇里取 topk=6。也别用"全部帧平均"，掺进劣质帧反而掉到 0.415。
40. **正脸门控（`frontal_ok`）不能删**：用 YuNet 的 5 点算 eye_dx/eye_dy/nose_off/mouth_dy，把后脑勺、侧脸、误检在采样阶段丢掉。这样"第 N 次"才是有意义的次数，证据截图里也不会再出现后脑勺。
41. **旧版 `unidentified` 一律写"人脸不在教师底库中"是错的**：绝大多数是背影/侧脸/太小。v2 已按「过门数=0」区分为「未检出可用正脸」与「检出但分数低，不在底库或质量不足」。
42. **旧版 `last_event[key]` 从不赋值**（只写了 `key + ":snap"`），导致 `changed` 永远为真、每轮都落一张截图，400 张上限很快把 0.403 这种好证据挤掉。v2 已修（状态变化或 300 秒才落一张）。
43. v2 调试：`/opt/reid-web/tools/face_worker_v2.py` 可先用独立 root 跑，不碰线上状态：
    ```bash
    mkdir -p /tmp/v2test/data && cd /tmp/v2test/data && \
      ln -s /opt/reid-web/data/{models,face-db.json,classrooms.json,back-camera-ranking.json,faces_zone.json,device-rooms.json} . && \
      ln -s /opt/reid-web/data/cache cache
    /opt/face/python/bin/python3 tools/face_worker_v2.py --root /tmp/v2test --cameras /opt/cameras.json --once
    ```
44. 基准/实验脚本（本机跑，用 `.workbuddy` 的 python）：`tools/bench_face.py`（对已存截图做门控、ROI 放大、多帧平均对比）；`tools/exp_scan.py`（**在 master 上**用 `/opt/face/python/bin/python3` 跑，实测 RTSP 陈旧度与连续采样得分分布）。
45. v2 上线后 `final=True` 的教室不会重扫（`load_previous` 恢复），所以**重启 worker 后当前这节课不会重新识别**——这是符合「识别一次即固定」的，不是 bug。要复测就等下一节课，或临时删掉 `data/face-status.json` 里对应记录的 `final`。

---

## 七、关键文件地图

```
server.py                      后端：静态页 + 课表/刷卡代理 + 缓存 + 融合判定 fuse_status + 人脸 API
web/index.html                 页面骨架 + 顶栏画质下拉
web/assets/app.js              全部前端逻辑（hash 路由、实时/历史/统计/人脸/规则、画质设置）
web/assets/style.css           样式（含人脸卡片、画质选择器）
tools/camera_hub.py            取流中枢（/opt，支持 low/medium/high）
tools/face_worker.py           人脸 worker（v2：连续读流 + 正脸门控 + 多帧融合，单次识别）
tools/face_worker.v1.py.bak    v2 之前的原始 worker（要回滚就它）
tools/bench_face.py            截图级基准：门控 / ROI 放大 / 多帧平均对比（本机跑）
tools/exp_scan.py              线上实测：RTSP 陈旧度 + 连续采样得分分布（master 上跑）
tools/fetch_teacher_photos.py  一卡通照片视图 → data/teacher-photos/
tools/build_face_db.py         证件照 → ArcFace 特征库 data/face-db.json
tools/build_device_map.py      刷卡设备→教室 投票推断 → data/device-rooms.json
tools/build_classrooms.py      Excel → data/classrooms.json
tools/probe_cameras.py         摄像头批量验证（RTSP Digest）
tools/build_camera_report.py   机位评估报告 → docs/后摄像头机位评估.html
tools/build_teacher_roster.py  教师名单 → 本学期改造教室任课教师名单.xlsx
data/classrooms.json           36 间教室清单（唯一可信来源，含 apiName）
data/device-rooms.json         设备→教室推断映射（含票数，运行时过滤低置信）
data/cameras.json              72 路摄像头配置（含密码，勿外传）
data/teacher-photos/           67 位教师证件照 + manifest.json
data/face-db.json              67 人 ArcFace 512 维特征库
data/face-status.json          worker 写的各教室最新状态（含 attempts/final）
data/face-events/              识别事件按天 JSONL
data/face-snaps/               识别截图证据（保留最近 400 张）
data/models/                   YuNet / SFace align / ArcFace ONNX
data/cache/                    按天缓存 schedule-*.json / cards-*.json
data/face-events/              人脸事件按天 JSONL（核验成功记录的唯一来源；`#/verified` 汇总之）
                              注：`/api/face/stats` 接口保留但前端页面已撤（2026-10-26 用户要求）
docs/数据真实性说明.md          逐字段标注哪些真哪些假（对外解释用，必读）
docs/后摄像头机位评估.html      机位分级报告（内部叫法，页面不展示）
```

---

## 八、快速自检命令

```bash
# 服务状态
ssh sdnu-root 'systemctl status reid-web camera-hub face-worker --no-pager'
ssh sdnu-root 'journalctl -u face-worker -n 50 --no-pager'

# 线上健康
curl http://<SERVER_HOST>:8090/api/health
curl http://<SERVER_HOST>:9800/health | head -c 400

# 人脸最新状态
curl http://<SERVER_HOST>:8090/api/face/status | head -c 1000

# 融合判定（历史日期没有现场人脸，会出现大量待核实/仅刷卡）
curl "http://<SERVER_HOST>:8090/api/schedule?date=2026-10-21" | head -c 800

# 画质三档（看文件尺寸）
curl -o /tmp/low.jpg  "http://<SERVER_HOST>:9800/snap/教学4楼4230.jpg?quality=low"
curl -o /tmp/high.jpg "http://<SERVER_HOST>:9800/snap/教学4楼4230.jpg?quality=high"
file /tmp/low.jpg /tmp/high.jpg

# 单轮调试人脸（本地）
python3 tools/face_worker.py --root . --cameras data/cameras.json \
  --rooms 教学4楼4230 --once

# 重建人脸底库（先建 PG 隧道）
ssh -f -N -L 15432:<DB_HOST>:5432 sdnu
PGPASSWORD='...' python3 tools/fetch_teacher_photos.py
python3 tools/build_face_db.py
```

---

## 九、新会话接手顺序（前 10 分钟）

1. 读这份 HANDOFF + `README.md` + `docs/数据真实性说明.md`。
2. `ssh sdnu-root 'systemctl is-active reid-web camera-hub face-worker'`，三个都应为 active。
3. `curl http://<SERVER_HOST>:8090/api/health`，确认 `face.updatedAt` 是最近时间。
4. 打开 `http://<SERVER_HOST>:8090/#/live` 和 `#/face`，看当前教室、人脸状态、判定列是否正常。
5. 如果 worker 停止：`systemctl restart face-worker`；看日志确认“监控教室 33 间 · 单次识别（每 30s 等待正脸，抓到即停）”。
6. 不要改判定口径（`C=F=T` 才算正常）；不要恢复持续识别；不要在前端加 A/B/C 分类；不要把“待核实”写成“缺课”。
7. 部署前先 `md5` 对比本地/远端；改 `server.py` 重启 `reid-web`，改 worker 重启 `face-worker`，改 hub 重启 `camera-hub`。
8. 需要 PostgreSQL 照片时先建 SSH 隧道；密码只放环境变量。

46. **不要把台下学生认成老师（2026-10-26 事故，已修）**：曾出现 4211 把过道学生认成吴秀圆(0.456)、崇德楼107 把最后一排学生认成高志伟(0.441)。实测证据见图 `docs/face-evidence/2026-10-26/`。四道闸门，缺一不可：
    - **开课后 5 分钟才开始识别**（`class_delay_min`）：课前与刚开课时学生在陆续进场、老师还没进入讲课状态，是误判高发段。窗口改为 `[开始+5min, 结束-1min]`。
    - **底部排除带**（`bottom_reject=0.68`）：脸中心落在画面下 32% 的，一律当前排学生丢弃。
    - **讲台区门控**（`data/podium-zone.json`）：用 ≥0.55 的高置信命中自动学出讲台锚点，之后只在该区域内取脸；锚点很宽（rx≈0.30）因为老师会在讲台一带走动（实测同一节课 x 从 0.05 到 0.37）。连续 4 次"只因为出框而没样本"会自动放开锚点重学。
    - **多次一致确认**（`confirm_attempts=2`，没锚点时 3 次）：同一身份要在多次独立扫描里都命中且位置漂移 <8%，才算确定；否则保持「待确认」继续等。一次性命中不落地。
47. **阈值是按融合后的分数重新标定的**：near/mid **0.45**、far **0.50**（原来 0.40/0.44）。融合会把分数整体抬高约 0.08–0.12，旧阈值正好落在学生噪声带里。实测：真老师 0.556–0.594；误判学生 0.441–0.473。**讲台锚点已标定的教室自动放宽 0.04**（能放心降阈值，是因为取脸范围已经被约束住）。
48. **选簇改成"在场帧数最多"**（`ckey` 用 `len(members)` 优先），不再用"最像课表教师"。按相似度选簇等于专门挑最像的学生，是误判的放大器。
49. **`load_previous` 会把站不住的旧结论作废**：重启时若历史 `match` 的分数低于当前阈值，只保留展示、不当作已固定，重新识别。改阈值后不用手工清状态。
50. 空的检测结果要返回 **6 元组**（`state, match, scheduled, score, sched_score, info`），别保留旧的 8 元组写法，会 `ValueError: too many values to unpack`。
