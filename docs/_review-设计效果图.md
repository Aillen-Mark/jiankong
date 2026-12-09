# 课堂出勤 · 督导值班屏（设计效果图）—— 对抗式验收报告

> 角色：独立验收（**只读**，未修改被验文件）｜日期：2026-11-02｜
> **验收基线**：`web/attendance-v2-design.html` sha256 `024654F8A33C6D4DA8E54B3C17DB9FD38F4EE71CF20E02E93363122BF3849774`（172,850 B，mtime 2026-11-02 11:48:07）
> 夹具基线：`data/fixtures/attendance-2026-11-01.trim.json` sha256 `25BCE245CCEC2533379A12608E7A677B443EBA68E6FAD55A7E2C91A7299480E6`（281 行，mtime 11:42:43）

## 总体结论

**有条件通过** —— 三条口径红线（百分比 / 求和 / 术语）**零违规**，9 项必验里 7 项直接通过、2 项"通过但有口径标注问题"；
无阻断级缺陷。按 §3 修掉 P1～P3 三条（约半天工作量）即可判"通过"，P4～P10 属打磨项。

**必须先说明一件事**：验收期间这个文件被**并发改写 4 次**（170,349 → 171,616 → 172,159 → 172,745/172,776 → 172,850 B），中途还出现过一次
`Uncaught SyntaxError: Identifier 'sparse' has already been declared`（整页白屏）。本报告只对
`024654F8…` 这一版负责。**建议冻结版本后再走一次终验**，否则报告会和交付物对不上。

---

## 1. 九项必验逐条结论

| # | 必验项 | 结论 | 一句话证据（详见 §2） |
|---|---|---|---|
| 1 | 口径红线：不出现百分比 | **通过** | `document.body.innerText` 里 `%` 出现 **0 次**；文件内 25 处 `%` 全是 CSS 长度/渐变、JS 取模、排名条 `width` 内联样式、favicon data-URI |
| 2 | 数字可追溯 | **有条件通过** | 36/281/93/2/278/30/9/0 全部与夹具重算一致；`145≤2 人`、`84 个 0 人` 是"教室×整点去重后的 259 个格"口径（记录口径为 150/88），界面未标注 → P2 |
| 3 | 不求和 | **通过** | 全站聚合只有 中位 / P25 / P75 / max / 计数 / Top8；无 3160、无 1239、无"合计"式数字 |
| 4 | 布局不塌（1920+1440 × 两皮肤） | **通过（有裁切）** | 4 组合 `documentElement.scrollWidth == clientWidth`、`.av2-app.scrollHeight == clientHeight` 全部相等；但右栏列表与排行卡有内部裁切 → P1/P5 |
| 5 | 控制台 + 抽屉 | **通过** | 4 组合 `exit=0`、无 error；`?open=明德楼110&hour=14` 抽屉打开、`img.naturalWidth=1920` |
| 6 | 可回滚 / 零外部依赖 | **通过** | `av-`/`at-`/`fx-` 引用 **0 处**；无 `<script src>`、无 `<link rel=stylesheet>`、无 `@font-face`、无 `fetch/XHR`；`web/assets/*` 当日未改 |
| 7 | 三态可区分 | **通过（失败态需借测试副本验证）** | 324 格 = 84 `lv0` + 78 `lv1` + 35 `lv2` + 19 `lv3` + 43 `lv4` + 65 `nodata` + 0 `fail`；注入 1 条 `no_camera` 后 `fail=1`、格子显示 `×`、抽屉徽章「无摄像头」 |
| 8 | 交互 | **通过** | 点格开抽屉 ✓、Esc 关闭 ✓、切皮肤自动关抽屉 ✓、修正入口只在有 `period` 的记录出现 ✓ |
| 9 | 术语 | **通过** | `置信度`/`应到`/`出勤率`/`缺勤率`/`人次` 命中 **0**；唯一「合计」出现在「不做合计」 |

---

## 2. 关键证据

### 2.1 口径红线（百分比）—— 0 个

