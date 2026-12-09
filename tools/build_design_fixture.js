/* 为设计效果图页（web/attendance-v2-design.html）准备「真实快照」夹具
   用法：
     node tools/build_design_fixture.js                     # 读 data/fixtures/attendance-2026-11-01.json
     node tools/build_design_fixture.js --date 2026-11-01
   做三件事：
     1) 从线上原始响应里裁掉页面用不到的字段（缩到 ~1/3），写 data/fixtures/attendance-<date>.trim.json
     2) 打印这份快照的真实统计（教室数 / 采样数 / 中位 / 最大 / 各时段中位），设计稿里的数字必须来自这里
     3) 结果只用于「效果图」，不参与生产、不写 data/attendance/
   红线：这里不做任何求和型派生指标（人数是瞬时存量），只输出 中位 / 分位 / 极值 / 计数。 */
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '..');
const args = process.argv.slice(2);
const di = args.indexOf('--date');
const date = di >= 0 ? args[di + 1] : '2026-11-01';

const raw = JSON.parse(fs.readFileSync(path.join(ROOT, 'data', 'fixtures', `attendance-${date}.json`), 'utf8'));
const rows = raw.rows || [];

const KEEP = ['date', 'room', 'period', 'start', 'createdAt', 'status', 'present', 'presentOrig',
  'corrected', 'confidence', 'counts', 'capacity', 'courseName', 'teacherName', 'college',
  'snapUrl', 'model', 'zonesUsed'];

const trim = rows.map((r) => {
  const o = {};
  KEEP.forEach((k) => { if (r[k] !== undefined) o[k] = r[k]; });
  return o;
});

const q = (a, p) => {
  if (!a.length) return null;
  const b = a.slice().sort((x, y) => x - y);
  const pos = (b.length - 1) * p;
  const lo = Math.floor(pos), hi = Math.ceil(pos);
  return lo === hi ? b[lo] : b[lo] + (b[hi] - b[lo]) * (pos - lo);
};
const med = (a) => q(a, 0.5);
const ok = rows.filter((r) => r.status === 'ok' && r.present != null);
const vals = ok.map((r) => r.present);
const rooms = Array.from(new Set(rows.map((r) => r.room)));
const hours = Array.from(new Set(rows.map((r) => r.createdAt.slice(11, 13)))).sort();
const byHour = {};
hours.forEach((h) => {
  const v = ok.filter((r) => r.createdAt.slice(11, 13) === h).map((r) => r.present);
  byHour[h] = { n: v.length, med: med(v), p25: q(v, 0.25), p75: q(v, 0.75), max: v.length ? Math.max.apply(null, v) : null };
});
const byRoom = {};
rooms.forEach((rm) => {
  const v = ok.filter((r) => r.room === rm).map((r) => r.present);
  byRoom[rm] = { n: rows.filter((r) => r.room === rm).length, med: med(v), max: v.length ? Math.max.apply(null, v) : null };
});

/* 页面矩阵的格子口径：教室 × 整点去重，同格取最近一次采样 */
const cellMap = new Map();
rows.forEach((r) => {
  if (r.status !== 'ok' || r.present == null) return;
  const h = String(r.createdAt || '').slice(11, 13);
  if (!h) return;
  const k = r.room + '|' + h;
  const cur = cellMap.get(k);
  if (!cur || String(r.createdAt) > String(cur.createdAt)) cellMap.set(k, r);
});
const slots = Array.from(cellMap.values());

const stat = {
  date,
  rooms: rooms.length,
  rows: rows.length,
  ok: ok.length,
  fail: rows.filter((r) => r.status !== 'ok').length,
  hours: hours,
  failedHours: hours.filter((h) => !byHour[h].n),
  presentMedian: med(vals),
  presentP25: q(vals, 0.25),
  presentP75: q(vals, 0.75),
  presentMax: Math.max.apply(null, vals),
  zeroSamples: vals.filter((v) => v === 0).length,
  le2Samples: vals.filter((v) => v <= 2).length,
  slots: slots.length,
  slotLe2: slots.filter((r) => r.present <= 2).length,
  slotZero: slots.filter((r) => r.present === 0).length,
  lowConf: rows.filter((r) => r.confidence > 0 && r.confidence < 0.5).length,
  zeroConf: rows.filter((r) => r.confidence === 0).length,
  noCourse: rows.filter((r) => !r.courseName).length,
  noCapacity: rows.filter((r) => !(r.capacity > 0)).length,
  lastAt: rows.map((r) => r.createdAt).sort().pop(),
  firstAt: rows.map((r) => r.createdAt).sort()[0],
  byHour,
  byRoom,
};

fs.writeFileSync(path.join(ROOT, 'data', 'fixtures', `attendance-${date}.trim.json`), JSON.stringify({ date, source: '线上快照 ' + date, rows: trim }, null, 0));
console.log(JSON.stringify(stat, null, 1));
