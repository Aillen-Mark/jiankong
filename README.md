# 基于 ReID 的多媒体教师身份识别系统 · 演示版

按《附件3：山东师范大学教学改革研究项目研究报告》**图 11**（第 14 页）的系统界面复刻，
数据接通两个真实接口：**电子班牌_课表信息表** 与 **学生行为分析系统_多媒体教室刷卡信息**；
教室与摄像头清单取自 **202508 山师多媒体改造 IP 表**。

**数据真实性说明见 [`docs/数据真实性说明.md`](docs/数据真实性说明.md)** —— 逐字段标注了哪些是接口/设备来的真数据、
哪些是推断值、哪些仍是演示数据。
**文件逐个说明见 [`项目文件说明.md`](项目文件说明.md)** —— 目录里每个文件是干什么的、谁生成、能否删除、是否涉密。

本轮已完成：前端页面 + 课表接口 + 刷卡接口 + 人脸识别核验 + **课表/刷卡/人脸联合判定**。
监控视频流已接入大华 RTSP，未匹配到设备的教室显示模拟画面。

---

## 〇、线上地址

**http://<SERVER_HOST>:8090** —— 已部署在 `master`（<SERVER_HOST>），开机自启。

| 服务 | 端口 | 说明 |
|---|---|---|
| `reid-web.service` | 8090 | 页面 + 课表接口代理（`/opt/reid-web`） |
| `camera-hub.service` | 9800 | 摄像头取流中枢（`/opt/camera_hub.py`） |

```bash
# 状态 / 重启 / 日志
systemctl status reid-web camera-hub
systemctl restart reid-web
journalctl -u reid-web -n 50 --no-pager
```

页面里的视频地址走 `CAM_HUB_PUBLIC`（默认 `http://<SERVER_HOST>:9800`），
客户端必须能直连 9800；若以后只开放 8090，改成同源代理即可，或给 9800 也放行。

## 一、运行（本机开发）


```bash
cd /Users/apple/Desktop/jiankong
./start.sh                 # 或 python3 server.py --port 8090
```

浏览器打开 **http://127.0.0.1:8090**

服务重启后会自动预热当天 + 前一天数据；接口较慢（单次约 14 秒），
缓存策略是「先返回旧数据、后台刷新」，所以页面不会卡住。

## 二、页面

| 菜单 | 路由 | 说明 |
|---|---|---|
| 首页 | `#/home` | 5 个指标卡（含今日插卡）、36 间改造教室监控墙、教学楼排课排行、教师课时排行 |
| 签到实时查询 | `#/live` | **主界面（对应报告截图）**：左监控画面 + 该教室最近插卡，右当前/下一时段课表与判定，可切换教室、排序、翻页 |
| 签到历史数据查询 | `#/history` | 按日期 / 教学楼 / 学院 / 姓名 / 工号筛选，带刷卡记录与判定结果 |
| 签到统计信息 | `#/stats` | 判定结果环形图（课表 + 刷卡 + 人脸联合判定）、各时段排课量、教学楼排行、教师课时排行 |
| 课表数据查询 | `#/schedule` | 全量课表，底部快速查询条，支持导出 CSV |
| 插卡使用数据 | `#/card` | **真实刷卡记录**：插卡/拔卡、持卡人、卡号、教室（推断）、使用时长、读卡结果 |
| 远程开启数据 | `#/remote` | 远程开机记录（演示数据） |
| 监控截图数据 | `#/snapshots` | 36 间教室抓拍墙 |
| 判定规则 | `#/rules` | 5 类判定条件与数据来源说明 |

页面支持带日期的直链，例如 `#/card?date=2026-10-21`、`#/stats?date=2026-10-21`。

主界面还原了截图中的关键元素：深蓝顶栏 + Admin、二级标签页、左侧树形菜单、
「监控视频画面 / 查询数据（点击标题可以按目标升序或降序排列）」双栏、
底部翻页条与蓝色页脚。

