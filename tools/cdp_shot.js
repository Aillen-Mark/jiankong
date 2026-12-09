/* 用 Chrome DevTools Protocol 截图 + 抓控制台错误（Windows / 无依赖，Node 22+ 自带 WebSocket）
   用途：设计效果图验收——固定 1920×1080 / 1440×900 出图，并确保 Chrome 控制台零报错。
   用法：
     node tools/cdp_shot.js --url http://127.0.0.1:8137/attendance-v2-design.html --out shots/x.png
     node tools/cdp_shot.js --url ... --width 1440 --height 900 --out shots/y.png
     node tools/cdp_shot.js --url "...?skin=report" --out shots/z.png
     node tools/cdp_shot.js --url ... --eval "JSON.stringify(window.AV2.check())"      # 只求值不截图
   参数：--width --height --wait(ms) --eval --out --full(整页截图)
   退出码：捕获到 console error / 未捕获异常时为 2（方便卡验收）。 */
const { spawn } = require('child_process');
const fs = require('fs');
const path = require('path');
const http = require('http');

const args = process.argv.slice(2);
const arg = (k, d) => { const i = args.indexOf('--' + k); return i >= 0 ? args[i + 1] : d; };
const has = (k) => args.indexOf('--' + k) >= 0;

const URL_ = arg('url');
const OUT = arg('out', '');
const W = Number(arg('width', 1920));
const H = Number(arg('height', 1080));
const WAIT = Number(arg('wait', 900));
const EVAL = arg('eval', '');
const PORT = Number(arg('port', 9333 + Math.floor(Math.random() * 400)));
const CHROME = arg('chrome', 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe');

if (!URL_) { console.error('缺 --url'); process.exit(1); }

const profile = path.join(require('os').tmpdir(), 'av2-cdp-' + PORT);
const chrome = spawn(CHROME, [
  '--headless=new', '--no-sandbox', '--disable-gpu', '--hide-scrollbars',
  '--disable-extensions', '--disable-background-networking', '--mute-audio',
  '--remote-debugging-port=' + PORT,
  '--user-data-dir=' + profile,
  '--window-size=' + W + ',' + H,
  'about:blank',
], { stdio: 'ignore' });

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function getJSON(p) {
  return new Promise((resolve, reject) => {
    http.get({ host: '127.0.0.1', port: PORT, path: p }, (res) => {
      let b = '';
      res.on('data', (c) => (b += c));
      res.on('end', () => { try { resolve(JSON.parse(b)); } catch (e) { reject(e); } });
    }).on('error', reject);
  });
}

(async () => {
  let target = null;
  for (let i = 0; i < 60; i++) {
    try {
      const list = await getJSON('/json/list');
      target = list.find((t) => t.type === 'page');
      if (target) break;
    } catch (e) { /* 等 chrome 起来 */ }
    await sleep(150);
  }
  if (!target) throw new Error('连不上 Chrome DevTools');

  const ws = new WebSocket(target.webSocketDebuggerUrl);
  let id = 0;
  const pending = new Map();
  const errors = [];

  ws.addEventListener('message', (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.id && pending.has(msg.id)) { pending.get(msg.id)(msg); pending.delete(msg.id); return; }
    if (msg.method === 'Runtime.exceptionThrown') {
      const d = msg.params.exceptionDetails;
      errors.push('未捕获异常: ' + (d.exception && d.exception.description || d.text));
    }
    if (msg.method === 'Runtime.consoleAPICalled' && msg.params.type === 'error') {
      errors.push('console.error: ' + msg.params.args.map((a) => a.value || a.description || '').join(' '));
    }
    if (msg.method === 'Log.entryAdded' && msg.params.entry.level === 'error') {
      errors.push('log: ' + msg.params.entry.text);
    }
  });

  const send = (method, params) => new Promise((resolve) => {
    const mid = ++id;
    pending.set(mid, resolve);
    ws.send(JSON.stringify({ id: mid, method: method, params: params || {} }));
  });

  await new Promise((r) => ws.addEventListener('open', r));
  await send('Runtime.enable');
  await send('Log.enable');
  await send('Page.enable');
  await send('Emulation.setDeviceMetricsOverride', { width: W, height: H, deviceScaleFactor: 1, mobile: false });
  await send('Page.navigate', { url: URL_ });
  await sleep(WAIT);

  if (EVAL) {
    const r = await send('Runtime.evaluate', { expression: EVAL, returnByValue: true, awaitPromise: true });
    console.log('EVAL =>', JSON.stringify(r.result && r.result.result && r.result.result.value, null, 1));
  }

  if (OUT) {
    const shot = await send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: has('full') });
    fs.mkdirSync(path.dirname(OUT), { recursive: true });
    fs.writeFileSync(OUT, Buffer.from(shot.result.data, 'base64'));
    console.log('screenshot:', OUT, (fs.statSync(OUT).size / 1024).toFixed(0) + ' KB', W + 'x' + H);
  }

  if (errors.length) {
    console.log('控制台报错 ' + errors.length + ' 条：');
    errors.slice(0, 12).forEach((e) => console.log('  - ' + e));
  } else {
    console.log('控制台: 无 error');
  }

  ws.close();
  chrome.kill();
  process.exit(errors.length ? 2 : 0);
})().catch((e) => { console.error('FAILED', e && e.message); try { chrome.kill(); } catch (_) {} process.exit(1); });
