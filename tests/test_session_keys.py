"""生产第 2 步：独立 SESSION_SECRET + 轮换（与 API_KEYS 解耦）。"""
import time as _time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src import security, session as session_mod, session_keys
from src.api import app
from src.config import settings

DEMO = {"admin": "Admin@2026!", "operator": "Operator@2026!", "viewer": "Viewer@2026!"}


@pytest.fixture
def ring(monkeypatch, tmp_path):
    """隔离的密钥环：临时密钥文件 + 空 SESSION_SECRET（走文件托管）。"""
    monkeypatch.setattr(settings, "session_secret", "")
    monkeypatch.setattr(settings, "session_key_file", str(tmp_path / "session_keys.json"))
    monkeypatch.setattr(settings, "session_rotate_grace", 0)
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(settings, "session_secret_required", False)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "session_enabled", True)
    monkeypatch.setattr(settings, "api_keys", "gate-key-1")
    monkeypatch.setattr(settings, "demo_api_key", "")
    session_keys.reset()
    yield
    session_keys.reset()


def test_generated_secret_persists_and_is_decoupled_from_api_keys(ring, monkeypatch):
    info = session_keys.info()
    assert info["source"] == "generated" and info["active_kid"]
    assert info["key_count"] == 1 and info["env_managed"] is False
    assert all("secret" not in row for row in info["keys"])

    token = session_mod.issue_user_session({"username": "admin", "role": "admin"})
    assert session_mod.verify_session(token)["kid"] == info["active_kid"]

    # 换门禁白名单：会话密钥不受影响（不再从 API_KEYS 派生），旧会话仍有效
    monkeypatch.setattr(settings, "api_keys", "gate-key-2")
    session_keys.reset()
    assert session_keys.info()["active_kid"] == info["active_kid"]
    assert session_mod.verify_session(token) is not None

    # 落盘文件存在；POSIX 下校验 0600，Windows 不支持 chmod 权限位不做断言
    # 且重启（reset 重读）后 kid 不变
    import os
    key_file = settings.session_key_file
    assert key_file and os.path.exists(key_file)
    if os.name == "posix":
        assert oct(os.stat(key_file).st_mode & 0o777) == "0o600"
    session_keys.reset()
    assert session_keys.info()["active_kid"] == info["active_kid"]


def test_env_secret_multi_value_allows_smooth_rotation(ring, monkeypatch):
    old = "a" * 64
    new = "b" * 64
    monkeypatch.setattr(settings, "session_secret", old)
    session_keys.reset()
    old_token = session_mod.issue_user_session({"username": "admin", "role": "admin"})
    assert session_mod.verify_session(old_token)["kid"] == session_keys.kid_of(old)

    # 配置轮换：新值在前签发、旧值在后仅验签
    monkeypatch.setattr(settings, "session_secret", f"{new},{old}")
    session_keys.reset()
    info = session_keys.info()
    assert info["source"] == "env" and info["env_managed"] is True
    assert info["active_kid"] == session_keys.kid_of(new) and info["key_count"] == 2
    assert session_mod.verify_session(old_token) is not None          # 旧会话仍可验签
    fresh = session_mod.issue_user_session({"username": "admin", "role": "admin"})
    assert session_mod.verify_session(fresh)["kid"] == session_keys.kid_of(new)

    # 旧值撤掉：旧会话立即失效，新会话不受影响
    monkeypatch.setattr(settings, "session_secret", new)
    session_keys.reset()
    assert session_mod.verify_session(old_token) is None
    assert session_mod.verify_session(fresh) is not None