```bash
node tools/cdp_shot.js --url http://127.0.0.1:8137/attendance-v2-design.html \
  --eval "document.body.innerText" | ...        # 落盘后统计
# 结果：innerText 长度 2734，'%' 出现 0 次；含 '%' 的 title 属性 0 个
node tools/cdp_shot.js --url ... --eval "JSON.stringify([...document.querySelectorAll('[title]')].map(e=>e.getAttribute('title')).filter(t=>t.indexOf('%')>=0))"
# => []
```

文件内 25 处 `%` 逐个归类（无一是"显示文本"）：

| 位置 | 内容 | 判定 |
|---|---|---|
| L7 | favicon `data:image/svg+xml,…fill='%230b2130'` | URL 编码，不可见 |
| L73/80/363/376/377/409/465/483 | `height:100%`、`width:100%`、`mask-image: linear-gradient(…100%)` | CSS 尺寸 |
| L122/123/146/279/289/518/544 | `radial-gradient(… 18% -8%, …)` 等 | CSS 渐变参数 |
| L431/508/513 | `translateX(102%)`、`translate(-50%,16px)` | CSS 变换 |
| L666 | `b.length % 2` | JS 取模，非百分号语义 |
| L863 | `'<i style="width:' + (x.max/top*100).toFixed(1) + '%">'` | 排行条**宽度**内联样式，非文本 |

> 另 L177 / L302 / L341 三处是 `box-shadow` 与 4px 圆点的尺寸百分比，同属 CSS 长度，一并计入 25 处。

页面文案对"不给百分比"是明写的：`容量未知，全部不给百分比`（矩阵卡）、`0/36 间教室座位数未录入 → 全站暂不显示百分比，只显示人数`（口径卡）、
格子的 `title` 里每格都带 `（容量未知，不给百分比）`。**红线 1 通过。**

### 2.2 数字可追溯（独立重算，不引用页面代码）

重算脚本只读 `data/fixtures/attendance-2026-11-01.trim.json`，并用与页面相同的口径规则（列时间 = `start || createdAt` 的小时位）。

| 页面数字 | 出现在 | 独立重算 | 判定 |
|---|---|---|---|
| 36 间 | 状态条 / feed 脚注 | 36 个 distinct room | ✓ |
| 281 次采样 | 状态条 / 顶栏 / feed 脚注 | 281 行 | ✓ |
| 峰值 93 | 状态条 | max(present)=93（明德楼110 14:05，两帧 93） | ✓ |
| 中位 2 | `AV2.check()` | median(281 present)=2 | ✓ |
| 9 个整点 | 状态条 / feed | distinct hour = 8,10,11,12,14,15,16,18,20 | ✓ |
| 采集失败 0 | 状态条 | status 全为 ok（281/281） | ✓ |
| 278/281 无课表 | feed | courseName 为空 = 278 | ✓ |
| 30 条低分 | feed | `0 < confidence < 0.5` = 30（字面 `<0.5` = **118**，见 P3） | 口径需补注 |
| 145 个 ≤2 人 | feed | 格口径 = 145；记录口径 = **150** | 口径需补注（P2） |
| 84 个 0 人 | feed | 格口径 = 84；记录口径 = **88** | 口径需补注（P2） |
| 2 个整点非全库巡检 | feed | 11:00 6 间/6 次、15:00 1 间/7 次 | ✓ |
| 各时段中位 0/2/0/0/31/37/8/1/5 | 右栏图 | 0/2/0/0/31/37/8/1/5（记录口径） | ✓ |
| Top8 峰值 + 时间 | 底部排行 | 110=93@14:05、正德106=82@14:03、4304=65@14:10、崇德107=61@14:07、312=58@20:05、310=55@14:05、4209=54@10:03、319=51@14:06 | ✓ |
| 0/36 有座位数 | 口径卡 | capacity 全为 null | ✓（措辞有问题，见 P4） |
| 2026-11-01 周日 | 状态条 | `new Date('2026-11-01').getDay()=0` → 周日 | ✓ |

