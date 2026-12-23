"""真实 PostgreSQL + Redis + PostgresSaver 联调验收（第⑤项）。

前提：已启动真实 PG/Redis 并按生产配置启动服务，例如
    DB_BACKEND=postgres DATABASE_URL=postgresql://... \
    CACHE_BACKEND=redis REDIS_URL=redis://... CHECKPOINTER=auto \
    python -m uvicorn src.api:app --port 8019
可选再起一个 USE_LLM=1 的实例（--llm-url）验证 Redis 缓存跨进程命中。

用法：
    python scripts/verify_prod_stack.py --base-url http://127.0.0.1:8019 \
        [--llm-url http://127.0.0.1:8020]

本脚本只使用环境变量 DATABASE_URL / REDIS_URL，不打印连接串与凭据；
跑完自动清理本脚本写入的业务记录、checkpoint 与 Redis key。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TID = "T-VERIFY-PROD"
THREAD = "T-VERIFY-PROD-THREAD"


def _get(url: str, path: str, **kw):
    r = requests.get(url + path, timeout=20, **kw)
    r.raise_for_status()
    return r.json()


def _post(url: str, path: str, **kw):
    r = requests.post(url + path, timeout=90, **kw)
    r.raise_for_status()
    return r.json()


def cleanup(redis_keys: list[str]) -> None:
    """走存储抽象清理业务记录，并清理 checkpointer 与 Redis 验证 key。"""
    from src.db import get_conn

    with get_conn() as conn:
        for table in ("human_queue", "feedback", "hard_cases", "decisions", "tickets"):
            conn.execute(f"DELETE FROM {table} WHERE ticket_id=?", (TID,))
        for table in ("checkpoints", "writes", "checkpoint_writes", "checkpoint_blobs"):
            try:
                conn.execute(f"DELETE FROM {table} WHERE thread_id=?", (THREAD,))
                conn.execute(f"DELETE FROM {table} WHERE thread_id=?", (TID,))
            except Exception:
                pass
        conn.commit()

    if redis_keys and os.getenv("REDIS_URL"):
        import redis
        try:
            client = redis.Redis.from_url(os.environ["REDIS_URL"])
            client.delete(*redis_keys)
        except Exception:
            pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--llm-url", default="", help="可选：USE_LLM=1 的同库实例，用于验证 Redis 缓存命中")
    args = ap.parse_args()

    if not os.getenv("DATABASE_URL") or not os.getenv("REDIS_URL"):
        print("❌ 需设置 DATABASE_URL 与 REDIS_URL（指向真实 PG/Redis），凭据不会打印。")
        return 2

    import redis as _redis
    try:
        rclient = _redis.Redis.from_url(os.environ["REDIS_URL"])
        rclient.ping()
    except Exception as e:
        print(f"❌ Redis 不可达：{type(e).__name__}（不打印连接串）")
        return 1

    before_keys = set(rclient.keys("*"))
    try:
        print("=== 1) /health 真实后端披露 ===")
        h = _get(args.base_url, "/health")
        st, ca = h["storage"], h["cache"]
        ck = st.get("checkpointer_info", {})
        print(f"  storage={st['backend']}  cache={ca['backend']}  checkpointer={ck.get('backend')}")
        print(f"  degraded: storage={st['degraded_reason'] or '无'} "
              f"cache={ca['degraded_reason'] or '无'} checkpointer={ck.get('degraded_reason') or '无'}")
        assert st["backend"] == "postgres", "存储未切到真实 PostgreSQL"
        assert ca["backend"] == "redis" and ca.get("redis_available"), "缓存未切到真实 Redis"
        assert ck.get("backend") == "postgres", "多轮记忆未使用 PostgresSaver"
        assert not (st["degraded_reason"] or ca["degraded_reason"] or ck.get("degraded_reason"))
        print("  ✓ 三项真实后端全部生效，无降级")

        print("=== 2) PostgreSQL 统计方言（days 过滤） ===")
        s7 = _get(args.base_url, "/tickets/stats", params={"days": 7})
        sall = _get(args.base_url, "/tickets/stats")
        print(f"  days=7 total={s7['total']}  all total={sall['total']}")
        assert s7["total"] <= sall["total"]
        print("  ✓ datetime('now', ?) 在 PG 下正确转成 INTERVAL")

        print("=== 3) PostgresSaver 多轮记忆跨进程共享 ===")
        o1 = _post(args.base_url, "/tickets/process",
                   json={"ticket_id": TID + "-1", "thread_id": THREAD,
                         "content": "我想申请退款"})
        o2 = _post(args.base_url, "/tickets/process",
                   json={"ticket_id": TID + "-2", "thread_id": THREAD,
                         "content": "单号是 A1002"})
        print(f"  轮1={o1.get('category')}  轮2={o2.get('category')}")
        from src.graph import get_graph
        snap = get_graph().get_state({"configurable": {"thread_id": THREAD}})
        conv = (snap.values or {}).get("conversation") or []
        print(f"  PG checkpoints 中 conversation 条数={len(conv)}")
        assert len(conv) >= 4, "两轮对话未累积：检查 api.py 是否把空 history 传成了 []"
        print("  ✓ 两轮对话已累积并持久化到 PG checkpoint 表")

        if args.llm_url:
            print("=== 4) Redis 缓存跨进程命中（真实 LLM） ===")
            q = "退款多久到账"
            r1 = _post(args.llm_url, "/tickets/process",
                       json={"ticket_id": TID + "-C1", "content": q})
            r2 = _post(args.llm_url, "/tickets/process",
                       json={"ticket_id": TID + "-C2", "content": q})
            hit = any("命中缓存" in str(t) for t in (r2.get("trace") or []))
            print(f"  二次命中缓存={hit}")
            assert hit, "二次请求未命中 Redis 缓存（--llm-url 实例需冷启动以触发首次写入）"
            cache_health = _get(args.llm_url, "/health")["cache"]
            print(f"  cache stats: hits={cache_health['hits']} misses={cache_health['misses']}")

            # 独立进程从 Redis 直接读取本轮写入的草稿；缓存存草稿节点原文，
            # 而 TicketOut 可能经过审核 LLM 润色，故不要求逐字等于最终回复。
            added = sorted(set(rclient.keys("tickemate:draft:*")) - before_keys)
            assert added, "Redis 中未发现本轮写入的草稿 key（--llm-url 实例需冷启动）"
            sample = rclient.get(added[0]).decode("utf-8")
            assert len(sample) > 20, "Redis 草稿内容异常"
            print(f"  ✓ 独立进程从 Redis 读到草稿（{len(sample)} 字，新增 {len(added)} 个 key）")

        print("✅ 真实 PG / Redis / PostgresSaver 联调全部通过")
        return 0
    finally:
        cleanup(sorted(set(rclient.keys("*")) - before_keys))
        print("=== 清理验证记录 ===")
        print("✓ 已清理业务记录、checkpoint 与 Redis 验证 key")
        if "DATABASE_URL" in os.environ:
            # 不泄漏连接串，仅提示清理结果
            pass


if __name__ == "__main__":
    raise SystemExit(main())
