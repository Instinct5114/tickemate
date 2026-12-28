"""真实登录与 RBAC（生产演进第 1 步）。

凭据只存 PBKDF2-HMAC-SHA256 派生哈希，不存明文密码；浏览器只拿服务端签发的
HttpOnly 会话（内含 user_id / role），审计 actor 落到真实用户而非共享白名单指纹。

AUTH_USERS 格式（逗号分隔多用户）：
    username:role:pbkdf2_sha256$<iter>$<salt_hex>$<hash_hex>
角色权限：
    admin    = read + write + govern（治理写操作：实验/Prompt/合规/KB 发布下架）
    operator = read + write（工单、人工队列、反馈、难例、KB 重建）
    viewer   = read（所有 GET）
程序化调用（X-API-Key / Bearer）保持等价 admin，不破坏 CI / SDK / 验收脚本。
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Any

from .config import settings
from .logging_conf import log

PBKDF2_ITER = 240_000
HASH_PREFIX = "pbkdf2_sha256"
VALID_ROLES = frozenset({"admin", "operator", "viewer"})

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "admin": frozenset({"read", "write", "govern"}),
    "operator": frozenset({"read", "write"}),
    "viewer": frozenset({"read"}),
}

# 治理写操作仅 admin 可执行（其余写操作 operator/admin 均可）
ADMIN_WRITE_PREFIXES = (
    "/kb/publish", "/kb/archive", "/compliance", "/experiments", "/prompts",
    "/session/keys", "/session/kick", "/session/secrets",
)


def _under(path: str, prefixes: tuple[str, ...]) -> bool:
    return any(path == p or path.startswith(p + "/") for p in prefixes)

# 仅用于本地演示的内置账号哈希（明文见 docs/INTERVIEW_DEMO.md）；
# 生产必须通过 AUTH_USERS 覆盖，启动时若仍使用内置账号会打 warning。
DEMO_USERS = (
    "admin:admin:pbkdf2_sha256$240000$95bebb4cc87c263512da3bda908389bb$"
    "9d842ea1453eb468a00499698690ba42581cd7f85f9eadf56114862c001fe6bc",
    "operator:operator:pbkdf2_sha256$240000$0eb1e6ff7c7c3186ba5fb973ad688ff9$"
    "90d1a701af1e49af2f7afe8fbe32de95b999fdbce0545a5284d3c07bbacc3916",
    "viewer:viewer:pbkdf2_sha256$240000$fd665d9a959f75e2c991012f8e54e50f$"
    "ae463b97ea4581c4846d0a83fd1c7863f0b945573ce7b078673b496808b1dbbb",
)


def hash_password(password: str, salt: str | None = None,
                  iterations: int = PBKDF2_ITER) -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                             bytes.fromhex(salt), iterations).hex()
    return f"{HASH_PREFIX}${iterations}${salt}${dk}"


def verify_password(password: str, encoded: str) -> bool:
    """常量时间校验 PBKDF2 哈希；格式非法一律 False。"""
    try:
        prefix, iter_s, salt, digest = encoded.split("$", 3)
        if prefix != HASH_PREFIX:
            return False
        iterations = int(iter_s)
        if iterations < 10_000:
            return False
        got = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                  bytes.fromhex(salt), iterations).hex()
        return hmac.compare_digest(got, digest)
    except Exception:  # noqa: BLE001 - 任何解析异常都视为校验失败
        return False


def _parse_users(raw: str) -> dict[str, dict[str, Any]]:
    users: dict[str, dict[str, Any]] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        parts = item.split(":", 2)
        if len(parts) != 3 or parts[1] not in VALID_ROLES:
            log("warning", "忽略格式非法的 AUTH_USERS 条目", username=parts[0] if parts else "")
            continue
        username, role, encoded = (p.strip() for p in parts)
        if username and encoded.startswith(HASH_PREFIX + "$"):
            users[username] = {"username": username, "role": role, "hash": encoded}
    return users


def _auth_users_raw() -> str:
    from . import secret_provider
    return secret_provider.get("AUTH_USERS", settings.auth_users)


def load_users() -> dict[str, dict[str, Any]]:
    """返回有效用户表；未配置 AUTH_USERS 时使用内置演示账号并告警。"""
    raw = _auth_users_raw()
    if (raw or "").strip():
        return _parse_users(raw)
    log("warning", "AUTH_USERS 未配置，当前使用内置演示账号；生产必须覆盖")
    return _parse_users(",".join(DEMO_USERS))


def using_demo_users() -> bool:
    return not (_auth_users_raw() or "").strip()


def authenticate(username: str, password: str) -> dict[str, Any] | None:
    """校验账号密码；遍历全部条目做哈希比对，避免用户名枚举时序差异。"""
    users = load_users()
    hit = None
    for u in users.values():
        if verify_password(password, u["hash"]) and u["username"] == username:
            hit = u
    return hit


def check_role(role: str, method: str, path: str) -> bool:
    """RBAC：GET 全员可读；任何已登录角色可退出；写按角色；治理写仅 admin。"""
    perms = ROLE_PERMISSIONS.get(role, frozenset())
    if method.upper() == "GET" or path == "/session/logout":
        return "read" in perms
    if "govern" in perms:
        return True
    if "write" not in perms:
        return False
    return not _under(path, ADMIN_WRITE_PREFIXES)
