"""存储与缓存分级测试（第⑤项）：PG 方言适配 / 参数绑定 / 降级 / 版本化缓存。

不连真实 PostgreSQL/Redis 也能验证生产路径：用 DB-API 兼容的 fake 驱动
检查 SQL 方言、参数绑定、连接生命周期与降级披露，避免"写了但没生效"。
"""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest


# ------------------------------------------------------------------ SQL 方言

def test_adapt_sql_placeholders_skip_string_literals():
    from src.storage import adapt_sql

    assert adapt_sql("SELECT * FROM orders WHERE order_id=? AND status=?") == \
        "SELECT * FROM orders WHERE order_id=%s AND status=%s"
    assert adapt_sql("SELECT '?', ?") == "SELECT '?', %s"


def test_adapt_sql_insert_or_ignore_and_returning():
    from src.storage import adapt_sql

    sql = "INSERT OR IGNORE INTO tickets(ticket_id, category) VALUES (?,?)"
    out = adapt_sql(sql)
    assert "INSERT OR IGNORE" not in out
    assert "ON CONFLICT DO NOTHING" in out
    assert out.count("%s") == 2
    # tickets 主键是 ticket_id，没有 BIGSERIAL id 列，不能加 RETURNING id
    assert not out.endswith("RETURNING id")
    assert adapt_sql("INSERT INTO feedback(ticket_id) VALUES (?)").endswith("RETURNING id")


def test_adapt_sql_replace_and_now_param():
    from src.storage import adapt_sql

    out = adapt_sql(
        "INSERT OR REPLACE INTO tickets(ticket_id, category, content) VALUES (?,?,?)")
    assert "INSERT OR REPLACE" not in out
    assert "ON CONFLICT (ticket_id) DO UPDATE SET" in out
    assert "category=EXCLUDED.category" in out
    assert out.count("%s") == 3
    assert "RETURNING" not in out
    assert "NOW() + CAST(%s AS INTERVAL)" in adapt_sql(
        "SELECT * FROM tickets WHERE created_at >= datetime('now', ?)")


def test_adapt_sql_sqlite_now_and_pragma():
    from src.storage import adapt_sql

    assert "NOW() - INTERVAL '7 days'" in adapt_sql(
        "SELECT * FROM tickets WHERE created_at >= datetime('now', '-7 days')")
    assert adapt_sql("PRAGMA journal_mode=WAL") == ""


def test_adapt_sql_executemany_omits_returning():
    from src.storage import adapt_sql

    out = adapt_sql("INSERT INTO customers VALUES (?,?,?,?)", returning_id=False)
    assert "RETURNING" not in out
    assert out.count("%s") == 4


def test_postgres_schema_covers_all_tables():
    from src.storage import POSTGRES_SCHEMA

    for table in ("orders", "customers", "tickets", "feedback", "decisions",
                  "hard_cases", "kb_entries", "kb_audit", "human_queue", "human_events"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in POSTGRES_SCHEMA
    assert "BIGSERIAL PRIMARY KEY" in POSTGRES_SCHEMA
    assert "AUTOINCREMENT" not in POSTGRES_SCHEMA
    assert "PRAGMA" not in POSTGRES_SCHEMA


def test_postgres_schema_matches_shared_migration_columns():
    """本地 SQLite 正常、生产 PG 报列不存在，就是这份清单漂移造成的。"""
    from src.db import (DECISION_MIGRATIONS, FEEDBACK_MIGRATIONS,
                        HARD_CASE_MIGRATIONS)
    from src.storage import POSTGRES_SCHEMA

    for table, cols in (("decisions", DECISION_MIGRATIONS),
                        ("hard_cases", HARD_CASE_MIGRATIONS),
                        ("feedback", FEEDBACK_MIGRATIONS)):
        for col, _ddl in cols:
            assert f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} " in POSTGRES_SCHEMA, \
                f"PG 迁移缺列 {table}.{col}"


def test_sqlite_migrate_columns_is_idempotent(tmp_path):
    import sqlite3
    from src.db import migrate_columns

    conn = sqlite3.connect(tmp_path / "old.db")
    for table in ("decisions", "hard_cases", "feedback"):
        conn.execute(f"CREATE TABLE {table}(id INTEGER PRIMARY KEY)")
    migrate_columns(conn.cursor(), "sqlite")
    migrate_columns(conn.cursor(), "sqlite")  # 幂等
    conn.commit()
    for table in ("decisions", "hard_cases", "feedback"):
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        assert len(cols) > 1
    conn.close()


# ------------------------------------------------------------------ PG 包装与注入

