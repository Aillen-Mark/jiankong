/* ============================================================
   基于ReID的多媒体教师身份识别系统 · 前端
   数据：电子班牌_课表信息表接口（经 server.py 代理并缓存）
   ============================================================ */
'use strict';

// ---------------------------------------------------------------- 工具
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const pad = (n) => String(n).padStart(2, '0');
const todayISO = () => { const d = new Date(); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`; };
const hhmm = (s) => (s || '').slice(11, 16);
const WEEK = ['', '一', '二', '三', '四', '五', '六', '日'];

async function fetchJSON(url, opt) {
  const r = await fetch(url, opt);
  if (!r.ok) throw new Error(`${r.status} ${url}`);
  return r.json();
}

function debounce(fn, ms = 260) {
  let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); };
}

// ---------------------------------------------------------------- 状态
const S = {
  route: 'home',
  date: todayISO(),
  rows: [],            // 当日课表（已 enrich，含刷卡判定）
  cards: [],           // 当日刷卡记录
  cardSummary: null,
  cardTotal: 0,
  stats: null,
  classrooms: null,    // Excel 教室清单
  source: '',
  apiOk: null,
  live: { roomId: null, side: 'front', onlyRoom: false, page: 1, pageSize: 14, sortKey: 'start', sortDir: 1, selected: 0 },
  tbl: { page: 1, pageSize: 12, sortKey: 'start', sortDir: 1, filters: {} },
  face: null,           // /api/face/status
  faceEvents: [],       // /api/face/events
};

// 教室 -> 视频源（兼容 id / 教室名 / TEST- 前缀三种 key）
function streamOfRoom(r, side) {
  const m = (S.streams && S.streams.rooms) || {};
  if (side === 'back') {
    return m[r.name + '·后'] || m[r.id + '·后'] || null;
  }
  return m[r.id] || m[r.name] || m['TEST-' + r.name] || null;
}

const STATUS_KIND = {
  '正常上课': 'ok',
  '借卡上课': 'warn',
  '代课': 'info',
  '未刷卡': 'danger',
  '无刷卡数据': 'muted',
};

const FACE_KIND = {
  match: 'ok',
  mismatch: 'danger',
  uncertain: 'warn',
  identified: 'ok',
  no_reference: 'muted',
  no_face: 'muted',
  too_small: 'muted',
  error: 'danger',
  no_class: 'muted',
};

const FACE_LABEL = {
  match: '人脸已核验',
  mismatch: '人脸不符',
  uncertain: '待确认',
  identified: '已识别',
  no_reference: '底库无照片',
  no_face: '未检出人脸',
  too_small: '人脸过小',
  error: '摄像头异常',
  no_class: '本节无课',
};

function faceBadge(f, short = false) {
  if (!f) return '<span class="muted">—</span>';
  const kind = FACE_KIND[f.state] || 'muted';
  const label = FACE_LABEL[f.state] || f.state || '—';
  const name = (f.match && f.match.xm) || '';
  const extra = f.state === 'match' || f.state === 'mismatch' || f.state === 'identified'
    ? ` ${name}${f.score != null ? ' ' + Number(f.score).toFixed(2) : ''}`
    : '';
  return `<span class="badge ${kind}" title="${esc(f.note || label)}">${esc(short ? label.replace('人脸', '') : label)}${esc(extra)}</span>`;
}

function faceAvatar(xgh, xm, cls = '') {
  if (!xgh) return '';
  return `<img class="face-avatar ${cls}" src="/api/face/photo/${encodeURIComponent(xgh)}" alt="${esc(xm || '')}" title="${esc(xm || '')}" onerror="this.style.visibility='hidden'">`;
}

// ---------------------------------------------------------------- 数据加载
async function loadDay(date = S.date, force = false) {
  const q = `?date=${date}${force ? '&force=1' : ''}`;
  const data = await fetchJSON(`/api/schedule${q}`);
  S.date = date;
  S.rows = data.rows || [];
  S.source = data.source;
  S.cardTotal = data.cardTotal || 0;
  setApiState(true, data.source);
  return S.rows;
}

async function loadCards(date = S.date, force = false) {
  const q = `?date=${date}${force ? '&force=1' : ''}`;
  const data = await fetchJSON(`/api/cards${q}`);
  S.cards = data.rows || [];
  S.cardSummary = data.summary || null;
  S.deviceMap = data.deviceMap || null;
  return S.cards;
}

async function loadStats(date = S.date) {
  S.stats = await fetchJSON(`/api/stats?date=${date}`);
  if (S.stats.source) S.source = S.stats.source;
  return S.stats;
}

async function loadStreams() {
  if (S.streams) return S.streams;
  try { S.streams = await fetchJSON('/api/streams'); } catch { S.streams = { rooms: {} }; }
  return S.streams;
}

async function loadFaceStatus(force = false) {
  if (S.face && !force) return S.face;
  try {
    S.face = await fetchJSON('/api/face/status');
  } catch {
    S.face = S.face || { status: { rooms: {} }, db: {} };
  }
  return S.face;
}

async function loadFaceEvents(date = S.date, room = '') {
  try {
    const d = await fetchJSON(`/api/face/events?date=${date}&room=${encodeURIComponent(room)}&limit=300`);
    S.faceEvents = d.rows || [];
  } catch { S.faceEvents = []; }
  return S.faceEvents;
}

function faceOfRoom(r) {
  const rooms = (S.face && S.face.status && S.face.status.rooms) || {};
  if (!r) return null;
  return rooms[r.name] || rooms[r.apiName] ||
    Object.values(rooms).find((x) => x.room === r.name || (r.apiName && x.apiRoom === r.apiName)) || null;
}

async function loadClassrooms() {
  if (S.classrooms) return S.classrooms;
  S.classrooms = await fetchJSON('/api/classrooms');
  return S.classrooms;
}

function setApiState(ok, src) {
  const el = $('#apiState');
  if (!el) return;
  const label = { api: '实时', memory: '缓存', disk: '缓存', 'memory-stale': '缓存·后台刷新中', 'disk-stale': '缓存·后台刷新中', stale: '旧缓存' }[src] || src;
  el.textContent = ok ? `接口正常 · ${label}` : '接口异常 · 使用缓存';
  const dot = $('.side-foot .dot');
  if (dot) dot.className = 'dot ' + (ok ? 'ok' : 'err');
  const f = $('#footInfo');
  if (f) f.textContent = `数据来源：电子班牌课表接口 · ${S.rows.length || (S.stats && S.stats.total) || 0} 条 · ${S.date}`;
}

// ---------------------------------------------------------------- 模拟监控画面
class CameraSim {
  constructor(canvas, seed = 1) {
    this.c = canvas;
    this.ctx = canvas.getContext('2d');
    this.seed = seed;
    this.t = 0;
    this.people = Array.from({ length: 9 }, (_, i) => ({
      x: 0.12 + ((seed * 37 + i * 53) % 76) / 100,
      y: 0.42 + ((seed * 17 + i * 29) % 46) / 100,
      r: 0.022 + (((seed + i) % 5) / 1000),
      ph: (i * 1.7 + seed) % 6.28,
      vx: 0.0006 + ((i * 3 + seed) % 5) / 10000,
    }));
    this.running = true;
    canvas.width = 480;
    canvas.height = 270;
    this.draw();
    this.loop = this.loop.bind(this);
    requestAnimationFrame(this.loop);
  }

  loop(ts) {
    if (!this.running) return;
    this.t++;
    this.draw();
    requestAnimationFrame(this.loop);
  }

  draw() {
    const { ctx, c } = this;
    const W = c.width, H = c.height;
    // 教室背景
    const g = ctx.createLinearGradient(0, 0, 0, H);
    g.addColorStop(0, '#22303c');
    g.addColorStop(0.34, '#2c3c49');
    g.addColorStop(0.35, '#3a4b56');
    g.addColorStop(1, '#1b252d');
    ctx.fillStyle = g;
    ctx.fillRect(0, 0, W, H);

    // 黑板 / 投影幕布
    ctx.fillStyle = '#0f171e';
    ctx.fillRect(W * 0.16, H * 0.07, W * 0.68, H * 0.2);
    ctx.strokeStyle = '#5a6b77';
    ctx.lineWidth = 1;
    ctx.strokeRect(W * 0.16, H * 0.07, W * 0.68, H * 0.2);
    // 幕布上的冷光
    const gl = ctx.createRadialGradient(W * 0.5, H * 0.17, 6, W * 0.5, H * 0.17, W * 0.42);
    gl.addColorStop(0, 'rgba(150, 205, 235, .30)');
    gl.addColorStop(1, 'rgba(150, 205, 235, 0)');
    ctx.fillStyle = gl;
    ctx.fillRect(0, 0, W, H);

    // 讲台
    ctx.fillStyle = '#2a3740';
    ctx.fillRect(W * 0.38, H * 0.33, W * 0.24, H * 0.06);

    // 课桌（透视三排）
    for (let r = 0; r < 3; r++) {
      const y = 0.46 + r * 0.16;
      const x0 = 0.06 - r * 0.02, x1 = 0.94 + r * 0.02;
      const rows = 4 + r;
      for (let i = 0; i < rows; i++) {
        const x = x0 + (x1 - x0) * (i + 0.5) / rows;
        const w = (x1 - x0) / rows * 0.72;
        const h = 0.035 + r * 0.008;
        ctx.fillStyle = r % 2 ? '#33424c' : '#36454f';
        ctx.fillRect((x - w / 2) * W, y * H, w * W, h * H);
        // 椅背
        ctx.fillStyle = '#2b3843';
        ctx.fillRect((x - w / 2) * W, (y + h) * H, w * W, 0.018 * H);
      }
    }

    // 学生（缓慢移动的头部）
    this.people.forEach((p, i) => {
      const x = (p.x + Math.sin((this.t / 320) + p.ph) * 0.006) * W;
      const y = (p.y + Math.cos((this.t / 400) + p.ph) * 0.004) * H;
      const r = p.r * W;
      ctx.beginPath();
      ctx.arc(x, y, r, 0, Math.PI * 2);
      ctx.fillStyle = i % 3 === 0 ? '#5d4f45' : i % 3 === 1 ? '#3f4a55' : '#4a4038';
      ctx.fill();
      ctx.beginPath();
      ctx.arc(x, y + r * 0.2, r * 1.55, Math.PI * 0.05, Math.PI * 0.95);
      ctx.fillStyle = i % 4 === 0 ? 'rgba(196, 206, 214, .55)' : 'rgba(120, 140, 158, .5)';
      ctx.fill();
    });

    // 教师（讲台附近往返）
    const tx = W * (0.46 + Math.sin(this.t / 260) * 0.09);
    const ty = H * 0.30;
    ctx.beginPath();
    ctx.arc(tx, ty, W * 0.017, 0, Math.PI * 2);
    ctx.fillStyle = '#c9a07a';
    ctx.fill();
    ctx.beginPath();
    ctx.moveTo(tx - W * 0.022, ty + H * 0.01);
    ctx.lineTo(tx + W * 0.022, ty + H * 0.01);
    ctx.lineTo(tx + W * 0.016, ty + H * 0.075);
    ctx.lineTo(tx - W * 0.016, ty + H * 0.075);
    ctx.closePath();
    ctx.fillStyle = '#7c5c8a';
    ctx.fill();

    // 检测框（模拟行人检测）
    const bx = tx - W * 0.032, by = ty - H * 0.03, bw = W * 0.064, bh = H * 0.135;
    ctx.strokeStyle = 'rgba(105, 220, 150, .95)';
    ctx.lineWidth = 1.4;
    ctx.strokeRect(bx, by, bw, bh);
    ctx.fillStyle = 'rgba(105, 220, 150, .92)';
    ctx.fillRect(bx, by - 9, 52, 9);
    ctx.fillStyle = '#0a1a12';
    ctx.font = 'bold 7px ui-monospace, monospace';
    ctx.fillText('teacher .93', bx + 3, by - 2.5);

    // 画面噪点
    if (this.t % 2 === 0) {
      ctx.fillStyle = 'rgba(255,255,255,.025)';
      for (let i = 0; i < 40; i++) {
        ctx.fillRect(Math.random() * W, Math.random() * H, 1, 1);
      }
    }

    // 右下角时间戳
    const d = new Date();
    const ts = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
    ctx.font = '9px ui-monospace, monospace';
    ctx.fillStyle = 'rgba(255,255,255,.78)';
    const tw = ctx.measureText(ts).width;
    ctx.fillText(ts, W - tw - 7, H - 7);
  }

  stop() { this.running = false; }
}

// ---------------------------------------------------------------- 小部件
function badge(text) {
  const kind = STATUS_KIND[text] || 'info';
  return `<span class="badge ${kind}">${esc(text)}</span>`;
}

function tableHTML({ columns, rows, sortKey, sortDir, onSortClick, rowClass, emptyText = '暂无数据' }) {
  if (!rows.length) return `<div class="empty">${esc(emptyText)}</div>`;
  const th = columns.map((c) => {
    const active = sortKey === c.key;
    const mark = active ? (sortDir > 0 ? '▲' : '▼') : '↕';
    return `<th style="width:${c.width || 'auto'}" ${c.sortable === false ? '' : `data-sort="${c.key}"`}>${esc(c.title)}${c.sortable === false ? '' : `<span class="sort">${mark}</span>`}</th>`;
  }).join('');
  const tb = rows.map((r, i) => `<tr data-i="${i}" class="${rowClass ? rowClass(r, i) : ''}">${columns.map((c) => `<td class="${c.cls || ''}">${c.render ? c.render(r) : esc(r[c.key])}</td>`).join('')}</tr>`).join('');
  return `<table class="grid"><thead><tr>${th}</tr></thead><tbody>${tb}</tbody></table>`;
}

function pagerHTML({ page, pageSize, total, onPage }) {
  const pages = Math.max(1, Math.ceil(total / pageSize));
  const from = total ? (page - 1) * pageSize + 1 : 0;
  const to = Math.min(page * pageSize, total);
  const nums = [];
  const push = (n) => nums.push(`<button data-page="${n}" class="${n === page ? 'active' : ''}">${n}</button>`);
  if (pages <= 7) { for (let i = 1; i <= pages; i++) push(i); }
  else {
    push(1);
    if (page > 3) nums.push('<span style="color:#9fb0be">…</span>');
    for (let i = Math.max(2, page - 1); i <= Math.min(pages - 1, page + 1); i++) push(i);
    if (page < pages - 2) nums.push('<span style="color:#9fb0be">…</span>');
    push(pages);
  }
  return `<div class="pager">
      <span>显示 ${from}-${to} 条，共 ${total} 条</span>
      <span class="pages">
        <button data-page="1" ${page === 1 ? 'disabled' : ''}>«</button>
        <button data-page="${page - 1}" ${page === 1 ? 'disabled' : ''}>‹</button>
        ${nums.join('')}
        <button data-page="${page + 1}" ${page === pages ? 'disabled' : ''}>›</button>
        <button data-page="${pages}" ${page === pages ? 'disabled' : ''}>»</button>
      </span>
    </div>`;
}

function bindPager(root, onPage) {
  $$('.pager button[data-page]', root).forEach((b) => {
    b.onclick = () => {
      const n = +b.dataset.page;
      if (n >= 1) onPage(n);
    };
  });
}

function sortRows(rows, key, dir) {
  return [...rows].sort((a, b) => {
    const x = a[key] ?? '', y = b[key] ?? '';
    if (x === y) return 0;
    return (x > y ? 1 : -1) * dir;
  });
}

// ---------------------------------------------------------------- 路由
const ROUTES = {
  home: renderHome,
  live: renderLive,
  history: renderHistory,
  stats: renderStats,
  schedule: renderSchedule,
  card: renderCard,
  remote: renderRemote,
  snapshots: renderSnapshots,
  face: renderFace,
  rules: renderRules,
};

function currentRoute() {
  const h = location.hash.replace(/^#\/?/, '').split('?')[0];
  return ROUTES[h] ? h : 'home';
}

// 支持 #/card?date=2026-10-21 这类带日期的直接链接
function hashQuery() {
  const i = location.hash.indexOf('?');
  return new URLSearchParams(i >= 0 ? location.hash.slice(i + 1) : '');
}

async function navigate() {
  const route = currentRoute();
  const qDate = hashQuery().get('date');
  if (qDate && /^\d{4}-\d{2}-\d{2}$/.test(qDate)) S.date = qDate;
  else if (route === 'home' || route === 'live') S.date = todayISO();
  S.route = route;
  $$('.tab').forEach((t) => t.classList.toggle('active', t.dataset.route === route || (route === 'live' && t.dataset.route === 'live')));
  $$('.menu-items a').forEach((a) => a.classList.toggle('active', a.dataset.menu === route));
  const view = $('#view');
  view.innerHTML = `<div class="panel" style="height:120px"><div class="loading"><div class="spinner"></div></div></div>`;
  try {
    if (!S.rows.length) await loadDay(S.date);
    await ROUTES[route](view);
    if (S.rows.length || S.stats) setApiState(true, S.source || 'api');
  } catch (e) {
    console.error(e);
    view.innerHTML = `<div class="panel"><div class="panel-body"><div class="empty">
        <div style="font-size:13px;color:#c0504d">数据加载失败：${esc(e.message)}</div>
        <div>请确认 server.py 已启动，且能访问电子班牌接口</div></div></div></div>`;
  }
}

// ---------------------------------------------------------------- 首页
async function renderHome(view) {
  const [stats] = await Promise.all([loadStats(), loadClassrooms(), loadStreams()]);
  setApiState(true, S.source);
  const rooms = S.classrooms.rooms;
  const sample = rooms.filter((r) => r.highlight).slice(0, 6);
  const tiles = (sample.length ? sample : rooms.slice(0, 6));

  view.innerHTML = `
    <div class="kpi-row" style="grid-template-columns:repeat(5,1fr)">
      ${kpi('今日课程', stats.total, '节次记录', 'M4 3h16v2H4zM4 9h16v2H4zM4 15h10v2H4z')}
      ${kpi('涉及教室', stats.rooms, '间在用教室', 'M3 4h18v12H3zM8 18h8v2H8z')}
      ${kpi('任课教师', stats.teachers, '人', 'M12 5a3.2 3.2 0 1 1 0 6.4A3.2 3.2 0 0 1 12 5zM5 20c0-3.4 3.1-5.6 7-5.6s7 2.2 7 5.6z')}
      ${kpi('当前进行中', stats.current, '正在上课', 'M12 3a9 9 0 1 0 0 18A9 9 0 0 0 12 3zm.9 4v5.3l3.8 2.2-.9 1.5-4.7-2.7V7z')}
      ${kpi('今日插卡', (stats.cards && stats.cards.opens) || 0, `次 · ${(stats.cards && stats.cards.people) || 0} 位教师`, 'M7 4h10a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2zm0 3v3h10V7H7zm0 5v6h10v-6H7z')}
    </div>
    <div class="home-cols">
      <section class="panel">
        <div class="panel-head"><span class="title">改造教室监控（${rooms.length} 间）</span><span class="hint">${esc(S.classrooms.buildings.join(' / '))}</span></div>
        <div class="panel-body">
          <div class="cam-grid" id="camGrid"></div>
          <div class="notice" style="margin:8px 0 0">
            ${(() => {
              const n = rooms.filter((r) => streamOfRoom(r)).length;
              return n
                ? `<b>已接入：</b>${n} 间教室摄像头（大华 IPC，RTSP → MJPEG，经 master 取流中枢推送），点击画面进入实时查询。`
                : '<b>说明：</b>监控视频流尚未接入，当前为模拟画面。摄像头 IP 取自《202508山师多媒体改造IP》表，接入后自动切换为实时流。';
            })()}
          </div>
        </div>
      </section>
      <section class="panel">
        <div class="panel-head"><span class="title">各教学楼今日排课</span><span class="hint">${S.date}</span></div>
        <div class="panel-body">
          <div class="bars">
            ${stats.byBuilding.map(([name, n]) => {
              const max = stats.byBuilding[0][1] || 1;
              return `<div class="bar-row"><span class="name" title="${esc(name)}">${esc(name || '未安排教室')}</span>
                <span class="bar-track"><span class="bar-fill" style="width:${Math.round(n / max * 100)}%"></span></span>
                <span class="val">${n}</span></div>`;
            }).join('')}
          </div>
        </div>
      </section>
    </div>
    <section class="panel" style="margin-top:8px">
      <div class="panel-head"><span class="title">教师课时排行</span><span class="hint">今日节次数 · Top ${Math.min(stats.topTeachers.length, 12)}</span></div>
      <div class="panel-body">
        <div class="rank">
          ${stats.topTeachers.slice(0, 10).map(([name, n], i, arr) => {
            const max = arr[0][1] || 1;
            return `<div class="rank-row">
              <span class="rk">${i + 1}</span>
              <span class="rn">${esc(name)}</span>
              <span class="rt"><i style="width:${Math.round(n / max * 100)}%"></i></span>
              <span class="rv">${n}</span></div>`;
          }).join('')}
        </div>
      </div>
    </section>`;

  const grid = $('#camGrid');
  tiles.forEach((r, i) => {
    const el = document.createElement('div');
    el.className = 'cam-tile';
    const st = streamOfRoom(r);
    if (st && st.snap) {
      el.innerHTML = `<img src="${esc(st.snap)}?t=${Date.now()}" alt="">
        <div class="cap"><span>${esc(r.name)}</span><span>实时</span></div>`;
      grid.appendChild(el);
      const img = $('img', el);
      const timer = setInterval(() => { img.src = `${st.snap}?t=${Date.now()}`; }, 4000);
      el.addEventListener('click', () => clearInterval(timer), { once: true });
      el.onclick = () => { S.live.roomId = r.id; location.hash = '#/live'; };
      return;
    }
    el.innerHTML = `<canvas></canvas><div class="cap"><span>${esc(r.name)}</span><span>${esc(r.frontIp)}</span></div>`;
    grid.appendChild(el);
    new CameraSim($('canvas', el), i + 3);
    el.onclick = () => { S.live.roomId = r.id; location.hash = '#/live'; };
  });
}

function kpi(cap, num, sub, path) {
  return `<div class="kpi">
    <div class="ico"><svg viewBox="0 0 24 24" width="18" height="18"><path d="${path}" fill="currentColor"/></svg></div>
    <div><div class="num">${num}</div><div class="cap">${cap} · ${sub}</div></div>
  </div>`;
}

// ---------------------------------------------------------------- 实时查询（主界面）
async function renderLive(view) {
  // 实时查询只看当天，忽略链接里带来的历史日期
  if (S.date !== todayISO()) S.date = todayISO();
  await Promise.all([loadDay(), loadCards(), loadClassrooms(), loadStreams(), loadFaceStatus(true)]);
  const rooms = S.classrooms.rooms;
  const now = new Date();
  const nowStr = `${todayISO()} ${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`;

  // 只统计有教室的课（体育场、网课等无教室记录不参与监控）
  const withRoom = S.rows.filter((r) => r.room);
  let list = withRoom.filter((r) => r.start <= nowStr && r.end >= nowStr);
  let slotLabel = '当前时段';
  if (!list.length) {
    const next = withRoom.filter((r) => r.start > nowStr).sort((a, b) => a.start < b.start ? -1 : 1);
    if (next.length) {
      const t = next[0].start;
      list = next.filter((r) => r.start === t);
      slotLabel = `下一时段 ${hhmm(t)}`;
    }
  }
  if (!S.live.roomId) {
    // 优先选已有视频流的教室，否则选第一间能匹配课表的教室
    const withStream = rooms.find((r) => streamOfRoom(r));
    const first = withStream || rooms.find((r) => r.matched) || rooms[0];
    S.live.roomId = first.id;
  }
  // 每页条数随窗口高度自适应
  S.live.pageSize = Math.max(8, Math.min(24, Math.floor((window.innerHeight - 300) / 28)));

  view.innerHTML = `
    <div class="grid-main">
      <section class="panel">
        <div class="panel-head">
          <span class="title">监控视频画面</span>
          <span class="hint" id="camHint">模拟画面 · 待接入 RTSP</span>
        </div>
        <div class="panel-body col">
          <div class="cam-wrap" id="camWrap">
            <canvas id="camCanvas"></canvas>
            <img id="camImg" class="cam-live" alt="" hidden>
            <div class="face-overlay" id="faceOverlay" hidden></div>
            <div class="cam-bar">
              <span class="cam-tag"><i class="rec"></i><span id="camRoom">—</span></span>
              <span class="cam-tag" id="camIp">—</span>
            </div>
          </div>
          <div class="cam-ctrl">
            <span class="label">教室</span>
            <select id="roomSel" style="max-width:170px"></select>
            <span class="seg" id="sideSeg">
              <button data-side="front" class="active">前</button><button data-side="back">后</button>
            </span>
            <label style="display:inline-flex;align-items:center;gap:4px;color:#66788a">
              <input type="checkbox" id="onlyRoom"> 仅看该教室
            </label>
            <span class="spacer"></span>
            <button class="btn" id="btnSnap">截图</button>
            <button class="btn" id="btnFull">全屏</button>
            <button class="btn primary" id="btnRefresh">刷新</button>
          </div>
          <div class="sub-head"><span>该教室今日课表</span><span class="hint" id="roomHint"></span></div>
          <div class="mini-list" id="roomList"></div>
          <div class="room-meta" id="roomMeta"></div>
          <div class="face-box" id="faceBox"></div>
        </div>
      </section>

      <section class="panel">
        <div class="panel-head">
          <span class="title">查询数据</span>
          <span class="hint">点击标题可按目标升序 / 降序排列 · ${esc(slotLabel)}${S.cardTotal ? '' : ' · 刷卡接口今日暂无记录'}</span>
        </div>
        <div class="table-wrap" id="liveTable"></div>
        <div id="livePager"></div>
      </section>
    </div>`;

  // 教室下拉
  const sel = $('#roomSel');
  const groups = {};
  rooms.forEach((r) => (groups[r.building] = groups[r.building] || []).push(r));
  sel.innerHTML = Object.entries(groups).map(([b, arr]) =>
    `<optgroup label="${esc(b)}">${arr.map((r) => `<option value="${esc(r.id)}">${esc(r.name)}（${esc(r.size)}）</option>`).join('')}</optgroup>`
  ).join('');
  sel.value = S.live.roomId;

  const sim = new CameraSim($('#camCanvas'), 7);
  const room = () => rooms.find((r) => r.id === S.live.roomId) || rooms[0];

  const paintRoomList = () => {
    const r = room();
    const meta = $('#roomMeta');
    if (meta) {
      const ev = (S.cards || []).filter((c) => c.room && c.room === r.apiName)[0];
      meta.innerHTML = `
        <div><span class="k">教室</span><span class="v">${esc(r.name)}（${esc(r.size)}）</span></div>
        <div><span class="k">前摄像头</span><span class="v">${esc(r.frontIp)}</span></div>
        <div><span class="k">后摄像头</span><span class="v">${esc(r.backIp)}</span></div>
        <div><span class="k">课表关联</span><span class="v">${r.matched ? esc(r.apiName) : '未匹配'}</span></div>
        <div><span class="k">最近插卡</span><span class="v">${ev ? `${esc(ev.hm)} ${esc(ev.person)} · ${esc(ev.action)}` : '今日无记录'}</span></div>
        <div><span class="k">读卡设备</span><span class="v">${ev ? esc(ev.device) : '未映射'}</span></div>`;
    }
    const box = $('#roomList'), hint = $('#roomHint');
    if (!r.matched) {
      hint.textContent = '课表中未匹配';
      box.innerHTML = '<div class="empty" style="min-height:64px">本学期课表中未找到该教室</div>';
      return;
    }
    const items = S.rows.filter((x) => x.room === r.apiName);
    hint.textContent = `共 ${items.length} 节`;
    if (!items.length) {
      box.innerHTML = '<div class="empty" style="min-height:64px">今日无课</div>';
      return;
    }
    const n = new Date();
    const nowS = `${todayISO()} ${pad(n.getHours())}:${pad(n.getMinutes())}:${pad(n.getSeconds())}`;
    box.innerHTML = items.map((x) => `<div class="mini-row ${x.start <= nowS && x.end >= nowS ? 'now' : ''}" title="${esc(x.status)}${x.cardTime ? ' · ' + esc(x.cardTime.slice(11, 16)) + ' ' + esc(x.cardUser) : ''}">
        <span class="p">第${esc(x.period)}节</span>
        <span class="c" title="${esc(x.course)} · ${esc(x.teacher)}">${esc(x.course)} · ${esc(x.teacher)}</span>
        <span class="s">${badge(x.status)}</span>
        <span class="t">${hhmm(x.start)}-${hhmm(x.end)}</span>
      </div>`).join('');
  };

  const paintFace = () => {
    const r = room();
    const f = faceOfRoom(r);
    const ov = $('#faceOverlay'), box = $('#faceBox');
    if (!ov || !box) return;
    if (!f) {
      ov.hidden = true;
      box.innerHTML = '<div class="face-empty">该教室暂无识别数据：人脸 worker 未覆盖，或本节无课。</div>';
      return;
    }
    const st = f.state || '';
    const sched = f.scheduled || {};
    const match = f.match || {};
    if (st === 'no_class') {
      ov.hidden = true;
    } else {
      ov.hidden = false;
      ov.className = 'face-overlay ' + (FACE_KIND[st] || 'muted');
      const who = match.xm || '';
      const score = f.score != null ? Number(f.score).toFixed(2) : '';
      let text = FACE_LABEL[st] || st;
      if (st === 'match' || st === 'identified') text = `✓ ${text} · ${who} ${score}`;
      else if (st === 'mismatch') text = `⚠ ${text} · 讲台：${who} ${score}（课表：${sched.xm || '—'}）`;
      else if (st === 'uncertain') text = `? ${text} · 最像 ${who} ${score}`;
      else if (st === 'no_face') text = `未检出人脸 · 课表：${sched.xm || '—'}`;
      else if (st === 'error') text = '摄像头异常';
      ov.innerHTML = `${esc('后摄像头 · ' + text)}${f.stale ? ' <span class="muted">（沿用最近结果）</span>' : ''}`;
    }
    box.innerHTML = `
      <div class="face-head">
        <span class="face-title">人脸核验</span>
        ${faceBadge(f)}
        <span class="hint">${esc(f.checkedAt || f.ts || '')}${f.stale ? ' · 最近有效 ' + esc(f.ts || '') : ''}</span>
      </div>
      <div class="face-grid">
        <div class="face-person">
          <div class="face-role">课表教师</div>
          <div class="face-who">${faceAvatar(sched.xgh, sched.xm)}<span>${esc(sched.xm || '—')}</span></div>
          <div class="face-score">相似度 ${f.scheduledScore == null ? '—' : Number(f.scheduledScore).toFixed(3)}</div>
        </div>
        <div class="face-person">
          <div class="face-role">讲台识别</div>
          <div class="face-who">${faceAvatar(match.xgh, match.xm)}<span>${esc(match.xm || '—')}</span></div>
          <div class="face-score">相似度 ${f.score == null ? '—' : Number(f.score).toFixed(3)}</div>
        </div>
        <div class="face-meta">
          <div><span class="k">课程</span><span class="v">${esc(f.course || '—')}</span></div>
          <div><span class="k">节次</span><span class="v">${f.period ? '第 ' + esc(f.period) + ' 节' : '—'} ${esc(hhmm(f.start))}${f.start ? '-' + esc(hhmm(f.end)) : ''}</span></div>
          <div><span class="k">说明</span><span class="v">${esc(f.note || '')}</span></div>
          <div><span class="k">证据</span><span class="v">${f.snap ? `<a href="/api/face/snap/${encodeURIComponent(f.snap.split('/').pop())}" target="_blank">查看截图</a>` : '—'}</span></div>
        </div>
      </div>`;
  };

  const paintCam = () => {
    const r = room();
    const side = S.live.side;
    const st = streamOfRoom(r, side);
    const img = $('#camImg'), cv = $('#camCanvas');
    if (st) {
      // 切教室/切前后时强制重建连接（MJPEG 长连接断开后不会自动恢复）
      const key = `${side}|${r.id}`;
      if (img.dataset.key !== key) {
        img.dataset.key = key;
        img.src = st.url + (st.url.includes('?') ? '&' : '?') + '_=' + Date.now();
      }
      img.hidden = false;
      cv.style.display = 'none';
      $('#camHint').textContent = (st.test ? '测试信号' : '实时画面') + ' · MJPEG';
      $('#camIp').textContent = `${side === 'back' ? r.backIp : r.frontIp} · 实时`;
    } else {
      img.hidden = true;
      img.removeAttribute('src');
      img.dataset.key = '';
      cv.style.display = 'block';
      $('#camHint').textContent = '模拟画面 · 待接入 RTSP';
      $('#camIp').textContent = `${side === 'back' ? r.backIp : r.frontIp} · 1080P`;
    }
    $('#camRoom').textContent = `${r.name} · ${side === 'back' ? '后' : '前'}`;
    paintRoomList();
    paintFace();
  };
  paintCam();

  const getList = () => {
    let l = list;
    if (S.live.onlyRoom) {
      const r = room();
      l = r.matched ? list.filter((x) => x.room === r.apiName) : [];
    }
    return sortRows(l, S.live.sortKey, S.live.sortDir);
  };

  const drawTable = () => {
    const l = getList();
    const page = Math.min(S.live.page, Math.max(1, Math.ceil(l.length / S.live.pageSize)));
    S.live.page = page;
    const slice = l.slice((page - 1) * S.live.pageSize, page * S.live.pageSize);
    if (S.live.selected >= slice.length) S.live.selected = 0;

    const cols = [
      { key: 'teacher', title: '姓名', width: '10%', cls: 'name' },
      { key: 'teacherNo', title: '教工号', width: '8%' },
      { key: 'college', title: '学院/单位', width: '18%' },
      { key: 'room', title: '上课教室', width: '12%' },
      { key: 'period', title: '节次', width: '7%', render: (r) => `第 ${esc(r.period)} 节` },
      { key: 'status', title: '判定', width: '10%', sortable: false, render: (r) => `<span class="badge ${STATUS_KIND[r.status] || 'muted'}" title="${esc(r.status)} · ${esc(r.cardNote || '')}">${esc(r.status === '无刷卡数据' ? '无数据' : r.status.replace('上课', ''))}</span>` },
      { key: 'face', title: '人脸核验', width: '20%', sortable: false, render: (r) => faceBadge(r.face) },
      { key: 'weeks', title: '备注', width: '15%', sortable: false, render: (r) => `<span class="muted" title="${esc(r.weeks || '')}">${esc(String(r.weeks || r.oddEven || '—').split(/[:：；]/)[0])}</span>` },
    ];
    $('#liveTable').innerHTML = tableHTML({
      columns: cols,
      rows: slice,
      sortKey: S.live.sortKey,
      sortDir: S.live.sortDir,
      rowClass: (r, i) => (i === S.live.selected ? 'selected' : ''),
    });
    $('#livePager').innerHTML = pagerHTML({ page, pageSize: S.live.pageSize, total: l.length });

    $$('#liveTable th[data-sort]').forEach((th) => {
      th.onclick = () => {
        const k = th.dataset.sort;
        if (S.live.sortKey === k) S.live.sortDir *= -1;
        else { S.live.sortKey = k; S.live.sortDir = 1; }
        drawTable();
      };
    });
    $$('#liveTable tbody tr').forEach((tr) => {
      tr.onclick = () => { S.live.selected = +tr.dataset.i; drawTable(); };
    });
    bindPager($('#livePager'), (p) => { S.live.page = p; drawTable(); });
  };

  drawTable();

  sel.onchange = () => { S.live.roomId = sel.value; S.live.page = 1; S.live.selected = 0; paintCam(); drawTable(); };
  $$('#sideSeg button').forEach((b) => {
    b.onclick = () => {
      S.live.side = b.dataset.side;
      $$('#sideSeg button').forEach((x) => x.classList.toggle('active', x === b));
      paintCam();
    };
  });
  $('#onlyRoom').onchange = (e) => { S.live.onlyRoom = e.target.checked; S.live.page = 1; drawTable(); };
  $('#btnRefresh').onclick = async () => { await loadDay(S.date, false); drawTable(); };
  $('#btnSnap').onclick = () => {
    const st = streamOfRoom(room(), S.live.side);
    if (st && st.snap) { window.open(st.snap + '?t=' + Date.now(), '_blank'); return; }
    const a = document.createElement('a');
    a.download = `snapshot-${room().name}-${Date.now()}.png`;
    a.href = $('#camCanvas').toDataURL('image/png');
    a.click();
  };
  $('#btnFull').onclick = () => {
    const w = $('#camWrap');
    if (document.fullscreenElement) document.exitFullscreen();
    else w.requestFullscreen?.();
  };

  // 人脸结果 10 秒刷新一次
  const faceTimer = setInterval(async () => {
    try { await loadFaceStatus(true); paintFace(); } catch { /* 忽略瞬时失败 */ }
  }, 10000);

  // 卸载时停止动画
  const stop = () => { sim.stop(); clearInterval(faceTimer); window.removeEventListener('hashchange', stop); };
  window.addEventListener('hashchange', stop, { once: true });
}

// ---------------------------------------------------------------- 历史数据
async function renderHistory(view) {
  const f = S.tbl.filters;
  await loadDay(f.date || S.date);

  view.innerHTML = `
    <section class="panel" style="height:100%">
      <div class="panel-head"><span class="title">签到历史数据查询</span><span class="hint">按开课时间筛选，共 ${S.rows.length} 条</span></div>
      <div class="table-wrap" id="hisTable"></div>
      <div id="hisPager"></div>
      <div class="filter-bar">
        <label>学年 <select id="fXn"></select></label>
        <label>学期 <select id="fXq"><option value="">全部</option><option>1</option><option>2</option></select></label>
        <label>日期 <input type="date" id="fDate" value="${esc(f.date || S.date)}"></label>
        <label>教学楼 <select id="fBuilding"></select></label>
        <label>学院 <select id="fCollege"></select></label>
        <label>姓名 <input type="text" id="fName" placeholder="教师姓名" style="width:96px" value="${esc(f.name || '')}"></label>
        <label>工号 <input type="text" id="fNo" placeholder="教工号" style="width:88px" value="${esc(f.no || '')}"></label>
        <button class="btn primary" id="btnQuery">快速查询</button>
      </div>
    </section>`;

  const colleges = [...new Set(S.rows.map((r) => r.college).filter(Boolean))].sort();
  const buildings = [...new Set(S.rows.map((r) => r.building).filter(Boolean))].sort();
  $('#fBuilding').innerHTML = `<option value="">全部</option>${buildings.map((b) => `<option>${esc(b)}</option>`).join('')}`;
  $('#fCollege').innerHTML = `<option value="">全部</option>${colleges.map((b) => `<option>${esc(b)}</option>`).join('')}`;
  $('#fXn').innerHTML = `<option>2026-2027</option><option>2025-2026</option>`;
  if (f.building) $('#fBuilding').value = f.building;
  if (f.college) $('#fCollege').value = f.college;

  const cols = [
    { key: 'campus', title: '校区', width: '7%' },
    { key: 'teacherNo', title: '工号', width: '7%' },
    { key: 'teacher', title: '姓名', width: '7%', cls: 'name' },
    { key: 'college', title: '学院', width: '15%' },
    { key: 'start', title: '开始时间', width: '10%', render: (r) => esc((r.start || '').slice(5)) },
    { key: 'end', title: '结束时间', width: '10%', render: (r) => esc((r.end || '').slice(5)) },
    { key: 'room', title: '教室', width: '9%' },
    { key: 'building', title: '教学楼', width: '9%' },
    { key: 'cardTime', title: '刷卡记录', width: '16%', sortable: false,
      render: (r) => (r.cardTime
        ? `<span title="${esc(r.cardNote || '')}">${esc(r.cardTime.slice(11, 16))} · ${esc(r.cardUser)}${r.cardDelay != null ? `（${r.cardDelay > 0 ? '+' : ''}${r.cardDelay}′）` : ''}</span>`
        : '<span class="muted">无</span>') },
    { key: 'status', title: '判定结果', width: '10%', sortable: false, render: (r) => badge(r.status) },
  ];

  const filtered = () => {
    let l = S.rows;
    if (f.building) l = l.filter((r) => r.building === f.building);
    if (f.college) l = l.filter((r) => r.college === f.college);
    if (f.name) l = l.filter((r) => (r.teacher || '').includes(f.name));
    if (f.no) l = l.filter((r) => (r.teacherNo || '').includes(f.no));
    return sortRows(l, S.tbl.sortKey, S.tbl.sortDir);
  };

  const draw = () => {
    const l = filtered();
    const pages = Math.max(1, Math.ceil(l.length / S.tbl.pageSize));
    S.tbl.page = Math.min(S.tbl.page, pages);
    const slice = l.slice((S.tbl.page - 1) * S.tbl.pageSize, S.tbl.page * S.tbl.pageSize);
    $('#hisTable').innerHTML = tableHTML({ columns: cols, rows: slice, sortKey: S.tbl.sortKey, sortDir: S.tbl.sortDir });
    $('#hisPager').innerHTML = pagerHTML({ page: S.tbl.page, pageSize: S.tbl.pageSize, total: l.length });
    bindPager($('#hisPager'), (p) => { S.tbl.page = p; draw(); });
    $$('#hisTable th[data-sort]').forEach((th) => {
      th.onclick = () => {
        const k = th.dataset.sort;
        if (S.tbl.sortKey === k) S.tbl.sortDir *= -1; else { S.tbl.sortKey = k; S.tbl.sortDir = 1; }
        draw();
      };
    });
  };
  draw();

  $('#btnQuery').onclick = async () => {
    f.date = $('#fDate').value || S.date;
    f.building = $('#fBuilding').value;
    f.college = $('#fCollege').value;
    f.name = $('#fName').value.trim();
    f.no = $('#fNo').value.trim();
    S.tbl.page = 1;
    await loadDay(f.date);
    $$('#fBuilding option, #fCollege option').length; // 选项无需重建
    draw();
  };
  $('#fName').onkeydown = (e) => { if (e.key === 'Enter') $('#btnQuery').click(); };
  $('#fNo').onkeydown = (e) => { if (e.key === 'Enter') $('#btnQuery').click(); };
}

// ---------------------------------------------------------------- 统计
async function renderStats(view) {
  await loadDay(S.date);
  const st = await loadStats();
  const total = st.total || 1;
  const kinds = ['正常上课', '借卡上课', '代课', '未刷卡', '无刷卡数据'];
  const counts = kinds.map((k) => S.rows.filter((r) => r.status === k).length);
  const colors = ['#2e9e5b', '#e08b1e', '#2a8fd0', '#d9534f', '#9aa8b5'];
  let acc = 0;
  const stops = counts.map((c, i) => { const a = acc / total * 360; acc += c; const b = acc / total * 360; return `${colors[i]} ${a}deg ${b}deg`; }).join(',');

  view.innerHTML = `
    <div class="kpi-row" style="grid-template-columns:repeat(4,1fr)">
      ${kpi('课程总数', st.total, '今日', 'M4 3h16v2H4zM4 9h16v2H4zM4 15h10v2H4z')}
      ${kpi('教室数', st.rooms, '间', 'M3 4h18v12H3zM8 18h8v2H8z')}
      ${kpi('教师数', st.teachers, '人', 'M12 5a3.2 3.2 0 1 1 0 6.4A3.2 3.2 0 0 1 12 5zM5 20c0-3.4 3.1-5.6 7-5.6s7 2.2 7 5.6z')}
      ${kpi('在线上课', st.current, '节', 'M12 3a9 9 0 1 0 0 18A9 9 0 0 0 12 3zm.9 4v5.3l3.8 2.2-.9 1.5-4.7-2.7V7z')}
    </div>
    <div class="stat-cols">
      <section class="panel">
        <div class="panel-head"><span class="title">判定结果分布</span><span class="hint">依据多媒体教室刷卡记录 · 无刷卡数据不参与判定</span></div>
        <div class="panel-body donut" style="display:flex;gap:18px;align-items:center">
          <div style="width:150px;height:150px;border-radius:50%;flex:none;background:conic-gradient(${stops});position:relative">
            <div style="position:absolute;inset:30px;border-radius:50%;background:#fff;display:grid;place-items:center">
              <div style="text-align:center"><div style="font-size:18px;font-weight:700;color:#17456d">${total}</div><div style="font-size:10px;color:#8899a8">节课</div></div>
            </div>
          </div>
          <div style="flex:1">
            ${kinds.map((k, i) => `<div class="legend-item" style="margin-bottom:6px">
              <i style="background:${colors[i]}"></i>${esc(k)}
              <span style="margin-left:auto;color:#17456d;font-weight:700">${counts[i]}</span>
              <span style="color:#93a4b3;width:44px;text-align:right">${(counts[i] / total * 100).toFixed(1)}%</span>
            </div>`).join('')}
            <div style="font-size:10.5px;color:#93a4b3;margin-top:2px;line-height:1.5">无刷卡数据 = 该教室没接读卡设备或当天无人刷卡，不参与判定</div>
          </div>
        </div>
      </section>
      <section class="panel">
        <div class="panel-head"><span class="title">各时段排课量</span><span class="hint">第几节</span></div>
        <div class="panel-body">
          <div class="bars">
            ${(() => { const max = Math.max(...st.byPeriod.map((x) => x[1]), 1); return st.byPeriod.map(([k, v]) =>
              `<div class="bar-row"><span class="name">第 ${esc(k)} 节</span>
                <span class="bar-track"><span class="bar-fill" style="width:${Math.round(v / max * 100)}%"></span></span>
                <span class="val">${v}</span></div>`).join(''); })()}
          </div>
        </div>
      </section>
      <section class="panel">
        <div class="panel-head"><span class="title">教学楼排课排行</span><span class="hint">今日</span></div>
        <div class="panel-body">
          <div class="bars">
            ${(() => { const max = st.byBuilding[0]?.[1] || 1; return st.byBuilding.slice(0, 10).map(([k, v]) =>
              `<div class="bar-row"><span class="name" title="${esc(k)}">${esc(k || '未安排教室')}</span>
                <span class="bar-track"><span class="bar-fill" style="width:${Math.round(v / max * 100)}%"></span></span>
                <span class="val">${v}</span></div>`).join(''); })()}
          </div>
        </div>
      </section>
      <section class="panel">
        <div class="panel-head"><span class="title">教师课时排行</span><span class="hint">今日节次数</span></div>
        <div class="panel-body">
          <div class="bars">
            ${(() => { const max = st.topTeachers[0]?.[1] || 1; return st.topTeachers.slice(0, 10).map(([k, v]) =>
              `<div class="bar-row"><span class="name">${esc(k)}</span>
                <span class="bar-track"><span class="bar-fill" style="width:${Math.round(v / max * 100)}%"></span></span>
                <span class="val">${v}</span></div>`).join(''); })()}
          </div>
        </div>
      </section>
    </div>`;
}

// ---------------------------------------------------------------- 课表查询
async function renderSchedule(view) {
  await loadDay(S.date);
  const cols = [
    { key: 'teacherNo', title: '工号', width: '8%' },
    { key: 'teacher', title: '姓名', width: '8%', cls: 'name' },
    { key: 'college', title: '学院', width: '16%' },
    { key: 'course', title: '课程名称', width: '15%' },
    { key: 'weekday', title: '星期几', width: '7%', render: (r) => `星期${WEEK[+r.weekday] || r.weekday}` },
    { key: 'period', title: '第几节', width: '6%' },
    { key: 'room', title: '教室', width: '11%', render: (r) => esc(r.room || '—') },
    { key: 'building', title: '教学楼', width: '9%', render: (r) => esc(r.building || '—') },
    { key: 'weeks', title: '第几周', width: '13%', render: (r) => esc(String(r.weeks || '—').split(/[:：；]/)[0]) },
    { key: 'oddEven', title: '单双周', width: '7%' },
  ];

  view.innerHTML = `
    <section class="panel" style="height:100%">
      <div class="panel-head">
        <span class="title">课表数据查询</span>
        <span class="hint" style="display:flex;align-items:center;gap:10px">
          <span>电子班牌_课表信息表 · ${S.date} · ${S.rows.length} 条</span>
          <button class="btn" id="sExport">导出 CSV</button>
        </span>
      </div>
      <div class="table-wrap" id="schTable"></div>
      <div id="schPager"></div>
      <div class="filter-bar">
        <label>学年 <select id="sXn"><option>2026-2027</option><option>2025-2026</option></select></label>
        <label>学期 <select id="sXq"><option>1</option><option>2</option></select></label>
        <label>日期 <input type="date" id="sDate" value="${esc(S.date)}"></label>
        <label>教学楼 <select id="sBuilding"></select></label>
        <label>学院 <select id="sCollege"></select></label>
        <label>姓名 <input type="text" id="sName" placeholder="教师姓名" style="width:96px"></label>
        <label>工号 <input type="text" id="sNo" placeholder="教工号" style="width:88px"></label>
        <button class="btn primary" id="sQuery">快速查询</button>
      </div>
    </section>`;

  const buildings = [...new Set(S.rows.map((r) => r.building).filter(Boolean))].sort();
  const colleges = [...new Set(S.rows.map((r) => r.college).filter(Boolean))].sort();
  $('#sBuilding').innerHTML = `<option value="">全部</option>${buildings.map((b) => `<option>${esc(b)}</option>`).join('')}`;
  $('#sCollege').innerHTML = `<option value="">全部</option>${colleges.map((b) => `<option>${esc(b)}</option>`).join('')}`;

  let view_Rows = S.rows;

  const apply = () => {
    const b = $('#sBuilding').value, c = $('#sCollege').value;
    const n = $('#sName').value.trim(), no = $('#sNo').value.trim();
    view_Rows = S.rows.filter((r) =>
      (!b || r.building === b) && (!c || r.college === c) &&
      (!n || (r.teacher || '').includes(n)) && (!no || (r.teacherNo || '').includes(no)));
    S.tbl.page = 1;
    draw();
  };

  const draw = () => {
    const l = sortRows(view_Rows, S.tbl.sortKey, S.tbl.sortDir);
    const pages = Math.max(1, Math.ceil(l.length / S.tbl.pageSize));
    S.tbl.page = Math.min(S.tbl.page, pages);
    const slice = l.slice((S.tbl.page - 1) * S.tbl.pageSize, S.tbl.page * S.tbl.pageSize);
    $('#schTable').innerHTML = tableHTML({ columns: cols, rows: slice, sortKey: S.tbl.sortKey, sortDir: S.tbl.sortDir });
    $('#schPager').innerHTML = pagerHTML({ page: S.tbl.page, pageSize: S.tbl.pageSize, total: l.length });
    bindPager($('#schPager'), (p) => { S.tbl.page = p; draw(); });
    $$('#schTable th[data-sort]').forEach((th) => {
      th.onclick = () => {
        const k = th.dataset.sort;
        if (S.tbl.sortKey === k) S.tbl.sortDir *= -1; else { S.tbl.sortKey = k; S.tbl.sortDir = 1; }
        draw();
      };
    });
  };
  draw();

  $('#sQuery').onclick = apply;
  $('#sName').onkeydown = (e) => { if (e.key === 'Enter') apply(); };
  $('#sNo').onkeydown = (e) => { if (e.key === 'Enter') apply(); };
  $('#sDate').onchange = async (e) => { await loadDay(e.target.value); view_Rows = S.rows; draw(); };
  $('#sExport').onclick = () => {
    const head = cols.map((c) => c.title).join(',');
    const body = view_Rows.map((r) => [r.teacherNo, r.teacher, r.college, r.course, '星期' + (WEEK[+r.weekday] || r.weekday), r.period, r.room, r.building, r.weeks, r.oddEven]
      .map((v) => `"${String(v ?? '').replace(/"/g, '""')}"`).join(',')).join('\n');
    const blob = new Blob(['\ufeff' + head + '\n' + body], { type: 'text/csv;charset=utf-8' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `课表-${S.date}.csv`;
    a.click();
  };
}

