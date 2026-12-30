"""人工闭环测试（第④项）：原因码 / SLA / 队列状态机 / 处置回流 / API 端到端。"""
from __future__ import annotations

import pytest


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    from src import config
    db = tmp_path / "human.db"
    monkeypatch.setattr(config.settings, "sqlite_path", str(db))
    from src import db as dbmod
    dbmod.init_db()
    return dbmod


def _make_decision(db, query="退款多久到账", need_human=True, code="LOW_CONFIDENCE"):
    return db.save_decision(
        ticket_id="T-H1", query=query, category="退款售后", confidence=0.42,
        draft_reply="您好，我将为您登记催件。", need_human=need_human,
        handoff_reason="置信度不足", handoff_reason_code=code,
        git_sha="abc1234",
    )


# ------------------------------------------------------------------ 原因码

def test_classify_handoff_reasons():
    from src.human_loop import classify_handoff

    assert classify_handoff({"missing_info": ["注册手机号后四位（身份核验）"],
                             "kb_hits": [], "confidence": 0.1})["reason_code"] == "IDENTITY_UNVERIFIED"
    assert classify_handoff({"raw_text": "不赔我钱我就投诉曝光", "kb_hits": []})["reason_code"] == "POLICY_RISK"
    assert classify_handoff({"evidence_report": {"passed": False, "unanchored": ["2 小时内答复"]},
                             "kb_hits": [{"source": "x"}], "confidence": 0.9})["reason_code"] == "EVIDENCE_UNANCHORED"
    assert classify_handoff({"review_issues": ["承诺无依据"], "review_round": 2,
                             "kb_hits": [{"source": "x"}], "confidence": 0.9})["reason_code"] == "REVIEW_REJECTED"
    assert classify_handoff({"kb_hits": [], "confidence": 0.9})["reason_code"] == "NO_KB_HIT"
    assert classify_handoff({"kb_hits": [{"source": "x"}], "confidence": 0.3})["reason_code"] == "LOW_CONFIDENCE"
    assert classify_handoff({"kb_hits": [{"source": "x"}], "confidence": 0.9})["reason_code"] == "UNKNOWN"


def test_classify_handoff_evidence_and_sla():
    from src.human_loop import classify_handoff

    info = classify_handoff({"kb_hits": [{"source": "a"}, {"source": "b"}],
                             "confidence": 0.42, "missing_info": ["订单号"]})
    assert "confidence=0.42" in info["evidence"]
    assert "检索命中 2 条" in info["evidence"]
    assert "订单号" in info["evidence"]
    assert info["sla_minutes"] == 120

    risk = classify_handoff({"raw_text": "必须赔我 500 元", "kb_hits": [], "confidence": 0.9})
    assert risk["sla_minutes"] == 30


# ------------------------------------------------------------------ 队列状态机

def test_enqueue_idempotent(tmp_db):
    from src import human_loop as hl

    did = _make_decision(tmp_db)
    q1 = hl.enqueue(did, "T-H1", "退款多久到账", "退款售后", "LOW_CONFIDENCE")
    q2 = hl.enqueue(did, "T-H1", "退款多久到账", "退款售后", "LOW_CONFIDENCE")
    assert q1 == q2
    assert len(hl.list_queue()) == 1
    assert hl.get_queue_item(q1)["reason_code"] == "LOW_CONFIDENCE"
    assert hl.get_queue_item(q1)["events"][0]["action"] == "enqueue"


def test_claim_note_resolve_flow_and_feedback_reflow(tmp_db):
    from src import human_loop as hl

    did = _make_decision(tmp_db)
    qid = hl.enqueue(did, "T-H1", "退款多久到账", "退款售后",
                     "LOW_CONFIDENCE", ai_draft="您好，我将为您登记催件。")

    item = hl.claim(qid, "坐席A")
    assert item["status"] == "claimed" and item["assignee"] == "坐席A"
    assert item["claimed_at"]

    item = hl.add_note(qid, "已联系财务核对", "坐席A")
    assert "已联系财务核对" in item["note"]

    final = "退款通常在 1-3 个工作日原路退回，我已为您加急核实到账进度。"
    item = hl.resolve(qid, final, "坐席A")
    assert item["status"] == "resolved"
    assert item["resolution"] == final
    assert item["feedback_id"] > 0, "结单必须自动写反馈"
    assert item["hard_case_id"] > 0, "大幅改写应自动沉淀难例"
    assert item["handle_minutes"] is not None
    assert [e["action"] for e in item["events"]] == ["enqueue", "claim", "note", "resolve"]

    with tmp_db.get_conn() as conn:
        fb = dict(conn.execute("SELECT * FROM feedback ORDER BY id DESC LIMIT 1").fetchone())
    assert fb["human_reply"] == final
    assert fb["edit_ratio"] > 0.35
    assert fb["decision_id"] == did
    cases = tmp_db.list_hard_cases()
    assert any(c["ticket_id"] == "T-H1" and "escalated" in c["reason"] for c in cases)


