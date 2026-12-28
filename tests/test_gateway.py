"""生产第 4 步：网关信任边界、mTLS 身份头与 BFF 首屏聚合。"""
import json

import pytest
from fastapi.testclient import TestClient

from src import audit, gateway
from src.api import app
from src.config import settings

TOKEN = "gateway-shared-secret-0123456789abcdef"
SUBJECT = "CN=tickemate-admin, O=Tickemate Client"


@pytest.fixture(autouse=True)
def _gateway_off(monkeypatch):
    monkeypatch.setattr(settings, "gateway_trusted", False)
    monkeypatch.setattr(settings, "gateway_token", "")
    monkeypatch.setattr(settings, "gateway_mtls_required", False)
    monkeypatch.setattr(settings, "gateway_mtls", "optional")
    yield


def test_untrusted_gateway_ignores_spoofed_cert_headers():
    with TestClient(app) as c:
        r = c.get("/bff/bootstrap", headers={
            gateway.GATEWAY_TOKEN_HEADER: TOKEN,
            gateway.CERT_VERIFY_HEADER: "SUCCESS",
            gateway.CERT_SUBJECT_HEADER: SUBJECT,
        })
        assert r.status_code == 200
        assert r.json()["gateway"]["client_cert_present"] is False
        assert r.json()["gateway"]["client_cert_subject_hash"] == ""


def test_trusted_gateway_requires_shared_token(monkeypatch):
    monkeypatch.setattr(settings, "gateway_trusted", True)
    monkeypatch.setattr(settings, "gateway_token", TOKEN)
    good = {gateway.GATEWAY_TOKEN_HEADER: TOKEN}
    with TestClient(app) as c:
        assert c.get("/bff/bootstrap").status_code == 401
        assert c.get("/bff/bootstrap", headers={
            gateway.GATEWAY_TOKEN_HEADER: "wrong-token"}).status_code == 401
        r = c.get("/bff/bootstrap", headers=good)
        assert r.status_code == 200
        assert r.json()["gateway"]["trusted_gateway"] is True
        assert TOKEN not in str(r.json()["gateway"])
        assert "gateway_token" not in r.json()["gateway"]


def test_mtls_required_rejects_missing_client_cert(monkeypatch):
    monkeypatch.setattr(settings, "gateway_trusted", True)
    monkeypatch.setattr(settings, "gateway_token", TOKEN)
    monkeypatch.setattr(settings, "gateway_mtls_required", True)
    good = {gateway.GATEWAY_TOKEN_HEADER: TOKEN}
    with TestClient(app) as c:
        r = c.get("/bff/bootstrap", headers={**good, gateway.CERT_VERIFY_HEADER: "NONE"})
        assert r.status_code == 403 and "双向 TLS" in r.json()["detail"]
        # 即使伪造证书头但无网关 token，仍然 401，无法绕过
        assert c.get("/bff/bootstrap", headers={
            gateway.CERT_VERIFY_HEADER: "SUCCESS",
            gateway.CERT_SUBJECT_HEADER: SUBJECT}).status_code == 401
        r = c.get("/bff/bootstrap", headers={
            **good, gateway.CERT_VERIFY_HEADER: "SUCCESS",
            gateway.CERT_SUBJECT_HEADER: SUBJECT,
            gateway.CERT_SERIAL_HEADER: "1A2B"})
        assert r.status_code == 200
        info = r.json()["gateway"]
        assert info["client_cert_present"] is True
        assert info["client_cert_subject_hash"] == gateway.cert_subject_hash(SUBJECT)
        assert SUBJECT not in str(info)        # 审计与响应只留指纹，不落明文 DN
        assert info["client_cert_serial"] == "1A2B"


def test_cert_identity_recorded_in_audit(monkeypatch):
    monkeypatch.setattr(settings, "gateway_trusted", True)
    monkeypatch.setattr(settings, "gateway_token", TOKEN)
    headers = {gateway.GATEWAY_TOKEN_HEADER: TOKEN,
               gateway.CERT_VERIFY_HEADER: "SUCCESS",
               gateway.CERT_SUBJECT_HEADER: SUBJECT}
    with TestClient(app) as c:
        assert c.get("/bff/bootstrap", headers=headers).status_code == 200
    ev = audit.list_events(limit=20)
    def _detail(e):
        d = e.get("detail") or {}
        return json.loads(d) if isinstance(d, str) else d
    assert any(_detail(e).get("client_cert") == gateway.cert_subject_hash(SUBJECT)
               for e in ev)
    assert all(SUBJECT not in str(e) for e in ev)


