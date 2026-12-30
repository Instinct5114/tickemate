"""对外契约层：所有跨模块传递的数据都用 Pydantic 模型描述。

作用有三个：
1. FastAPI 靠它自动生成 OpenAPI 文档（/docs），不用手写接口文档；
2. 给模型的"结构化输出"提供 JSON Schema，比在 prompt 里求它输出 JSON 稳；
3. 类型错误在进入业务逻辑前就被拦住。
"""
from __future__ import annotations

from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


class Category(str, Enum):
    """工单分类。枚举值即模型必须输出的取值，避免它自造标签。"""
    LOGISTICS = "物流异常"
    REFUND = "退款售后"
    ACCOUNT = "账号问题"
    USAGE = "产品使用"
    OTHER = "其他"


CATEGORY_LIST = [c.value for c in Category]


class ConversationTurn(BaseModel):
    """对话历史中的一轮。role=user 为客户消息，role=assistant 为客服/Agent 回复。

    speaker 区分 assistant 是谁说的：ai 为智能客服，human 为人工坐席。
    服务端多轮记忆必须保留这个身份，否则下一轮 AI 会把人工结论当自己的话复述。
    """
    role: str = Field(..., pattern="^(user|assistant)$")
    content: str
    speaker: str = Field("ai", pattern="^(ai|human)$")


class TicketIn(BaseModel):
    """一次工单处理请求的入参。"""
    ticket_id: str = Field(..., description="工单号，形如 T-021")
    content: str = Field(..., min_length=1, description="客户原始描述（允许单字，如「哎」）")
    customer_id: Optional[str] = Field(None, description="客户号，形如 C001")
    order_id: Optional[str] = Field(None, description="订单号，形如 A1001")
    thread_id: Optional[str] = Field(None, description="会话 ID，相同值即为同一会话（多轮）")
    history: list[ConversationTurn] = Field(
        default_factory=list,
        description="本轮之前的对话历史；客户端持久化时传入，服务端据此接续上下文",
    )
    customer_tier: Optional[str] = Field(
        None, description="客户等级（vip/standard），影响成本分级路由档位"
    )
    ab_key: Optional[str] = Field(
        None, description="灰度/A-B 稳定分桶键；缺省用 ticket_id，需按客户稳定时传 customer_id"
    )


class ClassifyResult(BaseModel):
    """分类节点的输出契约。"""
    category: Category
    confidence: float = Field(..., ge=0.0, le=1.0, description="分类置信度")
    missing_info: list[str] = Field(default_factory=list, description="缺失的必要信息")
    reason: str = Field("", description="一句话说明为什么这么分")


class SelfCheckResult(BaseModel):
    """LLM 质检输出：草稿能否直接发。

    字段名用 passed 而非 pass——后者是 Python 关键字，且与 LangChain
    with_structured_output 的 pydantic schema 生成存在兼容问题。
    """
    passed: bool = Field(..., description="质检是否通过，true/false")
    issues: list[str] = Field(default_factory=list, description="发现的问题列表")


class KbHit(BaseModel):
    """一条知识库命中片段。"""
    text: str
    source: str
    score: float = 0.0


class Handoff(BaseModel):
    """转人工交接单。"""
    queue: str = "客服二线"
    reason: str
    reason_code: str = "UNKNOWN"   # 结构化原因码，供坐席队列统计（第④项）
    evidence: str = ""             # 判定依据：阈值/命中数/锚定失败项（内部，不对客）
    sla_minutes: int = 120
    missing_info: list[str] = Field(default_factory=list)
    sla: str = "2 小时内响应"
    suggested_opening: str = ""  # 对客统一转人工话术，含真实 SLA
    customer_message: str = ""   # 对客最终话术（与 suggested_opening 同源）


class TicketOut(BaseModel):
    """工单处理的统一出参，API 与 Streamlit 都用它。"""
    ticket_id: str
    category: str = ""
    confidence: float = 0.0
    draft_reply: str = ""
    need_human: bool = False
    customer_reply: str = Field(
        "", description="实际发给客户的回复：转人工时为统一交接话术，否则等于 draft_reply；"
                        "draft_reply 保留内部草稿供坐席复盘与反馈归因"
    )
    session_mode: str = Field(
        "ai", description="会话接管态：ai 为智能客服服务，human_takeover 为人工接管中（AI 不插话）"
    )
    identity_verified: bool = Field(
        True, description="客户与订单归属校验是否通过；false 时订单信息未被读取"
    )
    handoff: Optional[Handoff] = None
    kb_hits: list[KbHit] = Field(default_factory=list)
    order_info: Optional[dict] = None
    customer_info: Optional[dict] = Field(
        default=None,
        description="客户画像（等级/历史工单数/VIP），供客服坐席侧边栏展示",
    )
    missing_info: list[str] = Field(default_factory=list)
    assigned_expert: str = Field("", description="分诊派给哪个专家（logistics/refund/...）")
    expert_name: str = Field("", description="专家展示名，如「物流专家」")
    review_history: list[dict] = Field(
        default_factory=list,
        description="每轮审核结论 [{round, passed, issues, method, evidence}]，多 Agent 协作留痕",
    )
    evidence_report: dict = Field(
        default_factory=dict,
        description="审核依据锚定报告：草稿每条事实的原文证据链与未锚定项",
    )
    conversation: list[ConversationTurn] = Field(
        default_factory=list, description="含本轮在内的完整对话历史，供前端持久化多轮"
    )
    trace: list[str] = Field(default_factory=list, description="节点轨迹，调试与演示用")
    decision_id: int = Field(
        default=0, description="本轮决策快照 ID，提交 /feedback 时回传可关联版本与检索上下文"
    )
    human_queue_id: int = Field(
        default=0, description="转人工时对应的人工队列工单 ID，对话面板据此接收人工回复"
    )
    cost: dict = Field(
        default_factory=dict,
        description="成本分级路由与 token/费用归因：tier/reasons/calls/total_tokens/estimated_cost_cny",
    )
    experiment: dict = Field(
        default_factory=dict,
        description="灰度/A-B 分流归因：experiment/variant/tier_mode/traffic_pct，未命中为空",
    )
    prompt_version: str = Field(
        "", description="本轮实际生效的 prompt 版本标签（第⑨项），builtin 表示代码内置基线"
    )


