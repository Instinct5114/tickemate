"""会话签名密钥管理（生产演进第 2 步）：独立 SESSION_SECRET + 轮换，与 API_KEYS 彻底解耦。

设计要点：
- 签名/验签密钥只来自 `SESSION_SECRET`（环境变量，可逗号分隔多值）或密钥文件，
  **绝不再从 API_KEYS 派生** —— 轮换门禁口令不会把在线会话全部踢掉，反之亦然；
- `SESSION_SECRET` 多值：第一个为 active（签发），其余仅用于验签，支持配置驱动的平滑轮换；
- 未显式配置时自动生成 32 字节随机密钥并落盘（权限 0600），重启不失效；
- `APP_ENV=prod` 或 `SESSION_SECRET_REQUIRED=1` 时强制显式配置且强度校验，缺失/弱口令拒绝启动；
- 运行期轮换（文件托管模式）：新密钥立即签发，旧密钥按 `SESSION_ROTATE_GRACE` 秒继续验签；
- 令牌携带 kid，可精确定位签发密钥；对外只暴露 kid 与元信息，永不返回密钥明文。
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from .config import settings
from .logging_conf import log
from . import secret_provider

WEAK_SECRETS = frozenset({
    "", "secret", "changeme", "change-me", "change-me-in-prod",
    "session-secret", "tickemate", "password", "123456", "default",
})


class EnvManagedSecret(RuntimeError):
    """显式配置了 SESSION_SECRET 时，运行期轮换交由配置变更 + 重启完成。"""


def kid_of(secret: str) -> str:
    """密钥标识：SHA-256 前 12 位，可公开（不可反推密钥）。"""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:12]


def parse_env_secrets(raw: str) -> list[str]:
    """SESSION_SECRET 支持逗号分隔多值：第一个签发，其余仅验签（平滑轮换）。"""
    return [s.strip() for s in (raw or "").split(",") if s.strip()]


def kid_of_token(token: str | None) -> str:
    """从令牌未验签的 payload 里读 kid（仅用于定位密钥/排查），不校验签名。"""
    import base64
    if not token or "." not in token:
        return ""
    p = token.rsplit(".", 1)[0]
    try:
        data = json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))
    except Exception:  # noqa: BLE001
        return ""
    kid = data.get("kid") if isinstance(data, dict) else ""
    return kid if isinstance(kid, str) else ""


get_kid = kid_of_token


class Keyring:
    """文件 + 环境变量两源密钥环；线程安全，配置变化自动重载。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sig: tuple[str, str, int, int, int] | None = None
        self._entries: list[dict[str, Any]] = []
        self._env_secrets: list[str] = []
        self._active_kid = ""
        self._source = "file"

    # ---------------- 加载与持久化 ----------------
    def _signature(self) -> tuple[str, str, int, int, int]:
        # 带上密钥文件的 mtime/size：多实例共享同一文件时，A 轮换落盘后
        # B 能在下一次访问自动重载，不会继续用缓存的旧 active 签发。
        # 带上 KMS 缓存版本号：外部密钥源轮换刷新后无需重启即重载密钥环；
        # 签名只含哈希/版本号，绝不把密钥明文放进元信息。
        st = None
        try:
            st = Path(settings.session_key_file).stat()
        except OSError:
            pass
        if (settings.secret_backend or "env").strip().lower() == "http":
            source_sig = f"kms:{secret_provider.version()}"
        else:
            source_sig = "env:" + hashlib.sha256(
                (settings.session_secret or "").encode("utf-8")
            ).hexdigest()[:16]
        return (
            source_sig,
            settings.session_key_file or "",
            int(settings.session_rotate_grace),
            st.st_mtime_ns if st else 0,
            st.st_size if st else 0,
        )

    def reset(self) -> None:
        """测试用：丢弃内存缓存，下次访问重新按当前配置加载。"""
        with self._lock:
            self._sig = None
            self._entries = []
            self._env_secrets = []
            self._active_kid = ""
            self._source = "file"

    def _read_file(self, path: Path) -> list[dict[str, Any]]:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except Exception as e:  # noqa: BLE001 - 文件损坏时按空处理并告警，不静默当成正常
            log("warning", "会话密钥文件读取失败，将重新生成密钥", path=str(path),
                error=type(e).__name__)
            return []
        keys = raw.get("keys") if isinstance(raw, dict) else []
        return [e for e in keys if isinstance(e, dict) and e.get("kid") and e.get("secret")]

    def _save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "active_kid": self._active_kid, "keys": self._entries}
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
        self._sig = self._signature()

    def _prune(self, entries: list[dict[str, Any]], now: int | None = None) -> list[dict[str, Any]]:
        """丢掉宽限期已过的 retired 密钥（active 永远保留）。"""
        now = int(now or time.time())
        kept: list[dict[str, Any]] = []
        for e in entries:
            if e.get("status") == "active":
                kept.append(e)
                continue
            grace = int(e.get("grace_seconds") or 0)
            retired_at = int(e.get("retired_at") or 0)
            if grace > 0 and retired_at + grace > now:
                kept.append(e)
        return kept

    def _load(self) -> None:
        self._env_secrets = parse_env_secrets(
            secret_provider.get("SESSION_SECRET", settings.session_secret)
        )
        path = Path(settings.session_key_file)
        entries = self._prune(self._read_file(path))
        now = int(time.time())

        if self._env_secrets:
            self._active_kid = kid_of(self._env_secrets[0])
            self._source = ("kms" if (settings.secret_backend or "env").strip().lower() == "http"
                            else "env")
            self._entries = entries
            return

        active = [e for e in entries if e.get("status") == "active"]
        if not active:
            secret = secrets.token_hex(32)
            for e in entries:  # 理论上不该有多个 active，稳妥起见全部降级
                if e.get("status") == "active":
                    e["status"] = "retired"
                    e["retired_at"] = now
                    e["grace_seconds"] = 0
            entries = self._prune(entries, now)
            entries.append({
                "kid": kid_of(secret), "secret": secret, "created_at": now,
                "source": "generated", "status": "active",
                "retired_at": None, "grace_seconds": 0,
            })
            self._entries = entries
            self._active_kid = kid_of(secret)
            self._source = "generated"
            self._save(path)
            log("info", "已生成会话签名密钥并落盘", kid=self._active_kid, path=str(path))
            return

        self._entries = entries
        self._active_kid = active[0]["kid"]
        self._source = active[0].get("source", "file")

    def _ensure(self) -> None:
        sig = self._signature()
        with self._lock:
            if sig != self._sig:
                self._load()
                # _load() 可能生成密钥落盘或触发 KMS 首次刷新，重算签名避免二次重载
                self._sig = self._signature()
                return
            # 宽限期到期即时生效：不依赖进程重启或下一次轮换。
            # 每次访问都按当前时间清掉过期 retired 密钥，并同步落盘，
            # 否则旧会话在宽限期过后仍能验签（等于轮换形同虚设）。
            pruned = self._prune(self._entries)
            if len(pruned) != len(self._entries):
                removed = len(self._entries) - len(pruned)
                self._entries = pruned
                if not self._env_secrets:
                    self._save(Path(settings.session_key_file))
                log("info", "会话密钥宽限期到期，已清理过期验签密钥", removed=removed)

    # ---------------- 对外能力 ----------------
    def active(self) -> tuple[str, str]:
        """当前签发密钥 (kid, secret)。"""
        self._ensure()
        with self._lock:
            if self._env_secrets:
                return self._active_kid, self._env_secrets[0]
            for e in self._entries:
                if e.get("kid") == self._active_kid:
                    return e["kid"], e["secret"]
            raise RuntimeError("会话密钥环无可用 active 密钥")

    def key_for(self, kid: str) -> str | None:
        """按 kid 取验签密钥：覆盖 active、宽限期内 retired 与 env 历史值。"""
        if not kid:
            return None
        self._ensure()
        with self._lock:
            for s in self._env_secrets:
                if kid_of(s) == kid:
                    return s
            for e in self._entries:
                if e.get("kid") == kid:
                    return e["secret"]
            return None

    def rotate(self, grace_seconds: int | None = None) -> dict[str, Any]:
        """运行期轮换：生成新 active，旧密钥按宽限期继续验签。"""
        self._ensure()
        with self._lock:
            if self._env_secrets:
                if (settings.secret_backend or "env").strip().lower() == "http":
                    raise EnvManagedSecret(
                        "SESSION_SECRET 由外部 KMS 托管，运行期轮换不可直接落盘；"
                        "请在 KMS 侧轮换（新值在前、旧值在后以平滑过渡），"
                        "再调用 POST /session/secrets/refresh 或等待 SECRET_KMS_TTL 自动刷新"
                    )
                raise EnvManagedSecret(
                    "SESSION_SECRET 由环境变量托管，运行期轮换不可持久化；"
                    "请用 scripts/rotate_session_secret.py 生成新值并更新 SESSION_SECRET（旧值保留在后位）后重启"
                )
            now = int(time.time())
            grace = int(settings.session_rotate_grace if grace_seconds is None else grace_seconds)
            grace = max(0, grace)
            for e in self._entries:
                if e.get("status") == "active":
                    e["status"] = "retired"
                    e["retired_at"] = now
                    e["grace_seconds"] = grace
            new_secret = secrets.token_hex(32)
            self._entries.append({
                "kid": kid_of(new_secret), "secret": new_secret, "created_at": now,
                "source": "rotated", "status": "active",
                "retired_at": None, "grace_seconds": grace,
            })
            self._entries = self._prune(self._entries, now)
            self._active_kid = kid_of(new_secret)
            self._source = "rotated"
            self._save(Path(settings.session_key_file))
            return {
                "rotated": True,
                "new_kid": self._active_kid,
                "grace_seconds": grace,
                "retired_kids": [e["kid"] for e in self._entries if e.get("status") == "retired"],
            }

    def info(self) -> dict[str, Any]:
        """公开元信息：只有 kid / 状态 / 时间，绝不含密钥明文。"""
        self._ensure()
        with self._lock:
            rows: list[dict[str, Any]] = []
            seen: set[str] = set()
            for s in self._env_secrets:
                k = kid_of(s)
                if k in seen:
                    continue
                seen.add(k)
                rows.append({
                    "kid": k, "source": self._source,
                    "status": "active" if k == self._active_kid else "retired",
                    "created_at": None, "retired_at": None, "expires_at": None,
                })
            for e in self._entries:
                k = e["kid"]
                if k in seen:
                    continue
                seen.add(k)
                expires_at = None
                if e.get("status") == "retired" and e.get("grace_seconds"):
                    expires_at = int(e.get("retired_at") or 0) + int(e["grace_seconds"])
                rows.append({
                    "kid": k, "source": e.get("source", "file"),
                    "status": "active" if k == self._active_kid else "retired",
                    "created_at": e.get("created_at"), "retired_at": e.get("retired_at"),
                    "expires_at": expires_at,
                })
            return {
                "active_kid": self._active_kid,
                "source": self._source,
                "env_managed": bool(self._env_secrets),
                "key_count": len(rows),
                "rotate_grace_seconds": int(settings.session_rotate_grace),
                "key_file": str(settings.session_key_file) if not self._env_secrets else None,
                "keys": rows,
            }


