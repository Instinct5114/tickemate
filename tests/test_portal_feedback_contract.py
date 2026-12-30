"""用户对话门户前端契约：防 null 赋值回退、评价一次收起、人工中间回复与交接边界。"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "web" / "demo.html"


def test_dynamic_panel_value_assignments_are_guarded():
    page = PAGE.read_text(encoding="utf-8")
    # 回归：q-return-reason 仅在可退回状态渲染，直接赋值会抛
    # "Cannot set properties of null (setting 'value')"
    assert "$('q-return-reason').value=" not in page
    assert "$('q-assignee').value=" not in page
    assert "$('q-resolution').value=" not in page
    assert "qrr=$('q-return-reason')" in page
    assert "if(qrr&&prev.returnReason!=null)" in page


def test_portal_feedback_and_takeover_contract():
    page = PAGE.read_text(encoding="utf-8")
    # 评价提交后卡片收起为回执，不再反复弹出；反馈带决策与回复上下文
    assert "renderSatReceipt(queueId, rating);" in page
    assert "if(saved){ renderSatReceipt(queueId, saved.rating); return; }" in page
    assert "decision_id:meta.decisionId||0" in page
    assert "speaker:meta.speaker||'ai'" in page
    # 转人工交接一次性系统卡，不再把 AI 草稿渲染成结论气泡
    assert "className='handoff-card'" in page
    assert "if(d.need_human){" in page
    assert "shownHandoffKey" in page
    # 人工中间回复按事件号逐条下发，接管期不结束、不弹满意度
    assert "queueAction('reply')" in page
    assert "shownReplyKeys['ev:'+rp.event_id]" in page
    assert "if(it.status==='resolved'){" in page
    assert "post('/human/queue/'+id+'/reply'" in page
    # 后游数据联动展示
    assert "chat_feedback" in page
    assert "已联动难例" in page


def test_feedback_buttons_are_optimistic_and_rate_limit_resilient():
    page = PAGE.read_text(encoding="utf-8")
    assert "if(wrap&&wrap.dataset.busy==='1') return;" in page
    assert "chatVotes[key]=next;" in page
    assert "syncVoteButtons(key, wrap);" in page
    assert "非业务额度限制" in page
    assert "r.status===429 && attempt===0" in page
    assert "if(btns.some(b=>b.dataset.busy==='1')) return;" in page
    assert "active.textContent='处理中…'" in page


def test_queue_inputs_and_polling_are_explained_and_throttled():
    page = PAGE.read_text(encoding="utf-8")
    assert "用于回复署名与审计" in page
    assert "用于多轮沟通" in page
    assert "仅点「退回重跑」时生效" in page
    assert "填写顺序：先确认「坐席名」" in page
    assert "setInterval(pollHumanReply, 5000)" in page
    assert "setInterval(refreshSelectedQueue, 5000)" in page
    assert "},8000);" in page
    assert "Date.now()-evalAutoRecheckAt>60000" in page


def test_demo_html_script_syntax():
    if not shutil.which("node"):
        return
    html = PAGE.read_text(encoding="utf-8")
    src = "\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S))
    p = Path(tempfile.gettempdir()) / "tickemate_demo_check.js"
    p.write_text(src, encoding="utf-8")
    r = subprocess.run(["node", "--check", str(p)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[:600]
