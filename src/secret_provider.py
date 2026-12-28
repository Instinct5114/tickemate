"""外部密钥托管提供器（生产演进第 5 步）。

问题：SESSION_SECRET / GATEWAY_TOKEN / API_KEYS / AUTH_USERS 等敏感凭据若长期以明文
散落在 .env 与各主机磁盘上，轮换需逐台改文件重启，泄露面与运维成本都高。

设计：
- `SECRET_BACKEND=env`（默认）保持完全向后兼容，直接从环境变量读取；
- `SECRET_BACKEND=http` 从外部 KMS / Vault 拉取，兼容 Vault KV v2
  (`{"data":{"data":{...}}}`)、KV v1 (`{"data":{...}}`) 与扁平 JSON；
- 仅缓存于内存，密钥明文永不落盘、不进日志、不进 /health 与审计；
  对外只披露 URL（脱敏）、托管字段名、缓存版本/年龄与状态；
- TTL 到期自动刷新；`SECRET_KMS_ON_ERROR=fail` 刷新失败即拒绝服务（fail-closed），
  `stale` 沿用最近一次成功缓存并告警；首次拉取失败两种模式都拒绝启动；
- 缓存版本号变化可被密钥环感知，KMS 侧轮换无需重启即可生效。
"""
from __future__ import annotations

import threading
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import requests

from .config import settings
from .logging_conf import log

MAX_RESPONSE_BYTES = 1024 * 1024  # 1 MiB


class SecretUnavailable(RuntimeError):
    """外部密钥源不可用且无可用缓存，或配置不合法。"""


def _mask_url(raw: str) -> str:
    """仅保留 scheme://host/path，去掉 userinfo、query 与 fragment。"""
    if not raw:
        return ""
    try:
        u = urlsplit(raw)
        host = u.hostname or ""
        if u.port:
            host = f"{host}:{u.port}"
        return urlunsplit((u.scheme, host, u.path, "", ""))
    except ValueError:
        return "<invalid-url>"


def _safe_error(exc: Exception) -> str:
    """异常信息脱敏：只留类型与状态码，绝不把 token/响应体带进日志。"""
    if isinstance(exc, SecretUnavailable):
        return str(exc)
    if isinstance(exc, requests.HTTPError):
        resp = exc.response
        return f"HTTP {resp.status_code if resp is not None else '?'}"
    return type(exc).__name__