def test_runtime_rotate_with_grace_and_expiry(ring, monkeypatch):
    first = session_mod.issue_user_session({"username": "admin", "role": "admin"})
    first_kid = session_keys.get_kid(first)
    assert first_kid == session_keys.info()["active_kid"]

    # grace=0：轮换即刻让旧会话失效
    r0 = session_keys.rotate(0)
    assert r0["new_kid"] != first_kid and r0["retired_kids"] == []
    assert session_mod.verify_session(first) is None
    second = session_mod.issue_user_session({"username": "admin", "role": "admin"})
    second_kid = session_keys.info()["active_kid"]
    assert session_keys.get_kid(second) == second_kid

    # grace=3600：旧会话在宽限期内继续可用，且元信息标出到期时间
    r1 = session_keys.rotate(3600)
    assert r1["new_kid"] != second_kid and second_kid in r1["retired_kids"]
    assert session_mod.verify_session(second) is not None
    info = session_keys.info()
    assert info["key_count"] == 2
    retired = [k for k in info["keys"] if k["kid"] == second_kid][0]
    assert retired["status"] == "retired" and retired["expires_at"]

    # 宽限期过后：重载（等价进程重启）时旧密钥被清理，旧会话失效
    future = _time.time() + 7200
    monkeypatch.setattr(session_keys, "time", SimpleNamespace(time=lambda: future, sleep=_time.sleep))
    session_keys.reset()
    assert session_keys.key_for_kid(second_kid) is None
    assert session_mod.verify_session(second) is None
    assert session_keys.info()["key_count"] == 1


def test_grace_expires_without_restart_or_another_rotation(ring, monkeypatch):
    """运行期即时生效：宽限期一到，旧密钥不可再验签（不依赖重启或再次轮换）。"""
    old = session_mod.issue_user_session({"username": "admin", "role": "admin"})
    old_kid = session_keys.get_kid(old)
    r = session_keys.rotate(2)
    assert old_kid in r["retired_kids"]
    assert session_mod.verify_session(old) is not None

    future = _time.time() + 10
    monkeypatch.setattr(session_keys, "time",
                        SimpleNamespace(time=lambda: future, sleep=_time.sleep))
    # 不 reset、不改任何配置，模拟真实进程里时间自然流逝
    assert session_keys.key_for_kid(old_kid) is None
    assert session_mod.verify_session(old) is None
    assert session_keys.info()["key_count"] == 1
    assert session_keys.info()["active_kid"] == r["new_kid"]


def test_shared_key_file_detects_rotation_across_instances(ring, monkeypatch):
    """多实例共享密钥文件：A 轮换落盘后，B 无需重启即切到新 active。"""
    a = session_keys.Keyring()
    b = session_keys.Keyring()
    old_kid, _ = a.active()
    assert b.active()[0] == old_kid
    old_token = session_mod.issue_user_session({"username": "admin", "role": "admin"})

    r = a.rotate(300)
    assert b.active()[0] == r["new_kid"]
    assert b.info()["active_kid"] == r["new_kid"]
    assert b.key_for(old_kid) is not None           # 宽限期内仍验旧会话
    assert session_mod.verify_session(old_token) is not None


def test_env_managed_secret_rejects_runtime_rotation(ring, monkeypatch):
    monkeypatch.setattr(settings, "session_secret", "c" * 64)
    session_keys.reset()
    with pytest.raises(session_keys.EnvManagedSecret):
        session_keys.rotate(0)


def test_startup_validation_requires_strong_independent_secret(ring, monkeypatch):
    monkeypatch.setattr(settings, "app_env", "prod")
    monkeypatch.setattr(settings, "session_secret", "")
    with pytest.raises(RuntimeError, match="必须显式配置 SESSION_SECRET"):
        session_keys.validate_session_keys()

    monkeypatch.setattr(settings, "session_secret", "short-secret")
    with pytest.raises(RuntimeError, match="强度不足"):
        session_keys.validate_session_keys()

    monkeypatch.setattr(settings, "session_secret", "gate-key-1")
    with pytest.raises(RuntimeError, match="强度不足|独立"):
        session_keys.validate_session_keys()

    strong = "d" * 64
    monkeypatch.setattr(settings, "session_secret", strong)
    monkeypatch.setattr(settings, "api_keys", strong)
    with pytest.raises(RuntimeError, match="不得复用 API_KEYS"):
        session_keys.validate_session_keys()

    monkeypatch.setattr(settings, "api_keys", "gate-key-1")
    session_keys.validate_session_keys()  # 合法：独立强随机密钥

    # 关闭鉴权/会话时不做要求（本地离线演示）
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(settings, "session_secret", "")
    monkeypatch.setattr(settings, "session_secret_required", False)
    session_keys.validate_session_keys()
    monkeypatch.setattr(settings, "auth_enabled", False)
    monkeypatch.setattr(settings, "app_env", "prod")
    session_keys.validate_session_keys()


