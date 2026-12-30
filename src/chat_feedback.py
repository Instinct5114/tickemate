"""用户对话反馈：消息点赞/点踩 + 人工结单满意度评价。

此前门户只展示回复，客户"答得好不好"没有任何落点；人工结单后也没有
满意度回执，运营无法区分"AI 答错"和"答对了但客户不满意"。

本模块把两类反馈落到同一张表，SQLite / PostgreSQL 共用同一份业务 SQL，
并**真正联通到评测闭环**：
- kind='message'：对每条 AI / 人工回复投票，按 (thread_id, msg_key) 幂等覆盖；
  点踩自动沉淀难例池，改评「有帮助」或取消点踩自动关闭对应难例；
- kind='satisfaction'：对已结单人工工单评分，按 queue_id 幂等覆盖；
  评分写入人工工单事件流水，低分（<=3）自动沉淀难例，决策详情可回看。

评价留言、投票摘录入库前统一脱敏；快速删除按 created_at / thread_id 清理。
"""
from __future__ import annotations

from typing import Optional

from .db import add_hard_case, get_conn, resolve_hard_case
from .pii import mask_pii

SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_feedback (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id    TEXT NOT NULL,
    kind         TEXT NOT NULL,
    msg_key      TEXT NOT NULL DEFAULT '',
    vote         TEXT NOT NULL DEFAULT '',
    rating       INTEGER NOT NULL DEFAULT 0,
    comment      TEXT NOT NULL DEFAULT '',
    queue_id     INTEGER NOT NULL DEFAULT 0,
    ticket_id    TEXT NOT NULL DEFAULT '',
    decision_id  INTEGER NOT NULL DEFAULT 0,
    hard_case_id INTEGER NOT NULL DEFAULT 0,
    speaker      TEXT NOT NULL DEFAULT 'ai',
    reply_text   TEXT NOT NULL DEFAULT '',
    created_at   TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at   TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_cf_message
    ON chat_feedback(thread_id, msg_key) WHERE kind='message';
CREATE UNIQUE INDEX IF NOT EXISTS idx_cf_sat
    ON chat_feedback(queue_id) WHERE kind='satisfaction';
CREATE INDEX IF NOT EXISTS idx_cf_thread ON chat_feedback(thread_id, kind);
"""

POSTGRES_SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_feedback (
    id           BIGSERIAL PRIMARY KEY,
    thread_id    TEXT NOT NULL,
    kind         TEXT NOT NULL,
    msg_key      TEXT NOT NULL DEFAULT '',
    vote         TEXT NOT NULL DEFAULT '',
    rating       INTEGER NOT NULL DEFAULT 0,
    comment      TEXT NOT NULL DEFAULT '',
    queue_id     INTEGER NOT NULL DEFAULT 0,
    ticket_id    TEXT NOT NULL DEFAULT '',
    decision_id  INTEGER NOT NULL DEFAULT 0,
    hard_case_id INTEGER NOT NULL DEFAULT 0,
    speaker      TEXT NOT NULL DEFAULT 'ai',
    reply_text   TEXT NOT NULL DEFAULT '',
    created_at   TIMESTAMPTZ DEFAULT NOW(),
    updated_at   TIMESTAMPTZ DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_cf_message
    ON chat_feedback(thread_id, msg_key) WHERE kind='message';
CREATE UNIQUE INDEX IF NOT EXISTS idx_cf_sat
    ON chat_feedback(queue_id) WHERE kind='satisfaction';
CREATE INDEX IF NOT EXISTS idx_cf_thread ON chat_feedback(thread_id, kind);
"""

CHAT_FEEDBACK_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("decision_id", "INTEGER NOT NULL DEFAULT 0"),
    ("hard_case_id", "INTEGER NOT NULL DEFAULT 0"),
    ("speaker", "TEXT NOT NULL DEFAULT 'ai'"),
    ("reply_text", "TEXT NOT NULL DEFAULT ''"),
)

VALID_VOTES = ("up", "down", "")
MAX_TEXT = 128
MAX_COMMENT = 500
MAX_REPLY_SNIPPET = 300


def init_chat_feedback(cur) -> None:
    """SQLite 建表，由 db.init_db 在同一事务内调用。"""
    cur.executescript(SQLITE_SCHEMA)


def _check_thread(thread_id: str) -> str:
    tid = str(thread_id or "").strip()
    if not tid or len(tid) > MAX_TEXT:
        raise ValueError("会话标识无效")
    return tid


