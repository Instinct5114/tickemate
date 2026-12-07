"""演示首页：单端口 FastAPI 自带的可交互工单处理界面。

设计目的：面试官打开一个链接就能看到 Agent 的完整处理链路，
不需要单独部署 Streamlit（在线发布只支持单端口）。

页面通过同源 fetch 调用 /tickets/process 等接口，不依赖任何外部 CDN。
"""
DEMO_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Tickemate · 智能工单处理 Agent</title>
<style>
  :root{
    --bg:#f5f7fa; --card:#ffffff; --ink:#1f2733; --sub:#6b7684;
    --line:#e6eaf0; --brand:#1f883d; --brand2:#2ea043;
    --blue:#0969da; --amber:#bf8700; --red:#cf222e; --shadow:0 1px 3px rgba(16,24,40,.06),0 8px 24px rgba(16,24,40,.05);
  }
  *{box-sizing:border-box;margin:0;padding:0}
  body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;background:var(--bg);color:var(--ink);line-height:1.6;-webkit-font-smoothing:antialiased}
  .wrap{max-width:1120px;margin:0 auto;padding:32px 20px 64px}
  header{display:flex;align-items:center;gap:14px;margin-bottom:8px}
  .logo{width:44px;height:44px;border-radius:12px;background:linear-gradient(135deg,var(--brand),var(--brand2));display:flex;align-items:center;justify-content:center;color:#fff;font-size:22px;font-weight:800;box-shadow:var(--shadow)}
  h1{font-size:24px;font-weight:750;letter-spacing:-.3px}
  .tagline{color:var(--sub);font-size:14px;margin-top:2px}
  .chips{display:flex;flex-wrap:wrap;gap:7px;margin:18px 0 26px}
  .chip{background:#fff;border:1px solid var(--line);border-radius:999px;padding:5px 12px;font-size:12px;color:var(--sub);font-weight:600}
  .chip b{color:var(--ink)}
  .grid{display:grid;grid-template-columns:400px 1fr;gap:20px;align-items:start}
  .card{background:var(--card);border:1px solid var(--line);border-radius:14px;box-shadow:var(--shadow);overflow:hidden}
  .card h2{font-size:14px;font-weight:700;padding:15px 18px;border-bottom:1px solid var(--line);display:flex;align-items:center;gap:8px}
  .card h2 .n{width:20px;height:20px;border-radius:6px;background:var(--brand);color:#fff;font-size:11px;display:flex;align-items:center;justify-content:center;font-weight:700}
  .card .body{padding:18px}
  label{display:block;font-size:12px;font-weight:700;color:var(--sub);margin:0 0 6px}
  input,textarea{width:100%;border:1px solid var(--line);border-radius:9px;padding:10px 12px;font-size:13px;font-family:inherit;color:var(--ink);background:#fff;transition:border-color .15s}
  input:focus,textarea:focus{outline:none;border-color:var(--brand2);box-shadow:0 0 0 3px rgba(46,160,67,.12)}
  textarea{resize:vertical;min-height:96px;margin-bottom:14px}
  .row{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:14px}
  .examples{margin:4px 0 16px}
  .examples span{font-size:12px;color:var(--sub);font-weight:600}
  .ex-btns{display:flex;flex-wrap:wrap;gap:7px;margin-top:8px}
  .ex-btn{background:#f0f6f2;border:1px solid #d6e8dc;color:var(--brand);border-radius:8px;padding:6px 10px;font-size:12px;cursor:pointer;font-weight:600;transition:.15s}
  .ex-btn:hover{background:#e3f1e8}
  button.primary{width:100%;background:var(--brand);color:#fff;border:none;border-radius:10px;padding:12px;font-size:14px;font-weight:700;cursor:pointer;transition:.15s}
  button.primary:hover{background:var(--brand2)}
  button.primary:disabled{opacity:.6;cursor:wait}
  .empty{color:var(--sub);font-size:13px;text-align:center;padding:48px 20px}
  .empty .big{font-size:34px;margin-bottom:10px;opacity:.5}
  .result{display:none}
  .result.show{display:block}
  .badge{display:inline-flex;align-items:center;gap:6px;border-radius:999px;padding:4px 11px;font-size:12px;font-weight:700}
  .badge.green{background:#e6f4ea;color:var(--brand)}
  .badge.amber{background:#fff4d6;color:var(--amber)}
  .headline{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:16px}
  .conf{font-size:12px;color:var(--sub)}
  .conf b{color:var(--ink);font-size:14px}
  .sec{margin-bottom:16px}
  .sec h3{font-size:12px;font-weight:700;color:var(--sub);text-transform:uppercase;letter-spacing:.5px;margin-bottom:8px;display:flex;align-items:center;gap:6px}
  .draft{background:#f0fbf3;border:1px solid #d6efdd;border-radius:10px;padding:14px 16px;font-size:13.5px;color:#1a2b20;white-space:pre-wrap}
  .kv{display:grid;grid-template-columns:96px 1fr;gap:6px 12px;font-size:13px}
  .kv .k{color:var(--sub);font-weight:600}
  .kv .v{color:var(--ink)}
  .trace{list-style:none;border-left:2px solid var(--line);margin-left:6px;padding-left:18px}
  .trace li{position:relative;font-size:12.5px;color:var(--ink);padding:4px 0}
  .trace li::before{content:"";position:absolute;left:-25px;top:10px;width:9px;height:9px;border-radius:50%;background:var(--brand2);border:2px solid #fff;box-shadow:0 0 0 1px var(--brand2)}
  .kb{background:#f6f8fb;border:1px solid var(--line);border-radius:9px;padding:11px 13px;font-size:12.5px;margin-bottom:8px}
  .kb .src{color:var(--blue);font-weight:700;font-size:11px;margin-bottom:4px}
  .kb .sc{float:right;color:var(--sub);font-size:11px}
  .err{background:#fff0f0;border:1px solid #ffd0d0;color:var(--red);border-radius:9px;padding:12px 14px;font-size:13px}
  .foot{text-align:center;color:var(--sub);font-size:12px;margin-top:28px}
  .spin{display:inline-block;width:14px;height:14px;border:2px solid rgba(255,255,255,.4);border-top-color:#fff;border-radius:50%;animation:sp .7s linear infinite;vertical-align:-2px;margin-right:7px}
  @keyframes sp{to{transform:rotate(360deg)}}
  @media(max-width:860px){.grid{grid-template-columns:1fr}}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="logo">T</div>
    <div>
      <h1>Tickemate · 智能工单处理 Agent</h1>
      <div class="tagline">从客户描述到可发送回复：自动分类 → 知识库检索 → 工具调用 → 草稿生成 → 置信度路由 → 人工兜底</div>
    </div>
  </header>
  <div class="chips">
    <span class="chip"><b>LangGraph</b> 7 节点状态图</span>
    <span class="chip"><b>RAG</b> Chroma 检索</span>
    <span class="chip"><b>Function Calling</b> 4 工具</span>
    <span class="chip"><b>置信度路由</b> 低置信转人工</span>
    <span class="chip"><b>FastAPI</b> 接口服务</span>
    <span class="chip"><b>SQLite</b> 多轮记忆</span>
  </div>

  <div class="grid">
    <div class="card">
      <h2><span class="n">1</span>提交一张工单</h2>
      <div class="body">
        <div class="examples">
          <span>试试示例：</span>
          <div class="ex-btns">
            <button class="ex-btn" data-t="物流异常">物流未更新</button>
            <button class="ex-btn" data-t="退款">退款到账</button>
            <button class="ex-btn" data-t="模糊">模糊咨询（转人工）</button>
          </div>
        </div>
        <div class="row">
          <div><label>工单号</label><input id="tid" value="T-DEMO-001"></div>
          <div><label>客户号（可选）</label><input id="cid" placeholder="C001"></div>
        </div>
        <div style="margin-bottom:14px"><label>订单号（可选）</label><input id="oid" placeholder="A1001"></div>
        <label>客户原始描述</label>
        <textarea id="content" placeholder="例如：我的订单显示已发货，但物流信息三天没更新了，能帮我查一下吗？"></textarea>
        <button class="primary" id="go">开始处理工单</button>
      </div>
    </div>

    <div class="card">
      <h2><span class="n">2</span>Agent 处理结果</h2>
      <div class="body">
        <div class="empty" id="empty">
          <div class="big">🤖</div>
          <div>填写左侧工单并点击「开始处理」<br>实时查看 Agent 的每一步决策</div>
        </div>
        <div class="result" id="result">
          <div class="headline">
            <span class="badge green" id="cat">分类</span>
            <span class="conf">置信度 <b id="conf">—</b></span>
            <span class="badge amber" id="route" style="display:none">转人工</span>
          </div>
          <div class="sec">
            <h3>✉️ 回复草稿</h3>
            <div class="draft" id="draft"></div>
          </div>
          <div class="sec" id="handoff-sec" style="display:none">
            <h3>🙋 人工交接单</h3>
            <div class="draft" id="handoff" style="background:#fff8ec;border-color:#ffe1a8"></div>
          </div>
          <div class="sec">
            <h3>🔍 知识库命中</h3>
            <div id="kb"></div>
          </div>
          <div class="sec">
            <h3>📦 订单信息（工具调用）</h3>
            <div class="kv" id="order"></div>
          </div>
          <div class="sec">
            <h3>🧭 节点执行轨迹</h3>
            <ul class="trace" id="trace"></ul>
          </div>
        </div>
      </div>
    </div>
  </div>
  <div class="foot">Tickemate · LangGraph 7 节点 · 17 项测试 · 20 条评测集 · 离线兜底可运行</div>
</div>

<script>
const $ = id => document.getElementById(id);
const EXAMPLES = {
  "物流异常": {cid:"C001", oid:"A1001", text:"你好，我的订单 A1001 显示已发货，但是物流信息三天没更新了，能帮我查一下吗？"},
  "退款":     {cid:"C002", oid:"", text:"我上周买的商品想申请退款，请问多久能到账？需要我做什么？"},
  "模糊":     {cid:"", oid:"", text:"你们那个东西到底怎么弄啊，我搞不明白"}
};
document.querySelectorAll('.ex-btn').forEach(b=>b.onclick=()=>{
  const e = EXAMPLES[b.dataset.t];
  $('cid').value=e.cid; $('oid').value=e.oid; $('content').value=e.text;
});
$('go').onclick = async () => {
  const content = $('content').value.trim();
  if(content.length < 2){ alert('请填写客户描述'); return; }
  const btn = $('go');
  btn.disabled = true;
  btn.innerHTML = '<span class="spin"></span>处理中…';
  $('empty').style.display = 'none';
  $('result').classList.remove('show');
  try{
    const payload = {ticket_id:$('tid').value||'T-DEMO-001', content,
      customer_id:$('cid').value||null, order_id:$('oid').value||null};
    const r = await fetch('/tickets/process',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
    if(!r.ok){ const e=await r.json().catch(()=>({detail:r.statusText})); throw new Error(e.detail||'请求失败'); }
    const d = await r.json();
    render(d);
  }catch(err){
    $('result').classList.add('show');
    $('empty').style.display='none';
    document.querySelector('.headline').innerHTML='<div class="err">处理失败：'+esc(err.message)+'</div>';
  }finally{
    btn.disabled=false; btn.textContent='开始处理工单';
  }
};
function esc(s){return String(s).replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));}
function render(d){
  $('result').classList.add('show');
  $('empty').style.display='none';
  $('cat').textContent = '分类：' + (d.category||'—');
  $('conf').textContent = d.confidence!=null ? (d.confidence*100).toFixed(0)+'%' : '—';
  const route = $('route');
  if(d.need_human){ route.style.display='inline-flex'; }
  else{ route.style.display='none'; }
  $('draft').textContent = d.draft_reply || '（无草稿）';
  if(d.need_human && d.handoff){
    $('handoff-sec').style.display='block';
    $('handoff').innerHTML = handoffHtml(d.handoff);
  }else{ $('handoff-sec').style.display='none'; }
  const kb = $('kb');
  kb.innerHTML = (d.kb_hits||[]).map(h=>
    '<div class="kb"><span class="sc">score '+Number(h.score||0).toFixed(3)+'</span><div class="src">'+esc(h.source||'')+'</div>'+esc(h.text||'')+'</div>'
  ).join('') || '<div style="color:var(--sub);font-size:12px">未命中知识库</div>';
  const o = d.order_info;
  $('order').innerHTML = o ? Object.entries({
      '订单号':o.order_id,'客户号':o.customer_id,'状态':o.status,
      '金额':o.amount!=null?('¥'+o.amount):'—','最近轨迹':o.last_trace
    }).map(([k,v])=>'<div class="k">'+k+'</div><div class="v">'+esc(v==null?'—':v)+'</div>').join('')
    : '<div class="v" style="color:var(--sub)">未调用订单工具</div>';
  $('trace').innerHTML = (d.trace||[]).map(t=>'<li>'+esc(t)+'</li>').join('');
}
function handoffHtml(h){
  if(typeof h==='string') return esc(h);
  const rows = {
    '工单号':h.ticket_id,'分类':h.category,'原因':h.reason,
    '置信度':h.confidence!=null?h.confidence:'—',
    '开场话术':h.suggested_opening,'建议动作':h.suggested_action
  };
  return Object.entries(rows).filter(([k,v])=>v).map(([k,v])=>'<b>'+k+'：</b>'+esc(v)).join('<br>');
}
</script>
</body>
</html>
"""
