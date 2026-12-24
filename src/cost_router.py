"""成本分级路由（第⑥项）：按复杂度/风险/客户等级分流模型调用。

核心原则：
1. **确定性优先**——路由由规则算出，可解释、可单测、可追溯，不让模型自己决定
   "要不要花钱"；高风险信号一律升级，绝不为了省钱牺牲答复质量。
2. **三档分流**（省的是最贵的「草稿生成 + 自主工具调用」，分诊与审核是
   Supervisor/Critic 的编排与质量防线，USE_LLM=1 时始终保留）：
   - rule    ：纯政策 FAQ，草稿走模板（0 生成调用）、跳过 act，分诊/审核仍用标准模型
   - cheap   ：低风险需润色，草稿用低成本模型、跳过 act，分诊/审核用标准模型
   - standard：涉及订单/账户/金额承诺/VIP/多轮/打回重写，全链路标准模型 + 自主工具
3. **不绕过安全**——证据锚定硬校验、PII 脱敏、人工闭环在所有档位都执行。

档位由 COST_ROUTING_MODE 控制：balanced（默认）/ always_standard / always_rule。
"""
from __future__ import annotations

import os
import re
from typing import Any

from .config import settings

TIERS = ("rule", "cheap", "standard")

# 每个阶段允许调用 LLM 的最低档位
_STAGE_MIN_TIER = {
    "classify": "rule",
    "act": "standard",
    "draft": "cheap",
    "selfcheck": "rule",
}
_TIER_RANK = {"rule": 0, "cheap": 1, "standard": 2}

# 高风险信号：出现即升级 standard，不参与省钱计算
_RISK_RE = re.compile(
    r"保证|承诺|一定|赔付|赔偿|索赔|投诉|举报|起诉|律师|法务|"
    r"退款金额|赔我|补偿|违约金|差评|升级|人工|"
    r"发票争议|假货|冒充|盗刷|扣款|余额|账户异常"
)

# 纯政策信号：配合高置信度 + KB 命中才允许 rule 档
_POLICY_RE = re.compile(
    r"政策|规则|流程|怎么|如何|多久|几天|什么|是否|能不能|可以吗|"
    r"运费|时效|退货|换货|退款|发票|保修|售后"
)


def routing_enabled() -> bool:
    return os.getenv("COST_ROUTING_ENABLED", "1").lower() in ("1", "true", "yes", "on")


def routing_mode() -> str:
    return os.getenv("COST_ROUTING_MODE", "balanced").lower()


def cheap_model() -> str:
    return os.getenv("COST_CHEAP_MODEL") or settings.model


def standard_model() -> str:
    return settings.model


def route_info() -> dict[str, Any]:
    """/health 与 /cost/stats 披露真实路由配置，不虚报。"""
    return {
        "enabled": routing_enabled(),
        "mode": routing_mode(),
        "cheap_model": cheap_model(),
        "standard_model": standard_model(),
        "tiers": list(TIERS),
    }


def _customer_tier(state: dict) -> str:
    """客户等级来源：显式入参优先，其次客户画像表（VIP/金牌视为高价值）。"""
    explicit = str(state.get("customer_tier") or "").strip().lower()
    if explicit:
        return explicit
    info = state.get("customer_info") or {}
    if isinstance(info, dict):
        if info.get("vip") or str(info.get("level") or "").strip() in ("vip", "金牌", "gold", "钻石"):
            return "vip"
    return ""


# 实验变体允许覆盖的模式；刻意排除 always_rule，避免实验绕过高风险升级
EXPERIMENT_MODES = ("balanced", "aggressive", "always_standard")


