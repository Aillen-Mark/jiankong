# 课堂出勤数据契约（定稿）

> 适用范围：`data/attendance/YYYY-MM-DD.jsonl`、`data/attendance-snaps/`、`data/attendance-status.json`
> 写入方：`tools/count_worker.py`（count-worker 常驻服务）
> 读取方：`server.py` 的 `/api/attendance*`、前端 `#/attendance` 页、`tools/attendance_daily_check.py`、评测脚本
> 状态：**定稿。字段名从本文件生效起不再改名、不再改语义。** 只允许新增可选字段（规则见第七节）。

---

## 一、一句话

**一节课一行，一行就是这节课到课人数的唯一事实来源。**
拿不到画面时写的是"没拿到"（`present: null`），**不是"0 人"**。

---

## 二、文件与写入方式

| 项 | 规定 |
|---|---|
| 路径 | `data/attendance/YYYY-MM-DD.jsonl`（按**上课那天**的日期切文件，不是抓拍时刻的日期） |
| 编码 | UTF-8，无 BOM |
| 格式 | JSON Lines：一行一个完整 JSON 对象，行间 `\n`，文件末尾保留换行 |
| 去重键 | `(date, room, period)` —— 同一间教室同一节次**只会有一条** |
| 写入方式 | 读入全部行 → 判重 → 追加 → 写 `*.jsonl.tmp` → `os.replace` 原子替换 |
| 半行保护 | 解析失败的行在重写时被丢弃并记日志（进程被 kill -9 时的残留不会污染后续解析） |
| 幂等 | 服务启动时读当天文件建已写集合，重启不会重复写同一个 `(date, room, period)` |
| 谁可修改 | 只有 count_worker 追加；**人工修正不改原行**，写 `corrected` 字段（见第六节） |

日期口径示例：`2026-11-10 10:10` 的课，记录落在 `data/attendance/2026-11-10.jsonl`，
`date` 字段也是 `2026-11-10`（不是抓拍时刻零点之后的日期）。

---

## 三、`status` 状态机

| status | 含义 | `present` | 会不会有截图 | 出现条件 |
|---|---|---|---|---|
| `ok` | 计数成功 | **整数**（三帧中位数） | 有 | RTSP 或中枢取到 ≥1 张画面，且模型跑通 |
| `no_frame` | 取流失败 | **必须 `null`** | 无 | RTSP 开了但读不到帧，且中枢降级也没给到画面 |
| `no_camera` | 没有可用的摄像头 | **必须 `null`** | 无 | 教室不在 36 间清单 / `data/cameras.json` 无前摄 / 在 `data/camera-faults.json` 故障清单 |
| `model_error` | 模型或推理异常 | **必须 `null`** | 可能无 | 模型加载失败、单帧推理抛异常 |
| `stale` | 画面不是实时的 | **必须 `null`** | 有（原图留证） | 抓到的多张画面字节完全相同（中枢返回缓存旧帧 / 摄像头画面冻结） |

**红线**：`no_frame` / `no_camera` / `model_error` / `stale` 一律 `present: null`、`counts: []`。
把这几种情况写成 `present: 0`，等于凭空宣布"这间教室没人来"，下游会直接当缺勤处理。
**没有数据 ≠ 人数为 0**，这是本契约最重要的一条。

---

## 四、字段表（一行一个对象）

