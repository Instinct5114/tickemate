"""生产第 5 步：外部密钥托管（HTTP KMS/Vault）与密钥环联动。"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src import gateway, secret_provider, security, session_keys
from src.config import settings

NEW_SECRET = "kms-session-secret-new-" + "a" * 40
OLD_SECRET = "kms-session-secret-old-" + "b" * 40
GATE_TOKEN = "kms-gateway-token-0123456789abcdef"
GATE_KEY = "kms-api-gate-key-0123456789"


class _KMSState:
    def __init__(self):
        self.payload: dict | None = {"data": {"data": {
            "SESSION_SECRET": f"{NEW_SECRET},{OLD_SECRET}",
            "GATEWAY_TOKEN": GATE_TOKEN,
            "API_KEYS": GATE_KEY,
        }}}
        self.status = 200
        self.hits = 0
        self.last_auth = ""


@pytest.fixture
def kms(tmp_path):
    state = _KMSState()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state.hits += 1
            state.last_auth = self.headers.get("Authorization", "")
            if state.status != 200:
                self.send_response(state.status)
                self.end_headers()
                return
            body = json.dumps(state.payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    port = server.server_address[1]
    monkeypatch_data = {
        "secret_backend": "http",
        "secret_kms_url": f"http://127.0.0.1:{port}/v1/secret/data/tickemate?token=leak",
        "secret_kms_token": "kms-bearer-secret-token",
        "secret_kms_ttl": 60,
        "secret_kms_timeout": 2.0,
        "secret_kms_on_error": "fail",
        "app_env": "dev",
        "auth_enabled": True,
        "gateway_trusted": True,
        "gateway_mtls_required": False,
        "session_secret": "",
        "session_key_file": str(tmp_path / "session_keys.json"),
    }
    saved = {k: getattr(settings, k) for k in monkeypatch_data}
    for k, v in monkeypatch_data.items():
        setattr(settings, k, v)
    secret_provider.reset()
    session_keys.reset()
    yield state, f"http://127.0.0.1:{port}/v1/secret/data/tickemate"
    server.shutdown()
    server.server_close()
    for k, v in saved.items():
        setattr(settings, k, v)
    secret_provider.reset()
    session_keys.reset()


def test_env_backend_does_not_call_kms(kms):
    settings.secret_backend = "env"
    settings.session_secret = "env-only-secret"
    assert secret_provider.get("SESSION_SECRET", settings.session_secret) == "env-only-secret"
    assert kms[0].hits == 0
    assert secret_provider.info()["status"] == "disabled"


@pytest.mark.parametrize("shape", [
    {"data": {"data": {"SESSION_SECRET": "vault-v2-secret"}}},   # Vault KV v2
    {"data": {"SESSION_SECRET": "vault-v1-secret"}},             # Vault KV v1
    {"SESSION_SECRET": "flat-secret"},                            # 扁平 JSON
])
def test_parses_common_kms_payload_shapes(kms, shape):
    kms[0].payload = shape
    assert secret_provider.get("SESSION_SECRET", "").endswith("secret")
    assert kms[0].last_auth == "Bearer kms-bearer-secret-token"


def test_ttl_cache_and_version_increment(kms):
    assert secret_provider.get("GATEWAY_TOKEN") == GATE_TOKEN
    assert kms[0].hits == 1
    assert secret_provider.get("API_KEYS") == GATE_KEY
    assert kms[0].hits == 1  # 缓存命中
    v1 = secret_provider.version()
    settings.secret_kms_ttl = 1
    time.sleep(1.1)
    assert secret_provider.get("GATEWAY_TOKEN") == GATE_TOKEN
    assert kms[0].hits == 2
    assert secret_provider.version() > v1


def test_fail_and_stale_error_policies(kms):
    assert secret_provider.get("GATEWAY_TOKEN") == GATE_TOKEN
    settings.secret_kms_ttl = 1
    kms[0].status = 503
    time.sleep(1.1)
    with pytest.raises(secret_provider.SecretUnavailable):
        secret_provider.get("GATEWAY_TOKEN")
    assert secret_provider.info()["status"] == "stale"
    assert secret_provider.info()["last_error"] == "KMS 拉取失败：HTTP 503"  # 不含响应体/token

    settings.secret_kms_on_error = "stale"
    assert secret_provider.get("GATEWAY_TOKEN") == GATE_TOKEN   # 沿用缓存
    assert secret_provider.info()["status"] == "stale"

    secret_provider.reset()
    with pytest.raises(secret_provider.SecretUnavailable):
        secret_provider.get("GATEWAY_TOKEN")  # 无缓存时两模式均拒绝


def test_info_never_leaks_secret_or_token(kms):
    secret_provider.get("SESSION_SECRET")
    info = secret_provider.info()
    text = json.dumps(info, ensure_ascii=False)
    assert NEW_SECRET not in text and OLD_SECRET not in text
    assert "kms-bearer-secret-token" not in text
    assert "token=leak" not in text
    assert info["kms_url"].endswith("/v1/secret/data/tickemate")
    assert info["managed_keys"] == ["API_KEYS", "AUTH_USERS", "GATEWAY_TOKEN", "SESSION_SECRET"]
    assert info["status"] == "ok"


def test_config_validation(kms):
    secret_provider.validate_config()
    settings.secret_backend = "vault"
    with pytest.raises(RuntimeError, match="SECRET_BACKEND"):
        secret_provider.validate_config()
    settings.secret_backend = "http"
    settings.secret_kms_url = ""
    with pytest.raises(RuntimeError, match="SECRET_KMS_URL"):
        secret_provider.validate_config()
    settings.secret_kms_url = "http://kms.example/v1/secrets"
    settings.app_env = "prod"
    with pytest.raises(RuntimeError, match="HTTPS"):
        secret_provider.validate_config()
    settings.secret_kms_url = "https://kms.example/v1/secrets"
    settings.secret_kms_token = ""
    with pytest.raises(RuntimeError, match="SECRET_KMS_TOKEN"):
        secret_provider.validate_config()


def test_session_keyring_follows_kms_rotation_without_restart(kms, tmp_path):
    settings.session_key_file = str(tmp_path / "keys.json")
    settings.session_rotate_grace = 300
    secret_provider.validate_config()
    security.validate_auth_config()

    kid_old = session_keys.active_key()[0]
    assert session_keys.info()["source"] == "kms"
    assert session_keys.key_for_kid(kid_old) == NEW_SECRET
    with pytest.raises(session_keys.EnvManagedSecret, match="KMS"):
        session_keys.rotate()

    # KMS 侧轮换：新值在前、旧值在后以平滑过渡
    kms[0].payload = {"data": {"data": {
        "SESSION_SECRET": NEW_SECRET + "-rotated," + NEW_SECRET,
        "GATEWAY_TOKEN": GATE_TOKEN,
        "API_KEYS": GATE_KEY,
    }}}
    st = secret_provider.refresh()
    assert st["status"] == "ok"
    kid_new = session_keys.info()["active_kid"]
    assert kid_new != kid_old
    assert session_keys.key_for_kid(kid_new) == NEW_SECRET + "-rotated"
    assert session_keys.key_for_kid(kid_old) == NEW_SECRET  # 旧会话仍可验签


def test_gateway_and_api_keys_read_from_kms(kms):
    secret_provider.validate_config()
    gateway.validate_gateway_config()
    assert gateway.gateway_token() == GATE_TOKEN
    assert GATE_KEY in security.allowed_keys()
    assert security.auth_info()["secret_provider"]["backend"] == "http"
