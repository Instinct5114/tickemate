"""图节点：每个节点只做一件事，只读写自己关心的 State 字段。

设计约定（很重要，改代码时别破坏）：
1. 节点是纯函数：入参 state，返回要更新的字段字典，不碰全局变量；
2. 节点内部不抛异常：出错就写进 state，交给路由去转人工；
3. USE_LLM=0 时每个节点都有离线兜底实现，保证没有 key 也能跑通全链路。

LLM 分支与离线兜底共用同一输入输出契约，切换 USE_LLM 不需要改图。
"""
from __future__ import annotations

import json
import re
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from .config import get_llm, settings
from .db import query_customer, query_order, recent_feedback, save_ticket, ticket_stats
from .logging_conf import log, trace_event
from .prompts import (
    DRAFT_PROMPT,
    SELFCHECK_PROMPT,
    build_classify_messages,
)
from .rag import kb_context_for_prompt, search_kb
from .schema import Category, ClassifyResult, Handoff, KbHit, SelfCheckResult
from .tools import ALL_TOOLS, escalate_to_human

# ------------------------------------------------------------------ 离线兜底：规则分类

RULES: list[tuple[str, list[str]]] = [
    ("物流异常", ["快递", "物流", "签收", "派送", "包裹", "单号", "转运", "破损", "地址"]),
    ("退款售后", ["退款", "退货", "换货", "运费", "到账", "售后", "无理由"]),
    ("账号问题", ["登录", "密码", "账号", "手机号", "注销", "验证码", "登不上"]),
    ("产品使用", ["导出", "导入", "打印", "打不开", "报错", "乱码", "功能"]),
]

# 各类别为了给出准确答复通常需要的信息
REQUIRED_INFO = {
    "物流异常": ["订单号"],
    "退款售后": ["订单号", "是否已签收"],
    "账号问题": ["注册手机号后四位"],
    "产品使用": ["具体操作步骤"],
}


def _rule_classify(content: str, has_order: bool = False) -> ClassifyResult:
    """离线分类：按关键词命中数打分，LLM 不可用时的兜底实现。

    has_order：订单号可能来自登录态/工单系统（state 里的 order_id），
    不只在文本里。之前只看文本，导致"订单明明已在系统里"仍追问订单号。
    """
    best, best_hits = Category.OTHER.value, 0
    for cat, words in RULES:
        hits = sum(1 for w in words if w in content)
        if hits > best_hits:
            best, best_hits = cat, hits
    if best_hits == 0:
        return ClassifyResult(category=Category.OTHER, confidence=0.3,
                              missing_info=["问题类型的具体描述"], reason="无关键词命中")
    confidence = min(0.5 + 0.15 * best_hits, 0.85)
    missing = [i for i in REQUIRED_INFO.get(best, [])
               if not (i == "订单号" and (has_order or _has_order_id(content)))]
    return ClassifyResult(category=Category(best), confidence=round(confidence, 2),
                          missing_info=missing, reason=f"命中 {best_hits} 个关键词")


def _has_order_id(text: str) -> bool:
    return bool(re.search(r"[Aa]\d{4}", text))


def _extract_json(text: str) -> dict:
    """从模型输出里抠出 JSON。模型偶尔会加 ```json 前缀或多余解释。"""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return {}
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return {}


# ------------------------------------------------------------------ 节点

def classify_node(state: dict) -> dict:
    """分类节点：判断工单类型、置信度、还缺什么信息。

    LLM 模式用 with_structured_output(ClassifyResult)，失败降级规则分类。
    """
    content = state["raw_text"]
    trace_event(state.get("ticket_id", ""), "classify", input=content[:80])

    result: ClassifyResult
    if settings.use_llm:
        try:
            llm = get_llm()
            few_shot = [(f["ai_draft"][:60], f["human_reply"][:60])
                        for f in recent_feedback(3)]
            # 分类前先取订单/客户详情：客户已登录、订单就在系统里，
            # 让模型看着数据判断，而不是反问客户"请补订单号"。
            oid = state.get("order_id", "")
            cid = state.get("customer_id", "")
            o_info = query_order(oid) if oid else None
            c_info = query_customer(cid) if cid else None
            msgs = build_classify_messages(
                content, oid, cid, few_shot, order_info=o_info, customer_info=c_info,
                history_summary=state.get("history_summary", ""),
            )
            result = llm.with_structured_output(ClassifyResult).invoke(msgs)
        except Exception as e:  # noqa: BLE001
            log("warning", "分类 LLM 调用失败，降级规则分类", error=str(e))
            result = _rule_classify(content, has_order=bool(state.get("order_id")))
    else:
        result = _rule_classify(content, has_order=bool(state.get("order_id")))

    trace_event(state.get("ticket_id", ""), "classify_done",
                category=result.category.value, confidence=result.confidence)
    return {
        "category": result.category.value,
        "confidence": result.confidence,
        "missing_info": result.missing_info,
        "trace": state.get("trace", []) + [f"分类：{result.category.value}（{result.confidence}）"],
    }