// ---------------------------------------------------------------- 插卡使用
async function renderCard(view) {
  await loadDay(S.date);
  await loadCards(S.date);
  const sm = S.cardSummary || {};
  const dm = S.deviceMap || { summary: {} };

  const f = (S.tbl.card = S.tbl.card || { room: '', kw: '', action: '插卡', ok: false });
  const cardRooms = [...new Set(S.cards.map((c) => c.room).filter(Boolean))].sort();

  // 当天没记录时，给出最近一个确有记录的日期，省得用户一天天试
  let latestDay = '';
  if (!(sm.total > 0)) {
    try {
      const d = await fetchJSON('/api/days');
      const days = (d.cardDays || []).filter((x) => x !== S.date).sort();
      latestDay = days[days.length - 1] || '';
    } catch { /* 忽略 */ }
  }
  const headHint = sm.total
    ? `记录 ${sm.total} 条`
    : `记录 0 条${latestDay ? ` · <a href="#/card?date=${latestDay}" style="color:#1b7fc4">最近有记录 ${latestDay}</a>` : ''}`;

  view.innerHTML = `
    <section class="panel" style="height:100%">
      <div class="panel-head">
        <span class="title">插卡使用数据</span>
        <span class="hint">多媒体教室刷卡信息接口 · ${esc(S.date)} · ${headHint}</span>
      </div>
      <div class="filter-bar" style="flex:none;border-top:none;order:0">
        <label>日期 <input type="date" id="cDate" value="${esc(S.date)}"></label>
        <label>教室 <select id="cRoom"><option value="">全部</option>${cardRooms.map((r) => `<option ${r === f.room ? 'selected' : ''}>${esc(r)}</option>`).join('')}</select></label>
        <label>动作 <select id="cAction"><option value="">全部</option><option ${f.action === '插卡' ? 'selected' : ''}>插卡</option><option ${f.action === '拔卡' ? 'selected' : ''}>拔卡</option></select></label>
        <label>姓名/工号/卡号 <input type="text" id="cKw" placeholder="支持模糊" style="width:120px" value="${esc(f.kw)}"></label>
        <label style="display:inline-flex;align-items:center;gap:4px"><input type="checkbox" id="cOk" ${f.ok ? 'checked' : ''}> 仅成功</label>
        <button class="btn primary" id="cQuery">查询</button>
      </div>
      <div class="card-stat" style="display:flex;gap:22px;padding:8px 12px;border-bottom:1px solid #e6edf3;font-size:12px;color:#5b6b7a;flex:none;white-space:nowrap;overflow-x:auto">
        <span><b style="color:#17456d;font-size:15px">${sm.opens || 0}</b> 次插卡</span>
        <span><b style="color:#17456d;font-size:15px">${sm.people || 0}</b> 位教师</span>
        <span><b style="color:#17456d;font-size:15px">${sm.rooms || 0}</b> 间教室</span>
        <span><b style="color:#17456d;font-size:15px">${sm.durationMin ? Math.round(sm.durationMin / 60) : 0}</b> 小时设备使用时长</span>
        <span>失败 <b style="color:#a5342f">${sm.failed || 0}</b> 次</span>
        <span style="margin-left:auto;color:#8899a8">当日读卡设备 ${sm.devices || 0} 台 · 设备→教室映射 ${dm.mapped || 0} 台（按教师+时间与课表比对推断）</span>
      </div>
      <div class="table-wrap" id="cardTable"></div>
      <div id="cardPager"></div>
      <div class="filter-bar" style="flex:none">
        <span class="label">${sm.total
          ? '说明：记录来自「学生行为分析系统_多媒体教室刷卡信息」接口，每插一次卡产生「插卡 / 拔卡」两条记录；教室列由读卡设备反推，未映射的设备只显示设备号。'
          : '说明：该日期接口没有返回任何刷卡记录——可能是数据尚未同步（平台按日同步），也可能确实无人刷卡，此时所有课程都会显示「无刷卡数据」，不下判定。'}</span>
      </div>
    </section>`;

  const cols = [
    { key: 'hm', title: '时间', width: '9%', render: (r) => esc((r.time || '').slice(11)) },
    { key: 'action', title: '动作', width: '7%', sortable: false, render: (r) => `<span class="badge ${r.actionCode === '1' ? 'ok' : 'muted'}">${esc(r.action)}</span>` },
    { key: 'person', title: '持卡人', width: '10%', cls: 'name' },
    { key: 'staffNo', title: '工号', width: '9%' },
    { key: 'cardNo', title: '卡号', width: '12%' },
    { key: 'room', title: '教室（推断）', width: '13%', render: (r) => (r.room ? esc(r.room) : '<span class="muted">—</span>') },
    { key: 'device', title: '读卡设备', width: '13%', render: (r) => `<span class="muted">${esc(r.device)}</span>` },
    { key: 'durationMin', title: '使用时长', width: '10%', render: (r) => (r.actionCode === '1' && r.durationMin != null ? `${r.durationMin} 分钟` : '<span class="muted">—</span>') },
    { key: 'ok', title: '读卡结果', width: '10%', sortable: false, render: (r) => (r.ok ? '<span class="badge ok">成功</span>' : `<span class="badge danger">失败 ${esc(r.resultCode)}</span>`) },
  ];

  const draw = () => {
    let l = S.cards;
    if (f.room) l = l.filter((c) => c.room === f.room);
    if (f.action) l = l.filter((c) => c.action === f.action);
    if (f.ok) l = l.filter((c) => c.ok);
    if (f.kw) {
      const k = f.kw.toLowerCase();
      l = l.filter((c) => `${c.person}${c.staffNo}${c.cardNo}`.toLowerCase().includes(k));
    }
    l = sortRows(l, 'time', -1);
    const pages = Math.max(1, Math.ceil(l.length / S.tbl.pageSize));
    S.tbl.page = Math.min(S.tbl.page, pages);
    const slice = l.slice((S.tbl.page - 1) * S.tbl.pageSize, S.tbl.page * S.tbl.pageSize);
    $('#cardTable').innerHTML = tableHTML({ columns: cols, rows: slice, sortKey: 'time', sortDir: -1, emptyText: '当天没有刷卡记录' });
    $('#cardPager').innerHTML = pagerHTML({ page: S.tbl.page, pageSize: S.tbl.pageSize, total: l.length });
    bindPager($('#cardPager'), (p) => { S.tbl.page = p; draw(); });
  };
  draw();

  $('#cQuery').onclick = async () => {
    const d = $('#cDate').value || S.date;
    f.room = $('#cRoom').value;
    f.action = $('#cAction').value;
    f.kw = $('#cKw').value.trim();
    f.ok = $('#cOk').checked;
    S.tbl.page = 1;
    if (d !== S.date) {
      S.date = d;
      await loadCards(d);
      renderCard(view);
      return;
    }
    draw();
  };
  $('#cKw').onkeydown = (e) => { if (e.key === 'Enter') $('#cQuery').click(); };
}