结论：**页面没有"无出处的数"**；唯一需要补的是两个统计口径的**标注**（P2/P3），不是数值错误。

### 2.3 不求和

全站聚合口径清单（逐个查过）：
- 状态条：计数（36/281）、极值（93）、计数（0 失败）
- 矩阵：每格单一记录的 `present`（同格多采样取最近一次，左上角标采样次数）——不跨格相加
- 底部排行：每间教室的**单帧最大**，条长按 `max/top` 归一化（相对比较，不是求和）
- 右栏图：每小时 **中位 + P25~P75**，手写 SVG，无堆叠
- feed：四类**计数**（≤2 人的格数、0 人的格数、低分条数、稀疏整点数、无课表条数）
- 文案自证：`单帧识别人数的最大值（瞬时存量，只做比较，不求和）`、`不做合计：36 间教室同一时刻的 281 次采样是分布，不是可以相加的人数`

`innerText` 中 `3,160` / `3160` / `1239`（全体人数和 / 教室峰值和）出现 **0 次**。**红线 3 通过。**

### 2.4 布局（4 组合）

| 配置 | `documentElement.scrollWidth / clientWidth` | `.av2-app` `scrollHeight / clientHeight` | console |
|---|---|---|---|
| 1920×1080 值班屏 | 1920 / 1920 | 1080 / 1080 | 无 error（exit 0） |
| 1920×1080 汇报屏 | 1920 / 1920 | 1080 / 1080 | 无 error（exit 0） |
| 1440×900 值班屏 | 1440 / 1440 | 900 / 900 | 无 error（exit 0） |
| 1440×900 汇报屏 | 1440 / 1440 | 900 / 900 | 无 error（exit 0） |

附加测量（整页不滚动成立，但局部有裁切）：
- 矩阵：36 行 × 9 列 = **324 格**全部渲染，行高 1440→26.2px、1920→33.8px，`scrollWidth/scrollHeight` 溢出的数字按钮 **0 个**（无数字被裁）
- 「需要看的」列表：1440 值班屏 `client 250 / scroll 289`、1440 汇报屏 `210 / 289`、1920 汇报屏 `301 / 315` —— 末条被裁 38.1 / 79 / 14.3 px（P1）
- 排行卡：1920 汇报屏 `client 110 / scroll 115`，最后一行底边超出卡片 3.8px（P5，轻微）

### 2.5 控制台与抽屉

- 4 组合 `node tools/cdp_shot.js …` 退出码均为 **0**，输出 `控制台: 无 error`（该工具在捕获 console error / 未捕获异常时退出码为 2）
- 深链抽屉：`?open=%E6%98%8E%E5%BE%B7%E6%A5%BC110&hour=14`

```json
{"on": true, "title": "明德楼110", "big": "93|人 · 座位数未录入，不给占用率|三次计数一致",
 "imgW": 1920, "imgSrc": "…明德楼110_20261101_1400.jpg", "sel": 1}
```
  `img.naturalWidth = 1920`（证据图来自 `http://<SERVER_HOST>:8090`，内网可达，GET 实测 200 / 800,906 B）；1920×1080 与 1440×900 汇报屏两种参数下均成立
- 兜底路径可用：`?open=明德楼110&hour=13`（该整点无采样）→ 抽屉正常打开并提示
  「该整点没有采样，下面是这间教室当日最近一次记录。」

### 2.6 可回滚 / 零外部依赖