def retrieve_node(state: dict) -> dict:
    """检索节点：查知识库 + 查订单。这两个工具今天就是真实现。

    多查询融合：客户原文又长又口语，bigram 重合度会被无关内容稀释
    （真实工单比评测短句啰嗦得多）；分类类别名是浓缩主题词，两路
    合并取并集，兜底检索的召回稳定性显著提升。
    """
    tid = state.get("ticket_id", "")
    content = state["raw_text"]

    hits = search_kb(content)
    category = state.get("category", "")
    if category:
        seen = {h.source for h in hits}
        for h in search_kb(category):
            if h.source not in seen:
                hits.append(h)
    hits = hits[: settings.top_k]
    order_info = None
    oid = state.get("order_id") or (re.search(r"[Aa]\d{4}", content).group(0)
                                    if _has_order_id(content) else None)
    if oid:
        order_info = query_order(oid)

    trace_event(tid, "retrieve", kb_hits=len(hits), order=oid)
    return {
        "kb_hits": [h.model_dump() for h in hits],
        "order_info": order_info,
        "order_id": oid or "",
        "trace": state.get("trace", []) + [
            f"检索：知识库 {len(hits)} 条，订单 {'命中' if order_info else '未查'}"],
    }


def act_node(state: dict) -> dict:
    """自主工具调用节点：让模型自己决定还要调什么工具。

    这是"Agent 而不是脚本"的关键证据 —— 调不调、调哪个、传什么参数，
    全部由模型根据工具说明书决定，代码只负责执行。

    离线模式下本节点不动作，直接透传。
    """
    if not settings.use_llm:
        return {}

    tid = state.get("ticket_id", "")
    llm = get_llm().bind_tools(ALL_TOOLS)
    # 必须告诉模型当前会话的客户号/订单号，否则它调工具时只能瞎猜参数
    # （实测把 C002 查成了 C001 的"普通客户"）。
    context_lines = [
        f"客户问题：{state['raw_text']}",
        f"分类：{state.get('category', '')}",
        f"客户号：{state.get('customer_id') or '未提供'}",
        f"订单号：{state.get('order_id') or '未提供'}",
    ]
    if state.get("order_info"):
        oi = state["order_info"]
        context_lines.append(
            f"已查订单：状态{oi.get('status')}，金额¥{oi.get('amount')}，轨迹{oi.get('last_trace')}"
        )
    # 有历史消息时（多轮）保留，但把最新上下文作为最后一轮追加
    msgs = list(state.get("messages", []))
    msgs.append(HumanMessage("\n".join(context_lines)))
    try:
        ai: AIMessage = llm.invoke(msgs)
    except Exception as e:  # noqa: BLE001
        log("warning", "工具调用失败", error=str(e))
        return {}

    updates: dict[str, Any] = {"messages": [ai]}
    if not ai.tool_calls:
        return updates

    by_name = {t.name: t for t in ALL_TOOLS}
    tool_msgs = []
    # 关键：工具结果不能只进 messages。draft_node 不读 messages，
    # 所以把「工具名 + 参数 + 返回」结构化写进 tool_results，供草稿消费。
    # 否则"自主调用"只是打印一行轨迹，对回复零影响。
    tool_results = list(state.get("tool_results", []))
    for call in ai.tool_calls:
        fn = by_name.get(call["name"])
        if not fn:
            continue
        args = dict(call["args"])
        # 防御：模型可能传错/编造 ID（实测把 C002 查成 C001）。
        # 会话里明确的客户号/订单号具有最高优先级。
        if "customer_id" in args and state.get("customer_id"):
            args["customer_id"] = state["customer_id"]
        if "order_id" in args and state.get("order_id"):
            args["order_id"] = state["order_id"]
        try:
            out = fn.invoke(args)
        except Exception as e:  # noqa: BLE001
            out = json.dumps({"error": str(e)}, ensure_ascii=False)
        tool_msgs.append(ToolMessage(content=str(out), tool_call_id=call["id"]))
        tool_results.append({
            "tool": call["name"],
            "args": args,  # 记实际执行的参数（已纠偏），不是模型原始瞎传的
            "result": str(out),
        })
        trace_event(tid, "tool_call", tool=call["name"], args=call["args"])

    updates["messages"] = [ai, *tool_msgs]
    updates["tool_results"] = tool_results
    updates["trace"] = state.get("trace", []) + [
        f"自主调用：{', '.join(c['name'] for c in ai.tool_calls)}"]
    return updates


