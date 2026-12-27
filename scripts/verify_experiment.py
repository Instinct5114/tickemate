#!/usr/bin/env python3
"""第⑧项一键真实联调：灰度分桶、渐进放量、A/B 指标、护栏自动回滚与一键回滚。

前置：docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
     并确认真实 PG/Redis 可用（python scripts/check_prod_deps.py）。

运行：
    DATABASE_URL=postgresql://tickemate:tickemate@127.0.0.1:5432/tickemate \
    REDIS_URL=redis://127.0.0.1:6379/0 DB_BACKEND=postgres CACHE_BACKEND=redis \
    RATE_LIMIT_BACKEND=redis CHECKPOINTER=postgres \
    python scripts/verify_experiment.py

验证顺序：
  1. 真实 PG/Redis 后端 + 无 key 401 / 带 key 200
  2. 创建实验 → 10% 灰度 → 100% 放量，验证分桶稳定、跨实例一致
  3. 纯政策工单在两变体产生真实档位差异（control=cheap / treatment=rule）
  4. 归因指标报告与护栏自动回滚（treatment 转人工率越界）
  5. 一键人工回滚 + 审计哈希链完整；清理业务记录与实验，保留审计
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
KEY_A = "verify-exp-alpha-5c1e9a04"
KEY_B = "verify-exp-beta-3b7d2f18"
EXP_AUTO = "ab-verify-guardrail"
EXP_MANUAL = "ab-verify-manual"
TID = "T-EXP-VERIFY"
VARIANTS = [
    {"name": "control", "weight": 50, "tier_mode": "balanced"},
    {"name": "treatment", "weight": 50, "tier_mode": "aggressive"},
]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _spawn(port: int) -> subprocess.Popen:
    env = os.environ.copy()
    env.update({
        "AUTH_ENABLED": "1", "API_KEYS": f"{KEY_A},{KEY_B}", "DEMO_API_KEY": "",
        "CORS_ALLOW_ORIGINS": "http://127.0.0.1:8501",
        "RATE_LIMIT_ENABLED": "1", "RATE_LIMIT_QPM": "120",
        "USE_LLM": "0", "CACHE_ENABLED": "0", "EMBEDDING_BACKEND": "keyword",
    })
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "src.api:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _wait_ready(base: str, proc: subprocess.Popen) -> None:
    for _ in range(60):
        if proc.poll() is not None:
            raise RuntimeError(f"实例启动失败（code={proc.returncode}）：{base}")
        try:
            if requests.get(base + "/health", timeout=2).ok:
                return
        except requests.RequestException:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"60 秒内未就绪：{base}")


def _cleanup() -> None:
    from src.db import get_conn
    from src.storage import resolve_backend
    with get_conn() as conn:
        conn.execute("DELETE FROM experiments WHERE name IN (?,?)", (EXP_AUTO, EXP_MANUAL))
        for table in ("feedback", "hard_cases", "decisions", "cost_events", "tickets"):
            conn.execute(f"DELETE FROM {table} WHERE ticket_id LIKE ?", (TID + "%",))
        # 重复验收时 PostgresSaver 若残留同 ticket_id 的 conversation，会被当成
        # 「多轮上下文」强制 standard，使实验档位覆盖失效；清理本脚本的 thread。
        if resolve_backend() == "postgres":
            ckpt_tables = ("checkpoint_writes", "checkpoint_blobs", "checkpoints")
        else:
            ckpt_tables = tuple(
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            )
        for table in ckpt_tables:
            if table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
                conn.execute(f"DELETE FROM {table} WHERE thread_id LIKE ?", (TID + "%",))


def main() -> int:
    pa, pb = _spawn(_free_port()), _spawn(_free_port())
    base_a = f"http://127.0.0.1:{pa.args[pa.args.index('--port') + 1]}"
    base_b = f"http://127.0.0.1:{pb.args[pb.args.index('--port') + 1]}"
    ha = {"X-API-Key": KEY_A}
    hb = {"Authorization": f"Bearer {KEY_B}"}
    try:
        _wait_ready(base_a, pa)
        _wait_ready(base_b, pb)

        print("[1] 真实后端与鉴权")
        h = requests.get(base_a + "/health", timeout=5).json()
        assert h["storage"]["backend"] == "postgres"
        assert h["cache"]["backend"] == "redis" and h["rate_limit"]["backend"] == "redis"
        assert h["fallbacks"] == {}
        assert h["experiment"]["active"] is False
        assert requests.get(base_a + "/experiments", timeout=5).status_code == 401
        assert requests.get(base_b + "/experiments", headers=hb, timeout=5).status_code == 200
        print("    backend=postgres/redis，401/200 正确，experiment.active=False")

        print("[2] 创建实验 → 10% 灰度 → 100% 放量，分桶跨实例稳定")
        _cleanup()
        r = requests.post(base_a + "/experiments", headers=ha, json={
            "name": EXP_AUTO, "variants": VARIANTS,
            "primary_metric": "need_human_rate",
            "guardrails": {"min_samples": 10, "max_need_human_rate": 0.2},
        }, timeout=5)
        assert r.status_code == 200, r.text
        assert requests.post(base_a + f"/experiments/{EXP_AUTO}/start?traffic_pct=10",
                             headers=ha, timeout=5).json()["traffic_pct"] == 10
        from src.experiment import bucket
        key10 = next(f"{TID}-C{i}" for i in range(200)
                     if bucket(f"{TID}-C{i}", EXP_AUTO) < 10)
        out_a = requests.post(base_a + "/tickets/process", headers=ha,
                              json={"ticket_id": key10, "content": "退货政策是什么",
                                    "ab_key": key10}, timeout=30).json()
        out_b = requests.post(base_b + "/tickets/process", headers=hb,
                              json={"ticket_id": key10 + "-B", "content": "退货政策是什么",
                                    "ab_key": key10}, timeout=30).json()
        assert out_a["experiment"]["experiment"] == EXP_AUTO
        assert out_a["experiment"]["variant"] == out_b["experiment"]["variant"], "跨实例分桶不一致"
        first_variant = out_a["experiment"]["variant"]
        assert requests.post(base_a + f"/experiments/{EXP_AUTO}/traffic?traffic_pct=100",
                             headers=ha, timeout=5).json()["traffic_pct"] == 100
        out_full = requests.post(base_a + "/tickets/process", headers=ha,
                                 json={"ticket_id": key10 + "-F", "content": "退货政策是什么",
                                       "ab_key": key10}, timeout=30).json()
        assert out_full["experiment"]["variant"] == first_variant, "放量后已入灰度桶发生翻转"
        print(f"    ab_key={key10} 固定变体={first_variant}，两实例一致，放量不翻桶")

        print("[3] 实验档位覆盖产生真实业务差异")
        seen = {}
        for i in range(12):
            out = requests.post(base_a + "/tickets/process", headers=ha,
                                json={"ticket_id": f"{TID}-D{i}", "content": "退货政策是什么",
                                      "ab_key": f"{TID}-D{i}"}, timeout=30).json()
            seen.setdefault(out["experiment"]["variant"], set()).add(out["cost"]["tier"])
        assert seen.get("control") == {"cheap"}, seen
        assert seen.get("treatment") == {"rule"}, seen
        print(f"    control→cheap，treatment→rule（真实档位差异）")

        print("[4] A/B 指标报告 + 护栏自动回滚")
        from src.db import save_decision
        for v, n, handoff in (("control", 6, 0), ("treatment", 6, 6)):
            for i in range(n):
                save_decision(ticket_id=f"{TID}-G-{v}-{i}", query="退款多久到账",
                              confidence=0.9, need_human=(i < handoff),
                              cost_cny=0.001, experiment_name=EXP_AUTO, variant=v)
        rep = requests.get(base_a + f"/experiments/{EXP_AUTO}/report",
                           headers=ha, timeout=10).json()
        assert rep["sufficient_samples"] is True and rep["total_samples"] >= 12
        assert rep["comparisons"][0]["p_value"] < 0.05, rep["comparisons"]
        chk = requests.post(base_b + f"/experiments/{EXP_AUTO}/guardrail-check",
                            headers=hb, timeout=10).json()
        assert chk["rolled_back"] is True and chk["breaches"], chk
        detail = requests.get(base_a + f"/experiments/{EXP_AUTO}", headers=ha,
                              timeout=10).json()["experiment"]
        assert detail["status"] == "rolled_back" and detail["traffic_pct"] == 0
        assert requests.get(base_a + "/health", timeout=5).json()["experiment"]["active"] is False
        print(f"    样本 {rep['total_samples']}，p={rep['comparisons'][0]['p_value']}，"
              f"护栏越界自动回滚，流量归零")

        print("[5] 一键人工回滚 + 审计链完整")
        requests.post(base_a + "/experiments", headers=ha, json={
            "name": EXP_MANUAL, "variants": VARIANTS}, timeout=5)
        requests.post(base_a + f"/experiments/{EXP_MANUAL}/start?traffic_pct=50",
                      headers=ha, timeout=5)
        rb = requests.post(base_b + f"/experiments/{EXP_MANUAL}/rollback?reason=人工验收回滚",
                           headers=hb, timeout=5).json()
        assert rb["status"] == "rolled_back" and rb["traffic_pct"] == 0
        chain = requests.get(base_a + "/compliance/audit-verify", headers=ha,
                             timeout=10).json()
        assert chain["ok"] is True
        print(f"    人工回滚成功，audit total={chain['total']} tampered=0 chain_breaks=0")
        print("✅ 第⑧项真实 PG/Redis + 双实例灰度/A-B 全链路通过")
        return 0
    finally:
        for p in (pa, pb):
            p.terminate()
        for p in (pa, pb):
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
        _cleanup()


if __name__ == "__main__":
    sys.exit(main())
