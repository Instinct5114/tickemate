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
  /* ---- 视角切换 ---- */
  .tabs{display:flex;gap:8px;margin:0 0 20px}
  .tab{border:1px solid var(--line);background:#fff;color:var(--sub);border-radius:10px;padding:9px 18px;font-size:13px;font-weight:700;cursor:pointer;transition:.15s}
  .tab.active{background:var(--brand);border-color:var(--brand);color:#fff}
  .view{display:none}
  .view.show{display:block}
  /* ---- 用户视角：聊天窗口 ---- */
  .chat-card{max-width:640px;margin:0 auto}
  .chat-head{background:linear-gradient(135deg,var(--brand),var(--brand2));color:#fff;padding:16px 20px;display:flex;align-items:center;gap:12px}
  .chat-head .ava{width:38px;height:38px;border-radius:50%;background:rgba(255,255,255,.25);display:flex;align-items:center;justify-content:center;font-size:18px}
  .chat-head .t{font-size:15px;font-weight:700}
  .chat-head .s{font-size:11px;opacity:.85;margin-top:2px}
  .chat-body{padding:20px;min-height:300px;display:flex;flex-direction:column;gap:12px;background:var(--bg,#f7f8fa)}
  .bubble{max-width:82%;padding:11px 14px;border-radius:14px;font-size:13.5px;white-space:pre-wrap;word-break:break-word}
  .bubble.me{align-self:flex-end;background:#d3ecd9;border-bottom-right-radius:4px;color:#17291d}
  .bubble.bot{align-self:flex-start;background:#fff;border:1px solid var(--line);border-bottom-left-radius:4px}
  .bubble.bot.typing{display:flex;gap:5px;align-items:center;padding:14px 16px}
  .dot{width:7px;height:7px;border-radius:50%;background:#b6bec9;animation:bl 1.2s infinite}
  .dot:nth-child(2){animation-delay:.2s}
  .dot:nth-child(3){animation-delay:.4s}
  @keyframes bl{0%,60%,100%{opacity:.3}30%{opacity:1}}
  .chat-input{display:flex;gap:10px;padding:14px;border-top:1px solid var(--line);background:#fff}
  .chat-input input{flex:1}
  .chat-input button{background:var(--brand);color:#fff;border:none;border-radius:9px;padding:0 20px;font-size:13px;font-weight:700;cursor:pointer}
  .chat-input button:disabled{opacity:.6}
  .notice{align-self:center;background:#fff4d6;color:var(--amber);font-size:12px;border-radius:9px;padding:7px 14px;max-width:85%}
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

  <div class="tabs">
    <button class="tab active" id="tab-staff" onclick="switchView('staff')">🛠 客服工作台</button>
    <button class="tab" id="tab-user" onclick="switchView('user')">💬 用户门户</button>
  </div>

  <div class="view show" id="view-staff">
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
          <div id="ctx-line" style="font-size:12px;color:var(--sub);margin-top:10px;padding:8px 11px;background:#f8fafb;border:1px solid var(--line);border-radius:8px"></div>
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
            <h3>👤 客户画像（坐席上下文）</h3>
            <div class="kv" id="cust"></div>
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
  </div>

  <div class="view" id="view-user">
    <div class="card chat-card">
      <div class="chat-head">
        <div class="ava">🤖</div>
        <div>
          <div class="t">智能客服小 T</div>
          <div class="s">7×24 在线 · 通常 10 秒内回复 · 疑难问题转人工</div>
        </div>
      </div>
      <div id="login-bar" style="padding:10px 16px;background:#f8fafb;border-bottom:1px solid var(--line);font-size:12px;color:var(--sub);display:flex;align-items:center;gap:6px;flex-wrap:wrap">
        <span>👤 当前登录</span>
        <select id="login-user" style="border:1px solid var(--line);border-radius:7px;padding:4px 8px;font:inherit;font-size:12px;color:var(--ink);background:#fff">
          <option value="C002">C002 · 金牌会员</option>
          <option value="C001">C001 · 普通会员</option>
          <option value="C003">C003 · 银牌会员</option>
        </select>
        <span>关联订单</span>
        <select id="login-order" style="border:1px solid var(--line);border-radius:7px;padding:4px 8px;font:inherit;font-size:12px;color:var(--ink);background:#fff"></select>
      </div>
      <div class="chat-body" id="chat-body">
        <div class="bubble bot">您好，我是智能客服小 T，请问有什么可以帮您？</div>
      </div>
      <div class="chat-input">
        <input id="chat-msg" placeholder="描述您遇到的问题，如：我的快递三天没更新了" onkeydown="if(event.key==='Enter')sendUser()">
        <button id="chat-send" onclick="sendUser()">发送</button>
      </div>
    </div>
  </div>

  <div class="foot">Tickemate · LangGraph 7 节点 · 17 项测试 · 20 条评测集 · 离线兜底可运行</div>
</div>

<script>
const $ = id => document.getElementById(id);
function switchView(v){
  $('view-staff').classList.toggle('show', v==='staff');
  $('view-user').classList.toggle('show', v==='user');
  $('tab-staff').classList.toggle('active', v==='staff');
  $('tab-user').classList.toggle('active', v==='user');
}

/* ---------------- 用户视角：聊天 ---------------- */
// 模拟登录态：真实产品里这些由登录会话注入，这里用种子数据模拟。
// 切换客户时联动其名下订单，让"用户带着身份和订单来咨询"这件事可见。
const USER_ORDERS = {
  C001: [{id:'A1001',s:'已签收'},{id:'A1023',s:'已签收'}],
  C002: [{id:'A1002',s:'运输中'},{id:'A1004',s:'已发货'},{id:'A1018',s:'已退货'},{id:'A1031',s:'派送失败'}],
  C003: [{id:'A1003',s:'异常'},{id:'A1020',s:'拦截中'},{id:'A1030',s:'运输中'},{id:'A1041',s:'已发货'}]
};
function onUserChange(){
  const cid = $('login-user').value;
  $('login-order').innerHTML = (USER_ORDERS[cid]||[])
    .map(o=>`<option value="${o.id}">${o.id} · ${o.s}</option>`).join('');
}
onUserChange();  // 初始化订单下拉
// 多轮：按登录客户固定 thread_id，并维护对话历史传给后端，实现"接着上一轮聊"。
// 切换登录客户时重置会话，避免把 A 的对话带到 B。
let convHistory = [];
let currentThread = '';
function resetConversation(){
  convHistory = [];
  currentThread = 'U-' + $('login-user').value + '-' + String(Date.now()).slice(-6);
  $('chat-body').innerHTML = '<div class="bubble bot">您好，我是智能客服小 T，请问有什么可以帮您？</div>';
}
$('login-user').addEventListener('change', ()=>{ onUserChange(); resetConversation(); });
resetConversation();
let userTurn = 0;
function bubble(cls, text){
  const b = document.createElement('div');
  b.className = 'bubble ' + cls;
  b.textContent = text;
  $('chat-body').appendChild(b);
  $('chat-body').scrollTop = 1e6;
  return b;
}
function typingBubble(){
  const b = document.createElement('div');
  b.className = 'bubble bot typing';
  b.innerHTML = '<span class="dot"></span><span class="dot"></span><span class="dot"></span>';
  $('chat-body').appendChild(b);
  $('chat-body').scrollTop = 1e6;
  return b;
}
async function sendUser(){
  const text = $('chat-msg').value.trim();
  if(!text) return;
  $('chat-msg').value = '';
  const btn = $('chat-send');
  btn.disabled = true;
  const myTurn = ++userTurn;
    bubble('me', text);
  const t = typingBubble();
  try{
    // 登录态随消息带给 Agent：客户号 + 当前关联订单。
    // 真实产品里这两项来自会话，不是用户每条消息手打。
    const cid = $('login-user').value;
    const oid = $('login-order').value;
    const r = await fetch('/tickets/process', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({ticket_id:currentThread, thread_id:currentThread, content:text,
        customer_id:cid, order_id:oid, history:convHistory})});
    const d = await r.json();
    if(myTurn !== userTurn) return;   // 已切换到新对话，丢弃过期结果
    t.remove();
    // 用后端返回的完整对话覆盖本地历史，下一轮带上它实现真多轮记忆。
    if(Array.isArray(d.conversation) && d.conversation.length){
      convHistory = d.conversation.map(x=>({role:x.role, content:x.content}));
    }
    // 把"带入的上下文"显性化，让客户知道客服已经看到自己的订单
    if((d.customer_info||d.order_info)){
      let bits=[];
      if(d.customer_info) bits.push(d.customer_info.level+'会员');
      if(d.order_info) bits.push('订单'+d.order_info.order_id+'（'+d.order_info.status+'）');
      const ctx=document.createElement('div');
      ctx.className='notice';
      ctx.textContent='🔒 已识别：'+bits.join(' · ');
      $('chat-body').appendChild(ctx);
      $('chat-body').scrollTop=1e6;
    }
    if(d.need_human){
      bubble('bot', d.draft_reply || '');
      const n = document.createElement('div');
      n.className = 'notice';
      n.textContent = '⚠️ 您的问题已转交人工客服，工作时间内 2 小时内回复您';
      $('chat-body').appendChild(n);
    }else{
      bubble('bot', d.draft_reply || '已收到您的问题，正在为您核实。');
    }
  }catch(e){
    t.remove();
    bubble('bot', '网络开小差了，请稍后再试一次。');
  }finally{
    btn.disabled = false;
  }
}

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
  const ctxBits = [];
  if(d.customer_info) ctxBits.push('客户 '+d.customer_info.customer_id+'（'+d.customer_info.level+'，历史 '+d.customer_info.ticket_count+' 单）');
  if(d.order_info) ctxBits.push('订单 '+d.order_info.order_id+'（'+d.order_info.status+'，¥'+d.order_info.amount+'）');
  $('ctx-line').textContent = ctxBits.length
    ? '📥 本次带入 Agent 的上下文：'+ctxBits.join('　｜　')
    : '📥 本次未带入订单/客户上下文（工单未提供订单号与客户号）';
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
      '金额':o.amount!=null?('¥'+o.amount):'—','发货时间':o.shipped_at||'—','最近轨迹':o.last_trace
    }).map(([k,v])=>'<div class="k">'+k+'</div><div class="v">'+esc(v==null?'—':v)+'</div>').join('')
    : '<div class="v" style="color:var(--sub)">未调用订单工具（工单未提订单号）</div>';
  const c = d.customer_info;
  $('cust').innerHTML = c ? Object.entries({
      '客户号':c.customer_id,'等级':c.level,'历史工单':c.ticket_count+' 条',
      'VIP':c.vip?'是（优先处理）':'否'
    }).map(([k,v])=>'<div class="k">'+k+'</div><div class="v">'+esc(v==null?'—':v)+'</div>').join('')
    : '<div class="v" style="color:var(--sub)">未提供客户号</div>';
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
