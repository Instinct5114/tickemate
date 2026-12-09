"""极简指标注册表 + Prometheus 文本暴露格式（零依赖）。

为什么不直接用 prometheus_client：
本项目的一条硬约定是"不装任何东西也能把全链路跑起来"（离线兜底、断网可跑、
容器内不下载模型）。为了一个 /metrics 端点引入一个新依赖，收益不值得。
Prometheus 的文本格式本身极简单，手写二十行就够用，而且能把格式讲清楚：

    # HELP tickemate_tickets_total 累计处理工单数
    # TYPE tickemate_tickets_total counter
    tickemate_tickets_total{expert="logistics",need_human="false"} 12

指标设计的取舍（面试常问"你怎么定指标"）：
- 只做 counter/gauge，不做 histogram。工单量小时分位数没有统计意义，
  先保证"能看见"，等有真实流量再加桶。
- 标签基数必须可控：expert 只有 5 个值、need_human 只有 2 个值，
  绝不会因为客户 ID 进标签把时序库打爆。**永远不要把 trace_id/客户号做标签**。
"""
from __future__ import annotations

import threading
import time
from typing import Iterable

_START = time.time()
_LOCK = threading.Lock()

# (指标名, 排序后的标签元组) -> 数值
_VALUES: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
_HELP: dict[str, str] = {}
_KIND: dict[str, str] = {}


def register(name: str, help_text: str, kind: str = "counter") -> None:
    """声明指标元信息。重复注册无副作用（幂等）。"""
    _HELP.setdefault(name, help_text)
    _KIND.setdefault(name, kind)


def inc(name: str, labels: dict | None = None, value: float = 1.0) -> None:
    """计数器自增。labels 值统一转 str（Prometheus 标签只能是字符串）。"""
    key = (name, tuple(sorted((str(k), str(v)) for k, v in (labels or {}).items())))
    with _LOCK:
        _VALUES[key] = _VALUES.get(key, 0.0) + value


def set_gauge(name: str, value: float, labels: dict | None = None) -> None:
    """瞬时值（如在线时长、缓存条目数）。"""
    key = (name, tuple(sorted((str(k), str(v)) for k, v in (labels or {}).items())))
    with _LOCK:
        _VALUES[key] = value


def snapshot() -> dict[str, float]:
    """给 /health 用的扁平视图：{指标{标签串}: 值}。"""
    with _LOCK:
        items = list(_VALUES.items())
    out: dict[str, float] = {}
    for (name, labels), v in items:
        suffix = ",".join(f"{k}={val}" for k, val in labels)
        out[f"{name}{{{suffix}}}" if suffix else name] = v
    return out


def _fmt_labels(labels: Iterable[tuple[str, str]]) -> str:
    pairs = list(labels)
    if not pairs:
        return ""
    inner = ",".join(f'{k}="{v}"' for k, v in pairs)
    return "{" + inner + "}"


def render() -> str:
    """输出 Prometheus 文本格式（version 0.0.4 的裸文本子集）。"""
    set_gauge("tickemate_uptime_seconds", round(time.time() - _START, 3))
    with _LOCK:
        items = sorted(_VALUES.items(), key=lambda kv: (kv[0][0], kv[0][1]))

    lines: list[str] = []
    seen: set[str] = set()
    for (name, labels), value in items:
        if name not in seen:
            seen.add(name)
            if name in _HELP:
                lines.append(f"# HELP {name} {_HELP[name]}")
            lines.append(f"# TYPE {name} {_KIND.get(name, 'counter')}")
        lines.append(f"{name}{_fmt_labels(labels)} {value:g}")
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------ 预声明
register("tickemate_tickets_total", "累计处理工单数（按派单专家与是否转人工）")
register("tickemate_review_verdict_total", "审核 Agent 结论计数（按通过/打回与判据）")
register("tickemate_llm_calls_total", "LLM 调用次数（按阶段），用于成本可观测")
register("tickemate_cache_events_total", "结果缓存事件（hit/miss/skip）")
register("tickemate_http_requests_total", "HTTP 请求数（按路径与状态码）")
register("tickemate_uptime_seconds", "进程运行秒数", "gauge")