> 注：截图中画面左下角的「行人重识别 / 插卡数据 / 分析结果」浮层已移除——
> 那三行在原系统里是 ReID 与一卡通比对的结果，本项目目前只有一卡通（刷卡），
> 没有 ReID 结果，放在实时画面上会误导且遮挡画面。刷卡信息改为显示在教室信息栏。

## 三、数据接口

### 3.1 电子班牌课表信息

`电子班牌_课表信息表`（生产模式，APP 鉴权）

| 项 | 值 |
|---|---|
| 地址 | `http://<API_HOST>:8888/openApi/API/<SERVICE_ID>` |
| 方法 | POST，`Content-Type: application/json` |
| 请求头 | `applyId: <ROSTER_APPLY_ID>`、`secretKey: <ROSTER_SECRET_KEY>` |
| 总量 | 184,867 条；限频 20 次/秒 |
| 分页 | `{"page":1,"pagesize":1000}`，单页上限 1000 |
| 过滤 | 未设入参的接口可用任意已授权字段过滤：`{"params":{"jsbh":"崇德楼107"}}` |
| 区间 | `{"params":{"kssj":[{"logic":">=","value":"2026-10-20 00:00:00"},{"logic":"<=","value":"2026-10-20 23:59:59"}]}}` |
| 模糊 | `{"params":{"jsbh":[{"logic":"like","value":"%崇德楼%"}]}}` |

实测：**2026-10-20 全天 2,687 条**课表，423 间教室、742 位教师。

字段映射（接口 → 界面）：

```
xm 教师姓名 → 姓名        jgh 教工号 → 教工号      yxmc 院系名称 → 学院
jsbh 教室编号 → 教室      jc 节次 → 节次          kcmc 课程名称 → 课程
kssj/jssj 起止时间 → 开始/结束时间                 kkzc 开课周次 → 备注
xqj 星期几 → 星期几       dsz 单双周 → 单双周      xqh 校区号 → 校区
```

`server.py` 里对每行做了派生：`building` / `roomNo`（从 `jsbh` 拆「教学楼 + 房间号」）、`campus`；
`status` 等判定字段由刷卡接口 + 人脸识别结果融合计算，不再是模拟值。

### 3.2 多媒体教室刷卡信息

`学生行为分析系统_多媒体教室刷卡信息`（生产模式，APP 鉴权）

| 项 | 值 |
|---|---|
| 地址 | `http://<API_HOST>:8888/openApi/API/<SERVICE_ID>` |
| 方法 | POST，`Content-Type: application/json` |
| 请求头 | `applyId: <CARD_APPLY_ID>`、`secretKey: <CARD_SECRET_KEY>` |
| 总量 | 397,887 条（截至 2026-10-22） |
| 分页 | `{"page":1,"pagesize":1000,"order":{"skjlid":"ASC"}}` |
| 时间过滤 | **必须带 `format`**，否则 PostgreSQL 报 `timestamp >= character varying`：`{"sktzsj":[{"logic":">=","value":"2026-10-21 00:00:00","format":"to_timestamp(sktzsj,'YYYY-MM-DD HH24:MI:SS')"}]}` |

字段：

```
deviceid   读卡设备编号（设备表 ID，不含教室名）
iccardjlid 持卡人，格式「姓名(工号)」，部分老卡只有姓名
iccardkh   物理卡号（有负数，按原样显示）
sktzsj     刷卡时间
skjlid     刷卡记录 ID
skqqm      请求码：1=插卡(设备开)、0=拔卡(设备关)
sqskjgm    结果码：1=插卡成功、0=拔卡正常、255=读卡异常
skyzmsm    验证模式：0=在线、1=离线
```

实测 **2026-10-21 全天 755 条**（382 次插卡 / 373 次拔卡，285 位教师，228 台设备，15 次异常）；
一次「插卡 → 拔卡」配成一次使用，可算出设备使用时长（当天合计 634 小时）。

### 3.3 读卡设备 → 教室的映射

刷卡接口只给 `deviceid`，没有教室名。`tools/build_device_map.py` 用「教师 + 刷卡时间」与课表投票反推：

```
某教师 T 在 D 日 hh:mm 于设备 X 插卡，课表里 T 在 D 日 hh:mm 前后有一门课、教室为 R
-> 设备 X 投 R 一票
```