def _context(conn, thread_id: str, ticket_id: str = "") -> dict:
    """从决策快照与人工队列还原会话上下文，让反馈不成为孤立数据。"""
    tid = ticket_id or thread_id
    d = conn.execute(
        "SELECT id, query, category, draft_reply, prompt_version, model"
        " FROM decisions WHERE ticket_id=? ORDER BY id DESC LIMIT 1", (tid,)
    ).fetchone()
    q = conn.execute(
        "SELECT id, decision_id, category, query, ai_draft"
        " FROM human_queue WHERE ticket_id=? ORDER BY id DESC LIMIT 1", (tid,)
    ).fetchone()
    return {
        "decision": dict(d) if d else {},
        "queue": dict(q) if q else {},
        "query": (dict(d) if d else {}).get("query") or (dict(q) if q else {}).get("query") or "",
        "category": (dict(d) if d else {}).get("category") or (dict(q) if q else {}).get("category") or "",
    }


def _close_hard_case(hard_case_id: int, note: str, conn) -> None:
    if hard_case_id > 0:
        resolve_hard_case(int(hard_case_id), True, by="user_feedback",
                          note=note, conn=conn)


def vote_message(thread_id: str, msg_key: str, vote: str,
                 ticket_id: str = "", decision_id: int = 0,
                 speaker: str = "ai", reply_text: str = "") -> dict:
    """记录/修改/取消一条消息的赞踩；点踩自动进难例池，改评自动关闭。"""
    tid = _check_thread(thread_id)
    key = str(msg_key or "").strip()
    if not key or len(key) > MAX_TEXT:
        raise ValueError("消息标识无效")
    v = str(vote or "").strip().lower()
    if v not in VALID_VOTES:
        raise ValueError("反馈类型仅支持 up / down")
    spk = "human" if str(speaker or "").strip().lower() == "human" else "ai"
    snippet = mask_pii(str(reply_text or "").strip())[:MAX_REPLY_SNIPPET]
    with get_conn(immediate=True) as conn:
        ctx = _context(conn, tid, ticket_id)
        did = int(decision_id or 0) or int(ctx["decision"].get("id") or 0) \
            or int(ctx["queue"].get("decision_id") or 0)
        qid = int(ctx["queue"].get("id") or 0)
        old = conn.execute(
            "SELECT id, hard_case_id FROM chat_feedback"
            " WHERE thread_id=? AND msg_key=? AND kind='message'", (tid, key)
        ).fetchone()
        prev_hcid = int(old["hard_case_id"] or 0) if old else 0
        hcid = prev_hcid

        if v == "down" and not prev_hcid:
            reason = "用户点踩：人工回复" if spk == "human" else "用户点踩：AI 回复"
            query = (ctx["query"] or tid)[:500]
            hcid = add_hard_case(
                query=query,
                source=ctx["decision"].get("model") or "chat_vote",
                category=ctx["category"],
                reason=reason,
                ticket_id=tid,
                decision_id=did,
                thread_id=tid,
                ai_draft=str(ctx["decision"].get("draft_reply") or "")[:1000],
                prompt_version=str(ctx["decision"].get("prompt_version") or ""),
                conn=conn,
            )
        elif v != "down" and prev_hcid:
            _close_hard_case(prev_hcid, "用户改评有帮助或取消点踩，自动关闭", conn)
            hcid = 0

        conn.execute(
            "INSERT INTO chat_feedback(thread_id, kind, msg_key, vote, ticket_id,"
            " decision_id, queue_id, speaker, reply_text, hard_case_id)"
            " VALUES (?, 'message', ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(thread_id, msg_key) WHERE kind='message'"
            " DO UPDATE SET vote=excluded.vote, ticket_id=excluded.ticket_id,"
            " decision_id=excluded.decision_id, queue_id=excluded.queue_id,"
            " speaker=excluded.speaker, reply_text=excluded.reply_text,"
            " hard_case_id=excluded.hard_case_id, updated_at=CURRENT_TIMESTAMP",
            (tid, key, v, str(ticket_id or tid)[:MAX_TEXT], did, qid,
             spk, snippet, hcid),
        )
    return {"ok": True, "thread_id": tid, "msg_key": key, "vote": v,
            "decision_id": did, "hard_case_id": hcid}


