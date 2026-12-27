"""结构化日志与 Trace。

真实项目里 Agent 出问题，八成靠日志定位。两类东西分开写：
- 控制台日志：人类可读，看进展用；
- logs/trace.jsonl：一行一个事件，可被脚本统计、可被评测脚本回读。
"""
from __future__ import annotations

import json
import logging
import os
import threading
from collections import Counter
from datetime import datetime, timezone
from typing import Any

LOG_DIR = os.getenv("LOG_DIR", "./logs")
_lock = threading.Lock()


def setup_logging(level: str = "INFO") -> None:
    os.makedirs(LOG_DIR, exist_ok=True)
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )
    # 第三方库日志太吵，压到 WARNING
    for noisy in ("httpx", "httpcore", "openai", "urllib3", "chromadb"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def log(level: str, message: str, **fields: Any) -> None:
    """打一条日志，同时把字段写入 logs/app.jsonl。"""
    getattr(logging.getLogger("tickemate"), level.lower(), logging.getLogger("tickemate").info)(
        "%s %s", message, json.dumps(fields, ensure_ascii=False) if fields else ""
    )
    write_jsonl("app.jsonl", {"ts": _now(), "level": level, "msg": message, **fields})
    if level.lower() in ("warning", "error"):
        with _lock:
            fallback_counts()[f"{level.lower()}:{message}"] += 1
        # 第⑩项：降级/异常同步进 Prometheus，告警规则才有真实数据源
        from .metrics import inc
        inc("tickemate_fallback_total", {"level": level.lower()})


_FALLBACK_COUNTS: Counter | None = None


def fallback_counts() -> Counter:
    """进程内降级/异常计数，供 /health 暴露。

    异常降级虽然写了日志，但没人会盯着 jsonl 看；计数让"LLM 挂了几次、
    检索降级几次"变成可观测指标。
    """
    global _FALLBACK_COUNTS
    if _FALLBACK_COUNTS is None:
        _FALLBACK_COUNTS = Counter()
    return _FALLBACK_COUNTS


def write_jsonl(filename: str, record: dict) -> None:
    """追加一行 JSON 到 logs/<filename>。任何异常都吞掉，日志不该让主流程崩。"""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        path = os.path.join(LOG_DIR, filename)
        with _lock:
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        # 写日志本身失败不能递归调用 log()（会无限递归），静默是唯一安全选择；
        # 磁盘故障应由 infra 监控捕获，不属于应用层可处理范围。
        pass


def trace_event(ticket_id: str, node: str, **fields: Any) -> None:
    """记录一个节点事件，用于回放整条链路。"""
    write_jsonl("trace.jsonl", {"ts": _now(), "ticket_id": ticket_id, "node": node, **fields})


def read_trace(ticket_id: str | None = None) -> list[dict]:
    """回读 trace，用于调试和评测脚本统计。"""
    path = os.path.join(LOG_DIR, "trace.jsonl")
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ticket_id is None or rec.get("ticket_id") == ticket_id:
                out.append(rec)
    return out
