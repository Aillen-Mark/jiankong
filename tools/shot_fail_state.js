/* 用「真实快照 + 临时注入 1 条采集失败记录」生成失败态截图
   —— 只用于设计效果图的第三态留证；不修改交付文件、不写 data/
   做法：读 web/attendance-v2-design.html → 把内嵌夹具里第一条记录改成 no_camera/present=null
        → 写到工程外的临时目录 → 起临时静态服务 → 截图 → 清理
   用法：node tools/shot_fail_state.js [--out shots/design-fail-state-1920.png] */
const fs = require('fs');
const path = require('path');
const os = require('os');
const http = require('http');
const { spawn } = require('child_process');

const ROOT = path.resolve(__dirname, '..');
const args = process.argv.slice(2);
const arg = (k, d) => { const i = args.indexOf('--' + k); return i >= 0 ? args[i + 1] : d; };
const OUT = path.resolve(ROOT, arg('out', 'shots/design-fail-state-1920.png'));
const CHROME = arg('chrome', 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe');
const PORT = 9411;

const src = fs.readFileSync(path.join(ROOT, 'web', 'attendance-v2-design.html'), 'utf8');
const re = /(<script id="av2-fixture" type="application\/json">)([\s\S]*?)(<\/script>)/;
const m = re.exec(src);
if (!m) throw new Error('页面里找不到夹具标记');
const data = JSON.parse(m[2]);
/* 只改第一条 ok 记录：模拟「无摄像头」，其余 280 条保持原样 */
const victim = data.rows.find((r) => r.status === 'ok' && r.room === '崇德楼107');
if (!victim) throw new Error('找不到用于注入的记录');
Object.assign(victim, { status: 'no_camera', present: null, confidence: 0, counts: [], snapUrl: '' });

const tmp = path.join(os.tmpdir(), 'av2-failshot-' + Date.now());
fs.mkdirSync(tmp, { recursive: true });
const page = src.replace(re, (x, a, b, c) => a + JSON.stringify(data) + c);
fs.writeFileSync(path.join(tmp, 'attendance-v2-design.html'), page, 'utf8');

const server = http.createServer((req, res) => {
  const f = path.join(tmp, 'attendance-v2-design.html');
  if (!fs.existsSync(f)) { res.writeHead(404); return res.end(); }
  res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
  res.end(fs.readFileSync(f));
}).listen(PORT, async () => {
  const child = spawn(process.execPath, [path.join(ROOT, 'tools', 'cdp_shot.js'),
    '--url', 'http://127.0.0.1:' + PORT + '/attendance-v2-design.html',
    '--out', OUT, '--width', '1920', '--height', '1080'], { stdio: 'inherit' });
  child.on('exit', (code) => {
    server.close();
    try { fs.rmSync(tmp, { recursive: true, force: true }); } catch (e) {}
    console.log('失败态截图：' + OUT + '（临时注入，非交付数据）');
    process.exit(code || 0);
  });
});
