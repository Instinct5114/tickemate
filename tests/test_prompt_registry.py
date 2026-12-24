"""第⑨项 Prompt 版本管理：注册表、真实正文切换、归因与 API 契约。"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src import prompt_registry as P
from src.config import settings
from src.db import get_decision, init_db, save_decision, save_feedback_with_context


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "sqlite_path", str(tmp_path / "prompt.db"))
    init_db(reset=True)
    with get_conn() as conn:
        conn.execute("DELETE FROM prompt_versions WHERE status != 'builtin'")
        for t in ("audit_events", "cost_events", "feedback", "decisions", "experiments"):
            conn.execute(f"DELETE FROM {t}")
    yield
    init_db(reset=True)


def get_conn():
    from src.db import get_conn as _gc
    return _gc()


def _v2_content(suffix: str = "V2-REGISTRY") -> str:
    base = P.get_version("draft", "builtin")["content"]
    return base + f"\n【版本标识】{suffix}"


# ------------------------------------------------------------------ 注册表

def test_builtin_bootstrap_idempotent_and_hashed(isolated_db):
    rows = P.list_versions()
    assert {r["name"] for r in rows} == set(P.PROMPT_NAMES)
    assert all(r["status"] == "builtin" and r["version"] == "builtin" for r in rows)
    assert all(len(r["content_sha256"]) == 64 for r in rows)
    assert P.bootstrap_builtin() == 0, "重复 bootstrap 不应新增行"
    assert len(P.list_versions()) == 3


def test_create_validation_rejects_bad_templates(isolated_db):
    with pytest.raises(ValueError, match="模板名"):
        P.create_version("unknown", "v1", _v2_content())
    with pytest.raises(ValueError, match="太短"):
        P.create_version("draft", "v1", "太短")
    with pytest.raises(ValueError, match="锚点"):
        P.create_version("draft", "v2", "一段没有任何约束锚点的长文本" * 5)
    with pytest.raises(ValueError, match="占位符"):
        P.create_version("draft", "v3", _v2_content().replace("不许编造", "不许编造")
                         + "\n未知变量 {mystery_var}")
    with pytest.raises(ValueError, match="不能叫 builtin"):
        P.create_version("draft", "builtin", _v2_content())
    v = P.create_version("draft", "v1", _v2_content(), "测试版本", actor="key:test")
    assert v["status"] == "draft" and v["changelog"] == "测试版本"
    with pytest.raises(ValueError, match="已存在"):
        P.create_version("draft", "v1", _v2_content("OTHER"))


def test_activate_exclusive_and_rollback(isolated_db):
    P.create_version("draft", "v1", _v2_content("V1"))
    P.create_version("draft", "v2", _v2_content("V2"))
    P.activate("draft", "v1")
    assert P.active_versions()["draft"]["version"] == "v1"
    P.activate("draft", "v2")
    assert P.active_versions()["draft"]["version"] == "v2"
    assert P.get_version("draft", "v1")["status"] == "archived", "旧 active 必须自动归档"
    assert len([r for r in P.list_versions("draft") if r["status"] == "active"]) == 1
    r = P.rollback_active("draft")
    assert r["rolled_back_to"] == "v1" and P.active_versions()["draft"]["version"] == "v1"
    P.archive_version("draft", "v1")
    assert "draft" not in P.active_versions()
    # 当前无 active 时，回滚到激活日志中最近一次激活过的版本（v1）
    assert P.rollback_active("draft")["rolled_back_to"] == "v1"
    P.archive_version("draft", "v1")
    with get_conn() as conn:
        conn.execute("DELETE FROM prompt_activation_log WHERE name='draft'")
    assert P.rollback_active("draft")["already_builtin"] is True
    assert P.activation_history("draft") == [], "无激活历史时回滚不应产生新激活记录"


def test_resolve_priority_and_miss(isolated_db):
    assert P.resolve_all()["prompt_version"] == "builtin"
    assert all(r["source"] == "builtin" for r in P.resolve_all()["resolved"].values())
    P.create_version("classify", "v9", P.get_version("classify", "builtin")["content"])
    P.activate("classify", "v9")
    assert P.resolve_all()["prompt_version"] == "classify:v9"
    over = P.resolve_all("v9")
    assert over["resolved"]["classify"]["source"] == "experiment_variant"
    assert over["override_miss"], "未登记的模板应显式记录覆盖未命中"
    miss = P.resolve_all("not-exist")
    assert all("未登记" in m for m in miss["override_miss"])
    assert miss["resolved"]["classify"]["source"] == "active", "坏覆盖不能顶掉 active"


def test_version_report_attributes_by_prompt_version(isolated_db):
    for pv, handoff in (("builtin", 1), ("draft:v2", 0)):
        for i in range(3):
            did = save_decision(f"T-{pv}-{i}", "退款多久到账", confidence=0.8,
                                need_human=bool(i < handoff), cost_cny=0.002,
                                prompt_version=pv)
            if i == 0:
                save_feedback_with_context(f"T-{pv}-{i}", "草稿", "人工回复",
                                           decision_id=did, adopted=True)
    rep = P.version_report()
    by = {v["prompt_version"]: v for v in rep["versions"]}
    assert by["builtin"]["samples"] == 3 and by["draft:v2"]["samples"] == 3
    assert by["builtin"]["need_human_rate"] > by["draft:v2"]["need_human_rate"]
    assert by["draft:v2"]["feedback_count"] == 1
    assert rep["total_samples"] == 6


# ------------------------------------------------------------------ 真正切换正文

class _CaptureLLM:
    """捕获送进模型的完整 prompt 文本，验证版本正文真的生效而非只写标签。"""
    def __init__(self):
        self.prompts: list[str] = []

    def invoke(self, prompt, *a, **k):
        self.prompts.append(prompt if isinstance(prompt, str) else str(prompt))
        return MagicMock(content="已为您登记，稍后回复。")

    def with_structured_output(self, *a, **k):
        return self


def _draft_state(prompt_versions: dict | None = None) -> dict:
    return {
        "ticket_id": "T-PROMPT", "raw_text": "退款多久到账", "category": "退款售后",
        "assigned_expert": "refund",
        "kb_hits": [{"text": "退款1-3个工作日到账", "source": "退款.md#到账", "score": 0.8}],
        "order_info": None, "tool_results": [], "missing_info": [], "trace": [],
        "prompt_versions": prompt_versions or P.resolve_all(),
    }


def test_active_version_reaches_model_prompt(isolated_db):
    from src.nodes import draft_node
    marker = "ACTIVE-V7-MARKER"
    P.create_version("draft", "v7", _v2_content(marker))
    P.activate("draft", "v7")
    fake = _CaptureLLM()
    with patch("src.nodes.settings.use_llm", True), \
         patch("src.nodes._llm_for", return_value=fake):
        draft_node(_draft_state())
    assert fake.prompts and marker in fake.prompts[0], "激活版本正文必须真进模型"


def test_experiment_variant_override_reaches_model_prompt(isolated_db):
    from src.nodes import draft_node
    marker = "VARIANT-V8-MARKER"
    P.create_version("draft", "v8", _v2_content(marker))  # 保持 draft，不激活
    fake = _CaptureLLM()
    state = _draft_state(P.resolve_all("v8"))
    with patch("src.nodes.settings.use_llm", True), \
         patch("src.nodes._llm_for", return_value=fake):
        draft_node(state)
    assert fake.prompts and marker in fake.prompts[0], "实验变体覆盖必须真进模型"
    assert P.version_tag(state["prompt_versions"]["resolved"]) == "draft:v8"


def test_builtin_fallback_never_breaks_main_flow(isolated_db):
    from src.nodes import draft_node
    fake = _CaptureLLM()
    bad = {"resolved": {}, "prompt_version": "builtin", "override_version": "", "override_miss": []}
    with patch("src.nodes.settings.use_llm", True), \
         patch("src.nodes._llm_for", return_value=fake):
        out = draft_node(_draft_state(bad))
    assert fake.prompts and "不许编造" in fake.prompts[0]
    assert out["draft_reply"]


# ------------------------------------------------------------------ 链路与 API

def test_run_ticket_writes_real_prompt_version(isolated_db, monkeypatch):
    from src.graph import run_ticket
    P.create_version("draft", "v5", _v2_content("V5"))
    P.activate("draft", "v5")
    out = run_ticket("T-PV-1", "退货政策是什么")
    assert out.prompt_version == "draft:v5"
    assert get_decision(out.decision_id)["prompt_version"] == "draft:v5"


def test_experiment_variant_drives_distinct_prompt_versions(isolated_db):
    from src import experiment as E
    from src.graph import run_ticket
    P.create_version("draft", "v3", _v2_content("V3"))
    E.create_experiment("ab-prompt", [
        {"name": "control", "weight": 50, "prompt_version": ""},
        {"name": "treatment", "weight": 50, "prompt_version": "v3"},
    ])
    E.start_experiment("ab-prompt", traffic_pct=100)
    seen: dict[str, set[str]] = {}
    for i in range(24):
        out = run_ticket(f"T-PV-{i}", "退货政策是什么")
        v = out.experiment.get("variant")
        seen.setdefault(v, set()).add(out.prompt_version)
    assert "control" in seen and "treatment" in seen
    assert seen["control"] == {"builtin"}
    assert seen["treatment"] == {"draft:v3"}, "变体必须真正切到不同正文版本"
    E.rollback_experiment("ab-prompt", "测试结束")


def test_api_contract_and_auth(isolated_db, monkeypatch):
    from src.api import app
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "api_keys", "test-key-123")
    monkeypatch.setattr(settings, "rate_limit_enabled", False)
    h = {"X-API-Key": "test-key-123"}
    with TestClient(app) as c:
        assert c.get("/prompts").status_code == 401
        assert c.get("/prompts", headers=h).json()["registry"]["registered"] == 3
        bad = c.post("/prompts/versions", headers=h,
                     json={"name": "draft", "version": "v1", "content": "太短"})
        assert bad.status_code == 400
        ok = c.post("/prompts/versions", headers=h,
                    json={"name": "draft", "version": "v1", "content": _v2_content("API-V1"),
                          "changelog": "API 创建"})
        assert ok.status_code == 200 and ok.json()["status"] == "draft"
        assert c.post("/prompts/versions/draft/v1/activate", headers=h).json()["active"]["draft"]["version"] == "v1"
        assert c.get("/prompts/resolve?override_version=v1", headers=h).json()["resolved"]["draft"]["source"] == "experiment_variant"
        assert c.get("/health").json()["prompt_registry"]["active"]["draft"]["version"] == "v1"
        out = c.post("/tickets/process", headers=h,
                     json={"ticket_id": "T-PV-API", "content": "退货政策是什么"}).json()
        assert out["prompt_version"] == "draft:v1"
        rep = c.get("/prompts/report", headers=h).json()
        assert any(v["prompt_version"] == "draft:v1" for v in rep["versions"])
        assert c.post("/prompts/versions/draft/v1/archive", headers=h).status_code == 200
        assert c.get("/prompts/versions/draft/missing", headers=h).status_code == 404
