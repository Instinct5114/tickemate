"""工具集（Tool）：Agent 的手脚。

三条纪律：
1. 每个函数上方的说明就是模型看到的"工具说明书"。写不清，模型就会调错
   或乱传参数 —— 工具质量 80% 取决于这段 docstring。
2. 工具内部不抛异常，统一返回 JSON 字符串。模型看到 "error" 会自己决定
   下一步；抛异常则整个图崩掉。
3. 写操作（改订单、发短信、退款）不要做成模型想调就能调，必须走人工确认。
"""
from __future__ import annotations

import json
from typing import Optional

from langchain_core.tools import tool

from .db import query_customer, query_order, ticket_stats
from .rag import search_kb


@tool
def search_knowledge_base(query: str, top_k: int = 3) -> str:
    """检索客服知识库，返回与问题最相关的处置规范片段。

    什么时候用：用户问题涉及具体政策、流程、时效、赔付口径时
    （如退款规则、物流异常处理、七天无理由）。
    参数：query 用中文完整描述要查什么，不要只丢关键词；top_k 默认 3。
    返回：JSON 数组，每项含 text（片段原文）、source（来源，回复时要标注）、score（相关度）。
    若返回空数组，说明知识库没覆盖该问题，不要编造答案，应转人工。
    """
    hits = search_kb(query, top_k)
    return json.dumps([h.model_dump() for h in hits], ensure_ascii=False)


@tool
def get_order_status(order_id: str) -> str:
    """查询订单的物流状态与最新轨迹。

    什么时候用：用户提到具体订单号，或问题涉及"我的件到哪了/为什么没收到/破损谁赔"。
    参数：order_id 形如 A1001，字母不区分大小写。
    返回：JSON 对象，含 status（已签收/运输中/异常/已发货）、last_trace（最新轨迹）、
    signed（1 已签收）、amount（订单金额）。
    若返回 {"error": "not_found"}，说明单号不存在，应请用户核对单号，不要猜测。
    """
    row = query_order(order_id)
    if not row:
        return json.dumps({"error": "not_found"}, ensure_ascii=False)
    return json.dumps(row, ensure_ascii=False)


@tool
def get_customer_profile(customer_id: str) -> str:
    """查询客户等级与历史工单量，用于判断是否需要优先处理。

    什么时候用：需要判断客户是否 VIP、是否反复投诉、是否该给补偿时。
    参数：customer_id 形如 C001。
    返回：JSON 对象，含 level（普通/银牌/金牌）、ticket_count（历史工单数）、vip（0/1）。
    """
    row = query_customer(customer_id)
    if not row:
        return json.dumps({"level": "未知", "ticket_count": 0, "vip": 0}, ensure_ascii=False)
    return json.dumps(row, ensure_ascii=False)


@tool
def get_ticket_stats(days: int = 7) -> str:
    """统计最近 N 天工单的分类分布，用于回答"最近哪类问题最多"这类聚合问题。

    什么时候用：用户问的是整体趋势或分布，而不是某一个具体工单时。
    参数：days 为统计窗口天数，默认 7；传 0 或负数表示全量。
    返回：JSON 对象，含 total（总数）、days（窗口）与 by_category（各分类数量）。
    """
    window = days if days and days > 0 else None
    return json.dumps(ticket_stats(window), ensure_ascii=False)


def escalate_to_human(ticket_id: str, reason: str,
                      missing_info: Optional[list] = None,
                      reason_code: str = "", evidence: str = "",
                      sla_minutes: Optional[int] = None,
                      order_id: str = "") -> dict:
    """转人工交接单。

    注意：这是图里的一个节点，不注册为工具。
    让"该转就转"成为默认行为，比让模型硬答更符合企业场景。
    第④项：补上结构化原因码、判定依据与分级 SLA，让二线不用重问客户。
    """
    sla_min = int(sla_minutes or 120)
    if sla_min < 60:
        sla_text = f"{sla_min} 分钟内响应"
        contact = f"{sla_min} 分钟内主动联系您处理"
    else:
        hours = sla_min // 60
        sla_text = f"{hours} 小时内响应"
        contact = f"{hours} 小时内主动联系您处理"
    # missing_info 里的"问题类型的具体描述"等是给模型/排障用的内部诊断项，
    # 不对客展示；只把真正需要客户配合的信息写进交接话术。
    # 高风险投诉/赔付已明确诉求，坐席按 SLA 主动联系核实，不再让客户重复补充；
    # 订单号在登录态已识别时也不再追问。missing_info 仍完整留在交接单供坐席参考。
    internal_tokens = ("问题类型的具体描述", "身份核验", "具体操作步骤")
    public_missing = [
        str(m).strip() for m in (missing_info or [])
        if str(m).strip() and not any(t in str(m) for t in internal_tokens)
        and not (order_id and "订单号" in str(m))
    ][:3]
    if reason_code == "POLICY_RISK":
        public_missing = []
    opening = f"您好，您反馈的问题已转交人工客服，我们会在 {contact}。"
    if public_missing:
        opening += "为加快处理，方便的话请先补充：" + "、".join(public_missing) + "。"
    return {
        "queue": "客服二线",
        "reason": reason,
        "reason_code": reason_code or "UNKNOWN",
        "evidence": evidence,
        "sla_minutes": sla_min,
        "missing_info": missing_info or [],
        "sla": sla_text,
        "ticket_id": ticket_id,
        "suggested_opening": opening,
        "customer_message": opening,
    }


ALL_TOOLS = [
    search_knowledge_base,
    get_order_status,
    get_customer_profile,
    get_ticket_stats,
]
