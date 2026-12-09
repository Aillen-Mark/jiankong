/* 把「36 间教室 + 每间的最佳抓拍」注入 tools/seat_entry.html
   用法：node tools/build_seat_entry.js [--date 2026-11-01] [--base http://<SERVER_HOST>:8090]
   输入：data/classrooms.json（教室、楼栋、前摄像头 IP）
         data/fixtures/attendance-<date>.trim.json（当天每间教室「识别人数最多」的那一帧）
   幂等：只替换 <script id="seat-data"> 的内容，可反复执行。 */
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '..');
const args = process.argv.slice(2);
const arg = (k, d) => { const i = args.indexOf('--' + k); return i >= 0 ? args[i + 1] : d; };
const date = arg('date', '2026-11-01');
const base = arg('base', 'http://<SERVER_HOST>:8090').replace(/\/+$/, '');

const cls = JSON.parse(fs.readFileSync(path.join(ROOT, 'data', 'classrooms.json'), 'utf8'));
const rows = JSON.parse(fs.readFileSync(path.join(ROOT, 'data', 'fixtures', 'attendance-' + date + '.trim.json'), 'utf8')).rows;

const best = new Map();
rows.forEach((r) => {
  if (r.status !== 'ok' || !r.snapUrl) return;
  const cur = best.get(r.room);
  if (!cur || Number(r.present) > Number(cur.p)) best.set(r.room, { u: r.snapUrl, at: r.createdAt, p: Number(r.present) });
});

const rooms = cls.rooms.map((x) => ({ name: x.name, building: x.building, size: x.size || '', frontIp: x.frontIp || '' }));
const snaps = {};
rooms.forEach((r) => { if (best.has(r.name)) snaps[r.name] = best.get(r.name); });

const payload = { generatedAt: new Date().toISOString(), snapDate: date, snapBase: base, rooms: rooms, snaps: snaps };
const page = path.join(ROOT, 'tools', 'seat_entry.html');
const html = fs.readFileSync(page, 'utf8');
const json = JSON.stringify(payload);
const re = /(<script id="seat-data" type="application\/json">)[\s\S]*?(<\/script>)/;
if (!re.test(html)) throw new Error('页面里找不到 <script id="seat-data"> 标记');
fs.writeFileSync(page, html.replace(re, (m, a, b) => a + json + b), 'utf8');

console.log('注入完成：' + rooms.length + ' 间教室，' + Object.keys(snaps).length + ' 间有抓拍');
const miss = rooms.filter((r) => !snaps[r.name]).map((r) => r.name);
if (miss.length) console.log('无抓拍：' + miss.join('、'));
console.log('页面：' + page + '（' + (Buffer.byteLength(json) / 1024).toFixed(1) + ' KB 数据）');