class SecretProvider:
    """线程安全的外部密钥缓存；只按字段名返回值，调用方负责解析多值。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._fetch_lock = threading.Lock()
        self._session = requests.Session()
        self._session.trust_env = False  # 避免系统代理劫持本机 KMS mock
        self._payload: dict[str, str] | None = None
        self._fetched_at: float = 0.0
        self._version: int = 0
        self._stale: bool = False
        self._last_error: str = ""

    def reset(self) -> None:
        """测试用：清空内存缓存与状态。"""
        with self._lock:
            self._payload = None
            self._fetched_at = 0.0
            self._version = 0
            self._stale = False
            self._last_error = ""

    def managed_keys(self) -> set[str]:
        return {k.strip().upper() for k in settings.secret_kms_keys.split(",") if k.strip()}

    def version(self) -> int:
        """缓存版本号：KMS 轮换刷新后递增，供密钥环自动重载。"""
        with self._lock:
            return self._version

    def validate_config(self) -> None:
        """启动自检：KMS 模式配置不完整/生产不安全时拒绝启动。"""
        backend = (settings.secret_backend or "env").strip().lower()
        if backend not in ("env", "http"):
            raise RuntimeError(
                f"SECRET_BACKEND 只能是 env / http，当前为 {settings.secret_backend!r}"
            )
        if settings.secret_kms_on_error not in ("fail", "stale"):
            raise RuntimeError("SECRET_KMS_ON_ERROR 只能是 fail / stale")
        if int(settings.secret_kms_ttl) < 1 or float(settings.secret_kms_timeout) <= 0:
            raise RuntimeError("SECRET_KMS_TTL 必须 >= 1 且 SECRET_KMS_TIMEOUT > 0")
        if backend != "http":
            return
        url = (settings.secret_kms_url or "").strip()
        if not (url.startswith("http://") or url.startswith("https://")):
            raise RuntimeError("SECRET_BACKEND=http 必须配置合法的 SECRET_KMS_URL")
        prod = (settings.app_env or "dev").strip().lower() in {"prod", "production"}
        host = (urlsplit(url).hostname or "").lower()
        loopback = host in {"127.0.0.1", "localhost", "::1"}
        if prod:
            if not url.startswith("https://") and not loopback:
                raise RuntimeError("生产环境 SECRET_KMS_URL 必须使用 HTTPS")
            if not settings.secret_kms_token:
                raise RuntimeError("生产环境 SECRET_BACKEND=http 必须配置 SECRET_KMS_TOKEN")
        if not self.managed_keys():
            raise RuntimeError("SECRET_BACKEND=http 但 SECRET_KMS_KEYS 为空，无可托管密钥")

    def get(self, name: str, default: str = "") -> str:
        """取一个敏感字段；只有 env 后端且字段在托管清单中才访问 KMS。"""
        key = name.upper()
        if (settings.secret_backend or "env").strip().lower() != "http" or key not in self.managed_keys():
            return default
        return self._fetch().get(key, default)

    def _pull(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if settings.secret_kms_token:
            headers["Authorization"] = "Bearer " + settings.secret_kms_token
        try:
            resp = self._session.get(
                settings.secret_kms_url,
                headers=headers,
                timeout=float(settings.secret_kms_timeout),
                verify=bool(settings.secret_kms_verify_tls),
            )
            resp.raise_for_status()
            if len(resp.content) > MAX_RESPONSE_BYTES:
                raise ValueError("KMS 响应过大")
            body: Any = resp.json()
        except Exception as e:  # noqa: BLE001 - 统一转为脱敏的 SecretUnavailable
            raise SecretUnavailable(f"KMS 拉取失败：{_safe_error(e)}") from e

        # Vault KV v2 / KV v1 / 扁平 JSON 三种常见结构
        if isinstance(body, dict):
            d = body.get("data")
            if isinstance(d, dict) and isinstance(d.get("data"), dict):
                body = d["data"]
            elif isinstance(d, dict):
                body = d
        if not isinstance(body, dict):
            raise SecretUnavailable("KMS 响应不是 JSON 对象")
        result: dict[str, str] = {}
        for k, v in body.items():
            if isinstance(v, (str, int, float)) and str(v).strip():
                result[str(k).upper()] = str(v).strip()
        return result

    def _fetch(self) -> dict[str, str]:
        ttl = max(1, int(settings.secret_kms_ttl))
        now = time.monotonic()
        with self._lock:
            if self._payload is not None and not self._stale and now - self._fetched_at < ttl:
                return self._payload
        with self._fetch_lock:
            with self._lock:
                now = time.monotonic()
                if self._payload is not None and not self._stale and now - self._fetched_at < ttl:
                    return self._payload
            try:
                data = self._pull()
            except Exception as e:  # noqa: BLE001
                with self._lock:
                    self._last_error = _safe_error(e)
                    self._stale = True
                    if self._payload is None or settings.secret_kms_on_error == "fail":
                        raise SecretUnavailable(
                            f"KMS 不可用且策略为 {settings.secret_kms_on_error}：{self._last_error}"
                        ) from e
                    log("warning", "KMS 拉取失败，按 stale 策略沿用最近缓存",
                        error=self._last_error, age=round(now - self._fetched_at, 1))
                    return self._payload or {}
            with self._lock:
                self._payload = data
                self._fetched_at = time.monotonic()
                self._version += 1
                self._stale = False
                self._last_error = ""
                return data

    def refresh(self) -> dict[str, Any]:
        """强制刷新一次并返回脱敏状态；管理员可手动触发，KMS 轮换无需重启。"""
        self.validate_config()
        with self._fetch_lock:
            try:
                data = self._pull()
            except Exception as e:  # noqa: BLE001
                with self._lock:
                    self._last_error = _safe_error(e)
                    self._stale = True
                raise
            with self._lock:
                self._payload = data
                self._fetched_at = time.monotonic()
                self._version += 1
                self._stale = False
                self._last_error = ""
        return self.info()

    def info(self) -> dict[str, Any]:
        """公开状态：只有字段名与元信息，绝不含密钥明文。"""
        backend = (settings.secret_backend or "env").strip().lower()
        with self._lock:
            age = round(time.monotonic() - self._fetched_at, 1) if self._payload is not None else None
            if backend != "http":
                status = "disabled"
            elif self._payload is None:
                status = "unavailable"
            elif self._stale:
                status = "stale"
            else:
                status = "ok"
            return {
                "backend": backend,
                "kms_url": _mask_url(settings.secret_kms_url) if backend == "http" else "",
                "managed_keys": sorted(self.managed_keys()) if backend == "http" else [],
                "cache_ttl_seconds": int(settings.secret_kms_ttl),
                "cache_age_seconds": age,
                "cache_version": self._version,
                "status": status,
                "stale": self._stale,
                "last_error": self._last_error,
            }


_provider = SecretProvider()


def get(name: str, default: str = "") -> str:
    return _provider.get(name, default)


def version() -> int:
    return _provider.version()


def info() -> dict[str, Any]:
    return _provider.info()


def refresh() -> dict[str, Any]:
    return _provider.refresh()


def validate_config() -> None:
    _provider.validate_config()


def reset() -> None:
    _provider.reset()
