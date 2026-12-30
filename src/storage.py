"""存储后端分级（第⑤项）：SQLite 单机默认，PostgreSQL 生产可选。

为什么不直接把 SQLite 换掉：
- SQLite 单机文件锁，多 uvicorn worker / 多实例部署会写冲突，WAL+busy_timeout 只是单机缓解；
- 但零依赖、单文件、CI 秒起，是演示与开发最省心的默认。
所以这里做**接口隔离 + 方言适配**：业务代码仍然只调 get_conn()，
默认走 SQLite；配了 DATABASE_URL 且装了 psycopg 才切 PostgreSQL。

关键设计：
1. `adapt_sql` 把业务层统一的 `?` 占位符与 SQLite 语法转成 PG 方言，
   所有参数仍走 DB-API 绑定（防 SQL 注入），不做字符串拼接；
2. `_PgCursor/_PgRow` 抹平 `row["col"]`、`dict(row)`、`lastrowid` 差异，
   让 db.py / kb_registry.py / human_loop.py 无需为两种库各写一套 SQL；
3. `storage_info()` 在 /health 如实披露真实后端与降级原因——不虚报"已连 PG"。
"""
from __future__ import annotations

import re
from datetime import date, datetime
from contextlib import contextmanager
from typing import Any, Iterator, Optional

from .chat_feedback import POSTGRES_SCHEMA as _CHAT_FEEDBACK_PG_SCHEMA
from .config import settings
from .logging_conf import log

# ------------------------------------------------------------------ SQL 方言适配

_OR_IGNORE = re.compile(
    r"^(\s*INSERT\s+OR\s+IGNORE\s+INTO\s+[\w.\"]+(?:\s*\([^)]*\))?\s+VALUES\s*\(.*\))",
    re.IGNORECASE | re.DOTALL,
)
_OR_REPLACE = re.compile(
    r"^\s*INSERT\s+OR\s+REPLACE\s+INTO\s+([\w.\"]+)\s*\(([^)]+)\)\s*(VALUES\s*\(.*\))",
    re.IGNORECASE | re.DOTALL,
)
_SQLITE_NOW = re.compile(r"datetime\(\s*'now'\s*,\s*'(-\d+)\s+days'\s*\)", re.IGNORECASE)
_SQLITE_NOW_PARAM = re.compile(r"datetime\(\s*'now'\s*,\s*\?\s*\)", re.IGNORECASE)
_PRAGMA = re.compile(r"^\s*PRAGMA\b", re.IGNORECASE)
# 只有带 BIGSERIAL id 的表才能 RETURNING id；tickets/customers/orders 主键是业务 ID
_ID_TABLES = frozenset({
    "feedback", "decisions", "hard_cases", "kb_entries", "kb_audit",
    "human_queue", "human_events", "audit_events", "experiments",
    "chat_feedback", "prompt_versions", "prompt_activation_log",
})


