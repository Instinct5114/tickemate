"""前端零密钥：服务端 HttpOnly 会话鉴权与 API Key 双轨兼容测试。"""
import time

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from src import security, session
from src.api import app
from src.config import settings


class FakeRequest:
    def __init__(self, cookies=None, headers=None, method="POST"):
        self.cookies = cookies or {}
        self.headers = headers or {}
        self.method = method
        self.client = None
        self.state = type("State", (), {})()


@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setattr(security.settings, "auth_enabled", True)
    monkeypatch.setattr(security.settings, "session_enabled", True)
    monkeypatch.setattr(security.settings, "api_keys", "server-only-key")
    monkeypatch.setattr(security.settings, "demo_api_key", "")
    monkeypatch.setattr(security.settings, "rate_limit_enabled", False)
    monkeypatch.setattr(security.settings, "session_secret", "test-session-secret")
    security.reset_limiter()
    yield
    security.reset_limiter()


def test_session_issue_and_verify(auth_on):
    token = session.issue_session()
    info = session.verify_session(token)
    assert info and info["sid"] and info["exp"] > time.time()
    assert session.verify_session(token + "x") is None   # 篡改
    assert session.verify_session("not-a-token") is None


def test_session_expiry_and_revoke(auth_on, monkeypatch):
    monkeypatch.setattr(settings, "session_ttl", 1)
    token = session.issue_session()
    monkeypatch.setattr(settings, "session_ttl", 28800)
    assert session.verify_session(token) is not None
    session.revoke_session(token)
    assert session.verify_session(token) is None


def test_guard_accepts_session_cookie(auth_on):
    token = session.issue_session()
    req = FakeRequest(cookies={session.SESSION_COOKIE: token})
    security.guard(req, x_api_key=None)
    assert str(req.state.actor).startswith("session:")


def test_guard_rejects_missing_and_forged_cookie(auth_on):
    with pytest.raises(HTTPException) as e:
        security.guard(FakeRequest(), x_api_key=None)
    assert e.value.status_code == 401
    with pytest.raises(HTTPException) as e:
        security.guard(FakeRequest(cookies={session.SESSION_COOKIE: "forged.token"}), x_api_key=None)
    assert e.value.status_code == 401


def test_guard_blocks_cross_origin_write_with_session(auth_on):
    token = session.issue_session()
    req = FakeRequest(
        cookies={session.SESSION_COOKIE: token},
        headers={"origin": "https://evil.example", "host": "localhost:8000"},
        method="POST",
    )
    with pytest.raises(HTTPException) as e:
        security.guard(req, x_api_key=None)
    assert e.value.status_code == 403


def test_guard_api_key_still_works(auth_on):
    security.guard(FakeRequest(), x_api_key="server-only-key")


def test_home_issues_httponly_cookie_and_logout_revokes(auth_on):
    with TestClient(app) as client:
        r = client.get("/")
        assert r.status_code == 200
        cookie = r.cookies.get(session.SESSION_COOKIE)
        assert cookie
        set_cookie = r.headers.get("set-cookie", "")
        assert "httponly" in set_cookie.lower() and "samesite=lax" in set_cookie.lower()
        assert "server-only-key" not in r.text

        # 会话 Cookie 可访问受保护端点
        assert client.get("/compliance/check").status_code == 200
        # 退出后服务端吊销，再访问即 401
        assert client.post("/session/logout").status_code == 200
        assert client.get("/compliance/check").status_code == 401
        # 程序化 X-API-Key 不受影响
        assert client.get("/compliance/check", headers={"X-API-Key": "server-only-key"}).status_code == 200