def draft_node(state: dict) -> dict:
    """生成回复草稿。

    LLM 模式强制"只能依据检索片段和工具结果作答"，离线兜底用模板拼接。
    """
    tid = state.get("ticket_id", "")
    hits = [KbHit(**h) for h in state.get("kb_hits", [])]
    ctx = kb_context_for_prompt(hits)
    category = state.get("category", "")

    if settings.use_llm:
        try:
            llm = get_llm(temperature=0.3)
            # 把 act 节点自主调用的工具返回拼进草稿上下文。
            # 这是"Agent 而不是脚本"的关键一环：模型看到自己查到的数据，
            # 才能真正用它们作答（如查到客户是 VIP 就体现优先处理）。
            tool_ctx = "\n".join(
                f"- {r['tool']}({json.dumps(r.get('args', {}), ensure_ascii=False)}) → {r['result']}"
                for r in state.get("tool_results", [])
            ) or "无自主工具调用结果"
            # 反馈闭环：同类问题人工改过的回复作为 few-shot，只学语气结构。
            # 这是"反馈真正影响下一轮"的落点，而不只是写进库里没人用。
            fb = recent_feedback(2)
            fb = [f for f in fb if not category or not f.get("category")
                  or f["category"] == category][:2]
            fb_ctx = "\n".join(f"客户改后回复：{f['human_reply'][:120]}" for f in fb) \
                or "（暂无同类人工修正参考）"
            prompt = DRAFT_PROMPT.format(
                category=category,
                content=state["raw_text"],
                order_info=json.dumps(state.get("order_info"), ensure_ascii=False),
                kb_context=ctx,
                tool_results=tool_ctx,
                missing_info="、".join(state.get("missing_info", [])) or "无",
                history_summary=state.get("history_summary", ""),
                feedback_fewshot=fb_ctx,
            )
            draft = llm.invoke(prompt).content.strip()
        except Exception as e:  # noqa: BLE001
            log("warning", "草稿生成失败，降级模板", error=str(e))
            draft = _template_draft(state, hits)
    else:
        draft = _template_draft(state, hits)

    trace_event(tid, "draft", length=len(draft))
    return {"draft_reply": draft,
            "trace": state.get("trace", []) + [f"草稿：{len(draft)} 字"]}


def _template_draft(state: dict, hits: list[KbHit]) -> str:
    """离线草稿：把最相关片段的第一句改写成客服话术。没什么文采，但结构完整。

    输出规范与 LLM 版一致：自然段落、无 Markdown 符号、不带来源标注；
    来源写入 trace 供内部追溯（kb_hits 与 /trace 接口均可查）。
    """
    category = state.get("category", "该问题")
    first = hits[0].text.split("\n")[-1][:80] if hits else ""
    base = f"您好，关于您反馈的{category}问题，我们已收到并开始核实。"
    if first:
        base += f"根据现行处理规范：{first}。"
    if state.get("order_info"):
        base += f"您的订单当前状态为「{state['order_info'].get('status')}」。"
    missing = state.get("missing_info", [])
    if missing:
        base += "为了尽快处理，麻烦您补充：" + "、".join(missing) + "。"
    else:
        base += "我们会在 2 小时内给您明确答复。"
    if hits:
        trace_event(state.get("ticket_id", ""), "kb_source",
                    source=hits[0].source)
    return base


