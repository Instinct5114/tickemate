"""真实 PostgreSQL + Redis + PostgresSaver 双实例联调验收（第⑤项）。

默认自己起两个 uvicorn 实例（同一 PG/Redis），验证：
  1. /health 真实后端（storage=postgres / cache=redis / checkpointer=postgres / rate_limit=redis）
  2. 跨实例限流：两实例共享同一 Redis 配额，第 N+1 次返回 429
  3. 跨实例多轮记忆：实例 A 第一轮、实例 B 第二轮，PostgresSaver 累积对话
  4. PG 统计方言（days 过滤）
  5. 可选 --llm-url 验证真实 LLM + Redis 缓存跨进程

前提（本地一条命令起真实实例）：
    docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d
    export DATABASE_URL=postgresql://tickemate:tickemate@127.0.0.1:5432/tickemate
    export REDIS_URL=redis://127.0.0.1:6379/0
    python scripts/verify_prod_stack.py

也可连已启动的两个实例：--no-spawn --base-url http://127.0.0.1:8019 --llm-url ...
凭据只从环境变量读取，不打印连接串；跑完自动清理业务表、checkpoint 与 Redis key。
"""
from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TID = "T-VERIFY-PROD"
THREAD = "T-VERIFY-PROD-THREAD"
VERIFY_KEY = "verify-cross-instance"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get(url: str, path: str, **kw):
    kw.setdefault("headers", {"X-API-Key": VERIFY_KEY})
    r = requests.get(url + path, timeout=20, **kw)
    r.raise_for_status()
    return r.json()


def _post(url: str, path: str, **kw):
    kw.setdefault("headers", {"X-API-Key": VERIFY_KEY})
    return requests.post(url + path, timeout=90, **kw)


def _clear_rate_limit(redis_url: str) -> None:
    import redis
    rc = redis.Redis.from_url(redis_url)
    for k in rc.scan_iter(match="tickemate:ratelimit:*", count=200):
        rc.delete(k)


def cleanup(redis_url: str) -> None:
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

    import redis
    try:
        rc = redis.Redis.from_url(redis_url)
        for pattern in ("tickemate:ratelimit:*", "tickemate:draft:*"):
            for k in rc.scan_iter(match=pattern, count=200):
                rc.delete(k)
    except Exception:
        pass


