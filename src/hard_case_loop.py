"""难例自动收敛：用服务端"影子回放"验证修复，不再靠人记着点按钮。

真实业务里，修复动作是「补知识库 / 改 Prompt / 调规则」这些配置变更，
之后运营不会专门回来逐条点"标记修复"；而线上对话是一次性的，用户不会
为了让系统验证而重新提问。所以这里做两件事：

1. 影子回放（dry-run）：取难例当时的真实上下文（原话、客户、订单、多轮
   历史，来自决策快照），在当前生效配置下重跑一遍 Agent。persist=False
   保证不写新决策、不写多轮记忆、不重新入人工队列、不给用户发任何消息，
   对线上会话零影响。
2. 自动判定：复测结果不再触发转人工、审核通过、且与当时人工终稿的改写
   幅度低于沉淀阈值（无人工终稿时只看前两项），即判定已修复，自动关闭。
   环境指纹（Prompt 版本 / 知识库登记与文件指纹 / 模型）没变时不重复跑，
   避免每次刷页面都花钱。
"""
from __future__ import annotations

import json
import os
from typing import Any

from .config import settings
from .db import (_edit_ratio, get_conn, get_decision, list_hard_cases,
                 resolve_hard_case)
from .graph import run_ticket

# 与难例沉淀同口径：草稿相对人工终稿的改写幅度低于该值才算"答得和人工一样好"
REWRITE_THRESHOLD = 0.35


def current_env() -> str:
    """当前生效配置指纹。变了才值得重跑，没变复用上次结论。"""
    from . import prompt_registry as pm
    from .kb_registry import audit_log

    try:
        active = pm.active_versions()
    except Exception:  # noqa: BLE001 - 指纹失败降级为无 prompt 信息，不阻断复测
        active = {}
    try:
        events = audit_log(limit=1)
        audit_id = events[0]["id"] if events else 0
    except Exception:  # noqa: BLE001 - 注册表审计异常不影响难例复测
        audit_id = 0
    kb_sig: list[str] = []
    kb_dir = settings.kb_dir
    if os.path.isdir(kb_dir):
        for name in sorted(os.listdir(kb_dir)):
            if not name.endswith((".md", ".txt")):
                continue
            try:
                st = os.stat(os.path.join(kb_dir, name))
                kb_sig.append(f"{name}:{st.st_size}:{int(st.st_mtime)}")
            except OSError:
                continue
    return "|".join([
        "prompt=" + json.dumps(active, sort_keys=True, ensure_ascii=False),
        f"kbaudit={audit_id}",
        "kb=" + ",".join(kb_sig),
        "model=" + (settings.model if settings.use_llm else "offline"),
    ])


def _get_case(case_id: int) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM hard_cases WHERE id=?", (int(case_id),)).fetchone()
    return dict(row) if row else None


def _review_passed(out: Any) -> bool:
    history = getattr(out, "review_history", None) or []
    if not history:
        return True
    last = history[-1] if isinstance(history[-1], dict) else {}
    return bool(last.get("passed", True))


def _evaluate(case: dict, out: Any) -> tuple[bool, str]:
    """按统一口径判定：不转人工 + 审核通过 + 与人工终稿足够接近。"""
    human = (case.get("human_reply") or "").strip()
    ratio = _edit_ratio(out.draft_reply, human) if human else None
    review_ok = _review_passed(out)
    reasons: list[str] = []
    if out.need_human:
        handoff = getattr(out, "handoff", None)
        code = getattr(handoff, "reason_code", "") if handoff else ""
        label = code
        try:
            from .human_loop import REASON_POLICY

            label = REASON_POLICY.get(code, (code or "", 0))[0]
        except Exception:  # noqa: BLE001 - 仅影响展示文案，失败保留原因码
            pass
        reasons.append("仍需转人工" + (f"（{label}）" if code else ""))
    if not review_ok:
        reasons.append("审核未通过")
    if ratio is not None and ratio >= REWRITE_THRESHOLD:
        reasons.append(f"与人工终稿仍有 {ratio:.0%} 差异")
    if not reasons:
        detail = f"复测通过：不转人工、审核通过、置信度 {out.confidence:.2f}"
        if ratio is not None:
            detail += f"、与人工终稿改写幅度 {ratio:.0%}"
        return True, detail
    return False, "复测未通过：" + "；".join(reasons)