def test_resolve_can_skip_hard_case(tmp_db):
    from src import human_loop as hl

    did = _make_decision(tmp_db, query="退款多久到账")
    qid = hl.enqueue(did, "T-H1", "退款多久到账", "退款售后",
                     "LOW_CONFIDENCE", ai_draft="您好，我将为您登记催件。")
    item = hl.resolve(qid, "完全不同的一句人工答复，用于触发改写规则", "坐席B",
                      to_hard_case=False)
    assert item["feedback_id"] > 0
    assert item["hard_case_id"] == 0


def test_return_reruns_ai_and_closes_when_solved(tmp_db):
    """退回重跑要真的重跑：AI 能解决时状态变 rerun_resolved 并回填新回复。"""
    from src import human_loop as hl

    qid = hl.enqueue(0, "T-H2", "退款多久到账", "退款售后", "LOW_CONFIDENCE")
    assert hl.claim(qid, "坐席A")["status"] == "claimed"
    item = hl.return_to_ai(qid, "坐席A", "按知识库口径直接回答即可")
    assert item["status"] == "rerun_resolved"
    assert item["resolution"], "AI 重跑解决后应回填新回复供对话面板推送"
    actions = [e["action"] for e in item["events"]]
    assert "return" in actions and "rerun_solved" in actions
    assert hl.queue_stats()["by_status"]["rerun_resolved"] == 1
    # 已由智能客服解决，不属于人工待办，也不再允许人工结单
    assert hl.queue_stats()["open"] == 0
    with pytest.raises(ValueError):
        hl.resolve(qid, "人工再结一次", "坐席A")


def test_return_goes_back_to_pending_when_ai_still_needs_human(tmp_db):
    """重跑后 AI 仍解决不了：工单清空坐席、回到待接单，不新建重复工单。"""
    from src import human_loop as hl

    qid = hl.enqueue(0, "T-H2B", "我要投诉，必须赔我 500 元", "其他", "POLICY_RISK")
    assert hl.claim(qid, "坐席A")["status"] == "claimed"
    before = hl.queue_stats()["total"]
    item = hl.return_to_ai(qid, "坐席A", "先按赔付规则说明，不要直接承诺")
    assert item["status"] == "pending"
    assert item["assignee"] in (None, "")
    assert hl.queue_stats()["total"] == before, "重跑不得生成重复工单"
    actions = [e["action"] for e in item["events"]]
    assert "return" in actions and "rerun_still_human" in actions
    # 回到待接单后可以被下一位坐席接起
    assert hl.claim(qid, "坐席B")["assignee"] == "坐席B"


def test_return_without_original_query_falls_back_to_returned(tmp_db):
    """缺少原始问题无法重跑时退回旧语义 returned，工单不卡死。"""
    from src import human_loop as hl

    qid = hl.enqueue(0, "T-H2C", "", "", "UNKNOWN")
    assert hl.return_to_ai(qid, "坐席A", "信息不足")["status"] == "returned"
    assert hl.claim(qid, "坐席B")["assignee"] == "坐席B"


def test_invalid_state_transitions(tmp_db):
    from src import human_loop as hl

    qid = hl.enqueue(0, "T-H3", "测试", "", "UNKNOWN")
    with pytest.raises(ValueError):
        hl.claim(qid, "")
    with pytest.raises(ValueError):
        hl.add_note(qid, "  ")
    with pytest.raises(ValueError):
        hl.resolve(qid, "  ")
    with pytest.raises(KeyError):
        hl.claim(99999, "坐席A")
    with pytest.raises(ValueError):
        hl.list_queue(status="bogus")


