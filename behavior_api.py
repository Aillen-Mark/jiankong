"""课堂行为识别 —— API handler + 内嵌前端页面

被 server.py 集成：在 do_GET 的 /api/health 之后加一行
    if behavior_api.handle(self, p, q): return
即可挂载 /api/behavior/* 和 /behavior 前端页面。

数据目录：data/behavior/<key>.json
  key 命名：<教室>-<日期>，如 4211-2026-10-26
  json schema 同 behavior_proto/out_box/seats.json（analyze_seats 的输出）

路由：
  GET /behavior                    前端页面（内嵌 HTML，不依赖 web/ 目录）
  GET /api/behavior/list           列出所有分析结果
  GET /api/behavior/result/<key>   读单个分析结果
"""
import json
import os

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
BEHAVIOR_DIR = os.path.join(DATA, "behavior")


def compute_score(d):
    """课堂状态综合评分。

    基于 on-task 框架（Gettinger 1986, Fisher 1980）：
      on-task 累积时长显著预测学业成绩，正常区间 75-90%，低于 60% 需干预。

    评分项：
      基础分 = on-task% × 100
      扣分   = 睡眠风险×3 + 主动脱离×2 + 早退×1 + 迟到×1
      加分   = 全程在座率≥80% 加3分（出勤稳定）

    等级映射：
      ≥85 优秀  70-84 良好  55-69 一般  <55 需关注
    """
    ot = d.get("overall_on_task", 0) or 0
    es = d.get("engagement_summary", {})
    ss = d.get("seat_summary", {})
    real = d.get("real_seats", 0)

    score = ot * 100
    score -= es.get("睡眠风险", 0) * 3
    score -= es.get("主动脱离", 0) * 2
    score -= ss.get("早退离座", 0)
    score -= ss.get("迟到入场", 0)
    if real > 0 and ss.get("全程在座", 0) / real >= 0.8:
        score += 3
    score = max(0, min(100, int(round(score))))

    if score >= 85:
        grade, color = "优秀", "#3cad4b"
    elif score >= 70:
        grade, color = "良好", "#1890ff"
    elif score >= 55:
        grade, color = "一般", "#faad14"
    else:
        grade, color = "需关注", "#f5222d"

    return {"score": score, "grade": grade, "color": color,
            "breakdown": {
                "base": round(ot * 100, 1),
                "sleep_penalty": -es.get("睡眠风险", 0) * 3,
                "active_penalty": -es.get("主动脱离", 0) * 2,
                "early_penalty": -ss.get("早退离座", 0),
                "late_penalty": -ss.get("迟到入场", 0),
                "attendance_bonus": 3 if (real > 0 and ss.get("全程在座", 0) / real >= 0.8) else 0,
            }}


def list_results():
    """列出 data/behavior/ 下所有分析结果的摘要。"""
    if not os.path.isdir(BEHAVIOR_DIR):
        return {"results": [], "dir": BEHAVIOR_DIR, "exists": False}
    files = sorted(f for f in os.listdir(BEHAVIOR_DIR) if f.endswith(".json"))
    results = []
    for f in files:
        key = f[:-5]
        try:
            with open(os.path.join(BEHAVIOR_DIR, f), encoding="utf-8") as fh:
                d = json.load(fh)
            m = d.get("metrics", {})
            sc = compute_score(d)
            results.append({
                "key": key,
                "file": f,
                "meta": d.get("meta", {}),
                "nframes": d.get("nframes", 0),
                "total_slots": d.get("total_slots", 0),
                "real_seats": d.get("real_seats", 0),
                "summary": d.get("seat_summary", {}),
                "standing_count": d.get("standing_count", 0),
                "attendance_median": m.get("attendance_median", 0),
                "attendance_range": [m.get("attendance_min", 0),
                                     m.get("attendance_max", 0)],
                "min_streak": d.get("min_streak", 3),
                "overall_on_task": d.get("overall_on_task"),
                "engagement_summary": d.get("engagement_summary", {}),
                "on_task_median": m.get("on_task_median", 0),
                "risk_median": m.get("risk_median", 0),
                "score": sc["score"],
                "grade": sc["grade"],
                "grade_color": sc["color"],
            })
        except (ValueError, KeyError):
            continue
    return {"results": results, "dir": BEHAVIOR_DIR, "exists": True}


