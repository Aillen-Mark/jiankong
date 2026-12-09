/* ==========================================================================
   课堂出勤 v3 · 前端（挂在主壳 #view 里，也可以独立预览）
   --------------------------------------------------------------------------
   数据全部来自 R5 的聚合接口（/api/att/*），页面自己不再做任何聚合：
     overview  全校结论 + 按周趋势        colleges  学院对比 + 学院×周
     college   院内课程（含逐周）          course    课程逐次课
     session   单个课次（证据图/三次计数/修正）
     today     教室 × 节次矩阵            quality   采集与模型
   口径：没有应到人数时 rate 为 null —— 页面显示「应到未导入」，**不显示百分比**，
        只显示实到人数；四种「没有数」的状态分开画（无课/未到时间/采集失败/无课表在用）。
   样式：web/assets/attendance-v3.css（av3- 前缀）
   ========================================================================== */
(function () {
  'use strict';

  var API = '/api/att';
  var SNAP_BASE = '';                 // 证据图与页面同源（/attendance-snaps/）
  var GRAINS = { week: '按周', month: '按月', term: '整学期' };
  var DENOMS = { auto: '智能基线估算（含缺勤推算）', strict: '严格教务应到' };
  var SRC_LABELS = {
    enrollment: '教务应到',
    jwxskb_xh: '本科选课(XH)',
    syyjsxskb_xh: '研究生选课(XH)',
    manual: '人工录入',
    roster_csv: '名单导入',
    observed_max: '历史峰值',
    course_peak: '课程峰值基线',
    cohort_est: '班级容量推算',
    seat_cap: '教室座位基线',
    room_norm: '同教室常规规模',
    room_peak: '同教室峰值'
  };
  var S = {
    view: 'school', college: '', course: '', grain: 'term', denom: 'auto', xnxqh: '',
    date: '', todayBld: '', sel: null, busy: false, err: '',
    courseFilter: '', denomFilter: '', denomTab: 'courses'
  };
  var ROOT = null, OPTS = {};
  var CACHE = {};

  function effRate(obj) {
    if (!obj) return null;
    if (S.denom === 'strict') return obj.rate != null ? obj.rate : null;
    return obj.rate != null ? obj.rate : (obj.estRate != null ? obj.estRate : null);
  }
  function effExp(obj) {
    if (!obj) return null;
    if (S.denom === 'strict') return obj.expected != null ? obj.expected : null;
    return obj.expected != null ? obj.expected : (obj.estExpected != null ? obj.estExpected : null);
  }
  function effPresent(s) {
    if (!s) return null;
    return s.presentCorrected != null ? s.presentCorrected : (s.effectivePresent != null ? s.effectivePresent : s.present);
  }
  function srcBadge(src, isStrict) {
    if (!src) return '<span class="av3-pill p-na">应到未导入</span>';
    var lb = SRC_LABELS[src] || src;
    var cls = (isStrict || src === 'enrollment' || src === 'jwxskb_xh' || src === 'syyjsxskb_xh' || src === 'manual' || src === 'roster_csv') ? 'p-ok' : 'p-blue';
    return '<span class="av3-pill ' + cls + '">' + esc(lb) + '</span>';
  }

  /* ---------------- 工具 ---------------- */
  function $(s, r) { return (r || ROOT || document).querySelector(s); }
  function $$(s, r) { return Array.prototype.slice.call((r || ROOT || document).querySelectorAll(s)); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function pct(r, d) { return r == null ? '—' : (r * 100).toFixed(d == null ? 1 : d) + '%'; }
  function fmt(n) { return (n == null ? 0 : n).toLocaleString('zh-CN'); }
  function band(r) { return r == null ? 'na' : r < 0.6 ? 1 : r < 0.7 ? 2 : r < 0.8 ? 3 : r < 0.9 ? 4 : 5; }
  function fill(r) { return { na: 'var(--na)', 1: 'var(--r1)', 2: 'var(--r2)', 3: 'var(--r3)', 4: 'var(--r4)', 5: 'var(--r5)' }[band(r)]; }
  function txtOn(r) { var b = band(r); return (b === 1 || b === 5) ? '#fff' : '#0c2333'; }
  function qs(obj) {
    var p = [];
    Object.keys(obj || {}).forEach(function (k) {
      if (obj[k] !== '' && obj[k] != null) p.push(encodeURIComponent(k) + '=' + encodeURIComponent(obj[k]));
    });
    return p.length ? '?' + p.join('&') : '';
  }

  function api(path, params) {
    var url = API + '/' + path + qs(params);
    return (window.fetchWithLogin || fetch)(url, { cache: 'no-store' }).then(function (r) {
      return r.json().catch(function () { return { ok: false, error: 'HTTP ' + r.status }; })
        .then(function (j) { if (!j.ok && !j.error) j.error = 'HTTP ' + r.status; return j; });
    }).catch(function (e) { return { ok: false, error: String(e && e.message || e) }; });
  }

  function postJson(url, body) {
    return (window.fetchWithLogin || fetch)(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {})
    }).then(function (r) {
      return r.json().catch(function () { return { ok: false, error: 'HTTP ' + r.status }; })
        .then(function (j) {
          if (!j.ok && !j.error) j.error = 'HTTP ' + r.status;
          return j;
        });
    }).catch(function (e) { return { ok: false, error: String(e && e.message || e) }; });
  }

  function cached(key, path, params) {
    if (CACHE[key]) return Promise.resolve(CACHE[key]);
    return api(path, params).then(function (j) { if (j.ok) CACHE[key] = j; return j; });
  }

  /* ---------------- 骨架 ---------------- */
  function shell() {
    return '<div class="av3">'
      + '<div class="av3-subnav">'
      + '<a data-nav="school">全校出勤</a>'
      + '<a data-nav="today">今日（督导）</a>'
      + '<a data-nav="denom">分母与容量设置</a>'
      + '<a data-nav="quality">数据质量与算法</a>'
      + '<span class="sp" id="av3AsOf"></span></div>'
      + '<div class="av3-funnel">'
      + '<span class="step"><b>1</b>每节课抓拍3帧</span><span class="arr">→</span>'
      + '<span class="step"><b>2</b>双尺度人头识别</span><span class="arr">→</span>'
      + '<span class="step"><b>3</b>单节课人数/缺勤</span><span class="arr">→</span>'
      + '<span class="step"><b>4</b>课程(周/月/学期)</span><span class="arr">→</span>'
      + '<span class="step"><b>5</b>学院对比</span><span class="arr">→</span>'
      + '<span class="step"><b>6</b>全校出勤率</span>'
      + '<a class="ext" href="#/engagement">延伸：听课状态分析（抬头/记笔记/分心姿态）→</a>'
      + '</div>'
      + '<div id="av3Body"><div class="av3-loading">加载中…</div></div>'
      + '</div>'
      + '<div id="av3DrawerHost"></div>';
  }

  function setNav() {
    var key = S.view === 'college' || S.view === 'course' ? 'school' : S.view;
    $$('.av3-subnav a').forEach(function (a) { a.classList.toggle('on', a.dataset.nav === key); });
  }

  function bar(crumbs, extraRight) {
    var segs = Object.keys(GRAINS).map(function (k) {
      return '<span data-grain="' + k + '" class="' + (S.grain === k ? 'on' : '') + '">' + GRAINS[k] + '</span>';
    }).join('');
    var dsegs = Object.keys(DENOMS).map(function (k) {
      return '<span data-denom="' + k + '" class="' + (S.denom === k ? 'on' : '') + '">' + DENOMS[k] + '</span>';
    }).join('');
    return '<div class="av3-bar"><div class="av3-crumb">' + crumbs + '</div>'
      + (extraRight || '')
      + '<div class="av3-seg" title="分母口径切换：当教务应到人数尚未导入时，智能基线自动按课程历史峰值与教室容量推算参考出勤率与缺勤人数">' + dsegs + '</div>'
      + '<div class="av3-seg">' + segs + '</div>'
      + '<span class="av3-basis" id="av3Basis">口径：Σ实到 ÷ Σ应到</span></div>';
  }

  function basisHtml(b, ov) {
    if (!b) return '口径：Σ实到 ÷ Σ应到';
    var isEst = S.denom === 'auto' && ov && ov.rate == null && ov.estRate != null;
    return '口径：<b>' + (isEst ? 'Σ实到 ÷ Σ智能基线（峰值/容量推算）' : esc((b.formula || '').replace('sum_present/sum_expected', 'Σ实到 ÷ Σ应到'))) + '</b>'
      + ' · 计入 <b class="num">' + (isEst ? (ov.estSessions || b.sessionsTotal || 0) : (b.sessionsCounted || 0)) + '</b>/' + (b.sessionsTotal || 0) + ' 课次'
      + (b.noExpected ? ' · 教务未导入 <b class="num">' + b.noExpected + '</b>' : '')
      + (b.failed ? ' · 采集失败 <b class="num">' + b.failed + '</b>' : '');
  }

  function legend() {
    return '<div class="av3-legend">' + (S.denom === 'auto' ? '出勤/达峰率' : '出勤率')
      + '<span><i style="background:var(--r1)"></i>&lt;60%</span>'
      + '<span><i style="background:var(--r2)"></i>60–70%</span>'
      + '<span><i style="background:var(--r3)"></i>70–80%</span>'
      + '<span><i style="background:var(--r4)"></i>80–90%</span>'
      + '<span><i style="background:var(--r5)"></i>≥90%</span>'
      + '<span><i style="background:var(--na);border:1px solid #d5dee8"></i>无数据 / 应到未导入</span></div>';
  }

  /* ---------------- 全校 ---------------- */
  function renderSchool() {
    setNav();
    var crumbs = '<span>全校出勤（' + GRAINS[S.grain] + '）</span>';
    $('#av3Body').innerHTML = bar(crumbs) + '<div class="av3-loading">加载中…</div>';
    Promise.all([
      cached('ov|' + S.grain, 'overview', { grain: S.grain }),
      cached('cols|' + S.grain, 'colleges', { grain: S.grain })
    ]).then(function (res) {
      var ov = res[0], cols = res[1];
      if (!ov.ok) return renderError(ov.error);
      var useR = hasRate(cols);
      var body = bar(crumbs)
        + heroSchool(ov)
        + '<div class="av3-grid" style="grid-template-columns:1fr 1fr;margin-bottom:14px">'
        + '<div class="av3-card"><h3>学院出勤率对比</h3><p class="hint">'
        + (useR ? '按出勤率排序，虚线为全校水平；点击学院下钻查看院内各课程对比'
          : '当前为严格教务口径且应到未导入，按「Σ实到人次」排序；可切换右上角「智能基线估算」查看推算出勤率')
        + '</p>' + chartColleges(cols, ov) + '</div>'
        + '<div class="av3-card"><h3>全校出勤率 · 教学周趋势</h3><p class="hint">'
        + '折线＝全校出勤率；浅蓝带＝课程出勤率的中间 50%（P25–P75）；纵轴 60%–100%'
        + '</p>' + chartTrend(ov.trend) + '</div></div>'
        + '<div class="av3-grid" style="grid-template-columns:1.6fr 1fr">'
        + '<div class="av3-card"><div style="display:flex;justify-content:space-between;align-items:flex-start;gap:14px">'
        + '<div><h3>学院 × 教学周</h3><p class="hint">'
        + (useR ? '每格为该学院当周出勤率（%），点击学院名称下钻到该院课程' : '每格为该学院当周 Σ实到人次（严格口径下应到未导入）')
        + '</p></div>' + legend() + '</div>' + heatColleges(cols) + '</div>'
        + '<div class="av3-card"><h3>各学院课次与缺勤概览</h3><p class="hint">点进学院查看院内各门课程周/月/学期汇总</p>'
        + listColleges(cols) + '</div></div>';
      $('#av3Body').innerHTML = body;
      $('#av3Basis').innerHTML = basisHtml(ov.basis, ov);
      var asOf = (ov.basis && ov.basis.asOf) || '';
      $('#av3AsOf').textContent = asOf ? '数据截至 ' + asOf : '';
      bindCommon();
    });
  }

  function hasRate(payload) {
    if (!payload) return false;
    if (effRate(payload) != null) return true;
    var items = payload.items || payload.courses || [];
    return items.some(function (x) { return effRate(x) != null; });
  }

  function heroSchool(ov) {
    var r = effRate(ov);
    var isEst = S.denom === 'auto' && ov.rate == null && ov.estRate != null;
    var pSum = isEst ? (ov.estPresentSum || ov.presentSumAll) : (ov.rate != null ? ov.presentSum : ov.presentSumAll);
    var eSum = isEst ? ov.estExpectedSum : ov.expectedSum;
    var absSum = isEst ? ov.estAbsentSum : Math.max(0, (ov.expectedSum || 0) - (ov.presentSum || 0));
    var b80 = isEst ? ov.estBelow80 : ov.below80;
    var b60 = isEst ? ov.estBelow60 : ov.below60;
    var cards = [
      '<div class="av3-card" style="grid-column:span 1"><div class="av3-lab">全校出勤率（' + GRAINS[S.grain] + '）'
      + (isEst ? ' <span class="av3-pill p-blue">智能基线推算</span>' : (ov.rate != null ? ' <span class="av3-pill p-ok">教务应到</span>' : '')) + '</div>'
      + (r == null
        ? '<div class="av3-big num">' + fmt(ov.presentSumAll) + '<small> 人次</small></div>'
        : '<div class="av3-big num">' + (r * 100).toFixed(1) + '<small>%</small></div>')
      + '<div class="av3-foot">'
      + (r == null
        ? '<span class="av3-pill p-na">应到未导入</span> 当前显示实到总人次 · <a data-nav="denom" style="color:var(--blue);cursor:pointer">去导入或生成分母 →</a>'
        : '实到 <b class="num">' + fmt(pSum) + '</b> ÷ ' + (isEst ? '基准' : '应到') + ' <b class="num">' + fmt(eSum) + '</b> 人次 · 累计缺勤 <b class="num" style="color:var(--bad)">' + fmt(absSum) + '</b> 人次')
      + '<br>' + fmt(ov.sessionsAll) + ' 个课次 · ' + (ov.courses || 0) + ' 门课 · ' + (ov.colleges || 0) + ' 个学院</div></div>',
      '<div class="av3-card"><div class="av3-lab">需关注课程（&lt;80%）</div>'
      + '<div class="av3-mid num" style="color:' + (r == null ? 'var(--sub)' : 'var(--warn)') + '">' + (r == null ? '—' : b80) + '</div>'
      + '<div class="av3-foot">' + (r == null ? '切换「智能基线估算」或导入名单后可自动筛出低出勤课'
        : '其中严重预警（&lt;60%）<b class="num" style="color:var(--bad)">' + b60 + '</b> 门') + '</div></div>',
      '<div class="av3-card"><div class="av3-lab">采集成功率</div>'
      + '<div class="av3-mid num">' + pct(ov.basis && ov.basis.collectionRate) + '</div>'
      + '<div class="av3-foot">' + (ov.basis ? ov.basis.failed : 0) + ' 个课次采集失败，未计入出勤率</div></div>',
      '<div class="av3-card"><div class="av3-lab">应到分母覆盖状态</div>'
      + '<div class="av3-mid num" style="color:' + ((ov.basis && ov.basis.noExpected) ? 'var(--blue)' : 'var(--ok)') + '">'
      + (ov.basis && ov.basis.noExpected ? (isEst ? '基线已兜底' : ov.basis.noExpected + ' 待导入') : '100% 已导入') + '</div>'
      + '<div class="av3-foot">' + (ov.basis && ov.basis.noExpected
        ? '教务名单未导入 <b class="num">' + ov.basis.noExpected + '</b> 课次 · <a data-nav="denom" style="color:var(--blue);cursor:pointer">管理分母与容量 →</a>'
        : '全部课次均已具备应到人数分母') + '</div></div>'
    ];
    return '<div class="av3-hero">' + cards.join('') + '</div>';
  }

  function chartColleges(cols, ov) {
    var items = (cols.items || []).slice();
    if (!items.length) return '<div class="av3-empty"><b>还没有学院数据</b>课次里没有学院字段，或还没采到</div>';
    var useRate = hasRate(cols);
    items.sort(function (a, b) {
      if (useRate) return (effRate(b) || 0) - (effRate(a) || 0);
      return (b.present || 0) - (a.present || 0);
    });
    var W = 860, rowH = 30, PT = 20, H = items.length * rowH + 34;
    var x0 = 200, x1 = W - 150;
    var vals = items.map(function (x) { return useRate ? (effRate(x) || 0) : (x.present || 0); });
    var maxV = useRate ? 1 : Math.max.apply(null, vals.concat([1]));
    var xs = function (v) { return x0 + (useRate ? Math.max(0, (v - 0.5) / 0.5) : v / maxV * 0.98) * (x1 - x0); };
    var ticks = useRate ? [0.5, 0.6, 0.7, 0.8, 0.9, 1] : [0, maxV * 0.25, maxV * 0.5, maxV * 0.75, maxV];
    var svg = '<svg width="100%" viewBox="0 0 ' + W + ' ' + H + '" style="display:block">';
    ticks.forEach(function (t) {
      var x = xs(t);
      svg += '<line x1="' + x.toFixed(1) + '" x2="' + x.toFixed(1) + '" y1="' + PT + '" y2="' + (H - 24) + '" stroke="#eef2f6"/>'
        + '<text x="' + x.toFixed(1) + '" y="' + (H - 8) + '" text-anchor="middle" fill="#8796a5" font-size="10">'
        + (useRate ? Math.round(t * 100) + '%' : Math.round(t)) + '</text>';
    });
    items.forEach(function (it, i) {
      var y = PT + i * rowH + 4;
      var rVal = effRate(it);
      var v = useRate ? (rVal || 0) : (it.present || 0);
      var w = Math.max(2, xs(v) - x0);
      svg += '<g style="cursor:pointer" data-college="' + esc(it.college) + '">'
        + '<text x="' + (x0 - 10) + '" y="' + (y + 16) + '" text-anchor="end" fill="#0c2333" font-size="11.5">' + esc(short(it.college, 12)) + '</text>'
        + '<rect x="' + x0 + '" y="' + (y + 3) + '" width="' + w.toFixed(1) + '" height="17" rx="3" fill="' + (useRate ? fill(rVal) : '#9cc3e6') + '"/>'
        + '<text x="' + (x0 + w + 7) + '" y="' + (y + 16) + '" fill="#0c2333" font-size="11" font-family="ui-monospace,Menlo,monospace">'
        + (useRate ? pct(rVal) : fmt(it.present)) + '</text>'
        + '<text x="' + (W - 6) + '" y="' + (y + 16) + '" text-anchor="end" fill="#8796a5" font-size="10">' + it.sessions + ' 课次</text></g>';
    });
    var ovRate = effRate(ov);
    if (useRate && ovRate != null) {
      var xr = xs(ovRate);
      svg += '<line x1="' + xr.toFixed(1) + '" x2="' + xr.toFixed(1) + '" y1="' + (PT - 6) + '" y2="' + (H - 24) + '" stroke="#0c2333" stroke-dasharray="4 3"/>'
        + '<text x="' + xr.toFixed(1) + '" y="' + (PT - 9) + '" text-anchor="middle" fill="#0c2333" font-size="10.5" font-weight="600">全校 ' + pct(ovRate) + '</text>';
    }
    svg += '</svg>';
    return svg;
  }

  function chartTrend(trend) {
    if (!trend || !trend.length) {
      return '<div class="av3-empty"><b>还没有可画的趋势</b>当前时间粒度下暂无课次记录</div>';
    }
    var W = 860, H = 260, L = 44, R = 16, T = 20, B = 34;
    var iw = W - L - R, ih = H - T - B;
    var n = trend.length;
    var x = function (i) { return L + (n <= 1 ? iw / 2 : iw * i / (n - 1)); };
    var useRate = trend.some(function (p) { return effRate(p) != null; });
    var y;
    var g = '';
    if (useRate) {
      y = function (r) { return T + ih * (1 - (Math.max(0.6, Math.min(1, r)) - 0.6) / 0.4); };
      [0.6, 0.7, 0.8, 0.9, 1].forEach(function (t) {
        g += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + y(t).toFixed(1) + '" y2="' + y(t).toFixed(1) + '" stroke="' + (t === 0.8 ? '#e5c97a' : '#eef2f6') + '"' + (t === 0.8 ? ' stroke-dasharray="4 3"' : '') + '/>'
          + '<text x="' + (L - 7) + '" y="' + (y(t) + 3.5).toFixed(1) + '" text-anchor="end" fill="#8796a5" font-size="10">' + Math.round(t * 100) + '%</text>';
      });
      // 画 P25–P75 四分位带
      var bandPtsTop = [], bandPtsBot = [];
      trend.forEach(function (p, i) {
        var p75 = S.denom === 'strict' ? p.p75 : (p.p75 != null ? p.p75 : p.estP75);
        var p25 = S.denom === 'strict' ? p.p25 : (p.p25 != null ? p.p25 : p.estP25);
        if (p75 != null && p25 != null) {
          bandPtsTop.push(x(i).toFixed(1) + ',' + y(p75).toFixed(1));
          bandPtsBot.unshift(x(i).toFixed(1) + ',' + y(p25).toFixed(1));
        }
      });
      if (bandPtsTop.length >= 2) {
        g += '<polygon points="' + bandPtsTop.concat(bandPtsBot).join(' ') + '" fill="rgba(26,111,181,0.12)"/>';
      }
    } else {
      var maxP = Math.max.apply(null, trend.map(function (p) { return p.present || 0; }).concat([1]));
      y = function (v) { return T + ih * (1 - v / (maxP * 1.1)); };
      for (var k = 0; k <= 4; k++) {
        var vv = maxP * 1.1 * k / 4;
        g += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + y(vv).toFixed(1) + '" y2="' + y(vv).toFixed(1) + '" stroke="#eef2f6"/>'
          + '<text x="' + (L - 7) + '" y="' + (y(vv) + 3.5).toFixed(1) + '" text-anchor="end" fill="#8796a5" font-size="10">' + Math.round(vv) + '</text>';
      }
      g += '<text x="' + (L + 6) + '" y="' + (T + 9) + '" fill="#8796a5" font-size="10">实到人次（严格口径下应到未导入）</text>';
    }
    var d = '', started = false;
    trend.forEach(function (p, i) {
      var v = useRate ? effRate(p) : p.present;
      if (v == null) { started = false; return; }
      d += (started ? 'L' : 'M') + x(i).toFixed(1) + ' ' + y(v).toFixed(1);
      started = true;
    });
    if (d) g += '<path d="' + d + '" fill="none" stroke="#1a6fb5" stroke-width="2.2"/>';
    trend.forEach(function (p, i) {
      var v = useRate ? effRate(p) : p.present;
      if (v != null) {
        g += '<circle cx="' + x(i).toFixed(1) + '" cy="' + y(v).toFixed(1) + '" r="3.5" fill="#fff" stroke="#1a6fb5" stroke-width="2"/>'
          + '<title>第' + p.week + '周 · ' + (useRate ? pct(v) + '（实到 ' + fmt(p.present) + ' 人次）' : (p.present + ' 人次')) + ' · ' + p.sessions + ' 个课次</title>';
      }
    });
    trend.forEach(function (p, i) {
      g += '<text x="' + x(i).toFixed(1) + '" y="' + (H - 14) + '" text-anchor="middle" fill="#5b6b7a" font-size="10">第' + p.week + '周</text>';
    });
    return '<svg width="100%" viewBox="0 0 ' + W + ' ' + H + '" style="display:block">' + g + '</svg>';
  }

  function heatColleges(cols) {
    var items = cols.items || [];
    if (!items.length) return '<div class="av3-empty">暂无数据</div>';
    var weeks = {};
    items.forEach(function (it) { (it.trend || []).forEach(function (t) { weeks[t.week] = 1; }); });
    var ws = Object.keys(weeks).map(Number).sort(function (a, b) { return a - b; });
    if (!ws.length) return '<div class="av3-empty">暂无按周数据</div>';
    var useRate = hasRate(cols);
    var W = 900, left = 190, cell = (W - left - 10) / ws.length, H = 24 + items.length * 26;
    var svg = '<svg width="100%" viewBox="0 0 ' + W + ' ' + H + '" style="display:block">';
    ws.forEach(function (w, i) {
      svg += '<text x="' + (left + (i + 0.5) * cell) + '" y="14" text-anchor="middle" fill="#5b6b7a" font-size="10">第' + w + '周</text>';
    });
    items.forEach(function (it, r) {
      var y = 20 + r * 26;
      svg += '<text x="' + (left - 8) + '" y="' + (y + 16) + '" text-anchor="end" fill="#0c2333" font-size="11" style="cursor:pointer" data-college="' + esc(it.college) + '">' + esc(short(it.college, 12)) + '</text>';
      ws.forEach(function (w, i) {
        var t = (it.trend || []).filter(function (x) { return x.week === w; })[0];
        var v = t ? effRate(t) : null;
        var bg = useRate ? fill(v) : (t ? '#9cc3e6' : '#f7f9fb');
        svg += '<rect x="' + (left + i * cell + 1.5) + '" y="' + y + '" width="' + (cell - 3) + '" height="22" rx="4" fill="' + bg + '"/>';
        if (useRate && v != null) {
          svg += '<text x="' + (left + (i + 0.5) * cell) + '" y="' + (y + 15) + '" text-anchor="middle" fill="' + txtOn(v) + '" font-size="10" font-family="ui-monospace,Menlo,monospace">' + (v * 100).toFixed(1) + '%</text>';
        } else if (!useRate && t) {
          svg += '<text x="' + (left + (i + 0.5) * cell) + '" y="' + (y + 15) + '" text-anchor="middle" fill="#0c2333" font-size="10" font-family="ui-monospace,Menlo,monospace">' + fmt(t.present || 0) + '</text>';
        }
      });
    });
    return svg + '</svg>';
  }

  function listColleges(cols) {
    var items = (cols.items || []).slice().sort(function (a, b) { return b.sessions - a.sessions; });
    if (!items.length) return '<div class="av3-empty">暂无数据</div>';
    return '<div class="av3-list">' + items.map(function (it) {
      var r = effRate(it);
      var abs = S.denom === 'auto' && it.estAbsent != null ? ' · 缺勤 ' + fmt(it.estAbsent) + ' 人次' : '';
      return '<div class="av3-row" style="grid-template-columns:1fr 84px 70px" data-college="' + esc(it.college) + '">'
        + '<div><div class="av3-name">' + esc(it.college) + '</div>'
        + '<div class="av3-sub">' + it.courses + ' 门课 · 实到 ' + fmt(it.present) + ' 人次' + abs + '</div></div>'
        + '<div class="num" style="text-align:right;font-weight:600">'
        + (r == null ? '<span class="av3-pill p-na">未导入</span>' : '<span class="av3-pill ' + (r < 0.6 ? 'p-bad' : r < 0.8 ? 'p-warn' : 'p-ok') + '">' + pct(r) + '</span>') + '</div>'
        + '<div class="av3-sub" style="text-align:right">' + it.sessions + ' 课次</div></div>';
    }).join('') + '</div>';
  }

  /* ---------------- 学院 ---------------- */
  function renderCollege(name) {
    setNav();
    var crumbs = '<a data-nav="school">全校出勤</a><i>›</i><span>' + esc(name) + '（' + GRAINS[S.grain] + '）</span>';
    var searchBox = '<input class="av3-input" id="av3CourseFilter" placeholder="搜索课程 / 任课教师 / 教室…" value="' + esc(S.courseFilter || '') + '">';
    $('#av3Body').innerHTML = bar(crumbs, searchBox) + '<div class="av3-loading">加载中…</div>';
    cached('col|' + name + '|' + S.grain, 'college', { name: name, grain: S.grain }).then(function (j) {
      if (!j.ok) return renderError(j.error);
      var allCs = j.courses || [];
      var kw = (S.courseFilter || '').trim().toLowerCase();
      var cs = kw ? allCs.filter(function (c) {
        return String(c.course || '').toLowerCase().indexOf(kw) >= 0
          || String(c.teacher || '').toLowerCase().indexOf(kw) >= 0
          || String(c.room || '').toLowerCase().indexOf(kw) >= 0;
      }) : allCs;
      var sumPresent = allCs.reduce(function (a, x) { return a + (x.present || 0); }, 0);
      var r = effRate(j);
      var isEst = S.denom === 'auto' && j.rate == null && j.estRate != null;
      var b80 = isEst ? j.estBelow80 : j.below80;
      var body = bar(crumbs, searchBox)
        + '<div class="av3-hero" style="grid-template-columns:1.3fr 1fr 1fr">'
        + '<div class="av3-card"><div class="av3-lab">学院出勤率' + (isEst ? ' <span class="av3-pill p-blue">智能基线</span>' : '') + '</div>'
        + (r == null
          ? '<div class="av3-big num">' + fmt(sumPresent) + '<small> 人次</small></div>'
            + '<div class="av3-foot"><span class="av3-pill p-na">应到未导入</span> 严格口径下只展示实到人次</div>'
          : '<div class="av3-big num">' + (r * 100).toFixed(1) + '<small>%</small></div>'
            + '<div class="av3-foot">实到 <b class="num">' + fmt(j.estPresent || sumPresent) + '</b> ÷ ' + (isEst ? '基准' : '应到') + ' <b class="num">' + fmt(j.estExpected || 0) + '</b> 人次'
            + (j.estAbsent != null ? ' · 累计缺勤 <b class="num" style="color:var(--bad)">' + fmt(j.estAbsent) + '</b> 人次' : '') + '</div>')
        + '</div>'
        + '<div class="av3-card"><div class="av3-lab">需关注课程（&lt;80%）</div><div class="av3-mid num" style="color:var(--warn)">'
        + (r == null ? '—' : b80) + '</div><div class="av3-foot">共 ' + allCs.length + ' 门课（当前显示 ' + cs.length + ' 门）</div></div>'
        + '<div class="av3-card"><div class="av3-lab">课次 / 采集失败</div><div class="av3-mid num">'
        + allCs.reduce(function (a, x) { return a + (x.sessions || 0); }, 0) + ' <span style="font-size:15px;color:var(--sub)">/ '
        + allCs.reduce(function (a, x) { return a + (x.failed || 0); }, 0) + '</span></div>'
        + '<div class="av3-foot">失败课次不进分母，但看得见</div></div></div>'
        + '<div class="av3-card" style="margin-bottom:14px"><div style="display:flex;justify-content:space-between;align-items:flex-start;gap:14px">'
        + '<div><h3>院内课程对比 · 课程 × 教学周</h3><p class="hint">每行一门课（教学班）；显示应到/基准人数、累计缺勤与出勤率；点行进入单门课程逐次课明细</p></div>' + legend() + '</div>'
        + heatCourses(cs) + '</div>';
      $('#av3Body').innerHTML = body;
      $('#av3Basis').innerHTML = basisHtml(j.basis, j);
      bindCommon();
      var inp = $('#av3CourseFilter');
      if (inp) {
        inp.focus();
        inp.setSelectionRange(inp.value.length, inp.value.length);
        inp.oninput = function () {
          S.courseFilter = inp.value;
          renderCollege(name);
        };
      }
    });
  }

  function heatCourses(cs) {
    if (!cs.length) return '<div class="av3-empty">没有匹配的课程记录</div>';
    var weeks = {};
    cs.forEach(function (c) { (c.weekly || []).forEach(function (w) { weeks[w.week] = 1; }); });
    var ws = Object.keys(weeks).map(Number).sort(function (a, b) { return a - b; });
    if (!ws.length) return '<div class="av3-empty">暂无按周数据</div>';
    var useRate = cs.some(function (c) { return effRate(c) != null; });
    var W = 1180, left = 470, right = 90, cell = (W - left - right) / ws.length, H = 30 + cs.length * 32;
    var svg = '<svg width="100%" viewBox="0 0 ' + W + ' ' + H + '" style="display:block">';
    svg += '<text x="6" y="16" fill="#8796a5" font-size="10">课程 · 任课教师 · 教室</text>'
      + '<text x="275" y="16" fill="#8796a5" font-size="10">应到/基准</text>'
      + '<text x="340" y="16" fill="#8796a5" font-size="10">累计缺勤</text>'
      + '<text x="405" y="16" fill="#8796a5" font-size="10">出勤率</text>';
    ws.forEach(function (w, i) {
      svg += '<text x="' + (left + (i + 0.5) * cell) + '" y="16" text-anchor="middle" fill="#5b6b7a" font-size="10">第' + w + '周</text>';
    });
    svg += '<text x="' + (W - 6) + '" y="16" text-anchor="end" fill="#8796a5" font-size="10">课次</text>';
    cs.forEach(function (c, r) {
      var y = 24 + r * 32;
      var cr = effRate(c);
      var ce = effExp(c);
      var cAbs = S.denom === 'auto' ? c.estAbsent : (c.expected ? Math.max(0, c.expected - (c.present || 0)) : null);
      svg += '<g style="cursor:pointer" data-course="' + esc(c.jxbjh) + '">'
        + '<rect x="0" y="' + (y - 2) + '" width="' + W + '" height="30" fill="' + (r % 2 ? '#fbfcfe' : '#fff') + '"/>'
        + '<text x="6" y="' + (y + 12) + '" fill="#0c2333" font-size="11.5">' + esc(short(c.course || '（无课程名）', 20)) + '</text>'
        + '<text x="6" y="' + (y + 25) + '" fill="#8796a5" font-size="10">' + esc((c.teacher || '—') + ' · ' + (c.room || '')) + '</text>'
        + '<text x="275" y="' + (y + 18) + '" fill="#0c2333" font-size="11" font-family="ui-monospace,Menlo,monospace">' + (ce == null ? '—' : ce + (c.expected == null && S.denom === 'auto' ? '*' : '')) + '</text>'
        + '<text x="340" y="' + (y + 18) + '" fill="' + (cAbs ? '#a5342f' : '#8796a5') + '" font-size="11" font-family="ui-monospace,Menlo,monospace">' + (cAbs == null ? '—' : cAbs + '人') + '</text>'
        + '<text x="405" y="' + (y + 18) + '" fill="' + (cr == null ? '#8796a5' : (cr < 0.8 ? '#a5342f' : '#0c2333')) + '" font-size="11" font-weight="600" font-family="ui-monospace,Menlo,monospace">' + (cr == null ? '未导入' : pct(cr)) + '</text>';
      ws.forEach(function (w, i) {
        var t = (c.weekly || []).filter(function (x) { return x.week === w; })[0];
        var v = t ? effRate(t) : null;
        var bg = useRate ? (t ? fill(v) : '#f7f9fb') : (t ? '#9cc3e6' : '#f7f9fb');
        svg += '<rect x="' + (left + i * cell + 1.5) + '" y="' + y + '" width="' + (cell - 3) + '" height="24" rx="4" fill="' + bg + '"/>';
        if (useRate && v != null) {
          svg += '<text x="' + (left + (i + 0.5) * cell) + '" y="' + (y + 16) + '" text-anchor="middle" fill="' + txtOn(v) + '" font-size="10" font-family="ui-monospace,Menlo,monospace">' + Math.round(v * 100) + '%</text>';
        } else if (!useRate && t) {
          svg += '<text x="' + (left + (i + 0.5) * cell) + '" y="' + (y + 16) + '" text-anchor="middle" fill="#0c2333" font-size="10" font-family="ui-monospace,Menlo,monospace">' + fmt(t.present || 0) + '</text>';
        }
      });
      svg += '<text x="' + (W - 6) + '" y="' + (y + 18) + '" text-anchor="end" fill="#5b6b7a" font-size="10.5" font-family="ui-monospace,Menlo,monospace">' + c.sessions + '</text></g>';
    });
    return svg + '</svg>';
  }

  /* ---------------- 课程 ---------------- */
  function renderCourse(jx) {
    setNav();
    var crumbs = '<a data-nav="school">全校出勤</a><i>›</i><span>' + esc(jx.slice(0, 8)) + '…</span>';
    $('#av3Body').innerHTML = bar(crumbs) + '<div class="av3-loading">加载中…</div>';
    cached('course|' + jx, 'course', { jxbjh: jx }).then(function (j) {
      if (!j.ok) return renderError(j.error);
      var ss = j.sessions || [];
      var r = effRate(j);
      var refExp = effExp(j);
      var isEst = S.denom === 'auto' && j.rate == null && j.estRate != null;
      var crumbs2 = '<a data-nav="school">全校出勤</a><i>›</i><a data-college="' + esc(j.college || '') + '">' + esc(short(j.college || '学院', 12)) + '</a><i>›</i><span>' + esc(j.course || '课程') + '</span>';
      var editBtn = '<span class="av3-btn pri" id="av3EditCourseExp" style="padding:4px 10px;font-size:12px">设置本课应到人数</span>';
      var body = bar(crumbs2, editBtn)
        + '<div class="av3-hero" style="grid-template-columns:1.6fr 1.1fr 1fr 1fr">'
        + '<div class="av3-card"><div class="av3-lab">课程 · 教学班</div><div style="font-size:19px;font-weight:600;margin-top:2px">' + esc(j.course || '（无课程名）') + '</div>'
        + '<div class="av3-foot">' + esc(j.teacher || '—') + ' · ' + esc(j.college || '—') + ' · ' + esc(j.room || '')
        + (j.seatCap ? '（座位容量 ' + j.seatCap + '）' : '') + '</div></div>'
        + '<div class="av3-card"><div class="av3-lab">课程累计出勤率 ' + srcBadge(j.expected ? 'enrollment' : j.estSource, !!j.expected) + '</div>'
        + '<div class="' + (r == null ? 'av3-mid num" style="color:var(--sub)' : 'av3-mid num') + '">' + (r == null ? '—' : pct(r)) + '</div>'
        + '<div class="av3-foot">'
        + (r == null ? '严格口径下应到未导入'
          : '实到 <b class="num">' + fmt(isEst ? j.estPresent : j.present) + '</b> ÷ ' + (isEst ? '基准' : '应到') + ' <b class="num">' + fmt(isEst ? j.estExpectedSum : j.expected) + '</b> 人次'
            + (j.estAbsent != null ? ' · 累计缺勤 <b class="num" style="color:var(--bad)">' + fmt(j.estAbsent) + '</b> 人次' : ''))
        + '</div></div>'
        + '<div class="av3-card"><div class="av3-lab">单次课应到/基准</div><div class="av3-mid num">' + (refExp == null ? '—' : refExp + ' <small style="font-size:14px;font-weight:500">人</small>') + '</div>'
        + '<div class="av3-foot">历史实到区间：' + (j.minPresent == null ? '—' : j.minPresent + ' ~ ' + j.maxPresent + ' 人') + '（共 ' + ss.length + ' 课次）</div></div>'
        + '<div class="av3-card"><div class="av3-lab">异常标记</div><div class="av3-mid num">'
        + ss.filter(function (s) { return (s.flags || []).length; }).length + '</div>'
        + '<div class="av3-foot">人数波动 / 计数不稳定的课次数</div></div></div>'
        + '<div class="av3-grid" style="grid-template-columns:1.55fr 1.05fr">'
        + '<div class="av3-card"><h3>每次课的实到人数与缺勤对比</h3><p class="hint">柱＝实到人数（含人工修正后数值）；虚线＝应到/基准人数；点击柱子查看当次课抓拍证据图</p>'
        + barsCourse(ss, refExp, j.expected != null) + legend() + '</div>'
        + '<div class="av3-card"><h3>单节课人数与缺勤明细</h3><p class="hint">显示每节课「缺勤 N 人 / M 人」；点击任意行打开证据图与三次计数抽屉</p>' + listSessions(ss) + '</div></div>';
      $('#av3Body').innerHTML = body;
      $('#av3Basis').innerHTML = basisHtml(j.basis, j);
      bindCommon();
      var eb = $('#av3EditCourseExp');
      if (eb) eb.onclick = function () { promptCourseEnrollment(j.jxbjh, j.course, j.expected || j.estExpected || ''); };
    });
  }

  function barsCourse(ss, exp, isStrict) {
    if (!ss.length) return '<div class="av3-empty">没有课次</div>';
    var W = 900, H = 280, L = 44, B = 46, T = 16, R = 16;
    var n = ss.length, bw = Math.min(34, (W - L - R) / n - 6);
    var maxV = Math.max.apply(null, ss.map(function (s) { return effPresent(s) || 0; }).concat([exp || 0, 10]));
    var y = function (v) { return H - B - (v / maxV) * (H - T - B); };
    var g = '';
    for (var k = 0; k <= 4; k++) {
      var v = maxV * k / 4;
      g += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + y(v).toFixed(1) + '" y2="' + y(v).toFixed(1) + '" stroke="#eef2f6"/>'
        + '<text x="' + (L - 6) + '" y="' + (y(v) + 3.5).toFixed(1) + '" text-anchor="end" fill="#8796a5" font-size="9.5">' + Math.round(v) + '</text>';
    }
    if (exp) {
      g += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + y(exp).toFixed(1) + '" y2="' + y(exp).toFixed(1) + '" stroke="#0c2333" stroke-dasharray="5 4"/>'
        + '<text x="' + (W - R) + '" y="' + (y(exp) - 5).toFixed(1) + '" text-anchor="end" fill="#0c2333" font-size="10">' + (isStrict ? '应到 ' : '基准 ') + exp + ' 人</text>';
    }
    ss.forEach(function (s, i) {
      var x = L + i * ((W - L - R) / n) + ((W - L - R) / n - bw) / 2;
      if (s.status !== 'ok') {
        g += '<rect x="' + x.toFixed(1) + '" y="' + (H - B - 22) + '" width="' + bw.toFixed(1) + '" height="20" rx="3" fill="#fff" stroke="#a5342f" stroke-dasharray="3 2"/>'
          + '<text x="' + (x + bw / 2).toFixed(1) + '" y="' + (H - B - 8) + '" text-anchor="middle" fill="#a5342f" font-size="9.5">失败</text>';
        return;
      }
      var v = effPresent(s) || 0;
      var sr = effRate(s);
      var sExp = effExp(s);
      var abs = sExp != null ? Math.max(0, sExp - v) : null;
      g += '<g style="cursor:pointer" data-session="' + s.id + '">'
        + '<rect x="' + x.toFixed(1) + '" y="' + y(v).toFixed(1) + '" width="' + bw.toFixed(1) + '" height="' + Math.max(1, (H - B) - y(v)).toFixed(1) + '" rx="3" fill="' + (sr != null ? fill(sr) : '#9cc3e6') + '"/>'
        + '<text x="' + (x + bw / 2).toFixed(1) + '" y="' + (y(v) - 4).toFixed(1) + '" text-anchor="middle" fill="#0c2333" font-size="9.5" font-family="ui-monospace,Menlo,monospace">' + v + (s.presentCorrected != null ? '*' : '') + '</text>'
        + '<title>第' + s.week + '周 ' + s.date + ' 第' + s.periodFrom + '-' + s.periodTo + '节 · 实到 ' + v + ' 人'
        + (sExp != null ? ' / ' + sExp + ' 人（缺勤 ' + abs + ' 人 · ' + pct(sr) + '）' : '') + '</title></g>';
      if (i === 0 || ss[i - 1].week !== s.week) {
        g += '<text x="' + (x + bw / 2).toFixed(1) + '" y="' + (H - B + 14) + '" text-anchor="middle" fill="#5b6b7a" font-size="9.5">第' + s.week + '周</text>';
      }
    });
    return '<svg width="100%" viewBox="0 0 ' + W + ' ' + H + '" style="display:block">' + g + '</svg>';
  }

  function listSessions(ss) {
    if (!ss.length) return '<div class="av3-empty">没有课次</div>';
    return '<div class="av3-list">' + ss.slice().reverse().slice(0, 20).map(function (s) {
      var flags = (s.flags || []);
      var v = effPresent(s);
      var sr = effRate(s);
      var sExp = effExp(s);
      var abs = (s.status === 'ok' && v != null && sExp != null) ? Math.max(0, sExp - v) : null;
      return '<div class="av3-row" style="grid-template-columns:1fr 135px 86px" data-session="' + s.id + '">'
        + '<div><div class="av3-name">' + s.date + ' · 第' + s.periodFrom + (s.periodTo !== s.periodFrom ? '–' + s.periodTo : '') + '节'
        + (s.presentCorrected != null ? ' <span class="av3-pill p-blue">已修正</span>' : '') + '</div>'
        + '<div class="av3-sub">' + esc(s.room)
        + (abs != null ? ' · <b style="color:' + (abs > 0 ? 'var(--bad)' : 'var(--ok)') + '">缺勤 ' + abs + ' 人 / ' + sExp + ' 人</b>' : '')
        + (flags.indexOf('fluctuation') >= 0 ? ' · 人数波动' : '') + (flags.indexOf('unstable') >= 0 ? ' · 计数不稳定' : '') + '</div></div>'
        + '<div class="num" style="text-align:right;font-weight:600">实到 ' + (s.status === 'ok' ? (v == null ? '—' : v + ' 人') : '—') + '</div>'
        + '<div style="text-align:right">' + (s.status !== 'ok' ? '<span class="av3-pill p-bad">采集失败</span>'
          : (sr == null ? '<span class="av3-pill p-na">应到未导入</span>' : '<span class="av3-pill ' + (sr < 0.6 ? 'p-bad' : sr < 0.8 ? 'p-warn' : 'p-ok') + '">' + pct(sr) + '</span>')) + '</div></div>';
    }).join('') + '</div>';
  }

  /* ---------------- 今日 ---------------- */
  function renderToday(date) {
    setNav();
    var d = date || S.date;
    var crumbs = '<a data-nav="school">全校出勤</a><i>›</i><span>今日督导矩阵' + (d ? ' · ' + esc(d) : '') + '</span>';
    $('#av3Body').innerHTML = bar(crumbs) + '<div class="av3-loading">加载中…</div>';
    cached('today|' + d, 'today', { date: d }).then(function (j) {
      if (!j.ok) return renderError(j.error);
      S.date = j.date || d;
      var avail = j.availableDates || [];
      var dateSel = '<select class="av3-sel" id="av3DateSel">'
        + avail.map(function (dt) {
          return '<option value="' + esc(dt) + '"' + (dt === j.date ? ' selected' : '') + '>' + esc(dt) + '</option>';
        }).join('')
        + (avail.indexOf(j.date) < 0 ? '<option value="' + esc(j.date) + '" selected>' + esc(j.date) + '</option>' : '')
        + '</select>';
      var periods = j.periods || {};
      var keys = Object.keys(periods).sort(function (a, b) { return Number(a) - Number(b); });
      if (!keys.length) keys = ['1', '2', '3', '4', '5', '6', '7', '8', '9', '10', '11', '12'];
      var isToday = j.date === new Date().toISOString().slice(0, 10);
      var nowH = isToday ? (new Date().getHours() * 60 + new Date().getMinutes()) : 24 * 60;
      var head = '<tr><th class="rn">教室（容量）</th>' + keys.map(function (k) {
        var t = periods[k] || '';
        var m = t ? (Number(t.slice(0, 2)) * 60 + Number(t.slice(3, 5))) : null;
        var future = isToday && m != null && m + 10 > nowH;
        return '<th' + (future ? ' style="opacity:.45"' : '') + '>第' + k + '节<br><span style="color:#a3b0bd">' + esc(t) + '</span></th>';
      }).join('') + '</tr>';
      var allTodayRooms = j.rooms || [];
      var bldOf = function (r) {
        if (r.building) return r.building;
        var m = /^(文渊楼[A-Z]区|教学[一二三四]楼|.*?楼|树蕙堂)/.exec(r.room || '');
        return m ? m[1] : '其他';
      };
      var bldCounts = {};
      allTodayRooms.forEach(function (r) {
        var b = bldOf(r);
        bldCounts[b] = (bldCounts[b] || 0) + 1;
      });
      if (S.todayBld && !bldCounts[S.todayBld]) S.todayBld = '';
      var bldSel = '<select class="av3-sel" id="av3TodayBld">'
        + '<option value="">全部教学楼 (' + allTodayRooms.length + ' 间)</option>'
        + Object.keys(bldCounts).sort().map(function (b) {
          return '<option value="' + esc(b) + '"' + (b === S.todayBld ? ' selected' : '') + '>' + esc(b) + ' (' + bldCounts[b] + ')</option>';
        }).join('') + '</select>';
      var filteredRooms = S.todayBld ? allTodayRooms.filter(function (r) { return bldOf(r) === S.todayBld; }) : allTodayRooms;
      var byBuilding = {};
      filteredRooms.forEach(function (r) {
        var b = bldOf(r);
        (byBuilding[b] = byBuilding[b] || []).push(r);
      });
      var rows = '';
      Object.keys(byBuilding).forEach(function (b) {
        rows += '<tr><td class="bl" colspan="' + (keys.length + 1) + '">' + esc(b) + ' · ' + byBuilding[b].length + ' 间</td></tr>';
        byBuilding[b].forEach(function (r) {
          rows += '<tr><th class="rn">' + esc(r.room) + (r.seatCap ? ' <span style="color:#8796a5;font-size:10px">(' + r.seatCap + ')</span>' : '') + '</th>';
          keys.forEach(function (k) {
            var c = r.cells[k];
            var t = periods[k] || '';
            var mins = t ? (Number(t.slice(0, 2)) * 60 + Number(t.slice(3, 5))) : null;
            var future = isToday && mins != null && mins + 10 > nowH;
            if (!c) { rows += '<td class="' + (future ? 'c-wait' : 'c-none') + '">' + (future ? '' : '·') + '</td>'; return; }
            var clickAttr = c.sessionId ? ' data-session="' + c.sessionId + '" class="clickable"' : '';
            if (c.status !== 'ok') {
              rows += '<td class="c-fail' + (c.sessionId ? ' clickable' : '') + '"' + (c.sessionId ? ' data-session="' + c.sessionId + '"' : '') + ' title="' + esc(c.status) + '">失败</td>';
              return;
            }
            var v = c.present;
            if (c.scheduled === false && v > 0) {
              rows += '<td class="c-free' + (c.sessionId ? ' clickable' : '') + '"' + (c.sessionId ? ' data-session="' + c.sessionId + '"' : '') + ' title="' + esc(r.room) + ' 第' + k + '节 · 无课表在用（自习/调课）· 实到 ' + v + ' 人">' + v + '</td>';
              return;
            }
            var cr = effRate(c);
            var cExp = effExp(c);
            var tip = r.room + ' 第' + k + '节' + (c.course ? ' · ' + c.course + ' (' + (c.teacher || '') + ')' : '')
              + ' · 实到 ' + v + ' 人' + (cExp ? ' / ' + cExp + ' 人（缺勤 ' + Math.max(0, cExp - v) + ' 人 · ' + pct(cr) + '）' : '');
            rows += '<td' + clickAttr + ' style="background:' + (cr != null ? fill(cr) : '#eef2f6') + ';color:' + (cr != null ? txtOn(cr) : '#0c2333') + '" title="' + esc(tip) + '">' + v + '</td>';
          });
          rows += '</tr>';
        });
      });
      var issues = (j.issues || []).slice(0, 14).map(function (it) {
        var pillCls = it.kind === 'fail' ? 'p-bad' : (it.kind === 'free_used' ? 'p-blue' : 'p-warn');
        var pillTxt = it.kind === 'fail' ? '采集异常' : (it.kind === 'free_used' ? '无课在用' : '0人关注');
        return '<div class="av3-row" style="grid-template-columns:1fr auto"' + (it.sessionId ? ' data-session="' + it.sessionId + '"' : '') + '><div><div>' + esc(it.room) + ' 第' + it.period + '节</div>'
          + '<div class="av3-sub">' + esc((it.course ? it.course + ' · ' : '') + it.text) + '</div></div><span class="av3-pill ' + pillCls + '">' + pillTxt + '</span></div>';
      }).join('');
      var body = bar(crumbs, bldSel + ' ' + dateSel)
        + '<div class="av3-grid" style="grid-template-columns:1fr 340px">'
        + '<div class="av3-card"><div style="display:flex;justify-content:space-between;align-items:flex-start;gap:14px">'
        + '<div><h3>教室 × 节次（点击任意有课格子直接查看抓拍证据图与缺勤详情）</h3><p class="hint">列＝学校作息的节次；格内＝该节识别人数；颜色＝出勤/达峰率；斜纹＝无课表在用，灰点＝无课，红框＝采集失败</p></div>'
        + legend() + '</div>'
        + '<div class="av3-mxwrap"><table class="av3-mx"><thead>' + head + '</thead><tbody>' + rows + '</tbody></table></div>'
        + '<div class="av3-sub" style="padding-top:6px">共显示 ' + filteredRooms.length + ' / ' + allTodayRooms.length + ' 间教室 · 点击任意单元格弹出当次课抓拍证据图与三次计数明细</div></div>'
        + '<div class="av3-card"><h3>督导重点关注（' + (j.issueTotal || 0) + '）</h3><p class="hint">点击条目直接查看当堂课抓拍画面</p>'
        + (issues || '<div class="av3-empty">当天没有异常或空课记录</div>') + '</div></div>';
      $('#av3Body').innerHTML = body;
      $('#av3Basis').innerHTML = '口径：<b>每节开课后 10 分钟采样一次</b> · 日期 ' + esc(j.date) + ' · ' + (j.issueTotal || 0) + ' 条关注项';
      bindCommon();
      var bs = $('#av3TodayBld');
      if (bs) bs.onchange = function () { S.todayBld = bs.value; renderToday(S.date); };
      var ds = $('#av3DateSel');
      if (ds) ds.onchange = function () { S.date = ds.value; renderToday(S.date); };
    });
  }

  /* ---------------- 数据质量 ---------------- */
  function renderQuality() {
    setNav();
    var crumbs = '<span>数据质量与人头检测算法</span>';
    $('#av3Body').innerHTML = bar(crumbs) + '<div class="av3-loading">加载中…</div>';
    cached('quality', 'quality', {}).then(function (j) {
      if (!j.ok) return renderError(j.error);
      var models = (j.models || []).map(function (m) {
        return '<div class="av3-row"><div>' + esc(m.model) + '</div><div class="bar"><i style="width:' + Math.min(100, m.count) + '%"></i></div><div class="num" style="text-align:right">' + m.count + ' 条</div></div>';
      }).join('');
      var body = bar(crumbs)
        + '<div class="av3-hero" style="grid-template-columns:1.2fr 1fr 1fr 1fr">'
        + '<div class="av3-card"><div class="av3-lab">采集成功率</div><div class="av3-mid num">' + pct(j.collectionRate) + '</div>'
        + '<div class="av3-foot">' + j.sampleOk + ' / ' + j.samples + ' 次采样成功</div></div>'
        + '<div class="av3-card"><div class="av3-lab">计数稳定率</div><div class="av3-mid num">' + pct(j.stableRate) + '</div>'
        + '<div class="av3-foot">三次计数极差 ≤ max(2 人, 10%) 记为稳定</div></div>'
        + '<div class="av3-card"><div class="av3-lab">人工修正</div><div class="av3-mid num">' + j.corrections + '</div>'
        + '<div class="av3-foot">修正保留原值，汇总自动用修正值</div></div>'
        + '<div class="av3-card"><div class="av3-lab">旧整点数据</div><div class="av3-mid num" style="color:var(--sub)">' + fmt(j.legacyRows) + '</div>'
        + '<div class="av3-foot">已迁 samples_legacy，只展示不参与统计</div></div></div>'
        + '<div class="av3-grid" style="grid-template-columns:1fr 1fr">'
        + '<div class="av3-card"><h3>双尺度抗错漏数核心机制（DualCounter v2）</h3><p class="hint">针对教室监控「前排桌面误检（错数）」与「后排小目标/瓦片接缝切头（漏数）」专项优化</p>'
        + '<table class="av3-tb">'
        + '<tr><td>核心区归属</td><td>2×2 切图启用 core_assign，消除跨块边界「半颗头」IoU 偏低导致的双计重框（FP 降低 81%）</td></tr>'
        + '<tr><td>包含率 NMS</td><td>引入 IoS（Intersection over Smaller > 0.55）与中心距抑制，消除帽兜/发髻/衣领嵌套框</td></tr>'
        + '<tr><td>透视几何过滤</td><td>拟合画面行高 y 与人头尺度线性先验，自动剔除中前排桌面握笔手、拳头、水杯盖等尺度异常小框</td></tr>'
        + '<tr><td>跨尺度接缝挽回</td><td>利用 1×1 全图（960px）完整视野补回 2×2 十字接缝处被切断漏检的学生头部，以及后排双尺度共识弱目标</td></tr>'
        + '<tr><td>多帧中位一致性</td><td>连拍 3 帧空间共识去噪，严格选取中位数对应帧绘制绿框存证，确保「画面绿框数 == 报告人数」</td></tr></table></div>'
        + '<div class="av3-card"><h3>采样与统计口径</h3><p class="hint">从单张照片到全校出勤率的逐级汇总规范</p>'
        + '<table class="av3-tb">'
        + '<tr><td>采样规则</td><td>每节开课后 10 分钟连拍 3 张（间隔 5 秒），取中位数</td></tr>'
        + '<tr><td>课次合并</td><td>同一教学班连续节次合并为一个课次，实到取各节最大值</td></tr>'
        + '<tr><td>双轨分母</td><td>优先采用教务选课应到人数；未导入时支持切换「智能基线」按课程历史峰值与教室容量推算参考出勤率与缺勤</td></tr>'
        + '<tr><td>延伸方向</td><td>基于教育学定义区分「抬头率 ≠ 专注率」，结合头部姿态与书写动作识别听课投入度（不依赖高成本面部微表情硬件）</td></tr>'
        + '<tr><td>模型分布</td><td>' + (models ? '共 ' + (j.models || []).length + ' 种配置记录' : '暂无') + '</td></tr></table></div></div>';
      $('#av3Body').innerHTML = body;
      $('#av3Basis').innerHTML = basisHtml(j.basis);
      bindCommon();
    });
  }

  /* ---------------- 分母与容量设置 ---------------- */
  function renderDenom() {
    setNav();
    var crumbs = '<a data-nav="school">全校出勤</a><i>›</i><span>分母与教室容量设置</span>';
    var searchBox = '<input class="av3-input" id="av3DenomFilter" placeholder="搜索课程 / 教学班号 / 教师 / 教室…" value="' + esc(S.denomFilter || '') + '">';
    $('#av3Body').innerHTML = bar(crumbs, searchBox) + '<div class="av3-loading">加载中…</div>';
    cached('denom', 'denominators', {}).then(function (j) {
      if (!j.ok) return renderError(j.error);
      var allCs = j.courses || [];
      var allRs = j.rooms || [];
      var kw = (S.denomFilter || '').trim().toLowerCase();
      var cs = kw ? allCs.filter(function (c) {
        return String(c.course || '').toLowerCase().indexOf(kw) >= 0
          || String(c.jxbjh || '').toLowerCase().indexOf(kw) >= 0
          || String(c.teacher || '').toLowerCase().indexOf(kw) >= 0
          || String(c.college || '').toLowerCase().indexOf(kw) >= 0
          || String(c.room || '').toLowerCase().indexOf(kw) >= 0;
      }) : allCs;

      var courseRows = cs.slice(0, 120).map(function (c) {
        var r = effRate(c);
        return '<tr>'
          + '<td><a style="color:var(--blue);cursor:pointer;font-weight:500" data-course="' + esc(c.jxbjh) + '">' + esc(c.course || '（无名）') + '</a>'
          + '<div class="av3-sub num" style="font-size:10.5px">' + esc(c.jxbjh) + '</div></td>'
          + '<td>' + esc(c.teacher || '—') + '<div class="av3-sub">' + esc(c.college || '—') + '</div></td>'
          + '<td>' + esc(c.room || '—') + (c.seatCap ? ' <span class="av3-sub">(' + c.seatCap + '座)</span>' : '') + '</td>'
          + '<td class="num">' + c.okSessions + '/' + c.sessions + '</td>'
          + '<td class="num">' + (c.minPresent == null ? '—' : c.minPresent + ' ~ <b>' + c.maxPresent + '</b>') + '</td>'
          + '<td class="num"><b>' + (c.expected != null ? c.expected : (c.estExpected != null ? c.estExpected : '—')) + '</b> '
          + srcBadge(c.expected != null ? (c.expectedSource || 'enrollment') : c.estSource, c.expected != null) + '</td>'
          + '<td class="num">' + (r == null ? '—' : '<span class="av3-pill ' + (r < 0.6 ? 'p-bad' : r < 0.8 ? 'p-warn' : 'p-ok') + '">' + pct(r) + '</span>') + '</td>'
          + '<td><span class="av3-btn" style="padding:3px 9px;font-size:11.5px" data-edit-jx="' + esc(c.jxbjh) + '" data-edit-name="' + esc(c.course || '') + '" data-edit-exp="' + (c.expected || c.estExpected || '') + '">设置应到</span></td>'
          + '</tr>';
      }).join('');

      var rs = kw ? allRs.filter(function (r) {
        return String(r.room || '').toLowerCase().indexOf(kw) >= 0
          || String(r.building || '').toLowerCase().indexOf(kw) >= 0
          || String(r.campus || '').toLowerCase().indexOf(kw) >= 0;
      }) : allRs;
      var rsSorted = rs.slice().sort(function (a, b) {
        var sa = (a.sessions || 0) > 0 || (a.seats || 0) > 0 ? 1 : 0;
        var sb = (b.sessions || 0) > 0 || (b.seats || 0) > 0 ? 1 : 0;
        if (sa !== sb) return sb - sa;
        return String(a.room || '').localeCompare(String(b.room || ''));
      });
      var roomRows = rsSorted.slice(0, 120).map(function (r) {
        var tag = r.group === 'exam_bc'
          ? (r.authConfigured ? ' <span class="av3-sub">[考场]</span>' : ' <span class="av3-sub">[考场·待配密]</span>')
          : '';
        return '<tr>'
          + '<td><b>' + esc(r.room) + '</b>' + tag + '</td>'
          + '<td class="num">' + (r.seats == null ? '<span class="av3-pill p-na">未标定</span>' : '<b>' + r.seats + '</b> 座') + '</td>'
          + '<td class="num">' + (r.sessions || 0) + ' 课次</td>'
          + '<td class="num">' + (r.maxPresent == null ? '—' : r.maxPresent + ' 人（均 ' + (r.avgPresent || 0) + ' 人）') + '</td>'
          + '<td><span class="av3-btn" style="padding:3px 9px;font-size:11.5px" data-edit-room="' + esc(r.room) + '" data-edit-seats="' + (r.seats || '') + '">修改座位数</span></td>'
          + '</tr>';
      }).join('');

      var body = bar(crumbs, searchBox)
        + '<div class="av3-hero" style="grid-template-columns:1.2fr 1.2fr 1fr 1.2fr">'
        + '<div class="av3-card"><div class="av3-lab">严格应到已录入课程</div><div class="av3-mid num">' + (j.withStrictExpected || 0) + ' <small style="font-size:14px;color:var(--sub)">/ ' + (j.totalCourses || 0) + ' 门</small></div>'
        + '<div class="av3-foot">教务选课名单或人工确认的精确应到分母</div></div>'
        + '<div class="av3-card"><div class="av3-lab">智能基线已覆盖课程</div><div class="av3-mid num" style="color:var(--blue)">' + (j.withEstimatedExpected || 0) + ' <small style="font-size:14px;color:var(--sub)">/ ' + (j.totalCourses || 0) + ' 门</small></div>'
        + '<div class="av3-foot">基于课程历史峰值与教室容量推算，解决未导入名单时无出勤率问题</div></div>'
        + '<div class="av3-card"><div class="av3-lab">已标定座位数教室</div><div class="av3-mid num">' + allRs.filter(function (x) { return x.seats > 0; }).length + ' <small style="font-size:14px;color:var(--sub)">/ ' + allRs.length + ' 间</small></div>'
        + '<div class="av3-foot">作为人数校验物理上限与容量参考</div></div>'
        + '<div class="av3-card"><div class="av3-lab">快速操作</div>'
        + '<div style="margin-top:8px;display:flex;flex-wrap:wrap;gap:6px">'
        + '<span class="av3-btn pri" id="av3BtnAutofill" style="margin:0;padding:5px 10px;font-size:12px">⚡ 一键固化峰值基线分母</span>'
        + '<span class="av3-btn" id="av3BtnBatchCsv" style="margin:0;padding:5px 10px;font-size:12px">📥 批量导入名单</span>'
        + '<span class="av3-btn" id="av3BtnClearEst" style="margin:0;padding:5px 10px;font-size:12px">↺ 清除推断值</span>'
        + '</div><div class="av3-foot">固化后严格口径也可直接算出勤率，随时可清除恢复</div></div></div>'
        + '<div class="av3-grid" style="grid-template-columns:1.65fr 1fr">'
        + '<div class="av3-card"><h3>各教学班应到分母明细（显示前 ' + Math.min(120, cs.length) + ' / ' + cs.length + ' 门）</h3>'
        + '<p class="hint">点击「设置应到」可单独录入该教学班的选课人数，保存后自动回填该班所有历史课次</p>'
        + '<div class="av3-mxwrap" style="max-height:520px"><table class="av3-dtb"><thead><tr>'
        + '<th>课程 / 教学班号</th><th>教师 / 学院</th><th>教室</th><th>课次</th><th>历史实到(低~高)</th><th>当前分母与来源</th><th>出勤率</th><th>操作</th>'
        + '</tr></thead><tbody>' + (courseRows || '<tr><td colspan="8" class="av3-empty">无匹配课程</td></tr>') + '</tbody></table></div></div>'
        + '<div class="av3-card"><h3>全校教室物理座位数标定（显示前 ' + Math.min(120, rs.length) + ' / ' + rs.length + ' 间）</h3>'
        + '<p class="hint">已标定与有采集记录的教室优先显示；可使用右上角搜索框按教室名或教学楼筛选</p>'
        + '<div class="av3-mxwrap" style="max-height:520px"><table class="av3-dtb"><thead><tr>'
        + '<th>教室</th><th>标定座位</th><th>已采课次</th><th>历史最高/平均</th><th>操作</th>'
        + '</tr></thead><tbody>' + (roomRows || '<tr><td colspan="5" class="av3-empty">无教室数据</td></tr>') + '</tbody></table></div></div></div>';

      $('#av3Body').innerHTML = body;
      $('#av3Basis').innerHTML = '口径：<b>教务选课应到 → 课程历史峰值 → 教室标定座位数</b> 三级分母体系';
      bindCommon();
      var df = $('#av3DenomFilter');
      if (df) {
        df.focus();
        df.setSelectionRange(df.value.length, df.value.length);
        df.oninput = function () { S.denomFilter = df.value; renderDenom(); };
      }
      $$('[data-edit-jx]').forEach(function (el) {
        el.onclick = function () { promptCourseEnrollment(el.dataset.editJx, el.dataset.editName, el.dataset.editExp); };
      });
      $$('[data-edit-room]').forEach(function (el) {
        el.onclick = function () { promptRoomSeats(el.dataset.editRoom, el.dataset.editSeats); };
      });
      var bAuto = $('#av3BtnAutofill');
      if (bAuto) bAuto.onclick = function () {
        if (!window.confirm('是否将各教学班的智能基线（历史峰值/班级推算规模）一键写入数据库 session.expected？\n写入后标记为 observed_max，严格模式下也会显示出勤率（可随时点「清除推断值」还原）。')) return;
        postJson(API + '/enrollment/autofill', { mode: 'course_peak', minSessions: 1 }).then(function (res) {
          if (!res.ok) { window.alert('操作失败：' + (res.error || '')); return; }
          window.alert('已为 ' + res.coursesFilled + ' 门课（共 ' + res.sessionsBackfilled + ' 个课次）生成基准分母！');
          CACHE = {};
          renderDenom();
        });
      };
      var bClear = $('#av3BtnClearEst');
      if (bClear) bClear.onclick = function () {
        if (!window.confirm('确认清除所有自动推断的分母（仅保留人工/教务导入的真实名单）？')) return;
        postJson(API + '/enrollment/autofill', { mode: 'clear_estimated' }).then(function (res) {
          if (!res.ok) { window.alert('清除失败：' + (res.error || '')); return; }
          window.alert('已清除 ' + res.sessionsCleared + ' 个课次的推断分母。');
          CACHE = {};
          renderDenom();
        });
      };
      var bCsv = $('#av3BtnBatchCsv');
      if (bCsv) bCsv.onclick = openBatchImportModal;
    });
  }

  function promptCourseEnrollment(jxbjh, courseName, curVal) {
    var v = window.prompt('设置「' + (courseName || jxbjh) + '」的选课应到人数（正整数）：', String(curVal || ''));
    if (v == null) return;
    var n = Math.round(Number(v));
    if (!isFinite(n) || n < 1) { window.alert('应到人数必须是大于 0 的整数'); return; }
    postJson(API + '/enrollment', { jxbjh: jxbjh, expected: n, source: 'manual', overwrite: true }).then(function (res) {
      if (!res.ok) { window.alert('保存失败：' + (res.error || '')); return; }
      CACHE = {};
      route();
    }).catch(function (e) { window.alert('保存失败：' + e.message); });
  }

  function promptRoomSeats(room, curSeats) {
    var v = window.prompt('设置教室「' + room + '」的物理座位数（正整数）：', String(curSeats || ''));
    if (v == null) return;
    var n = Math.round(Number(v));
    if (!isFinite(n) || n < 1) { window.alert('座位数必须是大于 0 的整数'); return; }
    postJson(API + '/seat', { room: room, seats: n }).then(function (res) {
      if (!res.ok) { window.alert('保存失败：' + (res.error || '')); return; }
      CACHE = {};
      route();
    }).catch(function (e) { window.alert('保存失败：' + e.message); });
  }

  function openBatchImportModal() {
    var host = $('#av3DrawerHost');
    host.innerHTML = '<div class="av3-mask" data-close="1"></div><div class="av3-drawer">'
      + '<span class="av3-close" data-close="1">×</span>'
      + '<h2>批量导入教务选课应到人数</h2>'
      + '<p class="av3-sub" style="margin:6px 0 12px">每行一条，格式为 <code>教学班号(jxbjh),应到人数</code>（支持逗号或制表符分隔，可直接从 Excel 复制粘贴）：</p>'
      + '<textarea id="av3CsvText" style="width:100%;height:260px;font-family:var(--mono);font-size:12px;padding:10px;border:1px solid var(--line);border-radius:8px" placeholder="例如：\nA05012202601001,48\nA05012202601002,60"></textarea>'
      + '<div style="margin-top:14px"><span class="av3-btn pri" id="av3CsvSubmit">立即导入并回填历史课次</span><span class="av3-btn" data-close="1">取消</span></div>'
      + '</div>';
    $$('[data-close]', host).forEach(function (el) { el.onclick = closeDrawer; });
    var sub = $('#av3CsvSubmit');
    if (sub) sub.onclick = function () {
      var raw = ($('#av3CsvText').value || '').trim();
      if (!raw) { window.alert('请先粘贴数据'); return; }
      var items = [];
      raw.split(/\r?\n/).forEach(function (ln) {
        var parts = ln.trim().split(/[\t,;]+/);
        if (parts.length >= 2) {
          var jx = parts[0].trim();
          var ex = parseInt(parts[parts.length - 1].trim(), 10);
          if (jx && ex > 0) items.push({ jxbjh: jx, expected: ex, source: 'roster_csv' });
        }
      });
      if (!items.length) { window.alert('未能解析出有效的「教学班号,人数」行'); return; }
      postJson(API + '/enrollment', { items: items }).then(function (res) {
        if (!res.ok) { window.alert('导入失败：' + (res.error || '')); return; }
        window.alert('成功导入 ' + res.coursesUpdated + ' 个教学班，回填 ' + res.sessionsBackfilled + ' 个课次！');
        CACHE = {};
        closeDrawer();
        route();
      });
    };
  }

  /* ---------------- 抽屉：单个课次 ---------------- */
  function openSession(id) {
    api('session', { id: id }).then(function (j) {
      if (!j.ok) { renderError(j.error); return; }
      var host = $('#av3DrawerHost');
      var flags = (j.flags || []).map(function (f) {
        return '<span class="av3-pill ' + (f === 'unstable' ? 'p-warn' : 'p-bad') + '">' + (f === 'unstable' ? '计数不稳定' : f === 'fluctuation' ? '人数波动' : f) + '</span>';
      }).join(' ');
      var sList = j.samples || [];
      var samples = sList.map(function (s, idx) {
        return '<tr class="samp-row' + (idx === 0 ? ' on' : '') + '" data-snap-idx="' + idx + '">'
          + '<td>第 ' + s.period + ' 节' + (s.snap ? ' <span style="color:var(--blue);font-size:11px">[看图]</span>' : '') + '</td>'
          + '<td class="num">' + (s.present == null ? '—' : s.present) + '</td>'
          + '<td class="num">' + (s.counts || []).join(' / ') + '</td>'
          + '<td>' + (s.stable == null ? '—' : (s.stable ? '<span class="av3-pill p-ok">稳定</span>' : '<span class="av3-pill p-warn">不稳定</span>')) + '</td>'
          + '<td class="num">' + (s.detScore == null ? '—' : Number(s.detScore).toFixed(2)) + '</td>'
          + '<td class="num">' + esc((s.sampledAt || '').slice(11, 16)) + '</td></tr>';
      }).join('');
      var first = sList[0] || {};
      var img = first.snap
        ? '<div class="av3-ev" id="av3EvBox"><img id="av3EvImg" src="/attendance-snaps/' + encodeURIComponent(first.snap) + '" alt="证据图"><span class="cap" id="av3EvCap">' + esc((first.sampledAt || '').slice(0, 16)) + ' · 第 ' + first.period + ' 节 · 识别 ' + (first.present != null ? first.present : '—') + ' 人</span></div>'
        : '<div class="av3-ev" id="av3EvBox"><div class="ph">这次课次没有落证据图</div></div>';

      var effP = effPresent(j);
      var refE = effExp(j);
      var refR = effRate(j);
      var refAbs = (refE != null && effP != null) ? Math.max(0, refE - effP) : null;
      var isEst = j.expected == null && refE != null;

      host.innerHTML = '<div class="av3-mask" data-close="1"></div><div class="av3-drawer">'
        + '<span class="av3-close" data-close="1">×</span>'
        + '<div class="av3-sub">' + esc(j.college || '') + ' › ' + esc(j.course || '') + '</div>'
        + '<h2>' + esc(j.date) + ' 第' + j.periodFrom + (j.periodTo !== j.periodFrom ? '–' + j.periodTo : '') + ' 节 · ' + esc(j.room) + '</h2>'
        + '<div style="margin-top:6px">' + (j.status === 'ok' ? '<span class="av3-pill p-ok">采集正常</span>' : '<span class="av3-pill p-bad">' + esc(j.status) + '</span>') + ' ' + flags
        + (j.presentCorrected != null ? ' <span class="av3-pill p-blue">已人工修正（原值 ' + j.present + '）</span>' : '')
        + ' ' + srcBadge(j.expected ? (j.expectedSource || 'enrollment') : j.estSource, !!j.expected) + '</div>'
        + img
        + '<div class="av3-kv">'
        + '<div><span class="av3-lab">实到人数</span><b>' + (effP == null ? '—' : effP) + '</b></div>'
        + '<div><span class="av3-lab">' + (isEst ? '基准应到*' : '应到人数') + '</span><b>' + (refE == null ? '—' : refE) + '</b></div>'
        + '<div><span class="av3-lab">当堂缺勤</span><b style="color:' + (refAbs > 0 ? 'var(--bad)' : 'var(--ink)') + '">' + (refAbs == null ? '—' : refAbs + ' <small style="font-size:13px;font-weight:500">/' + refE + '</small>') + '</b></div>'
        + '<div><span class="av3-lab">' + (isEst ? '基准出勤率*' : '出勤率') + '</span><b>' + (refR != null ? pct(refR) : '—') + '</b></div></div>'
        + '<table class="av3-tb"><tr><td>采样规则</td><td>每节开课后 10 分钟连拍 3 张取中位数；课次人数取各节最大值</td></tr>'
        + '<tr><td>分母来源</td><td>' + srcBadge(j.expected ? (j.expectedSource || 'enrollment') : j.estSource, !!j.expected)
        + (j.seatCap ? ' · 教室物理座位数 <b>' + j.seatCap + '</b> 座' : '') + '</td></tr>'
        + '<tr><td>课程 / 教师</td><td>' + esc(j.course || '—') + ' · ' + esc(j.teacher || '—') + '</td></tr></table>'
        + '<div style="margin-top:12px"><div class="av3-sub" style="margin-bottom:4px">各节次采样明细（点击行可切换上方抓拍证据图）：</div>'
        + '<table class="av3-tb"><thead><tr><td>节次</td><td>人数</td><td>三次计数</td><td>稳定度</td><td>检测分</td><td>时间</td></tr></thead><tbody>'
        + (samples || '<tr><td colspan="6">没有节记录</td></tr>') + '</tbody></table></div>'
        + '<div style="margin-top:14px">'
        + '<span class="av3-btn pri" id="av3Correct">修正本课次实到人数</span>'
        + (j.jxbjh ? '<span class="av3-btn" id="av3SetSessExp">设置本班应到分母</span>' : '')
        + '<span class="av3-btn" data-close="1">关闭</span></div>'
        + '<div class="av3-note">修正实到只改这一条课次并记录流水；设置应到分母将更新该教学班（' + esc(j.jxbjh || '') + '）的全部课次。</div>'
        + '</div>';
      $$('[data-close]', host).forEach(function (el) { el.onclick = closeDrawer; });
      $$('[data-snap-idx]', host).forEach(function (tr) {
        tr.onclick = function () {
          var idx = Number(tr.dataset.snapIdx);
          var sp = sList[idx];
          if (!sp) return;
          $$('.samp-row', host).forEach(function (r) { r.classList.toggle('on', r === tr); });
          var box = $('#av3EvBox', host);
          if (box && sp.snap) {
            box.innerHTML = '<img id="av3EvImg" src="/attendance-snaps/' + encodeURIComponent(sp.snap) + '" alt="证据图">'
              + '<span class="cap" id="av3EvCap">' + esc((sp.sampledAt || '').slice(0, 16)) + ' · 第 ' + sp.period + ' 节 · 识别 ' + (sp.present != null ? sp.present : '—') + ' 人</span>';
          }
        };
      });
      var btn = $('#av3Correct');
      if (btn) btn.onclick = function () { correctSession(j); };
      var btnExp = $('#av3SetSessExp');
      if (btnExp) btnExp.onclick = function () {
        promptCourseEnrollment(j.jxbjh, j.course, j.expected || j.estExpected || '');
        closeDrawer();
      };
    });
  }

  function correctSession(j) {
    var cur = j.presentCorrected != null ? j.presentCorrected : (j.present == null ? '' : j.present);
    var v = window.prompt('修正识别人数（原值 ' + (cur === '' ? '—' : cur) + '）', String(cur));
    if (v == null) return;
    var n = Math.round(Number(v));
    if (!isFinite(n) || n < 0) { window.alert('人数必须是非负整数'); return; }
    var why = window.prompt('修正原因（可留空）', '') || '';
    postJson(API + '/correct', { sessionId: j.id, present: n, note: why }).then(function (res) {
      if (!res.ok) { window.alert('修正失败：' + (res.error || '未知错误')); return; }
      CACHE = {};
      closeDrawer();
      route();
    }).catch(function (e) { window.alert('修正失败：' + e.message); });
  }

  function closeDrawer() { $('#av3DrawerHost').innerHTML = ''; }

  /* ---------------- 公共 ---------------- */
  function short(s, n) { s = String(s || ''); return s.length > n ? s.slice(0, n) + '…' : s; }

  function renderError(msg) {
    $('#av3Body').innerHTML = bar('<span>出勤</span>')
      + '<div class="av3-err">接口失败：' + esc(msg || '未知错误')
      + '<br><span style="font-size:11.5px">检查后端是否在跑（systemctl status reid-web），或先执行 tools/att_db.py --init</span></div>';
  }

  function bindCommon() {
    $$('[data-college]').forEach(function (el) {
      el.onclick = function (e) { e.stopPropagation(); S.view = 'college'; S.college = el.dataset.college; renderCollege(S.college); };
    });
    $$('[data-course]').forEach(function (el) {
      el.onclick = function (e) { e.stopPropagation(); S.view = 'course'; S.course = el.dataset.course; renderCourse(S.course); };
    });
    $$('[data-session]').forEach(function (el) {
      el.onclick = function (e) { e.stopPropagation(); openSession(el.dataset.session); };
    });
    $$('[data-grain]').forEach(function (el) {
      el.onclick = function () { S.grain = el.dataset.grain; CACHE = {}; route(); };
    });
    $$('[data-denom]').forEach(function (el) {
      el.onclick = function () { S.denom = el.dataset.denom; route(); };
    });
    $$('[data-nav]').forEach(function (a) {
      a.onclick = function (e) {
        e.stopPropagation();
        var k = a.dataset.nav;
        if (k === 'school') { S.view = 'school'; renderSchool(); }
        if (k === 'today') { S.view = 'today'; renderToday(); }
        if (k === 'denom') { S.view = 'denom'; renderDenom(); }
        if (k === 'quality') { S.view = 'quality'; renderQuality(); }
      };
    });
  }

  function route() {
    if (S.view === 'college' && S.college) return renderCollege(S.college);
    if (S.view === 'course' && S.course) return renderCourse(S.course);
    if (S.view === 'today') return renderToday();
    if (S.view === 'denom') return renderDenom();
    if (S.view === 'quality') return renderQuality();
    return renderSchool();
  }

  /* ---------------- 挂载 ---------------- */
  function mount(root, opts) {
    ROOT = root; OPTS = opts || {};
    root.classList.add('av3');
    root.innerHTML = shell();
    // 查询串可能在 location.search，也可能在 hash 里（#/attendance?view=course&a=xxx）。
    // 只读 location.search 会让所有带参深链静默回落到全校视图。
    var qs = (function () {
      var i = location.hash.indexOf('?');
      if (i >= 0) return location.hash.slice(i + 1);
      return location.search.replace(/^\?/, '');
    })();
    var q = new URLSearchParams(qs);
    var v = OPTS.view || q.get('view') || q.get('v') || '';
    var a = OPTS.a || q.get('a') || '';
    if (v === 'today' || v === 'quality' || v === 'denom' || v === 'school') S.view = v;
    if (v === 'college' && a) { S.view = 'college'; S.college = a; }
    if (v === 'course' && a) { S.view = 'course'; S.course = a; }
    if (OPTS.college) { S.view = 'college'; S.college = OPTS.college; }
    if (OPTS.course) { S.view = 'course'; S.course = OPTS.course; }
    if (OPTS.grain) S.grain = OPTS.grain;
    if (OPTS.denom) S.denom = OPTS.denom;
    if (OPTS.date) S.date = OPTS.date;
    route();
    var sid = OPTS.session || q.get('session');
    if (sid) setTimeout(function () { openSession(sid); }, 900);
  }

  window.AttendanceV3 = { mount: mount, state: S };
})();
