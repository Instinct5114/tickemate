"""智能客服主链路 P0 回归：AI 回复、转人工判定、人机切换、门户、跨页面关联。"""
import uuid

from fastapi.testclient import TestClient

from src.api import app
from src.graph import get_graph, run_ticket
from src.human_loop import enqueue, get_queue_item, list_queue
from src.nodes import _kb_fingerprint
from src.textfmt import reply_similarity

client = TestClient(app)


def _tid(prefix="T-HO"):
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _queue_of(tid):
    return [i for i in list_queue(limit=500) if i["ticket_id"] == tid]


def test_order_owner_check_and_backend_orders():
    """越权订单必须被拒，下拉框订单由后端下发而非前端硬编码副本。"""
    r = client.post("/tickets/process", json={
        "ticket_id": _tid(), "content": "我的订单 A1031 到哪了",
        "customer_id": "C001", "order_id": "A1031",
    })
    assert r.status_code == 400
    assert "不匹配" in r.json()["detail"]
    orders = client.get("/customers/C002/orders").json()["orders"]
    assert "A1031" in {o["order_id"] for o in orders}
    assert all(o["customer_id"] == "C002" for o in orders)


def test_run_ticket_drops_unowned_order_directly():
    """绕过 API 直接调 run_ticket 也不能读到他人订单详情。"""
    out = run_ticket(_tid(), "我的订单 A1031 到哪了",
                     customer_id="C001", order_id="A1031")
    assert out.identity_verified is False
    assert out.order_info is None
    assert out.handoff is not None and out.handoff.reason_code == "IDENTITY_UNVERIFIED"


def test_human_takeover_and_resume_after_resolve():
    """人工接管中 AI 不插话、补充同步坐席；结单后解除接管，确认不误转人工。"""
    tid = _tid("U-HO")
    conv = []

    def ask(msg):
        r = client.post("/tickets/process", json={
            "ticket_id": tid, "thread_id": tid, "content": msg,
            "customer_id": "C001", "order_id": "A1023", "history": conv,
        })
        assert r.status_code == 200
        d = r.json()
        conv[:] = [{"role": x["role"], "content": x["content"],
                    "speaker": x.get("speaker", "ai")} for x in d["conversation"]]
        return d

    first = ask("我要投诉，订单 A1023 必须赔我 500 元")
    assert first["need_human"] is True
    assert first["session_mode"] == "ai"
    qid = first["human_queue_id"]
    assert qid > 0
    # 对客话术统一、带真实 SLA，不含内部诊断字段
    assert first["customer_reply"] == first["handoff"]["customer_message"]
    assert "30 分钟" in first["customer_reply"]
    assert "confidence=" not in first["customer_reply"]
    assert "问题类型的具体描述" not in first["customer_reply"]
    # 投诉/赔付已明确诉求，坐席按 SLA 主动联系核实，不再机械追问原因与订单号
    assert "请先补充" not in first["customer_reply"]
    assert "订单号" not in first["customer_reply"]
    assert first["draft_reply"] != first["customer_reply"]

    # 接管期间补充：不跑 AI、不新建工单、同步给坐席
    supp = ask("补充一下，我是本人签收但没有收到件")
    assert supp["session_mode"] == "human_takeover"
    assert supp["draft_reply"] == ""
    assert supp["human_queue_id"] == qid
    assert len(_queue_of(tid)) == 1
    item = get_queue_item(qid)
    assert "客户补充：补充一下" in (item["note"] or "")
    assert any(e["action"] == "customer_supplement" for e in item["events"])

    resolution = "您好，我们已核实签收记录，正在联系网点核查，30 分钟内给您明确答复。"
    r = client.post(f"/human/queue/{qid}/resolve", json={"resolution": resolution})
    assert r.status_code == 200
    assert r.json()["item"]["status"] == "resolved"

    # 人工回复进入服务端记忆，标记为 human，供下一轮 AI 接续
    snap = get_graph().get_state({"configurable": {"thread_id": tid}})
    convo = (snap.values or {}).get("conversation") or []
    assert any(x.get("speaker") == "human" and resolution in x["content"] for x in convo)

    # 结单后确认/致谢：不误判成新咨询转人工，不新建工单
    ack = ask("好的麻烦了")
    assert ack["session_mode"] == "ai"
    assert ack["need_human"] is False
    assert ack["human_queue_id"] == 0
    assert "已收到您的回复" in ack["customer_reply"]
    assert len(_queue_of(tid)) == 1


def test_enqueue_reuse_updates_decision_id():
    """同会话复用未结工单时必须刷新 decision_id，否则反馈/难例归因错配。"""
    tid = _tid("Q")
    d1 = run_ticket(tid, "我要投诉，必须赔我 500 元", customer_id="C001",
                    order_id="A1023", auto_enqueue=False)
    d2 = run_ticket(tid, "我要投诉，必须赔我 500 元而且我要曝光",
                    customer_id="C001", order_id="A1023", auto_enqueue=False)
    assert d1.decision_id > 0 and d2.decision_id > d1.decision_id
    q1 = enqueue(decision_id=d1.decision_id, ticket_id=tid, query="第一次", ai_draft="草稿1")
    q2 = enqueue(decision_id=d2.decision_id, ticket_id=tid, query="第二次", ai_draft="草稿2")
    assert q1 == q2
    item = get_queue_item(q2)
    assert item["decision_id"] == d2.decision_id
    # 首次诉求保留，后续内容进入 supplements 时间线，坐席能看到全部消息
    assert item["query"] == "第一次"
    assert [s["content"] for s in item["supplements"]] == ["第二次"]


