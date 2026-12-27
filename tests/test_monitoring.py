"""第⑩项监控告警：指标格式、滑动窗口、规则/面板指标完整性与 webhook 接收器。"""
from __future__ import annotations

import importlib.util
import json
import re
import socket
import threading
import time
from pathlib import Path

import pytest
import requests
import yaml

from src import metrics
from src.api import app
from src.db import init_db

ROOT = Path(__file__).resolve().parents[1]
METRIC_RE = re.compile(r"\btickemate_[a-z0-9_]+\b")


def _parse_exposition(text: str) -> dict[str, float]:
    """解析 Prometheus 文本格式并顺带校验 HELP/TYPE 成对与数值合法。"""
    helps, types, out = set(), set(), {}
    for line in text.splitlines():
        if line.startswith("# HELP "):
            helps.add(line.split()[2])
        elif line.startswith("# TYPE "):
            types.add(line.split()[2])
        elif line.strip():
            m = re.match(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{.*\})?\s+([-+0-9.eE]+)$", line)
            assert m, f"非法 exposition 行: {line}"
            val = float(m.group(3))
            full = f"{m.group(1)}{m.group(2) or ''}"
            out[full] = out.get(full, 0.0) + val
            if full != m.group(1):
                out[m.group(1)] = out.get(m.group(1), 0.0) + val
    assert helps == types, f"HELP/TYPE 不成对: {helps ^ types}"
    return out


def test_render_format_and_registered_metrics():
    text = metrics.render()
    parsed = _parse_exposition(text)
    assert "# HELP tickemate_tickets_total" in text, "无样本指标也要输出 HELP/TYPE 声明"
    assert "# TYPE tickemate_handoff_rate gauge" in text
    assert parsed["tickemate_uptime_seconds"] > 0
    assert "tickemate_handoff_rate" in parsed
    assert ("tickemate_estimated_cost_cny_total", (("model", "init"), ("stage", "init"))) \
        not in metrics._VALUES, "不应有成本伪初值污染序列"


def test_label_escaping_for_route_templates():
    """路由模板含花括号、引号、反斜杠时必须按 Prometheus 规范转义。"""
    assert metrics._fmt_labels([("path", "/experiments/{name}/start")]) \
        == '{path="/experiments/{name}/start"}'
    assert metrics._fmt_labels([("msg", 'a"b\\c\nd')]) \
        == '{msg="a\\"b\\\\c\\nd"}'


def test_handoff_rate_sliding_window_recovers():
    """转人工率必须能随服务改善回落，而不是累计值卡死。"""
    saved = list(metrics._HANDOFF_WINDOW)
    metrics._HANDOFF_WINDOW.clear()
    try:
        for _ in range(3):
            metrics.record_ticket_outcome(True)
        metrics.record_ticket_outcome(False)
        assert _parse_exposition(metrics.render())["tickemate_handoff_rate"] == 0.75
        for _ in range(7):
            metrics.record_ticket_outcome(False)
        # 3 转人工 / 11 总样本，窗口能随后续 7 单正常服务从 0.75 回落到 0.2727
        assert _parse_exposition(metrics.render())["tickemate_handoff_rate"] == round(3 / 11, 4)
        # 过期样本不参与窗口计算
        metrics._HANDOFF_WINDOW.clear()
        metrics._HANDOFF_WINDOW.append((time.time() - metrics.HANDOFF_WINDOW_SECONDS - 1, 1))
        metrics.record_ticket_outcome(False)
        assert _parse_exposition(metrics.render())["tickemate_handoff_rate"] == 0.0
    finally:
        metrics._HANDOFF_WINDOW.clear()
        metrics._HANDOFF_WINDOW.extend(saved)


