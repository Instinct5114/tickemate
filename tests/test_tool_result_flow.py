"""回归测试：确保 Agent 自主调用的工具结果真正进入草稿生成。

历史 bug：act_node 把工具返回写进 messages，但 draft_node 只读
kb_hits/order_info，导致"自主调用"只是打印轨迹、对回复零影响。
本测试锁死这条数据通路，防止以后再断。
"""
from unittest.mock import MagicMock, patch

from langchain_core.messages import AIMessage

from src.nodes import act_node, draft_node
from src.prompts import DRAFT_PROMPT

TOOL_CONTEXT = "- get_customer_profile(...) → 金牌会员，历史工单 27 条"


def test_draft_prompt_contains_tool_results():
    """草稿 prompt 必须包含工具查询结果占位并渲染出内容。"""
    rendered = DRAFT_PROMPT.format(
        category="账号问题",
        content="老客户问题一直没解决",
        customer_profile="VIP 金牌会员，历史工单 27 条",
        order_info="null",
        tool_results=TOOL_CONTEXT,
        kb_context="（片段）",
        missing_info="无",
        history_summary="",
        feedback_fewshot="（暂无同类人工修正参考）",
        expert_persona="你是账号安全处置专家。",
        review_issues="无（首版草稿）",
    )
    assert "工具查询结果" in rendered
    assert "金牌会员" in rendered


def test_act_node_collects_tool_results_into_state():
    """act_node 执行工具后，结果必须结构化写入 tool_results。"""
    state = {
        "ticket_id": "T-TOOL-1",
        "raw_text": "我是老客户",
        "category": "账号问题",
        "customer_id": "C002",
        "messages": [],
        "trace": [],
    }
    fake_ai = AIMessage(
        content="",
        tool_calls=[{"name": "get_customer_profile", "args": {"customer_id": "C001"},
                     "id": "call_1"}],
    )
    with patch("src.nodes.settings.use_llm", True), patch("src.nodes.get_llm") as mock_llm:
        mock_llm.return_value.bind_tools.return_value.invoke.return_value = fake_ai
        out = act_node(state)

    assert "tool_results" in out, "act_node 必须产出 tool_results"
    assert out["tool_results"][0]["tool"] == "get_customer_profile"
    # 会话里的 customer_id=C002 必须覆盖模型瞎传的 C001
    assert out["tool_results"][0]["args"]["customer_id"] == "C002"
    assert "27" in out["tool_results"][0]["result"], "结果应是 C002 的金牌客户数据"


def test_draft_node_passes_tool_results_to_prompt():
    """draft_node 必须把 tool_results 拼进发给模型的 prompt。"""
    state = {
        "ticket_id": "T-TOOL-2",
        "raw_text": "老客户问题",
        "category": "账号问题",
        "kb_hits": [],
        "order_info": None,
        "tool_results": [{"tool": "get_customer_profile", "args": {}, "result": "金牌 VIP"}],
        "missing_info": [],
        "trace": [],
    }
    captured = {}

    def fake_invoke(prompt):
        captured["prompt"] = prompt
        return MagicMock(content="您好，作为金牌会员您的工单我们会优先处理。")

    with patch("src.nodes.settings.use_llm", True), patch("src.nodes.get_llm") as mock_llm:
        mock_llm.return_value.invoke.side_effect = fake_invoke
        out = draft_node(state)

    prompt_text = str(captured["prompt"])
    assert "工具查询结果" in prompt_text or "金牌 VIP" in prompt_text
    assert "优先处理" in out["draft_reply"]