def test_sla_overdue_detection(tmp_db):
    from src import human_loop as hl

    qid = hl.enqueue(0, "T-H4", "投诉", "", "POLICY_RISK", sla_minutes=30)
    with tmp_db.get_conn() as conn:
        conn.execute("UPDATE human_queue SET created_at=datetime('now','-60 minutes') WHERE id=?",
                     (qid,))
    item = hl.get_queue_item(qid)
    assert item["overdue"] is True
    assert item["wait_minutes"] >= 59
    assert hl.queue_stats()["overdue"] == 1
    assert hl.list_queue(overdue=True)[0]["id"] == qid
    assert hl.list_queue(overdue=False) == []
    # 结单后不再算超时
    hl.resolve(qid, "已人工致电客户并登记赔付流程", "坐席C")
    assert hl.get_queue_item(qid)["overdue"] is False
    assert hl.queue_stats()["overdue"] == 0


def test_stats_by_reason(tmp_db):
    from src import human_loop as hl

    q1 = hl.enqueue(0, "T-1", "a", "", "POLICY_RISK")
    hl.enqueue(0, "T-2", "b", "", "LOW_CONFIDENCE")
    hl.resolve(q1, "人工处理结果", "坐席A", to_hard_case=False)
    st = hl.queue_stats()
    assert st["total"] == 2
    assert st["by_status"]["resolved"] == 1
    assert st["by_status"]["pending"] == 1
    assert st["open"] == 1
    assert st["by_reason"]["POLICY_RISK"] == 1
    assert st["avg_handle_minutes"] >= 0
    assert st["feedback_linked"] == 0  # 无 decision_id 不回流，防止脏反馈


# ------------------------------------------------------------------ API 端到端

def test_human_api_end_to_end(tmp_db):
    from fastapi.testclient import TestClient
    from src.api import app

    did = _make_decision(tmp_db)
    with TestClient(app) as client:
        codes = client.get("/human/reason-codes").json()["codes"]
        assert codes["POLICY_RISK"]["sla_minutes"] == 30

        # 队列由转人工自动入队；这里直接构造一条关联决策快照的队项
        from src.human_loop import enqueue
        qid = enqueue(did, "T-H1", "退款多久到账", "退款售后",
                      "LOW_CONFIDENCE", ai_draft="您好，我将为您登记催件。")

        r = client.get("/human/queue", params={"status": "pending"})
        assert r.status_code == 200
        assert any(i["id"] == qid for i in r.json()["items"])

        assert client.post(f"/human/queue/{qid}/claim",
                           params={"assignee": "坐席小李"}).status_code == 200
        assert client.post(f"/human/queue/{qid}/note",
                           params={"note": "已查订单", "actor": "坐席小李"}).status_code == 200
        r = client.post(f"/human/queue/{qid}/resolve",
                        params={"resolution": "已为您核实，退款 1-3 个工作日到账，无需重复申请。",
                                "actor": "坐席小李"})
        assert r.status_code == 200
        assert r.json()["item"]["feedback_id"] > 0

        detail = client.get(f"/human/queue/{qid}").json()
        assert detail["status"] == "resolved"
        assert len(detail["events"]) == 4
        assert client.get("/human/stats").json()["by_status"]["resolved"] == 1

        # 非法状态返回 400、不存在返回 404
        assert client.post(f"/human/queue/{qid}/claim",
                           params={"assignee": "谁"}).status_code == 400
        assert client.post("/human/queue/99999/claim",
                           params={"assignee": "谁"}).status_code == 404
        assert client.get("/human/queue", params={"status": "bad"}).status_code == 400