def test_bff_bootstrap_aggregates_state():
    with TestClient(app) as c:
        body = c.get("/bff/bootstrap").json()
    assert set(body) == {"identity", "gateway", "session_state", "rate_limit", "auth"}
    assert body["identity"]["role"] == "admin"
    assert body["session_state"]["backend"] == "memory"
    assert body["auth"]["enabled"] is False


@pytest.mark.parametrize("trusted,token,mtls_req,mtls_mode", [
    (True, "", False, "optional"),           # 信任网关但无共享密钥
    (True, "short", False, "optional"),      # 共享密钥过弱
    (False, "", True, "optional"),           # 未信任网关却强制 mTLS（假安全）
    (False, "", False, "invalid"),           # 非法模式
])
def test_startup_validation_rejects_unsafe_gateway_config(
        monkeypatch, trusted, token, mtls_req, mtls_mode):
    monkeypatch.setattr(settings, "gateway_trusted", trusted)
    monkeypatch.setattr(settings, "gateway_token", token)
    monkeypatch.setattr(settings, "gateway_mtls_required", mtls_req)
    monkeypatch.setattr(settings, "gateway_mtls", mtls_mode)
    with pytest.raises(RuntimeError):
        gateway.validate_gateway_config()


def test_gateway_cookie_write_uses_forwarded_host_for_same_origin(monkeypatch):
    """经可信网关的 Cookie 写请求按 X-Forwarded-Host 判同源，不再误判 403。"""
    monkeypatch.setattr(settings, "gateway_trusted", True)
    monkeypatch.setattr(settings, "gateway_token", TOKEN)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "login_enabled", False)
    monkeypatch.setattr(settings, "api_keys", "test-gate-key-0123456789")
    fwd = {
        gateway.GATEWAY_TOKEN_HEADER: TOKEN,
        "Host": "127.0.0.1:8000",
        "X-Forwarded-Host": "127.0.0.1:8443",
        "X-Forwarded-Proto": "https",
        "Origin": "https://127.0.0.1:8443",
    }
    with TestClient(app) as c:
        lr = c.post("/session/login", json={"username": "admin",
                                            "password": "Admin@2026!"}, headers=fwd)
        assert lr.status_code == 200, lr.text
        # 跨站 Origin 与协议不一致仍被拒（且会话依然有效）
        assert c.post("/session/logout", headers={
            **fwd, "Origin": "https://evil.example"}).status_code == 403
        assert c.post("/session/logout", headers={
            **fwd, "Origin": "http://127.0.0.1:8443"}).status_code == 403
        assert c.post("/session/logout", headers=fwd).status_code == 200


def test_spoofed_forwarded_host_cannot_bypass_csrf(monkeypatch):
    """未通过网关令牌校验时伪造 X-Forwarded-Host 不能绕过同源校验。"""
    monkeypatch.setattr(settings, "gateway_trusted", False)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "login_enabled", False)
    monkeypatch.setattr(settings, "api_keys", "test-gate-key-0123456789")
    with TestClient(app) as c:
        lr = c.post("/session/login", json={"username": "admin",
                                            "password": "Admin@2026!"})
        assert lr.status_code == 200, lr.text
        assert c.post("/session/logout", headers={
            "Origin": "https://evil.example",
            "X-Forwarded-Host": "evil.example",
            "X-Forwarded-Proto": "https",
        }).status_code == 403
        assert c.post("/session/logout", headers={
            "Origin": "http://testserver"}).status_code == 200


def test_cert_subject_hash_is_stable():
    h = gateway.cert_subject_hash(SUBJECT)
    assert len(h) == 12 and h == gateway.cert_subject_hash(SUBJECT)
    assert gateway.cert_subject_hash("") == ""
