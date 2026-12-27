"""灰度发布与 A/B 实验（第⑧项）：稳定分桶、渐进放量、指标归因与护栏自动回滚。

设计原则：
- **分流确定性**：sha256(实验名 + 分桶键) 取模 100，跨进程/重启稳定，
  同一客户不会在 control / treatment 之间来回跳；
- **渐进放量不翻桶**：traffic_pct 控制进入实验的 bucket 区间（0..pct-1），
  变体选择用独立 salt 再算一次 bucket，因此从 10% 提到 50% 时
  已入灰度的客户仍留在原变体；
- **安全护栏优先**：实验只覆盖成本路由档位/提示词版本标签，
  高风险信号仍由 cost_router 强制 standard，绝不为了实验牺牲质量；
- **不虚报结论**：样本不足明确输出"样本不足"，护栏越界自动回滚并留审计。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timezone
from typing import Any

from . import audit
from .db import get_conn
from .logging_conf import log

VALID_STATUS = ("draft", "running", "paused", "rolled_back", "completed")
PRIMARY_METRICS = (
    "adopted_rate", "need_human_rate", "avg_edit_ratio", "avg_cost_cny", "avg_confidence",
)
# lower_better=True 表示指标越低越好（护栏与 lift 方向据此判定）
METRIC_DIRECTION = {
    "adopted_rate": False,
    "avg_confidence": False,
    "need_human_rate": True,
    "avg_edit_ratio": True,
    "avg_cost_cny": True,
}
DEFAULT_GUARDRAILS = {
    "min_samples": 20,          # 触发护栏判定所需的最小总样本
    "max_need_human_rate": 0.35,
    "max_avg_cost_cny": 0.05,
    "max_avg_edit_ratio": 0.50,
    "min_lift": -0.05,          # 主指标相对对照的最小可接受改善
}
_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{2,64}$")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _jdump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _jload(raw: Any, fallback: Any) -> Any:
    try:
        return json.loads(raw or "")
    except (TypeError, ValueError):
        return fallback


def bucket(assign_key: str, salt: str) -> int:
    """稳定分桶 0..99：仅依赖 (salt, assign_key)，与调用顺序、实例无关。"""
    digest = hashlib.sha256(f"{salt}:{assign_key}".encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % 100


def _normalize(row: Any) -> dict:
    d = dict(row)
    d["variants"] = _jload(d.get("variants"), [])
    d["guardrails"] = {**DEFAULT_GUARDRAILS, **_jload(d.get("guardrails"), {})}
    return d


def _validate_variants(variants: Any, baseline: str) -> list[dict]:
    if not isinstance(variants, list) or len(variants) < 2:
        raise ValueError("A/B 实验至少需要 2 个变体")
    names: set[str] = set()
    total = 0
    clean: list[dict] = []
    for v in variants:
        if not isinstance(v, dict):
            raise ValueError("变体必须是对象")
        name = str(v.get("name") or "").strip()
        if not _NAME_RE.match(name) or name in names:
            raise ValueError(f"变体名非法或重复：{name!r}")
        names.add(name)
        weight = int(v.get("weight") or 0)
        if weight <= 0:
            raise ValueError(f"变体 {name} 权重必须为正整数")
        total += weight
        clean.append({
            "name": name,
            "weight": weight,
            "tier_mode": str(v.get("tier_mode") or "").strip().lower(),
            "prompt_version": str(v.get("prompt_version") or "").strip(),
        })
    if total != 100:
        raise ValueError(f"变体权重之和必须为 100，当前 {total}")
    if baseline not in names:
        raise ValueError(f"baseline_variant={baseline!r} 不在变体中")
    return clean


def _get_raw(name: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM experiments WHERE name=?", (name,)).fetchone()
    return _normalize(row) if row else None


def _audit(actor: str, action: str, name: str, detail: dict) -> None:
    audit.record_event(actor, action, target=name, status=200,
                       detail={"experiment": name, **detail})


def create_experiment(
    name: str,
    variants: list[dict],
    baseline_variant: str = "control",
    primary_metric: str = "adopted_rate",
    guardrails: dict | None = None,
    traffic_pct: int = 0,
    actor: str = "system",
) -> dict:
    """创建一个 draft 实验；校验权重、指标与护栏，防止无效配置上线。"""
    name = str(name or "").strip()
    if not _NAME_RE.match(name):
        raise ValueError("实验名仅允许 2-64 位字母/数字/下划线/连字符")
    if primary_metric not in PRIMARY_METRICS:
        raise ValueError(f"主指标必须是 {PRIMARY_METRICS} 之一")
    pct = int(traffic_pct)
    if not 0 <= pct <= 100:
        raise ValueError("traffic_pct 必须在 0..100")
    clean = _validate_variants(variants, baseline_variant)
    gr = {**DEFAULT_GUARDRAILS, **(guardrails or {})}
    if int(gr["min_samples"]) < 2:
        raise ValueError("min_samples 至少为 2")
    for k in ("max_need_human_rate", "max_avg_cost_cny", "max_avg_edit_ratio"):
        if float(gr[k]) < 0:
            raise ValueError(f"{k} 不能为负数")
    gr["min_samples"] = int(gr["min_samples"])
    for k in ("max_need_human_rate", "max_avg_cost_cny", "max_avg_edit_ratio", "min_lift"):
        gr[k] = float(gr[k])
    if _get_raw(name):
        raise ValueError(f"实验 {name} 已存在")
    now = _now()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO experiments(name, status, traffic_pct, variants, primary_metric,"
            " guardrails, baseline_variant, rollback_reason, created_at, updated_at,"
            " rolled_back_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (name, "draft", pct, _jdump(clean), primary_metric, _jdump(gr),
             baseline_variant, "", now, now, ""),
        )
    _audit(actor, "experiment.create", name,
           {"variants": [v["name"] for v in clean], "traffic_pct": pct,
            "primary_metric": primary_metric})
    return _get_raw(name)  # type: ignore[return-value]


def list_experiments(status: str | None = None) -> list[dict]:
    with get_conn() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM experiments WHERE status=? ORDER BY id DESC", (status,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM experiments ORDER BY id DESC").fetchall()
    return [_normalize(r) for r in rows]


def get_experiment(name: str) -> dict | None:
    return _get_raw(name)


def _set_status(name: str, status: str, traffic_pct: int | None,
                reason: str, actor: str, action: str) -> dict:
    row = _get_raw(name)
    if not row:
        raise ValueError(f"实验 {name} 不存在")
    pct = row["traffic_pct"] if traffic_pct is None else int(traffic_pct)
    if not 0 <= pct <= 100:
        raise ValueError("traffic_pct 必须在 0..100")
    now = _now()
    with get_conn() as conn:
        conn.execute(
            "UPDATE experiments SET status=?, traffic_pct=?, rollback_reason=?,"
            " updated_at=?, rolled_back_at=? WHERE name=?",
            (status, pct, reason, now, now if status == "rolled_back" else "", name),
        )
    _audit(actor, action, name,
           {"status": status, "traffic_pct": pct, "reason": reason})
    return _get_raw(name)  # type: ignore[return-value]


def start_experiment(name: str, traffic_pct: int = 10, actor: str = "system") -> dict:
    """灰度起步默认 10%；同一时刻只允许一个 running 实验，避免分流冲突。"""
    row = _get_raw(name)
    if not row:
        raise ValueError(f"实验 {name} 不存在")
    if row["status"] in ("running", "completed"):
        raise ValueError(f"状态 {row['status']} 不能再启动")
    running = list_experiments(status="running")
    if running:
        raise ValueError(f"已有运行中的实验 {running[0]['name']}，请先暂停或回滚")
    return _set_status(name, "running", traffic_pct, "", actor, "experiment.start")


def set_traffic(name: str, traffic_pct: int, actor: str = "system") -> dict:
    row = _get_raw(name)
    if not row or row["status"] != "running":
        raise ValueError("只有 running 实验能调整灰度比例")
    return _set_status(name, "running", traffic_pct, "", actor, "experiment.traffic")


def pause_experiment(name: str, actor: str = "system", reason: str = "") -> dict:
    row = _get_raw(name)
    if not row or row["status"] != "running":
        raise ValueError("只有 running 实验能暂停")
    return _set_status(name, "paused", 0, reason, actor, "experiment.pause")


def rollback_experiment(name: str, reason: str = "人工回滚",
                        actor: str = "system", auto: bool = False) -> dict:
    """一键回滚：流量立即归零，保留实验配置与指标供复盘，并写审计。"""
    row = _get_raw(name)
    if not row:
        raise ValueError(f"实验 {name} 不存在")
    if row["status"] == "rolled_back":
        return row
    return _set_status(name, "rolled_back", 0, str(reason or "人工回滚")[:300],
                       actor, "experiment.auto_rollback" if auto else "experiment.rollback")


def complete_experiment(name: str, actor: str = "system") -> dict:
    """实验胜出，结束分流并归档（后续全量由正式配置承载）。"""
    row = _get_raw(name)
    if not row or row["status"] != "running":
        raise ValueError("只有 running 实验能结束归档")
    return _set_status(name, "completed", 0, "", actor, "experiment.complete")


def assign(assign_key: str) -> dict | None:
    """按稳定分桶给当前 running 实验分流；无运行实验或未进灰度返回 None。

    入参 assign_key 建议用 customer_id（缺失时用 ticket_id），
    保证同一客户在多轮/多单中始终落在同一变体。
    """
    key = str(assign_key or "").strip()
    if not key:
        return None
    running = list_experiments(status="running")
    if not running:
        return None
    exp = running[0]
    pct = int(exp["traffic_pct"] or 0)
    if pct <= 0 or bucket(key, exp["name"]) >= pct:
        return None
    variants = exp["variants"]
    vb = bucket(key, exp["name"] + ":variant")
    acc = 0
    chosen = variants[-1]
    for v in variants:
        acc += int(v.get("weight", 0))
        if vb < acc:
            chosen = v
            break
    return {
        "experiment": exp["name"],
        "variant": chosen["name"],
        "tier_mode": chosen.get("tier_mode", ""),
        "prompt_version": chosen.get("prompt_version", ""),
        "traffic_pct": pct,
    }


def _two_proportion_z(s1: int, n1: int, s2: int, n2: int) -> tuple[float, float]:
    """双样本比例 z 检验（返回 z, 双尾 p 值），零依赖。"""
    if n1 < 1 or n2 < 1:
        return 0.0, 1.0
    p1, p2 = s1 / n1, s2 / n2
    p = (s1 + s2) / (n1 + n2)
    se = math.sqrt(p * (1 - p) * (1 / n1 + 1 / n2))
    if se == 0:
        return 0.0, 1.0
    z = (p2 - p1) / se
    pval = 2 * (1 - 0.5 * (1 + math.erf(abs(z) / math.sqrt(2))))
    return round(z, 4), round(min(1.0, max(0.0, pval)), 6)


def _variant_stats(name: str) -> dict[str, dict]:
    """按变体归因决策与反馈：只统计带 experiment_name 的新决策，不污染历史数据。"""
    stats: dict[str, dict] = {}
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT variant, COUNT(*) AS samples,"
            " SUM(CASE WHEN need_human=1 THEN 1 ELSE 0 END) AS handoff,"
            " AVG(confidence) AS avg_confidence, AVG(cost_cny) AS avg_cost_cny"
            " FROM decisions WHERE experiment_name=? AND variant IS NOT NULL AND variant != ''"
            " GROUP BY variant", (name,)
        ).fetchall()
        for r in rows:
            d = dict(r)
            v = d["variant"]
            stats.setdefault(v, {
                "samples": 0, "handoff": 0, "need_human_rate": 0.0,
                "avg_confidence": 0.0, "avg_cost_cny": 0.0,
                "feedback_count": 0, "adopted": 0, "adopted_rate": 0.0,
                "avg_edit_ratio": 0.0,
            })
            n = int(d["samples"] or 0)
            stats[v].update({
                "samples": n,
                "handoff": int(d["handoff"] or 0),
                "need_human_rate": round(float(d["handoff"] or 0) / n, 4) if n else 0.0,
                "avg_confidence": round(float(d["avg_confidence"] or 0), 4),
                "avg_cost_cny": round(float(d["avg_cost_cny"] or 0), 6),
            })
        fb_rows = conn.execute(
            "SELECT d.variant, COUNT(*) AS cnt,"
            " SUM(CASE WHEN f.adopted=1 THEN 1 ELSE 0 END) AS adopted,"
            " AVG(f.edit_ratio) AS avg_edit_ratio"
            " FROM feedback f JOIN decisions d ON d.id = f.decision_id"
            " WHERE d.experiment_name=? AND d.variant IS NOT NULL AND d.variant != ''"
            " GROUP BY d.variant", (name,)
        ).fetchall()
        for r in fb_rows:
            d = dict(r)
            v = d["variant"]
            s = stats.setdefault(v, {
                "samples": 0, "handoff": 0, "need_human_rate": 0.0,
                "avg_confidence": 0.0, "avg_cost_cny": 0.0,
                "feedback_count": 0, "adopted": 0, "adopted_rate": 0.0,
                "avg_edit_ratio": 0.0,
            })
            cnt = int(d["cnt"] or 0)
            s.update({
                "feedback_count": cnt,
                "adopted": int(d["adopted"] or 0),
                "adopted_rate": round(float(d["adopted"] or 0) / cnt, 4) if cnt else 0.0,
                "avg_edit_ratio": round(float(d["avg_edit_ratio"] or 0), 4),
            })
    return stats


def _metric_of(stat: dict, metric: str) -> float:
    return float(stat.get(metric) or 0.0)


def experiment_report(name: str) -> dict:
    """A/B 统计报告：逐变体指标、相对 lift、显著性（仅在样本充足时给结论）。"""
    exp = _get_raw(name)
    if not exp:
        raise ValueError(f"实验 {name} 不存在")
    stats = _variant_stats(name)
    empty_stat = {
        "samples": 0, "handoff": 0, "need_human_rate": 0.0,
        "avg_confidence": 0.0, "avg_cost_cny": 0.0,
        "feedback_count": 0, "adopted": 0, "adopted_rate": 0.0,
        "avg_edit_ratio": 0.0,
    }
    variants = []
    for v in exp["variants"]:
        variants.append({"name": v["name"], "weight": v["weight"],
                         "tier_mode": v["tier_mode"],
                         "prompt_version": v["prompt_version"],
                         **{**empty_stat, **stats.get(v["name"], {})}})
    base_name = exp["baseline_variant"]
    base = stats.get(base_name, {})
    metric = exp["primary_metric"]
    lower_better = METRIC_DIRECTION[metric]
    by_name = {v["name"]: v for v in variants}
    gr = exp["guardrails"]
    min_samples = int(gr["min_samples"])
    total_samples = sum(v["samples"] for v in variants)
    per_variant_ok = all(v["samples"] >= max(5, min_samples // 4) for v in variants)

    comparisons = []
    for v in variants:
        if v["name"] == base_name:
            continue
        delta = round(_metric_of(v, metric) - _metric_of(base, metric), 4)
        improvement = round(-delta if lower_better else delta, 4)
        z_score, p_value = 0.0, 1.0
        if metric == "adopted_rate":
            z_score, p_value = _two_proportion_z(
                int(base.get("adopted") or 0), int(base.get("feedback_count") or 0),
                int(v.get("adopted") or 0), int(v.get("feedback_count") or 0),
            )
        elif metric == "need_human_rate":
            z_score, p_value = _two_proportion_z(
                int(base.get("handoff") or 0), int(base.get("samples") or 0),
                int(v.get("handoff") or 0), int(v.get("samples") or 0),
            )
        comparisons.append({
            "variant": v["name"], "baseline": base_name, "metric": metric,
            "baseline_value": _metric_of(base, metric),
            "variant_value": _metric_of(v, metric),
            "delta": delta, "improvement": improvement,
            "z_score": z_score, "p_value": p_value,
            "significant": bool(per_variant_ok and p_value < 0.05),
        })

    sufficient = total_samples >= min_samples and per_variant_ok
    conclusion = "样本不足，暂不下结论" if not sufficient else (
        "达到最小样本量，请结合显著性与护栏决定是否全量" if not comparisons
        else "建议保持对照（护栏/效果未达标）"
        if any(c["improvement"] < float(gr["min_lift"]) for c in comparisons)
        else "实验组未劣于对照，可继续放量观察"
    )
    return {
        "name": name, "status": exp["status"], "traffic_pct": exp["traffic_pct"],
        "primary_metric": metric, "baseline_variant": base_name,
        "guardrails": gr, "total_samples": total_samples,
        "sufficient_samples": sufficient,
        "variants": variants, "comparisons": comparisons,
        "conclusion": conclusion,
        "rollback_reason": exp["rollback_reason"],
    }


def guardrail_check(name: str, auto_rollback: bool = True) -> dict:
    """护栏检查：样本足够时若指标越界，自动回滚并留审计。"""
    report = experiment_report(name)
    if report["status"] != "running":
        return {"checked": False, "rolled_back": False,
                "reason": f"实验状态 {report['status']}，无需检查"}
    gr = report["guardrails"]
    base = next((v for v in report["variants"]
                 if v["name"] == report["baseline_variant"]), None)
    breaches: list[str] = []
    if report["sufficient_samples"]:
        for v in report["variants"]:
            if v["name"] == report["baseline_variant"]:
                continue
            if v["need_human_rate"] > float(gr["max_need_human_rate"]):
                breaches.append(f"{v['name']} 转人工率 {v['need_human_rate']} > "
                                f"{gr['max_need_human_rate']}")
            if v["avg_cost_cny"] > float(gr["max_avg_cost_cny"]):
                breaches.append(f"{v['name']} 平均成本 {v['avg_cost_cny']} > "
                                f"{gr['max_avg_cost_cny']}")
            if v["avg_edit_ratio"] > float(gr["max_avg_edit_ratio"]):
                breaches.append(f"{v['name']} 平均改写率 {v['avg_edit_ratio']} > "
                                f"{gr['max_avg_edit_ratio']}")
            if base and v["samples"] > 0 and base["samples"] > 0:
                metric = report["primary_metric"]
                # 采纳率依赖人工反馈样本，feedback 太少时不做 lift 判定，避免误杀
                fb_enough = (metric != "adopted_rate"
                             or min(int(base.get("feedback_count") or 0),
                                    int(v.get("feedback_count") or 0)) >= 5)
                if fb_enough:
                    delta = _metric_of(v, metric) - _metric_of(base, metric)
                    improvement = -delta if METRIC_DIRECTION[metric] else delta
                    if improvement < float(gr["min_lift"]):
                        breaches.append(f"{v['name']} 主指标改善 {round(improvement, 4)} < "
                                        f"min_lift {gr['min_lift']}")
    rolled_back = False
    if breaches and auto_rollback:
        try:
            rollback_experiment(name, reason="护栏触发自动回滚：" + "；".join(breaches),
                                actor="system:guardrail", auto=True)
            from .metrics import inc as _inc
            _inc("tickemate_guardrail_rollback_total", {"experiment": name})
            rolled_back = True
        except Exception as e:  # noqa: BLE001 - 回滚失败必须告警
            log("error", "实验护栏自动回滚失败", experiment=name, error=str(e))
    return {"checked": True, "rolled_back": rolled_back,
            "sufficient_samples": report["sufficient_samples"],
            "breaches": breaches, "total_samples": report["total_samples"]}


def active_info() -> dict:
    """/health 摘要：当前是否有灰度实验在跑、流量比例多少。"""
    running = list_experiments(status="running")
    if not running:
        return {"active": False, "name": "", "traffic_pct": 0}
    r = running[0]
    return {"active": True, "name": r["name"], "traffic_pct": r["traffic_pct"],
            "variants": [v["name"] for v in r["variants"]]}