def test_rotate_endpoint_rbac_audit_and_session_invalidation(ring, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "sqlite_path", str(tmp_path / "keys.db"))
    monkeypatch.setattr(settings, "login_enabled", True)
    monkeypatch.setattr(settings, "rate_limit_enabled", False)
    monkeypatch.setattr(settings, "auth_users", "")
    from src.db import init_db
    init_db()
    security.reset_limiter()
    with TestClient(app) as c:
        # 未登录 401
        assert c.get("/session/keys").status_code == 401

        # viewer / operator 均无权查看或轮换
        for user in ("viewer", "operator"):
            c.cookies.clear()
            assert c.post("/session/login", json={"username": user,
                                                  "password": DEMO[user]}).status_code == 200
            assert c.get("/session/keys").status_code == 403
            assert c.post("/session/keys/rotate", json={"grace_seconds": 0}).status_code == 403

        # admin 登录后可见元信息（不含密钥明文）
        c.cookies.clear()
        r = c.post("/session/login", json={"username": "admin", "password": DEMO["admin"]})
        assert r.status_code == 200
        me = c.get("/session/me").json()
        old_kid = me.get("key_id")
        assert old_kid
        info = c.get("/session/keys")
        assert info.status_code == 200
        body = info.json()
        assert body["active_kid"] == old_kid
        assert all("secret" not in row for row in body["keys"])

        # 轮换：grace=0 → 旧会话 Cookie 立即失效，需重新登录；新会话 kid 变化
        rot = c.post("/session/keys/rotate", json={"grace_seconds": 0})
        assert rot.status_code == 200
        new_kid = rot.json()["new_kid"]
        assert new_kid != old_kid
        assert c.get("/session/me").status_code == 401

        # 重新登录后使用新 kid；审计记录轮换动作且 actor 为真实用户
        assert c.post("/session/login", json={"username": "admin",
                                              "password": DEMO["admin"]}).status_code == 200
        assert c.get("/session/me").json()["key_id"] == new_kid
        events = c.get("/audit/events?limit=50").json().get("events", [])
        assert any(e.get("action") == "session.keys.rotate" and e.get("actor") == "user:admin"
                   for e in events)

        # 程序化 X-API-Key 等价 admin，可查看与轮换
        c.cookies.clear()
        h = {"X-API-Key": "gate-key-1"}
        assert c.get("/session/keys", headers=h).status_code == 200
        assert c.post("/session/keys/rotate", json={}, headers=h).status_code == 200
        # grace_seconds 非法取值 400
        assert c.post("/session/keys/rotate", json={"grace_seconds": -1}, headers=h).status_code == 400
        assert c.post("/session/keys/rotate", json={"grace_seconds": "abc"},
                      headers=h).status_code == 400
    security.reset_limiter()


def test_rotate_endpoint_returns_409_when_env_managed(ring, monkeypatch):
    monkeypatch.setattr(settings, "session_secret", "e" * 64)
    monkeypatch.setattr(settings, "rate_limit_enabled", False)
    session_keys.reset()
    with TestClient(app) as c:
        h = {"X-API-Key": "gate-key-1"}
        info = c.get("/session/keys", headers=h)
        assert info.status_code == 200
        assert info.json()["source"] == "env" and info.json()["env_managed"] is True
        r = c.post("/session/keys/rotate", json={"grace_seconds": 0}, headers=h)
        assert r.status_code == 409 and "环境变量" in r.json()["detail"]
    session_keys.reset()