def resolve_route(state: dict, phase: str = "draft") -> dict[str, Any]:
    """按当前状态计算成本档位。

    phase=classify 时只有入口信息（客户等级、风险词、订单/历史），
    其余阶段叠加检索命中、置信度、审核打回等图内结果。
    第⑧项：实验变体可通过 routing_mode_override 覆盖路由模式，
    但高风险信号仍强制 standard（always_rule 不允许作为实验覆盖）。
    """
    mode = routing_mode()
    override = str(state.get("routing_mode_override") or "").strip().lower()
    if override in EXPERIMENT_MODES:
        mode = override
    mode_reason = (f"实验路由模式({override})" if override in EXPERIMENT_MODES
                   and override != routing_mode() else f"路由模式 {routing_mode()}")
    if not routing_enabled() or mode == "always_standard":
        return {"tier": "standard", "reasons": [mode_reason], "phase": phase}
    if mode == "always_rule":
        return {"tier": "rule", "reasons": [mode_reason], "phase": phase}

    text = str(state.get("raw_text") or "")
    reasons: list[str] = []
    ctier = _customer_tier(state)
    risk = _RISK_RE.search(text)

    # 1) 高风险 / 高价值客户：强制 standard，后面的降档条件一律不生效
    if ctier in ("vip", "standard", "premium", "gold", "金牌"):
        reasons.append(f"高价值客户({ctier})")
    if risk:
        reasons.append(f"风险关键词({risk.group(0)})")
    if state.get("customer_id") or state.get("order_id"):
        reasons.append("涉及客户/订单数据")
    if state.get("history_summary") or state.get("history_query"):
        reasons.append("多轮上下文")
    if int(state.get("review_round") or 0) > 0 or state.get("review_issues"):
        reasons.append("审核打回重写")
    if state.get("hard_check_passed") is False:
        reasons.append("证据锚定失败")

    if reasons:
        tier = "standard"
    elif phase == "classify":
        # 入口阶段还没有检索结果，默认走便宜档，等 retrieve 后再定稿
        tier = "cheap" if _POLICY_RE.search(text) else "standard"
        reasons.append("入口预分类")
    else:
        hits = state.get("kb_hits") or []
        conf = float(state.get("confidence") or 0.0)
        if not hits or conf < settings.confidence_threshold:
            tier = "standard"
            reasons.append("无知识库命中或置信度不足")
        elif state.get("need_human"):
            tier = "standard"
            reasons.append("需转人工")
        elif _POLICY_RE.search(text) and not state.get("order_info") \
                and not state.get("tool_results"):
            # balanced 默认走低成本模型（不牺牲回复质量）；
            # 只有显式 aggressive 才启用零调用的模板草稿档。
            tier = "rule" if mode == "aggressive" else "cheap"
            reasons.append("纯政策问答且知识库置信充分"
                           + ("（规则模板）" if tier == "rule" else "（低成本档）"))
        else:
            tier = "cheap"
            reasons.append("需自然语言润色")

    # 实验覆盖只作为展示依据附在最前，不参与上方"有风险理由→standard"的判定
    if override in EXPERIMENT_MODES and override != routing_mode():
        reasons = [mode_reason] + reasons
    return {"tier": tier, "reasons": reasons, "phase": phase}


def stage_allowed(route_or_state: dict | str, stage: str) -> bool:
    """该档位是否允许在此阶段调用 LLM。"""
    tier = route_or_state if isinstance(route_or_state, str) else \
        (route_or_state.get("tier") or "standard")
    return _TIER_RANK.get(tier, 2) >= _TIER_RANK.get(_STAGE_MIN_TIER.get(stage, "standard"), 2)


def model_for(tier: str, stage: str) -> str:
    """档位 + 阶段 → 实际模型名。"""
    if stage == "draft" and tier == "cheap":
        return cheap_model()
    return standard_model()


def get_llm_for(tier: str, stage: str, temperature: float | None = None):
    """获取该档位对应模型的 ChatOpenAI 实例，不改全局 settings.model。

    标准档复用 config.get_llm() 单一入口（便于统一 patch 与维护），
    只有 cheap 档指向不同模型时才单独构造。
    """
    model = model_for(tier, stage)
    if model == settings.model:
        from .config import get_llm
        return get_llm(temperature=temperature)

    from langchain_openai import ChatOpenAI

    if not settings.api_key:
        raise RuntimeError("未配置 DEEPSEEK_API_KEY")
    return ChatOpenAI(
        model=model,
        api_key=settings.api_key,
        base_url=settings.base_url,
        temperature=settings.temperature if temperature is None else temperature,
        timeout=settings.llm_timeout,
        max_retries=settings.llm_max_retries,
    )
