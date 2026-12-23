"""LLM token 计量与成本估算（第⑥项）。

单价来自可配置表 COST_PRICE_JSON（单位：元 / 百万 token），默认是 DeepSeek
公开标价；未知模型不猜价格、cost=0 且 priced=False，绝不虚报金额。
指标同时进 /metrics（Prometheus）与 cost_events 表（可按决策/版本归因）。
"""
from __future__ import annotations

import json
import os
from typing import Any

from .metrics import inc as metric_inc, register

# 元 / 百万 token；DeepSeek 公开价，生产建议在 .env 用 COST_PRICE_JSON 覆盖
DEFAULT_PRICES: dict[str, dict[str, float]] = {
    "deepseek-chat": {"input": 2.0, "output": 8.0},
    "deepseek-reasoner": {"input": 4.0, "output": 16.0},
}

register("tickemate_llm_tokens_total", "LLM token 消耗（按阶段、模型、方向）")
register("tickemate_estimated_cost_cny_total", "按单价表估算的 LLM 费用（元）")
register("tickemate_cost_route_total", "成本路由档位计数（rule/cheap/standard）")
register("tickemate_cost_saving_rate", "相对 always_standard 基线的估算成本节省率", kind="gauge")
register("tickemate_estimated_cost_saved_cny", "相对 always_standard 基线的累计估算节省（元）",
         kind="gauge")


def price_table() -> dict[str, dict[str, float]]:
    """合并默认单价与环境变量覆盖，无效 JSON 时回退默认而不崩溃。"""
    table = {k: dict(v) for k, v in DEFAULT_PRICES.items()}
    raw = os.getenv("COST_PRICE_JSON", "").strip()
    if raw:
        try:
            override = json.loads(raw)
            if isinstance(override, dict):
                for model, p in override.items():
                    if isinstance(p, dict) and "input" in p and "output" in p:
                        table[str(model)] = {"input": float(p["input"]), "output": float(p["output"])}
        except (ValueError, TypeError):
            pass
    return table


def estimate_cost_cny(model: str, prompt_tokens: int, completion_tokens: int) -> tuple[float, bool]:
    """返回 (估算费用元, 是否命中单价表)。未命中返回 (0.0, False)。"""
    p = price_table().get(model)
    if not p:
        return 0.0, False
    cost = (prompt_tokens * p["input"] + completion_tokens * p["output"]) / 1_000_000.0
    return round(cost, 8), True


def extract_usage(response: Any) -> tuple[int, int]:
    """从 LangChain AIMessage / 结构化输出中提取 (prompt_tokens, completion_tokens)。

    兼容 OpenAI 兼容接口的 response_metadata.usage 与 LangChain 的 usage_metadata；
    两者都取不到时返回 (0, 0) —— 不伪造 token 数。
    """
    md = getattr(response, "response_metadata", None)
    if isinstance(md, dict):
        for key in ("usage", "token_usage"):
            u = md.get(key)
            if isinstance(u, dict):
                pin = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
                pout = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
                if pin or pout:
                    return pin, pout
    um = getattr(response, "usage_metadata", None)
    if isinstance(um, dict):
        pin = int(um.get("input_tokens") or um.get("prompt_tokens") or 0)
        pout = int(um.get("output_tokens") or um.get("completion_tokens") or 0)
        if pin or pout:
            return pin, pout
    extra = getattr(response, "__response_metadata__", None)
    if isinstance(extra, dict):
        u = extra.get("usage") or {}
        if isinstance(u, dict):
            return (int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0))
    return 0, 0


def record_usage(stage: str, model: str, response: Any) -> dict[str, Any]:
    """记一次真实 LLM 调用的 token 与估算费用，返回可落库的明细。"""
    pin, pout = extract_usage(response)
    cost, priced = estimate_cost_cny(model, pin, pout)
    metric_inc("tickemate_llm_tokens_total",
               {"stage": stage, "model": model, "kind": "input"}, pin)
    metric_inc("tickemate_llm_tokens_total",
               {"stage": stage, "model": model, "kind": "output"}, pout)
    metric_inc("tickemate_estimated_cost_cny_total", {"stage": stage, "model": model}, cost)
    return {
        "stage": stage,
        "model": model,
        "prompt_tokens": pin,
        "completion_tokens": pout,
        "estimated_cost_cny": cost,
        "priced": priced,
    }


def summarize(usage: list[dict] | None, tier: str = "", reasons: list[str] | None = None) -> dict[str, Any]:
    """把节点累计的调用明细汇总成 /tickets/process 的 cost 字段。"""
    rows = [u for u in (usage or []) if isinstance(u, dict)]
    pin = sum(int(r.get("prompt_tokens") or 0) for r in rows)
    pout = sum(int(r.get("completion_tokens") or 0) for r in rows)
    cost = round(sum(float(r.get("estimated_cost_cny") or 0.0) for r in rows), 8)
    by_stage: dict[str, int] = {}
    for r in rows:
        by_stage[r["stage"]] = by_stage.get(r["stage"], 0) + 1
    return {
        "tier": tier,
        "reasons": list(reasons or []),
        "calls": len(rows),
        "prompt_tokens": pin,
        "completion_tokens": pout,
        "total_tokens": pin + pout,
        "estimated_cost_cny": cost,
        "priced": all(bool(r.get("priced")) for r in rows) if rows else True,
        "by_stage": by_stage,
    }