def test_human_api_accepts_json_body(tmp_db):
    """前端以 JSON 请求体调用处置动作，必须与 query 参数同样可用（不能 422）。"""
    from fastapi.testclient import TestClient
    from src.api import app
    from src.human_loop import enqueue

    qid = enqueue(0, "T-JSON-1", "退款多久到账", "退款售后", "LOW_CONFIDENCE")
    qid2 = enqueue(0, "T-JSON-2", "我要投诉，必须赔我 500 元", "其他", "POLICY_RISK")

    with TestClient(app) as client:
        r = client.post(f"/human/queue/{qid}/claim", json={"assignee": "agent-01"})
        assert r.status_code == 200, r.text
        assert r.json()["item"]["status"] == "claimed"

        r = client.post(f"/human/queue/{qid}/resolve",
                        json={"resolution": "已核实，1-3 个工作日到账。", "actor": "agent-01"})
        assert r.status_code == 200, r.text
        assert r.json()["item"]["status"] == "resolved"

        # 退回重跑：风险承诺类问题 AI 重跑后仍要人工，状态回到待接单
        r = client.post(f"/human/queue/{qid2}/return",
                        json={"actor": "agent-01", "reason": "需重新检索"})
        assert r.status_code == 200, r.text
        assert r.json()["item"]["status"] == "pending"
        assert r.json()["item"]["assignee"] in (None, "")

        # 回到待接单后可再次被下一位坐席接起
        r = client.post(f"/human/queue/{qid2}/claim", json={"assignee": "agent-02"})
        assert r.status_code == 200 and r.json()["item"]["assignee"] == "agent-02"

        # 参数为空是业务 400，不是协议 422
        r = client.post(f"/human/queue/{qid2}/claim", json={"assignee": " "})
        assert r.status_code == 400


def test_escalate_node_produces_structured_handoff():
    from src.nodes import escalate_node

    out = escalate_node({
        "ticket_id": "T-9", "raw_text": "你们必须赔我钱不然投诉",
        "confidence": 0.95, "kb_hits": [{"source": "x"}],
        "missing_info": [], "review_issues": [], "review_round": 0,
        "trace": [],
    })
    h = out["handoff"]
    assert h["reason_code"] == "POLICY_RISK"
    assert h["sla_minutes"] == 30
    assert "赔付" in h["evidence"] or "投诉" in h["evidence"]
    assert "风险承诺需人工" in out["trace"][-1]


def test_run_ticket_escalation_auto_enqueues(tmp_db):
    from src.graph import run_ticket
    from src.human_loop import list_queue

    out = run_ticket("T-AUTO", "有个问题")
    assert out.need_human is True
    assert out.handoff is not None
    assert out.handoff.reason_code
    items = list_queue()
    assert any(i["ticket_id"] == "T-AUTO" and i["decision_id"] == out.decision_id
               for i in items)


def test_enqueue_reuses_active_ticket_and_updates_query(tmp_db):
    """同一会话多次转人工复用未结工单并刷新描述，不重复堆积待办。"""
    from src import human_loop as hl

    d1 = _make_decision(tmp_db, query="我的快递丢了")
    d2 = tmp_db.save_decision(
        ticket_id="T-H1", query="补充：订单 A1002 显示派送失败", category="物流异常",
        confidence=0.3, draft_reply="请提供订单号", need_human=True,
        handoff_reason="置信度不足", handoff_reason_code="LOW_CONFIDENCE", git_sha="abc1234",
    )
    q1 = hl.enqueue(d1, "T-H1", "我的快递丢了", "物流异常", "LOW_CONFIDENCE")
    q2 = hl.enqueue(d2, "T-H1", "补充：订单 A1002 显示派送失败", "物流异常", "LOW_CONFIDENCE")
    assert q1 == q2
    assert hl.queue_stats()["total"] == 1
    item = hl.get_queue_item(q1)
    assert item["query"] == "我的快递丢了"
    assert [s["content"] for s in item["supplements"]] == ["补充：订单 A1002 显示派送失败"]
    assert [e["action"] for e in item["events"]] == ["enqueue", "note", "customer_supplement"]

    # 结单后再转人工属于新问题，允许新建工单
    hl.resolve(q1, "已协助登记补发", "坐席A", to_hard_case=False)
    d3 = tmp_db.save_decision(
        ticket_id="T-H1", query="新问题：申请退款", category="退款售后",
        confidence=0.3, draft_reply="请提供订单号", need_human=True,
        handoff_reason="置信度不足", handoff_reason_code="LOW_CONFIDENCE", git_sha="abc1234",
    )
    q3 = hl.enqueue(d3, "T-H1", "新问题：申请退款", "退款售后", "LOW_CONFIDENCE")
    assert q3 != q1
    assert hl.queue_stats()["total"] == 2


