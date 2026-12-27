"""服务端会话（前端零密钥）：浏览器只拿 HttpOnly Cookie，永不接触 API_KEYS。

设计：
- GET / 由服务端签发短期签名令牌并写入 HttpOnly + SameSite=Lax Cookie；
- 令牌为 base64url(payload).base64url(HMAC-SHA256(secret, payload))，
  secret 优先取 SESSION_SECRET，未配置时从服务端白名单派生（避免新增必填项）；
- 支持服务端吊销（退出登录），写请求由 guard 做同源 Origin 校验防 CSRF；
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

from .config import settings
from .security import allowed_keys, key_fingerprint

SESSION_COOKIE = "tickemate_session"


def _secret() -> bytes:
    explicit = (settings.session_secret or "").strip()
    if explicit:
        return explicit.encode("utf-8")
    seed = "|".join(sorted(allowed_keys())) or "tickemate-dev-session"
    return hashlib.sha256(("tickemate-session:" + seed).encode("utf-8")).digest()


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sign(payload_b64: str) -> str:
    return _b64e(hmac.new(_secret(), payload_b64.encode("ascii"), hashlib.sha256).digest())


class SessionManager:
    """签名会话的签发、验签与吊销。"""

    def __init__(self) -> None:
        self._revoked: set[str] = set()
        self._lock = threading.Lock()

    def issue(self, actor: str = "console") -> str:
        now = int(time.time())
        payload = {
            "sid": secrets.token_hex(12),
            "actor": actor,
            "iat": now,
            "exp": now + int(settings.session_ttl),
        }
        p = _b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
        return p + "." + _sign(p)

    def verify(self, token: str | None) -> dict[str, Any] | None:
        if not token or "." not in token:
            return None
        p, sig = token.rsplit(".", 1)
        if not hmac.compare_digest(sig, _sign(p)):
            return None
        try:
            payload = json.loads(_b64d(p))
        except Exception:  # noqa: BLE001 - 非法令牌一律视为未鉴权
            return None
        sid, exp = payload.get("sid"), payload.get("exp")
        if not isinstance(sid, str) or not isinstance(exp, (int, float)):
            return None
        if exp <= time.time():
            return None
        with self._lock:
            if sid in self._revoked:
                return None
        return payload

    def revoke(self, token: str | None) -> None:
        info = self.verify(token)
        if info:
            with self._lock:
                self._revoked.add(info["sid"])


_manager = SessionManager()


def issue_session() -> str:
    keys = sorted(allowed_keys())
    actor = "key:" + key_fingerprint(keys[0]) if keys else "console"
    return _manager.issue(actor=actor)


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