| 检查 | 结果 |
|---|---|
| `av-` / `at-` / `fx-` 规则引用 | **0 处**（全文正则 `(?<![a-z0-9-])av-[a-z]\|at-[a-z]\|fx-[a-z]` 无命中） |
| `<script src=` | 0 |
| `<link rel="stylesheet">` | 0（唯一 `<link>` 是 `rel="icon"` 的 data-URI） |
| `@font-face` | 0 |
| `fetch(` / `XMLHttpRequest` | 0（页面不请求 `/api/attendance`，数据为内嵌快照） |
| 外域 URL | 仅 1 处：`const SNAP_BASE = 'http://<SERVER_HOST>:8090'`（证据图主机，非代码依赖） |
| `localStorage` / `cookie` / `document.write` | 0 |
| 是否被主壳引用 | `web/index.html`、`web/assets/app.js` 中 **0 命中** → 独立文件，删掉即回滚 |
| 现有文件是否被改 | `web/assets/attendance-v2.css`(11-01 21:42)、`attendance-v2.js`(11-01 22:09)、`app.js`(11-01 21:32)、`style.css`(11-01 11:55) 的 mtime 均早于本次设计工作；`web/` 下 11-02 只有 `attendance-v2-design.html` 一个文件变更；`app.js` 与 `_pack/att-att…tgz`(11-01 21:34) 里的副本 md5 一致 |

> 说明：本目录**不是 git 仓库**（`git status` → `fatal: not a git repository`），所以"未改动"只能靠 mtime + 打包副本对账；`attendance-v2.css/js` 在 11-01 21:42/22:09 有过改动（早于本条线），如需铁证建议纳入版本管理。

### 2.7 三种状态可区分

| 状态 | CSS 类 | 本快照数量 | 视觉 | 语义文案 |
|---|---|---|---|---|
| 0 人 | `.av2-cell.lv0` | **84** | 浅灰底 + 数字 `0` | `title` 写"识别 0 人…无课表信息" |
| 1–25 人 | lv1/lv2/lv3 | 78 / 35 / 19 | 蓝阶递进 | — |
| 26+ | `.av2-cell.lv4` | 43 | 深蓝 | — |
| 无采样 | `.av2-cell.nodata`（`<div aria-hidden>`，非按钮） | **65** | 斜纹空白格，无数字、不可点 | 图例「无采样」 |
| 采集失败 | `.av2-cell.fail`（红底 `×`） | **0**（本快照无失败记录） | 红底 `×` | `title`「…采集失败」，feed「该教室当日无有效人数，格子里是 ×，不是 0」 |

失败分支的**实现验证**（不改被验文件）：把页面复制到 `%TEMP%`，只把 `厚德楼102 10:00` 一条改成 `status=no_camera / present=null`，用临时静态服务（127.0.0.1:8199）加载：

```json
{"fail": 1, "nodata": 65, "lv0": 84, "total": 324,
 "statFail": "采集失败|1|条",
 "feed0": "1|条采集失败|该教室当日无有效人数，格子里是 ×，不是 0",
 "failText": "×", "failTitle": "厚德楼102 10:00 · 采集失败",
 "badge": "无摄像头", "big": "——|人 · 座位数未录入，不给占用率", "hasFix": false}
```
→ 三态在**类名、底色、字形（数字/空白/×）、可点击性、抽屉徽章**五个层面都不混。空教室/无采样也没有被写成"没人上课"：
页面对空堂的表述是「08/12/18 点整点多为无课时段，**不是缺勤**」，与 `sheji.md` §3.7 一致。

### 2.8 交互

| 动作 | 期望 | 实测 |
|---|---|---|
| `document.querySelector('.av2-cell[data-room]').click()` | 抽屉打开 | `#av2Drawer.className` 含 `on`、mask 同步 `on`、被点格 `.sel` = 1 |
| Esc | 关闭 | `on` → false，`.sel` 归 0 |
| 切皮肤（点「汇报屏」） | 抽屉关闭并重绘 | `on` → false，`body[data-skin]=report`，切回值班屏正常 |
| 修正入口 gate | 仅 `period` 非空 | 明德楼312@14（第 6 节）→ `#av2FixGo` 存在；明德楼110@14（整点 sweep）→ 不存在，改为解释文案「这条记录来自整点 sweep，period 为空…」 |
| 证据图 | 加载成功 | 崇德楼107@08 `naturalWidth=1920`；明德楼110@14 `naturalWidth=1920` |

### 2.9 术语

