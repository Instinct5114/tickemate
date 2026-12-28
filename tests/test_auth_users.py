"""生产第 1 步：真实登录（PBKDF2）、RBAC 与审计身份落真实用户。"""
import pytest
from fastapi.testclient import TestClient

from src import auth_users, security, session as session_mod
from src.api import app
from src.config import settings

DEMO = {
    "admin": "Admin@2026!",
    "operator": "Operator@2026!",
    "viewer": "Viewer@2026!",
}


@pytest.fixture
def login_on(monkeypatch, tmp_path):
    from src.db import init_db
    monkeypatch.setattr(settings, "sqlite_path", str(tmp_path / "auth.db"))
    init_db()
    monkeypatch.setattr(security.settings, "auth_enabled", True)
    monkeypatch.setattr(security.settings, "session_enabled", True)
    monkeypatch.setattr(security.settings, "login_enabled", True)
    monkeypatch.setattr(security.settings, "api_keys", "server-only-key")
    monkeypatch.setattr(security.settings, "demo_api_key", "")
    monkeypatch.setattr(security.settings, "auth_users", "")
    monkeypatch.setattr(security.settings, "session_secret", "prod-step1-secret")
    monkeypatch.setattr(security.settings, "rate_limit_enabled", False)
    security.reset_limiter()
    yield
    security.reset_limiter()


def test_pbkdf2_hash_and_verify(login_on):
    encoded = auth_users.hash_password("CorrectHorse@2026", iterations=12_000)
    assert encoded.startswith("pbkdf2_sha256$12000$")
    assert auth_users.verify_password("CorrectHorse@2026", encoded)
    assert not auth_users.verify_password("Wrong@2026", encoded)
    assert not auth_users.verify_password("CorrectHorse@2026", "garbage$format")
    assert not auth_users.verify_password("CorrectHorse@2026",
                                          encoded.replace("$12000$", "$100$"))


def test_authenticate_demo_users_and_custom_override(login_on, monkeypatch):
    for name, pw in DEMO.items():
        u = auth_users.authenticate(name, pw)
        assert u and u["role"] == name
    assert auth_users.authenticate("admin", "wrong") is None
    assert auth_users.authenticate("ghost", "Admin@2026!") is None
    custom = auth_users.hash_password("MyStrong@2026", iterations=12_000)
    monkeypatch.setattr(settings, "auth_users", f"alice:operator:{custom}")
    assert auth_users.authenticate("alice", "MyStrong@2026")["role"] == "operator"
    assert auth_users.authenticate("admin", DEMO["admin"]) is None


def test_rbac_matrix(login_on):
    assert auth_users.check_role("viewer", "GET", "/tickets/stats")
    assert not auth_users.check_role("viewer", "POST", "/tickets/process")
    assert auth_users.check_role("operator", "POST", "/tickets/process")
    assert auth_users.check_role("operator", "POST", "/human/queue/Q1/claim")
    assert not auth_users.check_role("operator", "POST", "/experiments")
    assert not auth_users.check_role("operator", "PATCH", "/prompts/versions/a/1/activate")
    assert not auth_users.check_role("operator", "POST", "/compliance/purge")
    assert auth_users.check_role("admin", "DELETE", "/compliance/delete-subject")
    assert auth_users.check_role("admin", "POST", "/prompts/rollback")


def test_login_issues_httponly_user_session_and_audits(login_on):
    with TestClient(app) as client:
        assert client.get("/session/me").status_code == 401
        r = client.post("/session/login", json={"username": "admin", "password": DEMO["admin"]})
        assert r.status_code == 200
        assert r.json()["role"] == "admin"
        assert "httponly" in r.headers["set-cookie"].lower()
        assert client.get("/session/me").json()["username"] == "admin"

        # 审计 actor 落真实用户，且成功写决策时同样带 user:admin
        ev = client.get("/audit/events").json()
        assert any(e.get("actor") == "user:admin" for e in ev.get("events", []))
        t = client.post("/tickets/process", json={"ticket_id": "T-LOGIN-1",
                                                  "content": "退款一般多久能到账？"})
        assert t.status_code == 200
        ev2 = client.get("/audit/events").json()
        assert any(e.get("actor") == "user:admin" and e.get("path") == "/tickets/process"
                   for e in ev2.get("events", []))

        # 错误密码 401 + 审计记录
        bad = client.post("/session/login", json={"username": "admin", "password": "bad"})
        assert bad.status_code == 401
        assert any(e.get("action") == "auth.login_denied"
                   for e in client.get("/audit/events").json().get("events", []))


def test_viewer_and_operator_rbac_enforced(login_on):
    with TestClient(app) as client:
        assert client.post("/session/login", json={"username": "viewer",
                                                   "password": DEMO["viewer"]}).status_code == 200
        assert client.get("/tickets/stats").status_code == 200
        r = client.post("/tickets/process", json={"ticket_id": "T-VIEW", "content": "退款多久到账"})
        assert r.status_code == 403 and "角色" in r.json()["detail"]
        assert client.post("/session/logout").status_code == 200

        assert client.post("/session/login", json={"username": "operator",
                                                   "password": DEMO["operator"]}).status_code == 200
        assert client.post("/tickets/process", json={"ticket_id": "T-OP",
                                                     "content": "退款多久到账"}).status_code == 200
        r = client.post("/prompts/versions", json={})
        assert r.status_code == 403


def test_api_key_keeps_admin_compat_and_anonymous_session_rejected(login_on):
    with TestClient(app) as client:
        h = {"X-API-Key": "server-only-key"}
        assert client.get("/session/me", headers=h).json()["role"] == "admin"
        # 治理写端点不再被 RBAC 拦截（可能因参数校验返回 400/422，但绝不是 403）
        assert client.post("/prompts/versions", json={}, headers=h).status_code != 403
        # 旧式匿名会话（无 role）在真实登录模式下不得放行
        legacy = session_mod.issue_session()
        assert client.get("/session/me", cookies={"tickemate_session": legacy}).status_code == 401
