/* 设计效果图验收脚本：一次跑完 sheji.md §9 的可自动检查项
   用法：
     node tools/verify_design.js                      # 默认 http://127.0.0.1:8137/attendance-v2-design.html
     node tools/verify_design.js --url <URL> --chrome <path>
   检查项：
     1. 4 种组合（1920/1440 × 值班屏/汇报屏）零 console error、整页不滚动不裁切
     2. 页面正文不出现任何 %（没有座位数就不许有百分比）
     3. 术语红线：出勤率 / 应到 / 缺勤率 / 置信度 不得出现
     4. 页面数字 = 夹具独立重算（记录/教室/峰值/中位/格子/0 人/无课表/座位数）
     5. 交互：点格子开抽屉、Esc 关、证据图加载成功
     6. 零外部依赖：资源请求只允许本机页面与证据图主机
   退出码：0 全通过；1 有失败项。 */
const { spawn } = require('child_process');
const fs = require('fs');
const path = require('path');
const http = require('http');
const os = require('os');

const args = process.argv.slice(2);
const arg = (k, d) => { const i = args.indexOf('--' + k); return i >= 0 ? args[i + 1] : d; };
const URL_ = arg('url', 'http://127.0.0.1:8137/attendance-v2-design.html');
const CHROME = arg('chrome', 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe');
const ROOT = path.resolve(__dirname, '..');
const PORT = 9700 + Math.floor(Math.random() * 200);

const results = [];
const add = (ok, name, detail) => { results.push({ ok: ok, name: name, detail: detail }); };

/* ---------- 1. 夹具独立重算（不读页面，直接读 JSON） ---------- */
function fixtureStats(file) {
  const rows = JSON.parse(fs.readFileSync(file, 'utf8')).rows;
  const num = (v) => (v == null ? null : Number(v));
  const ok = rows.filter((r) => r.status === 'ok' && r.present != null);
  const vals = ok.map((r) => num(r.present));
  const med = (a) => { const b = a.slice().sort((x, y) => x - y); const m = b.length >> 1; return b.length % 2 ? b[m] : (b[m - 1] + b[m]) / 2; };
  const cell = new Map();
  ok.forEach((r) => {
    const t = new Date(String(r.start || r.createdAt).replace(' ', 'T'));
    if (isNaN(t.getTime())) return;
    const k = r.room + '|' + t.getHours();
    const cur = cell.get(k);
    if (!cur || String(r.createdAt) > String(cur.createdAt)) cell.set(k, r);
  });
  const slots = Array.from(cell.values());
  return {
    records: rows.length,
    rooms: new Set(rows.map((r) => r.room)).size,
    peak: Math.max.apply(null, vals),
    median: med(vals),
    slots: slots.length,
    slotLe2: slots.filter((r) => num(r.present) <= 2).length,
    slotZero: slots.filter((r) => num(r.present) === 0).length,
    noCourse: rows.filter((r) => !r.courseName).length,
    withCapacity: rows.filter((r) => Number(r.capacity) > 0).length,
    fail: rows.filter((r) => r.status !== 'ok').length,
  };
}

/* ---------- 2. 极简 CDP ---------- */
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

async function withPage(fn) {
  const profile = path.join(os.tmpdir(), 'av2-verify-' + PORT);
  const chrome = spawn(CHROME, ['--headless=new', '--no-sandbox', '--disable-gpu', '--hide-scrollbars',
    '--disable-extensions', '--mute-audio', '--remote-debugging-port=' + PORT,
    '--user-data-dir=' + profile, 'about:blank'], { stdio: 'ignore' });
  try {
    let target = null;
    for (let i = 0; i < 60; i++) {
      try { const l = await getJSON('/json/list'); target = l.find((t) => t.type === 'page'); if (target) break; } catch (e) {}
      await sleep(150);
    }
    if (!target) throw new Error('Chrome DevTools 未就绪');
    const ws = new WebSocket(target.webSocketDebuggerUrl);
    let id = 0; const pending = new Map(); const errors = [];
    ws.addEventListener('message', (ev) => {
      const m = JSON.parse(ev.data);
      if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); return; }
      if (m.method === 'Runtime.exceptionThrown') errors.push('异常: ' + (m.params.exceptionDetails.exception || {}).description);
      if (m.method === 'Runtime.consoleAPICalled' && m.params.type === 'error') errors.push('console.error: ' + m.params.args.map((a) => a.value || a.description).join(' '));
      if (m.method === 'Log.entryAdded' && m.params.entry.level === 'error') errors.push('log: ' + m.params.entry.text);
    });
    const send = (method, params) => new Promise((r) => { const mid = ++id; pending.set(mid, r); ws.send(JSON.stringify({ id: mid, method: method, params: params || {} })); });
    await new Promise((r) => ws.addEventListener('open', r));
    await send('Runtime.enable'); await send('Log.enable'); await send('Page.enable');
    return await fn({ send, errors });
  } finally {
    try { chrome.kill(); } catch (e) {}
  }
}

