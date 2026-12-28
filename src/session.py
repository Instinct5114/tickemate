"""服务端会话（前端零密钥）：浏览器只拿 HttpOnly Cookie，永不接触 API_KEYS。

设计：
- 登录后由服务端签发短期签名令牌并写入 HttpOnly + SameSite=Lax Cookie；
- 令牌为 base64url(payload).base64url(HMAC-SHA256(key, payload))，payload 带 kid，
  签名密钥来自 session_keys（独立 SESSION_SECRET 或密钥文件），与 API_KEYS 彻底解耦；
- 支持服务端吊销（退出登录），写请求由 guard 做同源 Origin 校验防 CSRF；
- 支持密钥轮换：新会话用新 kid 签发，旧会话按宽限期继续验签，到期自然失效；
- 程序化调用仍走 X-API-Key / Authorization: Bearer，两条路径互不干扰。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from typing import Any

from fastapi import Request

from . import session_keys, session_state
from .config import settings
from .logging_conf import log

SESSION_COOKIE = "tickemate_session"


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sign(payload_b64: str, secret: str) -> str:
    return _b64e(hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"),
                          hashlib.sha256).digest())


class SessionManager:
    """签名会话的签发、验签与吊销。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_iat = 0.0

    def _issued_at(self) -> float:
        # 秒级 iat 会让同一秒内的多次登录无法区分先后，并发上限踢错会话；
        # 用浮点时间戳并在单进程内保证严格递增，供 Redis Lua 按登录先后排序。
        with self._lock:
            now = max(time.time(), self._last_iat + 1e-6)
            self._last_iat = now
            return now

    def issue(self, actor: str = "console", enforce_limit: bool = False, **extra: Any) -> str:
        now = self._issued_at()
        kid, secret = session_keys.active_key()
        payload = {
            "sid": secrets.token_hex(12),
            "kid": kid,
            "actor": actor,
            "iat": now,
            "exp": now + int(settings.session_ttl),
        }
        payload.update(extra)
        kicked = session_state.register(payload, enforce_limit)
        if kicked:
            log("info", "并发会话上限触发，已踢掉最早登录的会话",
                actor=actor, kicked=len(kicked),
                max_concurrent=settings.session_max_concurrent)
        p = _b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
        return p + "." + _sign(p, secret)

    def verify(self, token: str | None) -> dict[str, Any] | None:
        if not token or "." not in token:
            return None
        p, sig = token.rsplit(".", 1)
        try:
            payload = json.loads(_b64d(p))
        except Exception:  # noqa: BLE001 - 非法令牌一律视为未鉴权
            return None
        if not isinstance(payload, dict):
            return None
        kid = payload.get("kid")
        secret = session_keys.key_for_kid(kid) if isinstance(kid, str) else None
        if not secret:
            return None
        if not hmac.compare_digest(sig, _sign(p, secret)):
            return None
        sid, exp = payload.get("sid"), payload.get("exp")
        if not isinstance(sid, str) or not isinstance(exp, (int, float)):
            return None
        if exp <= time.time():
            return None
        if not session_state.is_active(sid):
            return None
        return payload

    def revoke(self, token: str | None) -> None:
        info = self.verify(token)
        if info:
            session_state.revoke(info["sid"])


_manager = SessionManager()


def issue_session() -> str:
    """匿名签发（仅非登录模式或测试用）；登录模式走 issue_user_session。"""
    from .security import allowed_keys, key_fingerprint
    keys = sorted(allowed_keys())
    actor = "key:" + key_fingerprint(keys[0]) if keys else "console"
    return _manager.issue(actor=actor)


def issue_user_session(user: dict[str, Any]) -> str:
    """按已认证的登录用户签发带角色声明的会话；审计 actor 落真实用户。"""
    return _manager.issue(actor=f"user:{user['username']}", enforce_limit=True,
                          role=user["role"], auth_via="password")


def verify_session(token: str | None) -> dict[str, Any] | None:
    return _manager.verify(token)


def revoke_session(token: str | None) -> None:
    _manager.revoke(token)


def session_from_request(request: Request) -> str | None:
    return (getattr(request, "cookies", {}) or {}).get(SESSION_COOKIE)


def cookie_kwargs() -> dict[str, Any]:
    """HttpOnly Cookie 属性：JS 读不到，跨站不携带，HTTPS 下可加 Secure。"""
    return {
        "key": SESSION_COOKIE,
        "httponly": True,
        "samesite": "lax",
        "secure": bool(settings.cookie_secure),
        "max_age": int(settings.session_ttl),
        "path": "/",
    }
