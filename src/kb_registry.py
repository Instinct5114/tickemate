"""知识库条目注册表：版本管理 + 生效失效 + 审核状态 + 冲突消解。

为什么需要这一层（而不是直接改 data/kb/*.md）：

真实业务里知识库不是"改完 md 重启服务"——运营要能：
- 写一条新规但先不生效（draft），审核通过才发布（published）；
- 给条款设生效/失效时间（活动规则、临时政策到期自动下架）；
- 同一主题出现新旧两条时，靠优先级 + 生效时间消解冲突，而不是两条都检索出来
  让客服拿到互相矛盾的答案；
- 每次改动留版本，出事能回滚。

设计原则：**注册表是覆盖层，不是内容的唯一来源**。
正文仍在 md 文件里（沿用现有 split_markdown 的语义边界），注册表只存"元信息"。
未登记的 source 一律视为 published、永久生效、优先级 0 —— 这样现有 5 个 md
和全部评测用例的行为完全不变，注册表是"按需启用"的增强。

冲突消解策略（同一 topic 多条同时生效时）：
1. 只认 status=published 且在生效窗口内的条目；
2. 同 topic 若有多条，priority 高者胜；priority 相同则 updated_at 新者胜；
3. 被淘汰的条目不进检索（不是简单降权，而是"旧规让位新规"）。
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Optional

from .db import get_conn

# ------------------------------------------------------------------ 建表

SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_entries (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    source       TEXT NOT NULL UNIQUE,   -- 对应 split_markdown 的 source：文件名.md#标题
    topic        TEXT NOT NULL DEFAULT '',  -- 冲突消解的分组键（同 topic 互斥）
    version      INTEGER NOT NULL DEFAULT 1,
    status       TEXT NOT NULL DEFAULT 'draft',  -- draft/published/archived
    priority     INTEGER NOT NULL DEFAULT 0,     -- 同 topic 冲突时高者胜
    effective_from TEXT,                 -- ISO 日期/时间，NULL=不限
    effective_to   TEXT,                 -- ISO 日期/时间，NULL=永不过期
    content_hash TEXT NOT NULL DEFAULT '', -- 正文指纹，内容变更时提醒升级版本
    change_note  TEXT NOT NULL DEFAULT '',
    reviewed_by  TEXT NOT NULL DEFAULT '',
    reviewed_at  TEXT,
    created_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_kb_entries_topic ON kb_entries(topic);
CREATE INDEX IF NOT EXISTS idx_kb_entries_status ON kb_entries(status);

-- 审核/变更流水：谁在何时把哪条从什么状态改成什么状态。合规审计要能追溯。
CREATE TABLE IF NOT EXISTS kb_audit (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    source      TEXT NOT NULL,
    action      TEXT NOT NULL,   -- register/publish/archive/update/bump_version
    detail      TEXT NOT NULL DEFAULT '',
    actor       TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_kb_audit_source ON kb_audit(source);
"""

_VALID_STATUS = ("draft", "published", "archived")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def init_kb_registry(conn=None) -> None:
    """建注册表（幂等）。由 db.init_db 一并调用，避免两处初始化。

    接受外部 conn：init_db 在同一事务里调用本函数，复用连接才不会
    在事务未提交时开第二个连接抢锁（SQLite 写锁是排他的）。
    """
    if conn is not None:
        conn.executescript(SCHEMA)
        return
    with get_conn() as conn:
        conn.executescript(SCHEMA)


def content_hash(text: str) -> str:
    """正文指纹：md 内容变了，注册表能检测出"该升级版本了"。"""
    return hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:16]


# ------------------------------------------------------------------ 写入