跑最近 7 天（10-15 ~ 10-21）的结果：**296 台设备、1,143 次可回推、238 台高置信**，
写入 `data/device-rooms.json`。运行时只保留「≥2 票且最高票占比 ≥50%」的 **241 台**，
其余按未映射处理（显示设备号），避免把教室名显示错。
界面里「教室（推断）」就是这张表来的。

```bash
python3 tools/build_device_map.py --days 7        # 重新生成
```

### 3.4 判定规则（课表 + 刷卡 + 人脸）

设 `T` = 课表教师，`C` = 本教室、本时段刷卡工号，`F` = 人脸识别出的教师工号。

| 判定 | 条件 | 说明 |
|---|---|---|
| 正常上课 | `C = T` 且 `F = T` | 刷卡、人脸、课表三者一致 |
| 正常上课（仅刷卡） | `C = T`，整节课没抓到可信人脸 | 按刷卡降级；标注人脸未确认 |
| 正常上课（未刷卡） | `C` 缺失，`F = T` | 人脸确认是课表教师，但没插卡 |
| 借卡上课 | `F = T`，`C ≠ T` | 课表教师本人在讲台，用了别人的卡 |
| 代课 | `F ≠ T` 且 `F` 有身份 | 讲台不是课表教师；无论刷谁的卡 |
| 待核实 | 无刷卡且无可信人脸；或 `C ≠ T` 且人脸未确认 | **不判缺课** |

人脸识别每节课在整节课内每 30 秒等待一次正脸，抓到确定身份即固定，不再重复采样；
没抓到就按刷卡降级。该口径不依赖多媒体中控日志，因此**不再输出「未使用多媒体」分类**。

> 2026-10-21 历史数据没有现场人脸，按新口径为：正常上课（仅刷卡）260 节、待核实 2,434 节；
> 接入人脸后的当天数据才会出现「正常上课 / 代课 / 借卡」等融合结果。
> 读卡设备只覆盖部分教室，没刷卡不代表没上课；待核实不等于缺课。

## 四、教室与摄像头清单

`tools/build_classrooms.py` 解析 Excel 生成 `data/classrooms.json`（36 间，含前后摄像头 IP、
大/小教室、Excel 中标黄的教室）。脚本还会用 `like` 到课表接口里反查教室名：

- 匹配成功 **13 间**（崇德楼 7 间、教学四楼 5 间、正德楼 1 间；Excel 的「教学4楼」对应教务的「教学四楼」）
- 未匹配 23 间：这些房间在本学期课表中没有排课记录，因此主界面选到它们时显示「今日无课 / 未匹配」

摄像头连通性（本机与 `master` 服务器均实测）：

| 网段 | 结果 |
|---|---|
| `<CAMERA_SUBNET>` 正德/明德/崇德 前 | ping 通，80/554 开放 |
| `<CAMERA_SUBNET>` 厚德/正德 前 | ping 通，80/554 开放 |
| `<CAMERA_SUBNET>` 各楼后 | ping 不通（ICMP 屏蔽），80/554 仍可连 |
| `10.20.4.x` 教学四楼 | ping 通，80/554 开放 |

设备为**大华（Dahua）**：`/cgi-bin/magicBox.cgi` 返回 401，`/doc/page/login.asp` 404；
RTSP `DESCRIBE` 一律 401 → 需要账号密码。**这一步卡在凭据上，需要你提供摄像头用户名/密码。**

## 五、监控接入（已上线）

### 5.1 品牌确认：大华，不是海康

| 探测 | 结果 | 结论 |
|---|---|---|
| `/RPC2_Login` `global.login` | 200，返回 `encryption/opaque/realm` | 大华私有登录协议 |
| `/cgi-bin/magicBox.cgi` | 401 Digest | 大华 CGI |
| `/cgi-bin/snapshot.cgi` | 401 | 大华抓图接口 |
| `/ISAPI/System/deviceInfo` | 404 | 海康 ISAPI 不存在 |
| `/SDK/webLanguage` | 404 | 海康 Web SDK 不存在 |

