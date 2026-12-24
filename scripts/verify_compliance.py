#!/usr/bin/env python3
"""第⑦项一键真实联调：默认鉴权 + 全量审计链 + PII 脱敏 + 留存删除 + 合规自检。

前置：先执行 docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
     并执行 python scripts/check_prod_deps.py 确认真实 PG/Redis 可用。

本脚本自动起两个 uvicorn 实例，共享同一 PG/Redis，顺序验证：
  1. 无 key / 错 key → 401；X-API-Key 与 Bearer → 200；公开端点放行
  2. /health 四项真实后端 + auth.enabled=true，/compliance/check 全绿
  3. 带明文手机号的工单进链路后响应与落库均无明文 PII
  4. /audit/events 记录 actor 指纹而非明文 key，/compliance/audit-verify 链完整
  5. /compliance/purge?dry_run=true 与 /compliance/delete-subject 生效且审计保留
  6. 清理临时进程与业务记录；审计按合规要求保留（不删哈希链）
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
TID = "T-COMPLIANCE-VERIFY"
KEY_A = "verify-key-alpha-7f3a91c2"
KEY_B = "verify-key-beta-9d2e4b80"
PHONE = "13812345678"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _spawn(port: int) -> subprocess.Popen:
    env = os.environ.copy()
    env.update({
        "AUTH_ENABLED": "1",
        "API_KEYS": f"{KEY_A},{KEY_B}",
        "DEMO_API_KEY": "",
        "CORS_ALLOW_ORIGINS": "http://127.0.0.1:8501",
        "RATE_LIMIT_ENABLED": "1",
        "RATE_LIMIT_QPM": "60",
        "USE_LLM": "0",
        "CACHE_ENABLED": "0",
        "EMBEDDING_BACKEND": "keyword",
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


def _cleanup_business() -> None:
    from src.db import get_conn
    with get_conn() as conn:
        for table in ("cost_events", "hard_cases", "feedback", "decisions", "tickets"):
            conn.execute(f"DELETE FROM {table} WHERE ticket_id = ?", (TID,))


def main() -> int:
    pa, pb = _spawn(_free_port()), _spawn(_free_port())
    base_a = f"http://127.0.0.1:{pa.args[pa.args.index('--port') + 1]}"
    base_b = f"http://127.0.0.1:{pb.args[pb.args.index('--port') + 1]}"
    ha = {"X-API-Key": KEY_A}
    hb = {"Authorization": f"Bearer {KEY_B}"}
    try:
        _wait_ready(base_a, pa)
        _wait_ready(base_b, pb)
        print("[1] 公开端点与真实后端")
        h = requests.get(base_a + "/health", timeout=5).json()
        assert h["auth"]["enabled"] is True and h["auth"]["key_count"] == 2
        assert h["storage"]["backend"] == "postgres"
        assert h["storage"]["checkpointer_info"]["backend"] == "postgres"
        assert h["cache"]["backend"] == "redis" and h["rate_limit"]["backend"] == "redis"
        assert h["fallbacks"] == {}
        assert requests.get(base_a + "/metrics", timeout=5).status_code == 200
        print(f"    auth={h['auth']} backend=postgres/redis fallbacks={{}}")

        print("[2] 鉴权：无 key / 错 key 401，X-API-Key / Bearer 200（两实例）")
        assert requests.get(base_a + "/audit/events", timeout=5).status_code == 401
        assert requests.get(base_a + "/audit/events", headers={"X-API-Key": "wrong"},
                            timeout=5).status_code == 401
        assert requests.get(base_a + "/audit/events", headers=ha, timeout=5).status_code == 200
        assert requests.get(base_b + "/audit/events", headers=hb, timeout=5).status_code == 200
        r = requests.post(base_a + "/tickets/process",
                          json={"ticket_id": TID, "content": "退款多久到账"},
                          timeout=5)
        assert r.status_code == 401, "写端点无 key 必须 401"

        print("[3] 合规自检 /compliance/check")
        chk = requests.get(base_a + "/compliance/check", headers=ha, timeout=10).json()
        assert chk["ok"] is True, chk["items"]
        assert chk["summary"] == {"passed": 9, "failed": 0, "skipped": 0, "total": 9}
        print(f"    {chk['summary']['passed']}/{chk['summary']['total']} 项通过（skipped=0）："
              + ", ".join(x["id"] for x in chk["items"]))

        print("[4] PII 入口脱敏 + 落库无明文")
        out = requests.post(base_a + "/tickets/process", headers=ha,
                            json={"ticket_id": TID,
                                  "content": f"我的手机号是 {PHONE}，退款多久到账"},
                            timeout=60).json()
        assert PHONE not in str(out), "响应里出现明文 PII"
        from src.db import get_conn
        with get_conn() as conn:
            for table, col in (("tickets", "content"), ("decisions", "query")):
                vals = conn.execute(
                    f"SELECT {col} FROM {table} WHERE ticket_id = ?", (TID,)
                ).fetchall()
                assert all(PHONE not in (v[0] or "") for v in vals), f"{table}.{col} 含明文 PII"
        print("    响应/工单/决策快照均无明文手机号")

        print("[5] 审计留痕与哈希链（跨实例共享 PG）")
        ev = requests.get(base_a + "/audit/events", headers=ha,
                          params={"limit": 100}, timeout=10).json()
        hits = [e for e in ev["events"] if e["target"] == TID]
        assert hits, "审计中未找到该工单的操作记录"
        for e in hits:
            assert KEY_A not in str(e) and KEY_B not in str(e), "审计里出现明文 API Key"
            assert PHONE not in str(e), "审计里出现明文 PII"
        chain = requests.get(base_b + "/compliance/audit-verify", headers=hb,
                             timeout=10).json()
        assert chain["ok"] is True, chain
        print(f"    audit total={chain['total']} tampered=0 chain_breaks=0，actor 仅指纹")

        print("[6] 留存预览与主体删除（审计保留）")
        prev = requests.post(base_a + "/compliance/purge?dry_run=true", headers=ha,
                             timeout=10).json()
        assert prev["dry_run"] is True
        deleted = requests.post(base_a + "/compliance/delete-subject", headers=ha,
                                params={"ticket_id": TID, "actor": "key:verify"},
                                timeout=10).json()
        assert deleted["total"] >= 2
        with get_conn() as conn:
            assert conn.execute("SELECT COUNT(*) FROM tickets WHERE ticket_id=?",
                                (TID,)).fetchone()[0] == 0
        assert requests.get(base_a + "/compliance/audit-verify", headers=ha,
                            timeout=10).json()["ok"] is True
        print(f"    业务删除 {deleted['total']} 行，审计哈希链仍完整")
        print("✅ 第⑦项真实 PG/Redis + 双实例安全合规全链路通过（审计按合规要求保留）")
        return 0
    finally:
        for p in (pa, pb):
            p.terminate()
        for p in (pa, pb):
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
        _cleanup_business()


if __name__ == "__main__":
    sys.exit(main())
