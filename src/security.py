"""接口安全（第⑦项）：API Key 鉴权默认开 + 滑动窗口限流（内存 / Redis 跨实例）。

企业级接口至少要能回答两个问题：谁在调？（鉴权）调多快、调多少？（限流）

设计取舍：
- 鉴权默认开启（AUTH_ENABLED=1），白名单为空时启动即失败，绝不"开着门却以为上锁了"；
  仅 /、/health、/metrics、/docs、/openapi.json、/redoc 公开，其余全局守卫。
- Key 用 hmac.compare_digest 常量时间比对，只落 SHA-256 指纹，不落明文；
  支持 X-API-Key 与 Authorization: Bearer 两种传法。
- 限流默认开启，即便关闭鉴权也能兜住匿名刷量；阈值可用环境变量调。
- RATE_LIMIT_BACKEND=auto|memory|redis：auto 下配了 REDIS_URL 就走 Redis
  ZSET 原子 Lua 脚本，多实例共享同一计数；显式 redis 绝不退回内存。
"""
from __future__ import annotations

import hashlib
import hmac
import threading
import time
import uuid
from collections import defaultdict, deque

from fastapi import Header, HTTPException, Request

from .config import settings
from .logging_conf import log

# 监控抓取、健康检查与演示首页公开；其余所有端点由全局依赖 guard 覆盖
PUBLIC_PATHS = frozenset({
    "/", "/health", "/metrics", "/build", "/docs", "/openapi.json", "/redoc",
    "/session/login",
})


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


def build_limiter(qpm: int | None = None,
                  per_day: int | None = None) -> SlidingWindowLimiter | RedisSlidingLimiter:
    """按配置选择限流后端；auto 下 Redis 可用即跨实例共享，显式 redis 绝不退回内存。"""
    q = settings.rate_limit_qpm if qpm is None else qpm
    d = settings.rate_limit_day if per_day is None else per_day
    req = (settings.rate_limit_backend or "auto").lower()
    if req == "redis":
        if not settings.redis_url:
            raise RuntimeError(
                "RATE_LIMIT_BACKEND=redis 明确要求真实 Redis，拒绝退回内存限流；REDIS_URL 未配置"
            )
        return RedisSlidingLimiter(settings.redis_url, q, d, settings.redis_timeout,
                                   strict=True)
    if settings.redis_url and req == "auto":
        lim = RedisSlidingLimiter(settings.redis_url, q, d, settings.redis_timeout)
        if lim.redis_available:
            return lim
    return SlidingWindowLimiter(q, d)


_limiter = build_limiter()
_read_limiter = build_limiter(settings.rate_limit_read_qpm, settings.rate_limit_read_day)


def limiter_info() -> dict:
    """给 /health 披露限流真实后端与降级原因。"""
    return {
        "backend": getattr(_limiter, "backend", "memory"),
        "requested": (settings.rate_limit_backend or "auto").lower(),
        "qpm": settings.rate_limit_qpm,
        "per_day": settings.rate_limit_day,
        "degraded_reason": getattr(_limiter, "degraded_reason", ""),
        "read_backend": getattr(_read_limiter, "backend", "memory"),
        "read_qpm": settings.rate_limit_read_qpm,
        "read_per_day": settings.rate_limit_read_day,
    }


def reset_limiter() -> None:
    _limiter.reset()
    _read_limiter.reset()


def allowed_keys() -> set[str]:
    """有效白名单：API_KEYS 与 DEMO_API_KEY 合并，空白项剔除；支持外部 KMS 托管。"""
    from . import secret_provider
    raw = (secret_provider.get("API_KEYS", settings.api_keys) + "," +
           secret_provider.get("DEMO_API_KEY", settings.demo_api_key))
    return {k.strip() for k in raw.split(",") if k.strip()}


def key_fingerprint(key: str) -> str:
    """只保留 key 的 SHA-256 前 12 位，用于审计/限流，不落明文。"""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def client_ip_hash(request: Request) -> str:
    """IP 同样只落指纹，避免明文 IP 进入审计日志。"""
    forwarded = (getattr(request, "headers", {}) or {}).get("x-forwarded-for", "")
    ip = forwarded.split(",")[0].strip() if forwarded else (
        request.client.host if getattr(request, "client", None) else "unknown"
    )
    return key_fingerprint(ip)


def validate_auth_config() -> None:
    """启动自检：鉴权开启但白名单为空时拒绝启动；生产还强制独立 SESSION_SECRET。"""
    from . import secret_provider
    from .session_keys import validate_session_keys
    from .gateway import validate_gateway_config
    secret_provider.validate_config()
    validate_gateway_config()
    if settings.auth_enabled and not allowed_keys():
        raise RuntimeError(
            "AUTH_ENABLED=1 但 API_KEYS / DEMO_API_KEY 均为空，拒绝以无白名单状态启动；"
            "请在 .env 设置 API_KEYS=<至少一把足够随机的 key>，"
            "或配置 SECRET_BACKEND=http 由 KMS 提供 API_KEYS"
        )
    validate_session_keys()


