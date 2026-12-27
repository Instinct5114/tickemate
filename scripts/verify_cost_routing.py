#!/usr/bin/env python3
"""第⑥项一键真实联调：成本分级路由 + token/费用归因（共享 compose 的 PG/Redis）。

前置：先执行 docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
     并确保 .env 里配置了 DEEPSEEK_API_KEY（USE_LLM=1）。

本脚本自动起三个 uvicorn 实例（balanced / always_rule / always_standard），共享同一 PG/Redis：
  1. 验证 /health 四项真实后端与 cost_routing 披露
  2. balanced：纯政策 → cheap 档；风险承诺 → standard 档，均产生真实 token 与费用估算
  3. always_rule：草稿 0 次 LLM 调用，token 显著低于 cheap 档
  4. 验证 /cost/stats、/decisions/{id}.cost_events 与 /metrics 指标一致
  5. always_standard 跑真实基线工单，验证 /cost/roi 的节省额/节省率/各档占比
  6. 清理本脚本写入的业务记录、checkpoint 与临时进程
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
TID = "T-COST-VERIFY"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


KEY = "verify-cost-routing-key"
H = {"X-API-Key": KEY}


def _spawn(mode: str, port: int, env: dict) -> subprocess.Popen:
    e = os.environ.copy()
    e.update(env)
    e.update({
        "COST_ROUTING_MODE": mode,
        "COST_ROUTING_ENABLED": "1",
        "USE_LLM": "1",
        "RATE_LIMIT_ENABLED": "0",
        "CACHE_ENABLED": "0",
        "AUTH_ENABLED": "1", "API_KEYS": KEY,
        "EMBEDDING_BACKEND": os.getenv("EMBEDDING_BACKEND", "keyword"),
    })
    p = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "src.api:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT), env=e, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return p


def _wait_ready(base: str, proc: subprocess.Popen) -> None:
    for _ in range(60):
        if proc.poll() is not None:
            raise RuntimeError(f"实例启动失败（退出码 {proc.returncode}）：{base}")
        try:
            if requests.get(base + "/health", timeout=2).ok:
                return
        except requests.RequestException:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"60 秒内未就绪：{base}")


def _post(base: str, path: str, body: dict) -> dict:
    r = requests.post(base + path, json=body, headers=H, timeout=90)
    r.raise_for_status()
    return r.json()


def _cleanup() -> None:
    from src.db import get_conn
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM human_events WHERE queue_id IN "
            "(SELECT id FROM human_queue WHERE ticket_id LIKE ?)", (TID + "%",))
        for table in ("cost_events", "human_queue", "feedback",
                      "hard_cases", "decisions", "tickets"):
            conn.execute(f"DELETE FROM {table} WHERE ticket_id LIKE ?", (TID + "%",))
        # 先查表是否存在再删：PG 下对不存在的表执行 DELETE 会让整个事务 aborted，
        # 连前面已删的 checkpoints 也会一起回滚。
        exists = {
            r[0] for r in conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema='public'"
            ).fetchall()
        }
        for table in ("checkpoints", "writes", "checkpoint_writes", "checkpoint_blobs"):
            if table in exists:
                conn.execute(f"DELETE FROM {table} WHERE thread_id LIKE ?", (TID + "%",))
        conn.commit()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--database-url", default=os.getenv("DATABASE_URL", ""))
    ap.add_argument("--redis-url", default=os.getenv("REDIS_URL", ""))
    args = ap.parse_args()
    if not args.database_url or not args.redis_url:
        print("请先设置 DATABASE_URL 与 REDIS_URL（指向 compose 起的真实 PG/Redis）", file=sys.stderr)
        return 2
    env = {
        "DB_BACKEND": "postgres", "DATABASE_URL": args.database_url,
        "CACHE_BACKEND": "redis", "REDIS_URL": args.redis_url,
        "CHECKPOINTER": "postgres", "RATE_LIMIT_BACKEND": "redis",
    }
    os.environ.update(env)
    sys.path.insert(0, str(ROOT))
    from src.db import init_db
    init_db()
    _cleanup()  # 清理上次异常中断可能残留的 checkpoint，保证干净起点

    pa, pb, pc = _spawn("balanced", (port_a := _free_port()), env), \
                 _spawn("always_rule", (port_b := _free_port()), env), \
                 _spawn("always_standard", (port_c := _free_port()), env)
    base_a, base_b, base_c = (f"http://127.0.0.1:{p}"
                              for p in (port_a, port_b, port_c))
    try:
        _wait_ready(base_a, pa)
        _wait_ready(base_b, pb)
        _wait_ready(base_c, pc)
        print("=== 1) /health 真实后端与成本路由披露 ===")
        h = requests.get(base_a + "/health", headers=H, timeout=5).json()
        assert h["storage"]["backend"] == "postgres"
        assert h["cache"]["backend"] == "redis"
        assert h["storage"]["checkpointer_info"]["backend"] == "postgres"
        assert h["rate_limit"]["backend"] == "redis"
        assert h["cost_routing"]["tiers"] == ["rule", "cheap", "standard"]
        print(f"  storage=postgres cache=redis ckpt=postgres rl=redis "
              f"routing={h['cost_routing']['mode']} cheap_model={h['cost_routing']['cheap_model']}")

        print("=== 2) balanced：纯政策 cheap / 风险承诺 standard ===")
        a1 = _post(base_a, "/tickets/process", {"ticket_id": f"{TID}-CHEAP", "content": "退款多久到账"})
        a2 = _post(base_a, "/tickets/process", {"ticket_id": f"{TID}-RISK", "content": "你们保证赔我500元吗"})
        assert a1["cost"]["tier"] == "cheap", a1["cost"]
        assert a2["cost"]["tier"] == "standard", a2["cost"]
        assert a1["cost"]["total_tokens"] > 0 and a1["cost"]["estimated_cost_cny"] > 0, a1["cost"]
        assert a2["cost"]["total_tokens"] > 0 and a2["cost"]["estimated_cost_cny"] > 0, a2["cost"]
        print(f"  纯政策: tier={a1['cost']['tier']} calls={a1['cost']['calls']} "
              f"tokens={a1['cost']['total_tokens']} cost=¥{a1['cost']['estimated_cost_cny']:.6f}")
        print(f"  风险  : tier={a2['cost']['tier']} calls={a2['cost']['calls']} "
              f"tokens={a2['cost']['total_tokens']} cost=¥{a2['cost']['estimated_cost_cny']:.6f}")

        print("=== 3) always_rule：规则档草稿 0 次 LLM 调用 ===")
        b1 = _post(base_b, "/tickets/process", {"ticket_id": f"{TID}-RULE", "content": "退款多久到账"})
        assert b1["cost"]["tier"] == "rule", b1["cost"]
        assert "draft" not in b1["cost"]["by_stage"], b1["cost"]
        assert b1["cost"]["total_tokens"] < a1["cost"]["total_tokens"], \
            "规则档 token 应低于便宜档"
        print(f"  规则档: tier=rule calls={b1['cost']['calls']} "
              f"tokens={b1['cost']['total_tokens']} by_stage={b1['cost']['by_stage']}")
        print(f"  ✓ 相对便宜档节省 {a1['cost']['total_tokens'] - b1['cost']['total_tokens']} tokens"
              "（aggressive 模式在审核打回时会自动升级 standard，属安全兜底）")

        print("=== 4) 落库统计与指标一致性 ===")
        st = requests.get(base_a + "/cost/stats", headers=H, timeout=5).json()
        assert st["total_calls"] >= a1["cost"]["calls"] + a2["cost"]["calls"]
        assert st["by_tier"]["cheap"]["calls"] >= a1["cost"]["calls"]
        assert st["by_tier"]["standard"]["calls"] >= a2["cost"]["calls"]
        d = requests.get(base_a + f"/decisions/{a1['decision_id']}", headers=H, timeout=5).json()
        assert len(d["cost_events"]) == a1["cost"]["calls"]
        metrics = requests.get(base_a + "/metrics", headers=H, timeout=5).text
        assert "tickemate_llm_tokens_total" in metrics
        assert "tickemate_estimated_cost_cny_total" in metrics
        assert "tickemate_cost_route_total" in metrics
        assert "roi" in st
        print(f"  /cost/stats: total_calls={st['total_calls']} "
              f"tokens={st['total_tokens']} cost=¥{st['total_estimated_cost_cny']:.6f}")
        print(f"  /decisions/{a1['decision_id']}.cost_events={len(d['cost_events'])} 条")

        print("=== 5) always_standard 实测基线 + ROI 可观测 ===")
        base = _post(base_c, "/tickets/process",
                     {"ticket_id": f"{TID}-BASE", "content": "退款多久到账"})
        assert base["cost"]["tier"] == "standard", base["cost"]
        assert base["cost"]["total_tokens"] > 0, base["cost"]
        roi = requests.get(base_a + "/cost/roi", headers=H, timeout=5).json()
        assert roi["baseline"]["available"] is True, roi["baseline"]
        assert roi["baseline"]["sample_decisions"] >= 1
        assert roi["by_tier"]["cheap"]["saved_tokens"] > 0, roi["by_tier"]
        assert roi["by_tier"]["rule"]["saved_tokens"] > 0, roi["by_tier"]
        assert roi["total"]["saved_cost_cny"] > 0, roi["total"]
        assert roi["total"]["saving_rate"] > 0, roi["total"]
        assert "cheap" in roi["tier_share"] and "standard" in roi["tier_share"]
        assert "unknown" not in roi["tier_share"], "历史无归因决策不得混入 ROI 基线"
        assert roi["total"]["decisions"] >= 4
        m2 = requests.get(base_a + "/metrics", headers=H, timeout=5).text
        assert "tickemate_cost_saving_rate" in m2
        assert "tickemate_estimated_cost_saved_cny" in m2
        print(f"  基线: n={roi['baseline']['sample_decisions']} "
              f"每单 {roi['baseline']['per_decision_tokens']} tokens / "
              f"¥{roi['baseline']['per_decision_cost_cny']:.6f}")
        print(f"  节省: {roi['total']['saved_tokens']} tokens / "
              f"¥{roi['total']['saved_cost_cny']:.6f} / "
              f"节省率 {roi['total']['saving_rate'] * 100:.1f}% / "
              f"少调 {roi['total']['saved_llm_calls']} 次模型")
        print(f"  档位占比: {roi['tier_share']}（对比 {roi['total']['decisions']} 单；"
              f"另有 {roi['total']['unattributed_decisions']} 单历史未归因，不计入 ROI）")
        print(f"  小模型独立={roi['cheap_model_is_distinct']}")
        print("✅ 真实 PG/Redis + 真实 DeepSeek 成本分级路由与 ROI 全链路通过")
        return 0
    finally:
        for p in (pa, pb, pc):
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
        _cleanup()
        print("=== 清理验证记录与临时进程 ===")
        print("✓ 已清理业务记录与 cost_events，未污染生产库")


if __name__ == "__main__":
    raise SystemExit(main())