`innerText` 中：`置信度` 0、`应到` 0、`出勤率` 0、`缺勤率` 0、`人次` 0；
四个规定词全部在用：`识别人数`（矩阵卡/图例/口径卡）、`座位占用率`（口径卡）、`平均检测分`（格 title + 抽屉 + 口径卡）、`计数稳定度`（口径卡）。
`sheji.md` §3.6 要求的"置信度≠可信度"已被翻译成两句人话：
`0.00＝这一帧什么都没检出，不是「识别不可信」` + `同轮三次识别的极差；≤3 视为一致，>5 该次数值要打问号`。

---

## 3. 问题清单（按严重度）

### P1【中】1440×900 与 1920 汇报屏下，「需要看的」末条被裁切

- **现象**：右栏「需要看的」第 5 条 `278 /281 条无课表信息` 在 1440 两种皮肤和 1920 汇报屏下被裁掉一半到差不多整条；因为只有 `mask-image` 淡出、没有可见滚动条，观感上像"只有 4 条"，而它恰好是"课程/学院维度不可用"的口径声明。
- **证据**：`feedClientH/feedScrollH` = 1440 值班屏 **250 / 289**、1440 汇报屏 **210 / 289**、1920 汇报屏 **301 / 315**；末条底边超出容器 **38.1 / 79 / 14.3 px**（1920 值班屏 341/341 正常）。CSS：`.av2-feed-b{overflow:auto; mask-image:linear-gradient(180deg,#000 calc(100% - 18px),transparent)}`。
- **建议修法**：① 把"无课表信息 278/281"从动态 feed 移到「口径」卡（它是静态事实，不占告警位）；② 或把 `.av2-feed` 的 `flex:1 1 auto; min-height:148px` 改为 `min-height: 5×items` 并让 `.av2-card` 允许内部滚动条 `overflow-y:auto` 可见；③ 或在 `@media (max-width:1500px)` 只显示每条的前半句。

### P2【中】`145 个 ≤2 人 / 84 个 0 人`用的是"格口径"，与同屏的"记录口径"混用且未标注

- **现象**：feed 的 `145 / 84` 是**教室×整点去重后 259 个格**的统计；矩阵每格确实只显示最近一次，但右栏「各时段人数」图与状态条 `281 次采样` 用的是**记录口径**。同一屏两套分母，`sheji.md` §3.4 / 设计文档 §5 要求"口径只能有一个，且写在页面上"。
- **证据**：`const slotRows = Array.from(cellMap.values()).map(c => c.latest)…; const zeros = slotRows.filter(…); const le2 = slotRows.filter(…)`（L881-883） vs `hourStats()` 用 `okRows`（281 条）。重算：格口径 0 人=84、≤2 人=145；记录口径 0 人=88、≤2 人=150。界面文案只写"个时段"，没有"去重/格"字样。
- **建议修法**：文案改为 `145 个格（教室×整点，同格取最近一次）≤ 2 人`，或整体改用记录口径并同步矩阵说明；图表 x 轴补每点样本量 `n`（11:00 n=6、15:00 n=7 与 36 间的整点并排，视觉上等权，容易误读）。

### P3【中低】`30 条采样平均检测分 < 0.50` 与字面阈值对不上

- **现象**：按文案字面 `平均检测分 < 0.50` 复算应是 **118 条**（其中 88 条是 `0.00`）；页面显示 30，因为实现里 `isLowConf` 要求 `conf > 0`。
- **证据**：`const isLowConf = (r) => r.conf != null && r.conf > 0 && r.conf < LOW_CONF;`（L669）；`unit: '条采样平均检测分 < 0.50'`（L903）；重算 `conf<0.5 → 118`、`0<conf<0.5 → 30`、`conf===0 → 88`。
- **建议修法**：文案改成 `30 条 0 < 平均检测分 < 0.50（另 88 条为 0.00＝未检出，不计入）`；或把 `conf===0` 单列一条 feed。

### P4【低】口径卡「0/36 间教室座位数未录入」语义写反了

