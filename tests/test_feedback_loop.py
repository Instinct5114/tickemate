"""反馈闭环测试：采纳过滤 + 草稿真的把反馈作为 few-shot 消费。"""
from unittest.mock import MagicMock, patch

from src.nodes import draft_node


def test_recent_feedback_excludes_discarded():
    from src.db import mark_adopted, recent_feedback, save_feedback

    fid = save_feedback("T-FB-1", "原草稿", "人工修正版", "退款售后")
    mark_adopted(fid, False)
    items = recent_feedback(10)
    assert all(x.get("human_reply") != "人工修正版" for x in items), \
        "丢弃的反馈不应进入 few-shot"


def test_draft_prompt_contains_adopted_feedback():
    """草稿 prompt 必须带上采纳的人工修正参考（闭环生效的证据）。"""
    captured = {}

    def fake_invoke(prompt):
        captured["prompt"] = prompt
        return MagicMock(content="您好，已为您优先处理。")

    state = {
        "ticket_id": "T-FB-2", "raw_text": "退款问题", "category": "退款售后",
        "kb_hits": [], "order_info": None, "tool_results": [],
        "missing_info": [], "trace": [],
    }
    fake_fb = [{"ticket_id": "x", "ai_draft": "旧", "human_reply": "人工改后：请提供订单号",
                "category": "退款售后"}]
    with patch("src.nodes.settings.use_llm", True), \
         patch("src.nodes.get_llm") as mock_llm, \
         patch("src.nodes.recent_feedback", return_value=fake_fb):
        mock_llm.return_value.invoke.side_effect = fake_invoke
        draft_node(state)

    assert "人工修正参考" in str(captured["prompt"])
    assert "人工改后" in str(captured["prompt"])