def recheck_case(case_id: int, force: bool = False, env: str | None = None) -> dict:
    """对单条难例做一次影子回放复测。"""
    case = _get_case(case_id)
    if not case:
        raise KeyError("难例不存在")
    env = env or current_env()
    if not force and case.get("resolved"):
        return {"case_id": case_id, "skipped": True, "fixed": bool(case["resolved"]),
                "detail": "已修复，跳过"}
    if not force and case.get("last_check_env") == env:
        return {"case_id": case_id, "skipped": True, "fixed": bool(case["resolved"]),
                "detail": case.get("last_check_result") or "配置未变，沿用上次复测结论"}

    decision = get_decision(case["decision_id"]) if case.get("decision_id") else None
    query = (decision or {}).get("query") or case.get("query") or ""
    history: list[dict] = []
    if decision and decision.get("history_json"):
        try:
            loaded = json.loads(decision["history_json"])
            if isinstance(loaded, list):
                history = loaded
        except (ValueError, TypeError):
            history = []
    try:
        out = run_ticket(
            ticket_id=case.get("thread_id") or case.get("ticket_id") or f"replay-{case_id}",
            content=query,
            customer_id=(decision or {}).get("customer_id") or None,
            order_id=(decision or {}).get("order_id") or None,
            thread_id=f"__recheck__{case_id}",   # 固定影子线程，不碰用户会话
            history=history,                      # 显式给历史，避免读用户线程状态
            persist=False,
            auto_enqueue=False,
        )
    except Exception as e:  # noqa: BLE001 - 复测失败只记录，不影响列表与线上
        detail = f"复测执行失败：{e}"
        _save_check(case_id, env, detail, None)
        return {"case_id": case_id, "skipped": False, "fixed": False, "detail": detail}

    fixed, detail = _evaluate(case, out)
    _save_check(case_id, env, detail, fixed or None)
    return {"case_id": case_id, "skipped": False, "fixed": fixed, "detail": detail,
            "draft_reply": out.draft_reply, "need_human": bool(out.need_human)}


def _save_check(case_id: int, env: str, detail: str, resolved: bool | None) -> None:
    with get_conn() as conn:
        if resolved:
            conn.execute(
                "UPDATE hard_cases SET last_check_at=CURRENT_TIMESTAMP, last_check_env=?,"
                " last_check_result=?, resolved=1, resolved_by='auto',"
                " resolved_at=CURRENT_TIMESTAMP, resolved_note=? WHERE id=?",
                (env, detail, detail, int(case_id)),
            )
        else:
            conn.execute(
                "UPDATE hard_cases SET last_check_at=CURRENT_TIMESTAMP, last_check_env=?,"
                " last_check_result=? WHERE id=?",
                (env, detail, int(case_id)),
            )


def recheck_open_cases(limit: int = 10, force: bool = False) -> dict:
    """批量复测未解决难例（按当前环境只跑尚未测过的，最多 limit 条）。"""
    env = current_env()
    cases = list_hard_cases(include_resolved=False, limit=500)
    checked = fixed = 0
    for case in cases:
        if checked >= max(0, limit):
            break
        if not force and case.get("last_check_env") == env:
            continue
        res = recheck_case(int(case["id"]), force=force, env=env)
        if res.get("skipped"):
            continue
        checked += 1
        if res.get("fixed"):
            fixed += 1
    return {
        "checked": checked,
        "fixed": fixed,
        "open": max(0, len(cases) - fixed),
        "auto_resolved_total": _auto_count(),
        "env": env,
    }


def _auto_count() -> int:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM hard_cases WHERE resolved=1 AND resolved_by='auto'"
        ).fetchone()
    return int(row["n"]) if row else 0


def manual_resolve(case_id: int, resolved: bool = True, note: str = "") -> bool:
    """人工兜底：确认修复 / 重新打开。"""
    if not _get_case(case_id):
        return False
    return resolve_hard_case(case_id, resolved, by="manual", note=note or "人工确认修复")
