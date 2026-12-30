"""第⑦项安全合规：默认鉴权、全量审计链、留存删除、PII 扫描与自检。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from src import audit, compliance, security
from src.config import settings
from src.db import get_conn, init_db

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "sqlite_path", str(tmp_path / "compliance.db"))
    init_db(reset=True)
    # init_db 会灌入种子工单；测试起点清空业务表，保证计数精确
    with get_conn() as conn:
        for t in ("audit_events", "cost_events", "human_events", "human_queue",
                  "hard_cases", "decisions", "feedback", "tickets"):
            conn.execute(f"DELETE FROM {t}")
    yield
    init_db(reset=True)


def test_auth_defaults_on_and_rejects_empty_whitelist(tmp_path, monkeypatch):
    """代码默认 AUTH_ENABLED=1；白名单为空时启动即硬失败，杜绝假安全。"""
    import os
    env = os.environ.copy()
    for k in ("AUTH_ENABLED", "API_KEYS", "DEMO_API_KEY"):
        env.pop(k, None)
    env["PYTHONPATH"] = str(ROOT)
    # 在空目录运行，避免项目 .env 覆盖代码默认值
    out = subprocess.run(
        [sys.executable, "-c", "from src.config import settings; print(settings.auth_enabled)"],
        cwd=str(tmp_path), env=env, capture_output=True, text=True, encoding="utf-8",
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "True"

    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "api_keys", "")
    monkeypatch.setattr(settings, "demo_api_key", "")
    with pytest.raises(RuntimeError, match="拒绝以无白名单状态启动"):
        security.validate_auth_config()


def test_guard_supports_bearer_and_public_paths(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "api_keys", "k-alpha, k-beta")
    monkeypatch.setattr(settings, "demo_api_key", "k-demo")
    monkeypatch.setattr(settings, "rate_limit_enabled", False)

    class FakeRequest:
        headers = {"authorization": "Bearer k-demo"}
        client = None
        url = type("U", (), {"path": "/tickets/process"})()

    guard = security.guard
    guard(FakeRequest(), x_api_key=None)  # Bearer 走 DEMO_API_KEY
    guard(FakeRequest(), x_api_key="k-alpha")  # hmac 比对
    FakeRequest.headers = {}
    with pytest.raises(HTTPException) as e:
        guard(FakeRequest(), x_api_key="k-alpha ")
    assert e.value.status_code == 401

    FakeRequest.url = type("U", (), {"path": "/health"})()
    guard(FakeRequest(), x_api_key=None)  # 公开路径放行


def test_audit_hash_chain_detects_tampering(isolated_db):
    assert audit.record_event("key:abc123", "ticket.process", target="T-1",
                              status=200, detail={"q": "13812345678"}) is True
    assert audit.record_event("system", "data.delete", target="T-1", status=200) is True
    chain = audit.verify_chain()
    assert chain["ok"] and chain["total"] == 2

    events = audit.list_events()
    assert events[0]["action"] == "data.delete"
    assert "13812345678" not in events[1]["detail"], "审计明细不得落明文 PII"
    assert events[1]["actor"] == "key:abc123"

    with get_conn() as conn:
        conn.execute("UPDATE audit_events SET status = 500 WHERE id = 1")
    broken = audit.verify_chain()
    assert broken["ok"] is False
    assert 1 in broken["tampered"]


def test_purge_and_delete_subject_keep_audit(isolated_db):
    with get_conn() as conn:
        for tid, when in (("T-OLD", "2020-01-01 00:00:00"), ("T-NEW", "2099-01-01 00:00:00")):
            conn.execute("INSERT INTO tickets(ticket_id, content, created_at) VALUES (?,?,?)",
                         (tid, "退款多久到账", when))
            conn.execute("INSERT INTO decisions(ticket_id, query, created_at) VALUES (?,?,?)",
                         (tid, "退款多久到账", when))
    preview = compliance.purge_expired(dry_run=True)
    assert preview["dry_run"] is True
    assert preview["deleted"]["tickets"] == 1
    with get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 2  # 未删

    done = compliance.purge_expired(dry_run=False)
    assert done["deleted"]["tickets"] == 1
    with get_conn() as conn:
        assert [r[0] for r in conn.execute("SELECT ticket_id FROM tickets").fetchall()] == ["T-NEW"]

    res = compliance.delete_subject("T-NEW", actor="key:op1")
    assert res["total"] >= 2
    with get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 0
    events = audit.list_events(action="data.delete")
    assert events and events[0]["target"] == "T-NEW"


def test_delete_subject_rejects_empty():
    with pytest.raises(ValueError, match="不能为空"):
        compliance.delete_subject("")


def test_pii_scan_finds_plaintext(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "sqlite_path", str(tmp_path / "pii.db"))
    init_db(reset=True)
    assert compliance.pii_scan()["clean"] is True
    with get_conn() as conn:
        conn.execute("INSERT INTO tickets(ticket_id, content) VALUES ('T-PII', '联系 13812345678')")
    scan = compliance.pii_scan()
    assert scan["clean"] is False
    assert any(h["table"] == "tickets" and h["column"] == "content" for h in scan["hits"])


def test_api_auth_audit_and_compliance_endpoints(isolated_db, monkeypatch):
    from src.api import app

    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "api_keys", "test-key-123")
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "cors_allow_origins", "http://127.0.0.1:8501")
    security.reset_limiter()
    h = {"X-API-Key": "test-key-123"}

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200  # 公开
        assert client.get("/health").json()["auth"]["enabled"] is True
        # 版本核对端点必须公开：验收时用 curl /build 判断是否拉到最新镜像
        assert client.get("/build").status_code == 200
        assert client.get("/build").json()["version"]
        assert client.get("/audit/events").status_code == 401  # 全局守卫覆盖读端点
        assert client.get("/compliance/check").status_code == 401
        assert client.get("/audit/events", headers={"Authorization": "Bearer test-key-123"}).status_code == 200

        chk = client.get("/compliance/check", headers=h).json()
        assert chk["ok"] is True, chk["items"]
        # 清单恒为 9 项；dev 无显式生产后端时第 9 项明确 skipped，不虚报为通过
        assert chk["summary"]["total"] == 9
        assert chk["summary"]["skipped"] == 1
        assert chk["summary"]["failed"] == 0
        assert chk["mode"] == "dev"
        by_id = {x["id"]: x for x in chk["items"]}
        assert by_id["prod_backends_real"]["status"] == "skipped"
        assert by_id["prod_backends_real"]["ok"] is None
        assert all(x["status"] == "pass" for x in chk["items"]
                   if x["id"] != "prod_backends_real")

        assert client.get("/compliance/audit-verify", headers=h).json()["ok"] is True
        assert client.post("/compliance/purge?dry_run=true", headers=h).json()["dry_run"] is True
        assert client.get("/audit/events", headers=h).json()["stats"]["total"] >= 1
        assert client.get("/tickets/stats", headers=h).status_code == 200

        denied = [e for e in client.get("/audit/events", headers=h).json()["events"]
                  if e["action"] == "auth.denied"]
        assert denied, "401 必须留审计"
        assert "test-key-123" not in str(denied)


def test_compliance_contracts_across_config_and_frontends():
    """默认开鉴权、前端零密钥（HttpOnly 会话）、一键联调脚本覆盖全链路，防止回退。"""
    env = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "AUTH_ENABLED=1" in env
    assert "API_KEYS=change-me-in-prod" in env
    assert "SESSION_ENABLED=1" in env
    assert "CORS_ALLOW_ORIGINS=http://127.0.0.1:8000,http://127.0.0.1:8501" in env
    assert "DATA_RETENTION_DAYS=90" in env and "AUDIT_RETENTION_DAYS=365" in env
    page = (ROOT / "web" / "demo.html").read_text(encoding="utf-8")
    for forbidden in ("X-API-Key", "localStorage", "modal-key", "tickemate_api_key"):
        assert forbidden not in page, f"前端不得接触 API Key：{forbidden}"
    assert "btn-logout" in page
    ui_page = (ROOT / "ui" / "app.py").read_text(encoding="utf-8")
    assert "API Key（鉴权开启时必填）" not in ui_page
    assert 'os.getenv("API_KEYS"' in ui_page
    assert "X-API-Key" in ui_page
    script = (ROOT / "scripts" / "verify_compliance.py").read_text(encoding="utf-8")
    for kw in ("401", "/compliance/check", "/audit/events",
               "/compliance/audit-verify", "/compliance/delete-subject",
               "pg_advisory_xact_lock"):
        if kw == "pg_advisory_xact_lock":
            assert kw in (ROOT / "src" / "audit.py").read_text(encoding="utf-8")
        else:
            assert kw in script
