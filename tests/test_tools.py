"""工具层测试：工具是 Agent 的手脚，手都不灵，脑子再好也没用。

这里测的是"契约"而非实现：给定输入，返回结构是否符合工具说明书里写的样子。
"""
import json

from src.tools import (
    escalate_to_human,
    get_order_status,
    get_ticket_stats,
    search_knowledge_base,
)


def test_order_status_found():
    out = json.loads(get_order_status.invoke({"order_id": "a1001"}))
    assert out["status"] == "已签收"
    assert out["signed"] == 1


def test_order_status_not_found():
    out = json.loads(get_order_status.invoke({"order_id": "ZZZZ"}))
    assert out == {"error": "not_found"}, "查不到必须返回结构化错误，不能抛异常"


def test_order_status_bad_input_does_not_raise():
    """工具层最重要的性质：任何输入都不许把进程搞崩。"""
    out = get_order_status.invoke({"order_id": ""})
    assert isinstance(out, str)


def test_ticket_stats_shape_and_days_filter():
    full = json.loads(get_ticket_stats.invoke({"days": 0}))   # 0 = 全量
    week = json.loads(get_ticket_stats.invoke({"days": 7}))
    assert full["total"] >= 20
    assert "物流异常" in full["by_category"]
    assert week["days"] == 7
    assert week["total"] <= full["total"], "7 天窗口是全量的子集"
    assert week["total"] > 0, "近 7 天应有种子工单"


def test_kb_search_returns_relevant_chunk():
    out = json.loads(search_knowledge_base.invoke({"query": "退款多久到账", "top_k": 3}))
    assert len(out) > 0, "知识库里有退款到账条款，必须能召回"
    assert any("到账" in h["text"] for h in out)
    assert all({"text", "source", "score"} <= h.keys() for h in out)


def test_kb_search_nonsense_returns_empty():
    out = json.loads(search_knowledge_base.invoke({"query": "今天天气怎么样"}))
    assert out == [], "无关问题召回空数组，Agent 据此转人工"


def test_escalate_handoff_fields():
    h = escalate_to_human("T-1", "置信度不足", ["订单号"])
    assert h["queue"] and h["sla"] and h["missing_info"] == ["订单号"]
    assert "订单号" in h["customer_message"]


def test_escalate_handoff_customer_message_avoids_redundant_asks():
    # 高风险投诉/赔付：坐席按 SLA 主动核实，对客不再追问；内部 missing_info 仍留给坐席
    h = escalate_to_human("T-2", "风险承诺需人工", ["客户投诉的具体原因（如延误、破损、丢件等）", "订单号"],
                          reason_code="POLICY_RISK", sla_minutes=30)
    assert "30 分钟" in h["customer_message"]
    assert "请先补充" not in h["customer_message"]
    assert len(h["missing_info"]) == 2

    # 非高风险但订单号已由登录态识别：不重复向客户要订单号
    h2 = escalate_to_human("T-3", "置信度不足", ["订单号", "具体收货时间"], order_id="A1002")
    assert "订单号" not in h2["customer_message"]
    assert "具体收货时间" in h2["customer_message"]
    assert h2["missing_info"] == ["订单号", "具体收货时间"]
