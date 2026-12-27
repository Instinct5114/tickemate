#!/usr/bin/env python3
"""第⑩项一键真实联调：指标完整性、告警触发路径、PromQL 规则与 webhook 投递。

前置：真实 PG/Redis 可用（python scripts/check_prod_deps.py），
     docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build

运行（Windows 用 set 逐行设置环境变量后 python scripts\\verify_monitoring.py）：
    DATABASE_URL=postgresql://tickemate:tickemate@127.0.0.1:5432/tickemate \\
    REDIS_URL=redis://127.0.0.1:6379/0 DB_BACKEND=postgres CACHE_BACKEND=redis \\
    RATE_LIMIT_BACKEND=redis CHECKPOINTER=postgres \\
    python scripts/verify_monitoring.py

验证顺序：
  1. 真实后端 + /metrics 格式 + 告警规则/面板引用指标 100% 已暴露 + compose 无悬空服务
  2. 401 鉴权失败、429 限流拒绝、warning 降级计数真实增长
  3. 工单/成本路由/灰度分流/Prompt 版本/转人工率窗口/ROI gauge 真实更新
  4. 护栏自动回滚 counter 增长
  5. 合规自检与审计链 gauge 与真实结果一致
  6. promtool check rules 校验 PromQL 语法（如本机 docker 可用）
  7. Alertmanager webhook 接收器真实投递并落盘
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
KEY_A = "verify-monitor-alpha-3c7e91b4"
# QPM=1 的限流实例使用每次运行唯一的 key，避免 Redis 共享配额跨运行残留
KEY_B = "verify-monitor-beta-" + uuid.uuid4().hex[:12]
EXP = "ab-verify-monitor"
TID = "T-MONITOR-VERIFY"
METRIC_RE = re.compile(r"\btickemate_[a-z0-9_]+\b")
LINE_RE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{.*\})?\s+([-+0-9.eE]+)$")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _spawn(port: int, qpm: int) -> subprocess.Popen:
    env = os.environ.copy()
    env.update({
        "AUTH_ENABLED": "1", "API_KEYS": f"{KEY_A},{KEY_B}", "DEMO_API_KEY": "",
        "CORS_ALLOW_ORIGINS": "http://127.0.0.1:8501",
        "RATE_LIMIT_ENABLED": "1", "RATE_LIMIT_QPM": str(qpm),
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
        conn.execute("DELETE FROM experiments WHERE name LIKE ?", (EXP + "%",))
        for table in ("feedback", "hard_cases", "decisions", "cost_events", "tickets"):
            conn.execute(f"DELETE FROM {table} WHERE ticket_id LIKE ?", (TID + "%",))


def _exposition(base: str) -> dict[str, float]:
    text = requests.get(base + "/metrics", timeout=5).text
    helps, types, out = set(), set(), {}
    for line in text.splitlines():
        if line.startswith("# HELP "):
            helps.add(line.split()[2])
        elif line.startswith("# TYPE "):
            types.add(line.split()[2])
        elif line.strip():
            m = LINE_RE.match(line)
            assert m, f"非法 exposition 行: {line}"
            val = float(m.group(3))
            full = f"{m.group(1)}{m.group(2) or ''}"
            out[full] = out.get(full, 0.0) + val
            if full != m.group(1):
                out[m.group(1)] = out.get(m.group(1), 0.0) + val
    assert helps == types, "HELP / TYPE 不成对"
    return {"parsed": out, "helps": helps, "text": text}


def _delta(before: dict[str, float], after: dict[str, float], key: str) -> float:
    return after.get(key, 0.0) - before.get(key, 0.0)


def main() -> int:
    pa, pb = _spawn(_free_port(), 120), _spawn(_free_port(), 1)
    base_a = f"http://127.0.0.1:{pa.args[pa.args.index('--port') + 1]}"
    base_b = f"http://127.0.0.1:{pb.args[pb.args.index('--port') + 1]}"
    ha = {"X-API-Key": KEY_A}
    hb = {"Authorization": f"Bearer {KEY_B}"}
    try:
        _wait_ready(base_a, pa)
        _wait_ready(base_b, pb)
        _cleanup()

        print("[1] 真实后端、/metrics 格式与规则/面板指标完整性")
        h = requests.get(base_a + "/health", timeout=5).json()
        assert h["storage"]["backend"] == "postgres"
        assert h["cache"]["backend"] == "redis" and h["rate_limit"]["backend"] == "redis"
        exp = _exposition(base_a)["helps"]
        alerts = yaml.safe_load((ROOT / "deploy/prometheus/alerts.yml").read_text(encoding="utf-8"))
        rules = [r for g in alerts["groups"] for r in g["rules"]]
        for rule in rules:
            refs = set(METRIC_RE.findall(rule["expr"]))
            assert refs <= exp, f"{rule['alert']} 引用未暴露指标 {refs - exp}"
            assert rule["annotations"].get("runbook")
        dash = json.loads((ROOT / "deploy/grafana/dashboards/tickemate.json").read_text(encoding="utf-8"))
        for panel in dash["panels"]:
            for target in panel["targets"]:
                refs = set(METRIC_RE.findall(target["expr"]))
                assert refs <= exp, f"面板 {panel['title']} 引用未暴露指标 {refs - exp}"
        base_compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
        mon_compose = yaml.safe_load((ROOT / "docker-compose.monitoring.yml").read_text(encoding="utf-8"))
        services = set(base_compose["services"]) | set(mon_compose["services"])
        am = yaml.safe_load((ROOT / "deploy/alertmanager/alertmanager.yml").read_text(encoding="utf-8"))
        for recv in am["receivers"]:
            for cfg in recv.get("webhook_configs", []):
                host = cfg["url"].split("://", 1)[1].split("/", 1)[0].split(":")[0]
                assert host in services, f"webhook 悬空服务: {host}"
        print(f"    backend=postgres/redis，{len(exp)} 个指标已声明，{len(rules)} 条规则与 "
              f"{len(dash['panels'])} 个面板指标 100% 可观测，webhook 服务存在")

        print("[2] 401 / 429 / warning 降级告警信号")
        before = _exposition(base_a)["parsed"]
        assert requests.get(base_a + "/prompts", timeout=5).status_code == 401
        assert requests.get(base_b + "/prompts", headers=hb, timeout=5).status_code == 200
        assert requests.get(base_b + "/prompts", headers=hb, timeout=5).status_code == 429
        after = _exposition(base_a)["parsed"]  # 401/429 与 fallback 都在 A 实例计数
        # 401 发生在 A；429 发生在 B，分别核对各自实例
        b_after = _exposition(base_b)["parsed"]
        assert _delta(before, after, "tickemate_auth_failed_total") >= 1
        assert b_after.get("tickemate_rate_limited_total", 0) >= 1
        assert after.get('tickemate_fallback_total{level="warning"}', 0) >= 1
        assert b_after.get('tickemate_fallback_total{level="warning"}', 0) >= 1
        fb_key = 'tickemate_fallback_total{level="warning"}'
        print(f"    auth_failed={after['tickemate_auth_failed_total']:g} "
              f"rate_limited={b_after['tickemate_rate_limited_total']:g} "
              f"fallback_warning={after.get(fb_key, 0):g}")

        print("[3] 工单、成本路由、灰度/Prompt 归因与转人工率窗口")
        r = requests.post(base_a + "/experiments", headers=ha, json={
            "name": EXP, "variants": [
                {"name": "control", "weight": 50, "tier_mode": "balanced"},
                {"name": "treatment", "weight": 50, "tier_mode": "aggressive"}]}, timeout=5)
        assert r.status_code == 200, r.text
        requests.post(base_a + f"/experiments/{EXP}/start?traffic_pct=100", headers=ha, timeout=5)
        before = _exposition(base_a)["parsed"]
        for i in range(12):
            out = requests.post(base_a + "/tickets/process", headers=ha, json={
                "ticket_id": f"{TID}-{i}", "content": "退货政策是什么",
                "ab_key": f"{TID}-{i}"}, timeout=30).json()
            assert out["experiment"]["experiment"] == EXP
        roi = requests.get(base_a + "/cost/roi", headers=ha, timeout=5).json()
        after = _exposition(base_a)["parsed"]
        assert _delta(before, after, "tickemate_tickets_total") >= 12
        assert _delta(before, after, "tickemate_cost_route_total") >= 12
        assert _delta(before, after, "tickemate_experiment_assign_total") >= 12
        assert _delta(before, after, "tickemate_prompt_version_applied_total") >= 12
        assert "tickemate_handoff_rate" in after
        # 无 always_standard 实测基线时不虚报 ROI gauge（第⑥项口径）
        has_base = roi["baseline"]["available"]
        assert ("tickemate_cost_saving_rate" in after) == has_base
        assert ("tickemate_estimated_cost_saved_cny" in after) == has_base
        print(f"    tickets +{_delta(before, after, 'tickemate_tickets_total'):g}，"
              f"handoff_rate={after['tickemate_handoff_rate']:g}，"
              f"roi_baseline={has_base}")

        print("[4] 实验护栏自动回滚 counter")
        requests.post(base_a + f"/experiments/{EXP}/rollback?reason=监控联调切换",
                      headers=ha, timeout=5)
        name = EXP + "-guard"
        requests.post(base_a + "/experiments", headers=ha, json={
            "name": name, "variants": [
                {"name": "control", "weight": 50, "tier_mode": "balanced"},
                {"name": "treatment", "weight": 50, "tier_mode": "aggressive"}],
            "primary_metric": "need_human_rate",
            "guardrails": {"min_samples": 8, "max_need_human_rate": 0.01,
                           "min_lift": 0.5}}, timeout=5)
        requests.post(base_a + f"/experiments/{name}/start?traffic_pct=100", headers=ha, timeout=5)
        before = _exposition(base_a)["parsed"]
        for i in range(20):
            requests.post(base_a + "/tickets/process", headers=ha, json={
                "ticket_id": f"{TID}-G{i}", "content": "我要投诉人工处理",
                "ab_key": f"{TID}-G{i}"}, timeout=30)
        after = _exposition(base_a)["parsed"]
        assert _delta(before, after, "tickemate_guardrail_rollback_total") >= 1, \
            "护栏越界未触发自动回滚 counter"
        from src.db import get_conn
        with get_conn() as conn:
            conn.execute("DELETE FROM experiments WHERE name=?", (name,))
        print(f"    guardrail_rollback_total +{_delta(before, after, 'tickemate_guardrail_rollback_total'):g}")

        print("[5] 合规自检与审计链 gauge")
        chk = requests.get(base_a + "/compliance/check", headers=ha, timeout=5).json()
        chain = requests.get(base_a + "/compliance/audit-verify", headers=ha, timeout=5).json()
        parsed = _exposition(base_a)["parsed"]
        assert parsed["tickemate_compliance_check_failed"] == chk["summary"]["failed"]
        assert parsed["tickemate_audit_chain_broken"] == (
            len(chain.get("tampered", [])) + len(chain.get("chain_breaks", [])))
        print(f"    compliance_failed={chk['summary']['failed']:g} "
              f"audit_chain_broken={parsed['tickemate_audit_chain_broken']:g}")

        print("[6] promtool 校验 PromQL 规则语法")
        try:
            proc = subprocess.run(
                ["docker", "run", "--rm", "--entrypoint", "promtool",
                 "-v", str(ROOT / "deploy/prometheus") + ":/etc/prometheus",
                 "prom/prometheus:v2.54.1", "check", "rules", "/etc/prometheus/alerts.yml"],
                capture_output=True, text=True, timeout=180)
            assert proc.returncode == 0, proc.stdout + proc.stderr
            print("    " + " | ".join(x.strip() for x in proc.stdout.splitlines() if x.strip())[-220:])
        except (OSError, subprocess.SubprocessError) as e:
            print(f"    SKIP（docker/promtool 不可用，已做静态指标完整性校验）：{type(e).__name__}")

        print("[7] Alertmanager webhook 接收器真实投递")
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "webhook.log"
            spec = importlib.util.spec_from_file_location(
                "webhook_receiver", ROOT / "deploy/alertmanager/webhook_receiver.py")
            mod = importlib.util.module_from_spec(spec)
            assert spec and spec.loader
            os.environ["ALERT_LOG_PATH"] = str(log)
            spec.loader.exec_module(mod)
            port = _free_port()
            srv = mod.ThreadingHTTPServer(("127.0.0.1", port), mod.Handler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                payload = {"status": "firing",
                           "alerts": [{"labels": {"alertname": "TickemateServiceDown"}}]}
                r = requests.post(f"http://127.0.0.1:{port}/alert", json=payload, timeout=3)
                assert r.status_code == 200 and r.json()["alerts"] == 1
                assert "TickemateServiceDown" in log.read_text(encoding="utf-8")
            finally:
                srv.shutdown()
                srv.server_close()
        print("    告警已投递并落盘，未静默丢弃")
        print("✅ 第⑩项真实 PG/Redis + 双实例监控告警全链路通过")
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
