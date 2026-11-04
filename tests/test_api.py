"""接口层测试：用 TestClient 直接打 FastAPI 应用，不需要真的起服务。"""
from fastapi.testclient import TestClient

from src.api import app

client = TestClient(app)


def test_health():
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert r.json()["tools"] >= 4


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
    """入参校验应该在框架层就被拦住，而不是传到模型那里。"""
    r = client.post("/tickets/process", json={"ticket_id": "T-802", "content": "x"})
    assert r.status_code == 422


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