// ---------------------------------------------------------------- 远程开启
async function renderRemote(view) {
  await loadDay(S.date);
  const rows = S.rows.filter((r) => r.room);

  view.innerHTML = `
    <section class="panel" style="height:100%">
      <div class="panel-head"><span class="title">远程开启数据</span><span class="hint">多媒体设备远程开机记录 · ${S.date}</span></div>
      <div class="table-wrap" id="rmTable"></div>
      <div id="rmPager"></div>
      <div class="filter-bar"><span class="label">说明：远程开启由管理端下发指令，记录含下发时间、执行结果与设备在线状态（演示数据）。</span></div>
    </section>`;

  const cols = [
    { key: 'room', title: '教室', width: '16%' },
    { key: 'building', title: '教学楼', width: '14%', render: (r) => esc(r.building || '—') },
    { key: 'start', title: '下发时间', width: '18%', render: (r) => esc((r.start || '').slice(0, 16)) },
    { key: 'teacher', title: '任课教师', width: '12%', cls: 'name' },
    { key: 'course', title: '课程', width: '24%' },
    { key: 'status', title: '执行结果', width: '16%', sortable: false,
      render: (r) => (r.roomNo && r.roomNo.charCodeAt(0) % 9 === 0 ? '<span class="badge danger">设备离线</span>' : '<span class="badge ok">已开机</span>') },
  ];

  const draw = () => {
    const pages = Math.max(1, Math.ceil(rows.length / S.tbl.pageSize));
    S.tbl.page = Math.min(S.tbl.page, pages);
    const slice = rows.slice((S.tbl.page - 1) * S.tbl.pageSize, S.tbl.page * S.tbl.pageSize);
    $('#rmTable').innerHTML = tableHTML({ columns: cols, rows: slice, sortKey: 'start', sortDir: 1 });
    $('#rmPager').innerHTML = pagerHTML({ page: S.tbl.page, pageSize: S.tbl.pageSize, total: rows.length });
    bindPager($('#rmPager'), (p) => { S.tbl.page = p; draw(); });
  };
  draw();
}

