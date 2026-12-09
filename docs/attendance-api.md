# 课堂出勤统计接口（新增，只读 3 个 + 修正 1 个）

> 实现在 `server.py` 的 `# ===== attendance (新增模块，勿与上方逻辑混用) =====` 区块内，
> 不改动任何既有函数；`class Handler` 只新增了 `do_GET` 分支与一个 `do_POST` 方法。
> 数据契约见同事维护的 `docs/attendance-schema.md`（本文只描述 HTTP 层）。

## 数据来源（全部读文件，不查库）

| 用途 | 路径 | 缺失时 |
|---|---|---|
| 明细 | `data/attendance/YYYY-MM-DD.jsonl`（一行一条） | 该天视为没有数据 |
| 应到人数 | `data/enrollment.json` → `{"byJxb":{教学班号:人数},"byClass":{班级号:人数}}` | `expected=null`，`rate=null` |
| 座位数 | `data/seat-counts.json` → `{"教室名": 120}`（契约口径）；`data/seat-zones.json` 只在带数值时补缺 | 容量 `null`；修正接口再退到该行 `seats.total`，最后用 1000 兜底 |
| 截图 | `data/attendance-snaps/` | 404 |
| 修正审计 | `data/attendance/corrections.log`（一行一条，UTF-8） | 自动创建 |

`data/classrooms.json` 的 `size` 只有「大教室/小教室」，**不是座位数，不参与任何计算**。
`data/seat-zones.json` 按契约是座位区多边形（`{"教室名":[[[x,y],...]]}`），不拿来估座位数。

环境变量覆盖（自测/预发）：`ATTENDANCE_DIR`、`ATTENDANCE_SNAP_DIR`、
`ATTENDANCE_ENROLLMENT`、`SEAT_COUNTS`、`SEAT_ZONES`。配置文件不设时先找
`<ATTENDANCE_DIR>/enrollment.json`、`<ATTENDANCE_DIR>/seat-counts.json`、
`<ATTENDANCE_DIR>/seat-zones.json`，再退回 `data/` 下同名文件——所以只要
`set ATTENDANCE_DIR=%TEMP%\att_fake` 就能整体切到假数据，不污染线上目录。

## 1. `GET /api/attendance`

参数：`date=YYYY-MM-DD`（必填）、`room`、`status`、`limit`。

```json
{"date":"2026-11-10","room":"","status":"","total":10,"totalAll":10,
 "summary":{"ok":8,"no_frame":1,"no_camera":0,"model_error":1,"stale":0,
            "total":10,"presentSum":593,"avgPresent":74.12,"coverage":0.8},
 "summaryAll":{...同结构，过滤前的全天口径...},
 "rows":[{"date":"2026-11-10","period":"3","start":"2026-11-10 10:10:00",
          "room":"教学4楼4230","courseName":"数据结构","teacherName":"某老师",
          "college":"信息科学与工程学院","status":"ok","present":42,"presentOrig":null,
          "corrected":false,"expected":120,"confidence":0.86,
          "snap":"教学4楼4230_20261110-1010.jpg","snapUrl":"/attendance-snaps/..."}],
 "enrollment":{"source":"","updatedAt":"","exists":false,"byJxb":0,"byClass":0},
 "generatedAt":"..."}
```

- `rows` 按 `start` 升序，其次 `room`、`period`。
- `present` = 修正值（有 `corrected` 时）否则系统值；`presentOrig` 仅在修正过时非 null。
- `summary` 是**过滤后**口径，`summaryAll` 是当天全部；`coverage = ok 条数 / 总条数`，分母为 0 → `null`。

## 2. `GET /api/attendance/stats`

参数：`grain=week|month|semester`（默认 week）、`level=school|college|course`（默认 school）、
`college`、`course`、`dateFrom`、`dateTo`。

- 时间分桶**直接复用** `SEMESTER_ANCHOR` / `teaching_week()` / `semester_of_day()` / `bucket_of()`。
- `level=school`：`rows` 每个学院一行（`college, sessions, presentSum, expectedSum, rate, coverage, courses`）。
- `level=college`：`rows` 指定学院内每门课一行（不传 `college` 则全院展开）。
- `level=course`：`rows` 指定课程按时间桶的趋势（必须带 `course`，否则 400）。
- 顶部固定带 `{"grain","level","buckets","coverage"}`，另有 `summary` / `cross` / `range` /
  `semesterCode` / `semesterLabel` / `filter` / `enrollment` / `generatedAt`。
- `cross`：学院 × 时间桶（只在 `level=school` 有内容，给热力图用）。

**口径（硬性）**

```
rate          = Σpresent / Σexpected        # 先各自求和再相除，绝不对单节 rate 求平均
expectedSum=0 或整批都缺 expected -> rate = null（不返回 0）
status != ok  的记录：不计入 presentSum / expectedSum，只进 skipped 与 statusCount；
              契约里没有的未知 status（如 gpu_oom）同样按「不可用」处理，绝不当成 ok
present=null  的 ok 记录：不按 0 计，直接跳过求和并计入 noPresent
coverage      = status=="ok" 的条数 / 所有记录条数（分母 0 -> null）
presentSum 与 expectedSum 用同一批记录：「status==ok 且 expected 已知」，
缺 expected 的 ok 记录单独计入 noExpected，避免拉高 rate。
```

`rate` 是 0~1 的比例（保留 4 位），另给 `ratePct`（百分数，1 位小数）。

## 3. `GET /attendance-snaps/<name>`

> 另有等价别名 `GET /api/attendance/snap/<name>`（契约文档 §九.6 举的例子），同一个实现。

- 名字白名单：`^[A-Za-z0-9_\-.\u4e00-\u9fa5]+\.(jpg|jpeg|png)$`（大小写不敏感）。
- 另外拒绝含 `..`、`/`、`\`、`:` 的名字、绝对路径、`basename != name` 的名字；最后 `realpath` 复核没有跑出截图目录。
- 越界一律 `403 {"error":"bad name"}`；名字合法但文件不存在 → `404`。

## 4. `POST /api/attendance/correct`

```json
{"date":"2026-11-10","room":"教学4楼4230","period":"3","present":40,"by":"张老师"}
```

返回 `{"ok":true,"date":...,"room":...,"period":...,"present":40,"orig":42,"matched":1,"by":"张老师","capacity":120,"at":"..."}`。

- 只改对应行的 `corrected` 字段（`{present, by, at, orig}`），**不动物理 `present` 列**。
- `corrected.orig` 保留**最初**的系统值：连续修正时不会被上一次的修正值覆盖。
- 原子写回：同目录临时文件 → `fsync` → `os.replace`；失败会清掉临时文件。
- 审计：`<ATTENDANCE_DIR>/corrections.log` 一行一条（时间 / 操作人 / date / room / period / orig / present / matched）。
- 校验：`date` 必须 `YYYY-MM-DD` 且能 `strptime`（同时挡文件路径穿越）；`present` 必须非负整数、
  不超过教室座位数（无座位数按 1000 兜底）；`room`/`period` 必填；找不到对应行 → 404。

## 自测

```powershell
python tools/make_fake_attendance.py --days 3 --rooms 5 --out "$env:TEMP\att_fake" --clean
$env:ATTENDANCE_DIR="$env:TEMP\att_fake"
python server.py --port 8099
python -m pytest tests/test_attendance_stats.py -q
```
