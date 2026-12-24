"""数据合规（第⑦项）：留存清理、主体删除、PII 扫描与可执行合规自检。

原则：
- 删除/清理只动业务数据，审计事件按更长的审计留存期独立保留；
- 不虚报"合规"：每一条自检都给出实测证据与失败时的修复命令；
- 所有 SQL 走 storage.adapt_sql，SQLite / PostgreSQL 双端一致。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from . import audit
from .config import settings
from .db import get_conn
from .pii import has_pii
from .security import allowed_keys, auth_info

# 业务数据表（按 created_at 清理）；知识库条目是资产，不做自动过期删除
BUSINESS_TABLES = (
    "feedback", "hard_cases", "decisions", "cost_events",
    "human_events", "human_queue", "tickets", "kb_audit",
)
SUBJECT_TABLES = (
    "feedback", "hard_cases", "decisions", "cost_events", "human_queue", "tickets",
)
PII_COLUMNS = (
    ("tickets", "content"),
    ("decisions", "query"),
    ("decisions", "draft_reply"),
    ("feedback", "ai_draft"),
    ("feedback", "human_reply"),
    ("hard_cases", "query"),
    ("human_queue", "note"),
    ("human_events", "detail"),
    ("kb_entries", "content"),
)


def _cutoff(days: int) -> str:
    """SQLite 风格时间表达式，storage.adapt_sql 会转成 PG INTERVAL。"""
    return f"datetime('now', '-{max(1, int(days))} days')"


def retention_info() -> dict:
    return {
        "data_retention_days": settings.data_retention_days,
        "audit_retention_days": settings.audit_retention_days,
        "pii_policy": settings.pii_policy,
        "auto_purge_endpoint": "POST /compliance/purge?dry_run=false",
    }


def purge_expired(dry_run: bool = True) -> dict:
    """按留存期清理过期业务数据与审计数据（dry_run 默认只统计不删除）。"""
    cutoff_data = _cutoff(settings.data_retention_days)
    cutoff_audit = _cutoff(settings.audit_retention_days)
    deleted: dict[str, int] = {}
    with get_conn() as conn:
        for table in BUSINESS_TABLES:
            n = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE created_at < {cutoff_data}"
            ).fetchone()[0]
            deleted[table] = int(n)
            if not dry_run and n:
                conn.execute(f"DELETE FROM {table} WHERE created_at < {cutoff_data}")
        n = conn.execute(
            f"SELECT COUNT(*) FROM audit_events WHERE ts < {cutoff_audit}"
        ).fetchone()[0]
        deleted["audit_events"] = int(n)
        if not dry_run and n:
            conn.execute(f"DELETE FROM audit_events WHERE ts < {cutoff_audit}")
    if not dry_run:
        audit.record_event("system", "compliance.purge", status=200,
                           detail={"dry_run": False, "deleted": deleted})
    return {
        "dry_run": bool(dry_run),
        "data_retention_days": settings.data_retention_days,
        "audit_retention_days": settings.audit_retention_days,
        "deleted": deleted,
        "total": sum(deleted.values()),
    }


def delete_subject(ticket_id: str, actor: str = "system") -> dict:
    """按工单主体删除全部关联业务数据，并留一条不可抵赖的删除审计。"""
    tid = str(ticket_id or "").strip()
    if not tid:
        raise ValueError("ticket_id 不能为空")
    deleted: dict[str, int] = {}
    with get_conn() as conn:
        for table in SUBJECT_TABLES:
            n = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE ticket_id = ?", (tid,)
            ).fetchone()[0]
            deleted[table] = int(n)
            if n:
                conn.execute(f"DELETE FROM {table} WHERE ticket_id = ?", (tid,))
    audit.record_event(actor, "data.delete", target=tid, status=200,
                       detail={"deleted": deleted})
    return {"ticket_id": tid, "deleted": deleted, "total": sum(deleted.values())}


def pii_scan(limit_per_column: int = 5000) -> dict:
    """扫描库内明文 PII，用于验证"脱敏后才落库"这条红线是否守住。"""
    hits: list[dict] = []
    scanned = 0
    truncated = False
    with get_conn() as conn:
        for table, col in PII_COLUMNS:
            try:
                rows = conn.execute(
                    f"SELECT {col} FROM {table} WHERE {col} IS NOT NULL AND {col} != '' LIMIT ?",
                    (limit_per_column + 1,),
                ).fetchall()
            except Exception:  # noqa: BLE001 - 旧库可能缺列，不误报为 PII 命中
                continue
            if len(rows) > limit_per_column:
                truncated = True
                rows = rows[:limit_per_column]
            scanned += len(rows)
            c = sum(1 for (val,) in rows if has_pii(str(val)))
            if c:
                hits.append({"table": table, "column": col, "count": c})
    return {"clean": not hits, "hits": hits, "scanned_cells": scanned,
            "truncated": truncated}


def compliance_check() -> dict:
    """输出可执行自检清单：每一项都有实测证据与失败时的修复动作。"""
    items: list[dict] = []

    def add(cid: str, title: str, ok: bool, detail: str, fix: str = "") -> None:
        items.append({"id": cid, "title": title, "ok": bool(ok),
                      "detail": detail, "fix": fix if not ok else ""})

    a = auth_info()
    add("auth_enabled", "鉴权默认开启", settings.auth_enabled,
        f"auth_enabled={settings.auth_enabled}",
        "在 .env 设 AUTH_ENABLED=1 并重启服务")
    add("api_keys_present", "鉴权白名单非空", a["key_count"] > 0,
        f"有效 key 数={a['key_count']}（仅指纹留痕）",
        "在 .env 设 API_KEYS=<随机 key> 后重启服务；无白名单时服务应拒绝启动")
    add("rate_limit_enabled", "限流开启", settings.rate_limit_enabled,
        f"rate_limit_enabled={settings.rate_limit_enabled}",
        "在 .env 设 RATE_LIMIT_ENABLED=1")
    origins = [o.strip() for o in settings.cors_allow_origins.split(",") if o.strip()]
    add("cors_scoped", "CORS 不默认通配", bool(origins) and "*" not in origins,
        f"allow_origins={origins}",
        "在 .env 设 CORS_ALLOW_ORIGINS 为具体来源，避免使用 *")

    # 审计可写 + 哈希链完整（先写一条自检事件再验链，证明当前确实可写）
    writable = audit.record_event("system", "compliance.selfcheck", status=200,
                                  detail={"auth_enabled": settings.auth_enabled})
    add("audit_writable", "审计可写", writable,
        f"写入 audit_events={'成功' if writable else '失败'}",
        "检查数据库连接与 audit_events 表权限")
    chain = audit.verify_chain()
    add("audit_chain_intact", "审计哈希链完整", chain["ok"],
        f"total={chain['total']} tampered={len(chain['tampered'])} "
        f"chain_breaks={len(chain['chain_breaks'])}",
        "审计记录被篡改或断链，请导出审计并排查数据库权限/人工改表")

    scan = pii_scan()
    add("pii_clean", "库内无明文 PII", scan["clean"],
        f"扫描 {scan['scanned_cells']} 个文本单元格，命中 {len(scan['hits'])} 列"
        + ("（部分截断）" if scan["truncated"] else ""),
        "清理命中列的明文手机号/身份证/银行卡/邮箱；入口已强制 mask_pii")

    add("retention_configured", "留存策略已配置",
        settings.data_retention_days > 0 and settings.audit_retention_days > 0,
        f"业务={settings.data_retention_days} 天，审计={settings.audit_retention_days} 天",
        "在 .env 设 DATA_RETENTION_DAYS / AUDIT_RETENTION_DAYS 为正整数")

    # 第⑤项显式真实后端时，顺带核对没有降级
    if settings.db_backend == "postgres" or settings.cache_backend == "redis":
        from .cache import DRAFT_CACHE
        from .security import limiter_info
        from .storage import storage_info
        st, ck, ca, rl = (storage_info(), storage_info()["checkpointer_info"],
                          DRAFT_CACHE.stats(), limiter_info())
        real = (st["backend"] == "postgres" and ck["backend"] == "postgres"
                and ca["backend"] == "redis" and rl["backend"] == "redis")
        detail = (f"storage={st['backend']} ckpt={ck['backend']} "
                  f"cache={ca['backend']} rl={rl['backend']}")
        add("prod_backends_real", "显式配置下无降级", real, detail,
            "补齐 psycopg/redis 驱动与 compose 实例，显式后端绝不退回 SQLite/内存")

    passed = sum(1 for x in items if x["ok"])
    return {
        "ok": passed == len(items),
        "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "summary": {"passed": passed, "failed": len(items) - passed, "total": len(items)},
        "items": items,
        "retention": retention_info(),
    }