// ---------------------------------------------------------------- 截图墙
async function renderSnapshots(view) {
  await Promise.all([loadDay(S.date), loadClassrooms(), loadStreams()]);
  const rooms = S.classrooms.rooms;
  view.innerHTML = `
    <section class="panel">
      <div class="panel-head"><span class="title">监控截图数据</span><span class="hint">${rooms.length} 间改造教室 · ${rooms.filter((r) => streamOfRoom(r)?.snap).length} 路实时抓拍</span></div>
      <div class="panel-body">
        <div class="shots" id="shots"></div>
      </div>
    </section>`;
  const box = $('#shots');
  rooms.forEach((r, i) => {
    const el = document.createElement('div');
    el.className = 'shot';
    const t = new Date(Date.now() - i * 60000);
    const st = streamOfRoom(r);
    if (st && st.snap) {
      el.innerHTML = `<div class="img"><img src="${esc(st.snap)}?t=${Date.now()}" alt=""></div>
        <div class="meta"><span>${esc(r.name)}</span><span>实时抓拍</span></div>`;
      box.appendChild(el);
      const img = $('img', el);
      setInterval(() => { img.src = `${st.snap}?t=${Date.now()}`; }, 5000);
      return;
    }
    el.innerHTML = `<div class="img"><canvas></canvas></div>
      <div class="meta"><span>${esc(r.name)}</span><span>${pad(t.getHours())}:${pad(t.getMinutes())} 前</span></div>`;
    box.appendChild(el);
    const sim = new CameraSim($('canvas', el), i + 11);
    // 静态抓拍观感：绘制 1.2 秒后停止
    setTimeout(() => sim.stop(), 1200);
  });
}

