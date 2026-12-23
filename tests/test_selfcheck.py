"""LLM-as-judge 自检测试：LLM 能抓幻觉，异常/离线能降级到规则版。"""
from unittest.mock import MagicMock, patch

from src.nodes import selfcheck_node
from src.schema import SelfCheckResult

BASE = {
    "ticket_id": "T-SC-1",
    "raw_text": "退款多久到账",
    "draft_reply": "您好，退款将在 24 小时内到账。",
    "kb_hits": [{"text": "退款1-3个工作日到账", "source": "退款与售后.md#到账", "score": 0.5}],
    "tool_results": [],
    "confidence": 0.9,
    "missing_info": [],
    "trace": [],
}


def test_llm_judge_flags_hallucination_as_need_human():
    """草稿编造了知识库里没有的'24小时'，LLM 判 fail 应转人工。"""
    verdict = SelfCheckResult(passed=False, issues=["编造了24小时到账，知识库是1-3个工作日"])
    with patch("src.nodes.settings.use_llm", True), patch("src.nodes.get_llm") as mock_llm:
        mock_llm.return_value.with_structured_output.return_value.invoke.return_value = verdict
        out = selfcheck_node(dict(BASE))
    assert out["need_human"] is True
    assert "LLM" not in out["trace"][-1] or "转人工" in out["trace"][-1]
    assert any("24小时" in t for t in out["trace"])


def test_hard_check_overrides_llm_false_pass():
    """LLM 橡皮图章放行编造的「24小时」，确定性硬校验必须能拦下。"""
    verdict = SelfCheckResult(passed=True, issues=[])
    with patch("src.nodes.settings.use_llm", True), patch("src.nodes.get_llm") as mock_llm:
        mock_llm.return_value.with_structured_output.return_value.invoke.return_value = verdict
        out = selfcheck_node(dict(BASE))
    assert out["need_human"] is True
    assert out["hard_check_passed"] is False
    assert any("24小时" in i for i in out["evidence_report"]["issues"])


def test_llm_judge_passes_when_grounded():
    verdict = SelfCheckResult(passed=True, issues=[])
    grounded = dict(BASE, draft_reply="您好，退款将在 1-3 个工作日内到账。")
    with patch("src.nodes.settings.use_llm", True), patch("src.nodes.get_llm") as mock_llm:
        mock_llm.return_value.with_structured_output.return_value.invoke.return_value = verdict
        out = selfcheck_node(grounded)
    assert out["need_human"] is False
    assert out["hard_check_passed"] is True


def test_selfcheck_falls_back_to_rule_on_llm_error():
    """LLM 调用抛异常时，应降级到规则版而不是让图崩掉。"""
    with patch("src.nodes.settings.use_llm", True), patch("src.nodes.get_llm") as mock_llm:
        mock_llm.return_value.with_structured_output.return_value.invoke.side_effect = RuntimeError("timeout")
        out = selfcheck_node(dict(BASE))
    assert "审核[rule]" in out["trace"][-1], "应记录降级到规则质检"
    assert isinstance(out["need_human"], bool)


def test_rule_selfcheck_offline():
    """离线模式：无知识库命中应判转人工。"""
    state = dict(BASE, kb_hits=[], confidence=0.9)
    with patch("src.nodes.settings.use_llm", False):
        out = selfcheck_node(state)
    assert out["need_human"] is True