海康 SDK（HCNetSDK / HCOTAPSDK）连不上这批设备。HCOTAPSDK 本身还是
「设备无固定 IP」的云端接入 SDK（仅 Win64），与本场景不符。
显示画面用 RTSP 即可，**不需要任何厂商 SDK**；若将来需要云台/回放/报警，
再上大华 NetSDK。

### 5.2 取流架构

```
大华 IPC --RTSP(subtype 0/1)--> ffmpeg(master) --JPEG--> camera_hub.py --MJPEG--> 浏览器 <img>
                                                            |
                                                    /snap 抓拍、/health 状态
```

- `tools/camera_hub.py` 部署在 `master`（<SERVER_HOST>:9800），**按需启动**：
  有人看才拉流，无人观看 120 秒自动回收；连续失败 5 次熔断，改为 5 分钟重试一次。
- 前端通过 `/api/streams` 自动发现中枢摄像头，有流就用实时画面，没有才退回模拟画面。
- 每间教室有前后两路，主界面用「前 / 后」按钮切换。
- **画质档位**：`/stream/<id>?quality=low|medium|high`、`/snap/<id>.jpg?quality=...`

| 档位 | 来源 | 输出 | 说明 |
|---|---|---|---|
| `low`（流畅 480P） | 子码流 subtype=1 | 586×480 | 默认档，适合多路同时看 |
| `medium`（标清 720P） | 主码流 subtype=0 | 1280×720 | 单路查看，细节更好 |
| `high`（高清 1080P） | 主码流 subtype=0 | 1920×1080 | 单路细看，带宽/CPU 最高 |

页面顶栏的「画质」下拉会把选择存到浏览器 localStorage，只影响**实时视频**（MJPEG），
不影响首页/截图墙的抓拍缩略图。中枢内部按 `教室@high` 维护独立拉流进程，空闲分别回收。

### 5.3 实测结果

| 项目 | 结果 |
|---|---|
| 摄像头总数 | 72 路（36 间教室 × 前后） |
| 账号可用 | **71 / 72** |
| 唯一失败 | `厚德楼102·后` `<HUB_HOST>` 连接超时（疑似摄像头离线或 ONU 端口未供电） |
| 出图分辨率 | 流畅 586×480 / 标清 1280×720 / 高清 1920×1080，约 6–8 fps |
| 服务器负载 | 36 路低画质同时拉流时 load ≈ 2.6（56 核）；高清档建议单路/少量使用 |

### 5.4 常用命令

```bash
# 服务器上重启取流中枢（master）
ssh sdnu-root 'bash /opt/start_hub.sh'

# 查看状态（画质变体以 教室@high 形式出现）
curl http://<SERVER_HOST>:9800/health

# 三档抓拍对比（同一间教室）
curl -o /tmp/low.jpg  "http://<SERVER_HOST>:9800/snap/教学4楼4230.jpg?quality=low"
curl -o /tmp/mid.jpg  "http://<SERVER_HOST>:9800/snap/教学4楼4230.jpg?quality=medium"
curl -o /tmp/high.jpg "http://<SERVER_HOST>:9800/snap/教学4楼4230.jpg?quality=high"
file /tmp/low.jpg /tmp/mid.jpg /tmp/high.jpg

# 更新取流中枢（改了 camera_hub.py 后）
scp tools/camera_hub.py sdnu-root:/opt/camera_hub.py
ssh sdnu-root 'systemctl restart camera-hub'

# 重新探测全部摄像头（密码在 data/cameras.json）
python3 tools/probe_cameras.py --user admin --password '******'

# 重新生成 72 路配置
python3 tools/make_camera_config.py --user admin --password '******' --subtype 1
cat data/cameras.json | ssh sdnu-root 'cat > /opt/cameras.json'
```

开机自启（可选）：把下面存成 `/etc/systemd/system/camera-hub.service` 后
`systemctl enable --now camera-hub`。

```ini
[Unit]
Description=Camera Hub (RTSP -> MJPEG)
After=network.target

[Service]
WorkingDirectory=/opt
ExecStart=/usr/bin/python3 -u /opt/camera_hub.py --config /opt/cameras.json --port 9800
Restart=always

[Install]
WantedBy=multi-user.target
```

