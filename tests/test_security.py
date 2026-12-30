"""鉴权与限流测试：直接测 limiter 逻辑，避免依赖真实时钟或污染其他用例。"""
import pytest
from fastapi import HTTPException

from src import security
from src.security import SlidingWindowLimiter, guard


def test_limiter_allows_within_quota():
    lim = SlidingWindowLimiter(qpm=3, per_day=10)
    for _ in range(3):
        ok, _ = lim.check("client-a")
        assert ok
    ok, window = lim.check("client-a")
    assert not ok and window == "每分钟"


def test_limiter_isolates_clients():
    lim = SlidingWindowLimiter(qpm=1, per_day=10)
    assert lim.check("a")[0]
    assert lim.check("a")[0] is False   # a 超额
    assert lim.check("b")[0]            # b 独立额度，不受影响


def test_limiter_reset():
    lim = SlidingWindowLimiter(qpm=1, per_day=10)
    lim.check("a")
    assert not lim.check("a")[0]
    lim.reset("a")
    assert lim.check("a")[0]


def test_guard_rejects_missing_key_when_auth_on(monkeypatch):
    monkeypatch.setattr(security.settings, "auth_enabled", True)
    monkeypatch.setattr(security.settings, "api_keys", "demo-key, other-key")
    monkeypatch.setattr(security.settings, "rate_limit_enabled", False)

    class FakeRequest:
        client = None
        headers = {}

    with pytest.raises(HTTPException) as e:
        guard(FakeRequest(), x_api_key=None)
    assert e.value.status_code == 401

    with pytest.raises(HTTPException) as e:
        guard(FakeRequest(), x_api_key="wrong-key")
    assert e.value.status_code == 401


def test_guard_allows_valid_key_when_auth_on(monkeypatch):
    monkeypatch.setattr(security.settings, "auth_enabled", True)
    monkeypatch.setattr(security.settings, "api_keys", "demo-key, other-key")
    monkeypatch.setattr(security.settings, "rate_limit_enabled", False)

    class FakeRequest:
        client = None
        headers = {}

    guard(FakeRequest(), x_api_key="demo-key")  # 不抛异常即通过


def test_guard_isolates_read_and_write_quotas(monkeypatch):
    """看板/轮询 GET 与写操作分开计数，避免高频查询挤占赞踩与工单操作额度。"""
    monkeypatch.setattr(security.settings, "auth_enabled", False)
    monkeypatch.setattr(security.settings, "rate_limit_enabled", True)
    monkeypatch.setattr(security, "_limiter", SlidingWindowLimiter(qpm=2, per_day=10))
    monkeypatch.setattr(security, "_read_limiter", SlidingWindowLimiter(qpm=6, per_day=20))
    security.reset_limiter()

    class FakeRequest:
        class Client:
            host = "10.0.0.2"
        client = Client()
        headers = {}

        def __init__(self, method="GET"):
            self.method = method

    # 写额度打满后，只读查询仍可继续（如点「没帮助」失败后仍可刷新看板）
    for _ in range(2):
        guard(FakeRequest("POST"), x_api_key=None)
    with pytest.raises(HTTPException) as e:
        guard(FakeRequest("POST"), x_api_key=None)
    assert e.value.status_code == 429 and "操作过于频繁" in e.value.detail
    for _ in range(6):
        guard(FakeRequest("GET"), x_api_key=None)
    with pytest.raises(HTTPException) as e:
        guard(FakeRequest("GET"), x_api_key=None)
    assert e.value.status_code == 429 and "查询过于频繁" in e.value.detail
    security.reset_limiter()


def test_guard_limits_when_rate_on(monkeypatch):
    monkeypatch.setattr(security.settings, "auth_enabled", False)
    monkeypatch.setattr(security.settings, "rate_limit_enabled", True)
    security.reset_limiter()

    class FakeRequest:
        class Client:
            host = "10.0.0.1"
        client = Client()
        headers = {}

    for _ in range(security.settings.rate_limit_qpm):
        guard(FakeRequest(), x_api_key=None)
    with pytest.raises(HTTPException) as e:
        guard(FakeRequest(), x_api_key=None)
    assert e.value.status_code == 429
    security.reset_limiter()
