"""LangGraph 图组装：把节点连成一张有分支、可回环、能中断的流程图。

为什么用图而不是一串 if-else：
1. 分支和回环是"Agent 自主决策"的骨架，写成图，"下一步去哪"是一等公民；
2. 图可以被可视化、被单测、被逐个节点替换，脚本不行；
3. checkpointer 直接给你多轮记忆和断点续跑，自己写要造一堆状态管理代码。

关键概念对照（面试常问，务必能讲）：
- State      ：全图唯一的数据载体，节点只读写自己关心的字段
- Node       ：一个函数，入 state，返回要更新的字段
- Edge       ：固定跳转
- 条件边      ：由一个函数返回"下一步去哪"，这就是"模型决定下一步"的落点
- Checkpointer：把每次节点执行后的 state 存下来，支持多轮与恢复
"""
from __future__ import annotations

import os
from typing import Any

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from .config import settings
from .nodes import (
    act_node,
    classify_node,
    clarify_node,
    draft_node,
    escalate_node,
    retrieve_node,
    selfcheck_node,
)
from .schema import Handoff, KbHit, TicketOut
from .state import TicketState


# ------------------------------------------------------------------ 路由

def route_after_selfcheck(state: dict) -> str:
    """自检之后的去向。这是整个项目最核心的一个决策点。

    - 置信度不足 / 知识库没覆盖 → 转人工（宁可不答，也不要编）
    - 信息缺失但方向清楚 → 追问客户
    - 都过关 → 结束，草稿可直接发
    """
    if state.get("need_human"):
        return "escalate"
    if state.get("missing_info") and state.get("retry_count", 0) < settings.max_retry:
        return "clarify"
    return END


# ------------------------------------------------------------------ 组装

def build_graph():
    g = StateGraph(TicketState)

    g.add_node("classify", classify_node)
    g.add_node("retrieve", retrieve_node)
    g.add_node("act", act_node)
    g.add_node("draft", draft_node)
    g.add_node("selfcheck", selfcheck_node)
    g.add_node("escalate", escalate_node)
    g.add_node("clarify", clarify_node)

    g.add_edge(START, "classify")
    g.add_edge("classify", "retrieve")
    g.add_edge("retrieve", "act")
    g.add_edge("act", "draft")
    g.add_edge("draft", "selfcheck")
    g.add_conditional_edges(
        "selfcheck",
        route_after_selfcheck,
        {"escalate": "escalate", "clarify": "clarify", END: END},
    )
    g.add_edge("escalate", END)
    g.add_edge("clarify", END)

    return g.compile(checkpointer=_checkpointer())


def _checkpointer():
    """优先用 SQLite 持久化（多轮记忆跨进程不丢），装不了就用内存。"""
    if os.getenv("CHECKPOINTER", "auto") == "memory":
        return MemorySaver()
    try:
        import sqlite3

        from langgraph.checkpoint.sqlite import SqliteSaver

        os.makedirs(os.path.dirname(os.path.abspath(settings.sqlite_path)), exist_ok=True)
        # from_conn_string() 在新版返回上下文管理器而非实例，直接传 conn 才兼容
        return SqliteSaver(sqlite3.connect(settings.sqlite_path, check_same_thread=False))
    except Exception:  # noqa: BLE001
        return MemorySaver()


_graph = None


def get_graph():
    """图单例：编译一次，反复调用。"""
    global _graph
    if _graph is None:
        _graph = build_graph()
    return _graph


# ------------------------------------------------------------------ 对外入口

def run_ticket(
    ticket_id: str,
    content: str,
    customer_id: str | None = None,
    order_id: str | None = None,
    thread_id: str | None = None,
) -> TicketOut:
    """处理一条工单，返回统一出参。

    thread_id 相同即为同一会话：多轮追问时客户端带上它，
    第二轮进来 Agent 能接着上一轮聊（这就是短期记忆）。
    """
    init_state: dict[str, Any] = {
        "ticket_id": ticket_id,
        "raw_text": content,
        "customer_id": customer_id or "",
        "order_id": order_id or "",
        "retry_count": 0,
        "trace": [],
    }
    result = get_graph().invoke(
        init_state,
        config={"configurable": {"thread_id": thread_id or ticket_id}},
    )
    # 客户画像随单返回：客服坐席需要看到"这是谁"才能定处理策略，
    # 与订单信息同属坐席侧边栏的上下文，不属于 Agent 决策链路。
    customer_info = None
    if customer_id:
        from .db import query_customer
        customer_info = query_customer(customer_id)
    return TicketOut(
        ticket_id=ticket_id,
        category=result.get("category", ""),
        confidence=result.get("confidence", 0.0),
        draft_reply=result.get("draft_reply", ""),
        need_human=result.get("need_human", False),
        handoff=Handoff(**result["handoff"]) if result.get("handoff") else None,
        kb_hits=[KbHit(**h) for h in result.get("kb_hits", [])],
        order_info=result.get("order_info"),
        customer_info=customer_info,
        missing_info=result.get("missing_info", []),
        trace=result.get("trace", []),
    )


# ------------------------------------------------------------------ 命令行自测

DEMO_CASES = [
    ("T-101", "我的快递三天没动了，单号 A1002", None, "A1002"),
    ("T-102", "退款多久到账", None, None),
    ("T-103", "有个问题", None, None),
]


def main() -> None:
    from .db import init_db
    from .logging_conf import setup_logging

    setup_logging()
    init_db()
    print(f"模式：{'LLM' if settings.use_llm else '离线兜底'}  模型：{settings.model}\n")
    for tid, content, cid, oid in DEMO_CASES:
        out = run_ticket(tid, content, cid, oid)
        print("=" * 60)
        print(f"工单 {tid}：{content}")
        print(f"  分类     ：{out.category}（置信度 {out.confidence}）")
        print(f"  知识库   ：{len(out.kb_hits)} 条命中")
        print(f"  转人工   ：{'是 → ' + out.handoff.reason if out.need_human else '否'}")
        print(f"  草稿     ：{out.draft_reply[:120]}")
        print(f"  轨迹     ：{' → '.join(out.trace)}")


if __name__ == "__main__":
    main()