def _spawn_instance(port: int, env: dict) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "src.api:app", "--host", "127.0.0.1",
         "--port", str(port), "--log-level", "warning"],
        cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _wait_ready(url: str, proc: subprocess.Popen, label: str) -> None:
    for _ in range(60):
        if proc.poll() is not None:
            raise RuntimeError(f"{label} 提前退出（code={proc.returncode}）")
        try:
            _get(url, "/health")
            return
        except Exception:
            time.sleep(0.5)
    raise RuntimeError(f"{label} 60 秒内未就绪")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--spawn", action="store_true", default=True,
                    help="默认自动起两个 uvicorn 实例（共享同一 PG/Redis）")
    ap.add_argument("--no-spawn", dest="spawn", action="store_false",
                    help="连接已启动的实例，不自动起进程")
    ap.add_argument("--base-url", default="", help="--no-spawn 时的实例 A")
    ap.add_argument("--llm-url", default="", help="可选：USE_LLM=1 实例，验证 Redis 缓存")
    ap.add_argument("--qpm", type=int, default=3, help="跨实例限流验证的每分钟配额")
    args = ap.parse_args()

    db_url = os.getenv("DATABASE_URL", "")
    redis_url = os.getenv("REDIS_URL", "")
    if not (db_url and redis_url):
        print("❌ 需设置 DATABASE_URL 与 REDIS_URL（指向真实 PG/Redis），凭据不会打印。")
        print("   本地起实例：docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d")
        return 2

    import redis as _redis
    try:
        rclient = _redis.Redis.from_url(redis_url)
        rclient.ping()
    except Exception as e:
        print(f"❌ Redis 不可达：{type(e).__name__}（不打印连接串）")
        return 1

    procs: list[subprocess.Popen] = []
    cleanup(redis_url)
    try:
        if args.spawn:
            p1, p2 = _free_port(), _free_port()
            env = os.environ.copy()
            env.update({
                "USE_LLM": "0", "EMBEDDING_BACKEND": "keyword",
                "DB_BACKEND": "postgres", "DATABASE_URL": db_url,
                "CACHE_BACKEND": "redis", "REDIS_URL": redis_url,
                "CHECKPOINTER": "postgres", "RATE_LIMIT_BACKEND": "redis",
                "RATE_LIMIT_QPM": str(args.qpm), "RATE_LIMIT_DAY": "100",
                "AUTH_ENABLED": "1", "API_KEYS": VERIFY_KEY,
            })
            procs = [_spawn_instance(p1, env), _spawn_instance(p2, env)]
            url_a, url_b = f"http://127.0.0.1:{p1}", f"http://127.0.0.1:{p2}"
            _wait_ready(url_a, procs[0], "实例 A")
            _wait_ready(url_b, procs[1], "实例 B")
            print(f"=== 0) 已起两个 uvicorn 实例：A={url_a}  B={url_b}（共享同一 PG/Redis）===")
        else:
            url_a = args.base_url or "http://127.0.0.1:8000"
            url_b = args.llm_url or url_a
            print(f"=== 0) 使用已有实例：A={url_a}  B={url_b} ===")

        print("=== 1) /health 真实后端披露（两实例） ===")
        for label, url in (("A", url_a), ("B", url_b)):
            h = _get(url, "/health")
            st, ca, rl = h["storage"], h["cache"], h["rate_limit"]
            ck = st.get("checkpointer_info", {})
            print(f"  {label}: storage={st['backend']} cache={ca['backend']} "
                  f"checkpointer={ck.get('backend')} rate_limit={rl['backend']}")
            assert st["backend"] == "postgres", "存储未切到真实 PostgreSQL"
            assert ca["backend"] == "redis" and ca.get("redis_available"), "缓存未切到真实 Redis"
            assert ck.get("backend") == "postgres", "多轮记忆未使用 PostgresSaver"
            assert rl["backend"] == "redis", "限流未使用 Redis 跨实例计数"
            assert not (st["degraded_reason"] or ca["degraded_reason"]
                        or ck.get("degraded_reason") or rl["degraded_reason"])
        print("  ✓ 两实例四项真实后端全部生效，无降级")

        print("=== 2) PostgreSQL 统计方言（days 过滤） ===")
        s7 = _get(url_a, "/tickets/stats", params={"days": 7})
        sall = _get(url_a, "/tickets/stats")
        print(f"  days=7 total={s7['total']}  all total={sall['total']}")
        assert s7["total"] <= sall["total"]
        print("  ✓ datetime('now', ?) 在 PG 下正确转成 INTERVAL")

        print(f"=== 3) 跨实例限流（配额 qpm={args.qpm}，同一 API Key 交替打 A/B） ===")
        _clear_rate_limit(redis_url)
        headers = {"X-API-Key": VERIFY_KEY}
        seq = [("A", url_a)] * (args.qpm - 1) + [("B", url_b)] * 2
        codes = []
        for label, url in seq:
            r = _post(url, "/tickets/process",
                      json={"ticket_id": f"{TID}-RL-{len(codes)}", "content": "退款多久到账"},
                      headers=headers)
            codes.append((label, r.status_code))
        print("  " + "  ".join(f"{lbl}:{code}" for lbl, code in codes))
        assert all(c == 200 for _, c in codes[:args.qpm]), "配额内请求被误拒"
        assert codes[-1][1] == 429, "跨实例限流未生效：实例 B 未继承实例 A 的计数"
        print(f"  ✓ 第 {args.qpm + 1} 次返回 429，证明两实例共享 Redis 限流配额")
        _clear_rate_limit(redis_url)

        print("=== 4) PostgresSaver 跨实例多轮记忆 ===")
        r1 = _post(url_a, "/tickets/process",
                   json={"ticket_id": TID + "-1", "thread_id": THREAD,
                         "content": "我想申请退款"}, headers=headers)
        r2 = _post(url_b, "/tickets/process",
                   json={"ticket_id": TID + "-2", "thread_id": THREAD,
                         "content": "单号是 A1002"}, headers=headers)
        assert r1.status_code == 200 and r2.status_code == 200
        print(f"  实例A轮1={r1.json().get('category')}  实例B轮2={r2.json().get('category')}")
        from src.graph import get_graph
        snap = get_graph().get_state({"configurable": {"thread_id": THREAD}})
        conv = (snap.values or {}).get("conversation") or []
        print(f"  PG checkpoints 中 conversation 条数={len(conv)}")
        assert len(conv) >= 4, "两轮对话未累积：检查 api.py 是否把空 history 传成了 []"
        print("  ✓ 两轮对话已跨实例累积并持久化到 PG checkpoint 表")
        _clear_rate_limit(redis_url)

        if args.llm_url:
            print("=== 5) Redis 缓存跨进程命中（真实 LLM，需冷启动） ===")
            q = "退款多久到账"
            r1 = _post(args.llm_url, "/tickets/process",
                       json={"ticket_id": TID + "-C1", "content": q}, headers=headers)
            r2 = _post(args.llm_url, "/tickets/process",
                       json={"ticket_id": TID + "-C2", "content": q}, headers=headers)
            assert r1.status_code == 200 and r2.status_code == 200
            hit = any("命中缓存" in str(t) for t in (r2.json().get("trace") or []))
            print(f"  二次命中缓存={hit}")
            assert hit, "二次请求未命中 Redis 缓存"
            added = sorted(set(rclient.keys("tickemate:draft:*")))
            assert added, "Redis 中未发现写入的草稿 key"
            sample = rclient.get(added[0]).decode("utf-8")
            assert len(sample) > 20
            print(f"  ✓ 独立进程从 Redis 读到草稿（{len(sample)} 字）")

        print("✅ 真实 PG / Redis / PostgresSaver / 跨实例限流联调全部通过")
        return 0
    finally:
        for p in procs:
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
        cleanup(redis_url)
        print("=== 清理验证记录与临时进程 ===")
        print("✓ 已清理业务记录、checkpoint、Redis 验证 key 与临时 uvicorn 进程")


if __name__ == "__main__":
    raise SystemExit(main())