def test_alert_rules_and_dashboard_reference_real_metrics():
    """告警与面板引用的每个 tickemate_* 指标都必须在 /metrics 注册暴露。"""
    exposed = set(metrics._HELP) | set(_parse_exposition(metrics.render()))
    alerts = yaml.safe_load((ROOT / "deploy/prometheus/alerts.yml").read_text(encoding="utf-8"))
    rules = [r for g in alerts["groups"] for r in g["rules"]]
    assert len(rules) >= 10
    for rule in rules:
        assert rule["labels"]["severity"] in ("critical", "warning")
        assert rule["annotations"].get("runbook"), f"{rule['alert']} 缺处置 runbook"
        referenced = set(METRIC_RE.findall(rule["expr"]))
        assert referenced <= exposed, f"{rule['alert']} 引用未暴露指标: {referenced - exposed}"

    dash = json.loads((ROOT / "deploy/grafana/dashboards/tickemate.json").read_text(encoding="utf-8"))
    assert len(dash["panels"]) >= 10
    for panel in dash["panels"]:
        for target in panel["targets"]:
            referenced = set(METRIC_RE.findall(target["expr"]))
            assert referenced <= exposed, f"面板 {panel['title']} 引用未暴露指标: {referenced - exposed}"


def test_compose_webhook_and_scrape_targets_not_dangling():
    """compose 中的抓取目标与 webhook 主机必须真实存在，杜绝悬空配置。"""
    base = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    mon = yaml.safe_load((ROOT / "docker-compose.monitoring.yml").read_text(encoding="utf-8"))
    services = set(base["services"]) | set(mon["services"])
    am = yaml.safe_load((ROOT / "deploy/alertmanager/alertmanager.yml").read_text(encoding="utf-8"))
    for receiver in am["receivers"]:
        for cfg in receiver.get("webhook_configs", []):
            host = cfg["url"].split("://", 1)[1].split("/", 1)[0].split(":")[0]
            assert host in services, f"Alertmanager webhook 主机 {host} 未在 compose 定义"
    prom = yaml.safe_load((ROOT / "deploy/prometheus/prometheus.yml").read_text(encoding="utf-8"))
    for job in prom["scrape_configs"]:
        for cfg in job.get("static_configs", []):
            for target in cfg["targets"]:
                host = target.split(":")[0]
                assert host in services or host == "localhost", f"抓取目标 {host} 未在 compose 定义"
    assert "alertmanager-webhook" in mon["services"]


def test_webhook_receiver_writes_alert_log(tmp_path: Path, monkeypatch):
    """真实起一个接收器实例，投递告警并核对日志落盘。"""
    log = tmp_path / "webhook.log"
    monkeypatch.setenv("ALERT_LOG_PATH", str(log))
    spec = importlib.util.spec_from_file_location(
        "webhook_receiver", ROOT / "deploy/alertmanager/webhook_receiver.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = mod.ThreadingHTTPServer(("127.0.0.1", port), mod.Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        assert requests.get(f"http://127.0.0.1:{port}/health", timeout=3).json()["ok"] is True
        payload = {"status": "firing", "alerts": [{"labels": {"alertname": "TickemateServiceDown"}}]}
        r = requests.post(f"http://127.0.0.1:{port}/alert", json=payload, timeout=3)
        assert r.status_code == 200 and r.json()["alerts"] == 1
        lines = log.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1
        assert "TickemateServiceDown" in lines[0]
    finally:
        srv.shutdown()
        srv.server_close()


def test_api_metrics_signals():
    """401、降级、自检/验链 gauge 必须在 /metrics 可观测。"""
    init_db(reset=True)
    from fastapi.testclient import TestClient
    with TestClient(app) as client:
        assert client.get("/metrics").status_code == 200
        c0 = client.get("/compliance/check").json()
        chain = client.get("/compliance/audit-verify").json()
        assert chain["ok"] is True
        parsed = _parse_exposition(client.get("/metrics").text)
        assert parsed["tickemate_compliance_check_failed"] == c0["summary"]["failed"]
        assert parsed["tickemate_audit_chain_broken"] == (
            len(chain.get("tampered", [])) + len(chain.get("chain_breaks", [])))
        from src.config import settings
        from src.logging_conf import log
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(settings, "auth_enabled", True)
            mp.setattr("src.security.allowed_keys", lambda: ["unit-test-key"])
            assert client.get("/prompts").status_code == 401
        parsed1 = _parse_exposition(client.get("/metrics").text)
        assert parsed1["tickemate_auth_failed_total"] >= 1
        log("warning", "监控单测降级信号")
        parsed2 = _parse_exposition(client.get("/metrics").text)
        assert parsed2["tickemate_fallback_total{level=\"warning\"}"] >= 1
