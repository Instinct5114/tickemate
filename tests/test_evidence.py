"""审核依据锚定测试：编造必拦、合法放行、证据链可追溯、LLM 不能覆盖硬校验。"""
import uuid
from unittest.mock import patch

from langchain_core.messages import AIMessage

from src.evidence import hard_check, normalize
from src.graph import run_ticket
from src.schema import Category, ClassifyResult, SelfCheckResult

KB_HITS = [
    {"text": "退款提交后1-3个工作日原路退回，具体到账时间以银行为准。",
     "source": "退款与售后.md#退款到账时间", "score": 0.9},
]
TOOLS = [
    {"tool": "get_order_status", "result": {"order_id": "A1002", "amount": "299元", "status": "运输中"}},
]


def test_normalize_unifies_fullwidth_and_range():
    assert normalize("１～３ 个工作日") == normalize("1-3个工作日")
    assert normalize("1至3个工作日") == "1-3个工作日"


def test_fabricated_duration_is_detected():
    r = hard_check("您好，退款将在 24 小时内到账。", KB_HITS)
    assert r.passed is False
    assert any(c.kind == "duration" and c.text == "24小时" and not c.anchored for c in r.claims)
    assert any("24小时" in i for i in r.issues)


def test_fabricated_money_is_detected():
    r = hard_check("我们可以赔付您 500 元作为补偿。", KB_HITS)
    assert r.passed is False
    assert any(c.kind == "money" and c.text == "500元" and not c.anchored for c in r.claims)


def test_fabricated_commitment_is_detected():
    r = hard_check("请您放心，我们保证全额赔付。", KB_HITS)
    assert r.passed is False
    assert any(c.kind == "commitment" and c.text == "保证" and not c.anchored for c in r.claims)


def test_negated_commitment_not_flagged():
    """「没法直接给您保证」是在拒绝承诺，不该被当成编造承诺拦截。"""
    r = hard_check("抱歉，赔付金额这块我这边没法直接给您保证，需要核实。", KB_HITS)
    assert r.passed is True
    assert not any(c.kind == "commitment" for c in r.claims)


def test_unconditional_commitment_still_flagged():
    """「无条件保证」不能被误当成否定语境放行。"""
    r = hard_check("我们无条件保证赔付。", KB_HITS)
    assert r.passed is False
    assert any(c.text == "保证" and not c.anchored for c in r.claims)


def test_grounded_duration_passes_with_evidence_chain():
    r = hard_check("您好，退款将在 1 ~ 3 个工作日内到账。", KB_HITS)
    assert r.passed is True
    assert r.issues == []
    c = r.claims[0]
    assert c.anchored is True
    assert c.text == "1-3个工作日"
    assert c.source == "退款与售后.md#退款到账时间"
    assert "1-3个工作日" in c.evidence_excerpt


def test_tool_result_is_valid_evidence():
    r = hard_check("您的订单金额为 299 元，当前运输中。", [], TOOLS)
    assert r.passed is True
    assert r.claims[0].source == "tool:get_order_status"


def test_markdown_and_source_tag_rejected():
    r = hard_check("**您好**，退款1-3个工作日到账。[来源：退款与售后.md]", KB_HITS)
    assert r.passed is False
    assert any("Markdown" in i for i in r.issues)
    assert any("来源" in i for i in r.issues)


def test_order_number_not_treated_as_fact():
    """纯数字订单号不带单位，不该被误判为需要锚定的金额/时效。"""
    r = hard_check("您的订单 A1002 已受理，退款1-3个工作日到账。", KB_HITS)
    assert r.passed is True


def test_empty_draft_rejected():
    r = hard_check("", KB_HITS)
    assert r.passed is False
    assert "草稿为空" in r.issues


def test_selfcheck_reports_evidence_in_history():
    from src.nodes import selfcheck_node

    state = {
        "ticket_id": "EV-1", "raw_text": "退款多久到账",
        "draft_reply": "您好，退款将在 24 小时内到账。",
        "kb_hits": KB_HITS, "tool_results": [],
        "confidence": 0.9, "missing_info": [], "trace": [],
    }
    with patch("src.nodes.settings.use_llm", False):
        out = selfcheck_node(state)
    assert out["need_human"] is True
    ev = out["review_history"][0]["evidence"]
    assert ev["passed"] is False
    assert ev["total_claims"] == 1 and ev["anchored"] == 0
    assert len(ev["unanchored"]) == 1


class _Invoker:
    def __init__(self, value):
        self.value = value

    def invoke(self, *a, **k):
        return self.value


class _FakeLLM:
    def __init__(self):
        self.drafts = ["您好，退款 24 小时内到账。", "您好，退款 1-3 个工作日内到账。"]
        self.verdicts = [SelfCheckResult(passed=False, issues=["编造时效"]),
                         SelfCheckResult(passed=True, issues=[])]

    def with_structured_output(self, schema):
        if schema is ClassifyResult:
            return _Invoker(ClassifyResult(category=Category.REFUND, confidence=0.9,
                                           missing_info=[], reason="退款时效咨询"))
        if schema is SelfCheckResult:
            return _Invoker(self.verdicts.pop(0))
        raise AssertionError(f"未预期的 schema: {schema}")

    def invoke(self, *a, **k):
        return AIMessage(content=self.drafts.pop(0) if len(self.drafts) > 1 else self.drafts[0])

    def bind_tools(self, tools):
        return self


def test_end_to_end_revision_with_evidence_chain():
    """审核打回重写：第一版编造时效被硬校验拦，第二版凭原文证据链通过。"""
    tid = f"EV-E2E-{uuid.uuid4().hex[:8]}"
    with patch("src.nodes.settings.use_llm", True), patch("src.nodes.get_llm", return_value=_FakeLLM()):
        out = run_ticket(tid, "退款多久到账", thread_id=tid)

    assert len(out.review_history) == 2
    assert out.review_history[0]["evidence"]["passed"] is False
    assert out.review_history[1]["evidence"]["passed"] is True
    assert out.review_history[1]["evidence"]["anchored"] >= 1
    assert out.need_human is False
    assert out.evidence_report["passed"] is True