| 字段 | 类型 | 取值 / 格式 | 谁写入 | 可否为空 | 含义 |
|---|---|---|---|---|---|
| `date` | string | `YYYY-MM-DD` | worker | 否 | 上课日期（文件按它切分） |
| `period` | string | 教务 `jc`，如 `"3"`、`"10"` | worker | 是（`""`，仅 `--room` 强制调试时） | 节次。字符串而非整数：教务有 `"10"`，也允许将来出现 `"3-4"` 这类连堂课写法 |
| `start` | string | `YYYY-MM-DD HH:MM:SS` | worker | 是（`""`） | 课程开始时间（教务 `kssj`） |
| `room` | string | 教室名，如 `教学4楼4230` | worker | 否 | 教室名，取 `data/classrooms.json` 的 `name`（Excel 口径） |
| `camera` | string | 同 `room` | worker | 否 | 实际取流的摄像头 id。前摄 id 就是教室名（实测前摄**没有** `·前` 后缀），后摄才是 `教室名·后` |
| `courseId` | string | 教务 `kch`，缺失退 `id` | worker | 是（`""`） | 课程号 |
| `courseName` | string | 如 `习近平新时代中国特色社会主义思想概论` | worker | 是（`""`） | 课程名 |
| `teacherId` | string | 教务 `jgh` | worker | 是（`""`） | 课表教师工号 |
| `teacherName` | string | 教务 `xm` | worker | 是（`""`，教务侧本来就常缺） | 课表教师姓名 |
| `college` | string | 教务 `yxmc` | worker | 是（`""`） | 开课学院 |
| `jxbjh` | string | 教务 `jxbjh` | worker | 是（`""`） | 教学班级号 |
| `bjh` | array\<string\> | `["2025210009", ...]` | worker | 是（`[]`） | 行政班号列表（教务 `bjh` 逗号分隔切开） |
| `status` | string | 见第三节 | worker | 否 | 本次抓拍的结果状态 |
| `source` | string | `rtsp` \| `hub` | worker | 否 | 画面来源：`rtsp`=直连摄像头主码流，`hub`=取流中枢 `/snap` 降级 |
| `present` | int \| null | 0..N | worker | **是，非 `ok` 时必须 null** | 到课人数（三帧中位数） |
| `counts` | array\<int\> | 如 `[41,42,43]` | worker | 是（`[]`） | 三帧各自的计数，供人工判断抖不抖 |
| `confidence` | float | 0..1，保留 3 位 | worker | 否（非 `ok` 记 `0.0`） | 置信度 = 三帧一致性 × 检测质量（见第五节） |
| `seats` | object \| null | `{"total": int\|null, "occupied": int\|null}` | worker | 是（`null`） | 座位数与上座人数。`total` 只来自 `data/seat-counts.json`，**没有标定文件就写 `null`，不许按教室大小猜** |
| `zonesUsed` | bool | `true`/`false` | worker | 否 | 本次是否用 `data/seat-zones.json` 的座位区做了过滤 |
| `snap` | string \| null | `教学4楼4230_20261110_3.jpg` | worker | 是 | `data/attendance-snaps/` 下的文件名（不是全路径，也不是 URL） |
| `model` | string | `yolox_s-640-2x2@0.35`（也见 `yolov8n_coco-640-3x2@0.20`） | worker | 否 | 模型标识：`<模型名>-<输入边长>-<切图网格>@<conf>`。换模型/换阈值必须体现在这里，否则回看历史数据时分不清是哪套参数算的 |
| `algoVersion` | string | 当前 `v1` | worker | 否 | 采样/判读算法的版本号。改采样逻辑或改 `present` 的算法时递增 |
| `createdAt` | string | `YYYY-MM-DD HH:MM:SS` | worker | 否 | 本行写入时间（抓拍动作的时刻） |
| `corrected` | object \| null | 见第六节 | 人工/后台 | 是（`null`） | 人工修正记录 |

### 附加字段（可选，读取方必须容忍缺失）

| 字段 | 类型 | 何时出现 | 含义 |
|---|---|---|---|
| `err` | string | 非 `ok` 时 | 失败原因（≤200 字），如 `rtsp_open_failed` |
| `dupFrames` | bool | `status=stale` 时 | 抓到的多张画面字节完全相同 |
| `frameMd5` | string | `status=stale` 时 | 重复帧的 md5 前 12 位，方便排查"是不是中枢缓存的旧帧" |

---

## 五、`present`、`counts`、`confidence` 的算法

1. 抓 **3 张**画面：起手丢 5 帧（RTSP 缓冲里是开流前的旧画面），然后每张间隔 5 秒。
2. 每张跑一次计数，得到 `counts = [c1, c2, c3]`。
3. `present = median(counts)`（3 个值时就是中间那个）。
4. `snap` 存的是**中位数那一张**：画框的证据图和 `present` 是同一张，不会出现"图上框了 40 个、记录写 42"。
5. `confidence = (1 - (max(counts)-min(counts)) / max(present,1)) × 平均检测分`，截断到 `[0,1]`。
   - 三帧 `[41,42,43]` → 一致性 0.976；
   - 三帧 `[0,30,31]` → 一致性 0.03，等于明确告诉下游"这条别信"。