- **现象**：`withCap=0`（0 间已录入），却被渲染成"0/36 间…**未录入**"，读起来像"只有 0 间缺数据"，与后半句"全站暂不显示百分比"自相矛盾。
- **证据**：`const withCap = ROOMS.filter(x => x.cap).length;` + `'<span>' + withCap + '/' + ROOMS.length + ' 间教室座位数未录入 → …'`（L1012、L1016），实测渲染文本 `0/36 间教室座位数未录入 → 全站暂不显示百分比，只显示人数`。
- **建议修法**：改成 `已录入座位数 0/36 间 → 全站暂不显示百分比` 或 `36/36 间未录入`（把分子分母的含义写清）。

### P5【低】1920 汇报屏「今日峰值」卡片底部溢出 4px

- **现象**：排行卡 `clientHeight 110` < `scrollHeight 115`，最后一行底边超出卡片 3.8px，被 `.av2-card{overflow:hidden}` 切掉一条边（截图上看是行底 padding 被吃）。
- **证据**：`{#av2Rank: client 110 / scroll 115}`，`lastRowBottom - cardBottom = +3.8px`（1920 值班屏与 1440 两档均无此问题）。
- **建议修法**：汇报屏皮肤下把 `.av2-rank{height:112px}` 提到 `≥118px`，或在 `data-skin=report` 里改 `height:auto; min-height:112px`。

### P6【低】1440 宽度下口径说明被媒体查询隐藏

- **现象**：`@media (max-width:1500px)` 里 `.av2-card-h .av2-note:not(.keep){display:none}` + `.av2-legend span{display:none}`，导致 1440（**正是验收要求的分辨率**）下矩阵卡头部的
  「格内＝该整点最近一次识别人数；…**容量未知，全部不给百分比**」整段消失，图例的"识别人数"标题也消失。
- **证据**：1440 截图（本次验收临时产物）中矩阵卡头只剩标题 + 色块图例；`getComputedStyle('.av2-legend span').display === 'none'` → `legendVisible=false`。
- **建议修法**：给那句口径说明加 `class="av2-note keep"`（CSS 已有"保留"开关），只在 ≤1500 隐藏次要说明。

### P7【低】「最近采样 6 分钟前」是合成出来的恒定值

- **现象**：`NOW` 由 `LAST_AT + 6min` 反推（L706），于是"6 分钟前"永远是 6 分钟、"当前时段/现在"列都锚在这个合成时钟上。设计稿可接受，但会被验收专家当成"实时陈旧度"追问。
- **证据**：`const NOW = (function(){const d = ts(LAST_AT); if (d) d.setMinutes(d.getMinutes()+6); return d || new Date();})();` → 状态条 `最近采样 20:10 / 6 分钟前`。
- **建议修法**：副标题改成"快照时刻"或直接显示 `快照 20:10`；若要做真实陈旧度，接 `Date.now()` 并显式标注"演示时钟"。

### P8【低】采集失败行若仍带 `snapUrl`，抽屉会渲染证据图（与设计意图相反），且 `<img>` 无 `onerror` 兜底

- **现象**：占位文案写的是"采集失败时不会有画面"，但条件只判 `r.snapUrl` 是否为空；失败行保留旧 `snapUrl` 时仍会出图（或 404 破图，无兜底）。
- **证据**：`const img = r.snapUrl ? '<div class="av2-shot"><img src="…">' : '<div class="ph">这次采样没有落证据图…';`；注入失败副本后 `shot` 文本仍是 `10:00 · head_yolov8s_960-960-1x1@0.35`。
- **建议修法**：`r.status !== 'ok'` 时直接走占位分支；`<img onerror>` 切换到"证据图缺失"占位。

### P9【低】`present` 缺失会被画成「0 人」配色

- **现象**：`tier(null)` 返回 `lv0`（0 人档），若将来出现 `status=ok` 但 `present=null` 的记录，格子会用"0 人"的灰底显示 `——`，与"无采样/未算出"语义靠得太近。
- **证据**：`function tier(v){ if (v == null) return 'lv0'; … }`。本快照无此情况（281 条 `present` 均非空），属预防性提示。
- **建议修法**：`v == null` 时给 `nodata`/新增 `unknown` 档，或至少换一套中性底色。