// ---------------------------------------------------------------- 人脸识别
async function renderFace(view) {
  await Promise.all([loadFaceStatus(true), loadFaceEvents(S.date), loadClassrooms()]);
  const st = (S.face && S.face.status) || {};
  const worker = st.worker || {};
  const db = (S.face && S.face.db) || {};
  const rooms = Object.values(st.rooms || {});
  const count = (k) => rooms.filter((r) => r.state === k).length;
  const order = { mismatch: 0, error: 1, uncertain: 2, no_face: 3, match: 4, identified: 5, no_reference: 6, no_class: 7 };
  const latest = [...rooms].sort((a, b) => (order[a.state] ?? 9) - (order[b.state] ?? 9) || String(a.room).localeCompare(String(b.room)));
  const report = db.report || {};
  const dbN = report.people || (db.people || []).length;
  const updated = st.updatedAt || '';

  view.innerHTML = `
    <div class="kpi-row" style="grid-template-columns:repeat(5,1fr)">
      ${kpi('监控教室', rooms.length, 'A 梯队后摄像头', 'M3 4h18v12H3zM8 18h8v2H8z')}
      ${kpi('已核验', count('match'), '人与课表一致', 'M9 16.2 4.8 12l-1.4 1.4L9 19 21 7l-1.4-1.4z')}
      ${kpi('人脸不符', count('mismatch'), '讲台非课表教师', 'M12 2 1 21h22zM12 8l7 11H5z')}
      ${kpi('待确认 / 未检出', count('uncertain') + count('no_face'), '相似度不足或背对', 'M12 3a9 9 0 1 0 0 18A9 9 0 0 0 12 3zm.9 4v5.3l3.8 2.2-.9 1.5-4.7-2.7V7z')}
      ${kpi('教师底库', dbN, `${esc(db.recognizer || '人脸特征')}`, 'M12 5a3.2 3.2 0 1 1 0 6.4A3.2 3.2 0 0 1 12 5zM5 20c0-3.4 3.1-5.6 7-5.6s7 2.2 7 5.6z')}
    </div>
    <section class="panel" style="margin-top:8px">
      <div class="panel-head">
        <span class="title">各教室人脸核验（最新一轮）</span>
        <span class="hint">${esc(updated || 'worker 尚未上报')} · 阈值 ${esc(String(worker.threshold ?? db.threshold ?? '—'))} · 底库 ${esc(String(worker.dbGeneratedAt || db.generatedAt || ''))}</span>
      </div>
      <div class="table-wrap" id="faceRooms"></div>
      <div class="panel-body" style="padding-top:0">
        <div class="notice" style="margin:0">
          <b>识别链路：</b>后摄像头 1080p 主码流 → YuNet 检测 → SFace 5 点对齐 → ArcFace 提特征 → 与教师照片底库比对。
          ${st.updatedAt && (Date.now() - new Date(st.updatedAt.replace(' ', 'T')).getTime() > 180000)
            ? '<span style="color:#c0504d">worker 最近上报已超过 3 分钟，请检查 face-worker 服务。</span>'
            : ''}
          <br><b>说明：</b>「人脸不符」只表示讲台上的人与课表教师不一致，可能是调课、代课或走错教室，需教务确认；
          「未检出人脸」多为教师背对摄像头板书，不代表旷课。
        </div>
      </div>
    </section>
    <section class="panel" style="margin-top:8px">
      <div class="panel-head">
        <span class="title">识别事件</span>
        <span class="hint">
          日期 <input type="date" id="faceDate" value="${esc(S.date)}" style="width:130px">
          <button class="btn" id="btnFaceRefresh" style="margin-left:6px">刷新</button>
        </span>
      </div>
      <div class="table-wrap" id="faceEvents"></div>
    </section>`;

  const snapLink = (f) => f && f.snap
    ? `<a href="/api/face/snap/${encodeURIComponent(f.snap.split('/').pop())}" target="_blank">截图</a>`
    : '<span class="muted">—</span>';

  const paintRooms = () => {
    $('#faceRooms').innerHTML = tableHTML({
      emptyText: 'worker 尚未上报任何教室结果',
      columns: [
        { key: 'room', title: '教室', width: '11%' },
        { key: 'course', title: '当前课程', width: '18%', render: (r) => r.course ? `${esc(r.course)}<div class="muted">第 ${esc(r.period || '—')} 节 ${esc(hhmm(r.start))}-${esc(hhmm(r.end))}</div>` : '<span class="muted">—</span>' },
        { key: 'scheduled', title: '课表教师', width: '12%', render: (r) => r.scheduled && r.scheduled.xm ? `${faceAvatar(r.scheduled.xgh, r.scheduled.xm)}${esc(r.scheduled.xm)}` : '<span class="muted">—</span>' },
        { key: 'match', title: '讲台识别', width: '13%', render: (r) => r.match && r.match.xm ? `${faceAvatar(r.match.xgh, r.match.xm)}${esc(r.match.xm)}` : '<span class="muted">—</span>' },
        { key: 'score', title: '相似度', width: '12%', render: (r) => `<span class="muted">讲台 ${r.score == null ? '—' : Number(r.score).toFixed(3)}<br>课表 ${r.scheduledScore == null ? '—' : Number(r.scheduledScore).toFixed(3)}</span>` },
        { key: 'state', title: '状态', width: '15%', render: (r) => faceBadge(r) + (r.stale ? ' <span class="muted">沿用</span>' : '') },
        { key: 'ts', title: '时间', width: '12%', render: (r) => `<span class="muted">${esc((r.checkedAt || r.ts || '').slice(11, 19))}</span>` },
        { key: 'snap', title: '证据', width: '7%', render: snapLink },
      ],
      rows: latest,
      rowClass: (r) => (r.state === 'mismatch' ? 'row-alert' : ''),
    });
  };

  const paintEvents = () => {
    const rows = S.faceEvents || [];
    $('#faceEvents').innerHTML = tableHTML({
      emptyText: `该日期暂无识别事件（${S.date}）`,
      columns: [
        { key: 'ts', title: '时间', width: '14%', render: (r) => esc((r.ts || '').slice(11, 19)) },
        { key: 'room', title: '教室', width: '12%' },
        { key: 'course', title: '课程', width: '20%' },
        { key: 'scheduled', title: '课表教师', width: '12%', render: (r) => r.scheduled && r.scheduled.xm ? `${faceAvatar(r.scheduled.xgh, r.scheduled.xm)}${esc(r.scheduled.xm)}` : '—' },
        { key: 'match', title: '识别到', width: '12%', render: (r) => r.match && r.match.xm ? `${faceAvatar(r.match.xgh, r.match.xm)}${esc(r.match.xm)}` : '—' },
        { key: 'score', title: '分数', width: '8%', render: (r) => r.score == null ? '—' : Number(r.score).toFixed(3) },
        { key: 'state', title: '状态', width: '15%', render: (r) => faceBadge(r) },
        { key: 'snap', title: '证据', width: '7%', render: snapLink },
      ],
      rows,
      rowClass: (r) => (r.state === 'mismatch' ? 'row-alert' : ''),
    });
  };

  paintRooms();
  paintEvents();
  $('#btnFaceRefresh').onclick = () => renderFace(view);
  $('#faceDate').onchange = async (e) => {
    S.date = e.target.value;
    await loadFaceEvents(S.date);
    paintEvents();
  };
}

