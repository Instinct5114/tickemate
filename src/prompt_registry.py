"""Prompt 版本管理（第⑨项）：registry + 版本追踪 + 实验归因。

解决三个真实问题：
1. **改 prompt 不留痕** — 正文、sha256、变更说明、创建人、激活时间全部落库，
   任何时候能回答"线上现在跑的是哪一版正文"；
2. **切换靠改代码重新发版** — 注册表里 `activate` 即生效，放量/回滚是运营动作，
   同一 name 只有一个 active，激活新版本自动归档旧版本；
3. **第⑧项实验变体的 `prompt_version` 只做标签归因** — `resolve_all` 把变体指定
   的版本作为最高优先级覆盖，真正替换掉送进模型的 system 正文。

解析优先级：实验变体覆盖 > 全局 active 版本 > 内置基线。
任何异常/坏版本都回退内置基线并记 `source=builtin_fallback`，
prompt 资产绝不能让工单主流程硬失败。
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any

from . import audit
from .db import get_conn
from .prompts import BUILTIN_SYSTEMS, REQUIRED_ANCHORS

PROMPT_NAMES = ("classify", "draft", "selfcheck")
VALID_STATUS = ("builtin", "draft", "active", "archived")
_VERSION_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
# 模板里允许出现的输入变量（其余单花括号一律视为坏模板，避免 format 时 KeyError）
_ALLOWED_VARS = {"categories"}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize(row: Any) -> dict:
    return dict(row)


def _audit(actor: str, action: str, target: str, detail: dict) -> None:
    audit.record_event(actor, action, target=target, status=200, detail=detail)


def _check_template(name: str, content: str) -> None:
    """上线前校验：锚点齐全 + 无非法占位符 + 花括号可正常 format。"""
    if name not in PROMPT_NAMES:
        raise ValueError(f"模板名必须是 {PROMPT_NAMES} 之一")
    if not isinstance(content, str) or len(content.strip()) < 40:
        raise ValueError("模板正文太短（至少 40 字符），拒绝上线")
    missing = [a for a in REQUIRED_ANCHORS[name] if a not in content]
    if missing:
        raise ValueError(f"模板缺少必要锚点：{', '.join(missing)}")
    # 去掉 {{...}} 转义后，剩下的 {xxx} 必须都在允许集里
    unescaped = re.sub(r"\{\{|\}\}", "", content)
    bad = [v for v in re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", unescaped)
           if v not in _ALLOWED_VARS]
    if bad:
        raise ValueError(f"模板含未声明的占位符 {bad}，只允许 {sorted(_ALLOWED_VARS)}")
    try:
        content.format(**{v: "" for v in _ALLOWED_VARS})
    except (KeyError, ValueError, IndexError) as e:
        raise ValueError(f"模板花括号不合法：{e}") from e


def bootstrap_builtin(cursor: Any = None) -> int:
    """把内置基线登记为 `builtin` 版本（幂等），供查看/复制/对比。

    builtin 版本不可激活；它的存在是为了让"改了什么"有可比对的原版正文。
    传入 init_db 的 cursor 时复用同一事务，避免 SQLite 同连接嵌套写锁。
    """
    now = _now()
    n = 0
    def _do(conn: Any) -> int:
        cnt = 0
        for name, content in BUILTIN_SYSTEMS.items():
            cur = conn.execute(
                "INSERT OR IGNORE INTO prompt_versions(name, version, content, content_sha256,"
                " status, changelog, created_by, created_at, activated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (name, "builtin", content, _sha(content), "builtin",
                 "代码内置基线", "system", now, ""),
            )
            cnt += 1 if (cur.rowcount or 0) > 0 else 0
        return cnt
    if cursor is not None:
        return _do(cursor)
    with get_conn() as conn:
        return _do(conn)


def list_versions(name: str | None = None) -> list[dict]:
    with get_conn() as conn:
        if name:
            rows = conn.execute(
                "SELECT * FROM prompt_versions WHERE name=? ORDER BY id", (name,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM prompt_versions ORDER BY id").fetchall()
    return [_normalize(r) for r in rows]


def get_version(name: str, version: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM prompt_versions WHERE name=? AND version=?", (name, version)
        ).fetchone()
    return _normalize(row) if row else None


def create_version(name: str, version: str, content: str, changelog: str = "",
                   actor: str = "system") -> dict:
    """登记一版 prompt 正文（默认 draft，不自动生效）。"""
    version = str(version or "").strip()
    if not _VERSION_RE.match(version) or version == "builtin":
        raise ValueError("版本号仅允许 1-32 位字母/数字/下划线/点/连字符，且不能叫 builtin")
    _check_template(name, content)
    if get_version(name, version):
        raise ValueError(f"版本 {name}/{version} 已存在，请用新版本号")
    now = _now()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO prompt_versions(name, version, content, content_sha256,"
            " status, changelog, created_by, created_at, activated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (name, version, content, _sha(content), "draft",
             str(changelog or "")[:500], str(actor)[:64], now, ""),
        )
    _audit(actor, "prompt.create", f"{name}/{version}",
           {"name": name, "version": version, "sha256": _sha(content),
            "changelog": str(changelog or "")[:200]})
    return get_version(name, version)  # type: ignore[return-value]


def active_versions() -> dict[str, dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM prompt_versions WHERE status='active'"
        ).fetchall()
    return {r["name"]: _normalize(r) for r in rows}


def activate(name: str, version: str, actor: str = "system") -> dict:
    """设为全局生效：同一 name 的旧 active 自动归档，原子事务 + 审计。"""
    row = get_version(name, version)
    if not row:
        raise ValueError(f"版本 {name}/{version} 不存在")
    if row["status"] == "builtin":
        raise ValueError("内置基线不可激活，请基于它创建新版本")
    if row["status"] == "active":
        return row
    now = _now()
    with get_conn() as conn:
        conn.execute(
            "UPDATE prompt_versions SET status='archived' WHERE name=? AND status='active'",
            (name,),
        )
        conn.execute(
            "UPDATE prompt_versions SET status='active', activated_at=? WHERE name=? AND version=?",
            (now, name, version),
        )
        # 激活历史只追加：activated_at 会被覆盖，不能拿它当回滚顺序依据
        conn.execute(
            "INSERT INTO prompt_activation_log(name, version, actor, activated_at)"
            " VALUES (?,?,?,?)", (name, version, str(actor)[:64], now),
        )
    _audit(actor, "prompt.activate", f"{name}/{version}",
           {"name": name, "version": version, "sha256": row["content_sha256"]})
    return get_version(name, version)  # type: ignore[return-value]


def archive_version(name: str, version: str, actor: str = "system") -> dict:
    row = get_version(name, version)
    if not row:
        raise ValueError(f"版本 {name}/{version} 不存在")
    if row["status"] != "active":
        raise ValueError("只有 active 版本能下线")
    with get_conn() as conn:
        conn.execute(
            "UPDATE prompt_versions SET status='archived' WHERE name=? AND version=?",
            (name, version),
        )
    _audit(actor, "prompt.archive", f"{name}/{version}", {"name": name, "version": version})
    return get_version(name, version)  # type: ignore[return-value]


def rollback_active(name: str, actor: str = "system") -> dict:
    """一键回滚：回到上一个激活过的版本；没有历史则下线当前 active 回到内置基线。"""
    if name not in PROMPT_NAMES:
        raise ValueError(f"模板名必须是 {PROMPT_NAMES} 之一")
    current = (active_versions().get(name) or {}).get("version", "")
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT version FROM prompt_activation_log WHERE name=?"
            " ORDER BY id DESC LIMIT 50", (name,)
        ).fetchall()
    # 按真实激活序列回溯：找最近一次"不是当前版本"的激活记录
    prev = next((r["version"] for r in rows if r["version"] != current), "")
    if prev and get_version(name, prev):
        out = activate(name, prev, actor=actor)
        _audit(actor, "prompt.rollback", f"{name}/{prev}",
               {"name": name, "to_version": prev})
        return {"rolled_back_to": prev, "version": out}
    cur = active_versions().get(name)
    if cur:
        archive_version(name, cur["version"], actor=actor)
        _audit(actor, "prompt.rollback", f"{name}/builtin",
               {"name": name, "to_version": "builtin"})
        return {"rolled_back_to": "builtin", "version": None}
    return {"rolled_back_to": "builtin", "version": None, "already_builtin": True}


def resolve(name: str, override_version: str = "") -> dict:
    """解析某模板真正生效的正文。

    override_version 来自第⑧项实验变体的 prompt_version，是最高优先级；
    覆盖未命中会明确记 `override_miss`，再按 active → builtin 回退。
    """
    if name not in PROMPT_NAMES:
        raise ValueError(f"模板名必须是 {PROMPT_NAMES} 之一")
    override = str(override_version or "").strip()
    miss = ""
    try:
        if override:
            row = get_version(name, override)
            if row and row["status"] != "builtin":
                return {"name": name, "version": row["version"], "content": row["content"],
                        "sha256": row["content_sha256"], "source": "experiment_variant",
                        "override_miss": ""}
            miss = f"{name}/{override} 未登记或为内置基线"
        active = active_versions().get(name)
        if active:
            return {"name": name, "version": active["version"], "content": active["content"],
                    "sha256": active["content_sha256"], "source": "active",
                    "override_miss": miss}
    except Exception:  # noqa: BLE001 - prompt 资产问题绝不让工单失败
        return {"name": name, "version": "builtin", "content": BUILTIN_SYSTEMS[name],
                "sha256": _sha(BUILTIN_SYSTEMS[name]), "source": "builtin_fallback",
                "override_miss": miss or "注册表不可用"}
    return {"name": name, "version": "builtin", "content": BUILTIN_SYSTEMS[name],
            "sha256": _sha(BUILTIN_SYSTEMS[name]), "source": "builtin",
            "override_miss": miss}


def version_tag(resolved: dict[str, dict]) -> str:
    """把生效版本压成可归因的标签，写进 decisions.prompt_version。"""
    parts = [f"{r['name']}:{r['version']}" for r in resolved.values()
             if r["source"] not in ("builtin", "builtin_fallback")]
    return "|".join(parts) if parts else "builtin"


def resolve_all(override_version: str = "") -> dict:
    """一次解析三个模板，供 run_ticket 注入 state（节点不再各自查库）。"""
    resolved = {n: resolve(n, override_version) for n in PROMPT_NAMES}
    return {"resolved": resolved, "prompt_version": version_tag(resolved),
            "override_version": str(override_version or "").strip(),
            "override_miss": [r["override_miss"] for r in resolved.values()
                              if r["override_miss"]]}


def system_template(state: dict, name: str) -> str | None:
    """节点取用：内置/回退返回 None（用代码内置常量），否则返回注册表正文。"""
    r = (state.get("prompt_versions") or {}).get("resolved", {}).get(name)
    if not r or r["source"] in ("builtin", "builtin_fallback"):
        return None
    return r["content"]


def activation_history(name: str | None = None, limit: int = 20) -> list[dict]:
    """激活历史（最近在前），回滚定位与审计复盘用。"""
    with get_conn() as conn:
        if name:
            rows = conn.execute(
                "SELECT * FROM prompt_activation_log WHERE name=? ORDER BY id DESC LIMIT ?",
                (name, int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM prompt_activation_log ORDER BY id DESC LIMIT ?", (int(limit),)
            ).fetchall()
    return [_normalize(r) for r in rows]


def registry_info() -> dict:
    """/health 摘要：当前生效版本与覆盖来源，不返回正文。"""
    active = active_versions()
    return {
        "registered": len(list_versions()),
        "activations": len(activation_history(limit=1000)),
        "active": {n: {"version": r["version"], "sha256": r["content_sha256"]}
                   for n, r in active.items()},
        "builtin": list(PROMPT_NAMES),
    }


def version_report() -> dict:
    """按 decisions.prompt_version 归因：回答"哪一版 prompt 效果更好"。

    只统计有 prompt_version 的新决策；历史空值归到 unknown 且不参与对比。
    """
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT COALESCE(NULLIF(prompt_version,''),'unknown') AS pv, COUNT(*) AS n,"
            " SUM(CASE WHEN need_human=1 THEN 1 ELSE 0 END) AS handoff,"
            " AVG(confidence) AS avg_confidence, AVG(cost_cny) AS avg_cost_cny,"
            " SUM(cost_tokens) AS total_tokens"
            " FROM decisions GROUP BY pv ORDER BY n DESC"
        ).fetchall()
        fb = conn.execute(
            "SELECT COALESCE(NULLIF(d.prompt_version,''),'unknown') AS pv, COUNT(*) AS n,"
            " SUM(CASE WHEN f.adopted=1 THEN 1 ELSE 0 END) AS adopted,"
            " AVG(f.edit_ratio) AS avg_edit_ratio"
            " FROM feedback f JOIN decisions d ON d.id=f.decision_id GROUP BY pv"
        ).fetchall()
    fb_by = {r["pv"]: dict(r) for r in fb}
    versions = []
    for r in rows:
        d = dict(r)
        pv = d["pv"]
        n = int(d["n"] or 0)
        f = fb_by.get(pv, {})
        fn = int(f.get("n") or 0)
        versions.append({
            "prompt_version": pv, "samples": n,
            "need_human_rate": round(float(d["handoff"] or 0) / n, 4) if n else 0.0,
            "avg_confidence": round(float(d["avg_confidence"] or 0), 4),
            "avg_cost_cny": round(float(d["avg_cost_cny"] or 0), 6),
            "total_tokens": int(d["total_tokens"] or 0),
            "feedback_count": fn,
            "adopted_rate": round(float(f.get("adopted") or 0) / fn, 4) if fn else 0.0,
            "avg_edit_ratio": round(float(f.get("avg_edit_ratio") or 0), 4) if fn else 0.0,
        })
    return {"versions": versions, "total_samples": sum(v["samples"] for v in versions),
            "note": "unknown 为历史未归因决策，不参与版本优劣对比"}