def test_kb_fingerprint_tracks_body_hash():
    """改了知识库正文但检索分不变时，缓存指纹必须变化。"""
    hit = {"source": "物流异常.md#签收", "score": 0.8, "text": "签收后 48 小时内可申请核查"}
    fp1 = _kb_fingerprint({"kb_hits": [hit]})
    fp2 = _kb_fingerprint({"kb_hits": [{**hit, "text": "签收后 72 小时内可申请核查"}]})
    assert fp1 != fp2
    assert reply_similarity("您好，关于退款我们已收到", "您好，关于退款我们已收到") == 1.0


def test_policy_risk_complaint_always_escalates_with_unified_reply():
    """「我要投诉你们」即使知识库有命中也必须转人工，且对客只发统一交接话术。"""
    from src.nodes import POLICY_RISK_ISSUE, _rule_selfcheck, is_policy_risk

    assert is_policy_risk({"raw_text": "我要投诉你们"})
    need, issues = _rule_selfcheck({"raw_text": "我要投诉你们",
                                    "draft_reply": "抱歉让您闹心",
                                    "kb_hits": [{"source": "a", "score": 0.9}],
                                    "confidence": 0.95})
    assert need and POLICY_RISK_ISSUE in issues

    tid = _tid("RISK")
    out = run_ticket(tid, "我要投诉你们", customer_id="C002", order_id="A1002")
    assert out.need_human is True
    assert out.handoff is not None and out.handoff.reason_code == "POLICY_RISK"
    assert "已转交人工客服" in out.customer_reply
    assert "30 分钟内主动联系您处理" in out.customer_reply
    assert "confidence=" not in out.customer_reply
    assert "方便说下" not in out.customer_reply


def test_takeover_all_customer_supplements_visible_in_order():
    """人工接管期间连发多条，坐席处置面板应拿到首条诉求 + 全部补充，顺序不乱。"""
    tid = _tid("SUP")
    run_ticket(tid, "我要投诉，必须赔我 500 元", customer_id="C002", order_id="A1002")
    for msg in ("补充一：我是本人签收", "补充二：快递员放驿站了", "补充三：请尽快核查"):
        d = run_ticket(tid, msg, customer_id="C002", order_id="A1002")
        assert d.session_mode == "human_takeover"
    q = client.get("/human/queue?limit=500").json()["items"]
    mine = [i for i in q if i["ticket_id"] == tid]
    assert len(mine) == 1
    item = get_queue_item(mine[0]["id"])
    assert item["query"] == "我要投诉，必须赔我 500 元"
    assert [s["content"] for s in item["supplements"]] == [
        "补充一：我是本人签收", "补充二：快递员放驿站了", "补充三：请尽快核查",
    ]
    assert mine[0]["supplement_count"] == 3


def test_build_header_is_ascii_and_public_endpoint():
    """构建标识作为 HTTP 头须为 ASCII，并可通过 /build 核对版本。"""
    r = client.get("/")
    assert r.status_code == 200
    assert "Cache-Control" in r.headers and "no-store" in r.headers["Cache-Control"]
    assert r.headers["X-Tickemate-Build"].isascii()
    b = client.get("/build")
    assert b.status_code == 200
    assert b.json()["build"] == r.headers["X-Tickemate-Build"]


def test_concurrent_takeover_supplements_all_persisted():
    """人工接管期间并发连发多条，全部补充按序落库，不丢消息、不产生 500。"""
    from concurrent.futures import ThreadPoolExecutor

    tid = _tid("PAR")
    run_ticket(tid, "我要投诉，必须赔我 500 元", customer_id="C002", order_id="A1002")
    msgs = [f"补充 {i}：请尽快核实" for i in range(1, 9)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(
            lambda m: run_ticket(tid, m, customer_id="C002", order_id="A1002"), msgs
        ))
    assert all(r.session_mode == "human_takeover" for r in results)
    from src.human_loop import active_by_thread
    item = active_by_thread(tid)
    assert item is not None
    got = [s["content"] for s in item["supplements"]]
    assert len(got) == 8 and set(got) == set(msgs)


def test_concurrent_first_contact_creates_single_queue():
    """首轮并发连发多条转人工请求，只建一张待办工单，不把队列塞满。"""
    from concurrent.futures import ThreadPoolExecutor

    tid = _tid("PARQ")
    msgs = ["我要投诉，必须赔我 500 元", "我要投诉，还要曝光你们", "赔付的事必须给个说法"]
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(
            lambda m: run_ticket(tid, m, customer_id="C002", order_id="A1002"), msgs
        ))
    assert all(r.need_human for r in results)
    from src.human_loop import active_by_thread
    item = active_by_thread(tid)
    assert item is not None
    from src.db import get_conn
    with get_conn() as conn:
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM human_queue WHERE ticket_id=?", (tid,)
        ).fetchone()["n"]
    assert n == 1