async function evalIn(page, expr) {
  const r = await page.send('Runtime.evaluate', { expression: expr, returnByValue: true, awaitPromise: true });
  if (r.result && r.result.exceptionDetails) throw new Error('页面 JS 报错: ' + JSON.stringify(r.result.exceptionDetails.text));
  return r.result.result.value;
}

(async () => {
  const stat = fixtureStats(path.join(ROOT, 'data', 'fixtures', 'attendance-2026-11-01.trim.json'));
  add(stat.records === 281, '夹具：记录数 281', JSON.stringify(stat));

  await withPage(async (page) => {
    const combos = [
      { name: '1920 值班屏', w: 1920, h: 1080, q: '' },
      { name: '1920 汇报屏', w: 1920, h: 1080, q: '?skin=report' },
      { name: '1440 值班屏', w: 1440, h: 900, q: '' },
      { name: '1440 汇报屏', w: 1440, h: 900, q: '?skin=report' },
    ];
    for (const c of combos) {
      page.errors.length = 0;
      await page.send('Emulation.setDeviceMetricsOverride', { width: c.w, height: c.h, deviceScaleFactor: 1, mobile: false });
      await page.send('Page.navigate', { url: URL_ + c.q });
      await sleep(900);
      const m = await evalIn(page, 'JSON.stringify({doc:document.documentElement.scrollWidth+"/"+document.documentElement.clientWidth,app:(function(d){return d.scrollHeight+"/"+d.clientHeight})(document.querySelector(".av2-app")),pct:(document.body.innerText.match(/%/g)||[]).length,bad:["出勤率","应到","缺勤率","置信度"].filter(t=>document.body.innerText.includes(t)),cards:[".av2-gridcard",".av2-rank",".av2-feed",".av2-chart",".av2-kouju"].map(s=>document.querySelectorAll(s+" .av2-card-h").length)})');
      const o = JSON.parse(m);
      add(page.errors.length === 0, c.name + ' · 控制台零报错', page.errors.slice(0, 3).join(' | '));
      add(o.doc.split('/')[0] === o.doc.split('/')[1], c.name + ' · 无横向滚动', o.doc);
      add(o.app.split('/')[0] === o.app.split('/')[1], c.name + ' · 无整页裁切', o.app);
      add(o.pct === 0, c.name + ' · 正文无百分号', String(o.pct));
      add(o.bad.length === 0, c.name + ' · 术语红线', o.bad.join(','));
      add(o.cards.join(',') === '1,1,1,1,1', c.name + ' · 五个区块都渲染', o.cards.join(','));
    }

    /* 数字一致性（在 1920 值班屏下取） */
    await page.send('Emulation.setDeviceMetricsOverride', { width: 1920, height: 1080, deviceScaleFactor: 1, mobile: false });
    await page.send('Page.navigate', { url: URL_ });
    await sleep(900);
    const chk = JSON.parse(await evalIn(page, 'JSON.stringify(window.AV2.check())'));
    add(chk.记录数 === stat.records, '数字：记录数一致', chk.记录数 + ' vs ' + stat.records);
    add(chk.教室数 === stat.rooms, '数字：教室数一致', chk.教室数 + ' vs ' + stat.rooms);
    add(chk.峰值 === stat.peak, '数字：峰值一致', chk.峰值 + ' vs ' + stat.peak);
    add(chk.中位 === stat.median, '数字：中位一致', chk.中位 + ' vs ' + stat.median);
    add(chk.失败 === stat.fail, '数字：采集失败一致', chk.失败 + ' vs ' + stat.fail);
    add(chk.无课表 === stat.noCourse, '数字：无课表条数一致', chk.无课表 + ' vs ' + stat.noCourse);
    add(chk.有座位数 === stat.withCapacity, '数字：有座位数一致', chk.有座位数 + ' vs ' + stat.withCapacity);

    const dom = JSON.parse(await evalIn(page, 'JSON.stringify({cells:document.querySelectorAll(".av2-cell[data-room]").length,nodata:document.querySelectorAll(".av2-cell.nodata").length,feed:[...document.querySelectorAll(".av2-fi")].map(e=>parseInt(e.querySelector("b").textContent,10)),rank:[...document.querySelectorAll(".av2-rk .vv")].map(e=>parseInt(e.textContent,10)),sumNote:document.body.innerText.includes("不做合计")||document.body.innerText.includes("不求和")})'));
    add(dom.cells === stat.slots, '数字：矩阵格子数 = 夹具时段数', dom.cells + ' vs ' + stat.slots);
    add(dom.nodata === stat.rooms * 9 - stat.slots, '数字：无采样格子数', dom.nodata + ' vs ' + (stat.rooms * 9 - stat.slots));
    add(dom.feed[1] === stat.slotLe2, '数字：≤2 人时段数', dom.feed[1] + ' vs ' + stat.slotLe2);
    add(dom.rank[0] === stat.peak, '数字：排行第一名 = 峰值', dom.rank[0] + ' vs ' + stat.peak);
    add(dom.rank.every((v, i, a) => i === 0 || a[i - 1] >= v), '数字：排行是降序', dom.rank.join(','));
    add(dom.sumNote === true, '口径：页面明写不做合计', '');

    /* 交互 */
    await evalIn(page, 'document.querySelector(".av2-cell[data-room]").click()');
    await sleep(400);
    const open = JSON.parse(await evalIn(page, 'JSON.stringify({on:document.getElementById("av2Drawer").classList.contains("on"),img:(function(){const i=document.querySelector("#av2Drawer img");return i?i.naturalWidth:0})()})'));
    add(open.on === true, '交互：点格子打开抽屉', '');
    add(open.img > 0, '交互：证据图加载成功', 'naturalWidth=' + open.img);
    await page.send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 });
    await sleep(300);
    const closed = await evalIn(page, 'document.getElementById("av2Drawer").classList.contains("on")');
    add(closed === false, '交互：Esc 关闭抽屉', '');

    /* 外部依赖 */
    const res = JSON.parse(await evalIn(page, 'JSON.stringify(performance.getEntriesByType("resource").map(r=>r.name))'));
    const outside = res.filter((u) => !/^http:\/\/(127\.0\.0\.1|172\.27\.24\.25)[:/]/.test(u));
    add(outside.length === 0, '依赖：无外域资源请求', outside.slice(0, 5).join(' '));
  });

  /* ---------- 汇总 ---------- */
  const bad = results.filter((r) => !r.ok);
  results.forEach((r) => console.log((r.ok ? '  ✓ ' : '  ✗ ') + r.name + (r.detail ? '  [' + r.detail + ']' : '')));
  console.log('\n' + (bad.length ? '失败 ' + bad.length + ' / ' + results.length : '全部通过 ' + results.length + ' 项'));
  process.exit(bad.length ? 1 : 0);
})().catch((e) => { console.error('验收脚本异常：', e && e.message); process.exit(1); });
