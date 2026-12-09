"""指标端点测试：格式正确 + 标签基数受控。

标签基数是 Prometheus 最容易翻车的地方：把工单号/客户号做标签，
时序库几天就被打爆。这里专门锁住"路由参数必须归并成模板"。
"""
from fastapi.testclient import TestClient

from src.api import app
from src.metrics import inc, render


def test_render_follows_prometheus_text_format():
    """必须有 # HELP / # TYPE，值行形如 name{labels} value。"""
    inc("tickemate_tickets_total", {"expert": "logistics", "need_human": "false"})
    text = render()
    assert "# HELP tickemate_tickets_total" in text
    assert "# TYPE tickemate_tickets_total counter" in text
    assert 'tickemate_tickets_total{expert="logistics",need_human="false"}' in text
    assert "tickemate_uptime_seconds" in text


def test_metrics_endpoint_is_plain_text_prometheus():
    c = TestClient(app)
    r = c.get("/metrics")
    assert r.status_code == 200
    assert "text/plain" in r.headers["content-type"]
    assert "# TYPE" in r.text


def test_route_params_are_collapsed_to_template():
    """两个不同工单号的 /trace 请求，只能产生一个 path 标签。"""
    c = TestClient(app)
    c.get("/trace/T-LABEL-A")
    c.get("/trace/T-LABEL-B")
    text = c.get("/metrics").text
    assert 'path="/trace/{ticket_id}"' in text
    assert "T-LABEL-A" not in text and "T-LABEL-B" not in text, \
        "真实工单号绝不能进标签（基数爆炸）"


def test_health_exposes_cache_stats():
    c = TestClient(app)
    body = c.get("/health").json()
    assert {"size", "hits", "misses", "hit_rate"} <= set(body["cache"].keys())
