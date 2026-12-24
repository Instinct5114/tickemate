"""全量审计留痕与哈希链（第⑦项）：谁、何时、对什么、做了什么、结果如何。

设计要点：
- 由 HTTP 中间件统一记录，覆盖所有写操作与敏感读取，无法靠漏挂依赖绕过；
- 只落 API Key 的 SHA-256 指纹与 IP 指纹，绝不落明文密钥/IP/PII；
- 每行 row_hash 由前一行 row_hash 与正文共同计算形成哈希链，
  /compliance/audit-verify 可逐行重算发现篡改或断链；
- 审计写入失败只告警不阻断业务，但合规自检会如实报审计不可写。
"""
from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime, timezone
from typing import Any

from .db import get_conn
from .logging_conf import log
from .pii import mask_pii

SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    actor       TEXT NOT NULL DEFAULT 'anonymous',
    action      TEXT NOT NULL,
    target      TEXT NOT NULL DEFAULT '',
    method      TEXT NOT NULL DEFAULT '',
    path        TEXT NOT NULL DEFAULT '',
    status      INTEGER NOT NULL DEFAULT 0,
    detail      TEXT NOT NULL DEFAULT '',
    ip_hash     TEXT NOT NULL DEFAULT '',
    prev_hash   TEXT NOT NULL DEFAULT '',
    row_hash    TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_events(ts);
CREATE INDEX IF NOT EXISTS idx_audit_actor ON audit_events(actor);
CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_events(action);
"""

POSTGRES_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_events (
    id          BIGSERIAL PRIMARY KEY,
    ts          TEXT NOT NULL DEFAULT NOW()::text,
    actor       TEXT NOT NULL DEFAULT 'anonymous',
    action      TEXT NOT NULL,
    target      TEXT NOT NULL DEFAULT '',
    method      TEXT NOT NULL DEFAULT '',
    path        TEXT NOT NULL DEFAULT '',
    status      INTEGER NOT NULL DEFAULT 0,
    detail      TEXT NOT NULL DEFAULT '',
    ip_hash     TEXT NOT NULL DEFAULT '',
    prev_hash   TEXT NOT NULL DEFAULT '',
    row_hash    TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_events(ts);
CREATE INDEX IF NOT EXISTS idx_audit_actor ON audit_events(actor);
CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_events(action);
"""

_LOCK = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _row_hash(prev_hash: str, ts: str, actor: str, action: str,
              target: str, status: int, detail: str) -> str:
    payload = "|".join((prev_hash, ts, actor, action, target, str(status), detail))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _safe(text: str, limit: int) -> str:
    return mask_pii(str(text or ""))[:limit]


def record_event(
    actor: str,
    action: str,
    *,
    target: str = "",
    method: str = "",
    path: str = "",
    status: int = 0,
    detail: Any = None,
    ip_hash: str = "",
) -> bool:
    """追加一条审计事件并续上哈希链；返回是否写入成功。"""
    ts = _now()
    a = _safe(actor, 64)
    act = _safe(action, 128)
    tgt = _safe(target, 200)
    det = _safe(json.dumps(detail, ensure_ascii=False, default=str)
                if not isinstance(detail, str) else detail, 1000)
    try:
        with _LOCK, get_conn() as conn:
            from .storage import resolve_backend
            if resolve_backend() == "postgres":
                # 多实例并发写审计时，用事务级 advisory lock 串行化取链尾+插入，
                # 否则两个 worker 会拿到同一个 prev_hash 造成断链。
                conn.execute("SELECT pg_advisory_xact_lock(?)", (72419501,))
            row = conn.execute(
                "SELECT row_hash FROM audit_events ORDER BY id DESC LIMIT 1"
            ).fetchone()
            prev = (row[0] if row else "") or ""
            rh = _row_hash(prev, ts, a, act, tgt, status, det)
            conn.execute(
                "INSERT INTO audit_events "
                "(ts, actor, action, target, method, path, status, detail, ip_hash, prev_hash, row_hash) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (ts, a, act, tgt, method, path, int(status), det, ip_hash, prev, rh),
            )
        return True
    except Exception as e:  # noqa: BLE001 - 审计失败不能阻断业务，合规自检会暴露
        log("warning", "审计写入失败", error=str(e), action=act)
        return False


def list_events(limit: int = 100, action: str | None = None,
                actor: str | None = None) -> list[dict]:
    """按时间倒序查询审计事件（供合规调查与自检）。"""
    limit = max(1, min(int(limit), 1000))
    sql = ("SELECT id, ts, actor, action, target, method, path, status, "
           "detail, ip_hash, prev_hash, row_hash FROM audit_events WHERE 1=1")
    params: list[Any] = []
    if action:
        sql += " AND action LIKE ?"
        params.append(f"%{action}%")
    if actor:
        sql += " AND actor = ?"
        params.append(actor)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    keys = ("id", "ts", "actor", "action", "target", "method", "path",
            "status", "detail", "ip_hash", "prev_hash", "row_hash")
    return [dict(zip(keys, r)) for r in rows]


def verify_chain() -> dict:
    """逐行重算哈希链，返回篡改行与断链位置。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, ts, actor, action, target, status, detail, prev_hash, row_hash "
            "FROM audit_events ORDER BY id ASC"
        ).fetchall()
    tampered: list[int] = []
    breaks: list[int] = []
    prev: str | None = None
    head_pruned = False
    for idx, (rid, ts, actor, action, target, status, detail,
              prev_hash, row_hash) in enumerate(rows):
        expected_hash = _row_hash(prev_hash or "", ts, actor, action, target,
                                  int(status), detail or "")
        if row_hash != expected_hash:
            tampered.append(rid)
        if idx == 0:
            # 按审计留存期清理旧行时，链首的 prev_hash 会指向已删行，属预期；
            # 但从第二条起必须严格连贯，任何缺失/改写仍会被判为断链。
            head_pruned = bool(prev_hash)
        elif prev_hash != prev:
            breaks.append(rid)
        prev = row_hash or ""
    return {
        "total": len(rows),
        "tampered": tampered[:20],
        "chain_breaks": breaks[:20],
        "head_pruned": head_pruned,
        "ok": not tampered and not breaks,
    }


def audit_stats() -> dict:
    with get_conn() as conn:
        total = conn.execute("SELECT COUNT(*), MAX(ts) FROM audit_events").fetchone()
        by_action = conn.execute(
            "SELECT action, COUNT(*) FROM audit_events GROUP BY action ORDER BY COUNT(*) DESC LIMIT 20"
        ).fetchall()
    return {
        "total": int(total[0]) if total else 0,
        "last_ts": total[1] if total else None,
        "by_action": {k: int(v) for k, v in (by_action or [])},
    }
