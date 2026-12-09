/* ==========================================================================
   听课状态 · 前端（挂在主壳 #view 里，也可以独立预览）
   --------------------------------------------------------------------------
   这是「课堂出勤」系统的延伸方向。页面刻意把三件事分开呈现：

     1. 抬头率（headUpRate）   —— 只是「朝向讲台的比例」，不等于专注
     2. 投入率（engagementRate）—— 按状态权重加权的参与度
     3. 参与深度（depth）      —— 主动投入 / 偏主动 / 被动投入 / 脱离任务较多

   把抬头率单独拎出来，是因为教育学上「抬头」可能是伪专注；
   只给一个「专注率」的数字会掩盖这个区别。详见 docs/听课状态定义.md。

   数据来自 /api/state/*，页面本身不做任何状态判定 —— 判定在 tools/states.py，
   这样规则改了不用动前端，界面上展示的也永远是同一套口径算出来的结果。

   样式：web/assets/attendance-state.css（avs- 前缀）
   ========================================================================== */
(function () {
  'use strict';

  var API = '/api/state';
  var S = {
    view: 'overview', college: '', session: null,
    busy: false, err: '', catalog: null,
  };
  var ROOT = null, OPTS = {}, CACHE = {};

  /* ---------------- 工具 ---------------- */
  function $(s, r) { return (r || ROOT || document).querySelector(s); }
  function $$(s, r) { return Array.prototype.slice.call((r || ROOT || document).querySelectorAll(s)); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function pct(r, d) { return r == null ? '—' : (r * 100).toFixed(d == null ? 1 : d) + '%'; }
  function num(n) { return n == null ? '—' : Number(n).toLocaleString('zh-CN'); }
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
  function cached(key, path, params) {
    if (CACHE[key]) return Promise.resolve(CACHE[key]);
    return api(path, params).then(function (j) { if (j.ok) CACHE[key] = j; return j; });
  }

  /* ---------------- 状态目录 ---------------- */
  function spec(key) {
    var cat = S.catalog || {};
    var list = cat.states || [];
    for (var i = 0; i < list.length; i++) if (list[i].key === key) return list[i];
    return { key: key, code: '', label: key, levelLabel: '', color: '#95a5a6', howToTell: '', pitfall: '' };
  }
  function levelMeta(level) {
    var lv = ((S.catalog || {}).levels || {})[level] || {};
    return { label: lv.label || level, desc: lv.desc || '' };
  }

  /* ---------------- 骨架 ---------------- */
  function shell() {
    return '' +
      '<div class="avs-wrap">' +
      '  <section class="avs-hero">' +
      '    <div class="avs-eyebrow" style="display:flex;justify-content:space-between;align-items:center">' +
      '      <span>learning engagement · behavior observation · 02 延伸方向</span>' +
      '      <a href="#/attendance" style="color:#0284c7;text-decoration:none;font-weight:600;font-size:12px">← 返回课堂出勤统计</a>' +
      '    </div>' +
      '    <h1 class="avs-title">先定义“听课状态”，再谈识别</h1>' +
      '    <p class="avs-lead">在课堂出勤统计系统之上，基于<b>姿态识别 + 时序行为分析</b>观察课堂参与状态（抬头听讲、低头记笔记、趴在桌上、玩手机等）。' +
      '      受限于教室广角摄像头物理焦距与分辨率，当前<b>不依赖面部微表情识别</b>，而是从教育学/心理学定义出发：<b>抬头未必是专注，低头记笔记也是投入状态</b>。</p>' +
      '    <nav class="avs-nav">' +
      '      <button data-nav="overview" class="on">课堂总览</button>' +
      '      <button data-nav="college">学院对比</button>' +
      '      <button data-nav="catalog">状态定义与姿态准则</button>' +
      '    </nav>' +
      '  </section>' +
      '  <div class="avs-body" id="avsBody"></div>' +
      '  <section class="avs-caveat">' +
      '    <b>方法论前提（教育学 / 心理学界定 + 硬件边界）：</b>' +
      '    ① 教室全景摄像头单人头部像素约 15–55px，无法可靠提取面部微表情，因此采用<b>姿态与多帧时序特征</b>（复用出勤计数检测框 + 头部俯仰/躯干倾角/手部桌面区变化）；' +
      '    ② 「低头」既可能是<b>低头记笔记（投入）</b>，也可能是<b>玩手机 / 趴桌（分心）</b>，系统依据时序连贯性与桌面手部区域特征区分；' +
      '    ③ 所有结论仅作教学改进参考，<b>不作为学生成绩或纪律处分依据</b>。' +
      '  </section>' +
      '</div>';
  }

  function setNav() {
    $$('.avs-nav button').forEach(function (b) {
      b.classList.toggle('on', b.getAttribute('data-nav') === S.view);
    });
  }

  /* ---------------- 总览 ---------------- */
  function renderOverview(body, data) {
    var sum = data.summary || {};
    var sessions = data.sessions || [];
    var colleges = data.colleges || [];

    if (!sessions.length) {
      body.innerHTML = emptyBox('尚未采集到听课状态数据',
        '状态采集由 tools/state_worker.py 完成，与出勤计数共用同一批检测框。' +
        '数据目录：data/attendance/states-YYYY-MM-DD.jsonl');
      return;
    }

    var h = '';
    // ---- 顶部指标 ----
    h += '<div class="avs-kpis">' +
      kpi('采集课次', num(sum.sessions), '节有状态结论') +
      kpi('覆盖学院', num(sum.colleges), '个') +
      kpi('平均投入率', pct(sum.avgEngagement), '按状态权重加权') +
      kpi('平均抬头率', pct(sum.avgHeadUp), '≠ 专注，仅朝向讲台') +
      kpi('平均低头率', pct(sum.avgHeadDown), '含记笔记，非全是走神') +
      kpi('低置信课次', num(sum.lowConfidence), '节需人工复核') +
      '</div>';

    // ---- 状态分布 ----
    h += '<section class="avs-card"><h3>状态分布（全部课次平均）</h3>';
    h += stateMixBar(sessions);
    h += '<p class="avs-note">条形长度＝该状态在所有已采集课次中的平均占比。' +
      '「记笔记」与「趴桌」的比例最值得看 —— 它们是同一现象的两面，比例失衡说明判定需要复核。</p>';
    h += '</section>';

    // ---- 学院对比 ----
    h += '<section class="avs-card"><h3>学院对比</h3>' +
      '<p class="avs-note">按投入率排序。抬头率单列，避免被误读成专注率。</p>' +
      collegeTable(colleges) + '</section>';

    // ---- 模式标签 ----
    var pats = sum.patterns || {};
    var pkeys = Object.keys(pats);
    if (pkeys.length) {
      h += '<section class="avs-card"><h3>课堂形态标签</h3><div class="avs-pats">';
      pkeys.forEach(function (k) {
        var label = patternLabel(k);
        h += '<span class="avs-pat"><b>' + num(pats[k]) + '</b> ' + esc(label) + '</span>';
      });
      h += '</div></section>';
    }

    // ---- 周趋势 ----
    if ((data.trend || []).length) {
      h += '<section class="avs-card"><h3>按周趋势</h3>' + trendChart(data.trend) + '</section>';
    }

    // ---- 课次明细 ----
    h += '<section class="avs-card"><h3>课次明细</h3>' + sessionTable(sessions) + '</section>';

    body.innerHTML = h;
    bindSessionRows(body);
  }

  function patternLabel(key) {
    var map = {
      note_spike: '记笔记尖峰',
      sustained_down: '持续低头',
      'group_s_sprawled': '集体趴桌',
      phone_use: '疑似玩手机',
      high_headup: '抬头率偏高',
    };
    return map[key] || key;
  }

  /* ---------------- 组件 ---------------- */
  function kpi(label, value, sub) {
    return '<div class="avs-kpi"><b>' + value + '</b><span>' + esc(label) + '</span>' +
      (sub ? '<small>' + esc(sub) + '</small>' : '') + '</div>';
  }

  function emptyBox(title, hint) {
    return '<div class="avs-empty"><b>' + esc(title) + '</b><p>' + esc(hint || '') + '</p></div>';
  }

  function stateMixBar(sessions) {
    var acc = {};
    var n = 0;
    sessions.forEach(function (s) {
      var mix = s.stateMix || {};
      Object.keys(mix).forEach(function (k) {
        if (mix[k] <= 0.001) return;
        acc[k] = (acc[k] || 0) + mix[k];
      });
      n++;
    });
    if (!n) return '';
    var keys = Object.keys(acc).sort(function (a, b) { return acc[b] - acc[a]; });
    var total = keys.reduce(function (a, k) { return a + acc[k]; }, 0) || 1;
    var h = '<div class="avs-mix">';
    keys.forEach(function (k) {
      var sp = spec(k);
      var pctv = acc[k] / total;
      h += '<div class="avs-mix-row" title="' + esc(sp.label + '：' + sp.howToTell) + '">' +
        '<span class="avs-mix-lab">' + esc(sp.label) + '</span>' +
        '<span class="avs-mix-track"><i style="width:' + (pctv * 100).toFixed(1) +
        '%;background:' + esc(sp.color || '#888') + '"></i></span>' +
        '<span class="avs-mix-val">' + pct(pctv) + '</span></div>';
    });
    h += '</div>';
    return h;
  }

  function collegeTable(colleges) {
    if (!colleges.length) return emptyBox('暂无学院数据');
    var h = '<table class="avs-table"><thead><tr>' +
      '<th>学院</th><th>课次</th><th>课程</th><th>教室</th>' +
      '<th>投入率</th><th>抬头率</th><th>低头率</th><th>趴桌率</th>' +
      '</tr></thead><tbody>';
    colleges.forEach(function (c) {
      h += '<tr data-college="' + esc(c.name) + '" class="avs-row-click" title="点击查看该学院课次">' +
        '<td class="name">' + esc(c.name) + '</td>' +
        '<td class="num">' + num(c.sessions) + '</td>' +
        '<td class="num">' + num(c.courses) + '</td>' +
        '<td class="num">' + num(c.rooms) + '</td>' +
        '<td class="num">' + pct(c.engagementRate) + '</td>' +
        '<td class="num muted">' + pct(c.headUpRate) + '</td>' +
        '<td class="num muted">' + pct(c.headDownRate) + '</td>' +
        '<td class="num muted">' + pct(c.sprawlRate) + '</td>' +
        '</tr>';
    });
    h += '</tbody></table>';
    return h;
  }

  function sessionTable(sessions) {
    if (!sessions.length) return emptyBox('暂无课次');
    var h = '<table class="avs-table"><thead><tr>' +
      '<th>日期</th><th>教室</th><th>课程</th><th>教师</th><th>学院</th>' +
      '<th>抬头率</th><th>低头率</th><th>投入率</th><th>投入分</th><th>深度</th><th>置信</th>' +
      '</tr></thead><tbody>';
    sessions.forEach(function (s) {
      var conf = s.confidence == null ? null : s.confidence;
      var confCls = conf == null ? 'muted' : (conf >= 0.5 ? 'ok' : 'warn');
      h += '<tr data-session="' + s.id + '" class="avs-row-click" title="点击查看判定依据">' +
        '<td>' + esc(s.date || '') + '</td>' +
        '<td class="name">' + esc(s.room || '') + '</td>' +
        '<td>' + esc(s.courseName || '—') + '</td>' +
        '<td>' + esc(s.teacherName || '—') + '</td>' +
        '<td>' + esc(s.college || '—') + '</td>' +
        '<td class="num">' + pct(s.headUpRate) + '</td>' +
        '<td class="num">' + pct(s.headDownRate) + '</td>' +
        '<td class="num">' + pct(s.engagementRate) + '</td>' +
        '<td class="num">' + (s.engagementScore == null ? '—' : s.engagementScore) + '</td>' +
        '<td>' + esc(s.depth || '—') + '</td>' +
        '<td class="num ' + confCls + '">' + (conf == null ? '—' : pct(conf, 0)) + '</td>' +
        '</tr>';
    });
    h += '</tbody></table>';
    return h;
  }

  function trendChart(trend) {
    if (!trend.length) return '';
    var W = 660, H = 150, padL = 34, padB = 26, padT = 12;
    var iw = W - padL - 12, ih = H - padT - padB;
    var max = 1;
    trend.forEach(function (t) {
      max = Math.max(max, t.engagementRate || 0, t.headUpRate || 0);
    });
    max = Math.min(1, Math.ceil(max * 10) / 10);
    function x(i) { return padL + (trend.length === 1 ? iw / 2 : i * iw / (trend.length - 1)); }
    function y(v) { return padT + ih - (v / max) * ih; }

    var h = '<svg viewBox="0 0 ' + W + ' ' + H + '" class="avs-svg" role="img" aria-label="按周投入率趋势">';
    // 网格
    for (var g = 0; g <= 4; g++) {
      var gv = max * g / 4;
      h += '<line x1="' + padL + '" y1="' + y(gv) + '" x2="' + (W - 12) + '" y2="' + y(gv) +
        '" stroke="#e6eef5" stroke-width="1"/>' +
        '<text x="' + (padL - 6) + '" y="' + (y(gv) + 3) + '" text-anchor="end" font-size="9" fill="#8fa3b4">' +
        Math.round(gv * 100) + '%</text>';
    }
    function line(key, color, dash) {
      var d = '';
      trend.forEach(function (t, i) {
        var v = t[key];
        if (v == null) return;
        d += (d ? 'L' : 'M') + x(i).toFixed(1) + ' ' + y(v).toFixed(1) + ' ';
      });
      if (!d) return '';
      return '<path d="' + d + '" fill="none" stroke="' + color + '" stroke-width="2"' +
        (dash ? ' stroke-dasharray="4 3"' : '') + ' stroke-linejoin="round"/>';
    }
    h += line('engagementRate', '#2e6da4');
    h += line('headUpRate', '#8fb8d8', true);
    // 点
    trend.forEach(function (t, i) {
      if (t.engagementRate == null) return;
      h += '<circle cx="' + x(i).toFixed(1) + '" cy="' + y(t.engagementRate).toFixed(1) +
        '" r="3" fill="#2e6da4"/>';
    });
    // x 轴
    trend.forEach(function (t, i) {
      h += '<text x="' + x(i).toFixed(1) + '" y="' + (H - 8) + '" text-anchor="middle" font-size="9" fill="#8fa3b4">第' +
        (t.week == null ? '?' : t.week) + '周</text>';
    });
    h += '</svg>' +
      '<div class="avs-legend"><span><i style="background:#2e6da4"></i>投入率</span>' +
      '<span><i style="background:#8fb8d8"></i>抬头率（虚线，仅供对照）</span></div>';
    return h;
  }

  /* ---------------- 学院视图 ---------------- */
  function renderCollege(body, name, data) {
    var sessions = data.sessions || [];
    var courses = data.courses || [];
    var h = '';
    h += '<section class="avs-card"><h3>' + esc(name || '全部学院') + ' · 课程对比</h3>' +
      '<p class="avs-note">院内各课程的投入率对比。点课程行可下钻到逐次课次。</p>';
    if (!courses.length) {
      h += emptyBox('该学院暂无状态数据');
    } else {
      h += '<table class="avs-table"><thead><tr><th>课程</th><th>课次</th><th>投入率</th></tr></thead><tbody>';
      courses.forEach(function (c) {
        h += '<tr><td class="name">' + esc(c.courseName || c.courseId) + '</td>' +
          '<td class="num">' + num(c.sessions) + '</td>' +
          '<td class="num">' + pct(c.engagementRate) + '</td></tr>';
      });
      h += '</tbody></table>';
    }
    h += '</section>';
    h += '<section class="avs-card"><h3>课次明细</h3>' + sessionTable(sessions) + '</section>';
    body.innerHTML = h;
    bindSessionRows(body);
  }

  /* ---------------- 状态定义视图 ---------------- */
  function renderCatalog(body, cat) {
    var states = (cat && cat.states) || [];
    var levels = (cat && cat.levels) || {};
    var feats = (cat && cat.features) || {};
    var th = (cat && cat.thresholds) || {};

    var h = '';
    h += '<section class="avs-card"><h3>投入等级（第一层 · 教育学理论）</h3>';
    h += '<div class="avs-levels">';
    Object.keys(levels).forEach(function (k) {
      h += '<div class="avs-level"><b>' + esc(levels[k].label) + '</b><span>' +
        esc(levels[k].desc) + '</span></div>';
    });
    h += '</div></section>';

    h += '<section class="avs-card"><h3>八个可观测状态（第二层 · 工程实现）</h3>' +
      '<p class="avs-note">每个状态都写明了「长什么样」「怎么认出来」「容易认错成什么」—— ' +
      '最后一项是识别系统最容易翻车的地方。</p>' +
      '<table class="avs-table avs-table-catalog"><thead><tr>' +
      '<th>编号</th><th>状态</th><th>投入等级</th><th>可观测特征</th><th>判定依据</th><th>易混点</th>' +
      '</tr></thead><tbody>';
    states.forEach(function (s) {
      h += '<tr><td class="num">' + esc(s.code) + '</td>' +
        '<td class="name"><span class="avs-dot" style="background:' + esc(s.color) + '"></span>' +
        esc(s.label) + '</td>' +
        '<td>' + esc(s.levelLabel) + '</td>' +
        '<td class="wrap">' + esc(s.observable) + '</td>' +
        '<td class="wrap">' + esc(s.howToTell) + '</td>' +
        '<td class="wrap muted">' + esc(s.pitfall) + '</td></tr>';
    });
    h += '</tbody></table></section>';

    h += '<section class="avs-card"><h3>可观测特征</h3><table class="avs-table"><thead><tr>' +
      '<th>特征</th><th>说明</th></tr></thead><tbody>';
    Object.keys(feats).forEach(function (k) {
      h += '<tr><td class="name">' + esc(feats[k].label) + '</td><td class="wrap">' +
        esc(feats[k].desc) + '</td></tr>';
    });
    h += '</tbody></table></section>';

    h += '<section class="avs-card"><h3>判定阈值</h3><p class="avs-note">' +
      '阈值集中在 tools/states.py 的 THRESHOLDS 字典，标定后可按本地数据调整。</p>' +
      '<table class="avs-table"><thead><tr><th>键</th><th>值</th></tr></thead><tbody>';
    Object.keys(th).forEach(function (k) {
      h += '<tr><td class="name">' + esc(k) + '</td><td class="num">' + esc(String(th[k])) + '</td></tr>';
    });
    h += '</tbody></table></section>';

    h += '<section class="avs-card"><h3>为什么要先定义再识别</h3>' +
      '<div class="avs-why">' +
      '<p><b>低头记笔记是有效学习行为。</b>按 ICAP 框架（季清华），低头写字属于「主动」参与，' +
      '比抬头听课的「被动」参与更高级。一律判成分心，等于用形式否定实质。</p>' +
      '<p><b>抬头不等于专注。</b>抬头只说明头部朝向讲台，教育心理学称之为「伪专注」（pseudo focus）。' +
      '所以本页把抬头率与投入率分开呈现，不允许用前者替代后者。</p>' +
      '<p><b>单帧姿态不能定性。</b>「低头」既可能是记笔记，也可能是玩手机或深度思考。' +
      '区分它们靠的是时间序列形态：记笔记是短时尖峰且随后回落，持续低头不走才是走神。</p>' +
      '</div></section>';

    body.innerHTML = h;
  }

  /* ---------------- 课次详情抽屉 ---------------- */
  function openSession(id) {
    api('session', { id: id }).then(function (r) {
      if (!r.ok) { alert('加载失败：' + (r.error || '未知错误')); return; }
      var s = r.session || {};
      var ex = r.explanation || {};
      var h = '<div class="avs-drawer">';
      h += '<div class="avs-drawer-h"><b>' + esc(s.room || '') + ' · ' + esc(s.courseName || '') + '</b>' +
        '<button class="avs-close" data-close>×</button></div>';
      h += '<div class="avs-drawer-b">';
      h += '<div class="avs-kpis avs-kpis-sm">' +
        kpi('抬头率', pct(s.headUpRate), '≠ 专注') +
        kpi('低头率', pct(s.headDownRate), '含记笔记') +
        kpi('投入率', pct(s.engagementRate)) +
        kpi('投入分', s.engagementScore == null ? '—' : s.engagementScore) +
        kpi('参与深度', s.depth || '—') +
        kpi('置信度', s.confidence == null ? '—' : pct(s.confidence, 0)) +
        '</div>';

      h += '<h4>状态占比</h4>';
      var mix = s.stateMix || {};
      var keys = Object.keys(mix).sort(function (a, b) { return mix[b] - mix[a]; });
      h += '<div class="avs-mix">';
      keys.forEach(function (k) {
        var sp = spec(k);
        h += '<div class="avs-mix-row"><span class="avs-mix-lab">' + esc(sp.label) + '</span>' +
          '<span class="avs-mix-track"><i style="width:' + (mix[k] * 100).toFixed(1) +
          '%;background:' + esc(sp.color || '#888') + '"></i></span>' +
          '<span class="avs-mix-val">' + pct(mix[k]) + '</span></div>';
      });
      h += '</div>';

      if ((s.patterns || []).length) {
        h += '<h4>课堂形态</h4><div class="avs-pats">';
        s.patterns.forEach(function (p) {
          h += '<span class="avs-pat" title="' + esc(p.desc || '') + '">' +
            esc(p.label || p.key) + (p.rate != null ? ' ' + pct(p.rate) : '') + '</span>';
        });
        h += '</div>';
      }

      if ((ex.states || []).length) {
        h += '<h4>判定依据</h4><table class="avs-table"><thead><tr>' +
          '<th>状态</th><th>占比</th><th>怎么认出来的</th><th>容易认错成什么</th>' +
          '</tr></thead><tbody>';
        ex.states.forEach(function (x) {
          h += '<tr><td class="name">' + esc(x.state) + '</td>' +
            '<td class="num">' + pct(x.share) + '</td>' +
            '<td class="wrap">' + esc(x.howToTell) + '</td>' +
            '<td class="wrap muted">' + esc(x.pitfall) + '</td></tr>';
        });
        h += '</tbody></table>';
      }

      if ((ex.caveats || []).length) {
        h += '<h4>结论的边界</h4><ul class="avs-caveats">';
        ex.caveats.forEach(function (c) { h += '<li>' + esc(c) + '</li>'; });
        h += '</ul>';
      }

      if (s.snap) {
        h += '<h4>证据图</h4><img class="avs-snap" src="/' + esc(s.snap) + '" alt="状态标注图">';
      }
      h += '</div></div>';
      document.body.insertAdjacentHTML('beforeend', h);
      var dr = document.querySelector('.avs-drawer');
      if (dr) dr.querySelector('[data-close]').onclick = function () { dr.remove(); };
    });
  }

  /* ---------------- 事件绑定 ---------------- */
  function bindSessionRows(body) {
    $$('[data-session]', body).forEach(function (tr) {
      tr.onclick = function () { openSession(tr.getAttribute('data-session')); };
    });
    $$('[data-college]', body).forEach(function (tr) {
      tr.onclick = function () {
        S.college = tr.getAttribute('data-college');
        S.view = 'college';
        setNav();
        load();
      };
    });
  }

  function bindCommon() {
    $$('.avs-nav button').forEach(function (b) {
      b.onclick = function () {
        S.view = b.getAttribute('data-nav');
        S.college = '';
        setNav();
        load();
      };
    });
  }

  /* ---------------- 加载 ---------------- */
  function load() {
    var body = $('#avsBody');
    if (!body) return;
    if (S.view === 'catalog') {
      api('catalog', {}).then(function (r) {
        if (!r.ok) { body.innerHTML = errorBox(r.error); return; }
        S.catalog = r.catalog;
        renderCatalog(body, r.catalog);
      });
      return;
    }
    if (S.view === 'college') {
      api('college', { name: S.college }).then(function (r) {
        if (!r.ok) { body.innerHTML = errorBox(r.error); return; }
        S.catalog = S.catalog || (r.catalog || null);
        renderCollege(body, S.college, r);
      });
      return;
    }
    api('overview', {}).then(function (r) {
      if (!r.ok) { body.innerHTML = errorBox(r.error); return; }
      S.catalog = r.catalog;
      renderOverview(body, r);
    });
  }

  function errorBox(msg) {
    return '<div class="avs-empty"><b>加载失败</b><p>' + esc(msg || '') + '</p></div>';
  }

  /* ---------------- 挂载 ---------------- */
  function mount(root, opts) {
    ROOT = root; OPTS = opts || {};
    root.classList.add('avs');
    root.innerHTML = shell();
    setNav();
    bindCommon();
    var v = OPTS.view || '';
    if (v === 'college' || v === 'catalog' || v === 'overview') S.view = v;
    if (OPTS.college) { S.view = 'college'; S.college = OPTS.college; }
    setNav();
    load();
  }

  window.AttendanceState = { mount: mount, state: S };
})();