def _num(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def roi_report(stats: dict, routing: dict | None = None) -> dict:
    """把成本聚合换算成 ROI：相对 always_standard 实测基线省了多少。

    基线口径（刻意不虚报）：用同一统计窗口内 standard 档的「每单实测均值」
    （decisions_by_tier.standard 的 tokens/n、cost/n、calls/n）作为"这些工单
    如果全部走 standard 会花多少"的单价，再乘各档工单数。没有 standard 样本
    时 baseline.available=False，节省数字一律为 None，绝不猜单价。
    只对比有明确档位的决策；历史无成本归因的决策（unknown）单列
    unattributed_decisions 披露，绝不混进基线制造虚假节省。
    节省率可能为负（某档比基线还贵），如实返回，不裁剪成 0。
    """
    from .cost_router import TIERS

    by_tier = stats.get("by_tier") or {}
    decisions = stats.get("decisions_by_tier") or {}
    routing = routing or stats.get("routing") or {}
    comparable = {t: (v or {}) for t, v in decisions.items() if t in TIERS}
    unattributed = sum(int(_num((v or {}).get("n")))
                       for t, v in decisions.items() if t not in TIERS)

    std = decisions.get("standard") or {}
    n_std = int(_num(std.get("n")))
    tok_per = _num(std.get("tokens")) / n_std if n_std else 0.0
    cost_per = _num(std.get("estimated_cost_cny")) / n_std if n_std else 0.0
    calls_per = _num((by_tier.get("standard") or {}).get("calls")) / n_std if n_std else 0.0
    available = n_std > 0 and (tok_per > 0 or cost_per > 0)

    total_n = sum(int(_num(v.get("n"))) for v in comparable.values())
    share = {k: round(int(_num(v.get("n"))) / total_n, 4)
             for k, v in comparable.items()} if total_n else {}

    per_tier: dict[str, dict] = {}
    for tier, v in comparable.items():
        v = v or {}
        n = int(_num(v.get("n")))
        actual_tok = _num(v.get("tokens"))
        actual_cost = _num(v.get("estimated_cost_cny"))
        base_tok, base_cost = tok_per * n, cost_per * n
        actual_calls = _num((by_tier.get(tier) or {}).get("calls"))
        per_tier[tier] = {
            "n": n,
            "actual_tokens": int(actual_tok),
            "baseline_tokens": round(base_tok, 2) if available else None,
            "saved_tokens": round(base_tok - actual_tok, 2) if available else None,
            "actual_cost_cny": round(actual_cost, 8),
            "baseline_cost_cny": round(base_cost, 8) if available else None,
            "saved_cost_cny": round(base_cost - actual_cost, 8) if available else None,
            "saving_rate": (round((base_cost - actual_cost) / base_cost, 4)
                            if available and base_cost > 0 else None),
            "saved_llm_calls": (round(calls_per * n - actual_calls, 2)
                               if available else None),
        }

    total: dict[str, Any] = {"decisions": total_n,
                             "unattributed_decisions": unattributed}
    if available:
        saved_tok = sum(float(x["saved_tokens"] or 0) for x in per_tier.values())
        saved_cost = sum(float(x["saved_cost_cny"] or 0) for x in per_tier.values())
        saved_calls = sum(float(x["saved_llm_calls"] or 0) for x in per_tier.values())
        base_tok_total = sum(float(x["baseline_tokens"] or 0) for x in per_tier.values())
        base_cost_total = sum(float(x["baseline_cost_cny"] or 0) for x in per_tier.values())
        total.update({
            # 实际值只取参与对比档位的决策汇总，不与 cost_events 全量混算
            "actual_tokens": int(sum(x["actual_tokens"] for x in per_tier.values())),
            "baseline_tokens": round(base_tok_total, 2),
            "saved_tokens": round(saved_tok, 2),
            "actual_cost_cny": round(sum(x["actual_cost_cny"] for x in per_tier.values()), 8),
            "baseline_cost_cny": round(base_cost_total, 8),
            "saved_cost_cny": round(saved_cost, 8),
            "saving_rate": (round(saved_cost / base_cost_total, 4)
                            if base_cost_total > 0 else None),
            "saved_llm_calls": round(saved_calls, 2),
        })
    else:
        total.update({"saved_tokens": None, "saved_cost_cny": None,
                      "saving_rate": None, "saved_llm_calls": None})

    cheap = str(routing.get("cheap_model") or "")
    standard = str(routing.get("standard_model") or "")
    return {
        "baseline": {
            "available": available,
            "source": "同一统计窗口内 standard 档决策的每单实测均值（tokens/cost/calls）",
            "sample_decisions": n_std,
            "per_decision_tokens": round(tok_per, 2) if available else None,
            "per_decision_cost_cny": round(cost_per, 8) if available else None,
            "per_decision_calls": round(calls_per, 2) if available else None,
        },
        "total": total,
        "by_tier": per_tier,
        "tier_share": share,
        "cheap_model_is_distinct": bool(cheap and standard and cheap != standard),
        "note": ("相对 always_standard 的估算节省，基于实测基线均值换算，非账单实付金额；"
                 "无 standard 档样本时不输出节省数字；历史无归因决策单列不参与对比；"
                 "节省率可为负，如实披露"),
    }