def upsert_entry(
    source: str,
    topic: str = "",
    status: str = "draft",
    priority: int = 0,
    effective_from: Optional[str] = None,
    effective_to: Optional[str] = None,
    content_hash_value: str = "",
    change_note: str = "",
    actor: str = "",
    bump_version: bool = False,
) -> dict:
    """登记/更新一个条目。返回登记后的完整行。

    bump_version=True 时版本号 +1；否则首次登记为 1、重复登记保持原版本号
    （只改元信息不算内容升级）。topic 留空时退化为 source 本身，
    即"不参与跨条目冲突消解"。
    """
    if status not in _VALID_STATUS:
        raise ValueError(f"非法 status={status!r}，须为 {_VALID_STATUS}")
    if effective_from and effective_to and effective_from > effective_to:
        raise ValueError("effective_from 不能晚于 effective_to")
    topic = topic or source
    with get_conn() as conn:
        old = conn.execute(
            "SELECT * FROM kb_entries WHERE source=?", (source,)
        ).fetchone()
        if old is None:
            version = 1
            conn.execute(
                "INSERT INTO kb_entries(source, topic, version, status, priority,"
                " effective_from, effective_to, content_hash, change_note, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (source, topic, version, status, priority, effective_from,
                 effective_to, content_hash_value, change_note, _now()),
            )
            action = "register"
        else:
            version = old["version"] + 1 if bump_version else old["version"]
            conn.execute(
                "UPDATE kb_entries SET topic=?, version=?, status=?, priority=?,"
                " effective_from=?, effective_to=?, content_hash=?, change_note=?,"
                " updated_at=? WHERE source=?",
                (topic, version, status, priority, effective_from, effective_to,
                 content_hash_value or old["content_hash"], change_note, _now(), source),
            )
            action = "bump_version" if bump_version else "update"
        conn.execute(
            "INSERT INTO kb_audit(source, action, detail, actor) VALUES (?,?,?,?)",
            (source, action, f"status={status} version={version} {change_note}".strip(), actor),
        )
        row = conn.execute(
            "SELECT * FROM kb_entries WHERE source=?", (source,)
        ).fetchone()
    return dict(row)


def publish(source: str, actor: str = "", priority: int | None = None) -> bool:
    """审核通过：draft → published。可同时调整优先级。"""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM kb_entries WHERE source=?", (source,)
        ).fetchone()
        if row is None:
            return False
        conn.execute(
            "UPDATE kb_entries SET status='published', priority=?,"
            " reviewed_by=?, reviewed_at=?, updated_at=? WHERE source=?",
            (priority if priority is not None else row["priority"],
             actor or row["reviewed_by"], _now(), _now(), source),
        )
        conn.execute(
            "INSERT INTO kb_audit(source, action, detail, actor) VALUES (?,?,?,?)",
            (source, "publish", f"priority={priority if priority is not None else row['priority']}", actor),
        )
    return True


def archive(source: str, actor: str = "") -> bool:
    """下架：任一状态 → archived（不再进检索，但保留版本历史）。"""
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE kb_entries SET status='archived', updated_at=? WHERE source=?",
            (_now(), source),
        )
        if cur.rowcount == 0:
            return False
        conn.execute(
            "INSERT INTO kb_audit(source, action, detail, actor) VALUES (?,?,?,?)",
            (source, "archive", "", actor),
        )
    return True


def delete_entry(source: str, actor: str = "") -> bool:
    """彻底删除登记（不删 md 正文）。删除后该 source 回到"未登记=默认放行"。"""
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM kb_entries WHERE source=?", (source,))
        if cur.rowcount == 0:
            return False
        conn.execute(
            "INSERT INTO kb_audit(source, action, detail, actor) VALUES (?,?,?,?)",
            (source, "delete", "deregistered", actor),
        )
    return True


# ------------------------------------------------------------------ 读取

def get_entry(source: str) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM kb_entries WHERE source=?", (source,)
        ).fetchone()
    return dict(row) if row else None


def list_entries(status: str | None = None, limit: int = 200) -> list[dict]:
    with get_conn() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM kb_entries WHERE status=? ORDER BY updated_at DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM kb_entries ORDER BY updated_at DESC LIMIT ?", (limit,)
            ).fetchall()
    return [dict(r) for r in rows]