def _replace_placeholders(sql: str) -> str:
    """把 `?` 换成 `%s`，但跳过单引号字符串字面量里的问号。"""
    out: list[str] = []
    in_str = False
    i = 0
    while i < len(sql):
        ch = sql[i]
        if ch == "'":
            in_str = not in_str
            out.append(ch)
        elif ch == "?" and not in_str:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def adapt_sql(sql: str, returning_id: bool = True) -> str:
    """SQLite 风格 SQL → PostgreSQL 风格（仅用于 postgres 后端）。"""
    s = sql.strip()
    if _PRAGMA.match(s):
        return ""  # PG 没有 PRAGMA；journal_mode / busy_timeout 由连接串与连接池负责
    def _replace_into(m: re.Match) -> str:
        table, cols, values = m.group(1), m.group(2), m.group(3)
        col_list = [c.strip().strip('"') for c in cols.split(",")]
        pk = col_list[0]  # 本项目的 REPLACE 目标均为首列主键（tickets.ticket_id）
        if len(col_list) < 2:
            return f"INSERT INTO {table} ({cols}) {values} ON CONFLICT DO NOTHING"
        updates = ", ".join(f"{c}=EXCLUDED.{c}" for c in col_list[1:])
        return (f"INSERT INTO {table} ({cols}) {values} "
                f"ON CONFLICT ({pk}) DO UPDATE SET {updates}")

    s = _OR_REPLACE.sub(_replace_into, s, count=1)
    # group(1) 已含 INTO，只去掉 "OR IGNORE"；补 INTO 会生成 "INSERT INTO INTO"
    s = _OR_IGNORE.sub(lambda m: m.group(1).replace("INSERT OR IGNORE", "INSERT")
                       + " ON CONFLICT DO NOTHING", s, count=1)
    s = _SQLITE_NOW.sub(lambda m: "NOW() - INTERVAL '%s days'" % m.group(1).lstrip("-"), s)
    s = _SQLITE_NOW_PARAM.sub("NOW() + CAST(? AS INTERVAL)", s)
    s = _replace_placeholders(s)
    # 业务 INSERT 都要拿自增 id；PG 需要 RETURNING id 才能等价 sqlite3.lastrowid。
    # executemany 不支持 RETURNING，调用方需显式关掉。
    m_ins = re.match(r"^\s*INSERT\s+INTO\s+([\w.\"]+)", s, re.IGNORECASE)
    if returning_id and m_ins and m_ins.group(1).strip('"').split(".")[-1] in _ID_TABLES \
       and "VALUES" in s.upper() and "RETURNING" not in s.upper():
        s = s.rstrip().rstrip(";") + " RETURNING id"
    return s


# ------------------------------------------------------------------ PG DDL

