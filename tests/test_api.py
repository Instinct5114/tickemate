"""接口层测试：用 TestClient 直接打 FastAPI 应用，不需要真的起服务。"""
import json

from fastapi.testclient import TestClient

from src.api import app

client = TestClient(app)


def test_health():
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert r.json()["tools"] >= 4


def test_health_exposes_retrieval_diagnosis():
    """检索降级必须能一眼诊断：配了 key 但 key 无效 ≠ 没配 key。

    只报 backend 会让人误读：看到 keyword 以为是没配向量；
    所以同时给 configured（写的值）/ target（解析目标）/ degraded_reason（为什么退）。
    """
    r = client.get("/health")
    ret = r.json()["retrieval"]
    for key in ("configured", "target", "backend", "degraded_reason", "key_configured"):
        assert key in ret, f"/health 缺少 {key}，降级时无法定位原因"
    assert ret["target"] in ("keyword", "hybrid", "qwen", "minilm")


def test_process_endpoint():
    r = client.post("/tickets/process", json={
        "ticket_id": "T-801",
        "content": "快递显示签收但我没收到，单号 A1001",
    })
    assert r.status_code == 200
    data = r.json()
    assert data["ticket_id"] == "T-801"
    assert data["category"]
    assert "trace" in data


def test_process_rejects_empty_content():
    """空内容在框架层被拦住；单字（如「哎」）是真实客户表达，应正常受理。"""
    r = client.post("/tickets/process", json={"ticket_id": "T-802", "content": ""})
    assert r.status_code == 422
    r2 = client.post("/tickets/process", json={"ticket_id": "T-802", "content": "哎"})
    assert r2.status_code == 200


def test_stats_endpoint():
    r = client.get("/tickets/stats")
    assert r.status_code == 200
    assert r.json()["total"] >= 20


def test_feedback_roundtrip():
    r = client.post("/feedback", params={
        "ticket_id": "T-803", "ai_draft": "草稿", "human_reply": "人工改后", "category": "物流异常",
    })
    assert r.status_code == 200
    assert r.json()["feedback_id"] > 0


def test_prompts_overview_does_not_expose_prompt_body():
    """页面解析实况只给版本元信息，不把 Prompt 正文整段吐给前端（避免 Markdown 原文铺满页面）。"""
    r = client.get("/prompts")
    assert r.status_code == 200
    res = r.json()["resolve"]
    assert res["resolved"], "解析实况应包含模板元信息"
    for meta in res["resolved"].values():
        assert "content" not in meta
        assert meta.get("version")
    assert "content" not in json.dumps(res, ensure_ascii=False)


def test_kb_sources_lists_unregistered_markdown_sources():
    """页面要能对未登记条款执行登记：接口必须列出 md 切块来源并标明登记状态。"""
    r = client.get("/kb/sources")
    assert r.status_code == 200
    data = r.json()
    assert data["total"] >= 30
    assert len(data["sources"]) == data["total"]
    for key in ("source", "chars", "registered", "status"):
        assert key in data["sources"][0]
    unregistered = [x for x in data["sources"] if not x["registered"]]
    assert unregistered, "应存在未登记来源（未登记按默认生效，但页面要有登记入口）"
    assert all(x["status"] == "unregistered" and x["version"] is None for x in unregistered)
    assert any(x["chars"] > 0 for x in data["sources"])


def test_hard_case_endpoints_return_readable_error(monkeypatch):
    """接口异常时必须给出中文原因，不能让前端只看到裸 Internal Server Error。"""
    import src.api as api_mod

    def broken(*_a, **_kw):
        raise RuntimeError("column \"resolved_by\" does not exist")

    monkeypatch.setattr(api_mod, "hard_case_stats", broken)
    r = client.get("/hard-cases")
    assert r.status_code == 500
    detail = r.json()["detail"]
    assert "难例" in detail and "resolved_by" in detail
    assert "Internal Server Error" not in detail
