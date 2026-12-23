"""多 Agent 结构测试：分诊路由 / 工具权限隔离 / 审核打回重写回环 / 收敛防死循环。

这四条锁的是"多 Agent 不是摆设"的证据链：
路由真派单、权限真收窄、审核真能打回、回环真会收敛。
"""
import uuid
from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage

from src.experts import ACCOUNT, EXPERTS, expert_for
from src.graph import build_graph, run_ticket
from src.nodes import act_node
from src.schema import Category, ClassifyResult, SelfCheckResult


# ------------------------------------------------------------------ 测试替身

class _Invoker:
    def __init__(self, value):
        self.value = value

    def invoke(self, *a, **k):
        return self.value


class FakeLLM:
    """按 schema 分流的假模型：一次实例同时扮演分诊/专家/审核三个角色。

    真实链路里这三个角色调的是同一个模型，但拿的是不同的结构化输出契约——
    所以用 with_structured_output 的 schema 来区分它们，和线上行为一致。
    """

    def __init__(self, classify: ClassifyResult, drafts: list[str],
                 verdicts: list[SelfCheckResult]):
        self.classify = classify
        self.drafts = drafts
        self.verdicts = list(verdicts)
        self.bound_tools: list[str] = []

    def with_structured_output(self, schema):
        if schema is ClassifyResult:
            return _Invoker(self.classify)
        if schema is SelfCheckResult:
            return _Invoker(self.verdicts.pop(0))
        raise AssertionError(f"未预期的 schema: {schema}")

    def invoke(self, *a, **k):
        return AIMessage(content=self.drafts.pop(0) if len(self.drafts) > 1 else self.drafts[0])

    def bind_tools(self, tools):
        self.bound_tools = [t.name for t in tools]
        return self


def _refund_case(drafts, verdicts) -> FakeLLM:
    return FakeLLM(
        classify=ClassifyResult(category=Category.REFUND, confidence=0.9,
                                missing_info=[], reason="退款时效咨询"),
        drafts=drafts,
        verdicts=verdicts,
    )


# ------------------------------------------------------------------ 1. 分诊路由

@pytest.mark.parametrize("category,expected", [
    ("物流异常", "logistics"),
    ("退款售后", "refund"),
    ("账号问题", "account"),
    ("产品使用", "usage"),
    ("其他", "general"),
    ("不存在的分类", "general"),   # 未知分类必须落到综合坐席，不能抛异常
])
def test_triage_routes_to_right_expert(category, expected):
    assert expert_for(category).key == expected


def test_offline_run_reports_expert():
    """离线全链路也要能报出派给了谁，否则前端无法展示协作过程。"""
    out = run_ticket("MA-T1", "我的快递三天没动了，单号 A1002", order_id="A1002")
    assert out.assigned_expert == "logistics"
    assert out.expert_name == "物流专家"
    assert any("分诊" in t for t in out.trace)
    assert any("审核" in t for t in out.trace)


# ------------------------------------------------------------------ 2. 工具权限隔离

def test_account_expert_cannot_bind_order_tool():
    """账号专家不该有查订单的权限——越权读取订单金额是从工具绑定层挡住的。"""
    fake = FakeLLM(ClassifyResult(category=Category.ACCOUNT, confidence=0.9,
                                  missing_info=[]), ["草稿"], [])
    # 带 customer_id 才会进入"绑定工具"分支（无任何上下文时 act 直接跳过）
    state = {"ticket_id": "MA-T2", "raw_text": "登录不上", "category": "账号问题",
             "assigned_expert": "account", "customer_id": "C002",
             "trace": [], "messages": []}
    with patch("src.nodes.settings.use_llm", True), patch("src.nodes.get_llm", return_value=fake):
        act_node(state)
    assert "get_order_status" not in fake.bound_tools
    assert "search_knowledge_base" in fake.bound_tools


def test_usage_expert_only_has_kb_tool():
    """产品使用类与订单、客户画像无关，只保留知识库工具。"""
    fake = FakeLLM(ClassifyResult(category=Category.USAGE, confidence=0.9,
                                  missing_info=[]), ["草稿"], [])
    state = {"ticket_id": "MA-T3", "raw_text": "导出报错", "category": "产品使用",
             "assigned_expert": "usage", "customer_id": "C002",
             "trace": [], "messages": []}
    with patch("src.nodes.settings.use_llm", True), patch("src.nodes.get_llm", return_value=fake):
        act_node(state)
    assert fake.bound_tools == ["search_knowledge_base"]


