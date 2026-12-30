"""人工闭环（第④项）：转人工结构化 → 坐席队列 → 处置回流 → SLA/复盘统计。

第①项解决了"反馈怎么沉淀成难例"，但转人工那一步是断的：
- 交接单只有一句中文 reason，二线不知道是"没检索到"还是"证据没锚住"；
- 转出去之后没有接单/处置/超时记录，SLA 全靠口头；
- 人工最终怎么答的、有没有修正 AI、该不该进难例池，全靠客服手动再调 /feedback。

本模块把这三段接起来：转人工即入队，处置即回流（自动写反馈 + 难例），
每次状态变更都留审计流水。沿用 SQLite，不引入新组件。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Optional

from .config import settings
from .db import get_conn, get_decision, save_feedback_with_context
from .pii import mask_pii

# 原因码 → (中文说明, SLA 分钟)。风险/身份类优先响应，政策咨询可放宽。
REASON_POLICY: dict[str, tuple[str, int]] = {
    "IDENTITY_UNVERIFIED": ("身份核验失败", 30),
    "POLICY_RISK": ("风险承诺需人工", 30),
    "EVIDENCE_UNANCHORED": ("证据锚定未通过", 60),
    "REVIEW_REJECTED": ("审核打回超限", 60),
    "LOW_CONFIDENCE": ("置信度不足", 120),
    "NO_KB_HIT": ("知识库未覆盖", 120),
    "CUSTOMER_REQUEST": ("客户主动要求", 120),
    "UNKNOWN": ("其他原因", 120),
}

ACTIVE_STATUSES = ("pending", "claimed", "returned")
# rerun_resolved：坐席退回后 AI 重跑已能解决，不再占用人工待办；
# 它既不是人工结单（不产生反馈/难例），也不算未处理。
ALL_STATUSES = ("pending", "claimed", "resolved", "returned", "rerun_resolved")

SCHEMA = """
CREATE TABLE IF NOT EXISTS human_queue (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_id   INTEGER,
    ticket_id     TEXT NOT NULL,
    query         TEXT,
    category      TEXT,
    reason_code   TEXT NOT NULL,
    reason        TEXT,
    evidence      TEXT,               -- 结构化依据：阈值/命中数/锚定失败项
    ai_draft      TEXT,               -- 转人工时的草稿，用于对比人工改写幅度
    status        TEXT NOT NULL DEFAULT 'pending',
    assignee      TEXT,
    note          TEXT,
    resolution    TEXT,               -- 人工最终回复
    adopted       INTEGER DEFAULT 1,  -- 是否采纳为 few-shot
    feedback_id   INTEGER,
    hard_case_id  INTEGER,
    sla_minutes   INTEGER DEFAULT 120,
    created_at    TEXT DEFAULT CURRENT_TIMESTAMP,
    claimed_at    TEXT,
    resolved_at   TEXT,
    updated_at    TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_hq_decision ON human_queue(decision_id)
    WHERE decision_id IS NOT NULL AND decision_id > 0;
CREATE INDEX IF NOT EXISTS idx_hq_status ON human_queue(status, created_at);

CREATE TABLE IF NOT EXISTS human_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    queue_id   INTEGER NOT NULL,
    action     TEXT NOT NULL,         -- enqueue/claim/note/resolve/return/adopt
    actor      TEXT,
    detail     TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_he_queue ON human_events(queue_id, id);
"""


def init_human_loop(cur: sqlite3.Cursor) -> None:
    """建表。由 db.init_db 调用，保证任何入口都具备人工闭环表。"""
    cur.executescript(SCHEMA)


# ------------------------------------------------------------------ 原因码分类

def classify_handoff(state: dict) -> dict:
    """把转人工的"为什么"变成可统计、可派单的结构化原因码 + 依据。

    优先级从最具体的合规风险到最泛的兜底，保证二线先看该先看的问题。
    不依赖 LLM 判断——这是确定性规则，不能让模型把"没依据"说成"置信度不足"。
    """
    conf = float(state.get("confidence", 1.0) or 0.0)
    threshold = settings.confidence_threshold
    hits = state.get("kb_hits") or []
    missing = state.get("missing_info") or []
    issues = state.get("review_issues") or []
    evidence = state.get("evidence_report") or {}
    review_round = int(state.get("review_round", 0) or 0)
    evidence_lines: list[str] = []

    code = ""
    if state.get("identity_error") or \
       any("身份核验" in str(m) for m in missing) or \
       any("身份核验" in str(i) for i in issues):
        code = "IDENTITY_UNVERIFIED"
        evidence_lines.append(str(state.get("identity_error") or "合规前置：身份核验未完成"))
    elif any(k in str(state.get("raw_text", "")) for k in
             ("保证赔", "必须赔", "赔偿", "索赔", "投诉", "曝光", "举报",
              "监管", "起诉", "律师", "媒体", "消协")):
        code = "POLICY_RISK"
        evidence_lines.append("涉及赔付/投诉/监管风险承诺，按岗位规范不得自行承诺")
    elif not hits:
        code = "NO_KB_HIT"
        evidence_lines.append("知识库命中 0 条")
    elif conf < threshold:
        code = "LOW_CONFIDENCE"
        evidence_lines.append(f"confidence={conf:.2f} < 阈值{threshold:.2f}")
    elif isinstance(evidence, dict) and (evidence.get("unanchored") or evidence.get("passed") is False):
        # 只有"有命中、有置信度却仍无依据"才算真正的证据锚定失败，
        # 否则分类不清的追问会被误报成"AI 编造数字"，误导二线排查方向。
        code = "EVIDENCE_UNANCHORED"
        unanchored = evidence.get("unanchored") or []
        evidence_lines.append(f"证据锚定未通过：{len(unanchored)} 项无依据" if unanchored
                              else "证据锚定未通过")
    elif issues and review_round > settings.max_review_round:
        code = "REVIEW_REJECTED"
        evidence_lines.append(f"审核打回 {review_round} 轮仍未通过：{'；'.join(map(str, issues[:2]))}")
    else:
        code = "UNKNOWN"
        evidence_lines.append("未命中明确规则，按兜底转人工")

    if hits:
        evidence_lines.append(f"检索命中 {len(hits)} 条")
    if missing:
        evidence_lines.append("缺失信息：" + "、".join(map(str, missing[:3])))

    label, sla = REASON_POLICY.get(code, REASON_POLICY["UNKNOWN"])
    return {
        "reason_code": code,
        "reason": label,
        "evidence": "；".join(evidence_lines),
        "sla_minutes": sla,
    }


# ------------------------------------------------------------------ 时间 / SLA

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _sla_fields(row: dict) -> dict:
    created = _parse_ts(row.get("created_at"))
    resolved = _parse_ts(row.get("resolved_at"))
    wait_min = round((_now() - created).total_seconds() / 60, 1) if created else 0.0
    active = row.get("status") in ACTIVE_STATUSES
    row["wait_minutes"] = wait_min
    row["overdue"] = bool(active and wait_min > float(row.get("sla_minutes") or 120))
    row["handle_minutes"] = (
        round((resolved - created).total_seconds() / 60, 1) if (created and resolved) else None
    )
    return row


def _log_event(cur: sqlite3.Cursor, queue_id: int, action: str,
               actor: str = "", detail: str = "") -> None:
    cur.execute(
        "INSERT INTO human_events(queue_id, action, actor, detail) VALUES (?,?,?,?)",
        (int(queue_id), action, actor or "", detail or ""),
    )


# ------------------------------------------------------------------ 队列操作

def enqueue(
    decision_id: int,
    ticket_id: str,
    query: str = "",
    category: str = "",
    reason_code: str = "",
    reason: str = "",
    evidence: str = "",
    ai_draft: str = "",
    sla_minutes: int | None = None,
) -> int:
    """转人工即入队。同 decision_id 幂等；同票据已有未结工单时复用之，避免重复堆积。"""
    code = reason_code if reason_code in REASON_POLICY else "UNKNOWN"
    label, default_sla = REASON_POLICY[code]
    sla = int(sla_minutes or default_sla)
    with get_conn(immediate=True) as conn:
        if decision_id and decision_id > 0:
            exists = conn.execute(
                "SELECT id FROM human_queue WHERE decision_id=?", (decision_id,)
            ).fetchone()
            if exists:
                return int(exists["id"])
        # 同一会话/工单被多次转人工（例如用户补充描述后再次触发）时，
        # 复用未结工单并刷新描述与 decision_id，而不是不断新建待办把队列塞满。
        # decision_id 必须跟着最新决策走：否则结单回流时反馈/改写幅度/难例池/
        # 版本归因会错记到上一轮快照上，统计整体失真。
        if ticket_id:
            active = conn.execute(
                "SELECT id, decision_id, query FROM human_queue WHERE ticket_id=?"
                " AND status IN ('pending','claimed','returned') ORDER BY id DESC LIMIT 1",
                (ticket_id,),
            ).fetchone()
            if active:
                qid = int(active["id"])
                new_did = decision_id if (decision_id and decision_id > 0) else None
                if new_did and new_did != int(active["decision_id"] or 0):
                    # decision_id 有唯一索引，不能撞到别的工单
                    occupied = conn.execute(
                        "SELECT id FROM human_queue WHERE decision_id=? AND id<>?",
                        (new_did, qid),
                    ).fetchone()
                    if occupied:
                        new_did = None
                # 保留 query 作为「客户首次诉求」，后续追加进入 supplements 时间线，
                # 否则坐席只能看到最新一条、原始诉求会被覆盖丢失。
                sets = ["category=?", "reason_code=?", "reason=?",
                        "evidence=?", "ai_draft=?", "sla_minutes=?",
                        "updated_at=CURRENT_TIMESTAMP"]
                params: list = [category, code, reason or label,
                                evidence, ai_draft, sla]
                if new_did:
                    sets.insert(0, "decision_id=?")
                    params.insert(0, new_did)
                params.append(qid)
                conn.execute(
                    f"UPDATE human_queue SET {', '.join(sets)} WHERE id=?", params
                )
                _log_event(cur=conn.cursor(), queue_id=qid, action="note", actor="system",
                           detail="已更新工单分类与决策关联")
                if query and query != (active["query"] or ""):
                    _log_event(cur=conn.cursor(), queue_id=qid,
                               action="customer_supplement", actor="customer",
                               detail=query[:2000])
                return qid
        cur = conn.execute(
            "INSERT INTO human_queue(decision_id, ticket_id, query, category, reason_code,"
            " reason, evidence, ai_draft, sla_minutes) VALUES (?,?,?,?,?,?,?,?,?)",
            (decision_id or 0, ticket_id, query, category, code, reason or label,
             evidence, ai_draft, sla),
        )
        qid = int(cur.lastrowid or 0)
        _log_event(cur, qid, "enqueue", "system", f"{code}: {reason or label}")
        return qid


def latest_by_ticket(ticket_id: str) -> dict | None:
    """按会话/工单号取最近一张人工工单，供用户对话面板接收人工回复。"""
    if not ticket_id:
        return None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id FROM human_queue WHERE ticket_id=? ORDER BY id DESC LIMIT 1",
            (ticket_id,),
        ).fetchone()
    return get_queue_item(int(row["id"])) if row else None


def active_by_thread(thread_id: str) -> dict | None:
    """取该会话当前「人工接管中」的工单。

    只有 pending/claimed/returned 算接管中；resolved（人工已回复）和
    rerun_resolved（AI 重跑已解决）都表示接管已结束，用户可以重新和 AI 对话。
    """
    if not thread_id:
        return None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id FROM human_queue WHERE ticket_id=?"
            " AND status IN ('pending','claimed','returned') ORDER BY id DESC LIMIT 1",
            (thread_id,),
        ).fetchone()
    return get_queue_item(int(row["id"])) if row else None


def append_customer_supplement(queue_id: int, text: str) -> None:
    """接管期间客户补充的信息：同步给坐席，不触发 AI 再生成草稿。"""
    content = (text or "").strip()
    if not content:
        return
    with get_conn(immediate=True) as conn:
        row = conn.execute("SELECT note FROM human_queue WHERE id=?", (queue_id,)).fetchone()
        if not row:
            return
        note = (row["note"] or "")
        note = (note + "\n" if note else "") + "客户补充：" + content
        conn.execute(
            "UPDATE human_queue SET note=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (note, queue_id),
        )
        _log_event(conn, queue_id, "customer_supplement", "customer", content[:200])


def append_human_reply_to_memory(thread_id: str, resolution: str,
                                 ticket_id: str = "") -> None:
    """把人工最终回复写回服务端多轮记忆，标记 speaker=human。

    没有这一步，下一轮 AI 从 checkpointer 恢复的历史里只有自己的草稿，
    完全不知道人工说过什么，只能逐字重复自己。写入失败不阻断结单。
    """
    sid = thread_id or ticket_id
    if not sid or not resolution:
        return
    try:
        from .graph import get_graph
        from .logging_conf import log

        graph = get_graph()
        config = {"configurable": {"thread_id": sid}}
        snap = graph.get_state(config)
        convo = list((snap.values or {}).get("conversation") or []) if snap else []
        convo.append({"role": "assistant", "content": resolution, "speaker": "human"})
        graph.update_state(config, {"conversation": convo[-12:]})
    except Exception as e:  # noqa: BLE001 - 记忆层故障不能让坐席结单失败
        from .logging_conf import log
        log("warning", "人工回复写回多轮记忆失败", error=str(e))


def _supplements_from_events(events: list[dict]) -> list[dict]:
    """从审计流水还原客户补充消息（按时间顺序，带序号）。"""
    return [
        {"seq": i, "content": str(e.get("detail") or ""),
         "created_at": str(e.get("created_at") or "")}
        for i, e in enumerate(
            (x for x in events if x.get("action") == "customer_supplement"), 1
        )
    ]


def _queue_position(conn, item: dict) -> tuple[int, int]:
    """待接单排队位置与队列长度；只有 pending 有排位，已接单/已结单为 0。"""
    total = int(conn.execute(
        "SELECT COUNT(*) FROM human_queue WHERE status='pending'"
    ).fetchone()[0])
    if item.get("status") != "pending":
        return 0, total
    ahead = int(conn.execute(
        "SELECT COUNT(*) FROM human_queue WHERE status='pending' AND id < ?",
        (item["id"],),
    ).fetchone()[0])
    return ahead + 1, total


def get_queue_item(queue_id: int) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM human_queue WHERE id=?", (queue_id,)).fetchone()
        if not row:
            return None
        events = conn.execute(
            "SELECT id, action, actor, detail, created_at FROM human_events"
            " WHERE queue_id=? ORDER BY id", (queue_id,)
        ).fetchall()
        item = _sla_fields(dict(row))
        item["queue_position"], item["pending_total"] = _queue_position(conn, item)
    item["events"] = [dict(e) for e in events]
    item["supplements"] = _supplements_from_events(item["events"])
    # 人工对客回复按事件号逐条下发，避免只靠 resolution 文本去重导致多轮回复丢消息
    item["replies"] = [
        {"event_id": int(e["id"]), "action": e["action"],
         "actor": e.get("actor") or "", "content": str(e.get("detail") or ""),
         "created_at": str(e.get("created_at") or ""),
         "final": e["action"] == "resolve"}
        for e in item["events"]
        if e["action"] in ("reply", "resolve") and e.get("detail")
    ]
    sat = next((e for e in item["events"] if e["action"] == "satisfaction"), None)
    item["satisfaction"] = None
    if sat:
        import re as _re

        m = _re.search(r"客户满意度\s*([1-5])\s*分", str(sat.get("detail") or ""))
        if m:
            item["satisfaction"] = {
                "rating": int(m.group(1)),
                "comment": str(sat.get("detail") or "").split("：", 1)[1]
                if "：" in str(sat.get("detail") or "") else "",
                "created_at": sat.get("created_at") or "",
            }
    return item


def list_queue(status: Optional[str] = None, assignee: Optional[str] = None,
               overdue: Optional[bool] = None, limit: int = 100) -> list[dict]:
    clauses, params = [], []
    if status:
        if status not in ALL_STATUSES:
            raise ValueError(f"未知状态: {status}")
        clauses.append("status=?")
        params.append(status)
    if assignee:
        clauses.append("assignee=?")
        params.append(assignee)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(limit)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM human_queue {where} ORDER BY id DESC LIMIT ?", params
        ).fetchall()
        counts = {
            int(r["queue_id"]): int(r["n"])
            for r in conn.execute(
                "SELECT queue_id, COUNT(*) AS n FROM human_events"
                " WHERE action='customer_supplement' GROUP BY queue_id"
            ).fetchall()
        }
    items = [_sla_fields(dict(r)) for r in rows]
    for item in items:
        item["supplement_count"] = counts.get(int(item["id"]), 0)
    if overdue is not None:
        items = [i for i in items if i["overdue"] is overdue]
    return items


def _require_status(cur: sqlite3.Cursor, queue_id: int, allowed: tuple[str, ...]) -> dict:
    row = cur.execute("SELECT * FROM human_queue WHERE id=?", (queue_id,)).fetchone()
    if not row:
        raise KeyError("人工工单不存在")
    if row["status"] not in allowed:
        raise ValueError(f"当前状态 {row['status']} 不允许该操作，需要: {'/'.join(allowed)}")
    return dict(row)


def claim(queue_id: int, assignee: str = "") -> dict:
    """坐席接单：pending/returned → claimed。"""
    if not assignee.strip():
        raise ValueError("接单必须指定坐席 assignee")
    with get_conn() as conn:
        _require_status(conn, queue_id, ("pending", "returned"))
        conn.execute(
            "UPDATE human_queue SET status='claimed', assignee=?, claimed_at=CURRENT_TIMESTAMP,"
            " updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (assignee.strip(), queue_id),
        )
        _log_event(conn, queue_id, "claim", assignee.strip(), "坐席接单")
    return get_queue_item(queue_id)  # type: ignore[return-value]


def add_note(queue_id: int, note: str, actor: str = "") -> dict:
    """追加处置备注，不改动工单状态。"""
    if not note.strip():
        raise ValueError("备注不能为空")
    with get_conn(immediate=True) as conn:
        row = _require_status(conn, queue_id, ALL_STATUSES)
        merged = (row.get("note") or "")
        merged = (merged + "\n" if merged else "") + note.strip()
        conn.execute(
            "UPDATE human_queue SET note=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (merged, queue_id),
        )
        _log_event(conn, queue_id, "note", actor, note.strip())
    return get_queue_item(queue_id)  # type: ignore[return-value]


def reply(queue_id: int, resolution: str, actor: str = "") -> dict:
    """人工中间回复（不结单）：坐席继续服务，AI 暂停抢答，工单保持接管中。

    真实人工对话往往要来回好几轮才结案；此前只有 resolve 能把话送回用户，
    于是每次人工说话都被当成"结单"，用户再发一句又掉回 AI 链路重复转人工。
    reply 只下发回复并写回多轮记忆，不触发反馈回流、难例沉淀或满意度评价。
    """
    clean = mask_pii(str(resolution or "").strip())
    if not clean:
        raise ValueError("回复内容不能为空")
    with get_conn(immediate=True) as conn:
        row = _require_status(conn, queue_id, ("pending", "claimed"))
        who = (actor or row.get("assignee") or "agent-01").strip()
        if row["status"] == "pending":
            conn.execute(
                "UPDATE human_queue SET status='claimed', assignee=?,"
                " claimed_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (who, queue_id),
            )
            _log_event(conn, queue_id, "claim", who, "坐席接单")
        conn.execute(
            "UPDATE human_queue SET resolution=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (clean, queue_id),
        )
        _log_event(conn, queue_id, "reply", who, clean)
    append_human_reply_to_memory(row["ticket_id"], clean)
    return get_queue_item(queue_id)  # type: ignore[return-value]


def resolve(queue_id: int, resolution: str, actor: str = "",
            adopted: bool = True, to_hard_case: bool = True) -> dict:
    """坐席结单，并**自动回流**到第①项反馈闭环 + 难例池。

    这一步是"人工闭环"与"评测闭环"的接口：人工最终回复与 AI 草稿对比，
    算 edit_ratio、关联决策快照，命中规则即沉淀难例，供回归脚本消费。
    不需要客服再手工调一次 /feedback。
    """
    clean = mask_pii(resolution.strip())
    if not clean:
        raise ValueError("结单必须填写最终回复 resolution")
    with get_conn() as conn:
        row = _require_status(conn, queue_id, ("pending", "claimed", "returned"))
        conn.execute(
            "UPDATE human_queue SET status='resolved', resolution=?, adopted=?,"
            " resolved_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (clean, int(adopted), queue_id),
        )
        # 事件正文写最终回复，便于前端按事件号逐条下发、避免重复渲染
        _log_event(conn, queue_id, "resolve", actor, clean)
        decision_id = row.get("decision_id") or 0

    feedback_id, hard_case_id = 0, 0
    if decision_id and decision_id > 0:
        # 只有决策快照存在时才回流，避免无上下文的脏反馈污染 few-shot
        if get_decision(decision_id):
            res = save_feedback_with_context(
                ticket_id=row["ticket_id"],
                ai_draft=row.get("ai_draft") or "",
                human_reply=clean,
                category=row.get("category") or "",
                adopted=adopted,
                decision_id=decision_id,
                query=row.get("query") or "",
            )
            feedback_id = res["feedback_id"]
            hard_case_id = res["hard_case_id"] if to_hard_case else 0
            if not to_hard_case and hard_case_id:
                from .db import resolve_hard_case
                resolve_hard_case(hard_case_id, True)
                hard_case_id = 0
            with get_conn() as conn:
                conn.execute(
                    "UPDATE human_queue SET feedback_id=?, hard_case_id=?,"
                    " updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (feedback_id, hard_case_id, queue_id),
                )
    # 人工终稿进入服务端会话记忆：用户下一轮追问时 AI 能接住人工的结论
    append_human_reply_to_memory(row["ticket_id"], clean)
    return get_queue_item(queue_id)  # type: ignore[return-value]


def return_to_ai(queue_id: int, actor: str = "", reason: str = "") -> dict:
    """坐席退回并让 AI 真正重跑一次（不是只改状态）。

    真实业务里坐席把工单退回，是希望"按我的补充意见让智能客服再答一遍"，
    而不是把状态改成已退回就结束。这里：
    1. 用原会话上下文（原话/客户/订单/多轮历史）带上退回意见重跑；
    2. 重跑后 AI 能独立解决（不转人工且审核通过）→ 状态置 rerun_resolved，
       新回复回填到 resolution，由对话面板推送给用户，不再占用人工队列；
    3. 重跑后仍需要人工 → 状态回到 pending（重新进入待接单列表，清空坐席），
       刷新草稿与转人工原因，便于下一位坐席接手；
    4. 重跑本身异常时退回旧行为 returned，避免把工单卡死。

    不要求先接单：待接单或已接单（处置中）都可退回；已结单不允许退回，
    因为人工回复已经回填给用户并回流为反馈/难例资产，不能事后改写对话。
    """
    reason_text = (reason or "").strip() or "坐席退回重新核查"
    with get_conn() as conn:
        row = _require_status(conn, queue_id, ("pending", "claimed"))
        _log_event(conn, queue_id, "return", actor, reason_text)

    decision = get_decision(row.get("decision_id") or 0)
    query = (row.get("query") or (decision or {}).get("query") or "").strip()
    result = None
    error = ""
    if query:
        try:
            import json as _json

            from .graph import run_ticket

            history: list[dict] = []
            if decision and decision.get("history_json"):
                try:
                    loaded = _json.loads(decision["history_json"])
                    if isinstance(loaded, list):
                        history = loaded
                except (ValueError, TypeError):
                    history = []
            result = run_ticket(
                ticket_id=row.get("ticket_id") or f"queue-{queue_id}",
                content=query,
                customer_id=(decision or {}).get("customer_id") or None,
                order_id=(decision or {}).get("order_id") or None,
                thread_id=row.get("ticket_id") or None,
                history=history,
                auto_enqueue=False,      # 复用本工单，不再新建待办
                rerun_hint=reason_text,
            )
        except Exception as e:  # noqa: BLE001 - 重跑失败要能回退，不能把工单卡死
            error = str(e)

    if result is None:
        with get_conn() as conn:
            conn.execute(
                "UPDATE human_queue SET status='returned', updated_at=CURRENT_TIMESTAMP"
                " WHERE id=?",
                (queue_id,),
            )
            _log_event(conn, queue_id, "rerun_failed", actor,
                       error or "缺少原始问题，无法重跑，已退回待重试")
        return get_queue_item(queue_id)  # type: ignore[return-value]

    history_review = result.review_history or []
    review_ok = (not history_review) or bool(
        (history_review[-1] or {}).get("passed", True) if isinstance(history_review[-1], dict) else True
    )
    new_decision_id = int(result.decision_id or row.get("decision_id") or 0)

    if (not result.need_human) and review_ok:
        with get_conn() as conn:
            reply = result.customer_reply or result.draft_reply
            conn.execute(
                "UPDATE human_queue SET status='rerun_resolved', resolution=?, ai_draft=?,"
                " decision_id=?, resolved_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP"
                " WHERE id=?",
                (reply, result.draft_reply, new_decision_id, queue_id),
            )
            _log_event(
                conn, queue_id, "rerun_solved", actor,
                f"退回意见：{reason_text}；智能客服重跑后已解决，回复：{reply[:120]}",
            )
        return get_queue_item(queue_id)  # type: ignore[return-value]

    handoff = result.handoff
    code = getattr(handoff, "reason_code", "") if handoff else ""
    if code not in REASON_POLICY:
        code = row.get("reason_code") or "UNKNOWN"
    label = REASON_POLICY[code][0]
    new_reason = (getattr(handoff, "reason", "") if handoff else "") or label
    new_evidence = (getattr(handoff, "evidence", "") if handoff else "") or ""
    with get_conn() as conn:
        conn.execute(
            "UPDATE human_queue SET status='pending', assignee=NULL, claimed_at=NULL,"
            " query=?, ai_draft=?, reason_code=?, reason=?, evidence=?, decision_id=?,"
            " updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (query, result.draft_reply, code, new_reason, new_evidence,
             new_decision_id, queue_id),
        )
        _log_event(
            conn, queue_id, "rerun_still_human", actor,
            f"退回意见：{reason_text}；智能客服重跑后仍需人工（{label}）",
        )
    return get_queue_item(queue_id)  # type: ignore[return-value]


def queue_stats() -> dict:
    """人工闭环看板：队列状态、超时、原因码分布、平均处置时长、回流数。"""
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM human_queue").fetchall()
    items = [_sla_fields(dict(r)) for r in rows]
    by_status = {s: sum(1 for i in items if i["status"] == s) for s in ALL_STATUSES}
    by_reason: dict[str, int] = {}
    for i in items:
        by_reason[i["reason_code"]] = by_reason.get(i["reason_code"], 0) + 1
    handles = [i["handle_minutes"] for i in items if i["handle_minutes"] is not None]
    return {
        "total": len(items),
        "by_status": by_status,
        "open": sum(by_status[s] for s in ACTIVE_STATUSES),
        "overdue": sum(1 for i in items if i["overdue"]),
        "by_reason": by_reason,
        "avg_handle_minutes": round(sum(handles) / len(handles), 1) if handles else 0.0,
        "feedback_linked": sum(1 for i in items if i.get("feedback_id")),
        "hard_cases_linked": sum(1 for i in items if i.get("hard_case_id")),
    }
