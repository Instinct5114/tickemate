"""成本分级路由与 token/费用归因合同测试（第⑥项）。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src import cost, cost_router
from src.cost_router import resolve_route, stage_allowed
from src.db import cost_stats, get_cost_events, save_cost_events, save_decision


def _state(**kw):
    base = {
        "raw_text": "退款多久到账",
        "confidence": 0.9,
        "kb_hits": [{"source": "退款时效.md"}],
        "category": "退款售后",
        "cost_usage": [],
    }
    base.update(kw)
    return base


@pytest.fixture(autouse=True)
def _balanced(monkeypatch):
    monkeypatch.setenv("COST_ROUTING_ENABLED", "1")
    monkeypatch.setenv("COST_ROUTING_MODE", "balanced")
    monkeypatch.delenv("COST_CHEAP_MODEL", raising=False)
    monkeypatch.delenv("COST_PRICE_JSON", raising=False)


# ------------------------------------------------------------------ 路由判定

def test_pure_policy_falls_to_cheap_by_default():
    r = resolve_route(_state())
    assert r["tier"] == "cheap"
    assert "低成本档" in "".join(r["reasons"])


@pytest.mark.parametrize("text", [
    "你们保证赔我500元吗",
    "我要投诉，退款金额不对",
    "账号疑似盗刷，扣款了怎么办",
])
def test_risk_keywords_force_standard(text):
    assert resolve_route(_state(raw_text=text))["tier"] == "standard"


def test_vip_customer_forces_standard():
    assert resolve_route(_state(customer_tier="vip"))["tier"] == "standard"
    assert resolve_route(_state(customer_info={"vip": 1, "level": "普通"}))["tier"] == "standard"


@pytest.mark.parametrize("patch", [
    {"order_id": "A1001"},
    {"customer_id": "C001"},
    {"history_summary": "「本单历史对话」"},
    {"review_round": 1},
    {"hard_check_passed": False},
    {"confidence": 0.2},
    {"kb_hits": []},
])
def test_complex_signals_force_standard(patch):
    assert resolve_route(_state(**patch))["tier"] == "standard"


def test_aggressive_mode_enables_zero_call_rule_tier(monkeypatch):
    monkeypatch.setenv("COST_ROUTING_MODE", "aggressive")
    assert resolve_route(_state())["tier"] == "rule"
    assert resolve_route(_state(raw_text="保证赔我500元"))["tier"] == "standard"


def test_explicit_modes_and_disable(monkeypatch):
    monkeypatch.setenv("COST_ROUTING_MODE", "always_rule")
    assert resolve_route(_state(raw_text="保证赔我500"))["tier"] == "rule"
    monkeypatch.setenv("COST_ROUTING_MODE", "always_standard")
    assert resolve_route(_state())["tier"] == "standard"
    monkeypatch.setenv("COST_ROUTING_ENABLED", "0")
    assert resolve_route(_state())["tier"] == "standard"


def test_stage_allowed_matrix():
    assert stage_allowed("rule", "classify") is True
    assert stage_allowed("rule", "selfcheck") is True
    assert stage_allowed("rule", "draft") is False
    assert stage_allowed("rule", "act") is False
    assert stage_allowed("cheap", "draft") is True
    assert stage_allowed("cheap", "act") is False
    assert stage_allowed("standard", "act") is True


def test_model_for_and_cheap_override(monkeypatch):
    monkeypatch.setenv("COST_CHEAP_MODEL", "deepseek-cheap")
    assert cost_router.model_for("cheap", "draft") == "deepseek-cheap"
    assert cost_router.model_for("cheap", "classify") == cost_router.standard_model()
    assert cost_router.model_for("standard", "draft") == cost_router.standard_model()


# ------------------------------------------------------------------ token 与费用

def test_extract_usage_compatible_shapes():
    assert cost.extract_usage(
        SimpleNamespace(response_metadata={"usage": {"prompt_tokens": 120, "completion_tokens": 40}})
    ) == (120, 40)
    assert cost.extract_usage(
        SimpleNamespace(usage_metadata={"input_tokens": 88, "output_tokens": 12})
    ) == (88, 12)
    assert cost.extract_usage(SimpleNamespace(response_metadata={})) == (0, 0)


def test_estimate_cost_and_price_override(monkeypatch):
    c, priced = cost.estimate_cost_cny("deepseek-chat", 1_000_000, 1_000_000)
    assert priced is True and c == 10.0
    c2, priced2 = cost.estimate_cost_cny("unknown-model", 999, 999)
    assert priced2 is False and c2 == 0.0
    monkeypatch.setenv("COST_PRICE_JSON", json.dumps({"deepseek-chat": {"input": 1.0, "output": 3.0}}))
    c3, _ = cost.estimate_cost_cny("deepseek-chat", 1_000_000, 1_000_000)
    assert c3 == 4.0
    monkeypatch.setenv("COST_PRICE_JSON", "{bad json")
    assert cost.estimate_cost_cny("deepseek-chat", 0, 0)[1] is True


def test_record_usage_updates_metrics_and_summarize():
    resp = SimpleNamespace(response_metadata={"usage": {"prompt_tokens": 500, "completion_tokens": 100}})
    entry = cost.record_usage("draft", "deepseek-chat", resp)
    assert entry["prompt_tokens"] == 500 and entry["completion_tokens"] == 100
    assert entry["estimated_cost_cny"] == pytest.approx((500 * 2.0 + 100 * 8.0) / 1e6)
    s = cost.summarize([entry], tier="cheap", reasons=["纯政策"])
    assert s["calls"] == 1 and s["total_tokens"] == 600 and s["tier"] == "cheap"


# ------------------------------------------------------------------ 落库与 API

def test_cost_events_and_stats(tmp_path, monkeypatch):
    from src.db import init_db
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "cost.db"))
    init_db()
    did = save_decision("T-C1", "退款多久到账", category="退款售后",
                        cost_tier="cheap", cost_tokens=600, cost_cny=0.0018)
    n = save_cost_events(did, "T-C1", "cheap", ["纯政策"], [
        {"stage": "draft", "model": "deepseek-chat", "prompt_tokens": 500,
         "completion_tokens": 100, "estimated_cost_cny": 0.0018, "priced": True},
        {"stage": "classify", "model": "mystery", "prompt_tokens": 10,
         "completion_tokens": 5, "estimated_cost_cny": 0.0, "priced": False},
    ])
    assert n == 2
    ev = get_cost_events(did)
    assert len(ev) == 2 and ev[0]["stage"] == "draft"
    st = cost_stats(0)
    assert st["total_calls"] == 2 and st["total_tokens"] == 615
    assert st["by_tier"]["cheap"]["calls"] == 2
    assert st["decisions_by_tier"]["cheap"]["n"] == 1
    assert st["unpriced_models"] == ["mystery"]


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    from src import config
    monkeypatch.setattr(config.settings, "sqlite_path", str(tmp_path / "cost.db"))
    from src import db as dbmod
    dbmod.init_db()
    return dbmod


def test_api_cost_fields_and_stats(tmp_db):
    from src.api import app

    with TestClient(app) as client:
        h = client.get("/health").json()
        assert h["cost_routing"]["tiers"] == ["rule", "cheap", "standard"]
        out = client.post("/tickets/process", json={
            "ticket_id": "T-C-API", "content": "退款多久到账", "customer_tier": "vip"
        }).json()
        assert out["cost"]["tier"] == "standard"
        assert out["cost"]["calls"] == 0  # USE_LLM=0 不伪报 token
        assert out["cost"]["total_tokens"] == 0
        d = client.get(f"/decisions/{out['decision_id']}").json()
        assert d["cost_tier"] == "standard" and d["cost_events"] == []
        s = client.get("/cost/stats").json()
        assert s["routing"]["mode"] == "balanced"
        assert "prices" in s
        assert "roi" in s
        roi = client.get("/cost/roi").json()
        assert roi["baseline"]["available"] is False  # 无 standard 实测样本不虚报
        assert roi["total"]["saved_cost_cny"] is None


# ------------------------------------------------------------------ ROI 可观测

def _roi_stats():
    return {
        "by_tier": {"standard": {"calls": 8}, "cheap": {"calls": 6}, "rule": {"calls": 2}},
        "decisions_by_tier": {
            "standard": {"n": 2, "tokens": 2000, "estimated_cost_cny": 0.004},
            "cheap": {"n": 3, "tokens": 1500, "estimated_cost_cny": 0.0015},
            "rule": {"n": 1, "tokens": 0, "estimated_cost_cny": 0.0},
        },
        "total_tokens": 3500,
        "total_estimated_cost_cny": 0.0055,
        "routing": {"cheap_model": "deepseek-chat", "standard_model": "deepseek-reasoner"},
    }


def test_roi_report_without_standard_baseline_does_not_fabricate():
    stats = _roi_stats()
    stats["decisions_by_tier"].pop("standard")
    stats["by_tier"].pop("standard")
    roi = cost.roi_report(stats)
    assert roi["baseline"]["available"] is False
    assert roi["baseline"]["per_decision_tokens"] is None
    assert roi["total"]["saved_tokens"] is None
    assert roi["total"]["saved_cost_cny"] is None
    assert roi["total"]["saving_rate"] is None
    assert roi["by_tier"]["cheap"]["saved_tokens"] is None


def test_roi_report_computes_savings_from_real_standard_baseline():
    roi = cost.roi_report(_roi_stats())
    assert roi["baseline"]["available"] is True
    assert roi["baseline"]["sample_decisions"] == 2
    assert roi["baseline"]["per_decision_tokens"] == 1000.0
    assert roi["baseline"]["per_decision_cost_cny"] == 0.002
    cheap = roi["by_tier"]["cheap"]
    assert cheap["baseline_tokens"] == 3000.0 and cheap["saved_tokens"] == 1500.0
    assert cheap["saving_rate"] == 0.75 and cheap["saved_llm_calls"] == 6.0
    assert roi["by_tier"]["rule"]["saving_rate"] == 1.0
    assert roi["by_tier"]["standard"]["saved_cost_cny"] == 0.0
    assert roi["total"]["decisions"] == 6 and roi["total"]["saved_tokens"] == 2500.0
    assert roi["total"]["saving_rate"] == 0.5417
    assert roi["tier_share"] == {"standard": 0.3333, "cheap": 0.5, "rule": 0.1667}
    assert roi["cheap_model_is_distinct"] is True


def test_roi_report_excludes_unattributed_decisions():
    stats = _roi_stats()
    stats["decisions_by_tier"]["unknown"] = {"n": 100, "tokens": 0,
                                             "estimated_cost_cny": 0.0}
    roi = cost.roi_report(stats)
    assert roi["total"]["decisions"] == 6
    assert roi["total"]["unattributed_decisions"] == 100
    assert "unknown" not in roi["tier_share"] and "unknown" not in roi["by_tier"]
    assert roi["total"]["saved_tokens"] == 2500.0  # 不被 100 条旧决策放大
    assert roi["total"]["actual_tokens"] == 3500
    assert roi["total"]["saving_rate"] == 0.5417


def test_roi_report_handles_negative_savings_and_empty_stats():
    stats = _roi_stats()
    stats["decisions_by_tier"]["cheap"] = {"n": 1, "tokens": 5000,
                                          "estimated_cost_cny": 0.02}
    roi = cost.roi_report(stats)
    assert roi["by_tier"]["cheap"]["saved_tokens"] == -4000.0  # 比基线还贵，如实披露
    assert roi["by_tier"]["cheap"]["saving_rate"] < 0
    empty = cost.roi_report({})
    assert empty["baseline"]["available"] is False
    assert empty["tier_share"] == {} and empty["by_tier"] == {}
