"""用户对话反馈：消息点赞/点踩 + 人工结单满意度评价。

此前门户只展示回复，客户"答得好不好"没有任何落点；人工结单后也没有
满意度回执，运营无法区分"AI 答错"和"答对了但客户不满意"。

本模块把两类反馈落到同一张表，SQLite / PostgreSQL 共用同一份业务 SQL：
- kind='message'：对每条 AI / 人工回复投票，按 (thread_id, msg_key) 幂等覆盖；
- kind='satisfaction'：对已结单人工工单评分，按 queue_id 幂等覆盖。

评价留言可能含 PII，入库前统一脱敏；快速删除按 created_at / thread_id 清理。
"""
from __future__ import annotations

from typing import Optional

from .db import get_conn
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
    created_at   TIMESTAMPTZ DEFAULT NOW(),
    updated_at   TIMESTAMPTZ DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_cf_message
    ON chat_feedback(thread_id, msg_key) WHERE kind='message';
CREATE UNIQUE INDEX IF NOT EXISTS idx_cf_sat
    ON chat_feedback(queue_id) WHERE kind='satisfaction';
CREATE INDEX IF NOT EXISTS idx_cf_thread ON chat_feedback(thread_id, kind);
"""

VALID_VOTES = ("up", "down", "")
MAX_TEXT = 128
MAX_COMMENT = 500


def init_chat_feedback(cur) -> None:
    """SQLite 建表，由 db.init_db 在同一事务内调用。"""
    cur.executescript(SQLITE_SCHEMA)


def _check_thread(thread_id: str) -> str:
    tid = str(thread_id or "").strip()
    if not tid or len(tid) > MAX_TEXT:
        raise ValueError("会话标识无效")
    return tid


def vote_message(thread_id: str, msg_key: str, vote: str,
                 ticket_id: str = "") -> dict:
    """记录/修改/取消一条消息的赞踩。同消息重复提交覆盖，不产生重复行。"""
    tid = _check_thread(thread_id)
    key = str(msg_key or "").strip()
    if not key or len(key) > MAX_TEXT:
        raise ValueError("消息标识无效")
    v = str(vote or "").strip().lower()
    if v not in VALID_VOTES:
        raise ValueError("反馈类型仅支持 up / down")
    with get_conn(immediate=True) as conn:
        conn.execute(
            "INSERT INTO chat_feedback(thread_id, kind, msg_key, vote, ticket_id)"
            " VALUES (?, 'message', ?, ?, ?)"
            " ON CONFLICT(thread_id, msg_key) WHERE kind='message'"
            " DO UPDATE SET vote=excluded.vote, ticket_id=excluded.ticket_id,"
            " updated_at=CURRENT_TIMESTAMP",
            (tid, key, v, str(ticket_id or "")[:MAX_TEXT]),
        )
    return {"ok": True, "thread_id": tid, "msg_key": key, "vote": v}


def set_satisfaction(thread_id: str, queue_id: int, rating: int,
                     comment: str = "") -> dict:
    """人工结单后的满意度评价。只有已结单的人工工单可评价，防未结单提前打分。"""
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
            "SELECT status, ticket_id FROM human_queue WHERE id=?", (qid,)
        ).fetchone()
        if not row:
            raise ValueError("人工工单不存在")
        if row["status"] != "resolved":
            raise ValueError("工单结单后才能评价")
        conn.execute(
            "INSERT INTO chat_feedback(thread_id, kind, rating, comment, queue_id, ticket_id)"
            " VALUES (?, 'satisfaction', ?, ?, ?, ?)"
            " ON CONFLICT(queue_id) WHERE kind='satisfaction'"
            " DO UPDATE SET rating=excluded.rating, comment=excluded.comment,"
            " thread_id=excluded.thread_id, ticket_id=excluded.ticket_id,"
            " updated_at=CURRENT_TIMESTAMP",
            (tid, score, text, qid, str(row["ticket_id"] or "")[:MAX_TEXT]),
        )
    return {"ok": True, "queue_id": qid, "rating": score}


def get_thread_feedback(thread_id: str) -> dict:
    """回读一个会话的赞踩与满意度，页面刷新/重进后状态不丢。"""
    tid = _check_thread(thread_id)
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT kind, msg_key, vote, rating, comment, queue_id, created_at, updated_at"
            " FROM chat_feedback WHERE thread_id=?", (tid,)
        ).fetchall()
    votes = {r["msg_key"]: r["vote"] for r in rows
             if r["kind"] == "message" and r["vote"]}
    sats = [
        {"queue_id": r["queue_id"], "rating": r["rating"], "comment": r["comment"],
         "updated_at": r["updated_at"]}
        for r in rows if r["kind"] == "satisfaction"
    ]
    return {"votes": votes, "satisfactions": sats}