// ---------------------------------------------------------------- 判定规则
function renderRules(view) {
  const rules = [
    ['正常上课', '授课教师本人的卡在本教室插卡成功，且时间落在开课前 40 分钟至开课后 15 分钟之间。',
      'card.staffNo = course.jgh ∧ device.room = course.jsbh ∧ t ∈ [start-40m, start+15m]'],
    ['借卡上课', '本教室该时段刷的是别人的卡，而持卡人此刻在另一间教室也有课——卡被借出。',
      'card.staffNo ≠ course.jgh ∧ busy_elsewhere(card.staffNo)'],
    ['代课', '本教室该时段刷的是别人的卡，且持卡人此刻没有自己的课——疑似持卡人代上。',
      'card.staffNo ≠ course.jgh ∧ ¬busy_elsewhere(card.staffNo)'],
    ['未刷卡', '该教室当天有人用卡，但本节时段没有任何插卡——可能是没开多媒体，也可能确实缺课，需中控日志核实。',
      'active(room) ∧ card = ∅'],
    ['无刷卡数据', '该教室没有映射到读卡设备，或当天接口没有返回记录——不下结论，避免误判。',
      'devices(room) = ∅'],
    ['人脸已核验', '后摄像头抓到讲台人脸，ArcFace 特征与课表教师证件照的余弦相似度 ≥ 0.40，确认讲台上是本人。',
      'sim(face, photo.course.jgh) ≥ 0.40'],
    ['人脸不符', '抓到的人脸与底库中另一位教师更相似（≥ 0.40），且与课表教师相似度明显更低——讲台上不是课表教师，疑似调课 / 代课。',
      'argmax sim(face, db) ≠ course.jgh ∧ max sim ≥ 0.40'],
    ['未检出人脸', '本节没有抓到可识别的人脸（背对摄像头板书、遮挡或画面中无人）。教师常背对学生写字，不能据此判缺课。',
      'face(t) = ∅ for t ∈ course'],
  ];
  view.innerHTML = `
    <section class="panel">
      <div class="panel-head"><span class="title">判定规则</span><span class="hint">依据多媒体教室刷卡信息（一卡通）与课表比对</span></div>
      <div class="panel-body">
        <div class="rules">
          ${rules.map(([name, desc, expr]) => `
            <div class="rule-card">
              <div class="tag">${badge(name)}</div>
              <div>
                <div style="color:#3b4d5e">${esc(desc)}</div>
                <div style="margin-top:5px;color:#7d8b98">判定条件：<code>${esc(expr)}</code></div>
              </div>
            </div>`).join('')}
        </div>
        <div class="notice" style="margin-top:10px">
          <b>数据来源：</b>刷卡记录来自「学生行为分析系统_多媒体教室刷卡信息」接口（真实数据）；
          读卡设备只带设备编号，教室名由 <code>tools/build_device_map.py</code> 用「教师 + 刷卡时间」与课表比对投票推断，
          因此「教室」列是推断值。
        </div>
        <div class="notice" style="margin-top:6px">
          <b>人脸数据来源：</b>教师证件照来自学校一卡通照片视图 <code>v_ykt_new_photo</code>（PostgreSQL，67 位课表教师全部有照片）；
          讲台人脸由 A 梯队 13 间教室的后摄像头 1080p 主码流抓取，YuNet 检测、SFace 对齐、ArcFace 提取 512 维特征后比对。
          实拍与证件照的余弦相似度阈值取 <b>0.40</b>（底库异人最高 0.347）。
        </div>
        <div class="notice" style="margin-top:6px">
          <b>仍需注意：</b>教师背对摄像头板书时检不到正脸，显示「未检出人脸」不等于缺课；
          「人脸不符」可能是调课、代课或走错教室，需教务确认；
          多媒体中控开关机日志仍未接入，原方案里「未使用多媒体」相关的细分判定暂不输出。
        </div>
      </div>
    </section>`;
}

// ---------------------------------------------------------------- 启动
window.addEventListener('hashchange', navigate);
window.addEventListener('DOMContentLoaded', async () => {
  // 菜单折叠
  $$('.menu-head').forEach((h) => h.onclick = () => h.parentElement.classList.toggle('open'));
  if (!location.hash) location.hash = '#/home';
  await navigate();
  // 每分钟刷新状态栏时间
  setInterval(() => {
    if (S.rows.length) setApiState(true, S.source);
  }, 60000);
});