POSTGRES_SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id     TEXT PRIMARY KEY, customer_id TEXT, status TEXT,
    last_trace   TEXT, signed INTEGER DEFAULT 0, amount REAL DEFAULT 0, shipped_at TEXT
);
CREATE TABLE IF NOT EXISTS customers (
    customer_id  TEXT PRIMARY KEY, level TEXT, ticket_count INTEGER DEFAULT 0, vip INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tickets (
    ticket_id    TEXT PRIMARY KEY, category TEXT, content TEXT,
    confidence   REAL, need_human INTEGER DEFAULT 0,
    created_at   TIMESTAMPTZ DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS feedback (
    id           BIGSERIAL PRIMARY KEY, ticket_id TEXT, ai_draft TEXT, human_reply TEXT,
    category     TEXT, adopted INTEGER DEFAULT 1,
    created_at   TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE feedback ADD COLUMN IF NOT EXISTS adopted INTEGER DEFAULT 1;
ALTER TABLE feedback ADD COLUMN IF NOT EXISTS decision_id INTEGER;
ALTER TABLE feedback ADD COLUMN IF NOT EXISTS query TEXT;
ALTER TABLE feedback ADD COLUMN IF NOT EXISTS edit_ratio REAL DEFAULT 0;

CREATE TABLE IF NOT EXISTS decisions (
    id           BIGSERIAL PRIMARY KEY, ticket_id TEXT, query TEXT, category TEXT,
    confidence   REAL, assigned_expert TEXT, kb_sources TEXT, draft_reply TEXT,
    need_human   INTEGER DEFAULT 0, handoff_reason TEXT, handoff_reason_code TEXT,
    model TEXT, git_sha TEXT, prompt_version TEXT,
    cost_tier TEXT, cost_tokens INTEGER DEFAULT 0, cost_cny REAL DEFAULT 0,
    experiment_name TEXT, variant TEXT,
    created_at   TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE decisions ADD COLUMN IF NOT EXISTS handoff_reason_code TEXT;
ALTER TABLE decisions ADD COLUMN IF NOT EXISTS cost_tier TEXT;
ALTER TABLE decisions ADD COLUMN IF NOT EXISTS cost_tokens INTEGER DEFAULT 0;
ALTER TABLE decisions ADD COLUMN IF NOT EXISTS cost_cny REAL DEFAULT 0;
ALTER TABLE decisions ADD COLUMN IF NOT EXISTS experiment_name TEXT;
ALTER TABLE decisions ADD COLUMN IF NOT EXISTS variant TEXT;
ALTER TABLE decisions ADD COLUMN IF NOT EXISTS customer_id TEXT;
ALTER TABLE decisions ADD COLUMN IF NOT EXISTS order_id TEXT;
ALTER TABLE decisions ADD COLUMN IF NOT EXISTS history_json TEXT;
CREATE INDEX IF NOT EXISTS idx_decisions_query ON decisions(query);
CREATE INDEX IF NOT EXISTS idx_decisions_sha ON decisions(git_sha);
CREATE INDEX IF NOT EXISTS idx_decisions_time ON decisions(created_at);

CREATE TABLE IF NOT EXISTS hard_cases (
    id           BIGSERIAL PRIMARY KEY, query TEXT NOT NULL, source TEXT, category TEXT,
    reason TEXT, ticket_id TEXT, decision_id INTEGER, resolved INTEGER DEFAULT 0,
    created_at   TIMESTAMPTZ DEFAULT NOW()
);
ALTER TABLE hard_cases ADD COLUMN IF NOT EXISTS thread_id TEXT;
ALTER TABLE hard_cases ADD COLUMN IF NOT EXISTS human_reply TEXT;
ALTER TABLE hard_cases ADD COLUMN IF NOT EXISTS ai_draft TEXT;
ALTER TABLE hard_cases ADD COLUMN IF NOT EXISTS prompt_version TEXT;
ALTER TABLE hard_cases ADD COLUMN IF NOT EXISTS resolved_by TEXT;
ALTER TABLE hard_cases ADD COLUMN IF NOT EXISTS resolved_at TEXT;
ALTER TABLE hard_cases ADD COLUMN IF NOT EXISTS resolved_note TEXT;
ALTER TABLE hard_cases ADD COLUMN IF NOT EXISTS last_check_at TEXT;
ALTER TABLE hard_cases ADD COLUMN IF NOT EXISTS last_check_env TEXT;
ALTER TABLE hard_cases ADD COLUMN IF NOT EXISTS last_check_result TEXT;
CREATE INDEX IF NOT EXISTS idx_hard_cases_resolved ON hard_cases(resolved);

CREATE TABLE IF NOT EXISTS cost_events (
    id BIGSERIAL PRIMARY KEY, decision_id INTEGER, ticket_id TEXT, tier TEXT,
    route_reasons TEXT, stage TEXT, model TEXT,
    prompt_tokens INTEGER DEFAULT 0, completion_tokens INTEGER DEFAULT 0,
    estimated_cost_cny REAL DEFAULT 0, priced INTEGER DEFAULT 1,
    created_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_cost_events_decision ON cost_events(decision_id);
CREATE INDEX IF NOT EXISTS idx_cost_events_tier ON cost_events(tier);
CREATE INDEX IF NOT EXISTS idx_cost_events_time ON cost_events(created_at);

CREATE TABLE IF NOT EXISTS kb_entries (
    id           BIGSERIAL PRIMARY KEY, source TEXT NOT NULL UNIQUE,
    topic TEXT NOT NULL DEFAULT '', version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'draft', priority INTEGER NOT NULL DEFAULT 0,
    effective_from TEXT, effective_to TEXT,
    content_hash TEXT NOT NULL DEFAULT '', change_note TEXT NOT NULL DEFAULT '',
    reviewed_by TEXT NOT NULL DEFAULT '', reviewed_at TEXT,
    created_at TIMESTAMPTZ DEFAULT NOW(), updated_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_kb_entries_topic ON kb_entries(topic);
CREATE INDEX IF NOT EXISTS idx_kb_entries_status ON kb_entries(status);
CREATE TABLE IF NOT EXISTS kb_audit (
    id          BIGSERIAL PRIMARY KEY, source TEXT NOT NULL, action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '', actor TEXT NOT NULL DEFAULT '',
    created_at  TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_kb_audit_source ON kb_audit(source);

CREATE TABLE IF NOT EXISTS human_queue (
    id           BIGSERIAL PRIMARY KEY, decision_id INTEGER, ticket_id TEXT NOT NULL,
    query TEXT, category TEXT, reason_code TEXT NOT NULL, reason TEXT,
    evidence TEXT, ai_draft TEXT, status TEXT NOT NULL DEFAULT 'pending',
    assignee TEXT, note TEXT, resolution TEXT, adopted INTEGER DEFAULT 1,
    feedback_id INTEGER, hard_case_id INTEGER, sla_minutes INTEGER DEFAULT 120,
    created_at TIMESTAMPTZ DEFAULT NOW(), claimed_at TIMESTAMPTZ,
    resolved_at TIMESTAMPTZ, updated_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_hq_decision ON human_queue(decision_id)
    WHERE decision_id IS NOT NULL AND decision_id > 0;
CREATE INDEX IF NOT EXISTS idx_hq_status ON human_queue(status, created_at);
CREATE TABLE IF NOT EXISTS human_events (
    id         BIGSERIAL PRIMARY KEY, queue_id INTEGER NOT NULL, action TEXT NOT NULL,
    actor TEXT, detail TEXT, created_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_he_queue ON human_events(queue_id, id);

CREATE TABLE IF NOT EXISTS audit_events (
    id          BIGSERIAL PRIMARY KEY, ts TIMESTAMPTZ DEFAULT NOW(),
    actor       TEXT NOT NULL DEFAULT 'anonymous', action TEXT NOT NULL,
    target      TEXT NOT NULL DEFAULT '', method TEXT NOT NULL DEFAULT '',
    path        TEXT NOT NULL DEFAULT '', status INTEGER NOT NULL DEFAULT 0,
    detail      TEXT NOT NULL DEFAULT '', ip_hash TEXT NOT NULL DEFAULT '',
    prev_hash   TEXT NOT NULL DEFAULT '', row_hash TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_events(ts);
CREATE INDEX IF NOT EXISTS idx_audit_actor ON audit_events(actor);
CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_events(action);

CREATE TABLE IF NOT EXISTS experiments (
    id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'draft', traffic_pct INTEGER NOT NULL DEFAULT 0,
    variants TEXT NOT NULL DEFAULT '[]', primary_metric TEXT NOT NULL DEFAULT 'adopted_rate',
    guardrails TEXT NOT NULL DEFAULT '{}', baseline_variant TEXT NOT NULL DEFAULT 'control',
    rollback_reason TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ DEFAULT NOW(), updated_at TIMESTAMPTZ DEFAULT NOW(),
    rolled_back_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_experiments_status ON experiments(status);

CREATE TABLE IF NOT EXISTS prompt_versions (
    id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL, version TEXT NOT NULL,
    content TEXT NOT NULL, content_sha256 TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft', changelog TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '', created_at TIMESTAMPTZ DEFAULT NOW(),
    activated_at TEXT NOT NULL DEFAULT '',
    UNIQUE(name, version)
);
CREATE INDEX IF NOT EXISTS idx_prompt_versions_status ON prompt_versions(status);

CREATE TABLE IF NOT EXISTS prompt_activation_log (
    id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL, version TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '', activated_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_prompt_activation_name ON prompt_activation_log(name, id);
"""

POSTGRES_SCHEMA += _CHAT_FEEDBACK_PG_SCHEMA


# ------------------------------------------------------------------ DB-API 兼容包装

def _norm_pg_value(v: Any) -> Any:
    """PG 的 TIMESTAMPTZ/DATE 返回 datetime 对象，统一成 SQLite 风格字符串。

    否则业务层对 created_at 做切片/字符串排序时会 TypeError（datetime vs str）。
    """
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, date):
        return v.strftime("%Y-%m-%d")
    return v


class _PgRow:
    """让 psycopg 行支持 sqlite3.Row 的 `row["col"]` 与 `dict(row)`。"""

    def __init__(self, columns: list[str], values: tuple):
        values = tuple(_norm_pg_value(v) for v in values)
        self._map = dict(zip(columns, values))
        self._values = values

    def __getitem__(self, key: Any):
        if isinstance(key, int):
            return self._values[key]
        return self._map[key]

    def get(self, key: str, default: Any = None):
        return self._map.get(key, default)

    def keys(self):
        return self._map.keys()

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def __repr__(self):
        return f"_PgRow({self._map!r})"


class _PgCursor:
    def __init__(self, cur: Any):
        self._cur = cur
        self._lastrowid: Optional[int] = None
        self.rowcount = -1

    def execute(self, sql: str, params: Any = None) -> _PgCursor:
        adapted = adapt_sql(sql)
        if not adapted:
            self.rowcount = 0
            return self
        self._cur.execute(adapted, params)
        self.rowcount = self._cur.rowcount
        if "RETURNING ID" in adapted.upper():
            row = self._cur.fetchone()
            self._lastrowid = int(row[0]) if row else None
        return self

    def executemany(self, sql: str, seq: Any) -> _PgCursor:
        adapted = adapt_sql(sql, returning_id=False)
        if adapted:
            self._cur.executemany(adapted, seq)
            self.rowcount = self._cur.rowcount
        return self

    def executescript(self, script: str) -> None:
        for stmt in script.split(";"):
            stmt = stmt.strip()
            if not stmt:
                continue
            self._cur.execute(stmt)

    def fetchone(self) -> Optional[_PgRow]:
        row = self._cur.fetchone()
        if row is None:
            return None
        cols = [d[0] for d in (self._cur.description or [])]
        return _PgRow(cols, tuple(row))

    def fetchall(self) -> list[_PgRow]:
        rows = self._cur.fetchall()
        cols = [d[0] for d in (self._cur.description or [])]
        return [_PgRow(cols, tuple(r)) for r in rows]

    @property
    def lastrowid(self) -> Optional[int]:
        return self._lastrowid


class _PgConnection:
    def __init__(self, conn: Any):
        self._conn = conn
        self._cur = _PgCursor(conn.cursor())

    def cursor(self) -> _PgCursor:
        return _PgCursor(self._conn.cursor())

    def execute(self, sql: str, params: Any = None) -> _PgCursor:
        return self._cur.execute(sql, params)

    def executemany(self, sql: str, seq: Any) -> _PgCursor:
        return self._cur.executemany(sql, seq)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()


# ------------------------------------------------------------------ 驱动与连接池

_pool: Any = None
_pool_dsn: str = ""


def _pg_driver():
    try:
        import psycopg
        return psycopg
    except ImportError:
        return None


def _get_pool():
    global _pool, _pool_dsn
    if not settings.database_url:
        return None
    if _pool is not None and _pool_dsn == settings.database_url:
        return _pool
    try:
        from psycopg_pool import ConnectionPool
        _pool = ConnectionPool(settings.database_url, min_size=1,
                               max_size=settings.db_pool_size, open=True)
        _pool_dsn = settings.database_url
        return _pool
    except ImportError:
        return None


def resolve_backend() -> str:
    """按配置与依赖可用性决定真实后端，绝不虚报。"""
    req = (settings.db_backend or "auto").lower()
    dsn = bool(settings.database_url)
    driver = _pg_driver() is not None
    if req == "sqlite":
        return "sqlite"
    if req == "postgres":
        if dsn and driver:
            return "postgres"
        missing = []
        if not dsn:
            missing.append("DATABASE_URL 未配置")
        if not driver:
            missing.append("psycopg 驱动未安装（pip install -r requirements-prod.txt）")
        raise RuntimeError(
            "DB_BACKEND=postgres 明确要求真实 PostgreSQL，拒绝退回 SQLite；"
            + "；".join(missing)
        )
    return "postgres" if (dsn and driver) else "sqlite"


@contextmanager
def get_pg_conn() -> Iterator[_PgConnection]:
    """获取 PG 连接（优先连接池），用完归还/关闭，异常回滚。"""
    driver = _pg_driver()
    if driver is None or not settings.database_url:
        raise RuntimeError("PostgreSQL 后端不可用：需安装 psycopg 并配置 DATABASE_URL")
    pool = _get_pool()
    if pool is not None:
        conn = pool.getconn()
        try:
            yield _PgConnection(conn)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            pool.putconn(conn)
    else:
        conn = driver.connect(settings.database_url)
        try:
            yield _PgConnection(conn)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def init_postgres_db(reset: bool = False) -> None:
    """PG 建表与迁移。reset=True 仅用于本地调试。"""
    with get_pg_conn() as conn:
        cur = conn.cursor()
        if reset:
            for t in ("cost_events", "human_events", "human_queue", "hard_cases",
                      "decisions", "feedback", "tickets", "customers", "orders",
                      "chat_feedback", "kb_audit", "kb_entries", "experiments",
                      "prompt_versions", "prompt_activation_log"):
                cur.execute(f"DROP TABLE IF EXISTS {t}")
        cur.executescript(POSTGRES_SCHEMA)


def seed_postgres_data(seed_customers, seed_orders, seed_tickets, seed_date_fn) -> None:
    """与 SQLite 同语义的种子数据，走 ON CONFLICT DO NOTHING，幂等。"""
    with get_pg_conn() as conn:
        cur = conn.cursor()
        cur.executemany(
            "INSERT INTO customers VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING", seed_customers)
        cur.executemany(
            "INSERT INTO orders VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING", seed_orders)
        cur.executemany(
            "INSERT INTO tickets(ticket_id, category, content, created_at) VALUES (%s,%s,%s,%s)"
            " ON CONFLICT DO NOTHING",
            [(tid, cat, content, seed_date_fn(tid)) for tid, cat, content in seed_tickets],
        )
        for tid, _cat, _content in seed_tickets:
            cur.execute("UPDATE tickets SET created_at=%s WHERE ticket_id=%s",
                        (seed_date_fn(tid), tid))


def storage_info() -> dict:
    """给 /health 的真实存储画像。"""
    backend = resolve_backend()
    req = (settings.db_backend or "auto").lower()
    reason = ""
    if req == "postgres" and backend == "sqlite":
        reason = ("显式要求 postgres 但"
                  + (" 缺 DATABASE_URL；" if not settings.database_url else "")
                  + (" 缺 psycopg；" if _pg_driver() is None else "")
                  + " 已降级 sqlite")
    elif req == "auto" and backend == "sqlite" and settings.database_url and _pg_driver() is None:
        reason = "已配 DATABASE_URL 但未装 psycopg，降级 sqlite（pip install -r requirements-prod.txt）"
    import os
    return {
        "backend": backend,
        "requested": req,
        "dsn_configured": bool(settings.database_url),
        "postgres_driver": _pg_driver() is not None,
        "pool_size": settings.db_pool_size if backend == "postgres" else 0,
        "checkpointer": os.getenv("CHECKPOINTER", "auto"),
        "degraded_reason": reason,
        "checkpointer_info": _checkpointer_info(),
    }


def _checkpointer_info() -> dict:
    try:
        from .graph import checkpointer_info
        return checkpointer_info()
    except Exception:  # noqa: BLE001 - /health 不该因披露失败而 500
        return {"backend": "unknown", "requested": "", "degraded_reason": ""}