def auth_info() -> dict:
    """给 /health 与合规自检披露鉴权真实配置，不泄露 key 内容。"""
    from . import secret_provider
    from .session_keys import info as session_key_info
    keys = session_key_info()
    return {
        "enabled": bool(settings.auth_enabled),
        "key_count": len(allowed_keys()),
        "public_paths": sorted(PUBLIC_PATHS),
        "header": "X-API-Key 或 Authorization: Bearer",
        "session_enabled": bool(settings.session_enabled and settings.auth_enabled),
        "session_cookie": "tickemate_session",
        "login_enabled": bool(settings.login_enabled and settings.auth_enabled),
        "roles": ["admin", "operator", "viewer"],
        "session_key_id": keys["active_kid"],
        "session_key_source": keys["source"],
        "session_key_count": keys["key_count"],
        "session_key_env_managed": keys["env_managed"],
        "secret_provider": secret_provider.info(),
    }


def _client_id(request: Request, api_key: str | None) -> str:
    """限流口径：有 key 用 key 指纹，无 key 退回 IP 指纹，不落明文。"""
    if api_key:
        return f"key:{key_fingerprint(api_key)}"
    return f"ip:{client_ip_hash(request)}"


def _extract_key(request: Request, x_api_key: str | None) -> str | None:
    if x_api_key:
        return x_api_key
    auth = (getattr(request, "headers", {}) or {}).get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None


def _same_origin_write(request: Request) -> bool:
    """会话 Cookie 写请求的同源校验：Origin 与「外部可见 Host」不一致即拒绝（防 CSRF）。

    经可信网关转发后 Host 会被重写为上游地址（如 127.0.0.1:8000），而浏览器
    Origin 仍是 https://127.0.0.1:8443；此时改用网关注入且已通过共享令牌校验的
    X-Forwarded-Host / X-Forwarded-Proto 还原外部来源，避免误判为跨站。
    """
    if request.method.upper() not in {"POST", "PUT", "PATCH", "DELETE"}:
        return True
    headers = getattr(request, "headers", {}) or {}
    origin = headers.get("origin")
    verified = bool(getattr(getattr(request, "state", None), "gateway_verified", False))
    if verified:
        host = (headers.get("x-forwarded-host") or "").split(",")[0].strip()
        proto = (headers.get("x-forwarded-proto") or "").split(",")[0].strip()
        if not origin or not host:
            return False
    else:
        host = headers.get("host")
        proto = ""
        if not origin or not host:
            return True  # 同源浏览器请求通常带 Origin；curl 等程序化调用走 API Key 路径
    from urllib.parse import urlparse
    p = urlparse(origin)
    if proto and p.scheme != proto:
        return False
    return p.netloc == host


def guard(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> None:
    """全局 FastAPI 依赖：公开路径放行，其余先鉴权再限流；actor 供审计中间件使用。

    两条鉴权路径：
    1) 显式 X-API-Key / Bearer：供 CI、SDK、验收脚本等程序化调用；
    2) HttpOnly 会话 Cookie：供演示控制台，浏览器不接触任何明文 API Key。
    """
    from .auth_users import check_role
    from .session import session_from_request, verify_session

    path = getattr(getattr(request, "url", None), "path", "") or ""
    is_public = path in PUBLIC_PATHS
    ak = _extract_key(request, x_api_key)
    actor = f"key:{key_fingerprint(ak)}" if ak else "anonymous"
    session = None
    if hasattr(request, "state"):
        request.state.actor = actor
        request.state.api_key = ak
        request.state.session = None

    if settings.auth_enabled and not is_public:
        allowed = allowed_keys()
        if ak:
            if not any(hmac.compare_digest(ak, k) for k in allowed):
                log("warning", "鉴权失败", actor=actor, path=path)
                raise HTTPException(status_code=401, detail="无效或缺失的 API Key")
        else:
            token = session_from_request(request) if settings.session_enabled else None
            session = verify_session(token) if token else None
            # 开启真实登录后，只有经账号密码签发的用户会话可访问；匿名自动签发会话一律拒绝
            if not session or (settings.login_enabled and not session.get("role")):
                log("warning", "鉴权失败", actor=actor, path=path)
                raise HTTPException(status_code=401, detail="无效或缺失的 API Key")
            if not _same_origin_write(request):
                log("warning", "跨站会话请求被拒绝", actor=actor, path=path)
                raise HTTPException(status_code=403, detail="跨站请求被拒绝")
            actor = str(session.get("actor") or "anonymous")
            if settings.login_enabled and not check_role(str(session.get("role", "")),
                                                         request.method, path):
                log("warning", "RBAC 权限不足", actor=actor, path=path)
                raise HTTPException(status_code=403, detail="当前角色无权执行该操作")
            if hasattr(request, "state"):
                request.state.actor = actor
                request.state.session = session

    if settings.rate_limit_enabled and not is_public:
        method = str(getattr(request, "method", "POST")).upper()
        is_read = method in ("GET", "HEAD", "OPTIONS")
        lim = _read_limiter if is_read else _limiter
        base_id = f"session:{session['sid']}" if session else _client_id(request, ak)
        cid = base_id + (":read" if is_read else ":write")
        ok, window = lim.check(cid)
        if not ok:
            log("warning", "触发限流", actor=actor, path=path, window=window, kind=method)
            kind = "查询" if is_read else "操作"
            raise HTTPException(
                status_code=429,
                detail=f"{kind}过于频繁，请稍后再试（{window}额度已用尽）"
            )