def load_result(key):
    """读单个分析结果的完整 json。"""
    # 防 path traversal
    key = key.replace("..", "").replace("/", "").replace("\\", "")
    path = os.path.join(BEHAVIOR_DIR, key + ".json")
    if not os.path.isfile(path):
        return {"error": "not found", "key": key}
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    sc = compute_score(d)
    d["score"] = sc["score"]
    d["grade"] = sc["grade"]
    d["grade_color"] = sc["color"]
    d["score_breakdown"] = sc["breakdown"]
    return d


def handle(handler, path, query):
    """路由分发。返回 True 表示已处理，False 表示不归 behavior 管。"""
    if path in ("/behavior", "/behavior/"):
        handler.send_bytes(PAGE_HTML.encode("utf-8"), "text/html; charset=utf-8")
        return True
    if path == "/api/behavior/list":
        handler.send_json(list_results())
        return True
    if path.startswith("/api/behavior/result/"):
        key = path[len("/api/behavior/result/"):]
        handler.send_json(load_result(key))
        return True
    return False


# ---------- 内嵌前端页面（不依赖缺失的 web/ 目录）----------

PAGE_HTML = r"""<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>课堂行为分析</title>
<style>
*{box-sizing:border-box}
body{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
margin:0;background:#f5f5f5;color:#222;display:flex;flex-direction:column;min-height:100vh}
header{background:#1f4e79;color:#fff;padding:12px 22px;display:flex;align-items:center;gap:16px}
header a{color:#bcd;font-size:13px;text-decoration:none}
header a:hover{color:#fff}
.wrap{display:flex;flex:1;max-width:1200px;margin:0 auto;width:100%}
.sidebar{width:280px;border-right:1px solid #e0e0e0;padding:12px;overflow-y:auto;max-height:calc(100vh - 50px)}
.main{flex:1;padding:16px 22px;overflow-y:auto;max-height:calc(100vh - 50px)}
.item{background:#fff;border:1px solid #e8e8e8;border-radius:6px;padding:10px 12px;margin-bottom:8px;
cursor:pointer;transition:.15s}
.item:hover{border-color:#1f4e79;box-shadow:0 1px 4px rgba(0,0,0,.1)}
.item.active{border-color:#1f4e79;background:#e8f0fe}
.item h4{margin:0 0 4px;font-size:14px}
.item .meta{font-size:11px;color:#888}
.badge{display:inline-block;padding:2px 8px;margin:1px;border:1px solid;border-radius:10px;font-size:11px}
.badge.s-full{border-color:#3cad4b;color:#2a7d33}
.badge.s-early{border-color:#5050dc;color:#3a3a9c}
.badge.s-late{border-color:#00c8ff;color:#0080a0}
.badge.s-short{border-color:#a0a0a0;color:#666}
.badge.s-inter{border-color:#c8a03c;color:#9a7820}
.badge.stand{border-color:#00c8ff;color:#0080a0;background:#e6f9ff}
section{background:#fff;border-radius:8px;padding:14px 18px;margin-bottom:14px;
box-shadow:0 1px 3px rgba(0,0,0,.08)}
h2{font-size:15px;border-left:3px solid #1f4e79;padding-left:8px;margin:0 0 10px}
table{border-collapse:collapse;width:100%;font-size:13px}
td,th{padding:5px 8px;border-bottom:1px solid #eee;text-align:left}
th{background:#f7f7f9;font-weight:600}
.seq{white-space:nowrap}
.bk{display:inline-block;width:14px;height:14px;margin-right:1px;border-radius:2px;vertical-align:middle}
.bk.on{background:#3cad4b}.bk.off{background:#eee;border:1px solid #ddd}
.tag{display:inline-block;padding:2px 8px;border-radius:3px;color:#fff;font-size:11px}
.tag.t-full{background:#3cad4b}.tag.t-early{background:#5050dc}.tag.t-late{background:#00c8ff}
.tag.t-short{background:#a0a0a0}.tag.t-inter{background:#c8a03c}
.note{background:#fff7e6;border:1px solid #ffd591;border-radius:6px;padding:8px 12px;font-size:12px;color:#874d00}
.empty{color:#999;text-align:center;padding:40px}
.metric{display:inline-block;margin-right:20px;font-size:13px}
.metric b{color:#1f4e79;font-size:20px}
svg{vertical-align:middle}
</style></head><body>
<header>
<b>课堂行为分析</b>
<a href="/">← 返回主系统</a>
</header>
<div class="wrap">
<div class="sidebar" id="list"><div class="empty">加载中…</div></div>
<div class="main" id="detail"><div class="empty">从左侧选择一条记录</div></div>
</div>
<script>
const TCOLOR={"\u5168\u7a0b\u5728\u5ea7":"#3cad4b","\u8fdf\u5230\u5165\u573a":"#00c8ff",
"\u65e9\u9000\u79bb\u5ea7":"#5050dc","\u77ed\u6682\u51fa\u73b0":"#a0a0a0",
"\u95f4\u6b47\u5728\u5ea7":"#c8a03c"};
function badge(k,v,cls){return '<span class="badge '+cls+'">'+k+' '+v+'</span>'}
function fetchJSON(u){return fetch(u).then(r=>r.json())}
function loadList(){
  fetchJSON('/api/behavior/list').then(d=>{
    if(!d.results||!d.results.length){
      document.getElementById('list').innerHTML='<div class="empty">data/behavior/ 下暂无结果<br><br>先跑一次行为分析生成 JSON 放入该目录</div>';
      return;
    }
    document.getElementById('list').innerHTML=d.results.map(r=>{
      let s=r.summary||{};
      let bs=Object.entries(s).filter(([k,v])=>v).map(([k,v])=>{
        let cls=k.includes('\u5168\u7a0b')?'s-full':k.includes('\u65e9\u9000')?'s-early':
               k.includes('\u8fdf\u5230')?'s-late':k.includes('\u77ed\u6682')?'s-short':'s-inter';
        return badge(k,v,cls);
      }).join('');
      if(r.standing_count) bs+=badge('\u7ad9\u7acb',r.standing_count,'stand');
      return '<div class="item" onclick="loadDetail(\''+r.key+'\')">'+
        '<h4>'+r.key+'</h4>'+
        '<div class="meta">'+r.nframes+'\u5e27 \u00b7 \u771f\u5b9e\u5ea7\u4f4d'+r.real_seats+
        ' \u00b7 \u4e2d\u4f4d'+r.attendance_median+'\u4eba</div>'+
        '<div style="margin-top:4px">'+bs+'</div></div>';
    }).join('');
  });
}
function loadDetail(key){
  document.querySelectorAll('.item').forEach(e=>e.classList.remove('active'));
  fetchJSON('/api/behavior/result/'+key).then(d=>{
    if(d.error){document.getElementById('detail').innerHTML='<div class="empty">'+d.error+'</div>';return;}
    let m=d.metrics||{};
    let seats=d.seats||[];
    // 汇总徽章
    let summary=(d.seat_summary||{});
    let sb=Object.entries(summary).filter(([k,v])=>v).map(([k,v])=>
      '<span class="badge '+(k.includes('\u5168\u7a0b')?'s-full':k.includes('\u65e9\u9000')?'s-early':
       k.includes('\u8fdf\u5230')?'s-late':k.includes('\u77ed\u6682')?'s-short':'s-inter')+'">'+k+' '+v+'</span>').join('');
    // 早退/迟到/间歇名单
    let evts=seats.filter(s=>['\u65e9\u9000\u79bb\u5ea7','\u8fdf\u5230\u5165\u573a','\u95f4\u6b47\u5728\u5ea7'].includes(s.type));
    let evtRows=evts.map(s=>{
      let blocks=(s.present||[]).map(p=>'<span class="bk '+(p?'on':'off')+'"></span>').join('');
      let tc=TCOLOR[s.type]||'#888';
      return '<tr><td><span class="tag" style="background:'+tc+'">'+s.type+'</span></td>'+
        '<td>('+Math.round(s.cx)+', '+Math.round(s.cy)+')</td>'+
        '<td class="seq">'+blocks+'</td><td>'+s.count+'/'+d.nframes+'\u5e27</td></tr>';
    }).join('');
    // 全量座位时序
    let allRows=seats.map((s,i)=>{
      let blocks=(s.present||[]).map(p=>'<span class="bk '+(p?'on':'off')+'"></span>').join('');
      let tc=TCOLOR[s.type]||'#888';
      return '<tr><td>'+(i+1)+'</td><td>('+Math.round(s.cx)+','+Math.round(s.cy)+')</td>'+
        '<td><span class="tag" style="background:'+tc+'">'+s.type+'</span></td>'+
        '<td class="seq">'+blocks+'</td><td>'+s.count+'/'+d.nframes+'</td></tr>';
    }).join('');
    // 趋势 SVG
    let att=m.attendance_series||[];
    let svg='';
    if(att.length){
      let lo=Math.min(...att),hi=Math.max(...att),rng=hi-lo||1,W=600,H=140,pad=34;
      let pts=att.map((v,i)=>[pad+(W-2*pad)*i/(att.length-1||1),H-pad-(H-2*pad)*(v-lo)/rng,v]);
      let med=att.slice().sort((a,b)=>a-b)[att.length>>1];
      let my=H-pad-(H-2*pad)*(med-lo)/rng;
      svg='<svg width="'+W+'" height="'+H+'" viewBox="0 0 '+W+' '+H+'">'+
        '<line x1="'+pad+'" y1="'+my.toFixed(0)+'" x2="'+(W-pad)+'" y2="'+my.toFixed(0)+'" stroke="#ccc" stroke-dasharray="4"/>'+
        '<text x="'+(W-pad-50)+'" y="'+(my-4).toFixed(0)+'" font-size="11" fill="#999">\u4e2d\u4f4d '+med+'</text>'+
        '<polyline points="'+pts.map(p=>p[0].toFixed(0)+','+p[1].toFixed(0)).join(' ')+'" fill="none" stroke="#1f4e79" stroke-width="2"/>'+
        pts.map(p=>'<circle cx="'+p[0].toFixed(0)+'" cy="'+p[1].toFixed(0)+'" r="3" fill="#1f4e79"/>').join('')+
        '<text x="6" y="'+(H-8)+'" font-size="11" fill="#666">\u5728\u5ea7\u4eba\u6570\uff1amin='+lo+' max='+hi+'</text></svg>';
    }
    let standEvts=d.standing_events||[];
    let standHtml=standEvts.length?'<div style="margin-top:8px">'+
      standEvts.map(e=>'<span class="badge stand">\u7ad9\u7acb \u8fde\u7eed'+e.max_streak+'\u5e27 ('+Math.round(e.cx)+','+Math.round(e.cy)+')</span>').join('')+
      '</div>':'';
    document.getElementById('detail').innerHTML=
      '<h2 style="margin-bottom:10px">'+key+'</h2>'+
      '<div class="note">\u68c0\u6d4b\u6846\u51e0\u4f55 + \u5e27\u95f4\u5dee\u5206 \u00b7 \u81ea\u9002\u5e94\u53bb\u6296\u8fde\u7eed\u2265'+d.min_streak+'\u5e27 \u00b7 \u771f\u5b9e\u5ea7\u4f4d\u95e8\u69db\u2265'+d.seat_thresh+'\u5e27 \u00b7 \u25a0=\u5728\u5ea7 \u25a1=\u7a7a</div>'+
      '<section><h2>\u4e8b\u4ef6\u6c47\u603b\uff08'+d.nframes+'\u5e27\uff0c'+d.total_slots+'\u69fd\uff0c\u771f\u5b9e\u5ea7\u4f4d'+d.real_seats+'\uff09</h2>'+sb+standHtml+'</section>'+
      (svg?'<section><h2>\u5728\u5ea7\u4eba\u6570\u8d8b\u52bf</h2>'+svg+
        '<div style="margin-top:8px"><span class="metric"><b>'+(m.attendance_median||0)+'</b>\u4e2d\u4f4d</span>'+
        '<span class="metric"><b>'+(m.attendance_min||0)+'</b>\u6700\u4f4e</span>'+
        '<span class="metric"><b>'+(m.attendance_max||0)+'</b>\u6700\u9ad8</span></div></section>':'')+
      (evtRows?'<section><h2>\u65e9\u9000 / \u8fdf\u5230 / \u95f4\u6b47 \u540d\u5355</h2>'+
        '<table><tr><th>\u4e8b\u4ef6</th><th>\u4f4d\u7f6e</th><th>\u65f6\u5e8f</th><th>\u5728\u5ea7</th></tr>'+evtRows+'</table></section>':'')+
      '<section><h2>\u5168\u91cf\u5ea7\u4f4d\u65f6\u5e8f</h2>'+
      '<table><tr><th>#</th><th>\u4f4d\u7f6e</th><th>\u7c7b\u578b</th><th>\u65f6\u5e8f</th><th>\u5728\u5ea7</th></tr>'+allRows+'</table></section>';
  });
}
loadList();
</script>
</body></html>"""
