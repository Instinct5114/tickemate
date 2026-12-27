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
from collections import deque
from typing import Iterable

_START = time.time()
_LOCK = threading.Lock()

# (指标名, 排序后的标签元组) -> 数值
_VALUES: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
_HELP: dict[str, str] = {}
_KIND: dict[str, str] = {}

# 第⑩项：转人工率滑动窗口（10 分钟 / 最近 500 单），避免累计值在告警触发后永不回落
HANDOFF_WINDOW_SECONDS = 600
_HANDOFF_WINDOW: deque[tuple[float, int]] = deque(maxlen=500)


def record_ticket_outcome(need_human: bool) -> None:
    """每单处理完成后记一次结果，供转人工率滑动窗口计算。"""
    with _LOCK:
        _HANDOFF_WINDOW.append((time.time(), 1 if need_human else 0))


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


def _esc_label(v: str) -> str:
    """Prometheus exposition 标签值转义：反斜杠、双引号、换行必须转义。

    路由模板 path（如 /experiments/{name}/start）含花括号，未转义时
    Prometheus 解析器会把标签内的 } 误判为标签集结束。
    """
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _fmt_labels(labels: Iterable[tuple[str, str]]) -> str:
    pairs = list(labels)
    if not pairs:
        return ""
    inner = ",".join(f'{k}="{_esc_label(v)}"' for k, v in pairs)
    return "{" + inner + "}"


def render() -> str:
    """输出 Prometheus 文本格式（version 0.0.4 的裸文本子集）。"""
    set_gauge("tickemate_uptime_seconds", round(time.time() - _START, 3))
    now = time.time()
    with _LOCK:
        # 优先用 10 分钟滑动窗口（能随服务质量改善回落）；窗口无样本时回退累计推导
        recent = [(ts, h) for ts, h in _HANDOFF_WINDOW
                  if now - ts <= HANDOFF_WINDOW_SECONDS]
        if recent:
            rate = sum(h for _, h in recent) / len(recent)
        else:
            total = sum(v for (n, _), v in _VALUES.items()
                        if n == "tickemate_tickets_total")
            handoff = sum(v for (n, labels), v in _VALUES.items()
                          if n == "tickemate_tickets_total"
                          and ("need_human", "true") in labels)
            rate = handoff / total if total else 0.0
        _VALUES[("tickemate_handoff_rate", ())] = round(rate, 4)
        items = sorted(_VALUES.items(), key=lambda kv: (kv[0][0], kv[0][1]))

    # 已注册指标即使尚无样本也输出 HELP/TYPE，保证 /metrics 首屏可见完整清单，
    # 便于校验"告警规则引用的指标是否真的存在"；样本行只输出数值。
    lines: list[str] = []
    for name in sorted(_HELP):
        lines.append(f"# HELP {name} {_HELP[name]}")
        lines.append(f"# TYPE {name} {_KIND.get(name, 'counter')}")
    for (name, labels), value in items:
        lines.append(f"{name}{_fmt_labels(labels)} {value:g}")
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------ 预声明
register("tickemate_tickets_total", "累计处理工单数（按派单专家与是否转人工）")
register("tickemate_review_verdict_total", "审核 Agent 结论计数（按通过/打回与判据）")
register("tickemate_llm_calls_total", "LLM 调用次数（按阶段），用于成本可观测")
register("tickemate_cache_events_total", "结果缓存事件（hit/miss/skip）")
register("tickemate_http_requests_total", "HTTP 请求数（按路径与状态码）")
register("tickemate_uptime_seconds", "进程运行秒数", "gauge")

# ---- 第⑩项：告警所依赖的指标，全部对应真实埋点（不是摆设）
register("tickemate_experiment_assign_total", "灰度/A-B 分流命中数（按实验与变体）")
register("tickemate_cost_route_total", "成本路由档位命中数（按 tier）")
register("tickemate_llm_tokens_total", "LLM token 累计（按阶段/模型/类型）")
register("tickemate_estimated_cost_cny_total", "估算 LLM 费用累计，单位元（按阶段/模型）")
register("tickemate_prompt_version_applied_total", "按生效 prompt 版本处理的工单数")
register("tickemate_fallback_total", "warning/error 级降级与异常次数（按级别）")
register("tickemate_auth_failed_total", "鉴权失败次数（401）")
register("tickemate_rate_limited_total", "限流拒绝次数（429）")
register("tickemate_guardrail_rollback_total", "实验护栏自动回滚次数")
register("tickemate_cost_saving_rate", "相对标准档基线的成本节省率", "gauge")
register("tickemate_estimated_cost_saved_cny", "相对基线的累计节省额（元）", "gauge")
register("tickemate_handoff_rate", "最近 10 分钟滑动窗口转人工率（无窗口样本时按累计推导）", "gauge")
register("tickemate_audit_chain_broken", "审计哈希链异常数（断链/篡改）", "gauge")
register("tickemate_compliance_check_failed", "合规自检失败项数", "gauge")

# 低基数告警指标给零值初值，保证 /metrics 首屏可读且无流量时不误触发；
# 成本类 counter 不设伪初值（无序列即无费用，避免污染 increase 与面板图例）。
for _n, _labels in (
    ("tickemate_auth_failed_total", {}),
    ("tickemate_rate_limited_total", {}),
    ("tickemate_fallback_total", {"level": "warning"}),
    ("tickemate_fallback_total", {"level": "error"}),
    ("tickemate_guardrail_rollback_total", {}),
    ("tickemate_prompt_version_applied_total", {"prompt_version": "builtin"}),
    ("tickemate_handoff_rate", {}),
    ("tickemate_audit_chain_broken", {}),
    ("tickemate_compliance_check_failed", {}),
):
    _VALUES.setdefault((_n, tuple(sorted(_labels.items()))), 0.0)
