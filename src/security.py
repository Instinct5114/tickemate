"""接口安全：API Key 鉴权 + 滑动窗口限流（内存 / Redis 跨实例）。

为什么要有这一层：
公网演示链接对所有人开放，若不设防，任何人都能刷 /tickets/process，
直接烧掉 DeepSeek 额度。企业级接口至少要能回答两个问题：
    1. 谁在调？（鉴权）
    2. 调多快、调多少？（限流）

设计取舍：
- 鉴权默认关闭（AUTH_ENABLED=0），保证演示链接开箱可用；生产置 1 并配白名单。
- 限流默认开启，即便鉴权关闭也能兜住匿名刷量；阈值可用环境变量调。
- RATE_LIMIT_BACKEND=auto|memory|redis：auto 下配了 REDIS_URL 就走 Redis
  ZSET 原子 Lua 脚本，多实例共享同一计数；Redis 不可用时降级内存并在
  /health 的 rate_limit.degraded_reason 如实披露，不静默失效。
"""
from __future__ import annotations

import hashlib
import threading
import time
import uuid
from collections import defaultdict, deque

from fastapi import Header, HTTPException, Request

from .config import settings
from .logging_conf import log


class SlidingWindowLimiter:
    """进程内按 client key 分别计数的滑动窗口限流器（单机默认）。"""

    def __init__(self, qpm: int, per_day: int):
        self.qpm = max(qpm, 1)
        self.per_day = max(per_day, 1)
        self._minute: dict[str, deque[float]] = defaultdict(deque)
        self._day: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str) -> tuple[bool, str]:
        now = time.monotonic()
        with self._lock:
            mq = self._minute[key]
            while mq and mq[0] <= now - 60:
                mq.popleft()
            dq = self._day[key]
            while dq and dq[0] <= now - 86400:
                dq.popleft()
            if len(mq) >= self.qpm:
                return False, "每分钟"
            if len(dq) >= self.per_day:
                return False, "每日"
            mq.append(now)
            dq.append(now)
            return True, ""

    def reset(self, key: str | None = None) -> None:
        """清计数，测试用。"""
        with self._lock:
            if key is None:
                self._minute.clear()
                self._day.clear()
            else:
                self._minute.pop(key, None)
                self._day.pop(key, None)