_keyring = Keyring()


def active_key() -> tuple[str, str]:
    return _keyring.active()


def key_for_kid(kid: str) -> str | None:
    return _keyring.key_for(kid)


def rotate(grace_seconds: int | None = None) -> dict[str, Any]:
    return _keyring.rotate(grace_seconds)


def info() -> dict[str, Any]:
    return _keyring.info()


def reset() -> None:
    _keyring.reset()


def validate_session_keys() -> None:
    """启动自检：生产必须显式配置高强度且与 API_KEYS 独立的 SESSION_SECRET。"""
    if not (settings.auth_enabled and settings.session_enabled):
        return
    values = parse_env_secrets(secret_provider.get("SESSION_SECRET", settings.session_secret))
    prod = (settings.app_env or "dev").strip().lower() in {"prod", "production"} \
        or bool(settings.session_secret_required)
    gate_keys = parse_env_secrets(secret_provider.get("API_KEYS", settings.api_keys))
    if prod:
        if not values:
            raise RuntimeError(
                "生产环境（APP_ENV=prod / SESSION_SECRET_REQUIRED=1）必须显式配置 SESSION_SECRET"
                "（或在 SECRET_BACKEND=http 下由 KMS 提供）：与 API_KEYS 独立的 32+ 字符随机值，"
                "生成方式 python scripts/rotate_session_secret.py"
            )
        for v in values:
            if len(v) < 32:
                raise RuntimeError(
                    f"SESSION_SECRET 强度不足（长度 {len(v)} < 32），拒绝启动；"
                    "请用 python scripts/rotate_session_secret.py 生成"
                )
    for v in values:
        if v.lower() in WEAK_SECRETS:
            raise RuntimeError("SESSION_SECRET 为弱口令，拒绝启动；必须是独立随机值")
        if v in gate_keys:
            raise RuntimeError(
                "SESSION_SECRET 不得复用 API_KEYS 中的门禁口令（两者必须解耦，轮换互不影响）"
            )
    if values and len(values[0]) < 16:
        log("warning", "SESSION_SECRET 偏短，生产建议至少 32 字符随机值", length=len(values[0]))