class _FakePgCursor:
    def __init__(self, log: list):
        self.log = log
        self.description = [("id",), ("order_id",)]
        self.rowcount = 1
        self._one = None

    def execute(self, sql, params=None):
        self.log.append(("execute", sql, params))
        assert "?" not in sql, "PG 路径不得残留 SQLite 占位符"
        self._one = (7, "A1001") if "RETURNING ID" in sql.upper() else None
        return self

    def executemany(self, sql, seq):
        self.log.append(("executemany", sql, list(seq)))
        return self

    def fetchone(self):
        return self._one or (7, "A1001")

    def fetchall(self):
        return [(7, "A1001")]


class _FakePgConn:
    def __init__(self, log: list):
        self.log = log
        self.committed = 0
        self.rolled = 0

    def cursor(self):
        return _FakePgCursor(self.log)

    def commit(self):
        self.committed += 1

    def rollback(self):
        self.rolled += 1

    def close(self):
        self.log.append(("close", "", None))


def test_pg_cursor_row_and_parameter_binding():
    from src.storage import _PgConnection, _PgRow

    log: list = []
    conn = _PgConnection(_FakePgConn(log))
    cur = conn.execute("INSERT INTO feedback(ticket_id) VALUES (?)", ("T-1'; DROP TABLE tickets;--",))
    assert cur.lastrowid == 7
    assert "RETURNING id" in log[-1][1]
    assert log[-1][2] == ("T-1'; DROP TABLE tickets;--",), "参数必须绑定而非拼进 SQL"
    row = conn.cursor().fetchone()
    assert isinstance(row, _PgRow)
    assert row["order_id"] == "A1001" and dict(row)["id"] == 7
    assert conn.cursor().fetchall()[0]["id"] == 7


def test_pg_row_normalizes_datetime_to_sqlite_style():
    from datetime import datetime, timezone
    from src.storage import _PgRow

    row = _PgRow(["id", "created_at"],
                 (1, datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)))
    assert row["created_at"] == "2026-01-02 03:04:05"


def test_storage_info_defaults_and_degradation(monkeypatch):
    from src import config
    from src.storage import resolve_backend, storage_info

    monkeypatch.setattr(config.settings, "db_backend", "auto")
    monkeypatch.setattr(config.settings, "database_url", "")
    assert resolve_backend() == "sqlite"
    info = storage_info()
    assert info["backend"] == "sqlite"
    assert info["dsn_configured"] is False

    monkeypatch.setattr(config.settings, "db_backend", "postgres")
    monkeypatch.setattr(config.settings, "database_url", "postgresql://localhost/test")
    monkeypatch.setattr("src.storage._pg_driver", lambda: None)
    with pytest.raises(RuntimeError, match="拒绝退回 SQLite"):
        resolve_backend()
    with pytest.raises(RuntimeError, match="psycopg"):
        storage_info()

    monkeypatch.setattr("src.storage._pg_driver", lambda: object())
    assert resolve_backend() == "postgres"
    assert storage_info()["pool_size"] == config.settings.db_pool_size


def test_init_postgres_db_with_fake_driver(monkeypatch):
    from src import config
    from src import storage

    log: list = []
    fake = _FakePgConn(log)
    monkeypatch.setattr(config.settings, "db_backend", "postgres")
    monkeypatch.setattr(config.settings, "database_url", "postgresql://localhost/test")
    monkeypatch.setattr(storage, "_pg_driver", lambda: SimpleNamespace(connect=lambda dsn: fake))
    monkeypatch.setattr(storage, "_get_pool", lambda: None)

    storage.init_postgres_db()
    ddls = [sql for action, sql, _ in log if action == "execute"]
    assert any("CREATE TABLE IF NOT EXISTS human_queue" in s for s in ddls)
    assert any("CREATE TABLE IF NOT EXISTS decisions" in s for s in ddls)
    assert fake.committed == 1

    with storage.get_pg_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM orders WHERE order_id=? AND status=?", ("A1001", "已签收"))
        assert cur.fetchone()["order_id"] == "A1001"
    assert fake.committed == 2


# ------------------------------------------------------------------ 缓存分级

def test_cache_key_is_version_scoped(monkeypatch):
    from src import cache

    c = cache.DraftCache()
    c.put("退款售后", "退款多久到账", "fp", "旧版答案")
    assert c.get("退款售后", "退款多久到账", "fp") == "旧版答案"
    monkeypatch.setattr(cache, "__version__", "99.0.0")
    assert c.get("退款售后", "退款多久到账", "fp") is None, "版本升级后旧草稿必须失配"