# 以 Redis 服务器 TIME 为准，避免多实例时钟漂移；一次 Lua 原子完成两窗口检查与写入
_REDIS_LIMIT_LUA = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local qpm = tonumber(ARGV[1])
local day = tonumber(ARGV[2])
local member = tostring(now) .. ':' .. ARGV[3]
local k1, k2 = KEYS[1], KEYS[2]
redis.call('ZREMRANGEBYSCORE', k1, 0, now - 60000)
redis.call('ZREMRANGEBYSCORE', k2, 0, now - 86400000)
if redis.call('ZCARD', k1) >= qpm then return 'minute' end
if redis.call('ZCARD', k2) >= day then return 'day' end
redis.call('ZADD', k1, now, member)
redis.call('ZADD', k2, now, member)
redis.call('PEXPIRE', k1, 60000)
redis.call('PEXPIRE', k2, 86400000)
return 'ok'
"""


class RedisSlidingLimiter:
    """Redis ZSET 滑动窗口限流：多个 uvicorn 实例共享同一配额。"""

    def __init__(self, url: str, qpm: int, per_day: int, timeout: float = 1.0,
                 strict: bool = False):
        self.qpm = max(qpm, 1)
        self.per_day = max(per_day, 1)
        self.strict = strict
        self.backend = "redis"
        self.degraded_reason = ""
        self._prefix = "tickemate:ratelimit:"
        self._redis = None
        try:
            import redis
            self._redis = redis.Redis.from_url(url, socket_timeout=timeout,
                                               decode_responses=True)
            self._redis.ping()
        except Exception as e:  # noqa: BLE001 - auto 下降级，strict 下启动即失败
            self._redis = None
            self.degraded_reason = f"Redis 不可用，限流降级进程内计数：{type(e).__name__}"
            log("warning", self.degraded_reason)
            if strict:
                raise RuntimeError(
                    "RATE_LIMIT_BACKEND=redis 明确要求真实 Redis，拒绝退回内存限流；"
                    f"连接失败：{self.degraded_reason}"
                ) from e
        self._fallback = SlidingWindowLimiter(self.qpm, self.per_day)

    @property
    def redis_available(self) -> bool:
        return self._redis is not None

    def _keys(self, key: str) -> tuple[str, str]:
        h = hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]
        return f"{self._prefix}{h}:minute", f"{self._prefix}{h}:day"

    def check(self, key: str) -> tuple[bool, str]:
        if self._redis is None:
            return self._fallback.check(key)
        k1, k2 = self._keys(key)
        try:
            res = self._redis.eval(
                _REDIS_LIMIT_LUA, 2, k1, k2,
                self.qpm, self.per_day, uuid.uuid4().hex,
            )
            return (True, "") if res == "ok" else (False, "每分钟" if res == "minute" else "每日")
        except Exception as e:  # noqa: BLE001
            self._redis = None
            self.degraded_reason = f"Redis 限流失败，降级进程内计数：{type(e).__name__}"
            log("warning", self.degraded_reason)
            if self.strict:
                raise RuntimeError(
                    "RATE_LIMIT_BACKEND=redis 明确要求真实 Redis，拒绝运行时退回内存限流；"
                    f"{self.degraded_reason}"
                ) from e
            return self._fallback.check(key)

    def reset(self, key: str | None = None) -> None:
        self._fallback.reset(key)
        if self._redis is None:
            return
        try:
            pattern = (self._prefix + hashlib.sha1(key.encode("utf-8")).hexdigest()[:16] + ":*"
                       if key else self._prefix + "*")
            for k in self._redis.scan_iter(match=pattern, count=200):
                self._redis.delete(k)
        except Exception:  # noqa: BLE001
            pass


def build_limiter() -> SlidingWindowLimiter | RedisSlidingLimiter:
    """按配置选择限流后端；auto 下 Redis 可用即跨实例共享，显式 redis 绝不退回内存。"""
    req = (settings.rate_limit_backend or "auto").lower()
    if req == "redis":
        if not settings.redis_url:
            raise RuntimeError(
                "RATE_LIMIT_BACKEND=redis 明确要求真实 Redis，拒绝退回内存限流；REDIS_URL 未配置"
            )
        return RedisSlidingLimiter(settings.redis_url, settings.rate_limit_qpm,
                                   settings.rate_limit_day, settings.redis_timeout,
                                   strict=True)
    if settings.redis_url and req == "auto":
        lim = RedisSlidingLimiter(settings.redis_url, settings.rate_limit_qpm,
                                  settings.rate_limit_day, settings.redis_timeout)
        if lim.redis_available:
            return lim
    return SlidingWindowLimiter(settings.rate_limit_qpm, settings.rate_limit_day)


_limiter = build_limiter()


def limiter_info() -> dict:
    """给 /health 披露限流真实后端与降级原因。"""
    return {
        "backend": getattr(_limiter, "backend", "memory"),
        "requested": (settings.rate_limit_backend or "auto").lower(),
        "qpm": settings.rate_limit_qpm,
        "per_day": settings.rate_limit_day,
        "degraded_reason": getattr(_limiter, "degraded_reason", ""),
    }


def reset_limiter() -> None:
    _limiter.reset()


def _client_id(request: Request, api_key: str | None) -> str:
    """限流口径：有 key 用 key，无 key 退回 IP。"""
    if api_key:
        return f"key:{api_key}"
    forwarded = request.headers.get("x-forwarded-for", "")
    ip = forwarded.split(",")[0].strip() if forwarded else (request.client.host if request.client else "unknown")
    return f"ip:{ip}"


def guard(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> None:
    """FastAPI 依赖：先鉴权，再限流。任一不过直接抛 HTTPException。"""
    if settings.auth_enabled:
        allowed = {k.strip() for k in settings.api_keys.split(",") if k.strip()}
        if not x_api_key or x_api_key not in allowed:
            log("warning", "鉴权失败", client=_client_id(request, x_api_key))
            raise HTTPException(status_code=401, detail="无效或缺失的 API Key")

    if settings.rate_limit_enabled:
        cid = _client_id(request, x_api_key)
        ok, window = _limiter.check(cid)
        if not ok:
            log("warning", "触发限流", client=cid, window=window)
            raise HTTPException(status_code=429, detail=f"请求过于频繁，请稍后再试（{window}额度已用尽）")
