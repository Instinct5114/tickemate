"""用户对话反馈回归：消息赞踩、满意度评价、双后端 schema 与接口端到端。"""
from __future__ import annotations

import pytest


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    from src import config
    monkeypatch.setattr(config.settings, "sqlite_path", str(tmp_path / "chat_fb.db"))
    from src import db as dbmod
    dbmod.init_db()
    return dbmod


def _make_resolved_queue(dbmod):
    from src import human_loop as hl
    qid = hl.enqueue(0, "T-CHATFB", "包裹丢了", reason_code="LOW_CONFIDENCE",
                     reason="置信度不足", ai_draft="正在核实")
    hl.claim(qid, "agent-01")
    hl.resolve(qid, "已为您登记补发，请注意查收。", actor="agent-01")
    return qid


def test_message_vote_upsert_switch_cancel_and_readback(tmp_db):
    from src.chat_feedback import get_thread_feedback, vote_message

    assert vote_message("T-1", "T-1:3", "up") == {
        "ok": True, "thread_id": "T-1", "msg_key": "T-1:3", "vote": "up"}
    assert vote_message("T-1", "T-1:3", "down")["vote"] == "down"
    assert get_thread_feedback("T-1")["votes"] == {"T-1:3": "down"}
    assert vote_message("T-1", "T-1:3", "")["vote"] == ""
    assert get_thread_feedback("T-1")["votes"] == {}

    with pytest.raises(ValueError):
        vote_message("T-1", "T-1:3", "maybe")
    with pytest.raises(ValueError):
        vote_message("", "T-1:3", "up")
    with pytest.raises(ValueError):
        vote_message("T-1", "", "up")


def test_satisfaction_requires_resolved_queue_and_masks_pii(tmp_db):
    from src import human_loop as hl
    from src.chat_feedback import get_thread_feedback, set_satisfaction

    pending = hl.enqueue(0, "T-CHATFB-P", "还没处理",
                         reason_code="LOW_CONFIDENCE")
    with pytest.raises(ValueError, match="结单后"):
        set_satisfaction("T-P", pending, 5)
    with pytest.raises(ValueError, match="不存在"):
        set_satisfaction("T-P", 99999, 5)
    for bad in (0, 6, -1):
        with pytest.raises(ValueError, match="评分"):
            set_satisfaction("T-P", pending, bad)

    qid = _make_resolved_queue(tmp_db)
    assert set_satisfaction("T-1", qid, 4, "回复清楚，联系手机 13812345678")["rating"] == 4
    assert set_satisfaction("T-1", qid, 5)["rating"] == 5  # 幂等覆盖，不新增行
    out = get_thread_feedback("T-1")
    assert len(out["satisfactions"]) == 1
    assert out["satisfactions"][0]["rating"] == 5
    assert "13812345678" not in out["satisfactions"][0]["comment"]
    assert get_thread_feedback("T-OTHER")["satisfactions"] == []


def test_chat_feedback_api_end_to_end(tmp_db):
    from fastapi.testclient import TestClient
    from src.api import app

    qid = _make_resolved_queue(tmp_db)
    with TestClient(app) as client:
        r = client.post("/chat/messages/vote", json={
            "thread_id": "U-C002-1", "msg_key": "U-C002-1:2", "vote": "up"})
        assert r.status_code == 200 and r.json()["vote"] == "up"
        assert client.post("/chat/messages/vote", json={
            "thread_id": "U-C002-1", "msg_key": "U-C002-1:2", "vote": "bad"}).status_code == 400

        r = client.post("/chat/satisfaction", json={
            "thread_id": "U-C002-1", "queue_id": qid, "rating": 5, "comment": "处理及时"})
        assert r.status_code == 200 and r.json()["rating"] == 5
        assert client.post("/chat/satisfaction", json={
            "thread_id": "U-C002-1", "queue_id": qid, "rating": 9}).status_code == 422

        r = client.get("/chat/feedback", params={"thread_id": "U-C002-1"})
        assert r.status_code == 200
        body = r.json()
        assert body["votes"] == {"U-C002-1:2": "up"}
        assert body["satisfactions"][0]["queue_id"] == qid


def test_chat_feedback_registered_in_both_backends_and_compliance():
    from src import compliance, storage
    from src.chat_feedback import SQLITE_SCHEMA

    assert "chat_feedback" in storage.POSTGRES_SCHEMA
    assert "chat_feedback" in storage._ID_TABLES
    assert "idx_cf_message" in SQLITE_SCHEMA and "idx_cf_sat" in SQLITE_SCHEMA
    assert "chat_feedback" in compliance.BUSINESS_TABLES
    assert "chat_feedback" in compliance.SUBJECT_TABLES
    assert ("chat_feedback", "comment") in compliance.PII_COLUMNS