### P10【低/交付建议】失败态在快照里为 0 条，页面无法自证第三种状态

- **现象**：本快照 281 条全是 `ok`，`fail` 分支只能靠读代码判断。
- **证据**：`fail=0`；本次验收用副本注入验证通过（§2.7），但交付物里没有对应截图。
- **建议修法**：加 `?demo=fail`（注入 1 条 no_camera）或补一张失败态截图进 `shots/`，验收现场一屏就能说明三态。

> 另有 3 处**硬编码**（当前数据恰好一致，数据换代即失真，建议顺手改）：`'9 个整点'`（L760 状态条、L891 feed、L941 脚注）、`'9 个整点 × 36 间教室'`（L891）、`'不做合计：36 间教室…'`（L1005）——应分别用 `HOURS.length` / `ROOMS.length` 拼接。

---

## 4. 已通过项清单（简）

1. 百分比红线：innerText 0 个 `%`，25 处 `%` 全部非显示文本；每格 title / 矩阵卡 / 口径卡三处都写明"容量未知不给百分比"。
2. 不求和：只有中位/四分位/极值/计数/Top8；页面无 3,160、无 1,239。
3. 数字可追溯：36 / 281 / 93 / 2 / 278 / 30 / 9 / 0 / Top8 / 各时段中位，逐项与夹具重算一致（含 `?_` 时间列规则 `start || createdAt`）。
4. 布局：1920/1440 × 值班屏/汇报屏 四组合 `scrollWidth==clientWidth`、`.av2-app scrollHeight==clientHeight`；324 格无数字被裁（`scrollWidth/Height` 溢出按钮 = 0）。
5. 控制台：四组合 + 深链抽屉，`cdp_shot.js` 全部 `exit=0`、`无 error`。
6. 抽屉：点格开、Esc 关、切皮肤自动关、`?open=` 深链可达、证据图 `naturalWidth=1920`（内网 8090 实测 200）。
7. 修正入口 gate：`period` 非空才出现表单，sweep 行给出"为什么不能改"的后端原因，符合设计文档 §6①。
8. 可回滚：`av-/at-/fx-` 0 处、无任何外部代码依赖、单文件、未被主壳引用、`web/assets/*` 当日未改。
9. 三态：`lv0` 84 / `nodata` 65 / `fail` 分支实现正确（注入验证）；空教室表述为"无课时段，不是缺勤"。
10. 术语：四个规定词齐备，`置信度/应到/出勤率/缺勤率/人次` 0 命中。

---

## 5. 复现命令

