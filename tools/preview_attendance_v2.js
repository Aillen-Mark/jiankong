/* 仅用于本地预览重构原型的静态服务（不属于生产代码，不进部署）
   用法：
     node tools/preview_attendance_v2.js [port]                    # 读本地 data/attendance
     node tools/preview_attendance_v2.js [port] --api http://<SERVER_HOST>:8090
                                                                  # /api/* 反代到线上，用真实生产数据看效果
   · 静态：把 web/ 目录按原样发出
   · /api/attendance?date=  → 本地模式读 data/attendance/<date>.jsonl 转成 {rows:[...]}
     接口 404（日期无文件）时前端会自动切演示数据。 */
const http = require('http');
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '..');
const WEB = path.join(ROOT, 'web');
const ATT = path.join(ROOT, 'data', 'attendance');
const args = process.argv.slice(2);
const apiIdx = args.indexOf('--api');
const UPSTREAM = apiIdx >= 0 ? args[apiIdx + 1] : '';
const PORT = Number(args.find((a, i) => /^\d+$/.test(a) && (apiIdx < 0 || i !== apiIdx + 1)) || 8099);

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.ico': 'image/x-icon',
  '.woff2': 'font/woff2',
};

function json(res, code, obj) {
  const b = Buffer.from(JSON.stringify(obj));
  res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8', 'Content-Length': b.length });
  res.end(b);
}

function apiAttendance(url, res) {
  const date = url.searchParams.get('date') || '';
  if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) return json(res, 400, { ok: false, error: 'date required' });
  const file = path.join(ATT, date + '.jsonl');
  if (!fs.existsSync(file)) return json(res, 404, { ok: false, error: 'no such day' });
  const rows = fs.readFileSync(file, 'utf8')
    .split('\n')
    .map((s) => s.trim())
    .filter(Boolean)
    .map((s) => { try { return JSON.parse(s); } catch (e) { return null; } })
    .filter(Boolean);
  return json(res, 200, { date, total: rows.length, rows });
}

function proxy(url, res) {
  const target = UPSTREAM.replace(/\/+$/, '') + url.pathname + (url.search || '');
  const lib = target.startsWith('https:') ? require('https') : require('http');
  const req = lib.get(target, { timeout: 30000 }, (r) => {
    const chunks = [];
    r.on('data', (c) => chunks.push(c));
    r.on('end', () => {
      const body = Buffer.concat(chunks);
      res.writeHead(r.statusCode || 502, {
        'Content-Type': r.headers['content-type'] || 'application/json; charset=utf-8',
        'Content-Length': body.length,
      });
      res.end(body);
    });
  });
  req.on('timeout', () => { req.destroy(new Error('upstream timeout')); });
  req.on('error', (e) => json(res, 502, { ok: false, error: 'proxy: ' + e.message }));
}

http.createServer((req, res) => {
  const url = new URL(req.url, 'http://' + (req.headers.host || 'localhost'));
  if (url.pathname.startsWith('/api/')) {
    if (UPSTREAM) return proxy(url, res);
    if (url.pathname === '/api/attendance') return apiAttendance(url, res);
    return json(res, 404, { ok: false, error: 'not implemented in preview' });
  }

  /* 证据图：/attendance-snaps/* 也反代到线上，本地预览才能看到抓拍（v3 抽屉要用） */
  if (UPSTREAM && url.pathname.startsWith('/attendance-snaps/')) return proxy(url, res);

  let rel = decodeURIComponent(url.pathname).replace(/^\/+/, '');
  if (!rel) rel = 'attendance-v2.html';
  const file = path.join(WEB, rel);
  if (!file.startsWith(WEB) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) {
    res.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' });
    return res.end('404 ' + rel);
  }
  const body = fs.readFileSync(file);
  res.writeHead(200, { 'Content-Type': MIME[path.extname(file).toLowerCase()] || 'application/octet-stream', 'Content-Length': body.length });
  res.end(body);
}).listen(PORT, () => {
  console.log('preview: http://127.0.0.1:' + PORT + '/attendance-v2.html');
  console.log('demo   : http://127.0.0.1:' + PORT + '/attendance-v2.html?demo=1');
  if (UPSTREAM) console.log('api    : 反代 ' + UPSTREAM + '（用真实线上数据看效果）');
});