def _rule_selfcheck(state: dict) -> tuple[bool, list[str]]:
    """规则版质检：快、稳、零成本，作为 LLM 不可用时的兜底。"""
    draft = state.get("draft_reply", "")
    hits = state.get("kb_hits", [])
    issues: list[str] = []
    if not draft:
        issues.append("草稿为空")
    if not hits:
        issues.append("知识库无命中，存在编造风险")
    if state.get("missing_info"):
        issues.append("关键信息缺失")
    if state.get("confidence", 1.0) < settings.confidence_threshold:
        issues.append(f"分类置信度低于 {settings.confidence_threshold}")
    need_human = bool(issues) and (
        not hits or state.get("confidence", 1.0) < settings.confidence_threshold
    )
    return need_human, issues


def selfcheck_node(state: dict) -> dict:
    """自检节点：决定这条草稿能不能直接发。

    LLM-as-judge：把草稿 + 知识库片段 + 工具结果一起交给模型，判断
    是否答非所问、是否编造了知识库里没有的数字/时效/承诺（事实一致性）。
    这比规则版更能抓幻觉——规则只会数"命中几条"，看不出草稿内容对不对。
    LLM 不可用时自动降级到规则版，链路不断。
    """
    tid = state.get("ticket_id", "")
    draft = state.get("draft_reply", "")
    hits = state.get("kb_hits", [])
    need_human: bool
    issues: list[str]
    method = "rule"

    if settings.use_llm and draft:
        try:
            llm = get_llm(temperature=0.0)
            tool_ctx = "\n".join(
                f"- {r['tool']} → {r['result']}" for r in state.get("tool_results", [])
            ) or "（无工具调用）"
            prompt = SELFCHECK_PROMPT.format(
                content=state["raw_text"],
                kb_context=kb_context_for_prompt([KbHit(**h) for h in hits]),
                tool_results=tool_ctx,
                draft=draft,
            )
            verdict: SelfCheckResult = llm.with_structured_output(
                SelfCheckResult
            ).invoke(prompt)
            issues = verdict.issues
            # LLM 质检 fail 即转人工；同时保留规则版的硬指标（置信度/无命中）
            rule_need, rule_issues = _rule_selfcheck(state)
            need_human = (not verdict.passed) or rule_need
            issues = issues or rule_issues
            method = "llm"
        except Exception as e:  # noqa: BLE001
            log("warning", "LLM 质检失败，降级规则质检", error=str(e))
            need_human, issues = _rule_selfcheck(state)
    else:
        need_human, issues = _rule_selfcheck(state)

    trace_event(tid, "selfcheck", method=method, issues=issues, need_human=need_human)
    return {
        "need_human": need_human,
        "trace": state.get("trace", []) + [
            f"自检[{method}]：{'转人工（' + '；'.join(issues) + '）' if need_human else '通过'}"],
    }


def escalate_node(state: dict) -> dict:
    """转人工：正常终点，不是异常兜底。

    交接单要写清楚"为什么转"和"还缺什么"，让二线不用重新问一遍客户。
    """
    tid = state.get("ticket_id", "")
    reason = "置信度不足" if state.get("confidence", 1.0) < settings.confidence_threshold \
        else "知识库未覆盖"
    handoff = escalate_to_human(tid, reason, state.get("missing_info", []))
    save_ticket(tid, state.get("raw_text", ""), state.get("category", ""),
                state.get("confidence", 0.0), True)
    trace_event(tid, "escalate", reason=reason)
    return {"handoff": handoff,
            "trace": state.get("trace", []) + [f"转人工：{reason}"]}


def clarify_node(state: dict) -> dict:
    """追问节点：信息不足时先问清楚，而不是硬答。

    多轮靠 checkpointer 保存的 messages 实现，第二轮进来能接着上一轮聊。
    """
    tid = state.get("ticket_id", "")
    missing = state.get("missing_info", [])
    question = "您好，为了尽快帮您处理，请补充：" + "、".join(missing) + "。"
    save_ticket(tid, state.get("raw_text", ""), state.get("category", ""),
                state.get("confidence", 0.0), False)
    trace_event(tid, "clarify", missing=missing)
    return {"draft_reply": question,
            "trace": state.get("trace", []) + [f"追问：{'、'.join(missing)}"]}