def set_satisfaction(thread_id: str, queue_id: int, rating: int,
                     comment: str = "") -> dict:
    """人工结单后的满意度评价：写事件流水、低分进难例池、决策详情可回看。"""
    tid = _check_thread(thread_id)
    try:
        qid = int(queue_id)
        score = int(rating)
    except (TypeError, ValueError) as exc:
        raise ValueError("工单编号或评分无效") from exc
    if qid <= 0 or score < 1 or score > 5:
        raise ValueError("评分须为 1 到 5")
    text = mask_pii(str(comment or "").strip())[:MAX_COMMENT]
    with get_conn(immediate=True) as conn:
        row = conn.execute(
            "SELECT status, ticket_id, decision_id, query, category, ai_draft"
            " FROM human_queue WHERE id=?", (qid,)
        ).fetchone()
        if not row:
            raise ValueError("人工工单不存在")
        if row["status"] != "resolved":
            raise ValueError("工单结单后才能评价")
        did = int(row["decision_id"] or 0)
        old = conn.execute(
            "SELECT id, hard_case_id FROM chat_feedback"
            " WHERE queue_id=? AND kind='satisfaction'", (qid,)
        ).fetchone()
        prev_hcid = int(old["hard_case_id"] or 0) if old else 0
        hcid = prev_hcid
        detail = f"客户满意度 {score} 分" + (("：" + text) if text else "")
        ev = conn.execute(
            "SELECT id FROM human_events WHERE queue_id=? AND action='satisfaction'"
            " ORDER BY id LIMIT 1", (qid,)
        ).fetchone()
        if ev:
            conn.execute(
                "UPDATE human_events SET detail=? WHERE id=?", (detail, ev["id"])
            )
        else:
            conn.execute(
                "INSERT INTO human_events(queue_id, action, actor, detail)"
                " VALUES (?, 'satisfaction', 'customer', ?)", (qid, detail)
            )

        if score <= 3 and not prev_hcid:
            hcid = add_hard_case(
                query=(row["query"] or tid)[:500],
                source="满意度评价",
                category=row["category"] or "",
                reason=f"人工结单满意度低分：{score}分",
                ticket_id=str(row["ticket_id"] or tid),
                decision_id=did,
                thread_id=tid,
                ai_draft=(row["ai_draft"] or "")[:1000],
                conn=conn,
            )
        elif score >= 4 and prev_hcid:
            _close_hard_case(prev_hcid, "客户改评满意，自动关闭低分难例", conn)
            hcid = 0

        conn.execute(
            "INSERT INTO chat_feedback(thread_id, kind, rating, comment, queue_id,"
            " ticket_id, decision_id, hard_case_id)"
            " VALUES (?, 'satisfaction', ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(queue_id) WHERE kind='satisfaction'"
            " DO UPDATE SET rating=excluded.rating, comment=excluded.comment,"
            " thread_id=excluded.thread_id, ticket_id=excluded.ticket_id,"
            " decision_id=excluded.decision_id, hard_case_id=excluded.hard_case_id,"
            " updated_at=CURRENT_TIMESTAMP",
            (tid, score, text, qid, str(row["ticket_id"] or tid)[:MAX_TEXT],
             did, hcid),
        )
    return {"ok": True, "queue_id": qid, "rating": score,
            "decision_id": did, "hard_case_id": hcid}


def get_thread_feedback(thread_id: str) -> dict:
    """回读一个会话的赞踩与满意度，页面刷新/重进后状态不丢。"""
    tid = _check_thread(thread_id)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT kind, msg_key, vote, rating, comment, queue_id, ticket_id,"
            " decision_id, hard_case_id, speaker, reply_text, created_at, updated_at"
            " FROM chat_feedback WHERE thread_id=?", (tid,)
        ).fetchall()
    rows = [dict(r) for r in rows]
    votes = {r["msg_key"]: r["vote"] for r in rows
             if r["kind"] == "message" and r["vote"]}
    sats = [
        {"queue_id": r["queue_id"], "rating": r["rating"], "comment": r["comment"],
         "decision_id": r["decision_id"], "hard_case_id": r["hard_case_id"],
         "updated_at": r["updated_at"]}
        for r in rows if r["kind"] == "satisfaction"
    ]
    return {
        "votes": votes,
        "satisfactions": sats,
        "items": [
            {"key": r["msg_key"], "vote": r["vote"], "speaker": r["speaker"],
             "reply_text": r["reply_text"], "decision_id": r["decision_id"],
             "hard_case_id": r["hard_case_id"], "updated_at": r["updated_at"]}
            for r in rows if r["kind"] == "message"
        ],
    }


def chat_feedback_stats() -> dict:
    """面向评测看板的用户侧质量指标：赞踩、满意度、联动难例。"""
    with get_conn() as conn:
        v = conn.execute(
            "SELECT SUM(CASE WHEN vote='up' THEN 1 ELSE 0 END) AS up,"
            " SUM(CASE WHEN vote='down' THEN 1 ELSE 0 END) AS down,"
            " SUM(CASE WHEN hard_case_id>0 THEN 1 ELSE 0 END) AS linked"
            " FROM chat_feedback WHERE kind='message' AND vote<>''"
        ).fetchone()
        s = conn.execute(
            "SELECT COUNT(*) AS n, AVG(rating) AS avg,"
            " SUM(CASE WHEN rating<=3 THEN 1 ELSE 0 END) AS low"
            " FROM chat_feedback WHERE kind='satisfaction'"
        ).fetchone()
    up, down = int(v["up"] or 0), int(v["down"] or 0)
    n = int(s["n"] or 0)
    return {
        "votes": up + down,
        "votes_up": up,
        "votes_down": down,
        "helpful_rate": round(up / (up + down), 3) if (up + down) else 0.0,
        "vote_linked_hard_cases": int(v["linked"] or 0),
        "satisfaction_count": n,
        "satisfaction_avg": round(float(s["avg"] or 0), 2),
        "satisfaction_low": int(s["low"] or 0),
    }
