/* 把「线上真实快照」注入设计效果图页（单文件交付，页面不依赖 fetch）
   用法：
     node tools/inject_design_fixture.js                 # 默认 data/fixtures/attendance-2026-11-01.trim.json
     node tools/inject_design_fixture.js --date 2026-11-01
   行为：把 web/attendance-v2-design.html 里 <script id="av2-fixture"> 的内容整体替换成夹具 JSON。
   幂等：可反复执行；不会动文件其余部分（不重新格式化、不重排 HTML）。 */
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '..');
const args = process.argv.slice(2);
const di = args.indexOf('--date');
const date = di >= 0 ? args[di + 1] : '2026-11-01';

const page = path.join(ROOT, 'web', 'attendance-v2-design.html');
const fixture = path.join(ROOT, 'data', 'fixtures', `attendance-${date}.trim.json`);

if (!fs.existsSync(page)) throw new Error('页面不存在：' + page);
if (!fs.existsSync(fixture)) throw new Error('夹具不存在，先跑 tools/build_design_fixture.js：' + fixture);

const html = fs.readFileSync(page, 'utf8');
const data = JSON.parse(fs.readFileSync(fixture, 'utf8'));
const json = JSON.stringify(data);

const re = /(<script id="av2-fixture" type="application\/json">)[\s\S]*?(<\/script>)/;
if (!re.test(html)) throw new Error('页面里找不到 <script id="av2-fixture"> 标记');

const out = html.replace(re, (m, a, b) => a + json + b);
fs.writeFileSync(page, out, 'utf8');

console.log('注入完成');
console.log('  页面 :', path.relative(ROOT, page), (Buffer.byteLength(out) / 1024).toFixed(1) + ' KB');
console.log('  夹具 :', path.relative(ROOT, fixture), (Buffer.byteLength(json) / 1024).toFixed(1) + ' KB');
console.log('  记录 :', data.rows.length, '条 · date =', data.date);