```bash
# 0) 服务（已在跑则跳过）
node tools/preview_attendance_v2.js 8137

# 1) 布局 + 计数 + 百分比（四组合）
node tools/cdp_shot.js --url "http://127.0.0.1:8137/attendance-v2-design.html" \
  --width 1920 --height 1080 --eval "(()=>{const d=document.documentElement,a=document.querySelector('.av2-app');return{dw:[d.clientWidth,d.scrollWidth],ah:[a.clientHeight,a.scrollHeight],cells:{lv0:document.querySelectorAll('.av2-cell.lv0').length,nodata:document.querySelectorAll('.av2-cell.nodata').length,fail:document.querySelectorAll('.av2-cell.fail').length,total:document.querySelectorAll('.av2-cell').length},pct:(document.body.innerText.match(/%/g)||[]).length,check:window.AV2.check()}})()"
# 同参数再加 ?skin=report；--width 1440 --height 900 再来两遍
# 期望：dw[0]==dw[1]、ah[0]==ah[1]、pct=0、控制台无 error（exit 0）

# 2) 抽屉深链
node tools/cdp_shot.js --url "http://127.0.0.1:8137/attendance-v2-design.html?open=%E6%98%8E%E5%BE%B7%E6%A5%BC110&hour=14" \
  --eval "(async()=>{await new Promise(r=>setTimeout(r,900));const i=document.querySelector('#av2Drawer img');await new Promise(r=>{if(i.complete)return r();i.onload=r;i.onerror=r;setTimeout(r,5000)});return{on:document.getElementById('av2Drawer').classList.contains('on'),w:i.naturalWidth}})()"
# 期望：{on:true, w:1920}

# 3) 数字独立重算（只读夹具）——把下面 8 行存成 %TEMP%\recompute.js，再 node %TEMP%\recompute.js
const rows = require('E:/DeepSeekHarness/score/jiankong/data/fixtures/attendance-2026-11-01.trim.json').rows;
const H = (r) => Number(String(r.start || r.createdAt).slice(11, 13));
const cells = new Map();
rows.forEach((r) => { const k = r.room + '|' + H(r); const c = cells.get(k);
  if (!c) return cells.set(k, { latest: r, n: 1 });
  c.n++; if (String(r.createdAt) > String(c.latest.createdAt)) c.latest = r; });
const slot = [...cells.values()].map((c) => c.latest), ok = rows.filter((r) => r.present != null);
console.log({ 教室: new Set(rows.map((r) => r.room)).size, 记录: rows.length, 格: cells.size, 峰值: Math.max(...ok.map((r) => r.present)),
  '格≤2': slot.filter((r) => r.present <= 2).length, '格=0': slot.filter((r) => r.present === 0).length,
  '记录≤2': ok.filter((r) => r.present <= 2).length, '记录=0': ok.filter((r) => r.present === 0).length,
  低分: rows.filter((r) => r.confidence > 0 && r.confidence < 0.5).length,
  低分字面: rows.filter((r) => r.confidence < 0.5).length,
  无课表: rows.filter((r) => !r.courseName).length });
# 期望：36 / 281 / 259 / 93 / 145 / 84 / 150 / 88 / 30 / 118 / 278

# 4) 失败态（不改被验文件：复制到 %TEMP% 注入 1 条 no_camera）
#   见报告 §2.7 的做法：把一条 status 改成 no_camera、present 改 null，用临时静态服务加载
```

---

## 6. 验收期间的文件变动时间线（务必知悉）

| 时间 | html 大小 / hash 前缀 | 状态 |
|---|---|---|
| 11:41:13 | 170,349 / C483AC58 | 首次读到的版本（feed 用记录口径 150/88，"只有 7 间教室"文案） |
| 11:42:15 | 171,616 / 952BFF8C | 改为格口径（146/85），仍硬编码"7 间" |
| 11:44:31 | 172,159 / 5728D927 | **一度出现 `SyntaxError: Identifier 'sparse' has already been declared`，整页白屏** |
| 11:46:43 / 11:47:15 / 11:47:45 | 172,745 / 172,776 / 172,850 | 逐步修订（列时间改用 `start||createdAt`、稀疏整点改为按间/次计算） |
| **11:48:07**（本报告基线） | **172,850 / 024654F8** | 稳定 ≥2 分钟，服务端回读 hash 一致，全部验收项在此时执行 |

同时段还有 `data/fixtures/attendance-2026-11-01.trim.json`(11:42:43)、`tools/build_design_fixture.js`(11:42:35)、`tools/verify_design.js`(11:49:51)、`docs/出勤页面_设计效果图说明.md`(11:50:27) 在变更。
本报告**没有**修改 `web/attendance-v2-design.html`、`web/assets/*`、`data/*`；验收脚本、截图、注入副本全部落在 `%TEMP%\av2review`。

## 7. 未覆盖 / 需交付方补充

- 浏览器只覆盖 Chrome 156 headless（Chromium 同源），Edge 未单独跑。
- 打印/投屏实机色差、3 米可读性属人眼判断，未量化。
- 三个状态里的"采集失败"在快照中为 0 条（见 P10），交付物缺一张失败态截图。
- `sheji.md` §9 要求的"投屏 3 米能读出主数字"，只能靠 1920 汇报屏状态条 44px 大数字间接佐证。
