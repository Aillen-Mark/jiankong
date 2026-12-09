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

async function fetchWithLogin(url, opt) {
  let r = await fetch(url, opt);
  // 读侧开了 READ_AUTH（pii/all）时，未登录的读请求返回 401 needAuth：
  // 弹一次管理员登录，成功后重放同一请求。
  if (r.status === 401 && typeof window.ensureAdminAuth === 'function') {
    const ok = await window.ensureAdminAuth();
    if (ok) r = await fetch(url, opt);
  }
  return r;
}
window.fetchWithLogin = fetchWithLogin;

async function fetchJSON(url, opt) {
  const r = await fetchWithLogin(url, opt);
  if (!r.ok) throw new Error(`${r.status} ${url}`);
  return r.json();
}

function debounce(fn, ms = 260) {
  let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); };
}

// ---------------------------------------------------------------- 状态
const storedQuality = (() => {
  try { return localStorage.getItem('camQuality') || 'low'; } catch { return 'low'; }
})();
const QUALITY_LABEL = { low: '流畅', medium: '标清', high: '高清' };

const S = {
  route: 'home',
  date: todayISO(),
  quality: QUALITY_LABEL[storedQuality] ? storedQuality : 'low',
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
  verified: null,       // /api/face/verified（跨日期核验成功记录）
  verifiedFilter: { state: '', room: '', days: '', kw: '', semester: '', week: '',
                    month: '', college: '', year: '' },
  insight: null,        // /api/face/stats（独立统计页数据）
  insightGrain: 'week',
};

// 教室 -> 视频源（兼容 id / 教室名 / TEST- 前缀三种 key）
function withQuality(url, q) {
  if (!url) return url;
  return url + (url.includes('?') ? '&' : '?') + 'quality=' + encodeURIComponent(q);
}

function _rawStreamOfRoom(r, side) {
  if (!r) return null;
  const m = (S.streams && S.streams.rooms) || {};
  return side === 'back'
    ? (m[r.name + '·后'] || m[r.id + '·后'] || null)
    : (m[r.id] || m[r.name] || m['TEST-' + r.name] || null);
}

function roomAuthPending(r, side) {
  const st = _rawStreamOfRoom(r, side);
  if (st && st.ready === false) return true;
  // 字段契约以 data/classrooms.json 为准（cameraReady / authGroup）；
  // authConfigured 只出现在 /api/streams 的流条目里，教室对象上没有，保留兼容。
  return Boolean(r && (r.cameraReady === false || r.authConfigured === false));
}

function streamOfRoom(r, side) {
  const st = _rawStreamOfRoom(r, side);
  if (!st || st.ready === false) return null;
  // 画质只对取流中枢的实时视频生效；手工配置的流和抓拍图不追加参数
  if (st.source === 'hub' && S.quality && S.quality !== 'low') {
    return { ...st, url: withQuality(st.url, S.quality) };
  }
  return st;
}

const STATUS_KIND = {
  '正常上课': 'ok',
  '正常上课（未刷卡）': 'ok',
  '正常上课（仅刷卡）': 'info',
  '借卡上课': 'warn',
  '代课': 'danger',
  '待核实': 'muted',
  '未刷卡': 'muted',
  '无刷卡数据': 'muted',
};

const FACE_KIND = {
  match: 'ok',
  mismatch: 'danger',
  uncertain: 'warn',
  identified: 'ok',
  unidentified: 'warn',
  no_reference: 'muted',
  no_face: 'muted',
  no_schedule: 'muted',
  too_small: 'muted',
  error: 'danger',
  pending: 'muted',
  no_class: 'muted',
};

const FACE_LABEL = {
  match: '人脸已核验',
  mismatch: '人脸不符',
  uncertain: '待确认',
  identified: '已识别',
  unidentified: '未识别',
  no_reference: '底库无照片',
  no_face: '未检出人脸',
  no_schedule: '无课表数据',
  too_small: '人脸过小',
  error: '摄像头异常',
  pending: '待识别',
  no_class: '本节无课',
};

const FACE_FINAL_STATES = new Set(['match', 'mismatch', 'identified', 'no_reference']);
function faceFinalMark(f) {
  if (!f || !f.final) return '';
  return FACE_FINAL_STATES.has(f.state) ? '已固定' : '已结束';
}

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

// ---------------------------------------------------------------- 教师头像放大查看
function faceViewerEl() {
  let el = document.getElementById('faceViewer');
  if (el) return el;
  el = document.createElement('div');
  el.id = 'faceViewer';
  el.className = 'face-viewer';
  el.hidden = true;
  el.innerHTML = '<div class="fv-mask" data-fv-close></div>'
    + '<div class="fv-card">'
    + '<button class="fv-close" data-fv-close title="关闭">×</button>'
    + '<img id="fvImg" alt="">'
    + '<div class="fv-name" id="fvName"></div>'
    + '<div class="fv-sub">教师一卡通照片 · 点击空白处关闭</div>'
    + '</div>';
  document.body.appendChild(el);
  el.addEventListener('click', (e) => {
    const t = e.target;
    if (t && t.closest && t.closest('[data-fv-close]')) closeFaceViewer();
  });
  return el;
}

function openFaceViewer(src, name) {
  const el = faceViewerEl();
  const img = el.querySelector('#fvImg');
  const nm = el.querySelector('#fvName');
  if (!img || !nm) return;
  nm.textContent = name || '教师照片';
  const old = el.querySelector('.fv-empty');
  if (old) old.remove();
  img.style.display = '';
  img.onerror = () => {
    img.style.display = 'none';
    if (!el.querySelector('.fv-empty')) {
      const d = document.createElement('div');
      d.className = 'fv-empty';
      d.textContent = '底库里没有这位老师的照片';
      img.parentElement.insertBefore(d, nm);
    }
  };
  img.src = src;
  el.hidden = false;
}

function closeFaceViewer() {
  const el = document.getElementById('faceViewer');
  if (el) el.hidden = true;
}

// 全局委托：任何页面里点教师小头像都能看大图（capture 阶段先拦下来，
// 避免触发行点击事件，比如实时查询里点行会弹视频浮层）
document.addEventListener('click', (e) => {
  const t = e.target;
  const img = (t && t.closest) ? t.closest('img.face-avatar') : null;
  if (!img) return;
  e.preventDefault();
  e.stopPropagation();
  openFaceViewer(img.getAttribute('src'),
                 img.getAttribute('alt') || img.getAttribute('title') || '');
}, true);

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' || e.keyCode === 27) closeFaceViewer();
});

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

async function loadFaceVerified() {
  try {
    const d = await fetchJSON('/api/face/verified?limit=2000');
    S.verified = d;
  } catch { S.verified = { rows: [], summary: {}, dates: [], states: [] }; }
  return S.verified;
}

async function loadInsight(grain = S.insightGrain) {
  try {
    S.insight = await fetchJSON(`/api/stats/school?grain=${encodeURIComponent(grain)}`);
  } catch { S.insight = null; }
  return S.insight;
}

