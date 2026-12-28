"""生产第 3 步：会话状态/吊销落 Redis、强制下线、并发会话限制。"""
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src import security, session as session_mod, session_state
from src.api import app
from src.config import settings
from src.session_state import MemorySessionState, RedisSessionState

DEMO = {"admin": "Admin@2026!", "operator": "Operator@2026!", "viewer": "Viewer@2026!"}


def _payload(sid: str, user: str = "admin", iat: int = 0,
             exp: int | None = None, role: str = "admin") -> dict:
    """iat 为相对当前时间的秒偏移，避免构造出 1970 年时间戳被当过期清理。"""
    issued = int(time.time()) + iat
    return {"sid": sid, "actor": f"user:{user}", "username": user, "role": role,
            "auth_via": "password", "iat": issued,
            "exp": exp if exp is not None else issued + 3600,
            "kid": "kid123456789"}


@pytest.fixture
def isolate_state(monkeypatch):
    st = MemorySessionState(max_concurrent=2)
    monkeypatch.setattr(session_state, "_state", st)
    yield st
    st.reset()


def test_concurrent_limit_kicks_oldest_session(isolate_state):
    st = isolate_state
    assert st.register(_payload("s1", iat=1), True) == []
    assert st.register(_payload("s2", iat=2), True) == []
    kicked = st.register(_payload("s3", iat=3), True)
    assert kicked == ["s1"]
    assert st.is_active("s1") is False
    assert st.is_active("s2") and st.is_active("s3")
    rows = st.active_sessions("admin")
    assert [r["sid"] for r in rows] == ["s3", "s2"]
    assert all("actor" not in r and "kid" in r for r in rows)
    # 不同用户互不影响
    assert st.register(_payload("v1", user="viewer", role="viewer"), True) == []
    assert st.is_active("s2") and st.is_active("s3") and st.is_active("v1")
    assert len(st.active_sessions("admin")) == 2


def test_issue_uses_strictly_increasing_timestamp_within_same_second(isolate_state, monkeypatch):
    """同一秒内连续三次登录，必须按真实先后踢掉最早会话，而非按 sid 字典序。"""
    monkeypatch.setattr(session_mod, "_manager", session_mod.SessionManager())
    user = {"username": "admin", "role": "admin"}
    t1 = session_mod.issue_user_session(user)
    i1 = session_mod.verify_session(t1)["iat"]
    t2 = session_mod.issue_user_session(user)
    i2 = session_mod.verify_session(t2)["iat"]
    t3 = session_mod.issue_user_session(user)
    i3 = session_mod.verify_session(t3)["iat"]
    assert i1 < i2 < i3
    assert session_mod.verify_session(t1) is None        # 最早会话被踢
    assert session_mod.verify_session(t2) and session_mod.verify_session(t3)


def test_revoke_kick_and_kick_user(isolate_state):
    st = isolate_state
    st.register(_payload("a1", user="admin"), True)
    st.register(_payload("a2", user="admin"), True)
    st.register(_payload("v1", user="viewer", role="viewer"), True)
    assert st.revoke("a1") is True
    assert st.is_active("a1") is False
    assert st.kick("a1") is False        # 已不在 active
    assert st.kick_user("admin") == 1    # a2 被踢，a1 已踢
    assert st.is_active("a2") is False
    assert st.is_active("v1") is True
    assert st.kick_user("viewer") == 1
    assert st.is_active("v1") is False
    assert st.info()["active_count"] == 0


def test_expired_sessions_and_revocations_cleaned(isolate_state):
    st = isolate_state
    past = int(time.time()) - 10
    st.register(_payload("old", iat=-110, exp=past), False)
    assert st.is_active("old") is False
    assert st.active_sessions() == []
    assert st.info()["active_count"] == 0


def test_strict_redis_fails_fast_and_auto_degrades(monkeypatch):
    with pytest.raises(RuntimeError, match="拒绝退回内存会话状态"):
        RedisSessionState("redis://127.0.0.1:1/15", timeout=0.2, strict=True)
    st = RedisSessionState("redis://127.0.0.1:1/15", timeout=0.2, strict=False)
    assert st.redis_available is False and st.degraded_reason
    assert st.register(_payload("x"), True) == []
    assert st.is_active("x") is True
    st.kick("x")
    assert st.is_active("x") is False