`present` 是**画面里的人数**，不是名单人数，也不是"应到人数"。上座率 = `present / seats.total`，
分母没有标定时不要算上座率，直接显示"—"。

---

## 六、人工修正（`corrected`）

```json
{"present": 40, "by": "张三", "at": "2026-11-10 15:02:11", "orig": 42}
```

- **不改原行的 `present`/`counts`**：原始观测是最宝贵的证据（模型错在哪比"正确答案"更有价值），
  所以修正写在 `corrected` 里，`present` 保留模型原始输出。
- `orig` 必须等于原 `present`，用来发现"被改过两次"的冲突。
- 读取方的口径：**展示与统计用 `corrected.present`，存在则优先**；原始值留给评测与复盘。
- `by` 写操作人（工号或姓名），`at` 写操作时间。修正只能由带审计的接口写入，不允许手工改 jsonl。

---

## 七、新增字段的兼容规则（强制）

1. **只能加，不能改**：字段名与既有语义永久冻结。要换口径就加新字段（如 `present_v2`）并升 `algoVersion`。
2. **新字段必须可缺省**：读取方遇到不认识/缺失的字段一律忽略并使用默认值，不许因为多一个字段就崩。
   已知历史行的字段集合 = 本文件第四节；任何新增字段都在"附加字段"里登记。
3. **不许把"空"编码成"0"**：新增数值字段不知道就写 `null`，不要写 0 或 -1。
4. **不许改去重键**：`(date, room, period)` 是幂等的基础，改了会让历史数据重复计入。
5. **状态值只能追加**：`status` 新增取值必须同时更新第三节与本文件的读取方；老读取方遇到未知状态
   应按"不可用"处理（等同 `no_frame`），绝不当成 `ok`。
6. 修改本文件必须同步改 `tools/count_worker.py` 的 `build_record()` 与文档版本号（见文件头"状态"）。

---

## 八、完整示例

### 8.1 正常

```json
{"date":"2026-11-10","period":"3","start":"2026-11-10 10:10:00","room":"教学4楼4230","camera":"教学4楼4230","courseId":"020000025","courseName":"习近平新时代中国特色社会主义思想概论","teacherId":"W02W09","teacherName":"张老师","college":"公共管理学院（MPA教育中心）","jxbjh":"556FD0B920B68B6DE0630100007F44D4","bjh":["2025000001","2025000002"],"status":"ok","source":"rtsp","present":42,"counts":[41,42,43],"confidence":0.86,"seats":{"total":120,"occupied":42},"zonesUsed":true,"snap":"教学4楼4230_20261110_3.jpg","model":"yolox_s-640-2x2@0.35","algoVersion":"v1","createdAt":"2026-11-10 10:12:31","corrected":null}
```

### 8.2 取流失败（**注意 `present` 是 null，不是 0**）

```json
{"date":"2026-11-10","period":"3","start":"2026-11-10 10:10:00","room":"厚德楼103","camera":"厚德楼103","courseId":"020000025","courseName":"高等数学","teacherId":"W02113","teacherName":"李老师","college":"数学与统计学院","jxbjh":"","bjh":[],"status":"no_frame","source":"rtsp","present":null,"counts":[],"confidence":0.0,"seats":null,"zonesUsed":false,"snap":null,"model":"yolox_s-640-2x2@0.35","algoVersion":"v1","createdAt":"2026-11-10 10:12:32","corrected":null,"err":"rtsp_open_failed"}
```

### 8.3 旧帧