async function syncSchedule(from, to) {
  try {
    return await fetchJSON(`/api/stats/sync?from=${encodeURIComponent(from)}&to=${encodeURIComponent(to)}`);
  } catch (e) {
    const needAuth = String((e && e.message) || '').startsWith('401');
    return { ok: false, msg: needAuth ? '需要管理员登录后再同步' : '请求失败' };
  }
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
  verified: renderVerified,
  insight: renderInsight,
  // 课堂出勤：现役实现是 attendance-v3.js（index.html 加载）。
  // renderAttendance 只是 v3 脚本加载失败时的兜底旧页（四层下钻），不是可选版本。
  // v2（attendance-v2.js）已下线，分支不可达，已删除。
  attendance: (view) => (window.AttendanceV3
    ? window.AttendanceV3.mount(view, {
      shell: false,
      view: hashQuery().get('view') || '',
      a: hashQuery().get('a') || '',
      college: hashQuery().get('college') || '',
      course: hashQuery().get('course') || '',
      grain: hashQuery().get('grain') || '',
      date: hashQuery().get('date') || '',
    })
    : renderAttendance(view)),
  // 听课状态（出勤系统的延伸方向）：页面在 attendance-state.js，
  // 判定规则在服务端 tools/states.py —— 前端不做任何状态判定。
  engagement: (view) => (window.AttendanceState
    ? window.AttendanceState.mount(view, {
      shell: false,
      view: hashQuery().get('view') || '',
      college: hashQuery().get('college') || '',
    })
    : renderAttendance(view)),
  behavior: renderBehavior,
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
    if (route !== 'behavior' && !S.rows.length) await loadDay(S.date);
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
  const sample = rooms.filter((r) => r.highlight && streamOfRoom(r)).slice(0, 6);
  const readySample = rooms.filter((r) => streamOfRoom(r)).slice(0, 6);
  const tiles = (sample.length ? sample : (readySample.length ? readySample : rooms.slice(0, 6)));
  const readyCount = rooms.filter((r) => streamOfRoom(r)).length;
  const pendingCount = rooms.filter((r) => !streamOfRoom(r) && roomAuthPending(r)).length;

  view.innerHTML = `
    <div class="kpi-row" id="vfKpi" style="grid-template-columns:repeat(5,1fr)">
      ${kpi('今日课程', stats.total, '节次记录', 'M4 3h16v2H4zM4 9h16v2H4zM4 15h10v2H4z')}
      ${kpi('涉及教室', stats.rooms, '间在用教室', 'M3 4h18v12H3zM8 18h8v2H8z')}
      ${kpi('任课教师', stats.teachers, '人', 'M12 5a3.2 3.2 0 1 1 0 6.4A3.2 3.2 0 0 1 12 5zM5 20c0-3.4 3.1-5.6 7-5.6s7 2.2 7 5.6z')}
      ${kpi('当前进行中', stats.current, '正在上课', 'M12 3a9 9 0 1 0 0 18A9 9 0 0 0 12 3zm.9 4v5.3l3.8 2.2-.9 1.5-4.7-2.7V7z')}
      ${kpi('今日插卡', (stats.cards && stats.cards.opens) || 0, `次 · ${(stats.cards && stats.cards.people) || 0} 位教师`, 'M7 4h10a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2zm0 3v3h10V7H7zm0 5v6h10v-6H7z')}
    </div>
    <div class="home-cols">
      <section class="panel">
        <div class="panel-head"><span class="title">全校监控教室（${rooms.length} 间）</span><span class="hint">${esc(S.classrooms.buildings.slice(0, 6).join(' / '))}${S.classrooms.buildings.length > 6 ? ' 等' : ''}</span></div>
        <div class="panel-body">
          <div class="cam-grid" id="camGrid"></div>
          <div class="notice" style="margin:8px 0 0">
            ${readyCount
              ? `<b>已连通 RTSP：</b>${readyCount} 间可拉流（经 master 取流中枢推送）${pendingCount ? `；另有 ${pendingCount} 间标准化考场教室已接入 IP 拓扑，待配置 <code>EXAM_CAM_PWD</code> 后自动解锁拉流` : ''}。点击画面进入实时查询。`
              : '<b>说明：</b>监控视频流尚未接入，当前为模拟画面。'}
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
  const homeTimers = [];
  const homeSims = [];
  const cleanupHome = () => {
    homeTimers.forEach((t) => clearInterval(t));
    homeSims.forEach((s) => s.stop());
    window.removeEventListener('hashchange', cleanupHome);
  };
  window.addEventListener('hashchange', cleanupHome, { once: true });

  tiles.forEach((r, i) => {
    const el = document.createElement('div');
    el.className = 'cam-tile';
    const st = streamOfRoom(r);
    if (st && st.snap) {
      el.innerHTML = `<img src="${esc(st.snap)}?t=${Date.now()}" alt="">
        <div class="cap"><span>${esc(r.name)}</span><span>实时</span></div>`;
      grid.appendChild(el);
      const img = $('img', el);
      homeTimers.push(setInterval(() => { img.src = `${st.snap}?t=${Date.now()}`; }, 4000));
      el.onclick = () => { cleanupHome(); S.live.roomId = r.id; location.hash = '#/live'; };
      return;
    }
    const tag = roomAuthPending(r) ? `${esc(r.frontIp || '')} · 待配密` : esc(r.frontIp || '');
    el.innerHTML = `<canvas></canvas><div class="cap"><span>${esc(r.name)}</span><span>${tag}</span></div>`;
    grid.appendChild(el);
    homeSims.push(new CameraSim($('canvas', el), i + 3));
    el.onclick = () => { cleanupHome(); S.live.roomId = r.id; location.hash = '#/live'; };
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
    // 优先：有课表匹配且有视频流 > 有课表匹配 > 有视频流 > 第一间
    const first = rooms.find((r) => r.matched && streamOfRoom(r))
      || rooms.find((r) => r.matched)
      || rooms.find((r) => streamOfRoom(r))
      || rooms[0];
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
            <span class="label">教学楼</span>
            <select id="bldSel" style="max-width:128px"></select>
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
          <div class="att-live" id="attLive">
            <div class="att-live-load">正在读取到课人数…</div>
          </div>
          <div class="st-live" id="stLive" hidden></div>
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

  // 教学楼 + 教室联动下拉（适配全校 277 间教室）
  const bldSel = $('#bldSel');
  const sel = $('#roomSel');
  const groups = {};
  rooms.forEach((r) => (groups[r.building || '其他'] = groups[r.building || '其他'] || []).push(r));
  const bldNames = Object.keys(groups);
  const curRoomObj = rooms.find((r) => r.id === S.live.roomId) || rooms[0];
  let liveBuilding = S.live.building || '';
  if (liveBuilding && !groups[liveBuilding]) liveBuilding = '';
  bldSel.innerHTML = `<option value="">全部楼栋 (${rooms.length})</option>` +
    bldNames.map((b) => `<option value="${esc(b)}">${esc(b)} (${groups[b].length})</option>`).join('');
  bldSel.value = liveBuilding;

  const rebuildRoomOptions = () => {
    const chosenBld = bldSel.value;
    S.live.building = chosenBld;
    const subGroups = chosenBld ? { [chosenBld]: groups[chosenBld] || [] } : groups;
    sel.innerHTML = Object.entries(subGroups).map(([b, arr]) =>
      `<optgroup label="${esc(b)} (${arr.length})">${arr.map((r) => {
        const tag = streamOfRoom(r) ? '● ' : (roomAuthPending(r) ? '○ ' : '');
        const sz = r.size ? `（${r.size}）` : '';
        return `<option value="${esc(r.id)}">${tag}${esc(r.name)}${esc(sz)}</option>`;
      }).join('')}</optgroup>`
    ).join('');
    const pool = chosenBld ? (groups[chosenBld] || []) : rooms;
    if (!pool.some((r) => r.id === S.live.roomId) && pool.length) {
      S.live.roomId = pool[0].id;
    }
    sel.value = S.live.roomId;
  };
  rebuildRoomOptions();

  const sim = new CameraSim($('#camCanvas'), 7);
  const room = () => rooms.find((r) => r.id === S.live.roomId) || rooms[0];
  const matchRoomRow = (x, r) => {
    if (!r || !x) return false;
    const rn = x.roomName || x.room || '';
    if (rn === r.name || x.room === r.apiName || rn === r.apiName) return true;
    if (Array.isArray(r.apiNames) && (r.apiNames.includes(rn) || r.apiNames.includes(x.room))) return true;
    if (r.canonicalKey && x.canonRoom && x.canonRoom === r.canonicalKey) return true;
    return false;
  };

  // ---- 当前教室到课人数（学生）-------------------------------------------
  // 数据源：/api/attendance/live?room=<教室名>
  let attLiveSeq = 0;

  // 找到该教室「此刻正在上的那节课」
  const currentCourse = (cr) => {
    if (!cr) return null;
    const nowStr = `${todayISO()} ${pad(new Date().getHours())}:${pad(new Date().getMinutes())}:${pad(new Date().getSeconds())}`;
    const rows = (S.rows || []).filter((x) => matchRoomRow(x, cr));
    return rows.find((x) => x.start <= nowStr && x.end >= nowStr)
        || rows.filter((x) => x.start > nowStr).sort((a, b) => a.start < b.start ? -1 : 1)[0]
        || null;
  };

  const paintAttLive = async () => {
    const box = $('#attLive');
    if (!box) return;
    const r = room();
    const mySeq = ++attLiveSeq;
    box.innerHTML = '<div class="att-live-load">正在读取到课人数…</div>';
    const cur = currentCourse(r);
    const qs = [`room=${encodeURIComponent(r.name)}`, `date=${S.date}`];
    if (cur && cur.start) qs.push(`start=${encodeURIComponent(cur.start)}`);
    if (cur && cur.period) qs.push(`period=${encodeURIComponent(cur.period)}`);
    if (cur && cur.jxbjh) qs.push(`jxbjh=${encodeURIComponent(cur.jxbjh)}`);
    try {
      const d = await fetchJSON(`/api/attendance/live?${qs.join('&')}`);
      if (mySeq !== attLiveSeq) return;               // 快速切教室时丢弃旧响应
      const n = d.present;
      const hasNum = n !== null && n !== undefined;
      const exp = d.expected != null ? d.expected : (cur && cur.expected != null ? cur.expected : null);
      const rate = d.rate;
      const rateTxt = (rate === null || rate === undefined)
        ? '—'
        : (rate * 100).toFixed(1) + '%';
      const statusMap = {
        ok: ['已识别', 'ok'], no_frame: ['抓流失败', 'warn'],
        no_camera: ['无/未解锁摄像头', 'mute'], stale: ['画面陈旧', 'warn'],
        model_error: ['模型异常', 'warn'], no_data: ['今日暂无记录', 'mute'],
      };
      let st = statusMap[d.status] || [d.status || '未知', 'mute'];
      let ageMin = null;
      if (d.updatedAt) {
        const t = new Date(d.updatedAt.replace(' ', 'T'));
        if (!isNaN(t.getTime())) ageMin = Math.floor((Date.now() - t.getTime()) / 60000);
      }
      if (ageMin !== null && ageMin > 90 && st[1] === 'ok') {
        st = ['数据陈旧（' + Math.round(ageMin / 60) + 'h 前）', 'warn'];
      }
      const series = (d.series || []).slice(-8);
      const maxV = Math.max(1, ...series.map((x) => Number(x.present) || 0));
      const trend = series.length
        ? series.map((x) => {
            const v = Number(x.present) || 0;
            const h = Math.max(6, Math.round((v / maxV) * 34));
            return `<span class="att-live-bar" title="${esc(x.at || x.slot)} · ${v} 人">`
                 + `<i style="height:${h}px"></i><b>${v}</b></span>`;
          }).join('')
        : '<span class="att-live-notrend">今日暂无采样点</span>';
      box.innerHTML = `
        <div class="att-live-head">
          <span class="att-live-title">当前课程到课人数</span>
          <span class="att-live-pill ${st[1]}">${esc(st[0])}</span>
        </div>
        <div class="att-live-course">
          ${cur
            ? `<b>第${esc(cur.period || '?')}节</b> · ${esc(cur.course || '—')} · ${esc(cur.teacher || '—')}
               <span class="att-live-time">${esc((cur.start || '').slice(11, 16))}–${esc((cur.end || '').slice(11, 16))}</span>`
            : '<span class="mute">此刻没有正在上的课（课表未匹配或已下课）</span>'}
        </div>
        <div class="att-live-body">
          <div class="att-live-num ${cur ? '' : 'is-muted'}">
            <b>${cur ? (hasNum ? n : '—') : '—'}</b><span>${cur ? (exp ? `/ ${exp} 人` : '人') : '本节无课'}</span>
          </div>
          <div class="att-live-meta">
            <div><span class="k">${esc(d.rateLabel || (exp ? '出勤率' : '上座率'))}</span>
                 <span class="v ${rate !== null && rate >= 0.9 ? 'good' : (rate !== null && rate < 0.5 ? 'bad' : '')}">${rateTxt}</span></div>
            ${exp ? `<div><span class="k">选课应到</span><span class="v">${exp} 人</span></div>` : ''}
            <div><span class="k">参考口径</span><span class="v">${esc(d.rateHint || '—')}</span></div>
            <div><span class="k">更新</span><span class="v">${esc((d.updatedAt || '').slice(11) || '—')}${ageMin !== null ? `（${ageMin < 1 ? '刚刚' : ageMin + ' 分钟前'}）` : ''}</span></div>
            ${!cur && hasNum ? `<div><span class="k">最近采样</span><span class="v">${n} 人（非本节课）</span></div>` : ''}
          </div>
        </div>
        <div class="att-live-trend">${trend}</div>
        ${d.needSample && cur ? '<div class="att-live-foot" style="margin-top:6px">本节课将在整点巡检时自动补采</div>' : ''}
        <div class="att-live-foot">
          画面识别估算 · 空教室恒为 0 · 数值为最近一次采样，非实时视频逐帧
          ${d.snapUrl ? ` · <a href="${esc(d.snapUrl)}" target="_blank">查看证据图</a>` : ''}
        </div>`;
    } catch (e) {
      if (mySeq !== attLiveSeq) return;
      box.innerHTML = '<div class="att-live-load">人数接口不可用（' + esc(String(e.message || e).slice(0, 40)) + '）</div>';
    }
  };

  // ---- 当前教室「听课状态」（延伸方向）-------------------------------------
  // 数据源：/api/state/live?room=<教室名>
  // 口径：这是**行为观察**，不是认知判断。抬头率 ≠ 专注率 —— 抬头可能只是
  //       机械地朝向讲台（伪专注）；低头可能是记笔记（ICAP 里的主动参与）。
  //       所以卡片把「抬头率」和「投入率」分开列，并把八个状态归成
  //       「专注类 / 分心类」两个大盘给管理者看，细粒度留在状态明细里。
  //       判定规则在服务端 tools/states.py，前端不做任何状态判定。
  let stLiveSeq = 0;

  const ST_FOCUS = ['listening', 'writing', 'reading', 'interacting'];  // 计入专注类
  const ST_DISTRACT = ['distracted', 'phone', 'sprawled'];              // 计入分心类

  const paintStateLive = async () => {
    const box = $('#stLive');
    if (!box) return;
    const r = room();
    const mySeq = ++stLiveSeq;
    try {
      let d = await fetchJSON(`/api/state/live?room=${encodeURIComponent(r.name)}&date=${S.date}`);
      if (mySeq !== stLiveSeq) return;
      // 当前教室当天没采过状态时，回退到当天任意一条最近采样，
      // 并明确标出是哪个教室 —— 否则演示时默认教室常常一片空白。
      // 关键是「标注来源」，不能让看的人误以为是本教室的数据。
      if (d && d.empty) {
        const fb = await fetchJSON(`/api/state/live?date=${S.date}`);
        if (mySeq !== stLiveSeq) return;
        if (fb && !fb.empty) {
          d = fb;
          d.__fallbackRoom = (fb.session || {}).room || '';
        }
      }
      if (!d || d.empty || !d.session) {
        box.hidden = false;
        box.innerHTML = `
          <div class="st-head">
            <span class="st-title">听课状态</span>
            <span class="st-pill mute">今日暂无采样</span>
          </div>
          <div class="st-empty">今天还没有任何听课状态采样。状态采集比计数更依赖连续帧，
            由 <code>tools/state_worker.py</code> 在课中采集。</div>`;
        return;
      }
      const s = d.session || {};
      const mix = s.stateMix || {};
      const spec = {};
      ((d.catalog || {}).states || []).forEach((x) => { spec[x.key] = x; });

      // 归成两大盘：专注类 vs 分心类（管理者一眼能看懂的口径）
      let focus = 0, distract = 0;
      ST_FOCUS.forEach((k) => { focus += (mix[k] || 0); });
      ST_DISTRACT.forEach((k) => { distract += (mix[k] || 0); });
      const tot = focus + distract || 1;
      const focusPct = focus / tot, distractPct = distract / tot;

      const pctTxt = (v) => (v == null ? '—' : (v * 100).toFixed(0) + '%');
      const age = d.ageMin;
      const ageTxt = age == null ? '' : (age < 1 ? '刚刚' : age + ' 分钟前');

      // 状态明细条（按占比排序，只显示 >2% 的，避免噪声）
      const bars = Object.keys(mix)
        .filter((k) => mix[k] > 0.02)
        .sort((a, b) => mix[b] - mix[a])
        .map((k) => {
          const sp = spec[k] || { label: k, color: '#95a5a6' };
          return `<div class="st-bar-row" title="${esc(sp.howToTell || '')}">
            <span class="st-bar-lab">${esc(sp.label)}</span>
            <span class="st-bar-track"><i style="width:${(mix[k] * 100).toFixed(1)}%;background:${esc(sp.color)}"></i></span>
            <span class="st-bar-val">${pctTxt(mix[k])}</span>
          </div>`;
        }).join('');

      const pats = (s.patterns || []).slice(0, 4).map((p) =>
        `<span class="st-pat" title="${esc(p.desc || '')}">${esc(p.label || p.key)}</span>`
      ).join('');

      box.hidden = false;
      box.innerHTML = `
        <div class="st-head">
          <span class="st-title">听课状态</span>
          <span class="st-pill ${(s.confidence || 0) >= 0.5 ? 'ok' : 'warn'}">
            ${s.confidence == null ? '置信度—' : '置信度 ' + (s.confidence * 100).toFixed(0) + '%'}
          </span>
          ${d.__fallbackRoom ? `<span class="st-pill mute">取自 ${esc(d.__fallbackRoom)}</span>` : ''}
          ${ageTxt ? `<span class="st-age">${esc(ageTxt)}</span>` : ''}
        </div>

        <div class="st-split">
          <div class="st-split-i st-focus">
            <b>${pctTxt(focusPct)}</b><span>专注类</span>
            <small>听讲/记笔记/阅读/互动</small>
          </div>
          <div class="st-split-i st-distract">
            <b>${pctTxt(distractPct)}</b><span>分心类</span>
            <small>走神/玩手机/趴桌</small>
          </div>
        </div>

        <div class="st-metrics">
          <div><span class="k">抬头率</span><span class="v">${pctTxt(s.headUpRate)}</span></div>
          <div><span class="k">低头率</span><span class="v">${pctTxt(s.headDownRate)}</span></div>
          <div><span class="k">投入率</span><span class="v">${pctTxt(s.engagementRate)}</span></div>
          <div><span class="k">参与深度</span><span class="v">${esc(s.depth || '—')}</span></div>
        </div>

        <div class="st-bars">${bars || '<div class="st-empty-sm">状态占比暂无</div>'}</div>
        ${pats ? `<div class="st-pats">${pats}</div>` : ''}

        <div class="st-foot">
          行为观察，非认知判断 · 抬头 ≠ 专注（可能伪专注）· 低头可能是记笔记 ·
          仅作教学参考，不作考核依据
          ${s.snap ? ` · <a href="/${esc(s.snap)}" target="_blank">查看标注图</a>` : ''}
          · <a href="#/engagement">明细</a>
        </div>`;
    } catch (e) {
      if (mySeq !== stLiveSeq) return;
      box.hidden = false;
      box.innerHTML = '<div class="st-empty">状态接口不可用（' +
        esc(String(e.message || e).slice(0, 40)) + '）</div>';
    }
  };

  const paintRoomList = () => {
    paintAttLive();
    paintStateLive();
    const r = room();
    const meta = $('#roomMeta');
    if (meta) {
      const names = new Set([r.name, r.apiName, ...(r.apiNames || [])].filter(Boolean));
      const ev = (S.cards || []).filter((c) => c.room && names.has(c.room))[0];
      // /api/classrooms 直出 data/classrooms.json，字段是 authGroup / cameraReady
      // （group / authConfigured 是 /api/att/* 的对外契约，教室对象上没有）
      const grp = r.authGroup || r.group || 'upgrade';
      const ready = (r.cameraReady !== undefined) ? r.cameraReady : r.authConfigured;
      const camGrp = grp === 'exam_bc'
        ? (ready ? '标准化考场 · 已接入' : '标准化考场 · 待配 EXAM_CAM_PWD')
        : '2025多媒体改造 · 已接入';
      meta.innerHTML = `
        <div><span class="k">教室</span><span class="v">${esc(r.name)}${r.size ? `（${esc(r.size)}）` : ''}</span></div>
        <div><span class="k">接入状态</span><span class="v">${esc(camGrp)}</span></div>
        <div><span class="k">前摄像头</span><span class="v">${esc(r.frontIp || '—')}</span></div>
        <div><span class="k">后摄像头</span><span class="v">${esc(r.backIp || '—')}</span></div>
        <div><span class="k">课表关联</span><span class="v">${r.matched ? esc(r.apiName || (r.apiNames || [])[0] || '已匹配') : '未匹配'}</span></div>
        <div><span class="k">最近插卡</span><span class="v">${ev ? `${esc(ev.hm)} ${esc(ev.person)} · ${esc(ev.action)}` : '今日无记录'}</span></div>
        <div><span class="k">读卡设备</span><span class="v">${ev ? esc(ev.device) : '未映射'}</span></div>`;
    }
    const box = $('#roomList'), hint = $('#roomHint');
    const items = S.rows.filter((x) => matchRoomRow(x, r));
    if (!r.matched && !items.length) {
      hint.textContent = '课表中未匹配';
      box.innerHTML = '<div class="empty" style="min-height:64px">本学期课表中未找到该教室</div>';
      return;
    }
    hint.textContent = `共 ${items.length} 节`;
    if (!items.length) {
      box.innerHTML = '<div class="empty" style="min-height:64px">今日无课</div>';
      return;
    }
    const n = new Date();
    const nowS = `${todayISO()} ${pad(n.getHours())}:${pad(n.getMinutes())}:${pad(n.getSeconds())}`;
    box.innerHTML = items.map((x) => `<div class="mini-row ${x.start <= nowS && x.end >= nowS ? 'now' : ''}" title="${esc(x.status)} · ${esc(x.statusReason || '')}">
        <span class="p">第${esc(x.period)}节</span>
        <span class="c" title="${esc(x.course)} · ${esc(x.teacher)}">${esc(x.course)} · ${esc(x.teacher)}${x.expected ? ` (${x.expected}人)` : ''}</span>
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
    const clsRow = (S.rows || []).find((x) => x.id === f.classId);
    const cardText = clsRow && clsRow.cardUser
      ? clsRow.cardUser + (clsRow.cardStaffNo ? `(${clsRow.cardStaffNo})` : '')
      : '未刷卡';
    const finalText = clsRow
      ? `${clsRow.status}${clsRow.statusReason ? '：' + clsRow.statusReason : ''}`
      : '—';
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
        <span class="hint">${esc(f.checkedAt || f.ts || '')}${f.final ? ` · ${faceFinalMark(f)}（第${f.attempts || 1}次）` : (f.attempts ? ` · 第 ${f.attempts} 次` : '')}${f.stale ? ' · 最近有效 ' + esc(f.ts || '') : ''}</span>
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
          <div><span class="k">刷卡</span><span class="v">${esc(cardText)}</span></div>
          <div style="grid-column:1/-1"><span class="k">判定</span><span class="v">${esc(finalText)}</span></div>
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
      // 切教室/切前后/切画质时强制重建连接（MJPEG 长连接断开后不会自动恢复）
      const key = `${side}|${r.id}|${S.quality}`;
      if (img.dataset.key !== key) {
        img.dataset.key = key;
        img.src = st.url + (st.url.includes('?') ? '&' : '?') + '_=' + Date.now();
      }
      img.hidden = false;
      cv.style.display = 'none';
      $('#camHint').textContent = (st.test ? '测试信号' : '实时画面') + ' · ' + (QUALITY_LABEL[S.quality] || '流畅') + ' · MJPEG';
      $('#camIp').textContent = `${side === 'back' ? r.backIp : r.frontIp} · 实时`;
    } else {
      img.hidden = true;
      img.removeAttribute('src');
      img.dataset.key = '';
      cv.style.display = 'block';
      const pend = roomAuthPending(r, side);
      const ipStr = (side === 'back' ? r.backIp : r.frontIp) || '无';
      $('#camHint').textContent = pend ? '考场摄像头已发现 · 待配置 EXAM_CAM_PWD 解锁实时流' : '模拟画面 · 待接入 RTSP';
      $('#camIp').textContent = `${ipStr} · ${pend ? '待配密码' : '1080P'}`;
    }
    $('#camRoom').textContent = `${r.name} · ${side === 'back' ? '后' : '前'}`;
    paintRoomList();
    paintFace();
  };
  paintCam();

  bldSel.onchange = () => {
    rebuildRoomOptions();
    S.live.page = 1;
    paintCam();
    if (S.live.onlyRoom) drawTable();
  };

  const getList = () => {
    let l = list;
    if (S.live.onlyRoom) {
      const r = room();
      l = list.filter((x) => matchRoomRow(x, r));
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
      { key: 'teacher', title: '姓名', width: '9%', cls: 'name' },
      { key: 'teacherNo', title: '教工号', width: '7%' },
      { key: 'college', title: '学院/单位', width: '16%' },
      { key: 'room', title: '上课教室', width: '11%' },
      { key: 'period', title: '节次', width: '6%', render: (r) => `第 ${esc(r.period)} 节` },
      { key: 'status', title: '判定', width: '14%', sortable: false, render: (r) => `<span class="badge ${STATUS_KIND[r.status] || 'muted'}" title="${esc(r.status)} · ${esc(r.statusReason || r.cardNote || '')}">${esc(r.status === '无刷卡数据' ? '无数据' : r.status.replace('上课', ''))}</span>` },
      { key: 'evidence', title: '刷卡 / 人脸', width: '24%', sortable: false, render: (r) => {
        const c = r.cardUser ? `${esc(r.cardUser)}${r.cardStaffNo ? `(${esc(r.cardStaffNo)})` : ''}` : '未刷卡';
        let f = '—';
        if (r.faceUser) f = `${esc(r.faceUser)}${r.faceScore != null ? ' ' + Number(r.faceScore).toFixed(2) : ''}`;
        else if (r.faceState === 'unidentified') f = '人脸未识别';
        else if (r.faceState === 'no_face') f = '未抓到人脸';
        else if (r.faceState === 'pending') f = '等待识别';
        else if (r.faceState === 'uncertain') f = '置信不足';
        else if (!r.face) f = '无识别数据';
        return `<div class="muted" title="${esc(r.cardNote || '')}">刷卡：${c}${r.cardTime ? ' · ' + esc(hhmm(r.cardTime)) : ''}</div><div class="muted" title="${esc(r.faceNote || '')}">人脸：${f}</div>`;
      } },
      { key: 'weeks', title: '备注', width: '13%', sortable: false, render: (r) => `<span class="muted" title="${esc(r.weeks || '')}">${esc(String(r.weeks || r.oddEven || '—').split(/[:：；]/)[0])}</span>` },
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
  const kinds = ['正常上课', '正常上课（未刷卡）', '正常上课（仅刷卡）', '借卡上课', '代课', '待核实'];
  const counts = kinds.map((k) => S.rows.filter((r) => r.status === k).length);
  const colors = ['#2e9e5b', '#4fa3a5', '#7fb3d5', '#e08b1e', '#d9534f', '#9aa8b5'];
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
        <div class="panel-head"><span class="title">判定结果分布</span><span class="hint">课表 + 刷卡 + 人脸联合判定 · 待核实不判缺课</span></div>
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
            <div style="font-size:10.5px;color:#93a4b3;margin-top:2px;line-height:1.5">待核实 = 无刷卡且未抓到可信人脸，或刷卡人与课表教师不符且讲台身份未确认，不判缺课</div>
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
  const allRooms = S.classrooms.rooms || [];
  const snapState = S.snapWall || (S.snapWall = { bld: '', mode: '', page: 1, pageSize: 16 });
  const buildings = [...new Set(allRooms.map((r) => r.building || '其他'))];
  const readyAll = allRooms.filter((r) => streamOfRoom(r)?.snap).length;
  const pendingAll = allRooms.filter((r) => !streamOfRoom(r)?.snap && roomAuthPending(r)).length;
  if (!pendingAll && snapState.mode === 'pending') snapState.mode = '';

  view.innerHTML = `
    <section class="panel">
      <div class="panel-head">
        <span class="title">监控截图数据</span>
        <span class="hint">${allRooms.length} 间监控教室 · ${readyAll} 路实时抓拍</span>
      </div>
      <div class="panel-body">
        <div class="cam-ctrl" style="margin:0 0 10px">
          <span class="label">教学楼</span>
          <select id="snapBld" style="max-width:150px">
            <option value="">全部楼栋 (${allRooms.length})</option>
            ${buildings.map((b) => `<option value="${esc(b)}">${esc(b)}</option>`).join('')}
          </select>
          ${pendingAll ? `<span class="label">状态</span>
          <select id="snapMode" style="max-width:140px">
            <option value="">全部教室</option>
            <option value="ready">已连通实时流 (${readyAll})</option>
            <option value="pending">待配考场密码 (${pendingAll})</option>
          </select>` : ''}
          <span class="spacer"></span>
          <span class="hint" id="snapInfo"></span>
          <button class="btn" id="snapPrev">上一页</button>
          <button class="btn" id="snapNext">下一页</button>
        </div>
        <div class="shots" id="shots"></div>
      </div>
    </section>`;

  const box = $('#shots');
  const bldSel = $('#snapBld'), modeSel = $('#snapMode');
  if (snapState.bld && !buildings.includes(snapState.bld)) snapState.bld = '';
  bldSel.value = snapState.bld;
  if (modeSel) modeSel.value = snapState.mode;

  let activeTimers = [];
  let activeSims = [];
  const clearWall = () => {
    activeTimers.forEach((t) => clearInterval(t));
    activeSims.forEach((s) => s.stop());
    activeTimers = [];
    activeSims = [];
  };
  const onLeave = () => { clearWall(); window.removeEventListener('hashchange', onLeave); };
  window.addEventListener('hashchange', onLeave, { once: true });

  const drawWall = () => {
    clearWall();
    const list = allRooms.filter((r) => {
      if (snapState.bld && (r.building || '其他') !== snapState.bld) return false;
      const hasSnap = Boolean(streamOfRoom(r)?.snap);
      if (snapState.mode === 'ready' && !hasSnap) return false;
      if (snapState.mode === 'pending' && hasSnap) return false;
      return true;
    });
    const pages = Math.max(1, Math.ceil(list.length / snapState.pageSize));
    snapState.page = Math.max(1, Math.min(pages, snapState.page));
    const slice = list.slice((snapState.page - 1) * snapState.pageSize, snapState.page * snapState.pageSize);
    $('#snapInfo').textContent = `第 ${snapState.page} / ${pages} 页 · 共 ${list.length} 间`;
    $('#snapPrev').disabled = snapState.page <= 1;
    $('#snapNext').disabled = snapState.page >= pages;

    box.innerHTML = '';
    if (!slice.length) {
      box.innerHTML = '<div class="empty" style="min-height:120px">当前筛选下没有教室</div>';
      return;
    }
    slice.forEach((r, i) => {
      const el = document.createElement('div');
      el.className = 'shot';
      const st = streamOfRoom(r);
      if (st && st.snap) {
        el.innerHTML = `<div class="img"><img src="${esc(st.snap)}?t=${Date.now()}" alt=""></div>
          <div class="meta"><span>${esc(r.name)}</span><span>实时抓拍</span></div>`;
        box.appendChild(el);
        const img = $('img', el);
        activeTimers.push(setInterval(() => { img.src = `${st.snap}?t=${Date.now()}`; }, 5000));
        return;
      }
      const label = roomAuthPending(r) ? '待配 EXAM_CAM_PWD' : esc(r.frontIp || '未接流');
      el.innerHTML = `<div class="img"><canvas></canvas></div>
        <div class="meta"><span>${esc(r.name)}</span><span>${label}</span></div>`;
      box.appendChild(el);
      const sim = new CameraSim($('canvas', el), i + 11);
      activeSims.push(sim);
      activeTimers.push(setTimeout(() => sim.stop(), 1200));
    });
  };

  bldSel.onchange = () => { snapState.bld = bldSel.value; snapState.page = 1; drawWall(); };
  if (modeSel) modeSel.onchange = () => { snapState.mode = modeSel.value; snapState.page = 1; drawWall(); };
  $('#snapPrev').onclick = () => { if (snapState.page > 1) { snapState.page -= 1; drawWall(); } };
  $('#snapNext').onclick = () => { snapState.page += 1; drawWall(); };
  drawWall();
}

// ---------------------------------------------------------------- 人脸识别
async function renderFace(view) {
  await Promise.all([loadFaceStatus(true), loadFaceEvents(S.date), loadClassrooms()]);
  const st = (S.face && S.face.status) || {};
  const worker = st.worker || {};
  const db = (S.face && S.face.db) || {};
  const rooms = Object.values(st.rooms || {});
  const count = (k) => rooms.filter((r) => r.state === k).length;
  const thresholdValues = Array.isArray(worker.thresholdValues) ? worker.thresholdValues.map(Number) : [];
  const tMin = thresholdValues.length ? Math.min(...thresholdValues) : null;
  const tMax = thresholdValues.length ? Math.max(...thresholdValues) : null;
  const thresholds = tMin == null
    ? String(worker.threshold ?? db.threshold ?? '—')
    : (tMin === tMax ? tMin.toFixed(2) : `${tMin.toFixed(2)}–${tMax.toFixed(2)}`);
  const order = { mismatch: 0, error: 1, unidentified: 2, uncertain: 3, no_face: 4, match: 5, identified: 6, no_reference: 7, no_schedule: 8, no_class: 9 };
  const latest = [...rooms].sort((a, b) => (order[a.state] ?? 9) - (order[b.state] ?? 9) || String(a.room).localeCompare(String(b.room)));
  const report = db.report || {};
  const dbN = report.people || (db.people || []).length;
  const updated = st.updatedAt || '';

  view.innerHTML = `
    <div class="kpi-row" style="grid-template-columns:repeat(5,1fr)">
      ${kpi('监控教室', rooms.length, '后摄像头覆盖', 'M3 4h18v12H3zM8 18h8v2H8z')}
      ${kpi('已核验', count('match'), '人与课表一致', 'M9 16.2 4.8 12l-1.4 1.4L9 19 21 7l-1.4-1.4z')}
      ${kpi('人脸不符', count('mismatch'), '讲台非课表教师', 'M12 2 1 21h22zM12 8l7 11H5z')}
      ${kpi('待确认 / 未识别', count('uncertain') + count('unidentified') + count('no_face'), '相似度不足 / 不在底库 / 背对', 'M12 3a9 9 0 1 0 0 18A9 9 0 0 0 12 3zm.9 4v5.3l3.8 2.2-.9 1.5-4.7-2.7V7z')}
      ${kpi('教师底库', dbN, `${esc(db.recognizer || '人脸特征')}`, 'M12 5a3.2 3.2 0 1 1 0 6.4A3.2 3.2 0 0 1 12 5zM5 20c0-3.4 3.1-5.6 7-5.6s7 2.2 7 5.6z')}
    </div>
    <section class="panel" style="margin-top:8px">
      <div class="panel-head">
        <span class="title">各教室人脸核验（最新一轮）</span>
        <span class="hint">${esc(updated || 'worker 尚未上报')} · 阈值 ${esc(thresholds)} · 底库 ${esc(String(worker.dbGeneratedAt || db.generatedAt || ''))}</span>
      </div>
      <div class="table-wrap" id="faceRooms"></div>
      <div class="panel-body" style="padding-top:0">
        <div class="notice" style="margin:0">
          <b>识别链路：</b>后摄像头 1080p 主码流 → YuNet 检测 → SFace 5 点对齐 → ArcFace 提特征 → 与教师照片底库比对。
          当前覆盖 <b>${rooms.length}</b> 间教室的后摄像头；远机位教室脸部像素较小，识别结果仅作参考。
          每节课在整节课内每 ${esc(String(worker.retryInterval || 30))} 秒等待一次正脸，抓到确定身份即固定，不再重复采样。
          无课表教室每小时最多识别 ${esc(String(worker.unscheduledAttempts || 2))} 次。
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
        { key: 'room', title: '教室', width: '13%', render: (r) => esc(r.room) },
        { key: 'course', title: '当前课程', width: '17%', render: (r) => r.course ? `${esc(r.course)}<div class="muted">第 ${esc(r.period || '—')} 节 ${esc(hhmm(r.start))}-${esc(hhmm(r.end))}</div>` : '<span class="muted">—</span>' },
        { key: 'scheduled', title: '课表教师', width: '11%', render: (r) => r.scheduled && r.scheduled.xm ? `${faceAvatar(r.scheduled.xgh, r.scheduled.xm)}${esc(r.scheduled.xm)}` : '<span class="muted">—</span>' },
        { key: 'match', title: '讲台识别', width: '12%', render: (r) => (r.state !== 'unidentified' && r.match && r.match.xm) ? `${faceAvatar(r.match.xgh, r.match.xm)}${esc(r.match.xm)}` : '<span class="muted">—</span>' },
        { key: 'score', title: '相似度', width: '12%', render: (r) => `<span class="muted">讲台 ${r.state === 'unidentified' || r.score == null ? '—' : Number(r.score).toFixed(3)}<br>课表 ${r.scheduledScore == null ? '—' : Number(r.scheduledScore).toFixed(3)}</span>` },
        { key: 'state', title: '状态', width: '15%', render: (r) => faceBadge(r) + (r.final ? ` <span class="muted">${faceFinalMark(r)}（第${r.attempts || 1}次）</span>` : (r.attempts ? ` <span class="muted">第${r.attempts}次</span>` : '')) + (r.stale ? ' <span class="muted">沿用</span>' : '') },
        { key: 'ts', title: '时间', width: '11%', render: (r) => `<span class="muted">${esc((r.checkedAt || r.ts || '').slice(11, 19))}</span>` },
        { key: 'snap', title: '证据', width: '6%', render: snapLink },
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
        { key: 'room', title: '教室', width: '12%', render: (r) => esc(r.room) },
        { key: 'course', title: '课程', width: '20%' },
        { key: 'scheduled', title: '课表教师', width: '12%', render: (r) => r.scheduled && r.scheduled.xm ? `${faceAvatar(r.scheduled.xgh, r.scheduled.xm)}${esc(r.scheduled.xm)}` : '—' },
        { key: 'match', title: '识别到', width: '12%', render: (r) => (r.state !== 'unidentified' && r.match && r.match.xm) ? `${faceAvatar(r.match.xgh, r.match.xm)}${esc(r.match.xm)}` : '—' },
        { key: 'score', title: '分数', width: '8%', render: (r) => (r.state === 'unidentified' || r.score == null) ? '—' : Number(r.score).toFixed(3) },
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

// ---------------------------------------------------------------- 教学运行宏观统计（独立设计，不复用现有组件）
const FX_SEG = [['classes', '课次', '#1b7fc4'], ['grad', '研究生课次', '#7b6cf6']];

function fxMix(c1, c2, t) {
  const a = c1.match(/\w\w/g).map((h) => parseInt(h, 16));
  const b = c2.match(/\w\w/g).map((h) => parseInt(h, 16));
  return `rgb(${a.map((v, i) => Math.round(v + (b[i] - v) * t)).join(',')})`;
}

const fxNum = (v) => (v == null ? '—' : Number(v).toLocaleString('zh-CN'));
const fxPct = (v) => (v == null ? '—' : Number(v).toFixed(1) + '%');

/* 学院 × 时间 热力矩阵 */
function fxHeat(colleges, buckets, cross) {
  if (!colleges.length || !buckets.length) {
    return '<div class="fx-empty"><b>还没有可汇总的课表数据</b>先同步课表缓存</div>';
  }
  const cols = buckets.slice().reverse().slice(-10);
  const rows = colleges.slice(0, 8);
  const cellMap = {};
  (cross || []).forEach((c) => { cellMap[c.college] = c.cells || {}; });
  let max = 1;
  rows.forEach((r) => cols.forEach((b) => {
    const x = (cellMap[r.name] || {})[b.key];
    if (x) max = Math.max(max, x.classes || 0);
  }));
  const labW = 176, cw = 48, ch = 30, gx = 5, gy = 5, topH = 20;
  const W = labW + cols.length * (cw + gx);
  const H = topH + rows.length * (ch + gy) + 4;
  let out = `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" role="img" aria-label="学院与时间课次分布">`;
  cols.forEach((b, j) => {
    out += `<text x="${labW + j * (cw + gx) + cw / 2}" y="13" text-anchor="middle" font-size="10" fill="#7d92a4">${esc(b.label.split(' ')[0]).slice(0, 9)}</text>`;
  });
  rows.forEach((r, i) => {
    const y = topH + i * (ch + gy);
    const nm = r.name.length > 16 ? r.name.slice(0, 16) + '…' : r.name;
    out += `<text x="0" y="${y + ch / 2 + 4}" font-size="11" fill="#35506a"><title>${esc(r.name)}</title>${esc(nm)}</text>`;
    cols.forEach((b, j) => {
      const x = labW + j * (cw + gx);
      const cell = (cellMap[r.name] || {})[b.key];
      const v = cell ? (cell.classes || 0) : 0;
      const t = v ? 0.14 + 0.86 * (v / max) : 0;
      const fill = v ? fxMix('dff0f7', '1b7fc4', t) : '#f4f8fb';
      const txt = v ? (t > 0.55 ? '#ffffff' : '#16506f') : '';
      out += `<g><title>${esc(`${r.name} · ${b.label}：${v} 课次`)}</title>`
        + `<rect x="${x}" y="${y}" width="${cw}" height="${ch}" rx="6" fill="${fill}"/>`
        + (v ? `<text x="${x + cw / 2}" y="${y + ch / 2 + 4}" text-anchor="middle" font-size="11.5" font-weight="700" fill="${txt}">${v}</text>` : '')
        + '</g>';
    });
  });
  out += '</svg>';
  const legend = [0, 0.25, 0.5, 0.75, 1]
    .map((t) => `<i style="background:${t ? fxMix('dff0f7', '1b7fc4', 0.14 + 0.86 * t) : '#f4f8fb'}"></i>`).join('');
  return `<div class="fx-heat">${out}</div><div class="fx-legend">少${legend}多<span style="margin-left:10px">格内为课次</span></div>`;
}

/* 时间桶趋势：柱＝课次，折线＝插卡教师占任课教师比例 */
function fxTrend(buckets) {
  if (!buckets.length) return '<div class="fx-empty"><b>暂无时间趋势</b></div>';
  const data = buckets.slice().reverse();
  const n = data.length;
  const W = 660, H = 186, L = 46, R = 16, T = 18, B = 42;
  const iw = W - L - R, ih = H - T - B;
  const maxV = Math.max(1, ...data.map((d) => d.classes || 0));
  const step = iw / Math.max(1, n);
  const bw = Math.min(52, step * 0.52);
  let g = '';
  [0, 0.25, 0.5, 0.75, 1].forEach((f) => {
    const y = T + ih * (1 - f);
    g += `<line x1="${L}" y1="${y.toFixed(1)}" x2="${W - R}" y2="${y.toFixed(1)}" stroke="#eef3f8"/>`
      + `<text x="${L - 7}" y="${(y + 3.5).toFixed(1)}" text-anchor="end" font-size="9.5" fill="#a3b4c2">${Math.round(maxV * f).toLocaleString('zh-CN')}</text>`;
  });
  let bars = '', pts = [];
  data.forEach((d, i) => {
    const cx = L + step * (i + 0.5);
    const h = ih * ((d.classes || 0) / maxV);
    bars += `<rect x="${(cx - bw / 2).toFixed(1)}" y="${(T + ih - h).toFixed(1)}" width="${bw.toFixed(1)}" height="${Math.max(1, h).toFixed(1)}" rx="4" fill="url(#fxg)">`
      + `<title>${esc(`${d.label}\n课次 ${d.classes} · 教师 ${d.teachers} · 教室 ${d.rooms}`)}</title></rect>`;
    const rate = d.teachers ? (d.cardTeachers || 0) / d.teachers : 0;
    pts.push([cx, T + ih - ih * Math.min(1, rate)]);
  });
  let line = '';
  if (pts.length > 1) {
    line = `<polyline fill="none" stroke="#12b5a5" stroke-width="2" stroke-linejoin="round" points="${pts.map((p) => `${p[0].toFixed(1)},${p[1].toFixed(1)}`).join(' ')}"/>`
      + pts.map((p) => `<circle cx="${p[0].toFixed(1)}" cy="${p[1].toFixed(1)}" r="3" fill="#fff" stroke="#12b5a5" stroke-width="2"/>`).join('');
  }
  const labels = data.map((d, i) => {
    const cx = L + step * (i + 0.5);
    const rate = d.teachers ? ((d.cardTeachers || 0) / d.teachers * 100).toFixed(0) : '0';
    return `<text x="${cx.toFixed(1)}" y="${H - 22}" text-anchor="middle" font-size="9.5" fill="#8499aa">${esc(d.label.split(' ')[0]).slice(0, 10)}</text>`
      + `<text x="${cx.toFixed(1)}" y="${H - 8}" text-anchor="middle" font-size="9" fill="#12b5a5">${rate}%</text>`;
  }).join('');
  return `<div class="fx-trend"><svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">
    <defs><linearGradient id="fxg" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="#3d9fdc"/><stop offset="100%" stop-color="#1b6fa6"/></linearGradient></defs>
    ${g}${bars}${line}${labels}
    <text x="${L}" y="${T - 5}" font-size="9" fill="#a3b4c2">课次</text>
    <text x="${W - R}" y="${T - 5}" text-anchor="end" font-size="9" fill="#12b5a5">折线＝插卡教师占比</text>
  </svg></div>`;
}

/* 学院排行 */
function fxRank(colleges) {
  if (!colleges.length) return '<div class="fx-empty"><b>暂无学院数据</b></div>';
  const top = colleges.slice(0, 9);
  const maxV = Math.max(1, ...top.map((c) => c.classes || 0));
  const total = colleges.reduce((a, c) => a + (c.classes || 0), 0) || 1;
  return top.map((c, i) => {
    const w = Math.max(3, (c.classes / maxV) * 100);
    const gradW = c.classes ? ((c.grad || 0) / c.classes) * 100 : 0;
    return `<div class="fx-rank-row">
      <div class="fx-rank-top">
        <span class="n">${i + 1}</span>
        <span class="nm" title="${esc(c.name)}">${esc(c.name)}</span>
        <span class="v">${fxNum(c.classes)}</span>
        <span class="p">${((c.classes / total) * 100).toFixed(1)}%</span>
      </div>
      <div class="fx-track" style="width:${w}%">
        <i style="width:${(100 - gradW).toFixed(1)}%;background:#2d8fd0"></i>
        <i style="width:${gradW.toFixed(1)}%;background:#7b6cf6"></i>
      </div>
    </div>`;
  }).join('');
}

/* 逐日运行明细 */
function fxDaily(daily) {
  if (!daily || !daily.length) return '<div class="fx-empty"><b>暂无逐日数据</b></div>';
  const rows = daily.slice().reverse().map((d) => {
    const rate = d.teachers ? ((d.cardTeachers / d.teachers) * 100).toFixed(1) : null;
    return `<tr>
      <td class="name">${esc(d.date.slice(5))}</td>
      <td class="num">${fxNum(d.classes)}</td>
      <td class="num fx-muted">${fxNum(d.teachers)}</td>
      <td class="num">${d.cardTeachers}</td>
      <td class="num" style="color:${rate && Number(rate) > 25 ? '#12a08f' : '#93a4b3'}">${rate == null ? '—' : rate + '%'}</td>
      <td class="num">${d.face ? `<span class="fx-pill info">${d.face}</span>` : '<span class="fx-muted">0</span>'}</td>
    </tr>`;
  }).join('');
  return `<div class="fx-tablewrap"><table class="fx-table">
    <thead><tr><th>日期</th><th style="text-align:right">课次</th><th style="text-align:right">任课教师</th>
    <th style="text-align:right">插卡教师</th><th style="text-align:right">插卡占比</th><th style="text-align:right">人脸核验</th></tr></thead>
    <tbody>${rows}</tbody></table></div>`;
}

/* 学院宏观明细表 */
function fxCollegeTable(colleges) {
  if (!colleges.length) return '<div class="fx-empty"><b>暂无学院明细</b></div>';
  const body = colleges.map((c) => `<tr>
    <td class="name">${esc(c.name)}</td>
    <td class="num">${fxNum(c.classes)}</td>
    <td class="num">${fxNum(c.courses)}</td>
    <td class="num">${fxNum(c.teachers)}</td>
    <td class="num">${fxNum(c.rooms)}</td>
    <td class="num" style="color:#7b6cf6">${c.grad ? fxNum(c.grad) : '<span class="fx-muted">0</span>'}</td>
    <td class="num">${c.cardTeachers}</td>
    <td class="num" style="color:${(c.cardRate || 0) > 25 ? '#12a08f' : '#93a4b3'};font-weight:700">${fxPct(c.cardRate)}</td>
    <td class="num">${c.faceVerified ? `<span class="fx-pill ok">${c.faceMatch}</span> <span class="fx-muted">/</span> ${c.faceMismatch ? `<span class="fx-pill bad">${c.faceMismatch}</span>` : '0'}` : '<span class="fx-muted">—</span>'}</td>
  </tr>`).join('');
  return `<div class="fx-tablewrap"><table class="fx-table">
    <thead><tr><th>学院</th><th style="text-align:right">课次</th><th style="text-align:right">课程</th>
    <th style="text-align:right">教师</th><th style="text-align:right">教室</th><th style="text-align:right">研究生课次</th>
    <th style="text-align:right">插卡教师</th><th style="text-align:right">插卡占比</th>
    <th style="text-align:right">人脸 通过/不符</th></tr></thead><tbody>${body}</tbody></table></div>`;
}

/* 时间桶明细表 */
function fxBucketTable(buckets) {
  if (!buckets.length) return '<div class="fx-empty"><b>暂无时间明细</b></div>';
  const body = buckets.map((b) => `<tr>
    <td class="name">${esc(b.label)}</td>
    <td class="fx-muted">${esc((b.range || []).join(' ~ '))}</td>
    <td class="num">${fxNum(b.classes)}</td>
    <td class="num">${fxNum(b.courses)}</td>
    <td class="num">${fxNum(b.teachers)}</td>
    <td class="num">${fxNum(b.rooms)}</td>
    <td class="num" style="color:#7b6cf6">${b.grad ? fxNum(b.grad) : '<span class="fx-muted">0</span>'}</td>
    <td class="num">${b.cardTeachers}</td>
    <td class="num" style="color:${(b.cardRate || 0) > 25 ? '#12a08f' : '#93a4b3'};font-weight:700">${fxPct(b.cardRate)}</td>
    <td class="num fx-muted">${b.days}</td>
  </tr>`).join('');
  return `<div class="fx-tablewrap"><table class="fx-table">
    <thead><tr><th>时间</th><th>起止</th><th style="text-align:right">课次</th><th style="text-align:right">课程</th>
    <th style="text-align:right">教师</th><th style="text-align:right">教室</th><th style="text-align:right">研究生课次</th>
    <th style="text-align:right">插卡教师</th><th style="text-align:right">插卡占比</th><th style="text-align:right">覆盖天数</th></tr></thead>
    <tbody>${body}</tbody></table></div>`;
}

function fxSemesterRange(code) {
  const m = /^(\d{4})-(\d{4})-(\d)$/.exec(code || '');
  if (!m) return null;
  const y = Number(m[1]);
  if (m[3] === '1') return [`${y}-09-01`, `${y + 1}-01-20`];
  if (m[3] === '2') return [`${y + 1}-02-20`, `${y + 1}-07-20`];
  return null;
}

async function renderInsight(view) {
  await loadInsight(S.insightGrain);
  const d = S.insight;
  if (!d) {
    view.innerHTML = '<div class="fx"><div class="fx-card"><div class="fx-empty"><b>统计数据加载失败</b>请检查 reid-web 服务后重试</div></div></div>';
    return;
  }
  const sum = d.summary || {};
  const colleges = d.colleges || [];
  const buckets = d.buckets || [];
  const range = (sum.range && sum.range.length === 2) ? `${sum.range[0]} ~ ${sum.range[1]}` : '—';
  const semRange = fxSemesterRange(d.semesterCode);

  view.innerHTML = `<div class="fx">
    <section class="fx-hero">
      <div class="fx-eyebrow">teaching operations analytics</div>
      <div class="fx-title">教学运行统计分析</div>
      <div class="fx-sub">
        <span>学期 <i>${esc(d.semesterLabel || '未知')}</i></span>
        <span>数据覆盖 <i>${sum.days || 0} 天</i> ${esc(range)}</span>
        <span>更新于 <i>${esc((d.generatedAt || '').slice(11, 19))}</i></span>
      </div>
      <div class="fx-hero-nums">
        <div class="fx-hn"><b>${fxNum(sum.classes)}</b><span>课次总量</span></div>
        <div class="fx-hn"><b>${fxNum(sum.courses)}</b><span>课程门数</span></div>
        <div class="fx-hn"><b>${fxNum(sum.teachers)}</b><span>任课教师</span></div>
        <div class="fx-hn"><b>${fxNum(sum.rooms)}</b><span>使用教室</span></div>
        <div class="fx-hn"><b>${sum.colleges || 0}</b><span>覆盖学院</span></div>
        <div class="fx-hn"><b>${sum.monitorRooms || 0}<em>/${sum.monitorCams || 0}</em></b><span>监控教室/路数</span></div>
      </div>
    </section>

    <div class="fx-bar">
      <div class="fx-seg">
        ${(d.enabledGrains || []).map((g) => `<button data-grain="${esc(g.key)}" class="${g.key === d.grain ? 'on' : ''}">${esc(g.label)}</button>`).join('')}
      </div>
      <span class="fx-chip"><i></i>当前视图 <b>${esc(d.grainLabel)}</b></span>
      <span class="fx-chip">覆盖 <b>${sum.days || 0}</b> 天</span>
      ${sum.unlabeled ? `<span class="fx-chip">未标注学院 <b>${sum.unlabeled}</b> 个</span>` : ''}
      <span class="fx-spacer"></span>
      <span class="fx-link" id="fxSync">同步课表缓存</span>
      <span class="fx-link" id="fxReload">刷新</span>
    </div>

    <div class="fx-duo">
      <section class="fx-card">
        <div class="fx-card-h"><h3>学院 × 时间 课次分布</h3><span class="fx-note">悬停看具体课次</span></div>
        ${fxHeat(colleges, buckets, d.cross)}
      </section>
      <section class="fx-card">
        <div class="fx-card-h"><h3>${esc(d.grainLabel)}运行趋势</h3><span class="fx-note">柱＝课次　线＝插卡教师占比</span></div>
        ${fxTrend(buckets)}
      </section>
    </div>

    <div class="fx-duo">
      <section class="fx-card">
        <div class="fx-card-h"><h3>学院课次排行</h3><span class="fx-note">蓝 本科课次 / 紫 研究生课次</span></div>
        ${fxRank(colleges)}
      </section>
      <section class="fx-card">
        <div class="fx-card-h"><h3>逐日运行明细</h3><span class="fx-note">课表 / 刷卡 / 人脸三源对照</span></div>
        ${fxDaily(d.daily)}
      </section>
    </div>

    <section class="fx-card">
      <div class="fx-card-h"><h3>按学院汇总</h3><span class="fx-note">共 ${colleges.length} 个学院 · ${esc(d.grainLabel)}</span></div>
      ${fxCollegeTable(colleges)}
    </section>

    <section class="fx-card">
      <div class="fx-card-h"><h3>${esc(d.grainLabel)}汇总</h3><span class="fx-note">共 ${buckets.length} 个时间桶</span></div>
      ${fxBucketTable(buckets)}
    </section>

    <div class="fx-foot">
      <b>统计口径：</b>主粒度是课表<b>节次记录</b>（一行＝一节课），学院直接取课表自带的 <code>yxmc</code>，不靠手工映射；
      机房/体育场馆等未标注学院的课次归入「未标注学院」。
      <b>插卡占比</b>＝该学院当期为「该教师当天插过卡」的教师数 ÷ 任课教师数，用于反映读卡设备覆盖，不做教室+时段的精细匹配。
      <b>人脸核验</b>来自人脸 worker 的成功记录（通过 / 不符），只在接入监控的 36 间改造教室产生，因此天然只占课次总量的一小部分。
      <b>数据覆盖</b>只统计已缓存到本地（<code>data/cache/schedule-*.json</code>）的日期；点上方「同步课表缓存」可把本月或本学期补齐，同步在后台跑，不阻塞页面。
    </div>
  </div>`;

  view.querySelectorAll('[data-grain]').forEach((btn) => {
    btn.onclick = async () => {
      S.insightGrain = btn.getAttribute('data-grain');
      await renderInsight(view);
    };
  });
  const rl = view.querySelector('#fxReload');
  if (rl) rl.onclick = () => renderInsight(view);

  const sy = view.querySelector('#fxSync');
  if (sy) {
    sy.onclick = async () => {
      const today = new Date();
      const ym = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, '0')}`;
      const lastDay = new Date(today.getFullYear(), today.getMonth() + 1, 0).getDate();
      const pick = window.confirm
        ? window.confirm(`同步课表缓存：\n确定＝本月（${ym}-01 ~ ${ym}-${lastDay}）\n取消＝本学期（${semRange ? semRange.join(' ~ ') : '不可用'}）`)
        : true;
      const rng = pick ? [`${ym}-01`, `${ym}-${lastDay}`] : semRange;
      if (!rng) return;
      const r = await syncSchedule(rng[0], rng[1]);
      const msg = r && r.msg ? r.msg : '已提交';
      sy.textContent = msg;
      setTimeout(() => { sy.textContent = '同步课表缓存'; renderInsight(view); }, 2500);
    };
  }
}

// ---------------------------------------------------------------- 人脸核验记录（汇总）
async function renderVerified(view) {
  await loadFaceVerified();
  const data = S.verified || {};
  const all = data.rows || [];
  const summary = data.summary || {};
  const dates = data.dates || [];
  const F = S.verifiedFilter;

  const rooms = [...new Set(all.map((r) => r.room).filter(Boolean))].sort();
  const label = { match: '核验通过', mismatch: '人脸不符（代课）', identified: '识别到教师（无课表）' };
  const cls = { match: 'ok', mismatch: 'danger', identified: 'info' };

  // 学期 / 教学周 / 月份 的下拉选项，都从记录里现算
  const semesters = [...new Set(all.map((r) => r.semester).filter(Boolean))].sort();
  const colleges = [...new Set(all.map((r) => r.college).filter(Boolean))].sort();
  const years = [...new Set(all.map((r) => r.year).filter(Boolean))].sort().reverse();
  const months = [...new Set(all.map((r) => r.month).filter(Boolean))].sort().reverse();
  const weeks = [...new Set(all.map((r) => r.week).filter((w) => w != null))].sort((a, b) => a - b);

  const filtered = () => {
    const kw = (F.kw || '').trim().toLowerCase();
    return all.filter((r) => {
      if (F.state && r.state !== F.state) return false;
      if (F.room && r.room !== F.room) return false;
      if (F.semester && r.semester !== F.semester) return false;
      if (F.year && r.year !== F.year) return false;
      if (F.college && r.college !== F.college) return false;
      if (F.month && r.month !== F.month) return false;
      if (F.week && String(r.week) !== String(F.week)) return false;
      if (F.days && (r.ts || '').slice(0, 10) !== F.days) return false;
      if (kw) {
        const hay = [r.room, r.course, (r.scheduled || {}).xm, (r.match || {}).xm,
          (r.scheduled || {}).xgh, (r.match || {}).xgh].join(' ').toLowerCase();
        if (hay.indexOf(kw) < 0) return false;
      }
      return true;
    });
  };

  const csvHref = () => {
    const qs = [];
    if (F.state) qs.push('state=' + encodeURIComponent(F.state));
    if (F.room) qs.push('room=' + encodeURIComponent(F.room));
    if (F.days) qs.push('dates=' + encodeURIComponent(F.days));
    if (F.semester) qs.push('semester=' + encodeURIComponent(F.semester));
    if (F.week) qs.push('week=' + encodeURIComponent(F.week));
    if (F.month) qs.push('month=' + encodeURIComponent(F.month));
    if (F.college) qs.push('college=' + encodeURIComponent(F.college));
    if (F.year) qs.push('year=' + encodeURIComponent(F.year));
    return '/api/face/verified.csv' + (qs.length ? '?' + qs.join('&') : '');
  };

  view.innerHTML = `
    <div class="kpi-row" style="grid-template-columns:repeat(5,1fr)">
      ${kpi('核验通过', summary.match || 0, '人脸与课表教师一致', 'M9 16.2 4.8 12l-1.4 1.4L9 19 21 7l-1.4-1.4z')}
      ${kpi('人脸不符', summary.mismatch || 0, '认出人但与课表不符', 'M12 2 1 21h22zM12 8l7 11H5z')}
      ${kpi('识别到教师', summary.identified || 0, '无课表教室 1:N 识别', 'M12 5a3.2 3.2 0 1 1 0 6.4A3.2 3.2 0 0 1 12 5zM5 20c0-3.4 3.1-5.6 7-5.6s7 2.2 7 5.6z')}
      ${kpi('涉及教师', summary.teachers || 0, '去重后的人脸身份数', 'M16 11a4 4 0 1 0-4-4 4 4 0 0 0 4 4zm-8 1a3 3 0 1 0-3-3 3 3 0 0 0 3 3zm0 2c-2.7 0-6 1.3-6 4v3h7v-3c0-1.6.9-2.9 2.3-3.7A9 9 0 0 0 8 14zm8 0c-2.7 0-6 1.3-6 4v3h12v-3c0-2.7-3.3-4-6-4z')}
      ${kpi('记录条数', summary.total || 0, `覆盖 ${(summary.rooms || 0)} 间教室 · ${dates.length} 天`, 'M4 4h16v16H4zM8 9h8v2H8zm0 4h8v2H8z')}
    </div>

    <section class="panel" style="margin-top:8px">
      <div class="panel-head">
        <span class="title">人脸核验成功记录（全部汇总）</span>
        <span class="hint">${esc((data.now || '').slice(0, 19))} · 同一教室同一课次只留一条最高分</span>
      </div>
      <div class="panel-body" style="padding-bottom:6px">
        <div class="filter-bar" style="border-top:none">
          <label>结论 <select id="vfState">
            <option value="">全部</option>
            ${(data.states || []).map((x) => `<option value="${esc(x.key)}"${F.state === x.key ? ' selected' : ''}>${esc(x.label)}</option>`).join('')}
          </select></label>
          <label>学期 <select id="vfSem">
            <option value="">全部</option>
            ${semesters.map((c) => `<option value="${esc(c)}"${F.semester === c ? ' selected' : ''}>${esc(c.replace(/^(\d{4})-(\d{4})-(\d)$/, '$1-$2 第$3学期'))}</option>`).join('')}
          </select></label>
          <label>教学周 <select id="vfWeek">
            <option value="">全部</option>
            ${weeks.map((w) => `<option value="${w}"${String(F.week) === String(w) ? ' selected' : ''}>第 ${w} 周</option>`).join('')}
          </select></label>
          <label>年 <select id="vfYear">
            <option value="">全部</option>
            ${years.map((y) => `<option value="${esc(y)}"${F.year === y ? ' selected' : ''}>${esc(y)} 年</option>`).join('')}
          </select></label>
          <label>学院 <select id="vfCollege">
            <option value="">全部</option>
            ${colleges.map((c) => `<option value="${esc(c)}"${F.college === c ? ' selected' : ''}>${esc(c)}</option>`).join('')}
          </select></label>
          <label>月份 <select id="vfMonth">
            <option value="">全部</option>
            ${months.map((m) => `<option value="${esc(m)}"${F.month === m ? ' selected' : ''}>${esc(m)}</option>`).join('')}
          </select></label>
          <label>教室 <select id="vfRoom">
            <option value="">全部</option>
            ${rooms.map((r) => `<option value="${esc(r)}"${F.room === r ? ' selected' : ''}>${esc(r)}</option>`).join('')}
          </select></label>
          <label>日期 <select id="vfDay">
            <option value="">全部</option>
            ${dates.map((d) => `<option value="${esc(d)}"${F.days === d ? ' selected' : ''}>${esc(d)}</option>`).join('')}
          </select></label>
          <label>搜索 <input id="vfKw" placeholder="课程 / 教师 / 工号" style="width:150px" value="${esc(F.kw || '')}"></label>
          <button class="btn" id="vfRefresh">刷新</button>
          <a class="btn" id="vfCsv" href="${csvHref()}">导出 CSV</a>
        </div>
      </div>
      <div class="table-wrap" id="vfTable"></div>
      <div class="panel-body" style="padding-top:8px">
        <div class="notice" style="margin:0">
          <b>口径：</b>「核验通过」= 人脸识别到的讲台教师与课表教师是同一位；
          「人脸不符」= 认出了人但与课表不一致（多为代课/调课，需教务确认）；
          「识别到教师」= 该教室没有本学期课表（研究生/成教），只做 1:N 识别，不能当核验通过。
          只有识别出确定身份才会落记录，背对板书、相似度不足的不进这张表。
        </div>
      </div>
    </section>`;

  const snapLinkOf = (r) => r && r.snap
    ? `<a href="/api/face/snap/${encodeURIComponent(String(r.snap).split('/').pop())}" target="_blank">截图</a>`
    : '<span class="muted">—</span>';

  const paint = () => {
    const rows = filtered();
    const el = $('#vfTable');
    el.innerHTML = tableHTML({
      emptyText: all.length
        ? '当前筛选条件下没有记录'
        : '还没有任何人脸核验成功记录（只有识别出确定身份才会落库）',
      columns: [
        { key: 'ts', title: '核验时间', width: '14%', render: (r) => `${esc((r.ts || '').slice(0, 10))}<div class="muted">${esc((r.ts || '').slice(11, 19))}</div>` },
        { key: 'room', title: '教室', width: '13%', render: (r) => esc(r.room || '—') },
        { key: 'course', title: '课程 / 课节', width: '20%', render: (r) => r.course
          ? `${esc(r.course)}<div class="muted">第 ${esc(r.period || '—')} 节</div>`
          : '<span class="muted">—</span>' },
        { key: 'scheduled', title: '课表教师', width: '13%', render: (r) => (r.scheduled && r.scheduled.xm)
          ? `${faceAvatar(r.scheduled.xgh, r.scheduled.xm)}${esc(r.scheduled.xm)}`
          : '<span class="muted">无课表</span>' },
        { key: 'match', title: '讲台识别', width: '13%', render: (r) => (r.match && r.match.xm)
          ? `${faceAvatar(r.match.xgh, r.match.xm)}${esc(r.match.xm)}`
          : '<span class="muted">—</span>' },
        { key: 'score', title: '相似度', width: '9%', render: (r) => (r.score == null
          ? '<span class="muted">—</span>'
          : `<b>${Number(r.score).toFixed(3)}</b>`) },
        { key: 'state', title: '结论', width: '14%', render: (r) => `<span class="badge ${cls[r.state] || 'muted'}">${esc(label[r.state] || r.state)}</span>` },
        { key: 'snap', title: '证据', width: '7%', render: snapLinkOf },
      ],
      rows,
      rowClass: (r) => (r.state === 'mismatch' ? 'row-alert' : ''),
    });
    $('#vfCsv').setAttribute('href', csvHref());

    // 顶部指标跟着筛选走，避免"筛了学院还显示全校数字"
    const cnt = (k) => rows.filter((r) => r.state === k).length;
    const who = new Set(rows.map((r) => (r.scheduled || {}).xgh || (r.match || {}).xgh).filter(Boolean));
    const roomN = new Set(rows.map((r) => r.room)).size;
    const dayN = new Set(rows.map((r) => (r.ts || '').slice(0, 10))).size;
    const kpiEl = $('#vfKpi');
    if (kpiEl) kpiEl.innerHTML = `
      ${kpi('核验通过', cnt('match'), '人脸与课表教师一致', 'M9 16.2 4.8 12l-1.4 1.4L9 19 21 7l-1.4-1.4z')}
      ${kpi('人脸不符', cnt('mismatch'), '认出人但与课表不符', 'M12 2 1 21h22zM12 8l7 11H5z')}
      ${kpi('识别到教师', cnt('identified'), '无课表教室 1:N 识别', 'M12 5a3.2 3.2 0 1 1 0 6.4A3.2 3.2 0 0 1 12 5zM5 20c0-3.4 3.1-5.6 7-5.6s7 2.2 7 5.6z')}
      ${kpi('涉及教师', who.size, '去重后的人脸身份数', 'M16 11a4 4 0 1 0-4-4 4 4 0 0 0 4 4zm-8 1a3 3 0 1 0-3-3 3 3 0 0 0 3 3zm0 2c-2.7 0-6 1.3-6 4v3h7v-3c0-1.6.9-2.9 2.3-3.7A9 9 0 0 0 8 14zm8 0c-2.7 0-6 1.3-6 4v3h12v-3c0-2.7-3.3-4-6-4z')}
      ${kpi('记录条数', rows.length, `覆盖 ${roomN} 间教室 · ${dayN} 天`, 'M4 4h16v16H4zM8 9h8v2H8zm0 4h8v2H8z')}`;

    const hint = el.parentElement && el.parentElement.querySelector('.panel-head .hint');
    if (hint) hint.textContent = `共 ${rows.length} 条（全部 ${all.length} 条）· ${(data.now || '').slice(0, 19)}`;
  };

  const bind = () => {
    $('#vfState').onchange = (e) => { F.state = e.target.value; paint(); };
    $('#vfSem').onchange = (e) => { F.semester = e.target.value; paint(); };
    $('#vfWeek').onchange = (e) => { F.week = e.target.value; paint(); };
    $('#vfMonth').onchange = (e) => { F.month = e.target.value; paint(); };
    $('#vfYear').onchange = (e) => { F.year = e.target.value; paint(); };
    $('#vfCollege').onchange = (e) => { F.college = e.target.value; paint(); };
    $('#vfRoom').onchange = (e) => { F.room = e.target.value; paint(); };
    $('#vfDay').onchange = (e) => { F.days = e.target.value; paint(); };
    $('#vfKw').oninput = (e) => { F.kw = e.target.value; paint(); };
    $('#vfRefresh').onclick = () => renderVerified(view);
  };

  bind();
  paint();
}

// ---------------------------------------------------------------- 判定规则
function renderRules(view) {
  const rules = [
    ['正常上课', '本教室刷卡工号是课表教师，且人脸识别也是同一位教师——刷卡、人脸、课表三者一致。',
      'C = T ∧ F = T'],
    ['正常上课（仅刷卡）', '刷卡工号是课表教师，但整节课没有抓到可信人脸；按刷卡判定为正常，并标注人脸未确认。',
      'C = T ∧ F = ∅'],
    ['正常上课（未刷卡）', '本节没有检测到插卡，但人脸识别确认讲台上是课表教师。',
      'C = ∅ ∧ F = T'],
    ['借卡上课', '人脸确认讲台上是课表教师，但插卡工号不是课表教师——课表教师本人用了别人的卡。',
      'F = T ∧ C ≠ T'],
    ['代课', '人脸识别出的讲台教师不是课表教师（无论刷的是谁的卡）。',
      'F ≠ T ∧ F 有身份'],
    ['待核实', '无刷卡且没有可信人脸；或刷卡人不是课表教师、人脸也未确认。不判缺课。',
      'C = ∅ ∧ F = ∅，或 C ≠ T ∧ F = ∅'],
  ];
  view.innerHTML = `
    <section class="panel">
      <div class="panel-head"><span class="title">判定规则</span><span class="hint">课表教师 T + 刷卡工号 C + 人脸识别 F 联合判定</span></div>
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
          <b>数据来源：</b>课表来自「电子班牌_课表信息表」接口；刷卡来自「学生行为分析系统_多媒体教室刷卡信息」接口；
          人脸照片来自学校一卡通照片视图 <code>v_ykt_new_photo</code>（67 位课表教师全部有照片）。
          读卡设备只带设备编号，教室名由 <code>tools/build_device_map.py</code> 投票推断，因此「教室」仍是推断值。
        </div>
        <div class="notice" style="margin-top:6px">
          <b>人脸识别：</b>33 间教室后摄像头 1080p 主码流，YuNet 检测、SFace 对齐、ArcFace 提取特征；
          阈值 0.40（远机位 0.44，底库异人最高 0.347）。每节课在整节课内每 30 秒等待一次正脸，抓到确定身份即固定，不再重复采样。
          远机位教室脸部像素较小，识别结果仅作参考。
        </div>
        <div class="notice" style="margin-top:6px">
          <b>说明：</b>本系统不依赖多媒体中控日志，因此不再输出「未使用多媒体」细分；无刷卡且无人脸的课显示「待核实」，不判缺课。
          刷卡覆盖率约一半，未刷卡不代表未上课；人脸底库只有 67 位教师，底库外的人会显示「人脸未识别」。
        </div>
      </div>
    </section>`;
}

// ---------------------------------------------------------------- 课堂出勤（#/attendance）
/* 四层下钻：全校 → 学院 → 课程 → 单节课
   数据：GET /api/attendance、GET /api/attendance/stats、POST /api/attendance/correct
   视觉：独立 attendance.css（.at-* 前缀），不复用既有 panel / kpi / table / badge 类名
   口径：实到人数由画面识别得出；上座率＝座位占用率，不作为缺勤依据 */
const AT_GRAINS = [['week', '按周'], ['month', '按月'], ['semester', '按学期']];
const AT_GRAIN_KEYS = AT_GRAINS.map((g) => g[0]);
const AT_LOW_CONF = 0.6;                       // 低于此置信度标黄
const AT_STATUS = {
  ok: ['识别成功', 'ok'],
  stale: ['画面过期', 'warn'],
  no_frame: ['无视频帧', 'muted'],
  no_camera: ['无摄像头', 'danger'],
  model_error: ['模型异常', 'danger'],
};
const AT = { grain: 'week', seq: 0, toastTimer: 0 };
const AT_CACHE = new Map();

// ---- 格式化：null / NaN 一律「——」
const atNum = (v) => (v == null || v === '' || !Number.isFinite(Number(v)) ? '——' : Math.round(Number(v)).toLocaleString('zh-CN'));
const atDec = (v, d = 1) => (v == null || v === '' || !Number.isFinite(Number(v)) ? '——' : Number(v).toFixed(d));
const atPct = (v) => (v == null || !Number.isFinite(Number(v)) ? '——' : Number(v).toFixed(1) + '%');
const atNumOr = (v, def = 0) => (Number.isFinite(Number(v)) ? Number(v) : def);
const atShort = (s, n = 8) => {
  const t = String(s == null ? '' : s);
  return t.length > n ? t.slice(0, n) + '…' : t;
};
// 时间桶轴标签：「2026年第38周」→「38周」，「2026年09月」→「09月」
function atTick(label) {
  const t = String(label || '');
  const m = /(\d{4})\D*?(?:第)?(\d{1,2})(周|月)/.exec(t);
  if (m) return `${m[2]}${m[3]}`;
  return atShort(t.split(' ')[0], 8);
}
// 起止时间：08:00-08:50
function atSpan(r) {
  const a = hhmm(r && r.start);
  const b = hhmm(r && r.end);
  if (!a) return '——';
  return b ? `${a}-${b}` : a;
}

/* rate 可能是 0~1 的比值，也可能已被后端放大成百分数：
   同一份响应里看最大值定口径，避开「1.0 到底是 100% 还是 1%」的歧义 */
function atRateScale(list) {
  const vals = (list || []).map((r) => Number(r && r.rate)).filter((v) => Number.isFinite(v));
  if (!vals.length) return 100;
  return Math.max(...vals) > 1.000001 ? 1 : 100;
}
function atRateNum(rate, scale) {
  const n = Number(rate);
  if (rate == null || !Number.isFinite(n)) return null;
  return n * (scale === 1 ? 1 : 100);
}
function atRatePct(rate, scale) {
  const n = atRateNum(rate, scale);
  return n == null ? '——' : n.toFixed(1) + '%';
}
function atCovVal(v) {
  if (v == null || v === '') return null;
  const n = Number(v);
  if (!Number.isFinite(n)) return null;
  return n > 1.000001 ? n : n * 100;
}
function atIsLowConf(r) {
  const c = Number(r && r.confidence);
  return Number.isFinite(c) && c < AT_LOW_CONF;
}
function atGrainLabel(k) {
  const f = AT_GRAINS.find((g) => g[0] === k);
  return f ? f[1] : '按周';
}
function atStatusPill(st) {
  const m = AT_STATUS[st] || [st || '未知', 'muted'];
  return `<span class="at-pill ${m[1]}" title="status = ${esc(st || '')}">${esc(m[0])}</span>`;
}
function atConfCell(c) {
  if (c == null || !Number.isFinite(Number(c))) return '<span class="at-muted">——</span>';
  const v = Number(c);
  const low = v < AT_LOW_CONF;
  return `<span class="at-conf ${low ? 'low' : ''}" title="置信度 ${v.toFixed(3)}"><i style="width:${Math.max(4, Math.min(100, v * 100)).toFixed(0)}%"></i></span>`
    + `<b style="font:700 10.5px/1 ui-monospace,Menlo,monospace;color:${low ? '#8a6100' : '#55708a'}">${v.toFixed(2)}</b>`
    + (low ? '<span class="at-lowtag">低置信</span>' : '');
}
function atWho() {
  const el = $('.user');
  const t = el ? String(el.textContent || '').replace(/[^\u4e00-\u9fa5A-Za-z0-9_.@-]/g, '').trim() : '';
  return t || 'Admin';
}

// ---- hash 路由（直链：#/attendance?level=college&college=…&grain=week）
function atHash(state) {
  const q = new URLSearchParams();
  const put = (k, v) => { if (v != null && v !== '') q.set(k, String(v)); };
  put('level', state.level);
  put('college', state.college);
  put('course', state.course);
  put('grain', state.grain);
  put('date', state.date);
  put('room', state.room);
  put('period', state.period);
  put('status', state.status);
  const qs = q.toString();
  return '#/attendance' + (qs ? '?' + qs : '');
}
function atGo(state) {
  const next = atHash(state);
  if (location.hash === next) { const v = $('#view'); if (v) renderAttendance(v); return; }
  location.hash = next;
}
function atQuery() {
  const q = hashQuery();
  const pick = (k) => String(q.get(k) || '').trim();
  const grain = AT_GRAIN_KEYS.includes(pick('grain')) ? pick('grain') : AT.grain;
  const college = pick('college');
  const course = pick('course');
  const date = pick('date');
  const room = pick('room');
  const period = pick('period');
  const status = pick('status');
  let level = pick('level');
  if (period && date && room) level = 'session';
  else if (level !== 'school' && level !== 'college' && level !== 'course' && level !== 'day') level = '';
  if (!level) level = course ? 'course' : college ? 'college' : date ? 'day' : 'school';
  return { level, grain, college, course, date, room, period, status };
}

// ---- 取数（轻量缓存；人工修正后整体失效）
async function atAttendanceDay(date, room, status, force) {
  const q = new URLSearchParams();
  q.set('date', date);
  if (room) q.set('room', room);
  if (status) q.set('status', status);
  const url = '/api/attendance?' + q.toString();
  if (!force && AT_CACHE.has(url)) return AT_CACHE.get(url);
  const d = await fetchJSON(url);
  AT_CACHE.set(url, d);
  return d;
}
async function atAttendanceStats(p) {
  const q = new URLSearchParams();
  q.set('grain', p.grain || 'week');
  q.set('level', p.level || 'school');
  if (p.college) q.set('college', p.college);
  if (p.course) q.set('course', p.course);
  const url = '/api/attendance/stats?' + q.toString();
  if (AT_CACHE.has(url)) return AT_CACHE.get(url);
  const d = await fetchJSON(url);
  AT_CACHE.set(url, d);
  return d;
}
async function refreshAuthPill() {
  const el = $('#authUserBtn');
  try {
    const r = await fetch('/api/auth/status', { cache: 'no-store' });
    const d = await r.json();
    S.auth = d;
    if (el) {
      el.innerHTML = d.authenticated
        ? `${esc(d.user || 'Admin')} <span class="caret"></span>`
        : '登录管理 <span class="caret"></span>';
      el.title = d.authenticated ? `已认证：${d.user}（点击退出或切换）` : '点击登录管理员账号';
    }
    return d;
  } catch {
    return { authenticated: false };
  }
}

let pendingLogin = null;
window.ensureAdminAuth = function ensureAdminAuth() {
  if (pendingLogin) return pendingLogin;
  pendingLogin = new Promise((resolve) => {
    const ov = document.createElement('div');
    ov.id = 'authModalOverlay';
    ov.style.cssText = 'position:fixed;inset:0;background:rgba(12,35,51,.52);z-index:9999;display:flex;align-items:center;justify-content:center';
    ov.innerHTML = `
      <div style="width:340px;background:#fff;border-radius:10px;padding:18px 20px;box-shadow:0 16px 40px rgba(0,0,0,.22);color:#0c2333">
        <div style="font-size:15px;font-weight:700;margin-bottom:6px">管理员认证</div>
        <div style="font-size:12px;color:#5b6b7a;margin-bottom:12px">请登录以查看受保护的数据或执行管理操作</div>
        <label style="display:block;font-size:12px;margin-bottom:8px">账号
          <input id="authU" type="text" value="admin" style="width:100%;margin-top:4px;padding:7px 9px;border:1px solid #d5e0ea;border-radius:6px;box-sizing:border-box">
        </label>
        <label style="display:block;font-size:12px;margin-bottom:10px">口令 / Token
          <input id="authP" type="password" placeholder="输入 ADMIN_PWD 或 ADMIN_TOKEN" style="width:100%;margin-top:4px;padding:7px 9px;border:1px solid #d5e0ea;border-radius:6px;box-sizing:border-box">
        </label>
        <div id="authErr" style="font-size:12px;color:#b9382e;min-height:16px;margin-bottom:8px"></div>
        <div style="display:flex;justify-content:flex-end;gap:8px">
          <button class="btn" type="button" id="authCancel">取消</button>
          <button class="btn primary" type="button" id="authSubmit">登录</button>
        </div>
      </div>`;
    document.body.appendChild(ov);
    const done = (ok) => { ov.remove(); resolve(ok); };
    $('#authCancel', ov).onclick = () => done(false);
    ov.onclick = (e) => { if (e.target === ov) done(false); };
    const submit = async () => {
      const u = ($('#authU', ov).value || '').trim();
      const p = ($('#authP', ov).value || '').trim();
      const err = $('#authErr', ov);
      if (!p) { err.textContent = '请输入口令或 Token'; return; }
      try {
        const res = await fetch('/api/auth/login', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ username: u, password: p }),
        });
        const j = await res.json();
        if (!res.ok || !j.ok) {
          err.textContent = j.error || '登录失败';
          return;
        }
        await refreshAuthPill();
        done(true);
      } catch (e) {
        err.textContent = String(e.message || e);
      }
    };
    $('#authSubmit', ov).onclick = submit;
    $('#authP', ov).onkeydown = (e) => { if (e.key === 'Enter') submit(); };
    $('#authP', ov).focus();
  }).finally(() => { pendingLogin = null; });
  return pendingLogin;
};

async function atAttendanceCorrect(body) {
  const res = await fetchWithLogin('/api/attendance/correct', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const d = await res.json();
  if (!res.ok) throw new Error(d.error || `${res.status} /api/attendance/correct`);
  AT_CACHE.clear();
  return d;
}

// ---- 汇总行归一化
function atStatRow(r, key) {
  if (!r) return null;
  const name = (key && (r[key] || r.name)) || r.college || r.course || '';
  if (!name) return null;
  return {
    name: String(name),
    sessions: atNumOr(r.sessions, 0),
    presentSum: atNumOr(r.presentSum, 0),
    expectedSum: atNumOr(r.expectedSum, 0),
    rate: r.rate == null ? null : Number(r.rate),
    coverage: atCovVal(r.coverage),
    raw: r,
  };
}
function atStatRows(d, key) {
  const rows = Array.isArray(d && d.rows) ? d.rows : [];
  return rows.map((r) => atStatRow(r, key)).filter(Boolean);
}
function atTotals(d) {
  const rows = (d && d.rows) || [];
  const buckets = (d && d.buckets) || [];
  const base = buckets.length ? buckets : rows;
  const sum = (k) => base.reduce((a, x) => a + atNumOr(x && x[k], 0), 0);
  const sessions = Number.isFinite(Number(d && d.sessions)) ? Number(d.sessions) : sum('sessions');
  return {
    sessions,
    presentSum: sum('presentSum'),
    expectedSum: sum('expectedSum'),
    coverage: atCovVal(d && d.coverage),
    bucketCount: buckets.length,
  };
}
function atBucketsAsc(list) {
  return (Array.isArray(list) ? list.slice() : []).sort((a, b) => {
    const ka = String((a && (a.start || a.key || a.label)) || '');
    const kb = String((b && (b.start || b.key || b.label)) || '');
    return ka < kb ? -1 : ka > kb ? 1 : 0;
  });
}

// ---- 页面骨架
function atFoot() {
  return `<div class="at-foot">
    <div class="at-foot-line"><b>口径声明：</b>实到人数由画面识别得出；上座率为座位占用率，<b>不作为缺勤依据</b>。</div>
    <div>每节课一条出勤事件，证据图来自前摄像头抓帧；<code>confidence</code> 低于 ${AT_LOW_CONF.toFixed(2)} 的课次标黄，只作参考、不直接判缺勤。
    <code>rate</code> 在缺少应到人数时显示「——」（没有分母就不给百分比）。</div>
  </div>`;
}
function atEmptyBlock(title, sub) {
  return `<div class="at-empty"><b>${esc(title)}</b><span>${esc(sub || '')}</span></div>`;
}
function atEmptyCard(title, sub) {
  return `<div class="at-card">${atEmptyBlock(title, sub)}</div>`;
}
function atLoadingBlock(msg) {
  return `<div class="at-card at-loading">
    <div class="at-sk-line w40"></div>
    <div class="at-sk-line w70"></div>
    <div class="at-sk-line w55"></div>
    <div class="at-loading-txt"><span class="at-spinner"></span>${esc(msg || '加载中…')}</div>
  </div>`;
}
function atCrumbs(ctx) {
  const items = [{ label: '全校', state: { level: 'school', grain: ctx.grain } }];
  if (ctx.college) items.push({ label: ctx.college, state: { level: 'college', college: ctx.college, grain: ctx.grain } });
  if (ctx.course) items.push({ label: ctx.course, state: { level: 'course', college: ctx.college, course: ctx.course, grain: ctx.grain } });
  if (ctx.date && (ctx.level === 'day' || ctx.level === 'session')) {
    items.push({ label: `${ctx.date} 明细`, state: { level: 'day', date: ctx.date, college: ctx.college, course: ctx.course, grain: ctx.grain } });
  }
  if (ctx.level === 'session') items.push({ label: `第${ctx.period}节`, state: null });
  return `<div class="at-crumbs">${items.map((it, i) => {
    const sep = i ? '<span class="sep">›</span>' : '';
    const cur = i === items.length - 1;
    if (cur || !it.state) return sep + `<span class="cur">${esc(it.label)}</span>`;
    return sep + `<a href="${atHash(it.state)}">${esc(it.label)}</a>`;
  }).join('')}</div>`;
}
function atHero(ctx, opts) {
  const o = opts || {};
  return `<section class="at-hero">
    <div class="at-eyebrow">${esc(o.eyebrow || 'classroom attendance')}</div>
    <div class="at-hero-title">${esc(o.title || '课堂出勤')}</div>
    <div class="at-hero-sub">${o.sub || ''}</div>
    ${o.nums ? `<div class="at-hero-nums">${o.nums}</div>` : ''}
  </section>`;
}
function atGrainSeg(ctx) {
  return `<div class="at-seg">${AT_GRAINS.map((g) => `<button type="button" data-at-grain="${g[0]}" class="${g[0] === ctx.grain ? 'on' : ''}">${g[1]}</button>`).join('')}</div>`;
}
function atPage(ctx, body, opts) {
  const o = opts || {};
  const showGrain = ctx.level === 'school' || ctx.level === 'college' || ctx.level === 'course';
  return `<div class="at">
    ${atCrumbs(ctx)}
    ${atHero(ctx, o)}
    <div class="at-bar">
      ${showGrain ? atGrainSeg(ctx) : ''}
      ${showGrain ? '' : `<span class="at-chip"><i></i>${esc(atGrainLabel(ctx.grain))}</span>`}
      ${o.chips || ''}
      <span class="at-spacer"></span>
      ${ctx.level !== 'school' ? `<a class="at-link" href="${atHash({ level: 'school', grain: ctx.grain })}">全校总览</a>` : ''}
      <span class="at-link" id="atReload">刷新</span>
    </div>
    ${body}
    ${atFoot()}
  </div>`;
}
function atBindCommon(view, ctx) {
  view.querySelectorAll('[data-at-grain]').forEach((b) => {
    b.onclick = () => atGo({ ...ctx, level: ctx.level === 'day' || ctx.level === 'session' ? 'school' : ctx.level, grain: b.dataset.atGrain });
  });
  const rl = view.querySelector('#atReload');
  if (rl) rl.onclick = () => { AT_CACHE.clear(); renderAttendance(view); };
  view.querySelectorAll('tr[data-at-href]').forEach((tr) => {
    tr.onclick = (e) => {
      if (e.target && e.target.closest && e.target.closest('a')) return;
      location.hash = tr.getAttribute('data-at-href');
    };
  });
}
function atKpiCard(k) {
  return `<div class="at-kpi ${k.tone || ''}">
    <div class="cap">${esc(k.cap)}</div>
    <div class="num">${k.num}</div>
    <div class="sub">${esc(k.sub || '')}</div>
  </div>`;
}
function atRankBlock(item, i, opts) {
  const rv = atRateNum(item.rate, opts.scale);
  const tone = rv == null ? 'none' : rv >= 75 ? 'good' : rv >= 50 ? 'mid' : 'low';
  const w = rv == null ? 100 : Math.max(2, Math.min(100, rv));
  const avg = item.sessions ? atDec(item.presentSum / item.sessions, 1) : '——';
  const inner = `<span class="n">${i + 1}</span>`
    + `<span class="nm" title="${esc(item.name)}">${esc(item.name)}</span>`
    + `<span class="v">${atNum(item.sessions)}<em>课次</em></span>`
    + `<span class="v">${avg}<em>均实到</em></span>`
    + `<span class="p${rv == null ? ' null' : ''}">${rv == null ? '——' : rv.toFixed(1) + '%'}</span>`;
  return `<div class="at-rank">
    ${opts.href ? `<a class="at-rank-top" href="${opts.href}">${inner}</a>` : `<div class="at-rank-top">${inner}</div>`}
    <div class="at-track ${tone}"><i style="width:${w}%"></i></div>
  </div>`;
}
/* 手写 SVG 折线图：实线＝平均实到（左轴），虚线＝出勤率（右轴；无分母时不出）
   每个数据点带 <title>，悬停即看数值，不引任何图表库 */
function atTrendSVG(buckets, opts) {
  const o = opts || {};
  const data = atBucketsAsc(buckets).map((b) => ({
    label: String((b && (b.label || b.key)) || ''),
    range: Array.isArray(b && b.range) ? b.range.join(' ~ ') : '',
    sessions: atNumOr(b && b.sessions, 0),
    presentSum: atNumOr(b && b.presentSum, 0),
    expectedSum: atNumOr(b && b.expectedSum, 0),
    rate: b && b.rate != null ? Number(b.rate) : null,
  }));
  if (!data.length) return atEmptyBlock('暂无趋势数据', '该粒度下还没有出勤记录');
  const pts = data.map((d) => ({ ...d, avg: d.sessions > 0 ? d.presentSum / d.sessions : null }));
  const scale = atRateScale(pts);
  const hasRate = pts.some((p) => Number.isFinite(Number(p.rate)));
  const W = 720, H = 206, L = 46, R = hasRate ? 42 : 14, T = 16, B = 38;
  const iw = W - L - R, ih = H - T - B;
  const maxAvg = Math.max(1, ...pts.map((p) => p.avg || 0));
  const topV = Math.max(1, Math.ceil(maxAvg * 1.16));
  const step = iw / Math.max(1, pts.length);
  const gid = 'atg' + (++AT.seq);
  let grid = '';
  [0, 0.25, 0.5, 0.75, 1].forEach((f) => {
    const y = (T + ih * (1 - f)).toFixed(1);
    grid += `<line x1="${L}" y1="${y}" x2="${W - R}" y2="${y}" stroke="#eef3f8"/>`
      + `<text x="${L - 8}" y="${(Number(y) + 3.5).toFixed(1)}" text-anchor="end" font-size="9.5" fill="#a3b4c2">${Math.round(topV * f)}</text>`;
    if (hasRate) grid += `<text x="${W - R + 8}" y="${(Number(y) + 3.5).toFixed(1)}" font-size="9.5" fill="#c0cdd9">${Math.round(100 * f)}%</text>`;
  });
  const line = [], dots = [], rline = [], rdots = [], cols = [], xlab = [];
  pts.forEach((p, i) => {
    const cx = L + step * (i + 0.5);
    const tip = `${p.label}${p.range ? '（' + p.range + '）' : ''}\n课次 ${p.sessions}　实到 ${p.presentSum}`
      + (p.expectedSum ? `　应到 ${p.expectedSum}` : '')
      + `\n平均实到 ${p.avg == null ? '——' : p.avg.toFixed(1)} 人`
      + (hasRate ? `\n出勤率 ${atRatePct(p.rate, scale)}` : '');
    cols.push(`<rect x="${(cx - step / 2).toFixed(1)}" y="${T}" width="${step.toFixed(1)}" height="${ih}" fill="transparent"><title>${esc(tip)}</title></rect>`);
    if (p.avg != null) {
      const y = T + ih * (1 - p.avg / topV);
      line.push(`${cx.toFixed(1)},${y.toFixed(1)}`);
      dots.push(`<circle cx="${cx.toFixed(1)}" cy="${y.toFixed(1)}" r="3.2" fill="#fff" stroke="#1a6fb5" stroke-width="2"><title>${esc(tip)}</title></circle>`);
    }
    const rv = atRateNum(p.rate, scale);
    if (rv != null && hasRate) {
      const y = T + ih * (1 - Math.max(0, Math.min(1, rv / 100)));
      rline.push(`${cx.toFixed(1)},${y.toFixed(1)}`);
      rdots.push(`<circle cx="${cx.toFixed(1)}" cy="${y.toFixed(1)}" r="2.6" fill="#fff" stroke="#12a08f" stroke-width="1.8"><title>${esc(tip)}</title></circle>`);
    }
    xlab.push(`<text x="${cx.toFixed(1)}" y="${H - 15}" text-anchor="middle" font-size="9.5" fill="#8499aa"><title>${esc(p.label)}</title>${esc(atTick(p.label))}</text>`);
  });
  let areaPoly = '';
  if (line.length >= 2) {
    const x0 = line[0].split(',')[0];
    const x1 = line[line.length - 1].split(',')[0];
    areaPoly = `<polygon points="${x0},${(T + ih).toFixed(1)} ${line.join(' ')} ${x1},${(T + ih).toFixed(1)}" fill="url(#${gid})"/>`;
  }
  return `<div class="at-chart"><svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet" role="img" aria-label="出勤趋势折线图">
    <defs><linearGradient id="${gid}" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="#8cc6e8" stop-opacity=".55"/><stop offset="100%" stop-color="#8cc6e8" stop-opacity="0"/>
    </linearGradient></defs>
    ${grid}${cols.join('')}${areaPoly}
    ${line.length >= 2 ? `<polyline fill="none" stroke="#1a6fb5" stroke-width="2" stroke-linejoin="round" stroke-linecap="round" points="${line.join(' ')}"/>` : ''}
    ${rline.length >= 2 ? `<polyline fill="none" stroke="#12a08f" stroke-width="1.8" stroke-dasharray="5 4" points="${rline.join(' ')}"/>` : ''}
    ${dots.join('')}${rdots.join('')}${xlab.join('')}
    <text x="${L}" y="${T - 4}" font-size="9" fill="#a3b4c2">${esc(o.unit || '平均实到（人/节）')}</text>
    ${hasRate ? `<text x="${W - R}" y="${T - 4}" text-anchor="end" font-size="9" fill="#12a08f">出勤率</text>` : ''}
  </svg></div>
  <div class="at-legend">
    <span><i style="background:#1a6fb5"></i>平均实到人数（左轴）</span>
    ${hasRate ? '<span><i style="background:#12a08f"></i>出勤率（右轴）</span>' : ''}
    <span>悬停看每个时间桶明细</span>
  </div>`;
}
function atStatusBars(counts, total) {
  if (!total) return atEmptyBlock('当日暂无记录', '需先运行 count-worker 生成出勤事件');
  const order = ['ok', 'stale', 'no_frame', 'no_camera', 'model_error'];
  const color = { ok: '#1f9d5f', stale: '#d99a2b', no_frame: '#9aa8b5', no_camera: '#d0473f', model_error: '#b0483f' };
  const W = 360, H = 13;
  let x = 0, segs = '';
  order.forEach((k) => {
    const v = counts[k] || 0;
    if (!v) return;
    const w = (v / total) * W;
    segs += `<rect x="${x.toFixed(1)}" y="0" width="${Math.max(0.8, w).toFixed(1)}" height="${H}" fill="${color[k]}"><title>${esc((AT_STATUS[k] || [k])[0])}：${v} 节</title></rect>`;
    x += w;
  });
  const legend = order.filter((k) => counts[k]).map((k) =>
    `<span><i style="background:${color[k]};width:8px;height:8px;border-radius:50%;display:inline-block;margin-right:4px"></i>${esc((AT_STATUS[k] || [k])[0])} <b style="color:#16324a">${counts[k]}</b></span>`).join('');
  return `<div class="at-chart"><svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" style="height:13px;width:100%" role="img" aria-label="当日状态分布">${segs}</svg></div>`
    + `<div class="at-legend">${legend || '<span>无</span>'}<span>共 <b style="color:#16324a">${total}</b> 节</span></div>`;
}
function atZoom(src, caption) {
  let ov = document.getElementById('atZoom');
  if (!ov) {
    ov = document.createElement('div');
    ov.id = 'atZoom';
    ov.className = 'at-zoom';
    ov.onclick = () => ov.classList.remove('on');
    document.body.appendChild(ov);
  }
  ov.innerHTML = `<figure><img src="${esc(src)}" alt="出勤计数证据图"><figcaption>${esc(caption || '')}</figcaption></figure>`;
  ov.classList.add('on');
  window.addEventListener('hashchange', () => ov.classList.remove('on'), { once: true });
}
function atToast(msg) {
  let t = document.getElementById('atToast');
  if (!t) {
    t = document.createElement('div');
    t.id = 'atToast';
    t.className = 'at-toast';
    document.body.appendChild(t);
  }
  t.textContent = msg;
  t.classList.add('on');
  clearTimeout(AT.toastTimer);
  AT.toastTimer = setTimeout(() => t.classList.remove('on'), 2600);
}

/* ============ 第 1 层：全校总览 ============ */
function atCollegeRows(primary, fallback) {
  const out = [];
  const push = (src) => {
    ((src && src.rows) || []).forEach((r) => {
      const name = r && (r.college || r.name);
      if (!name || out.some((x) => x.name === name)) return;
      if (!('sessions' in r) && !('presentSum' in r) && r.rate == null) return;
      out.push({
        name: String(name),
        sessions: atNumOr(r.sessions, 0),
        presentSum: atNumOr(r.presentSum, 0),
        expectedSum: atNumOr(r.expectedSum, 0),
        rate: r.rate == null ? null : Number(r.rate),
        coverage: atCovVal(r.coverage),
      });
    });
  };
  push(primary);
  if (!out.length) push(fallback);
  return out;
}
/* 默认展示「最近有数据的一天」：今天/所选日期没记录时，沿时间桶范围往回找，
   最多试 12 天，避免整页只剩空态。返回 {date, data} */
async function atRecentDay(ctx, buckets, match) {
  const cand = [];
  const push = (iso) => { if (iso && /^\d{4}-\d{2}-\d{2}$/.test(iso) && !cand.includes(iso)) cand.push(iso); };
  if (ctx.date) push(ctx.date);
  (buckets || []).slice().reverse().slice(0, 3).forEach((b) => {
    const r = Array.isArray(b.range) ? b.range : null;
    if (!r || !r[1]) return;
    const d = new Date(r[1] + 'T00:00:00');
    const stop = new Date((r[0] || r[1]) + 'T00:00:00');
    for (let i = 0; i < 8 && d >= stop; i++) {
      push(`${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`);
      d.setDate(d.getDate() - 1);
    }
  });
  const today = new Date(todayISO() + 'T00:00:00');
  for (let i = 0; i < 8; i++) {
    push(`${today.getFullYear()}-${pad(today.getMonth() + 1)}-${pad(today.getDate())}`);
    today.setDate(today.getDate() - 1);
  }
  for (const iso of cand.slice(0, 12)) {
    const d = await atAttendanceDay(iso).catch(() => null);
    const rows = (d && d.rows) || [];
    const hit = match
      ? rows.some((r) => String(r.courseName || r.course || '') === String(match))
      : rows.length > 0;
    if (hit) return { date: iso, data: d };
  }
  return { date: ctx.date || todayISO(), data: null };
}
async function renderAttendanceOverview(view, ctx) {
  const dSchool = await atAttendanceStats({ grain: ctx.grain, level: 'school' });
  let dCollege = null;
  try { dCollege = await atAttendanceStats({ grain: ctx.grain, level: 'college' }); } catch { dCollege = null; }
  const buckets = atBucketsAsc(dSchool.buckets || []);
  const totals = atTotals(dSchool);
  // 契约规定 level=school 才是"每个学院一行"，因此优先用 dSchool；dCollege 只作兜底
  const colleges = atCollegeRows(dSchool, dCollege).sort((a, b) => {
    const ra = a.rate == null ? -1 : Number(a.rate);
    const rb = b.rate == null ? -1 : Number(b.rate);
    if (ra !== rb) return rb - ra;
    return b.presentSum - a.presentSum;
  });
  const recent = await atRecentDay(ctx, buckets);
  const dayDate = recent.date;
  const dayRows = (recent.data && recent.data.rows) || [];
  const isToday = dayDate === todayISO();
  const statusCount = {};
  dayRows.forEach((r) => { statusCount[r.status] = (statusCount[r.status] || 0) + 1; });
  const lowCount = dayRows.filter(atIsLowConf).length;
  const cScale = atRateScale(colleges);

  if (!colleges.length && !buckets.length && !dayRows.length) {
    view.innerHTML = atPage(ctx, atEmptyCard('该时段暂无出勤记录（需先运行 count-worker）',
      '出勤事件由 tools/attendance_worker.py 按课表抓帧生成；生成后本页自动出数。'), {
      title: '课堂出勤总览',
      eyebrow: 'classroom attendance · school',
      sub: '<span>数据源 <i>画面识别出勤事件</i></span><span>统计单元 <i>一行＝一节课</i></span>',
      chips: `<a class="at-link" href="${atHash({ level: 'day', date: dayDate, grain: ctx.grain })}">看 ${esc(dayDate)} 明细</a>`,
    });
    atBindCommon(view, ctx);
    return;
  }

  const kpis = [
    { tone: '', cap: '有效课次', num: atNum(totals.sessions), sub: `覆盖 ${totals.bucketCount} 个时间桶` },
    { tone: '', cap: '实到人数合计', num: atNum(totals.presentSum), sub: `应到 ${atNum(totals.expectedSum)}` },
    { tone: 'teal', cap: '平均实到', num: totals.sessions ? atDec(totals.presentSum / totals.sessions, 1) : '——', sub: '人 / 节' },
    { tone: '', cap: '数据覆盖率', num: atPct(totals.coverage), sub: '有识别结果的课次占比' },
    { tone: lowCount ? 'warn' : 'ok', cap: '低置信课次', num: atNum(lowCount), sub: `置信度 < ${AT_LOW_CONF.toFixed(2)} · ${dayDate}` },
  ];
  const body = `
    <div class="at-kpis">${kpis.map(atKpiCard).join('')}</div>
    <div class="at-duo">
      <section class="at-card">
        <div class="at-card-h"><h3>学院出勤排行</h3><span class="at-note">点击学院下钻 · ${colleges.length} 个学院</span></div>
        ${colleges.length
          ? colleges.map((c, i) => atRankBlock(c, i, { scale: cScale, href: atHash({ level: 'college', college: c.name, grain: ctx.grain }) })).join('')
          : atEmptyBlock('暂无学院汇总', '该粒度下还没有可比较的学院数据')}
      </section>
      <section class="at-card">
        <div class="at-card-h"><h3>${esc(atGrainLabel(ctx.grain))}出勤趋势</h3><span class="at-note">手写 SVG · 悬停看数值</span></div>
        ${atTrendSVG(buckets)}
      </section>
    </div>
    <div class="at-duo">
      <section class="at-card">
        <div class="at-card-h"><h3>${esc(dayDate)} 当日状态分布</h3><span class="at-note">${isToday ? '今天' : '最近有数据的一天'} · 共 ${dayRows.length} 节课</span></div>
        ${atStatusBars(statusCount, dayRows.length)}
      </section>
      <section class="at-card">
        <div class="at-card-h"><h3>按日期看明细</h3><span class="at-note">第 1.5 层：当日逐节列表</span></div>
        <div class="at-filter" style="border:0;padding:0">
          <label>日期 <input type="date" id="atPickDate" value="${esc(dayDate)}"></label>
          <button class="at-btn primary" type="button" id="atPickGo">查看当日明细</button>
          <a class="at-link" href="${atHash({ level: 'day', date: dayDate, grain: ctx.grain })}">直链 #/attendance?date=${esc(dayDate)}</a>
        </div>
        <div class="at-hint" style="margin-top:8px">全校 → 学院 → 课程 → 单节课逐层下钻；单节课页可对识别人数做人工修正，修正后立即回写。</div>
      </section>
    </div>`;
  view.innerHTML = atPage(ctx, body, {
    title: '课堂出勤总览',
    eyebrow: 'classroom attendance · school',
    sub: `<span>粒度 <i>${esc(atGrainLabel(ctx.grain))}</i></span><span>有效课次 <i>${atNum(totals.sessions)}</i></span>`
      + `<span>数据覆盖 <i>${atPct(totals.coverage)}</i></span><span>本次加载 <i>${new Date().toLocaleTimeString('zh-CN', { hour12: false })}</i></span>`,
    chips: `<span class="at-chip">学院 <b>${colleges.length}</b></span>`
      + `<span class="at-chip">当日课次 <b>${dayRows.length}</b></span>`
      + (lowCount ? `<span class="at-chip" style="color:#8a6100">低置信 <b>${lowCount}</b></span>` : ''),
  });
  atBindCommon(view, ctx);
  const dp = view.querySelector('#atPickDate');
  const dg = view.querySelector('#atPickGo');
  if (dg) dg.onclick = () => atGo({ level: 'day', date: (dp && dp.value) || dayDate, grain: ctx.grain });
  if (dp) dp.onchange = () => atGo({ level: 'day', date: dp.value || dayDate, grain: ctx.grain });
}

/* ============ 第 2 层：学院内课程对比 ============ */
async function renderAttendanceCollege(view, ctx) {
  const d = await atAttendanceStats({ grain: ctx.grain, level: 'course', college: ctx.college });
  let rows = atStatRows(d, 'course').filter((r) => r.name !== ctx.college);
  if (!rows.length) {
    try {
      const dc = await atAttendanceStats({ grain: ctx.grain, level: 'college', college: ctx.college });
      const r0 = ((dc && dc.rows) || [])[0];
      if (r0 && Array.isArray(r0.courses)) {
        rows = r0.courses.map((c) => atStatRow(typeof c === 'string' ? { course: c } : c, 'course')).filter(Boolean);
      }
    } catch { /* 无课程明细时按空数据处理 */ }
  }
  const scale = atRateScale(rows);
  const totals = atTotals(d);
  const sumSessions = rows.length ? rows.reduce((a, r) => a + r.sessions, 0) : totals.sessions;
  const sumPresent = rows.length ? rows.reduce((a, r) => a + r.presentSum, 0) : totals.presentSum;
  let cov = totals.coverage;
  if (cov == null && rows.length) {
    const cv = rows.map((r) => r.coverage).filter((v) => v != null);
    cov = cv.length ? cv.reduce((a, b) => a + b, 0) / cv.length : null;
  }
  const sorted = rows.slice().sort((a, b) => {
    const ra = a.rate == null ? -1 : Number(a.rate);
    const rb = b.rate == null ? -1 : Number(b.rate);
    if (ra !== rb) return rb - ra;
    return b.presentSum - a.presentSum;
  });
  const tableRows = sorted.map((r) => {
    const href = atHash({ level: 'course', college: ctx.college, course: r.name, grain: ctx.grain });
    return `<tr class="at-row" data-at-href="${esc(href)}">`
      + `<td class="name">${esc(r.name)}</td>`
      + `<td class="num">${atNum(r.sessions)}</td>`
      + `<td class="num">${r.sessions ? atDec(r.presentSum / r.sessions, 1) : '——'}</td>`
      + `<td class="num">${atRatePct(r.rate, scale)}</td>`
      + `<td class="num">${r.coverage == null ? '——' : r.coverage.toFixed(1) + '%'}</td>`
      + `<td><a class="at-link" href="${href}">趋势 ›</a></td>`
      + `</tr>`;
  }).join('');
  const kpis = [
    { tone: '', cap: '课程门数', num: atNum(rows.length), sub: '本学院当期有出勤记录' },
    { tone: '', cap: '课次', num: atNum(sumSessions), sub: `覆盖 ${totals.bucketCount} 个时间桶` },
    { tone: '', cap: '实到合计', num: atNum(sumPresent), sub: `应到 ${atNum(totals.expectedSum)}` },
    { tone: 'teal', cap: '平均实到', num: sumSessions ? atDec(sumPresent / sumSessions, 1) : '——', sub: '人 / 节' },
    { tone: '', cap: '数据覆盖率', num: atPct(cov), sub: '有识别结果的课次占比' },
  ];
  const body = `
    <div class="at-kpis">${kpis.map(atKpiCard).join('')}</div>
    <div class="at-duo">
      <section class="at-card">
        <div class="at-card-h"><h3>课程出勤排行</h3><span class="at-note">点击课程看时间趋势</span></div>
        ${sorted.length
          ? sorted.map((c, i) => atRankBlock(c, i, { scale, href: atHash({ level: 'course', college: ctx.college, course: c.name, grain: ctx.grain }) })).join('')
          : atEmptyBlock('暂无课程数据', '该学院此粒度下没有出勤记录')}
      </section>
      <section class="at-card">
        <div class="at-card-h"><h3>课程对照表</h3><span class="at-note">出勤率无分母时显示「——」</span></div>
        ${sorted.length ? `<div class="at-tablewrap"><table class="at-table">
          <thead><tr><th>课程</th><th style="text-align:right">课次</th><th style="text-align:right">平均实到</th>
          <th style="text-align:right">出勤率</th><th style="text-align:right">覆盖率</th><th></th></tr></thead>
          <tbody>${tableRows}</tbody></table></div>` : atEmptyBlock('暂无课程对照', '该学院此粒度下没有出勤记录')}
      </section>
    </div>`;
  view.innerHTML = atPage(ctx, body, {
    title: ctx.college || '学院出勤',
    eyebrow: 'classroom attendance · college',
    sub: `<span>课程 <i>${rows.length}</i> 门</span><span>课次 <i>${atNum(sumSessions)}</i></span>`
      + `<span>平均实到 <i>${sumSessions ? atDec(sumPresent / sumSessions, 1) : '——'}</i></span><span>覆盖 <i>${atPct(cov)}</i></span>`,
  });
  atBindCommon(view, ctx);
}

/* ============ 第 3 层：课程时间趋势 ============ */
async function renderAttendanceCourse(view, ctx) {
  const d = await atAttendanceStats({ grain: ctx.grain, level: 'course', college: ctx.college, course: ctx.course });
  const buckets = atBucketsAsc(d.buckets || []);
  const totals = atTotals(d);
  const scale = atRateScale(buckets);
  const allRate = totals.expectedSum > 0 ? (totals.presentSum / totals.expectedSum) : null;
  const recent = await atRecentDay({ date: ctx.date }, buckets, ctx.course);
  const dayDate = recent.date;
  const day = recent.data;
  const all = (day && day.rows) || [];
  const pick = (rows) => rows.filter((r) => String(r.courseName || r.course || '') === String(ctx.course));
  let sess = pick(all);
  if (!sess.length) sess = all.filter((r) => String(r.courseName || r.course || '').includes(String(ctx.course)));
  sess = sess.slice().sort((a, b) => (String(a.start || a.period || '') < String(b.start || b.period || '') ? -1 : 1));
  const teacher = (sess[0] && sess[0].teacherName) || '';
  const college = ctx.college || (sess[0] && sess[0].college) || '';

  const kpis = [
    { tone: '', cap: '课次', num: atNum(totals.sessions), sub: `覆盖 ${totals.bucketCount} 个时间桶` },
    { tone: '', cap: '实到合计', num: atNum(totals.presentSum), sub: `应到 ${atNum(totals.expectedSum)}` },
    { tone: 'teal', cap: '平均实到', num: totals.sessions ? atDec(totals.presentSum / totals.sessions, 1) : '——', sub: '人 / 节' },
    { tone: '', cap: '出勤率', num: atPct(allRate == null ? null : allRate * 100), sub: allRate == null ? '无应到人数，不出百分比' : '实到 ÷ 应到' },
    { tone: '', cap: '数据覆盖率', num: atPct(totals.coverage), sub: '有识别结果的课次占比' },
  ];
  const bucketRows = buckets.slice().reverse().map((b) => `<tr>
      <td class="name">${esc(String(b.label || b.key || '—'))}</td>
      <td class="at-muted">${esc(Array.isArray(b.range) ? b.range.join(' ~ ') : '——')}</td>
      <td class="num">${atNum(b.sessions)}</td>
      <td class="num">${atNum(b.presentSum)}</td>
      <td class="num">${b.expectedSum == null ? '——' : atNum(b.expectedSum)}</td>
      <td class="num">${atRatePct(b.rate == null ? null : b.rate, scale)}</td>
      <td class="num">${b.coverage == null ? '——' : atCovVal(b.coverage).toFixed(1) + '%'}</td>
    </tr>`).join('');
  const sessRows = sess.map((r) => {
    const href = atHash({ level: 'session', date: r.date || dayDate, room: r.room, period: r.period, college, course: ctx.course, grain: ctx.grain });
    return `<tr class="at-row${atIsLowConf(r) ? ' low' : ''}" data-at-href="${esc(href)}">`
      + `<td class="name">第${esc(String(r.period == null ? '—' : r.period))}节</td>`
      + `<td class="at-muted">${esc(atSpan(r))}</td>`
      + `<td>${esc(r.room || '——')}</td>`
      + `<td>${esc(r.teacherName || '——')}</td>`
      + `<td class="num">${atNum(r.present)}${r.corrected ? ' <span class="at-lowtag">已修正</span>' : ''}</td>`
      + `<td>${atConfCell(r.confidence)}</td>`
      + `<td>${atStatusPill(r.status)}</td>`
      + `<td><a class="at-link" href="${href}">证据 ›</a></td>`
      + `</tr>`;
  }).join('');
  const body = `
    <div class="at-kpis">${kpis.map(atKpiCard).join('')}</div>
    <section class="at-card">
      <div class="at-card-h"><h3>${esc(ctx.course)} · ${esc(atGrainLabel(ctx.grain))}时间趋势</h3><span class="at-note">实到人数 / 出勤率双轴 · 悬停看数值</span></div>
      ${atTrendSVG(buckets, { unit: '平均实到（人/节）' })}
    </section>
    <div class="at-duo">
      <section class="at-card">
        <div class="at-card-h"><h3>时间桶汇总</h3><span class="at-note">共 ${buckets.length} 个桶</span></div>
        ${buckets.length ? `<div class="at-tablewrap"><table class="at-table">
          <thead><tr><th>时间桶</th><th>起止</th><th style="text-align:right">课次</th><th style="text-align:right">实到</th>
          <th style="text-align:right">应到</th><th style="text-align:right">出勤率</th><th style="text-align:right">覆盖率</th></tr></thead>
          <tbody>${bucketRows}</tbody></table></div>` : atEmptyBlock('暂无时间桶数据', '该课程此粒度下没有出勤记录')}
      </section>
      <section class="at-card">
        <div class="at-card-h"><h3>逐节课明细</h3><span class="at-note">${esc(dayDate)} · 点击进单节课</span></div>
        <div class="at-filter" style="border:0;padding:0;margin-bottom:8px">
          <label>日期 <input type="date" id="atSessDate" value="${esc(dayDate)}"></label>
          <span class="at-hint">默认今天；换日期查看那一天的逐节记录</span>
        </div>
        ${sess.length ? `<div class="at-tablewrap"><table class="at-table">
          <thead><tr><th>节次</th><th>起止</th><th>教室</th><th>教师</th><th style="text-align:right">实到</th><th>置信度</th><th>状态</th><th></th></tr></thead>
          <tbody>${sessRows}</tbody></table></div>`
        : atEmptyBlock('该日期没有这门课的出勤记录', '换个日期，或等 count-worker 生成该时段数据')}
      </section>
    </div>`;
  view.innerHTML = atPage(ctx, body, {
    title: ctx.course || '课程出勤',
    eyebrow: 'classroom attendance · course',
    sub: `<span>学院 <i>${esc(college || '——')}</i></span><span>任课教师 <i>${esc(teacher || '——')}</i></span>`
      + `<span>课次 <i>${atNum(totals.sessions)}</i></span><span>覆盖 <i>${atPct(totals.coverage)}</i></span>`,
  });
  atBindCommon(view, ctx);
  const sd = view.querySelector('#atSessDate');
  if (sd) sd.onchange = () => atGo({ ...ctx, date: sd.value || dayDate });
}

/* ============ 第 1.5 层：当日明细（#/attendance?date=…） ============ */
async function renderAttendanceDay(view, ctx) {
  const date = ctx.date || todayISO();
  const d = await atAttendanceDay(date, ctx.room, ctx.status);
  const rowsAll = Array.isArray(d.rows) ? d.rows : [];
  const summary = d.summary || {};
  const rows = rowsAll.slice().sort((a, b) => (String(a.start || a.period || '') < String(b.start || b.period || '') ? -1 : 1));
  const rooms = [...new Set(rowsAll.map((r) => r.room).filter(Boolean))].sort();
  const statusCount = {};
  rowsAll.forEach((r) => { statusCount[r.status] = (statusCount[r.status] || 0) + 1; });
  const total = Number.isFinite(Number(summary.total)) ? Number(summary.total) : rowsAll.length;
  const presentSum = Number.isFinite(Number(summary.presentSum)) ? Number(summary.presentSum) : rowsAll.reduce((a, r) => a + atNumOr(r.present, 0), 0);
  const expectedSum = Number.isFinite(Number(summary.expectedSum)) ? Number(summary.expectedSum)
    : rowsAll.reduce((a, r) => a + atNumOr((r.seats || {}).total, 0), 0);
  const lowCount = rowsAll.filter(atIsLowConf).length;
  const cov = atCovVal(summary.coverage);
  const avgPresent = summary.avgPresent != null ? Number(summary.avgPresent) : (total ? presentSum / total : null);
  const scale = atRateScale(rowsAll);

  const kpis = [
    { tone: '', cap: '课次', num: atNum(total), sub: `${date}` },
    { tone: '', cap: '实到合计', num: atNum(presentSum), sub: `应到 ${expectedSum ? atNum(expectedSum) : '——'}` },
    { tone: 'teal', cap: '平均实到', num: total && avgPresent != null ? atDec(avgPresent, 1) : '——', sub: '人 / 节' },
    { tone: '', cap: '数据覆盖率', num: atPct(cov), sub: '有识别结果的课次占比' },
    { tone: lowCount ? 'warn' : 'ok', cap: '低置信课次', num: atNum(lowCount), sub: `置信度 < ${AT_LOW_CONF.toFixed(2)}` },
  ];
  const statusOpts = [['', '全部状态']].concat(Object.keys(AT_STATUS).map((k) => [k, AT_STATUS[k][0]]));
  const sessRows = rows.map((r) => {
    const href = atHash({ level: 'session', date: r.date || date, room: r.room, period: r.period, college: r.college, course: r.courseName, grain: ctx.grain });
    const seats = r.seats || {};
    return `<tr class="at-row${atIsLowConf(r) ? ' low' : ''}" data-at-href="${esc(href)}">`
      + `<td class="name">第${esc(String(r.period == null ? '—' : r.period))}节</td>`
      + `<td class="at-muted">${esc(atSpan(r))}</td>`
      + `<td>${esc(r.room || '——')}</td>`
      + `<td>${esc(r.courseName || '——')}</td>`
      + `<td>${esc(r.teacherName || '——')}</td>`
      + `<td class="num">${atNum(r.present)}${r.corrected ? ' <span class="at-lowtag">已修正</span>' : ''}</td>`
      + `<td class="num">${seats.total != null ? `${atNum(seats.occupied)}/${atNum(seats.total)}` : '——'}</td>`
      + `<td>${atConfCell(r.confidence)}</td>`
      + `<td>${atStatusPill(r.status)}</td>`
      + `<td>${r.snapUrl ? `<a class="at-link" href="${esc(r.snapUrl)}" target="_blank" rel="noopener">证据 ›</a>` : '<span class="at-muted">—</span>'}</td>`
      + `</tr>`;
  }).join('');
  const filter = `<div class="at-filter">
      <label>日期 <input type="date" id="atDayDate" value="${esc(date)}"></label>
      <label>教室 <select id="atDayRoom"><option value="">全部教室</option>${rooms.map((r) => `<option ${r === ctx.room ? 'selected' : ''}>${esc(r)}</option>`).join('')}</select></label>
      <label>状态 <select id="atDayStatus">${statusOpts.map(([k, lab]) => `<option value="${esc(k)}" ${k === (ctx.status || '') ? 'selected' : ''}>${esc(lab)}</option>`).join('')}</select></label>
      <span class="at-hint">点任意一行进单节课详情</span>
    </div>`;
  const body = `${filter}
    <div class="at-kpis">${kpis.map(atKpiCard).join('')}</div>
    <div class="at-duo">
      <section class="at-card">
        <div class="at-card-h"><h3>状态分布</h3><span class="at-note">ok / stale / no_frame / no_camera / model_error</span></div>
        ${atStatusBars(statusCount, rowsAll.length)}
      </section>
      <section class="at-card">
        <div class="at-card-h"><h3>口径提示</h3><span class="at-note">${esc(date)}</span></div>
        <div class="at-hint" style="line-height:1.9">实到人数＝识别框数量，低置信课次建议人工核对证据图后再采信；
        <code>no_frame</code> / <code>no_camera</code> 表示没抓到画面，不代表无人上课；座位占用率只描述就座比例。</div>
      </section>
    </div>
    <section class="at-card">
      <div class="at-card-h"><h3>逐节明细</h3><span class="at-note">${rows.length} 条 · 按上课时间排序</span></div>
      ${rows.length ? `<div class="at-tablewrap"><table class="at-table">
        <thead><tr><th>节次</th><th>起止</th><th>教室</th><th>课程</th><th>教师</th><th style="text-align:right">实到</th>
        <th style="text-align:right">座位占用</th><th>置信度</th><th>状态</th><th>证据</th></tr></thead>
        <tbody>${sessRows}</tbody></table></div>`
      : atEmptyBlock('该时段暂无出勤记录（需先运行 count-worker）', '换日期或清空教室/状态筛选；出勤事件由 attendance_worker 生成')}
    </section>`;
  view.innerHTML = atPage(ctx, body, {
    title: `${date} 出勤明细`,
    eyebrow: 'classroom attendance · day',
    sub: `<span>课次 <i>${total}</i></span><span>实到合计 <i>${atNum(presentSum)}</i></span>`
      + `<span>覆盖率 <i>${atPct(cov)}</i></span>` + (lowCount ? `<span>低置信 <i>${lowCount}</i></span>` : ''),
    chips: `<span class="at-chip">教室 <b>${rooms.length}</b></span>`,
    grain: false,
  });
  atBindCommon(view, ctx);
  const bind = (sel, key) => {
    const el = view.querySelector(sel);
    if (!el) return;
    el.onchange = () => {
      const next = { ...ctx, level: 'day', date: (view.querySelector('#atDayDate') || {}).value || date, room: (view.querySelector('#atDayRoom') || {}).value || '', status: (view.querySelector('#atDayStatus') || {}).value || '' };
      atGo(next);
    };
  };
  bind('#atDayDate');
  bind('#atDayRoom');
  bind('#atDayStatus');
}

/* ============ 第 4 层：单节课详情 ============ */
function atOpenCorrect(view, ctx, row) {
  let m = document.getElementById('atModal');
  if (!m) {
    m = document.createElement('div');
    m.id = 'atModal';
    m.className = 'at-modal';
    document.body.appendChild(m);
  }
  m.innerHTML = `<div class="at-modal-box">
    <h4>修正实到人数</h4>
    <p>${esc(row.date || ctx.date)} · ${esc(row.room || '')} · 第${esc(String(row.period))}节<br>
      ${esc(row.courseName || '')}　当前识别值 ${atNum(row.present)}${row.corrected ? `（原值 ${atNum(row.presentOrig)}）` : ''}</p>
    <input class="at-input" id="atCorrectVal" type="number" min="0" step="1" value="${esc(String(row.present == null ? 0 : row.present))}">
    <div class="at-modal-msg" id="atCorrectMsg"></div>
    <div class="at-modal-acts">
      <button class="at-btn" type="button" id="atCorrectCancel">取消</button>
      <button class="at-btn primary" type="button" id="atCorrectOk">保存并刷新</button>
    </div>
  </div>`;
  m.classList.add('on');
  const close = () => m.classList.remove('on');
  const msg = m.querySelector('#atCorrectMsg');
  const inp = m.querySelector('#atCorrectVal');
  const okBtn = m.querySelector('#atCorrectOk');
  m.querySelector('#atCorrectCancel').onclick = close;
  m.onclick = (e) => { if (e.target === m) close(); };
  const save = async () => {
    const raw = String((inp && inp.value) || '').trim();
    const n = Number(raw);
    if (!raw || !Number.isFinite(n) || n < 0) { msg.textContent = '请输入 ≥ 0 的整数人数'; return; }
    okBtn.disabled = true;
    okBtn.textContent = '保存中…';
    try {
      const r = await atAttendanceCorrect({
        date: row.date || ctx.date,
        room: row.room,
        period: row.period,
        present: Math.round(n),
        by: atWho(),
      });
      close();
      atToast(`已修正为 ${atNum(r && r.present != null ? r.present : Math.round(n))} 人${r && r.orig != null ? `（原值 ${atNum(r.orig)}）` : ''}`);
      renderAttendance(view);
    } catch (e) {
      msg.textContent = '保存失败：' + (e && e.message ? e.message : '接口无响应');
      okBtn.disabled = false;
      okBtn.textContent = '保存并刷新';
    }
  };
  okBtn.onclick = save;
  if (inp) {
    inp.focus();
    inp.onkeydown = (e) => { if (e.key === 'Enter') save(); };
  }
}
async function renderAttendanceSession(view, ctx) {
  const day = await atAttendanceDay(ctx.date).catch(() => null);
  let row = ((day && day.rows) || []).find((r) => String(r.period) === String(ctx.period)
    && (!ctx.room || String(r.room) === String(ctx.room)));
  if (!row && ctx.room) {
    const d2 = await atAttendanceDay(ctx.date, ctx.room).catch(() => null);
    row = ((d2 && d2.rows) || [])[0] || null;
  }
  const title = `${(row && row.room) || ctx.room || '教室'} · 第${ctx.period}节`;
  if (!row) {
    view.innerHTML = atPage(ctx, atEmptyCard('该时段暂无出勤记录（需先运行 count-worker）',
      `${ctx.date} · ${ctx.room || ''} · 第${ctx.period}节`), {
      title, eyebrow: 'classroom attendance · session', sub: `<span>日期 <i>${esc(ctx.date)}</i></span>`,
      chips: '',
    });
    atBindCommon(view, ctx);
    return;
  }
  const seats = row.seats || {};
  const hasSeats = seats.total != null || seats.occupied != null;
  // 直链只带 date/room/period 时，从记录里补全学院/课程，面包屑才完整
  const crumb = { ...ctx, college: ctx.college || row.college || '', course: ctx.course || row.courseName || '' };
  const seatRate = Number(seats.total) > 0 ? (Number(seats.occupied) || 0) / Number(seats.total) * 100 : null;
  const body = `
    <div class="at-sess">
      <div class="at-snapbox">
        ${row.snapUrl
          ? `<img class="at-snap" id="atSnap" src="${esc(row.snapUrl)}" alt="出勤计数证据图" loading="lazy" title="点击放大">
             <div class="at-snap-cap"><b>计数证据图</b><span>点击放大</span><span>source=${esc(row.source || '——')}</span></div>`
          : atEmptyBlock('暂无证据图', '该课次没有 snapUrl：可能无视频帧或抓帧失败')}
      </div>
      <div class="at-facts">
        <div class="at-bignum">
          <b>${atNum(row.present)}</b><span>实到人数（画面识别）</span>
          ${row.corrected ? `<em>已修正，原值 ${atNum(row.presentOrig)}</em>` : ''}
        </div>
        <dl class="at-kv">
          <dt>状态</dt><dd>${atStatusPill(row.status)}</dd>
          <dt>置信度</dt><dd>${atConfCell(row.confidence)}</dd>
          <dt>模型版本</dt><dd class="mono">${esc(row.model || '——')}</dd>
          <dt>座位占用</dt><dd>${hasSeats
            ? `${atNum(seats.occupied)} / ${atNum(seats.total)}${seatRate != null ? ` <span class="at-hint">（${atDec(seatRate, 1)}% 上座率，不作缺勤依据）</span>` : ''}`
            : '<span class="at-muted">——</span>'}</dd>
          <dt>课程</dt><dd>${esc(row.courseName || ctx.course || '——')}</dd>
          <dt>教师</dt><dd>${esc(row.teacherName || '——')}</dd>
          <dt>学院</dt><dd>${esc(row.college || ctx.college || '——')}</dd>
          <dt>教室 / 节次</dt><dd>${esc(row.room || '——')} · 第${esc(String(row.period))}节 <span class="at-hint">${esc(atSpan(row))}</span></dd>
          <dt>日期</dt><dd class="mono">${esc(row.date || ctx.date)}</dd>
          <dt>来源</dt><dd class="mono">${esc(row.source || '——')}</dd>
        </dl>
        <div class="at-acts">
          <button class="at-btn primary" type="button" id="atCorrectBtn">修正人数</button>
          <a class="at-btn" href="${atHash({ level: 'day', date: row.date || ctx.date, room: ctx.room, grain: ctx.grain })}">当日明细</a>
          <span class="at-hint">修正后立即回写事件，原值保留为 presentOrig</span>
        </div>
      </div>
    </div>`;
  view.innerHTML = atPage(crumb, body, {
    title,
    eyebrow: 'classroom attendance · session',
    sub: `<span>${esc(row.date || ctx.date)}</span><span>课程 <i>${esc(row.courseName || '——')}</i></span>`
      + `<span>教师 <i>${esc(row.teacherName || '——')}</i></span><span>状态 <i>${esc((AT_STATUS[row.status] || [row.status || '——'])[0])}</i></span>`,
    chips: row.corrected ? `<span class="at-chip" style="color:#8a6100">已人工修正</span>` : '',
  });
  atBindCommon(view, crumb);
  const snap = view.querySelector('#atSnap');
  if (snap) {
    snap.onclick = () => atZoom(row.snapUrl, `${row.room || ''} · 第${row.period}节 · 实到 ${atNum(row.present)} 人 · ${row.date || ctx.date}`);
  }
  const cb = view.querySelector('#atCorrectBtn');
  if (cb) cb.onclick = () => atOpenCorrect(view, ctx, row);
}

// ---- 入口：按 hash 参数分发到四层
async function renderAttendance(view) {
  const ctx = atQuery();
  AT.grain = ctx.grain;
  const v = view || $('#view');
  v.innerHTML = atPage(ctx, atLoadingBlock('正在读取出勤数据…'));
  atBindCommon(v, ctx);
  try {
    if (ctx.level === 'session') await renderAttendanceSession(v, ctx);
    else if (ctx.level === 'course') await renderAttendanceCourse(v, ctx);
    else if (ctx.level === 'college') await renderAttendanceCollege(v, ctx);
    else if (ctx.level === 'day') await renderAttendanceDay(v, ctx);
    else await renderAttendanceOverview(v, ctx);
  } catch (e) {
    console.error(e);
    v.innerHTML = atPage(ctx, `<div class="at-card">
      ${atEmptyBlock('出勤数据读取失败', `${(e && e.message) || '接口无响应'}　·　请确认 server.py 与 count-worker 已启动`)}
      <div class="at-acts" style="justify-content:center"><button class="at-btn primary" type="button" id="atRetry">重试</button></div>
    </div>`);
    atBindCommon(v, ctx);
    const r = v.querySelector('#atRetry');
    if (r) r.onclick = () => { AT_CACHE.clear(); renderAttendance(v); };
  }
}

// ---------------------------------------------------------------- 启动
window.addEventListener('hashchange', navigate);
window.addEventListener('DOMContentLoaded', async () => {
  // 菜单折叠
  $$('.menu-head').forEach((h) => h.onclick = () => h.parentElement.classList.toggle('open'));
  // 实时视频画质（持久化到 localStorage）
  const qsel = $('#qualitySel');
  if (qsel) {
    qsel.value = S.quality;
    qsel.onchange = () => {
      S.quality = QUALITY_LABEL[qsel.value] ? qsel.value : 'low';
      try { localStorage.setItem('camQuality', S.quality); } catch { /* 忽略隐私模式 */ }
      if (S.route === 'live') navigate();
    };
  }
  // 管理员登录状态徽章
  const authBtn = $('#authUserBtn');
  if (authBtn) {
    authBtn.onclick = async () => {
      const st = await refreshAuthPill();
      if (st && st.authenticated) {
        if (window.confirm(`当前已登录「${st.user}」，是否退出登录？`)) {
          await fetch('/api/auth/logout', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
          await refreshAuthPill();
        }
      } else {
        await window.ensureAdminAuth();
      }
    };
  }
  refreshAuthPill();
  if (!location.hash) location.hash = '#/home';
  await navigate();
  // 每分钟刷新状态栏时间
  setInterval(() => {
    if (S.rows.length) setApiState(true, S.source);
  }, 60000);
});

// ---------------------------------------------------------------- 课堂行为评分板块
const BHV = { key: null, list: null, byRoom: null, filter: { date: '', grade: '', room: '' } };
const BHV_BADGE = { '全程在座': 'ok', '早退离座': 'danger', '迟到入场': 'info', '间歇在座': 'warn', '短暂出现': 'muted' };
const BHV_GRADE_CLASS = { '优秀': 'ok', '良好': 'info', '一般': 'warn', '需关注': 'danger' };

async function renderBehavior(view) {
  view.innerHTML =
    '<div style="display:flex;flex-direction:column;height:calc(100vh - 112px)">' +
    '<div id="bhvStats" style="margin-bottom:6px"></div>' +
    '<div style="display:flex;gap:8px;flex:1;min-height:0">' +
    '<div class="panel" style="width:320px;flex:none">' +
      '<div class="panel-head"><span class="title">历史记录</span><span class="hint" id="bhvListHint"></span></div>' +
      '<div style="padding:6px 8px;border-bottom:1px solid #eef;border-top:1px solid #eef" id="bhvFilter">' +
        '<select id="bhvFDate" style="width:100%;margin-bottom:4px;padding:3px 6px;border:1px solid #d0d7e2;border-radius:4px;font-size:12px"><option value="">全部日期</option></select>' +
        '<select id="bhvFGrade" style="width:48%;padding:3px 6px;border:1px solid #d0d7e2;border-radius:4px;font-size:12px"><option value="">全部等级</option><option value="优秀">优秀</option><option value="良好">良好</option><option value="一般">一般</option><option value="需关注">需关注</option></select>' +
        '<select id="bhvFRoom" style="width:48%;margin-left:3%;padding:3px 6px;border:1px solid #d0d7e2;border-radius:4px;font-size:12px"><option value="">全部教室</option></select>' +
      '</div>' +
      '<div class="panel-body tight" id="bhvList" style="overflow:auto"><div class="empty">加载中…</div></div>' +
    '</div>' +
    '<div class="panel" style="flex:1;min-width:0">' +
      '<div class="panel-head"><span class="title" id="bhvTitle">课堂行为详情</span>' +
        '<span class="hint">检测框几何 + 帧间差分</span></div>' +
      '<div class="panel-body" id="bhvDetail" style="overflow:auto"><div class="empty">从左侧选择一条记录</div></div>' +
    '</div></div></div>';
  ['bhvFDate', 'bhvFGrade', 'bhvFRoom'].forEach(function(id) {
    var el = $('#' + id);
    if (el) el.onchange = function() {
      BHV.filter[id === 'bhvFDate' ? 'date' : id === 'bhvFGrade' ? 'grade' : 'room'] = el.value;
      bhvRenderList();
    };
  });
  await bhvLoadList();
  if (BHV.key) await bhvLoadDetail(BHV.key);
}

async function bhvLoadList() {
  try {
    const d = await fetchJSON('/api/behavior/list');
    BHV.list = d.results || [];
    const dates = [...new Set(BHV.list.map((r) => (r.meta && r.meta.date) || '').filter(Boolean))].sort().reverse();
    const rooms = [...new Set(BHV.list.map((r) => (r.meta && r.meta.room) || '').filter(Boolean))].sort();
    const fDate = $('#bhvFDate'), fRoom = $('#bhvFRoom');
    if (fDate) { fDate.innerHTML = '<option value="">全部日期</option>' + dates.map((dt) => '<option value="' + dt + '">' + dt + '</option>').join(''); fDate.value = BHV.filter.date; }
    if (fRoom) { fRoom.innerHTML = '<option value="">全部教室</option>' + rooms.map((rm) => '<option value="' + esc(rm) + '">' + esc(rm) + '</option>').join(''); fRoom.value = BHV.filter.room; }
    bhvRenderStats();
    bhvRenderList();
  } catch (e) {
    const el = $('#bhvList');
    if (el) el.innerHTML = '<div class="empty">加载失败：' + esc(e.message) + '</div>';
  }
}

function bhvFiltered() {
  return (BHV.list || []).filter(function(r) {
    if (BHV.filter.date && (r.meta || {}).date !== BHV.filter.date) return false;
    if (BHV.filter.grade && r.grade !== BHV.filter.grade) return false;
    if (BHV.filter.room && (r.meta || {}).room !== BHV.filter.room) return false;
    return true;
  });
}

function bhvRenderStats() {
  const el = $('#bhvStats');
  if (!el) return;
  const list = BHV.list || [];
  if (!list.length) { el.innerHTML = ''; return; }
  const grades = { '优秀': 0, '良好': 0, '一般': 0, '需关注': 0 };
  let scoreSum = 0;
  list.forEach(function(r) { grades[r.grade] = (grades[r.grade] || 0) + 1; scoreSum += r.score; });
  const avg = Math.round(scoreSum / list.length);
  const kpi = function(label, num, color) {
    return '<div class="kpi" style="min-width:60px"><div class="num" style="color:' + (color || '') + '">' + num + '</div><div class="cap">' + label + '</div></div>';
  };
  const badges = Object.entries(grades).filter(function(kv) { return kv[1]; }).map(function(kv) {
    return '<span class="badge ' + BHV_GRADE_CLASS[kv[0]] + '">' + kv[0] + ' ' + kv[1] + '</span>';
  }).join('');
  el.innerHTML = '<div class="panel" style="padding:10px 14px"><div class="kpi-row" style="margin:0">' +
    kpi('记录总数', list.length) + kpi('平均评分', avg) +
    '<div style="flex:1;text-align:right;padding-top:6px">' + badges + '</div></div></div>';
}

function bhvRenderList() {
  const el = $('#bhvList');
  if (!el) return;
  const list = bhvFiltered();
  const hint = $('#bhvListHint');
  if (hint) hint.textContent = list.length ? list.length + ' 条' : '';
  if (!list.length) { el.innerHTML = '<div class="empty">无匹配记录</div>'; return; }
  list.sort(function(a, b) { return (b.meta || {}).date > (a.meta || {}).date ? 1 : -1; });
  el.innerHTML = list.map(function(r) {
    const meta = r.meta || {};
    const ot = r.overall_on_task != null ? Math.round(r.overall_on_task * 100) : null;
    const es = r.engagement_summary || {};
    const ss = r.summary || {};
    const riskBadge = es['睡眠风险'] ? '<span class="badge danger">睡眠' + es['睡眠风险'] + '</span>' : '';
    const earlyBadge = ss['早退离座'] ? '<span class="badge danger">早退' + ss['早退离座'] + '</span>' : '';
    const lateBadge = ss['迟到入场'] ? '<span class="badge info">迟到' + ss['迟到入场'] + '</span>' : '';
    return '<div class="bhv-item' + (r.key === BHV.key ? ' active' : '') + '" data-key="' + esc(r.key) + '">' +
      '<div style="display:flex;align-items:center;justify-content:space-between">' +
        '<div class="bhv-key">' + esc(meta.room || r.key) + '</div>' +
        '<span class="badge ' + (BHV_GRADE_CLASS[r.grade] || 'muted') + '" style="font-weight:600">' + esc(r.grade) + ' ' + r.score + '</span>' +
      '</div>' +
      '<div class="bhv-meta">' + esc(meta.course || '—') + ' · ' + esc(meta.date || '') + ' 第' + (meta.period || '?') + '节 · ' + r.real_seats + '人</div>' +
      '<div class="bhv-meta">on-task ' + (ot != null ? ot + '%' : '—') + ' · 中位' + r.attendance_median + '人</div>' +
      '<div class="bhv-badges">' + riskBadge + earlyBadge + lateBadge + '</div></div>';
  }).join('');
  el.querySelectorAll('.bhv-item').forEach(function(it) {
    it.onclick = function() { BHV.key = it.dataset.key; bhvRenderList(); bhvLoadDetail(BHV.key); };
  });
}

function bhvKpi(label, num) {
  return '<div class="kpi"><div class="num">' + num + '</div><div class="cap">' + esc(label) + '</div></div>';
}
function bhvPanel(title, body) {
  return '<div class="panel" style="margin:8px 0"><div class="panel-head"><span class="title">' + esc(title) + '</span></div><div class="panel-body">' + body + '</div></div>';
}

async function bhvLoadDetail(key) {
  const det = $('#bhvDetail');
  const title = $('#bhvTitle');
  if (det) det.innerHTML = '<div class="empty">加载中…</div>';
  try {
    const d = await fetchJSON('/api/behavior/result/' + encodeURIComponent(key));
    if (d.error) { if (det) det.innerHTML = '<div class="empty">' + esc(d.error) + '</div>'; return; }
    const m = d.metrics || {};
    const seats = d.seats || [];
    const meta = d.meta || {};
    const sc = d.score != null ? d.score : null;
    const grade = d.grade || '';
    const bd = d.score_breakdown || {};
    const scoreCard = sc != null ?
      '<div class="panel" style="padding:12px 16px;margin:0 0 8px;background:' + (d.grade_color || '#fff') + '10;border-left:3px solid ' + (d.grade_color || '#ccc') + '">' +
        '<div style="display:flex;align-items:center;gap:12px">' +
          '<div style="font-size:28px;font-weight:700;color:' + (d.grade_color || '#333') + '">' + sc + '</div>' +
          '<div><div style="font-size:15px;font-weight:600;color:' + (d.grade_color || '#333') + '">' + esc(grade) + '</div>' +
          '<div style="font-size:12px;color:#7d8b98">' + esc(meta.course || '') + ' · ' + esc(meta.room || '') + ' · ' + esc(meta.date || '') + ' 第' + (meta.period || '?') + '节</div></div>' +
        '</div>' +
        '<div style="margin-top:8px;font-size:12px;color:#7d8b98;line-height:1.6">评分构成：on-task基础分 ' + bd.base +
          (bd.sleep_penalty ? ' · 睡眠风险扣' + Math.abs(bd.sleep_penalty) : '') +
          (bd.active_penalty ? ' · 主动脱离扣' + Math.abs(bd.active_penalty) : '') +
          (bd.early_penalty ? ' · 早退扣' + Math.abs(bd.early_penalty) : '') +
          (bd.late_penalty ? ' · 迟到扣' + Math.abs(bd.late_penalty) : '') +
          (bd.attendance_bonus ? ' · 出勤稳定加' + bd.attendance_bonus : '') +
        ' = ' + sc + '</div></div>' : '';
    if (title) title.textContent = (meta.room || key) + (meta.course ? ' · ' + meta.course : '');
    const summary = d.seat_summary || {};
    const sb = Object.entries(summary).filter(([k, v]) => v).map(([k, v]) =>
      '<span class="badge ' + (BHV_BADGE[k] || 'muted') + '">' + esc(k) + ' ' + v + '</span>').join('');
    const engSum = d.engagement_summary || {};
    const otPct = d.overall_on_task != null ? Math.round(d.overall_on_task * 100) : null;
    const otClass = otPct == null ? 'muted' : otPct >= 75 ? 'ok' : otPct >= 60 ? 'warn' : 'danger';
    const engBadges = Object.entries(engSum).filter(([k, v]) => v).map(([k, v]) =>
      '<span class="badge ' + (k === '在任务' ? 'ok' : k === '睡眠风险' ? 'danger' : k === '主动脱离' ? 'warn' : 'muted') + '">' + esc(k) + ' ' + v + '</span>').join('');
    const bk = (p) => '<span style="display:inline-block;width:13px;height:13px;margin-right:1px;border-radius:2px;vertical-align:middle;background:' + (p ? '#2e9e5b' : '#e3e8ee') + '"></span>';
    const seq = (arr) => (arr || []).map(bk).join('');
    const evts = seats.filter((s) => ['早退离座', '迟到入场', '间歇在座'].includes(s.type));
    const evtRows = evts.map((s) =>
      '<tr><td><span class="badge ' + (BHV_BADGE[s.type] || 'muted') + '">' + esc(s.type) + '</span></td>' +
      '<td>(' + Math.round(s.cx) + ', ' + Math.round(s.cy) + ')</td>' +
      '<td style="white-space:nowrap">' + seq(s.present) + '</td><td>' + s.count + '/' + d.nframes + '帧</td></tr>').join('');
    const eng = d.engagements || [];
    const riskEng = eng.filter((e) => ['睡眠风险', '主动脱离'].includes(e.state));
    const riskRows = riskEng.map((e) =>
      '<tr><td><span class="badge ' + (e.state === '睡眠风险' ? 'danger' : 'warn') + '">' + esc(e.state) + '</span></td>' +
      '<td>(' + Math.round(e.cx) + ',' + Math.round(e.cy) + ')</td>' +
      '<td>' + Math.round(e.on_task_ratio * 100) + '%</td>' +
      '<td style="font-size:11px;color:#7d8b98">' + Object.entries(e.durations).map(([k, v]) => esc(k) + ':' + v).join(' ') + '</td></tr>').join('');
    // on-task 趋势图
    const otSeries = m.on_task_series || [];
    const riskSeries = m.risk_series || [];
    let otSvg = '';
    if (otSeries.length) {
      const hi = Math.max(...otSeries, d.real_seats || 0, 1);
      const W = 560, H = 130, pad = 34;
      const xy = (v) => H - pad - (H - 2 * pad) * v / hi;
      const xp = (i) => pad + (W - 2 * pad) * i / (otSeries.length - 1 || 1);
      const otPts = otSeries.map((v, i) => [xp(i), xy(v)]);
      const rkPts = riskSeries.map((v, i) => [xp(i), xy(v)]);
      otSvg = '<svg width="' + W + '" height="' + H + '" viewBox="0 0 ' + W + ' ' + H + '">' +
        '<polyline points="' + otPts.map((p) => p[0].toFixed(0) + ',' + p[1].toFixed(0)).join(' ') + '" fill="none" stroke="#1a6fb5" stroke-width="2"/>' +
        otPts.map((p) => '<circle cx="' + p[0].toFixed(0) + '" cy="' + p[1].toFixed(0) + '" r="3" fill="#1a6fb5"/>').join('') +
        '<polyline points="' + rkPts.map((p) => p[0].toFixed(0) + ',' + p[1].toFixed(0)).join(' ') + '" fill="none" stroke="#d9534f" stroke-width="2"/>' +
        '<text x="6" y="' + (H - 8) + '" font-size="11" fill="#666">蓝=在任务人数 红=睡眠风险人数</text></svg>';
    }
    if (det) det.innerHTML =
      scoreCard +
      '<div class="kpi-row" style="margin:8px 0">' +
        bhvKpi('总位置槽', d.total_slots) + bhvKpi('真实座位', d.real_seats) +
        bhvKpi('中位在座', m.attendance_median || 0) +
        '<div class="kpi"><div class="num" style="color:' + (otClass === 'ok' ? '#2e9e5b' : otClass === 'warn' ? '#e08b1e' : '#d9534f') + '">' + (otPct != null ? otPct + '%' : '—') + '</div><div class="cap">on-task占比</div></div>' +
      '</div>' +
      (engBadges ? '<div style="margin:8px 0">' + engBadges + '</div>' : '') +
      (otSvg ? bhvPanel('学习投入趋势', otSvg + '<div style="margin-top:6px;font-size:12px;color:#7d8b98">正常区间 75-90% · 低于60%需干预</div>') : '') +
      (riskRows ? bhvPanel('学习投入风险名单', '<table class="bhv-tbl"><tr><th>状态</th><th>位置</th><th>on-task</th><th>时长(帧)</th></tr>' + riskRows + '</table>') : '') +
      (evtRows ? bhvPanel('出勤事件：早退/迟到/间歇', '<table class="bhv-tbl"><tr><th>事件</th><th>位置</th><th>时序</th><th>在座</th></tr>' + evtRows + '</table>') : '');
  } catch (e) {
    if (det) det.innerHTML = '<div class="empty">加载失败：' + esc(e.message) + '</div>';
  }
}