@pytest.mark.skipif(
    __import__("importlib.util").util.find_spec("redis") is None,
    reason="未安装 redis-py",
)
def test_real_redis_state_supports_concurrency_and_kick():
    """真实 Redis 往返：踢人/并发限制/多实例共享同一状态（用 15 号库隔离）。"""
    import redis as redis_lib
    url = "redis://127.0.0.1:6379/15"
    try:
        redis_lib.Redis.from_url(url, socket_timeout=0.5).ping()
    except Exception:
        pytest.skip("本机无可用 Redis，跨实例共享由 scripts/verify_session_state.py 覆盖")
    a = RedisSessionState(url, timeout=1.0, max_concurrent=2, strict=True)
    b = RedisSessionState(url, timeout=1.0, max_concurrent=2, strict=True)
    a.reset()
    try:
        assert a.register(_payload("r1", iat=1), True) == []
        assert a.register(_payload("r2", iat=2), True) == []
        assert b.is_active("r1") and b.is_active("r2")     # 实例 B 看到 A 的会话
        assert a.register(_payload("r3", iat=3), True) == ["r1"]
        assert b.is_active("r1") is False                  # 并发踢人跨实例生效
        assert b.kick("r2") is True
        assert a.is_active("r2") is False                  # 吊销跨实例生效
        assert a.kick_user("admin") >= 1
        assert b.active_sessions() == []
        assert a.info()["backend"] == "redis"
    finally:
        a.reset()


def test_api_active_and_kick_rbac_and_audit(isolate_state, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "sqlite_path", str(tmp_path / "state.db"))
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "api_keys", "gate-key-1")
    monkeypatch.setattr(settings, "session_enabled", True)
    monkeypatch.setattr(settings, "login_enabled", True)
    monkeypatch.setattr(settings, "rate_limit_enabled", False)
    monkeypatch.setattr(settings, "auth_users", "")
    from src.db import init_db
    init_db()
    security.reset_limiter()
    with TestClient(app) as c:
        assert c.get("/session/active", timeout=10).status_code == 401
        viewer = TestClient(app)
        viewer.post("/session/login", json={"username": "viewer", "password": DEMO["viewer"]})
        assert viewer.get("/session/active").status_code == 403
        assert viewer.post("/session/kick", json={"username": "admin"}).status_code == 403

        admin = TestClient(app)
        admin.post("/session/login", json={"username": "admin", "password": DEMO["admin"]})
        admin_sid = admin.get("/session/me").json()["sid"]
        assert admin_sid

        viewer_sid = viewer.get("/session/me").json()["sid"]
        active = admin.get("/session/active").json()
        assert active["backend"] == "memory" and active["max_concurrent"] == 2
        assert len(active["sessions"]) >= 2
        assert all("secret" not in s for s in active["sessions"])

        assert admin.post("/session/kick", json={}).status_code == 400
        r = admin.post("/session/kick", json={"sid": viewer_sid})
        assert r.status_code == 200 and r.json()["kicked"] == 1
        assert viewer.get("/session/me").status_code == 401

        r2 = admin.post("/session/kick", json={"username": "admin"})
        assert r2.status_code == 200 and r2.json()["kicked"] >= 1
        assert admin.get("/session/me").status_code == 401

        # 重新登录以读审计
        admin.post("/session/login", json={"username": "admin", "password": DEMO["admin"]})
        ev = admin.get("/audit/events?limit=50").json()["events"]
        assert any(e.get("action") == "session.kick" for e in ev)
        assert any(e.get("action") == "session.kick_user" for e in ev)
    security.reset_limiter()


def test_health_discloses_session_state_backend(isolate_state):
    with TestClient(app) as c:
        body = c.get("/health").json()
        assert body["session_state"]["backend"] == "memory"
        assert body["session_state"]["active_count"] == 0