## 五点五、后摄像头机位评估（人脸识别选址）

2026-10-22 对 36 间教室的后摄像头实拍了两轮（1080p 主码流，每间 8-19 帧），
用 YuNet 正脸检测 + SSD 人体检测 + 讲台几何目测，给出「机位离讲台远近」的分级：

- **机位近 13 间**（教师站位人脸 ≥50px，可直接建库识别）：厚德楼307/309、崇德楼220/320/322/324、教学4楼4205/4230、明德楼215、正德楼104/105/204/206
- **机位中距 10 间**（需正脸抓拍/超分）：厚德楼103/306、崇德楼114/207/218、教学4楼4304、明德楼220/310/319、正德楼103
- **机位远 10 间**（不建议作为主要识别教室）：厚德楼105/107、崇德楼107/116、教学4楼4209/4211、明德楼108/110、正德楼106/108
- **故障 3 间**：厚德楼102（离线）、厚德楼106（画面全灰）、明德楼312（镜头对着窗户）

详见 **`docs/后摄像头机位评估.html`**（逐间缩略图 + 实测数据）。
复测命令：`python3 tools/build_camera_report.py`（先按原有流程重抓帧到 /tmp/facecheck/frames*）。

## 五点六、人脸识别核验（已上线）

### 6.1 数据源：教师照片底库

学校 PostgreSQL 视图 **`v_ykt_new_photo`**（<DB_HOST>:5432 / datav）提供一卡通证件照，
字段 `xgh`（工号）、`xm`（姓名）、`oriphoto`（JPEG bytea）。实测 42,386 条、41,934 人。
按本学期课表 67 位任课教师逐人查询，**67/67 全部命中且有照片**。

数据库只对校内服务器放行，本机拉取需先建 SSH 隧道：

```bash
ssh -f -N -L 15432:<DB_HOST>:5432 sdnu
export PGPASSWORD='...' YKT_PGHOST=127.0.0.1 YKT_PGPORT=15432 YKT_PGUSER=ssd_stm YKT_PGDATABASE=datav
python3 tools/fetch_teacher_photos.py --out data/teacher-photos
```

### 6.2 模型选型

| 环节 | 选型 | 说明 |
|---|---|---|
| 人脸检测 | **YuNet**（2023mar） | OpenCV 官方，1080p 画面里稳定；教师脸 48–73 / 34–37 / 26–27px |
| 对齐 | **SFace alignCrop** | 5 点关键点对齐到 112×112 |
| 特征提取 | **ArcFace w600k_r50** | InsightFace，512 维；比 SFace 区分度高 |
| 比对 | 余弦相似度 | 特征 L2 归一化后点积 |

在 67 人底库上的实测对比（同一批证件照）：

| 模型 | 底库 top-1 | 同人最低分 | 异人最高分 | 实拍 top1 |
|---|---|---|---|---|
| SFace 2021dec（128 维） | 67/67 | 1.000 | **0.443** | 0.327（偏弱） |
| ArcFace w600k_r50（512 维） | 67/67 | 1.000 | **0.347** | **0.425–0.621** |

因此正式链路用 **YuNet + ArcFace**：近/中距机位核验阈值 **0.40**，远距机位分数偏低，阈值取 **0.44**。
ArcFace 用 `cv2.dnn.readNetFromONNX` 直接推理，不依赖 onnxruntime/insightface。

> **与项目书流程对齐**：项目书图 4/图 8/图 10 的设计是「监控图像 → YOLOv3 检测教师 → 特征提取 → 相似度度量 → 输出身份」，
> 属于**决策点的一次识别**，不是持续跟踪。本系统保留这个单次识别流程，用 YuNet + ArcFace 作为工程化替代
> （原 PRLF 模型权重与 SDNU2019 数据集未随项目移交），识别成功一次即固定结果。

### 6.3 识别流程

