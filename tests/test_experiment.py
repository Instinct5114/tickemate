"""第⑧项灰度发布与 A/B 实验：稳定分桶、渐进放量、护栏自动回滚与 API 契约。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from src import audit, experiment as E
from src.config import settings
from src.cost_router import EXPERIMENT_MODES, resolve_route
from src.db import get_conn, init_db, save_decision, save_feedback_with_context

VARIANTS = [
    {"name": "control", "weight": 50, "tier_mode": "balanced"},
    {"name": "treatment", "weight": 50, "tier_mode": "aggressive"},
]


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "sqlite_path", str(tmp_path / "experiment.db"))
    init_db(reset=True)
    with get_conn() as conn:
        for t in ("audit_events", "cost_events", "feedback", "decisions", "experiments"):
            conn.execute(f"DELETE FROM {t}")
    yield
    init_db(reset=True)


def test_bucket_stable_and_distributed():
    assert E.bucket("C001", "ab-1") == E.bucket("C001", "ab-1")
    assert E.bucket("C001", "ab-1") != E.bucket("C002", "ab-1")
    buckets = [E.bucket(f"C{i}", "ab-1") for i in range(1000)]
    assert min(buckets) >= 0 and max(buckets) < 100
    assert 7 <= sum(1 for b in buckets if b < 10) / 10 <= 13  # 10% 桶占比合理


def test_create_validation_and_lifecycle(isolated_db):
    with pytest.raises(ValueError, match="至少需要 2 个变体"):
        E.create_experiment("bad", [VARIANTS[0]])
    with pytest.raises(ValueError, match="权重之和必须为 100"):
        E.create_experiment("bad", [{"name": "ctrl", "weight": 30},
                                    {"name": "trt", "weight": 30}])
    with pytest.raises(ValueError, match="不在变体中"):
        E.create_experiment("bad", VARIANTS, baseline_variant="missing")
    with pytest.raises(ValueError, match="主指标"):
        E.create_experiment("bad", VARIANTS, primary_metric="unknown")
    with pytest.raises(ValueError, match="实验名"):
        E.create_experiment("bad name!", VARIANTS)

    exp = E.create_experiment("ab-tier", VARIANTS, actor="key:op")
    assert exp["status"] == "draft" and exp["traffic_pct"] == 0
    assert E.assign("C001") is None
    with pytest.raises(ValueError, match="已存在"):
        E.create_experiment("ab-tier", VARIANTS)

    E.start_experiment("ab-tier", traffic_pct=10, actor="key:op")
    assert E.active_info()["active"] is True
    with pytest.raises(ValueError, match="已有运行中的实验"):
        E.create_experiment("ab-other", VARIANTS)
        E.start_experiment("ab-other", traffic_pct=10)

    # 渐进放量：已入灰度的 bucket 变体不翻转
    keys = [f"C{i}" for i in range(300)]
    at_10 = {k: E.assign(k)["variant"] for k in keys if E.assign(k)}
    assert at_10
    E.set_traffic("ab-tier", 100, actor="key:op")
    at_100 = {k: E.assign(k)["variant"] for k in keys if E.assign(k)}
    assert all(at_100[k] == v for k, v in at_10.items())
    assert len(at_100) > len(at_10)
    assert set(at_100.values()) == {"control", "treatment"}

    E.pause_experiment("ab-tier", actor="key:op")
    assert E.assign("C001") is None
    E.start_experiment("ab-tier", traffic_pct=50, actor="key:op")
    E.rollback_experiment("ab-tier", "人工回滚", actor="key:op")
    assert E.get_experiment("ab-tier")["status"] == "rolled_back"
    assert E.get_experiment("ab-tier")["traffic_pct"] == 0
    assert E.assign("C001") is None
    assert audit.list_events(action="experiment.rollback")


def test_cost_router_experiment_override_keeps_safety(isolated_db):
    base = {"raw_text": "退货政策是什么", "kb_hits": [{"source": "s"}], "confidence": 0.9}
    assert resolve_route(base, "draft")["tier"] == "cheap"

    treat = {**base, "routing_mode_override": "aggressive"}
    r = resolve_route(treat, "draft")
    assert r["tier"] == "rule"
    assert any("实验路由模式" in x for x in r["reasons"])

    # 高风险信号仍强制 standard，实验绝不绕过安全
    risk = {**treat, "raw_text": "我要投诉并索赔，保证赔我"}
    assert resolve_route(risk, "draft")["tier"] == "standard"
    assert resolve_route({**treat, "order_id": "A1001"}, "draft")["tier"] == "standard"
    assert "always_rule" not in EXPERIMENT_MODES
    assert resolve_route({**treat, "routing_mode_override": "always_rule"},
                         "draft")["tier"] == "cheap"


def _seed_decisions(experiment: str, variant: str, n: int,
                    handoff: int = 0, cost: float = 0.001, adopted: int = 0) -> None:
    for i in range(n):
        did = save_decision(
            ticket_id=f"T-{variant}-{i}", query="退款多久到账",
            confidence=0.9, need_human=(i < handoff),
            cost_cny=cost, experiment_name=experiment, variant=variant,
        )
        if adopted and i < adopted:
            save_feedback_with_context(f"T-{variant}-{i}", "草稿", "草稿",
                                       decision_id=did, adopted=True)


def test_report_and_guardrail_auto_rollback(isolated_db):
    E.create_experiment("ab-guard", VARIANTS, primary_metric="need_human_rate",
                        guardrails={"min_samples": 10, "max_need_human_rate": 0.2})
    E.start_experiment("ab-guard", traffic_pct=100)
    rep = E.experiment_report("ab-guard")
    assert rep["sufficient_samples"] is False
    assert "样本不足" in rep["conclusion"]
    assert E.guardrail_check("ab-guard")["rolled_back"] is False

    _seed_decisions("ab-guard", "control", 10, handoff=0, cost=0.001, adopted=6)
    _seed_decisions("ab-guard", "treatment", 10, handoff=6, cost=0.001, adopted=6)
    rep = E.experiment_report("ab-guard")
    assert rep["total_samples"] == 20 and rep["sufficient_samples"] is True
    by_v = {v["name"]: v for v in rep["variants"]}
    assert by_v["control"]["adopted_rate"] == 1.0
    assert by_v["treatment"]["need_human_rate"] == 0.6
    assert rep["comparisons"][0]["p_value"] < 0.05

    chk = E.guardrail_check("ab-guard", auto_rollback=True)
    assert chk["rolled_back"] is True
    assert any("转人工率" in b for b in chk["breaches"])
    assert E.get_experiment("ab-guard")["status"] == "rolled_back"
    assert audit.list_events(action="experiment.auto_rollback")


def test_api_experiments_contract_and_auth(isolated_db, monkeypatch):
    from src.api import app
    from src.security import reset_limiter

    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "api_keys", "exp-key")
    monkeypatch.setattr(settings, "rate_limit_enabled", False)
    reset_limiter()
    h = {"X-API-Key": "exp-key"}

    with TestClient(app) as client:
        assert client.get("/experiments").status_code == 401
        assert client.post("/experiments", json={"name": "x", "variants": []}).status_code == 401
        r = client.post("/experiments", headers=h, json={"name": "ab-api", "variants": VARIANTS})
        assert r.status_code == 200 and r.json()["status"] == "draft"
        assert client.get("/experiments", headers=h).json()["active"]["active"] is False
        assert client.post("/experiments/ab-api/start?traffic_pct=100",
                           headers=h).json()["status"] == "running"
        assert client.post("/experiments/ab-api/traffic?traffic_pct=10",
                           headers=h).json()["traffic_pct"] == 10
        assert "experiment" in client.get("/health").json()
        # 10% 灰度下挑一个确实落进 bucket 的工单号，验证归因与出参
        key = next(f"T-ABAPI-{i}" for i in range(200)
                   if E.bucket(f"T-ABAPI-{i}", "ab-api") < 10)
        out = client.post("/tickets/process", headers=h,
                          json={"ticket_id": key, "content": "退货政策是什么"}).json()
        assert out["experiment"]["experiment"] == "ab-api"
        assert out["experiment"]["variant"] in ("control", "treatment")
        rep = client.get("/experiments/ab-api/report", headers=h).json()
        assert rep["total_samples"] == 1
        assert client.post("/experiments/ab-api/guardrail-check",
                           headers=h).json()["rolled_back"] is False
        assert client.post("/experiments/ab-api/rollback?reason=验收",
                           headers=h).json()["status"] == "rolled_back"
        assert client.get("/experiments/ab-api", headers=h).status_code == 200
        assert client.get("/experiments/not-exist", headers=h).status_code == 404
