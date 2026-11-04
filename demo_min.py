"""LangGraph 最小教学示例（Day1 上午用它入门）。

这个项目里的 graph.py 有 7 个节点，直接看容易懵。本文件只保留骨架，
把 LangGraph 的 5 个核心概念各用 10 行代码演示一遍：

1. State      ：全图唯一的数据载体
2. Node       ：一个函数，读 state、返回要更新的字段
3. Edge       ：固定跳转
4. 条件边      ：由函数决定"下一步去哪" —— 这就是 Agent 自主决策的落点
5. Checkpointer：把 state 存下来，同一 thread_id 再次调用能接着上次继续

跑法：python demo_min.py
不需要 API key。
"""
from __future__ import annotations

from typing import Annotated, TypedDict

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph


# ---------------------------------------------------------------- 1. State

def _accumulate(old: list[str], new: list[str]) -> list[str]:
    """Reducer：LangGraph 用它决定"新返回值怎么合并进 state"。"""
    return old + new


class State(TypedDict, total=False):
    question: str
    steps: Annotated[list[str], _accumulate]   # 带 reducer 的字段会自动累加
    needs_tool: bool
    answer: str
    loops: int


# ---------------------------------------------------------------- 2. Node

def decide(state: State) -> dict:
    """模拟"模型思考"：判断这一步要不要调工具。

    真实项目里这里是 LLM 输出 tool_calls；这里用规则代替，
    方便你在没有 key 的情况下把流程跑通。
    """
    q = state["question"]
    needs = any(k in q for k in ("单号", "订单", "查一下"))
    return {"needs_tool": needs, "steps": [f"decide: 需要工具={needs}"]}


def call_tool(state: State) -> dict:
    """工具执行节点：真实项目里在这里查数据库、调接口。"""
    return {"steps": ["tool: 查到订单 A1002 状态=运输中"], "loops": state.get("loops", 0) + 1}


def answer(state: State) -> dict:
    base = "已为您查到订单状态。" if state.get("needs_tool") else "已根据知识库作答。"
    return {"answer": base + f"（共 {state.get('loops', 0)} 次工具调用）",
            "steps": ["answer: 生成回复"]}


# ---------------------------------------------------------------- 4. 条件边

def route(state: State) -> str:
    """返回下一个节点的名字。Agent 的"自主决策"就落在这个函数的返回值上。"""
    return "call_tool" if state.get("needs_tool") else "answer"


# ---------------------------------------------------------------- 3. 组装

def build():
    g = StateGraph(State)
    g.add_node("decide", decide)
    g.add_node("call_tool", call_tool)
    g.add_node("answer", answer)

    g.add_edge(START, "decide")
    g.add_conditional_edges("decide", route, {"call_tool": "call_tool", "answer": "answer"})
    g.add_edge("call_tool", "answer")
    g.add_edge("answer", END)

    # 5. checkpointer：传入后，同一 thread_id 的 state 会被记住
    return g.compile(checkpointer=MemorySaver())


def main() -> None:
    graph = build()
    cfg = {"configurable": {"thread_id": "demo-1"}}

    for q in ["单号 A1002 帮我查一下", "退款多久到账"]:
        out = graph.invoke({"question": q, "steps": [], "loops": 0}, config=cfg)
        print("=" * 56)
        print("问题：", q)
        for s in out["steps"]:
            print("  -", s)
        print("  答案：", out["answer"])

    # 同一个 thread_id 再问一次，验证 state 被记住（steps 会继续累加）
    out = graph.invoke({"question": "退款多久到账", "steps": [], "loops": 0}, config=cfg)
    print("=" * 56)
    print(f"同一会话累计步骤数：{len(out['steps'])}（说明 state 被 checkpointer 累积下来了）")

    print("\n图结构（需要 pip install grandalf 才能打印 ASCII 图）：")
    try:
        print(graph.get_graph().draw_ascii())
    except Exception as e:  # noqa: BLE001
        print(f"  跳过：{e}")


if __name__ == "__main__":
    main()