```
课表缓存 → 33 间教室（后摄像头，按机位远近配置采样参数）
        → 有课的教室识别一次并固定结果；无课表教室每小时最多识别 2 次
        → RTSP 主码流 subtype=0（1080p）短时抓取多帧
        → YuNet 检测最大人脸 → SFace 对齐 → ArcFace 提特征
        → 1:1 核验课表教师 + 1:N 找出讲台实际是谁
        → data/face-status.json（最新状态）/ data/face-events/*.jsonl（事件）/ 截图
```

按摄像头机位远近自动调整采样参数（实测正脸宽度：近 48–73px / 中距 34–37px / 远距 26–27px）：

| 机位 | 最小人脸 | 采样帧数 | 阈值 | 说明 |
|---|---|---|---|---|
| 近 | 36px | 6 | 0.40 | 讲台距机位近，可直接核验 |
| 中距 | 30px | 5 | 0.40 | 需正脸 |
| 远距 | 24px | 4 | 0.44 | 结果仅作参考 |

人脸识别状态（单次识别）：

| 状态 | 条件 | 页面显示 |
|---|---|---|
| `match` | top1 是课表教师且 ≥ 阈值 | 人脸已核验 |
| `mismatch` | top1 是另一位教师且 ≥ 阈值 | 人脸不符（讲台：XXX） |
| `identified` | 无课表数据，但 1:N 认出是底库教师 | 已识别 |
| `uncertain` | 低于阈值但在提示区间 | 待确认 |
| `unidentified` | 低于提示阈值 | 未识别 |
| `pending` | 等待下一次重试 | 待识别 |
| `no_face` | 有课但没抓到可识别人脸 | 未检出人脸（可能背对摄像头） |
| `no_schedule` | 教室没有课表数据，本节未检出人脸 | 无课表数据 |
| `no_reference` | 课表教师不在底库 | 底库无照片 |
| `no_class` | 本节无课 | 未采样 |

**实测案例（2026-10-22 第 8 节，教学四楼4230）**：课表为蔡亮亮《班级组织与管理》，
实拍连续采样全部指向 **包丹丹**（平均 0.49、最高 0.62；蔡亮亮仅 0.04），
且投影内容是包丹丹的《中外教育史》——系统正确报出「人脸不符」。

### 6.4 服务与接口

| 服务 | 端口 | 说明 |
|---|---|---|
| `face-worker.service` | — | 人脸识别 worker（33 间教室），`/opt/face/python`（Python 3.11 + OpenCV 4.10） |
| `reid-web.service` | 8090 | 页面 + 课表/刷卡/人脸 API |

worker 默认单次识别：每节课抓到确定身份即固定，未抓到时每 60 秒重试、最多 8 次；无课表教室 7:00–21:00 每小时最多识别 2 次。

```bash
systemctl status face-worker
journalctl -u face-worker -n 50 --no-pager
systemctl restart face-worker

# 重建底库
python3 tools/build_face_db.py            # 本地，输出 data/face-db.json

# 单轮调试（本地）
python3 tools/face_worker.py --root . --cameras data/cameras.json --rooms 教学4楼4230 --once
```

新增接口：

| 接口 | 说明 |
|---|---|
| `GET /api/face/status` | worker 心跳、底库元信息、各教室最新结果 |
| `GET /api/face/events?date=&room=&limit=` | 识别事件 |
| `GET /api/face/photo/<工号>` | 教师证件照 |
| `GET /api/face/snap/<文件名>` | 识别截图 |

页面：新增菜单 **人脸识别 → 人脸识别核验**（`#/face`）；实时查询页画面左上角显示识别浮层，
下方显示课表教师 / 讲台识别的照片、相似度与证据截图。

> 人脸数据只用于校内教学管理；worker 只抓后摄像头、只在上课时间采样，截图保存在服务器本地。



