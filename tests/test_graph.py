"""端到端链路测试：一条工单进去，出来的是不是合理的处理结果。

这类测试的价值在于防回归：你改了 prompt 或加了个节点，
跑一遍就知道有没有把别的场景搞坏。Day7 的评测集是它的扩展版。
"""
from src.graph import run_ticket


def test_logistics_ticket_resolved():
    out = run_ticket("T-901", "我的快递三天没动了，单号 A1002")
    assert out.category == "物流异常"
    assert out.confidence >= 0.6
    assert len(out.kb_hits) > 0, "知识库有物流停滞条款，应当召回"
    assert out.order_info is not None, "单号在原文里，应当查到订单"
    assert not out.need_human
    assert len(out.draft_reply) > 10


def test_vague_ticket_escalates():
    """最关键的一条：说不清的工单必须转人工，而不是硬答。"""
    out = run_ticket("T-902", "有个问题")
    assert out.need_human
    assert out.handoff is not None
    assert out.handoff.reason
    assert out.confidence < 0.6


def test_trace_is_recorded():
    out = run_ticket("T-903", "退款多久到账")
    assert len(out.trace) >= 3, "轨迹用于演示和排障，不能是空的"
    assert any("分诊" in t for t in out.trace), "轨迹首步是分诊（派给哪个专家）"
    assert any("审核" in t for t in out.trace), "轨迹应包含审核结论"


def test_missing_info_triggers_clarify():
    out = run_ticket("T-904", "我想退款")
    assert out.missing_info or out.need_human, "缺订单号时要么追问要么转人工"


def test_multi_turn_uses_same_thread():
    """同一 thread_id 连续调用不应报错（多轮记忆的前提）。"""
    a = run_ticket("T-905", "我的快递没动静", thread_id="sess-1")
    b = run_ticket("T-905", "单号是 A1002", thread_id="sess-1")
    assert a.ticket_id == b.ticket_id == "T-905"


def test_multi_turn_history_roundtrip():
    """显式传入 history 时，第二轮应拿到摘要并回传完整对话。"""
    hist = [
        {"role": "user", "content": "我的快递没动静"},
        {"role": "assistant", "content": "请提供订单号"},
    ]
    out = run_ticket("T-906", "单号是 A1002", thread_id="sess-2", history=hist,
                     order_id="A1002")
    # 出参的 conversation 应包含历史两轮 + 本轮用户 + 本轮助手
    roles = [t["role"] if isinstance(t, dict) else t.role for t in out.conversation]
    assert roles[:2] == ["user", "assistant"]
    assert roles[-1] == "assistant", "本轮应把助手回复写入对话历史"
    assert len(roles) >= 4


def test_multi_turn_recovers_from_checkpointer():
    """即便客户端不传 history，同 thread_id 第二次也应从 checkpointer 恢复。"""
    sid = "sess-checkpoint-3"
    a = run_ticket("T-907", "快递三天没动", thread_id=sid)
    assert len(a.conversation) >= 2
    b = run_ticket("T-907", "补一下订单号 A1002", thread_id=sid, order_id="A1002")
    # b 未传 history，但 conversation 里应带着 a 的用户消息
    contents = [t["content"] if isinstance(t, dict) else t.content for t in b.conversation]
    assert any("快递三天没动" in c for c in contents), "第二轮应恢复第一轮对话"
    assert any("补一下订单号" in c for c in contents)