def test_logistics_expert_keeps_order_tool():
    """对照组：物流专家必须有查订单能力，否则上面的隔离测不出东西。"""
    assert "get_order_status" in EXPERTS["logistics"].tools


# ------------------------------------------------------------------ 3. 审核打回重写（回环）

def test_review_sends_draft_back_to_expert_and_it_revises():
    """审核第一轮判不合格 → 打回专家重写 → 第二轮通过。

    这是多 Agent 的实质价值：如果这里不打回，审核就只是日志。
    """
    fake = _refund_case(
        drafts=["您好，退款 24 小时内到账。", "您好，退款原路退回，1-3 个工作日到账。"],
        verdicts=[SelfCheckResult(passed=False, issues=["编造了24小时到账"]),
                  SelfCheckResult(passed=True, issues=[])],
    )
    with patch("src.nodes.settings.use_llm", True), patch("src.nodes.get_llm", return_value=fake):
        tid = f"MA-RETRY-1-{uuid.uuid4().hex[:8]}"
        out = run_ticket(tid, "退款多久到账", thread_id=tid)

    assert len(out.review_history) == 2, "审核应执行两轮"
    assert out.review_history[0]["passed"] is False
    assert out.review_history[1]["passed"] is True
    assert out.need_human is False
    assert out.draft_reply == "您好，退款原路退回，1-3 个工作日到账。"
    assert any("按打回意见重写" in t for t in out.trace), "轨迹里要能看到重写发生"


def test_review_gives_up_after_max_round():
    """连续不合格且重写次数用尽 → 转人工，不能无限回环。"""
    fake = _refund_case(
        drafts=["第一版 24 小时到账", "第二版 12 小时到账"],
        verdicts=[SelfCheckResult(passed=False, issues=["编造时效"]),
                  SelfCheckResult(passed=False, issues=["仍然编造时效"])],
    )
    with patch("src.nodes.settings.use_llm", True), patch("src.nodes.get_llm", return_value=fake):
        tid = f"MA-RETRY-2-{uuid.uuid4().hex[:8]}"
        out = run_ticket(tid, "退款多久到账", thread_id=tid)

    assert out.need_human is True
    assert out.handoff is not None
    assert len(out.review_history) == 2, "最多重写一次，共两轮审核"


def test_low_confidence_fails_fast_without_retry():
    """置信度不足属于"不可修"，直接转人工——重写十次也是编的。"""
    fake = FakeLLM(
        classify=ClassifyResult(category=Category.OTHER, confidence=0.3, missing_info=[]),
        drafts=["随便答一句"],
        verdicts=[SelfCheckResult(passed=False, issues=["答非所问"])],
    )
    with patch("src.nodes.settings.use_llm", True), patch("src.nodes.get_llm", return_value=fake):
        tid = f"MA-RETRY-3-{uuid.uuid4().hex[:8]}"
        out = run_ticket(tid, "有人吗", thread_id=tid)

    assert out.need_human is True
    assert len(out.review_history) == 1, "不可修的问题不该重写"


# ------------------------------------------------------------------ 4. 结构解耦

def test_each_expert_is_an_independent_subgraph():
    """每个专家都是能单独编译的子图，而不是主图里的 if 分支。"""
    from src.experts import build_specialist

    for spec in EXPERTS.values():
        sub = build_specialist(spec)
        nodes = set(sub.get_graph().nodes.keys())
        assert {"retrieve", "act", "draft"} <= nodes


def test_main_graph_wires_triage_experts_and_review():
    nodes = set(build_graph().get_graph().nodes.keys())
    assert {"triage", "review"} <= nodes
    assert {f"expert_{s.key}" for s in EXPERTS.values()} <= nodes


def test_act_skips_llm_when_no_context_available():
    """无客户号也无订单号时，工具无事可做，必须跳过而不是白跑一次模型。

    多 Agent 把每单 LLM 调用从 3 次抬到 4 次，这类确定无效的调用要收敛掉。
    """
    state = {"ticket_id": "MA-SKIP", "raw_text": "退款多久到账",
             "category": "退款售后", "assigned_expert": "refund",
             "trace": [], "messages": []}
    with patch("src.nodes.settings.use_llm", True), patch("src.nodes.get_llm") as mock_llm:
        out = act_node(state)
    assert not mock_llm.return_value.bind_tools.called, "不该绑定工具、不该调用模型"
    assert any("跳过自主调用" in t for t in out["trace"])