class PromptVersionIn(BaseModel):
    """登记一版 prompt 正文（第⑨项）。"""
    name: str = Field(..., description="模板名：classify/draft/selfcheck")
    version: str = Field(..., description="版本号，如 v1/v2，不能叫 builtin")
    content: str = Field(..., description="system 模板正文，须含该模板的必要锚点")
    changelog: str = Field("", description="改了什么、为什么改")


class ExperimentIn(BaseModel):
    """创建灰度/A-B 实验的入参（第⑧项）。"""
    name: str = Field(..., description="实验名，字母/数字/下划线/连字符")
    variants: list[dict] = Field(
        ..., description="变体列表，至少 2 个，weight 之和须为 100；"
                         "每项含 name/weight/tier_mode/prompt_version"
    )
    baseline_variant: str = Field("control", description="对照变体名")
    primary_metric: str = Field("adopted_rate", description="主指标")
    guardrails: dict = Field(default_factory=dict, description="护栏阈值（可覆盖默认值）")
    traffic_pct: int = Field(0, ge=0, le=100, description="初始灰度流量比例")


class HealthOut(BaseModel):
    status: str = "ok"
    model: str = ""
    tools: int = 0
    use_llm: bool = False
    fallbacks: dict[str, int] = Field(default_factory=dict,
                                      description="进程内降级/异常计数，用于可观测性")
    auth_enabled: bool = False
    auth: dict = Field(default_factory=dict,
                       description="鉴权实况：enabled/key_count/public_paths（不泄露 key 明文）")
    rate_limit_enabled: bool = False
    cache: dict = Field(default_factory=dict,
                        description="结果缓存统计：size/hits/misses/hit_rate")
    retrieval: dict = Field(default_factory=dict,
                            description="检索后端实况：backend/model/dim/key"
                            "（运维要能一眼看出向量检索是否真的在工作）")
    build: dict = Field(default_factory=dict,
                        description="构建身份：version/git_sha/build_time，"
                        "用于确认容器里跑的是不是最新一次构建")
    kb: dict = Field(default_factory=dict,
                     description="知识库治理：登记条目数/可用条款数/过滤与冲突摘要")
    storage: dict = Field(default_factory=dict,
                          description="存储后端实况：backend/pool_size/degraded_reason，"
                          "与 cache.backend 一起披露真实运行形态")
    rate_limit: dict = Field(default_factory=dict,
                             description="限流后端实况：backend/qpm/per_day/degraded_reason，"
                             "redis 表示多实例共享配额")
    cost_routing: dict = Field(default_factory=dict,
                               description="成本分级路由实况：enabled/mode/cheap_model/"
                               "standard_model/tiers；两个模型名相同表示未启用独立小模型")
    experiment: dict = Field(default_factory=dict,
                             description="灰度/A-B 实况：active/name/traffic_pct/variants")
    prompt_registry: dict = Field(default_factory=dict,
                                  description="Prompt 版本注册实况：registered/active(含 sha256)/builtin")
    session_state: dict = Field(default_factory=dict,
                                description="会话状态实况：backend/active_count/max_concurrent/"
                                "degraded_reason，redis 表示吊销与并发限制跨实例共享")
    gateway: dict = Field(default_factory=dict,
                          description="网关/mTLS 实况：trusted_gateway/mtls_required/"
                          "client_cert_present/client_cert_subject_hash（仅指纹）")


class HumanActionIn(BaseModel):
    """人工队列处置动作的 JSON 请求体（与 query 参数二选一，二者都兼容）。"""
    assignee: Optional[str] = None
    actor: Optional[str] = None
    note: Optional[str] = None
    resolution: Optional[str] = None
    reason: Optional[str] = None
    adopted: Optional[bool] = None
    to_hard_case: Optional[bool] = None


class MessageVoteIn(BaseModel):
    """用户对话中单条回复的赞踩（空 vote 表示取消）。"""
    thread_id: str
    msg_key: str
    vote: str = Field("", description="up / down / 空字符串（取消）")
    ticket_id: str = ""
    decision_id: int = 0
    speaker: str = Field("ai", description="ai / human，用于点踩归因")
    reply_text: str = Field("", description="被评价回复的脱敏摘录")


class SatisfactionIn(BaseModel):
    """人工结单后的满意度评价。"""
    thread_id: str
    queue_id: int
    rating: int = Field(..., ge=1, le=5)
    comment: str = ""
