"""评测闭环测试：决策快照 / 难例沉淀 / 按版本归因。

全部用临时库，不碰真实 data/ticket.db，离线可跑（不调模型）。
"""
import pytest


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    from src import config
    db = tmp_path / "t.db"
    monkeypatch.setattr(config.settings, "sqlite_path", str(db))
    from src import db as dbmod
    dbmod.init_db()
    return dbmod


def test_decision_snapshot_roundtrip(tmp_db):
    did = tmp_db.save_decision(
        "T-1", "我的快递三天没动了", category="物流异常", confidence=0.9,
        assigned_expert="logistics", kb_sources=["物流异常处理.md#快递停滞超过 48 小时"],
        draft_reply="已登记催件", need_human=False, model="deepseek-chat", git_sha="abc1234",
    )
    assert did > 0
    d = tmp_db.get_decision(did)
    assert d["query"] == "我的快递三天没动了"
    assert d["git_sha"] == "abc1234"
    assert d["kb_sources"] == ["物流异常处理.md#快递停滞超过 48 小时"]


def test_edit_ratio(tmp_db):
    # 原样采纳 = 0；完全不同于 = 高
    assert tmp_db._edit_ratio("您好请稍等", "您好请稍等") == 0.0
    assert tmp_db._edit_ratio("", "全新回复") == 1.0
    assert tmp_db._edit_ratio("您好请稍等", "您好，已经帮您登记催件并优先跟进") > 0.3


def test_heavy_rewrite_creates_hard_case(tmp_db):
    did = tmp_db.save_decision("T-2", "退款多久到账", category="退款售后",
                               confidence=0.8, kb_sources=["退款与售后.md#退款到账时间"])
    r = tmp_db.save_feedback_with_context(
        "T-2", "稍等", "您好，退款将在1-3个工作日原路退回，请留意账户通知。",
        category="退款售后", adopted=True, decision_id=did, query="退款多久到账",
    )
    assert r["edit_ratio"] >= 0.35
    assert "rewritten" in r["hard_case_reasons"]
    assert r["hard_case_id"] > 0
    cases = tmp_db.list_hard_cases()
    assert any(c["query"] == "退款多久到账" for c in cases)


def test_discarded_and_escalated_create_hard_case(tmp_db):
    did = tmp_db.save_decision("T-3", "我要赔500", need_human=True, confidence=0.4)
    r = tmp_db.save_feedback_with_context(
        "T-3", "稍等", "稍等", adopted=False, decision_id=did, query="我要赔500",
    )
    assert "discarded" in r["hard_case_reasons"]
    assert "escalated" in r["hard_case_reasons"]
    assert "low_confidence" in r["hard_case_reasons"]


def test_hard_case_dedup(tmp_db):
    c1 = tmp_db.add_hard_case("测试去重", source="X", reason="manual")
    c2 = tmp_db.add_hard_case("测试去重", source="X", reason="manual")
    assert c1 > 0 and c1 == c2  # 同 query+reason 不重复


def test_resolve_hard_case(tmp_db):
    cid = tmp_db.add_hard_case("测试修复", reason="manual")
    assert tmp_db.hard_case_stats()["open"] == 1
    tmp_db.resolve_hard_case(cid, True)
    assert tmp_db.hard_case_stats()["open"] == 0
    assert tmp_db.hard_case_stats()["resolved"] == 1


def test_feedback_stats_by_version(tmp_db):
    did = tmp_db.save_decision("T-4", "怎么退款", git_sha="v1", need_human=False)
    tmp_db.save_feedback_with_context("T-4", "a", "a", adopted=True, decision_id=did)
    by = tmp_db.feedback_stats_by_version()
    assert "v1" in by
    assert by["v1"]["adopt_rate"] == 1.0
    assert "escalate_rate" in by["v1"]


def test_backward_compatible_save_feedback(tmp_db):
    # 旧调用签名不变，行为不变（不传 decision_id 走兼容路径）
    fid = tmp_db.save_feedback("T-5", "原", "改", "退款售后")
    assert fid > 0
    assert tmp_db.feedback_stats()["total"] == 1
    assert len(tmp_db.recent_feedback()) == 1


def test_run_ticket_emits_decision(tmp_db, monkeypatch):
    # run_ticket 在关闭 USE_LLM 下跑通，并落一条决策快照
    from src import config
    monkeypatch.setattr(config.settings, "use_llm", False)
    from src.graph import run_ticket
    out = run_ticket("T-6", "我的快递三天没动了", customer_id="C002", order_id="A1002")
    assert out.decision_id > 0
    d = tmp_db.get_decision(out.decision_id)
    assert d["query"] == "我的快递三天没动了"
    assert d["model"] == "offline"