```
jiankong/
├── server.py                 # 纯标准库服务：静态页 + 两个接口代理 + 缓存 + 判定
├── start.sh
├── web/                      # 前端（原生 JS，无构建）
│   ├── index.html
│   └── assets/{style.css,app.js}
├── tools/
│   ├── build_classrooms.py    # Excel → data/classrooms.json（含接口教室名匹配）
│   ├── build_device_map.py    # 刷卡记录 + 课表 → data/device-rooms.json（设备→教室）
│   ├── fetch_teacher_photos.py # 一卡通照片视图 → data/teacher-photos/
│   ├── build_face_db.py       # 证件照 → ArcFace 特征库 data/face-db.json
│   ├── face_worker.py         # 课堂抓帧 + 人脸识别 worker（部署在 master）
│   ├── make_camera_config.py  # 教室清单 → data/cameras.json（72 路 RTSP 配置）
│   ├── probe_cameras.py       # 批量验证摄像头账号/通道（RTSP Digest，纯标准库）
│   └── camera_hub.py          # 取流中枢（部署在 master）
├── data/
│   ├── classrooms.json        # 36 间教室 + 前后摄像头 IP
│   ├── device-rooms.json      # 读卡设备 → 教室 的推断映射（含票数/置信度）
│   ├── cameras.json           # 72 路摄像头配置（含账号，勿外传）
│   ├── teacher-photos/        # 67 位教师证件照 + manifest.json
│   ├── face-db.json           # 67 人 ArcFace 特征库
│   ├── face-status.json       # worker 写的各教室最新核验结果
│   ├── face-events/           # 识别事件（按天 JSONL）
│   ├── face-snaps/            # 识别截图证据
│   ├── models/                # YuNet / SFace / ArcFace ONNX
│   ├── streams.json           # 手工视频源映射（可留空，自动发现）
│   ├── probe-result.json      # 最近一次探测结果
│   └── cache/                 # 按天缓存：schedule-YYYY-MM-DD.json / cards-YYYY-MM-DD.json
└── docs/screenshots/
```

## 七、已知限制

- **联合判定是证据链，不是 100% 确认**：「正常上课」要求刷卡、人脸、课表三者一致；人脸未确认时按刷卡降级；
  「代课 / 借卡」仍需教务确认，人脸只能说明讲台上是谁；
- **无刷卡且无人脸时显示「待核实」**：不判缺课；教师整节课没回头、教室没开摄像头或读卡设备覆盖不到，都会落到这个状态；
- **读卡设备覆盖不全**：全天空 2688 节课里约 55% 的教室没有读卡设备或当天无人刷卡；
- **设备→教室映射靠投票**：296 台设备中 238 台高置信，低票数的教室名可能不准；
- **当天数据可能为空**：刷卡接口的当日数据不是实时写入，10-22 上午查询时最新记录仍停在 10-21 22:30，
  此时判定会退化为「正常上课（仅刷卡）」或「待核实」，属正常；
- 多媒体中控开关机日志仍未接入，因此**主动不输出「未使用多媒体」细分**，不是漏做；
- **人脸核验覆盖 33 间教室的后摄像头**：每节课整节课内每 30 秒等待一次正脸，抓到一次即固定；
  如果整节课都没回头，按刷卡降级或待核实，不判缺课；
- **远距机位教室**：正脸只有 26–27px，阈值已提高到 0.44，结果仅作参考，不建议作为考核依据；
- **人脸未识别**：底库只有 67 位课表教师，底库外的代课老师会显示「人脸未识别」，此时优先看刷卡记录并请教务核实；
- **底库只有 67 位教师**：来自 13 间有课表的教室；其余 20 间教室没有课表数据，无法做 1:1 核验，但每小时最多 2 次的 1:N 仍可认出底库里的教师；
- 人脸相似度阈值（近/中距 0.40、远距 0.44）是按当前 67 人底库标定的，底库扩大后应重新评估（底库自检会输出异人最高分）；
- 远程开启数据仍是演示数据；
- 高清档走 1080p 主码流，单路约 300 KB/帧、6 fps；多路同时开高清会明显增加带宽和服务器负载，建议单路查看；
- `厚德楼102·后`（<HUB_HOST>）离线，页面切到该路会一直显示最后一帧或空白，需现场检查；
- 未匹配课表的 23 间教室没有排课数据可关联（教务数据缺口，非页面问题）；
- 课表接口单次约 14 秒，首次拉取一天需 3 次分页，之后走缓存秒开；刷卡接口约 1~2 秒。