def test_ticket_process_links_human_queue_and_reply(tmp_db):
    """用户对话转人工后，按会话号能查到工单与结单回复，且不重复建单。"""
    from fastapi.testclient import TestClient
    from src.api import app

    thread = "U-C002-BRIDGE"
    with TestClient(app) as client:
        r = client.post("/tickets/process", json={
            "ticket_id": thread, "thread_id": thread,
            "content": "有个问题", "customer_id": "C002", "order_id": "A1002",
        })
        assert r.status_code == 200, r.text
        out = r.json()
        assert out["need_human"] is True
        qid = out["human_queue_id"]
        assert qid > 0, "转人工响应必须带人工队列工单号"

        item = client.get(f"/human/queue/ticket/{thread}").json()["item"]
        assert item and item["id"] == qid and item["status"] == "pending"
        # 单条详情路由不受影响
        assert client.get(f"/human/queue/{qid}").status_code == 200

        # 同会话再次触发转人工：复用同一张工单，不堆出新待办
        r2 = client.post("/tickets/process", json={
            "ticket_id": thread, "thread_id": thread,
            "content": "还是有个问题，麻烦人工看看", "customer_id": "C002", "order_id": "A1002",
        })
        assert r2.status_code == 200
        out2 = r2.json()
        assert out2["need_human"] is True and out2["human_queue_id"] == qid

        assert client.post(f"/human/queue/{qid}/claim",
                           json={"assignee": "agent-01"}).status_code == 200
        final = "您好，已核实订单 A1002 派送异常，已为您登记优先派送。"
        r = client.post(f"/human/queue/{qid}/resolve",
                        json={"resolution": final, "actor": "agent-01"})
        assert r.status_code == 200, r.text
        assert r.json()["item"]["status"] == "resolved"

        # 对话面板轮询到的就是人工结单回复
        item = client.get(f"/human/queue/ticket/{thread}").json()["item"]
        assert item["status"] == "resolved"
        assert item["resolution"] == final

        # 未知会话返回空，不报 404
        assert client.get("/human/queue/ticket/not-exist").json()["item"] is None


def test_queue_position_reflects_live_pending_order(tmp_db):
    """接管态排队位置必须随真实待接单队列变化，不是写死的假数字。"""
    from src import human_loop as hl

    q1 = hl.enqueue(0, "T-Q1", "问题1", reason_code="LOW_CONFIDENCE")
    q2 = hl.enqueue(0, "T-Q2", "问题2", reason_code="LOW_CONFIDENCE")
    q3 = hl.enqueue(0, "T-Q3", "问题3", reason_code="LOW_CONFIDENCE")
    i2 = hl.get_queue_item(q2)
    assert (i2["queue_position"], i2["pending_total"]) == (2, 3)
    assert hl.get_queue_item(q1)["queue_position"] == 1
    assert hl.get_queue_item(q3)["queue_position"] == 3

    hl.claim(q1, "agent-01")
    i2 = hl.get_queue_item(q2)
    assert (i2["queue_position"], i2["pending_total"]) == (1, 2)
    hl.claim(q2, "agent-01")
    assert hl.get_queue_item(q2)["queue_position"] == 0
    hl.resolve(q2, "已处理", actor="agent-01")
    assert hl.get_queue_item(q2)["pending_total"] == 1


def test_decision_detail_shows_human_closure_and_masks_pii(tmp_db):
    """/decisions/{id} 必须串起 AI 草稿 → 人工终稿 → 反馈/难例池，且终稿脱敏。"""
    from fastapi.testclient import TestClient
    from src.api import app
    from src import human_loop as hl

    did = _make_decision(tmp_db, need_human=True)
    qid = hl.enqueue(did, "T-H1", "退款多久到账", reason_code="LOW_CONFIDENCE",
                     ai_draft="您好，请补充订单号。")
    hl.claim(qid, "agent-01")
    hl.resolve(qid, "已为您核实退款，联系手机 13812345678。", actor="agent-01")
    with TestClient(app) as client:
        r = client.get(f"/decisions/{did}")
        assert r.status_code == 200
        d = r.json()
        hq = d["human_queue"][0]
        assert hq["status"] == "resolved" and "13812345678" not in hq["resolution"]
        assert d["feedback"][0]["human_reply"] == hq["resolution"]
        assert any(c["decision_id"] == did for c in d["hard_cases"])
        assert client.get("/decisions/999999").status_code == 404