class _FakeRedis:
    def __init__(self):
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    def ping(self):
        return True

    def get(self, key):
        return self.data.get(key)

    def setex(self, key, ttl, value):
        self.data[key] = value
        self.ttls[key] = ttl

    def scan_iter(self, match, count=100):
        prefix = match.rstrip("*")
        return [k for k in self.data if k.startswith(prefix)]

    def delete(self, key):
        self.data.pop(key, None)


def _patch_redis(monkeypatch, fake: _FakeRedis, fail: bool = False):
    """注入最小 redis 模块桩：CI 没装 redis 包也能验证生产缓存路径。"""
    import sys
    import types

    mod = types.ModuleType("redis")

    class _Redis:
        @staticmethod
        def from_url(url, **kwargs):
            if fail:
                raise ConnectionError("redis down")
            return fake

    mod.Redis = _Redis
    monkeypatch.setitem(sys.modules, "redis", mod)


def test_redis_cache_shares_exact_hits_across_instances(monkeypatch):
    from src.cache import RedisDraftCache

    shared = _FakeRedis()
    _patch_redis(monkeypatch, shared)
    c1 = RedisDraftCache("redis://localhost:6379/0", ttl=60)
    c2 = RedisDraftCache("redis://localhost:6379/0", ttl=60)
    assert c1.redis_available and c2.redis_available

    c1.put("退款售后", "退款多久到账", "fp", "1-3 个工作日")
    assert c2.get("退款售后", "退款 多久到账？", "fp") == "1-3 个工作日"
    assert c2.stats()["backend"] == "redis"
    k = next(iter(shared.data))
    assert shared.ttls[k] == 60
    assert json.loads(shared.data[k])["value"] == "1-3 个工作日"

    c2.clear()
    assert not shared.data, "clear 只删本命名空间 key，不碰同实例其他业务"


def test_redis_cache_degrades_to_memory(monkeypatch):
    from src.cache import RedisDraftCache

    _patch_redis(monkeypatch, _FakeRedis(), fail=True)
    c = RedisDraftCache("redis://localhost:6379/0")
    assert not c.redis_available
    assert "Redis 不可用" in c.degraded_reason
    c.put("退款售后", "退款多久到账", "fp", "本地答案")
    assert c.get("退款售后", "退款多久到账", "fp") == "本地答案"
    assert c.stats()["backend"] == "redis" and c.stats()["redis_available"] is False


def test_build_draft_cache_respects_config(monkeypatch):
    from src import config
    from src.cache import DraftCache, RedisDraftCache, build_draft_cache

    monkeypatch.setattr(config.settings, "cache_backend", "auto")
    monkeypatch.setattr(config.settings, "redis_url", "")
    assert type(build_draft_cache()) is DraftCache

    _patch_redis(monkeypatch, _FakeRedis())
    monkeypatch.setattr(config.settings, "redis_url", "redis://localhost:6379/0")
    assert isinstance(build_draft_cache(), RedisDraftCache)


def test_explicit_redis_backend_never_falls_back(monkeypatch):
    """第⑤项：显式要求 redis 时，缺 URL 或连接失败必须硬失败，绝不退回内存。"""
    from src import config
    from src.cache import build_draft_cache
    from src.security import build_limiter

    monkeypatch.setattr(config.settings, "cache_backend", "redis")
    monkeypatch.setattr(config.settings, "rate_limit_backend", "redis")
    monkeypatch.setattr(config.settings, "redis_url", "")
    with pytest.raises(RuntimeError, match="拒绝退回"):
        build_draft_cache()
    with pytest.raises(RuntimeError, match="REDIS_URL"):
        build_limiter()

    monkeypatch.setattr(config.settings, "redis_url", "redis://localhost:6379/0")
    _patch_redis(monkeypatch, _FakeRedis(), fail=True)
    with pytest.raises(RuntimeError, match="拒绝退回内存缓存"):
        build_draft_cache()
    with pytest.raises(RuntimeError, match="拒绝退回内存限流"):
        build_limiter()


def test_explicit_postgres_checkpointer_never_falls_back(monkeypatch):
    """第⑤项：显式 CHECKPOINTER=postgres 时 PostgresSaver 不可用必须硬失败。"""
    from src import config
    from src.graph import _checkpointer

    monkeypatch.setenv("CHECKPOINTER", "postgres")
    monkeypatch.setattr(config.settings, "database_url", "")
    with pytest.raises(RuntimeError, match="拒绝退回 SQLite"):
        _checkpointer()


def test_health_exposes_storage_and_cache_backend():
    from fastapi.testclient import TestClient
    from src.api import app

    with TestClient(app) as client:
        h = client.get("/health").json()
        assert h["storage"]["backend"] in ("sqlite", "postgres")
        assert "degraded_reason" in h["storage"]
        assert h["cache"]["backend"] in ("memory", "redis")
