#!/usr/bin/env python3
"""第⑤项宿主机依赖自检：确认 psycopg / redis / PostgresSaver 驱动可用并连通 compose 实例。

用法：python scripts/check_prod_deps.py
失败时给出一条可直接执行的安装命令，绝不静默退回 SQLite / 内存。
"""
from __future__ import annotations

import os
import sys

DEFAULT_PG = "postgresql://tickemate:tickemate@127.0.0.1:5432/tickemate"
DEFAULT_REDIS = "redis://127.0.0.1:6379/0"
INSTALL = "pip install -r requirements-dev.txt   # 已含 requirements-prod.txt 的 PG/Redis 驱动"


def main() -> int:
    dsn = os.getenv("DATABASE_URL") or DEFAULT_PG
    redis_url = os.getenv("REDIS_URL") or DEFAULT_REDIS
    problems: list[str] = []

    for mod in ("psycopg", "psycopg_pool", "redis", "langgraph.checkpoint.postgres"):
        try:
            __import__(mod)
            print(f"  [OK] import {mod}")
        except Exception as e:  # noqa: BLE001
            problems.append(f"缺少 {mod}: {e}")
            print(f"  [FAIL] import {mod}: {e}")

    if not problems:
        import psycopg
        import redis
        try:
            with psycopg.connect(dsn, connect_timeout=3) as conn:
                conn.execute("SELECT 1").fetchone()
            print(f"  [OK] PostgreSQL 连通: {dsn.split('@')[-1]}")
        except Exception as e:  # noqa: BLE001
            problems.append(f"PostgreSQL 不可达: {e}")
            print(f"  [FAIL] PostgreSQL 不可达: {e}")
        try:
            redis.Redis.from_url(redis_url, socket_timeout=3).ping()
            print(f"  [OK] Redis 连通: {redis_url}")
        except Exception as e:  # noqa: BLE001
            problems.append(f"Redis 不可达: {e}")
            print(f"  [FAIL] Redis 不可达: {e}")

    if problems:
        print("\n[FAIL] 第⑤项要求真实 PostgreSQL + Redis + PostgresSaver，未通过自检。")
        print("  1. 先确认 compose 已启动：scripts\\dev_sync.bat start")
        print(f"  2. 补齐宿主机 Python 驱动：{INSTALL}")
        return 1
    print("\n[OK] 真实 PG/Redis/PostgresSaver 驱动与实例全部就绪，可运行集成测试。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