```json
{"date":"2026-11-10","period":"5","start":"2026-11-10 14:00:00","room":"崇德楼114","camera":"崇德楼114","courseId":"020000031","courseName":"大学物理","teacherId":"W03455","teacherName":"王老师","college":"物理与电子科学学院","jxbjh":"","bjh":[],"status":"stale","source":"hub","present":null,"counts":[],"confidence":0.0,"seats":null,"zonesUsed":false,"snap":"崇德楼114_20261110_5.jpg","model":"yolox_s-640-2x2@0.35","algoVersion":"v1","createdAt":"2026-11-10 14:02:10","corrected":null,"err":"3 张画面完全相同（中枢缓存旧帧或摄像头冻结）","dupFrames":true,"frameMd5":"be53a9fe56c1"}
```

### 8.4 修正后

```json
{"date":"2026-11-10","period":"3","start":"2026-11-10 10:10:00","room":"教学4楼4230","camera":"教学4楼4230","courseId":"020000025","courseName":"习近平新时代中国特色社会主义思想概论","teacherId":"W02W09","teacherName":"张老师","college":"公共管理学院（MPA教育中心）","jxbjh":"556FD0B920B68B6DE0630100007F44D4","bjh":["2025000001"],"status":"ok","source":"rtsp","present":42,"counts":[41,42,43],"confidence":0.86,"seats":{"total":120,"occupied":42},"zonesUsed":true,"snap":"教学4楼4230_20261110_3.jpg","model":"yolox_s-640-2x2@0.35","algoVersion":"v1","createdAt":"2026-11-10 10:12:31","corrected":{"present":40,"by":"张三","at":"2026-11-10 15:02:11","orig":42}}
```

---

## 九、下游消费口径（写给 server.py / 前端 / 统计脚本）

1. **分母**：当天"应抓拍课次" = 课表里能落到 36 间改造教室的 `(教室, 节次)` 唯一组合。
   教务课表其余几百间教室本服务不管，不能计入分母（否则覆盖率永远是 3%）。
2. **成功率**：`ok / 应抓拍`。低于 90% 先修链路，不要先怀疑模型。
3. **缺课判定不要用 `present`**：本契约只提供"画面里有多少人"，是否缺勤要结合名单与刷卡，
   且 `present: null` 的行**不参与**任何人数统计（跳过，不是按 0 计）。
4. **合班/排课冲突**：同一教室同一节次排了多门课时，jsonl 只有一条（去重键决定），
   统计按"节次"计一次；课程维度的汇总请从课表侧 join，不要从 jsonl 展开。
5. **`room` 是 Excel 口径**（`教学4楼4230`），与教务 `jsbh`（`教学四楼4230`）不同；
   对接教务数据时用 `norm_room`（`tools/count_worker.py`）做归一化，别自己写替换。
6. **`snap` 是文件名**：完整访问路径是 `data/attendance-snaps/<snap>`，
   对外 URL 由 server.py 决定（如 `/api/attendance/snap/<snap>`），jsonl 里不写 URL。

---

## 十、相关文件

| 文件 | 作用 | 谁维护 |
|---|---|---|
| `data/attendance/YYYY-MM-DD.jsonl` | 本契约的数据本体 | count-worker 追加写 |
| `data/attendance-snaps/{教室}_{YYYYMMDD}_{节次}.jpg` | 画框证据图（`ok`/`stale` 有） | count-worker 写；人工可看不可改 |
| `data/attendance-status.json` | 心跳：`{"updatedAt","worker":{...},"rooms":{...}}`，供页面/巡检看服务活着 | count-worker 原子写 |
| `data/seat-zones.json` | 座位区多边形 `{"教室名":[[[x,y],...]]}`（key 无 `·前`） | 人工标定 |
| `data/seat-counts.json`（可选） | 座位数 `{"教室名": 120}`，供 `seats.total` | 人工标定 |
| `data/camera-faults.json`（可选） | 已知坏掉的教室 `["教室名", ...]`，直接判 `no_camera` | 运维 |
| `docs/出勤识别精度报告.md` | 精度评测结论（`tools/bench_count.py` 的产物汇总） | 算法负责人 |

> 与早期《任务书》里的 `data/attendance-events/*.jsonl` 不同：本契约定为 `data/attendance/YYYY-MM-DD.jsonl`
> （按天切文件，便于一天一取、一天一传）。以本文件为准。
