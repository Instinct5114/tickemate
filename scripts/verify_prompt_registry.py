#!/usr/bin/env python3
"""第⑨项一键真实联调：Prompt 注册表、版本切换、实验变体联动与审计链。

前置：docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
     并确认真实 PG/Redis 可用（python scripts/check_prod_deps.py）。

运行：
    DATABASE_URL=postgresql://tickemate:tickemate@127.0.0.1:5432/tickemate \
    REDIS_URL=redis://127.0.0.1:6379/0 DB_BACKEND=postgres CACHE_BACKEND=redis \
    RATE_LIMIT_BACKEND=redis CHECKPOINTER=postgres \
    python scripts/verify_prompt_registry.py

验证顺序：
  1. 真实 PG/Redis 后端 + 鉴权 + health 注册表摘要 + 内置基线
  2. 创建 v1/v2、激活互斥、旧版自动归档、sha256、跨实例一致、激活日志
  3. 真实节点渲染：从真实 PG 读到的版本正文确实进入模型 prompt（非仅标签）
  4. 第⑧项联动：实验变体 prompt_version 让两变体落到不同正文版本并归因
  5. 一键回滚 + 按版本效果报告 + 审计哈希链完整；清理测试数据
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
KEY_A = "verify-prompt-alpha-7a4c1e02"
KEY_B = "verify-prompt-beta-9d3f5b81"
V1 = "v-verify-1"
V2 = "v-verify-2"
EXP = "ab-verify-prompt"
TID = "T-PROMPT-VERIFY"
MARKER = "REAL-PG-REGISTRY-MARKER"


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
    with get_conn() as conn:
        conn.execute("DELETE FROM experiments WHERE name=?", (EXP,))
        conn.execute("UPDATE prompt_versions SET status='archived'"
                     " WHERE name='draft' AND status='active'")
        for v in (V1, V2):
            conn.execute("DELETE FROM prompt_versions WHERE version=?", (v,))
            conn.execute("DELETE FROM prompt_activation_log WHERE version=?", (v,))
        for table in ("feedback", "hard_cases", "decisions", "cost_events", "tickets"):
            conn.execute(f"DELETE FROM {table} WHERE ticket_id LIKE ?", (TID + "%",))


class _CaptureLLM:
    def __init__(self):
        self.prompts: list[str] = []

    def invoke(self, prompt, *a, **k):
        self.prompts.append(prompt if isinstance(prompt, str) else str(prompt))
        return MagicMock(content="已为您登记，稍后回复。")


def main() -> int:
    pa, pb = _spawn(_free_port()), _spawn(_free_port())
    base_a = f"http://127.0.0.1:{pa.args[pa.args.index('--port') + 1]}"
    base_b = f"http://127.0.0.1:{pb.args[pb.args.index('--port') + 1]}"
    ha = {"X-API-Key": KEY_A}
    hb = {"Authorization": f"Bearer {KEY_B}"}
    try:
        _wait_ready(base_a, pa)
        _wait_ready(base_b, pb)
        _cleanup()

        print("[1] 真实后端、鉴权与注册表基线")
        h = requests.get(base_a + "/health", timeout=5).json()
        assert h["storage"]["backend"] == "postgres"
        assert h["cache"]["backend"] == "redis" and h["rate_limit"]["backend"] == "redis"
        assert h["prompt_registry"]["registered"] >= 3
        assert requests.get(base_a + "/prompts", timeout=5).status_code == 401
        ov = requests.get(base_b + "/prompts", headers=hb, timeout=5).json()
        assert {v["name"] for v in ov["versions"]} == {"classify", "draft", "selfcheck"}
        assert all(v["status"] == "builtin" for v in ov["versions"])
        print("    backend=postgres/redis，401/200 正确，3 个内置基线已登记")

        print("[2] 创建版本、激活互斥与跨实例一致")
        base = requests.get(base_a + "/prompts/versions/draft/builtin", headers=ha,
                            timeout=5).json()["content"]
        for ver, tag in ((V1, "V1"), (V2, "V2")):
            r = requests.post(base_a + "/prompts/versions", headers=ha, json={
                "name": "draft", "version": ver,
                "content": base + f"\n【版本标识】{MARKER}-{tag}",
                "changelog": f"联调版本 {tag}"}, timeout=5)
            assert r.status_code == 200 and r.json()["status"] == "draft", r.text
        bad = requests.post(base_b + "/prompts/versions", headers=hb, json={
            "name": "draft", "version": "bad", "content": "太短"}, timeout=5)
        assert bad.status_code == 400, bad.text
        act = requests.post(base_a + f"/prompts/versions/draft/{V1}/activate",
                            headers=ha, timeout=5).json()
        assert act["active"]["draft"]["version"] == V1
        act2 = requests.post(base_b + f"/prompts/versions/draft/{V2}/activate",
                             headers=hb, timeout=5).json()
        assert act2["active"]["draft"]["version"] == V2
        detail = requests.get(base_a + f"/prompts/versions/draft/{V1}", headers=ha,
                              timeout=5).json()
        assert detail["status"] == "archived", "旧 active 必须自动归档"
        assert len(detail["content_sha256"]) == 64
        hv = requests.get(base_b + "/health", timeout=5).json()["prompt_registry"]
        assert hv["active"]["draft"]["version"] == V2, "跨实例生效版本不一致"
        hist = requests.get(base_a + "/prompts/history?name=draft", headers=ha,
                            timeout=5).json()["history"]
        assert [x["version"] for x in hist[:2]] == [V2, V1]
        print(f"    {V1}→{V2} 激活互斥，sha256 可查，两实例一致，激活日志 {len(hist)} 条")

        print("[3] 真实 PG 注册正文进入模型 prompt（不是只写标签）")
        from src.nodes import draft_node
        from src import prompt_registry as P
        resolved = P.resolve_all()
        assert resolved["resolved"]["draft"]["source"] == "active"
        assert MARKER in resolved["resolved"]["draft"]["content"]
        fake = _CaptureLLM()
        state = {
            "ticket_id": TID + "-RENDER", "raw_text": "退款多久到账", "category": "退款售后",
            "assigned_expert": "refund",
            "kb_hits": [{"text": "退款1-3个工作日到账", "source": "退款.md#到账", "score": 0.8}],
            "order_info": None, "tool_results": [], "missing_info": [], "trace": [],
            "prompt_versions": resolved,
        }
        with patch("src.nodes.settings.use_llm", True), \
             patch("src.nodes._llm_for", return_value=fake):
            draft_node(state)
        assert fake.prompts and MARKER in fake.prompts[0], "注册正文必须真进模型"
        print(f"    prompt_version={resolved['prompt_version']}，正文标识 {MARKER} 已进模型")

        print("[4] 第⑧项联动：实验变体切到不同正文版本并归因")
        r = requests.post(base_a + "/experiments", headers=ha, json={
            "name": EXP, "variants": [
                {"name": "control", "weight": 50, "prompt_version": ""},
                {"name": "treatment", "weight": 50, "prompt_version": V1},
            ]}, timeout=5)
        assert r.status_code == 200, r.text
        requests.post(base_a + f"/experiments/{EXP}/start?traffic_pct=100",
                      headers=ha, timeout=5)
        # 先下线全局 active，才能让 control 干净地落到 builtin
        requests.post(base_a + f"/prompts/versions/draft/{V2}/archive",
                      headers=ha, timeout=5)
        seen: dict[str, set[str]] = {}
        for i in range(20):
            out = requests.post((base_a if i % 2 == 0 else base_b) + "/tickets/process",
                                headers=(ha if i % 2 == 0 else hb),
                                json={"ticket_id": f"{TID}-{i}", "content": "退货政策是什么",
                                      "ab_key": f"{TID}-{i}"}, timeout=30).json()
            seen.setdefault(out["experiment"]["variant"], set()).add(out["prompt_version"])
        assert seen.get("control") == {"builtin"}, seen
        assert seen.get("treatment") == {f"draft:{V1}"}, seen
        rslv = requests.get(base_b + f"/prompts/resolve?override_version={V1}",
                            headers=hb, timeout=5).json()
        assert rslv["resolved"]["draft"]["source"] == "experiment_variant"
        print(f"    control→builtin，treatment→draft:{V1}（两实例一致）")

        print("[5] 回滚、版本效果报告与审计链")
        rb = requests.post(base_b + "/prompts/rollback?name=draft", headers=hb,
                           timeout=5).json()
        assert rb["rolled_back_to"] in (V1, V2), rb
        rep = requests.get(base_a + "/prompts/report", headers=ha, timeout=10).json()
        assert rep["total_samples"] >= 20
        assert {"builtin", f"draft:{V1}"} <= {v["prompt_version"] for v in rep["versions"]}
        chain = requests.get(base_a + "/compliance/audit-verify", headers=ha,
                             timeout=10).json()
        assert chain["ok"] is True, chain
        print(f"    回滚到 {rb['rolled_back_to']}，报告 {rep['total_samples']} 样本，"
              f"audit total={chain['total']} tampered=0 chain_breaks=0")
        print("✅ 第⑨项真实 PG/Redis + 双实例 Prompt 版本管理全链路通过")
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
