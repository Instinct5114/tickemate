"""难例自动复测（影子回放）：修复后不靠人点按钮也能自动收敛。"""
from __future__ import annotations

import json

import pytest

from src import hard_case_loop as hcl


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    from src import config
    monkeypatch.setattr(config.settings, "sqlite_path", str(tmp_path / "hardcase.db"))
    from src import db as dbmod
    dbmod.init_db()
    return dbmod


def _make_open_case(tmp_db, query: str, human_reply: str = "") -> int:
    """构造一条"当时没做好"的难例：旧决策转人工 + 低置信度。"""
    did = tmp_db.save_decision(
        ticket_id="T-REPLAY", query=query, category="退款售后", confidence=0.2,
        draft_reply="旧版本草稿", need_human=True,
        handoff_reason="置信度不足", handoff_reason_code="LOW_CONFIDENCE",
        prompt_version="old-v0", customer_id="C001", order_id="A1001",
        history=[{"role": "user", "content": "之前问过退款"}],
    )
    return tmp_db.add_hard_case(
        query, category="退款售后", reason="escalated+low_confidence",
        ticket_id="T-REPLAY", decision_id=did, human_reply=human_reply,
        ai_draft="旧版本草稿", prompt_version="old-v0",
    )


def test_recheck_auto_resolves_case_when_ai_now_answers(tmp_db):
    """旧决策转人工的难例，在当前配置下复测通过即自动标记已修复。"""
    cid = _make_open_case(tmp_db, "退款多久到账")
    res = hcl.recheck_case(cid, force=True)
    assert res["skipped"] is False
    assert res["fixed"] is True
    assert res["need_human"] is False
    assert "复测通过" in res["detail"]

    case = [c for c in tmp_db.list_hard_cases(include_resolved=True) if c["id"] == cid][0]
    assert case["resolved"] == 1
    assert case["resolved_by"] == "auto"
    assert case["resolved_note"] and "复测通过" in case["resolved_note"]
    assert case["last_check_at"] and case["last_check_env"]
    stats = tmp_db.hard_case_stats()
    assert stats["auto_resolved"] >= 1
    assert stats["open"] == 0


def test_recheck_keeps_case_open_when_still_needs_human(tmp_db):
    """风险承诺类问题复测仍然转人工：保持未修复并写明原因，不误关。"""
    cid = _make_open_case(tmp_db, "我要投诉，必须赔我 500 元")
    res = hcl.recheck_case(cid, force=True)
    assert res["skipped"] is False
    assert res["fixed"] is False
    assert "仍需转人工" in res["detail"] or "未通过" in res["detail"]
    case = [c for c in tmp_db.list_hard_cases(include_resolved=True) if c["id"] == cid][0]
    assert case["resolved"] == 0
    assert case["last_check_result"] and "未通过" in case["last_check_result"]


def test_recheck_skips_when_env_unchanged(tmp_db):
    """配置没变时不重复跑模型：第二次批量复测 checked=0。"""
    _make_open_case(tmp_db, "退款多久到账")
    first = hcl.recheck_open_cases(limit=10)
    assert first["checked"] >= 1
    second = hcl.recheck_open_cases(limit=10)
    assert second["checked"] == 0, "同一环境下不应重复消耗模型调用"


def test_recheck_is_shadow_and_leaves_user_side_untouched(tmp_db):
    """影子回放不写决策、不进人工队列、不改用户会话。"""
    cid = _make_open_case(tmp_db, "退款多久到账")
    with tmp_db.get_conn() as conn:
        before_q = conn.execute("SELECT COUNT(*) AS n FROM human_queue").fetchone()["n"]
        before_d = conn.execute("SELECT COUNT(*) AS n FROM decisions").fetchone()["n"]
    hcl.recheck_case(cid, force=True)
    with tmp_db.get_conn() as conn:
        after_q = conn.execute("SELECT COUNT(*) AS n FROM human_queue").fetchone()["n"]
        after_d = conn.execute("SELECT COUNT(*) AS n FROM decisions").fetchone()["n"]
    assert after_q == before_q, "复测不得新建人工工单"
    assert after_d == before_d, "影子回放不落决策快照，避免污染反馈归因"


def test_recheck_uses_saved_decision_context(tmp_db):
    """回放按决策快照里的原始上下文重跑，而不是只拿一句孤立的 query。"""
    did = tmp_db.save_decision(
        ticket_id="T-CTX", query="我的退款怎么还没到", category="退款售后",
        confidence=0.2, draft_reply="旧草稿", need_human=True,
        prompt_version="old-v0", customer_id="C002", order_id="A1002",
        history=[{"role": "user", "content": "订单 A1002 申请退款三天了"},
                 {"role": "assistant", "content": "已为您登记，请耐心等待"}],
    )
    cid = tmp_db.add_hard_case(
        "我的退款怎么还没到", reason="escalated", ticket_id="T-CTX",
        decision_id=did, human_reply="", ai_draft="旧草稿",
    )

    captured = {}

    def fake_run_ticket(**kwargs):
        captured.update(kwargs)

        class _Out:
            draft_reply = "退款 1-3 个工作日到账"
            need_human = False
            confidence = 0.9
            handoff = None
            review_history = [{"passed": True}]

        return _Out()

    orig = hcl.run_ticket
    hcl.run_ticket = fake_run_ticket
    try:
        hcl.recheck_case(cid, force=True)
    finally:
        hcl.run_ticket = orig
    assert captured["customer_id"] == "C002"
    assert captured["order_id"] == "A1002"
    assert captured["content"] == "我的退款怎么还没到"
    assert len(captured["history"]) == 2, "应带回当时保存的多轮历史"
    assert json.loads(json.dumps(captured["history"]))[0]["role"] == "user"
    assert captured["persist"] is False and captured["auto_enqueue"] is False
    assert captured["thread_id"] == f"__recheck__{cid}"


def test_manual_reopen_after_auto_resolve(tmp_db):
    """自动验证通过后若线上又复发，可人工重新打开继续跟踪。"""
    cid = _make_open_case(tmp_db, "退款多久到账")
    hcl.recheck_case(cid, force=True)
    assert hcl.manual_resolve(cid, False) is True
    case = [c for c in tmp_db.list_hard_cases(include_resolved=True) if c["id"] == cid][0]
    assert case["resolved"] == 0 and case["resolved_by"] is None
