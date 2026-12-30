"""LangGraph 状态定义。

State 是全图唯一的数据载体，每个节点只读写自己关心的字段。
新增能力时优先想"要不要加字段"，而不是"要不要加全局变量"。
"""
from typing import Annotated, Optional, TypedDict

from langchain_core.messages import BaseMessage
from langgraph.graph.message import add_messages


class TicketState(TypedDict, total=False):
    ticket_id: str
    raw_text: str                    # 脱敏后的工单原文
    customer_id: str                 # 客户号（登录态/工单系统带入）
    order_id: str                    # 订单号（登录态/工单系统带入，或从原文提取）
    identity_error: str              # 身份/订单归属校验失败原因（不泄露给客户）
    last_reply: str                  # 上一轮客服/人工回复，用于禁止复读
    messages: Annotated[list[BaseMessage], add_messages]
    conversation: list[dict]         # 用户可见的干净对话历史 [{role,content}]，跨轮累积
    history_summary: str             # 上一轮对话摘要，注入分类/草稿 prompt 实现真多轮
    history_query: list[str]         # 客户历史发言（逐条），检索时各查一路，不拼接
    category: str                    # 分类结果
    confidence: float                # 置信度 0–1
    missing_info: list[str]          # 缺失的必要信息
    kb_hits: list[dict]              # 检索片段
    order_info: Optional[dict]       # 订单查询结果
    customer_info: Optional[dict]    # 客户画像（等级/VIP/历史工单数），供草稿体现优先级
    tool_results: list[dict]         # act 节点自主调用的工具返回（供草稿消费）
    draft_reply: str                 # 回复草稿
    need_human: bool                 # 是否转人工
    handoff: dict                    # 转人工交接单
    retry_count: int                 # 审核打回次数，防死循环
    trace: list[str]                 # 节点轨迹，演示时打印用

    # ---- 多 Agent 协作字段
    assigned_expert: str             # 分诊派给哪个专家（logistics/refund/...）
    expert_name: str                 # 专家展示名（物流专家），供前端与轨迹展示
    review_issues: list[str]         # 审核 Agent 打回时列出的问题，重写时注入草稿
    review_round: int                # 审核轮次，区分首轮与复审
    review_history: list[dict]       # 每轮审核结论 [{round, passed, issues, method, evidence}]
    hard_check_passed: bool          # 证据锚定硬校验是否通过（不可被 LLM 覆盖）
    evidence_report: dict            # 草稿事实逐条锚定报告与证据链

    # ---- 成本分级路由字段（第⑥项）
    customer_tier: str               # 客户等级（vip/standard/""，影响路由档位）
    cost_tier: str                   # 本单最终成本档位 rule/cheap/standard
    cost_reasons: list[str]          # 落到此档的确定性依据
    cost_usage: list[dict]           # 各阶段真实 LLM 调用的 token/费用明细

    # ---- 灰度/A-B 实验字段（第⑧项）
    routing_mode_override: str       # 实验分配的路由模式覆盖，空表示沿用全局配置
    experiment_name: str             # 命中的实验名
    variant: str                     # 命中的变体名

    # ---- Prompt 版本字段（第⑨项）
    prompt_versions: dict            # resolve_all 结果：三个模板的生效正文/来源/版本标签