def audit_log(source: str | None = None, limit: int = 100) -> list[dict]:
    with get_conn() as conn:
        if source:
            rows = conn.execute(
                "SELECT * FROM kb_audit WHERE source=? ORDER BY id DESC LIMIT ?",
                (source, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM kb_audit ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
    return [dict(r) for r in rows]


# ------------------------------------------------------------------ 策略过滤（核心）

def _in_window(entry: dict, now: datetime) -> bool:
    """判断条目在 now 时刻是否处于生效窗口内。NULL 端表示无限。"""
    def parse(s: str | None) -> datetime | None:
        if not s:
            return None
        try:
            # 同时支持 'YYYY-MM-DD' 和 'YYYY-MM-DD HH:MM:SS'
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
        # 注册表里的时间戳不带时区（CURRENT_TIMESTAMP 和运营填写习惯），
        # 统一按 UTC 解释，否则和带 tzinfo 的 now 比较会抛 TypeError。
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt

    ef, et = parse(entry.get("effective_from")), parse(entry.get("effective_to"))
    if ef and now < ef:
        return False
    if et and now > et:
        return False
    return True


def apply_policy(
    chunks: list[dict],
    now: Optional[datetime] = None,
) -> tuple[list[dict], dict]:
    """对切块后的 chunks 应用注册表策略，返回 (可用 chunks, 决策报告)。

    规则（对每一个 source）：
    - 未登记 → 默认放行（兼容现有 md 与评测）；
    - status != published → 过滤（草稿/归档不进检索）；
    - 不在生效窗口 → 过滤；
    - 同 topic 多条都合格 → 按 priority 降序、updated_at 降序，只留胜出者；
      被淘汰的记录进 report['suppressed_conflicts']。

    report 供 /health 和排障使用——"为什么这条没被检索到"必须能回答。
    """
    now = now or datetime.now(timezone.utc)
    entries = {e["source"]: e for e in list_entries(limit=1000)}

    candidates: list[tuple[dict, dict]] = []  # (chunk, entry or 默认entry)
    default_entry = {"status": "published", "priority": 0, "topic": "",
                     "effective_from": None, "effective_to": None, "updated_at": ""}
    dropped: list[dict] = []
    for c in chunks:
        src = c.get("source", "")
        e = entries.get(src)
        if e is None:
            candidates.append((c, dict(default_entry, topic=f"__solo__{src}")))
            continue
        if e["status"] != "published":
            dropped.append({"source": src, "reason": f"status={e['status']}"})
            continue
        if not _in_window(e, now):
            dropped.append({"source": src, "reason": "out_of_effective_window"})
            continue
        candidates.append((c, e))

    # 同 topic 冲突消解：只允许一个胜出者
    by_topic: dict[str, list[tuple[dict, dict]]] = {}
    for pair in candidates:
        by_topic.setdefault(pair[1]["topic"] or f"__solo__{pair[0]['source']}", []).append(pair)

    kept: list[dict] = []
    suppressed: list[dict] = []
    for topic, pairs in by_topic.items():
        if len(pairs) == 1:
            kept.append(pairs[0][0])
            continue
        pairs_sorted = sorted(
            pairs,
            key=lambda p: (p[1]["priority"], p[1].get("updated_at") or ""),
            reverse=True,
        )
        winner = pairs_sorted[0]
        kept.append(winner[0])
        for c, e in pairs_sorted[1:]:
            suppressed.append({
                "source": c.get("source", ""), "topic": topic,
                "reason": "lost_conflict",
                "winner": winner[0].get("source", ""),
                "winner_priority": winner[1]["priority"],
            })

    report = {
        "total": len(chunks),
        "registered": len(entries),
        "available": len(kept),
        "dropped": dropped,
        "suppressed_conflicts": suppressed,
    }
    return kept, report


def detect_conflicts() -> list[dict]:
    """主动检测潜在冲突：同 topic 多条 published 条目。

    与 apply_policy 的区别：这里不看生效窗口，而是把"未来会同时生效"的
    冲突也提前暴露给运营，便于在发布前处理。返回按 topic 分组的冲突清单。
    """
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT source, topic, priority, effective_from, effective_to, version"
            " FROM kb_entries WHERE status='published' ORDER BY topic, priority DESC"
        ).fetchall()
    by_topic: dict[str, list[dict]] = {}
    for r in rows:
        by_topic.setdefault(r["topic"] or r["source"], []).append(dict(r))
    conflicts = []
    for topic, items in by_topic.items():
        if len(items) > 1:
            conflicts.append({
                "topic": topic,
                "count": len(items),
                "winner": items[0]["source"],
                "items": items,
            })
    return conflicts


def last_policy_report() -> dict:
    """返回最近一次 apply_policy 的报告摘要（进程内缓存，给 /health 用）。"""
    return dict(_LAST_REPORT)


_LAST_REPORT: dict = {
    "total": 0, "registered": 0, "available": 0,
    "dropped": [], "suppressed_conflicts": [],
}


def set_last_report(report: dict) -> None:
    global _LAST_REPORT
    _LAST_REPORT = report
