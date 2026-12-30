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
        "ok": True, "thread_id": "T-1", "msg_key": "T-1:3", "vote": "up",
        "decision_id": 0, "hard_case_id": 0}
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


def test_downvote_and_low_satisfaction_link_to_hard_cases_and_decision(tmp_db):
    """用户反馈必须联通到难例池、人工事件与决策详情，而不是孤立页面状态。"""
    from fastapi.testclient import TestClient
    from src import db as dbmod, human_loop as hl
    from src.api import app
    from src.chat_feedback import chat_feedback_stats

    did = dbmod.save_decision("U-FEEDBACK-1", "我的快递一直没到", "物流异常",
                              0.72, "logistics", ["物流规范"], "您好，已收到。")
    qid = hl.enqueue(did, "U-FEEDBACK-1", "我的快递一直没到",
                     reason_code="POLICY_RISK", ai_draft="您好，已收到。")
    hl.claim(qid, "agent-01")
    hl.resolve(qid, "已为您核实物流并催促。", actor="agent-01")

    with TestClient(app) as client:
        v = client.post("/chat/messages/vote", json={
            "thread_id": "U-FEEDBACK-1", "msg_key": "U-FEEDBACK-1:1",
            "vote": "down", "speaker": "ai", "reply_text": "您好，已收到。"})
        assert v.status_code == 200
        vote_hc = v.json()["hard_case_id"]
        assert vote_hc > 0 and v.json()["decision_id"] == did

        s = client.post("/chat/satisfaction", json={
            "thread_id": "U-FEEDBACK-1", "queue_id": qid, "rating": 2,
            "comment": "等太久了"})
        assert s.status_code == 200
        sat_hc = s.json()["hard_case_id"]
        assert sat_hc > 0 and sat_hc != vote_hc

        detail = client.get(f"/decisions/{did}").json()
        assert len(detail["chat_feedback"]) == 2
        assert any(c["id"] == vote_hc for c in detail["hard_cases"])
        assert any(c["id"] == sat_hc for c in detail["hard_cases"])

        q = client.get(f"/human/queue/{qid}").json()
        assert q["satisfaction"]["rating"] == 2
        assert any(e["action"] == "satisfaction" for e in q["events"])

        stats = client.get("/feedback/stats").json()
        assert stats["chat_feedback"]["votes_down"] == 1
        assert stats["chat_feedback"]["satisfaction_avg"] == 2.0
        assert stats["chat_feedback"]["vote_linked_hard_cases"] == 1
        assert chat_feedback_stats()["satisfaction_low"] == 1

        # 改评「有帮助」与高分会关闭对应难例，避免误报长期挂在未解决池
        client.post("/chat/messages/vote", json={
            "thread_id": "U-FEEDBACK-1", "msg_key": "U-FEEDBACK-1:1", "vote": "up"})
        client.post("/chat/satisfaction", json={
            "thread_id": "U-FEEDBACK-1", "queue_id": qid, "rating": 5})
        cases = dbmod.list_hard_cases()
        assert not any("用户点踩" in c["reason"] or "满意度低分" in c["reason"]
                       for c in cases), "改评后用户反馈沉淀的难例应自动关闭"


def test_human_intermediate_reply_keeps_takeover_and_ai_silent(tmp_db):
    """坐席中间回复保持接管中，用户继续发言由坐席接住，不再由 AI 抢答/重复转人工。"""
    from fastapi.testclient import TestClient
    from src import human_loop as hl
    from src.api import app

    qid = hl.enqueue(0, "U-REPLY-1", "我要投诉，快点赔我500块",
                     reason_code="POLICY_RISK", ai_draft="已转人工")
    with TestClient(app) as client:
        r1 = client.post(f"/human/queue/{qid}/reply", json={
            "resolution": "您好，我已看到您的诉求，正在核实。", "actor": "agent-01"})
        assert r1.status_code == 200
        it = r1.json()["item"]
        assert it["status"] == "claimed" and it["assignee"] == "agent-01"
        assert len(it["replies"]) == 1 and "正在核实" in it["replies"][0]["content"]
        assert hl.active_by_thread("U-REPLY-1")["id"] == qid

        r2 = client.post(f"/human/queue/{qid}/reply", json={
            "resolution": "我们已联系承运商核查，请稍候。", "actor": "agent-01"})
        assert r2.status_code == 200
        assert len(r2.json()["item"]["replies"]) == 2

        # 接管期用户补充：服务端暂停 AI，不再生成新草稿或重复交接话术
        from src.graph import run_ticket
        out = run_ticket("U-REPLY-1", "不行，我现在就要退款", thread_id="U-REPLY-1",
                         customer_id="C002", order_id="A1002")
        assert out.session_mode == "human_takeover"
        assert out.need_human is True and out.human_queue_id == qid
        assert "30 分钟" not in (out.customer_reply or "")

        # 只有结单才结束接管并回流反馈
        fin = client.post(f"/human/queue/{qid}/resolve", json={
            "resolution": "核查完毕，按规则不能承诺赔付，已为您登记处理。",
            "actor": "agent-01"})
        assert fin.status_code == 200 and fin.json()["item"]["status"] == "resolved"
        assert len(fin.json()["item"]["replies"]) == 3
        assert hl.active_by_thread("U-REPLY-1") is None
