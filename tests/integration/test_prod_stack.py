"""真实 PostgreSQL + Redis + PostgresSaver 集成测试（CI service containers 跑）。

与 tests/test_storage.py 的 fake 驱动契约测试不同，这里连真实实例，验证：
- /health 披露真实后端且无降级
- PG 方言（INSERT OR REPLACE / datetime('now', ?) / RETURNING id / TIMESTAMPTZ）
- PostgresSaver 跨进程共享多轮记忆
- Redis ZSET 限流跨实例共享配额
- Redis 草稿缓存跨实例共享

运行：
    pytest -q -m integration tests/integration
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
TID = "T-INTEGRATION-PROD"
THREAD = "T-INTEGRATION-THREAD"


@pytest.fixture(autouse=True)
def _require_real_instances():
    if not (os.getenv("DATABASE_URL") and os.getenv("REDIS_URL")):
        pytest.skip("需真实 PG/Redis：设置 DATABASE_URL 与 REDIS_URL 后运行")
    from src.storage import storage_info
    try:
        info = storage_info()
    except RuntimeError as e:
        pytest.fail(
            f"第⑤项要求真实 PostgreSQL/Redis，拒绝退回 SQLite：{e}；"
            "请在运行 pytest 的 Python 环境执行 pip install -r requirements-dev.txt"
        )
    if info.get("backend") != "postgres":
        pytest.fail(
            "第⑤项要求真实 PostgreSQL 后端，拒绝退回 SQLite；当前实际 backend="
            f"{info.get('backend')}（{info.get('degraded_reason') or '未装 psycopg'}）。"
            "请执行 pip install -r requirements-dev.txt 补齐宿主机驱动"
        )


@pytest.fixture(autouse=True)
def _cleanup(_require_real_instances):
    from src.db import get_conn
    from src.security import reset_limiter

    def _clear():
        with get_conn() as conn:
            for table in ("cost_events", "human_queue", "feedback", "hard_cases",
                          "decisions", "tickets"):
                conn.execute(f"DELETE FROM {table} WHERE ticket_id LIKE ?", (TID + "%",))
            exists = {
                r[0] for r in conn.execute(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema='public'"
                ).fetchall()
            } if os.getenv("DB_BACKEND") == "postgres" else None
            for table in ("checkpoints", "writes", "checkpoint_writes", "checkpoint_blobs"):
                if exists is None or table in exists:
                    try:
                        conn.execute(f"DELETE FROM {table} WHERE thread_id=?", (THREAD,))
                    except Exception:
                        pass
            conn.commit()
        reset_limiter()
        import redis
        try:
            rc = redis.Redis.from_url(os.environ["REDIS_URL"])
            for k in rc.scan_iter(match="tickemate:draft:*", count=200):
                rc.delete(k)
        except Exception:
            pass

    _clear()
    yield
    _clear()


def test_health_reports_real_backends():
    from fastapi.testclient import TestClient
    from src.api import app

    h = TestClient(app).get("/health").json()
    assert h["storage"]["backend"] == "postgres"
    assert h["cache"]["backend"] == "redis" and h["cache"]["redis_available"]
    assert h["storage"]["checkpointer_info"]["backend"] == "postgres"
    assert h["rate_limit"]["backend"] == "redis"
    assert not h["storage"]["degraded_reason"]
    assert not h["cache"]["degraded_reason"]
    assert not h["rate_limit"]["degraded_reason"]
    assert not h["storage"]["checkpointer_info"]["degraded_reason"]


def test_postgres_sql_dialects_and_decisions():
    from src.db import init_db, save_decision, save_ticket, ticket_stats

    init_db()
    save_ticket(TID + "-1", "退款多久到账", "退款售后", 0.9, False)
    save_ticket(TID + "-1", "退款多久到账（覆盖）", "退款售后", 0.95, False)  # INSERT OR REPLACE
    did = save_decision(TID + "-1", "退款多久到账", "退款售后", 0.95,
                        "refund", ["退款政策.md"], "草稿", False, "", "offline", "dev", "")
    assert did > 0
    assert ticket_stats(days=7)["total"] >= 1
    assert ticket_stats()["total"] >= 1


def _run_in_subprocess(code: str) -> str:
    env = os.environ.copy()
    # Windows 默认 locale 为 gbk，子进程日志含中文时 text=True 会由 _readerthread
    # 用 gbk 解码失败并让 r.stdout 变成 None；统一强制 UTF-8 并容忍非法字节。
    env.update({
        "USE_LLM": "0", "EMBEDDING_BACKEND": "keyword", "PYTHONPATH": str(ROOT),
        "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
    })
    r = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), env=env,
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=60)
    assert r.returncode == 0, f"子进程失败：{(r.stderr or '')[-800:]}"
    out = (r.stdout or "").strip().splitlines()
    assert out, f"子进程无输出（stderr={(r.stderr or '')[-800:]}）"
    return out[-1]


def test_postgres_saver_shares_memory_across_processes():
    _run_in_subprocess(
        "from src.graph import run_ticket; "
        f"o=run_ticket('{TID}-1','我想申请退款',thread_id='{THREAD}'); "
        "print(o.category)"
    )
    out = _run_in_subprocess(
        "from src.graph import run_ticket, get_graph; "
        f"o=run_ticket('{TID}-2','单号是 A1002',thread_id='{THREAD}'); "
        f"s=get_graph().get_state({{'configurable':{{'thread_id':'{THREAD}'}}}}); "
        "print(len((s.values or {}).get('conversation') or []))"
    )
    assert int(out) >= 4, "多轮记忆未跨进程累积"


def test_redis_rate_limit_shared_across_instances():
    from src.security import RedisSlidingLimiter

    a = RedisSlidingLimiter(os.environ["REDIS_URL"], qpm=2, per_day=10)
    b = RedisSlidingLimiter(os.environ["REDIS_URL"], qpm=2, per_day=10)
    assert a.redis_available and b.redis_available
    key = f"key:integration-{TID}"
    assert a.check(key) == (True, "")
    assert b.check(key) == (True, "")
    ok, window = a.check(key)  # 两实例共享计数：第 3 次必被拒
    assert not ok and window == "每分钟"
    assert b.check(key)[0] is False


def test_redis_cache_shared_across_instances():
    from src.cache import RedisDraftCache

    a = RedisDraftCache(os.environ["REDIS_URL"])
    b = RedisDraftCache(os.environ["REDIS_URL"])
    assert a.redis_available and b.redis_available
    a.put("退款售后", "集成测试政策问题", "fp-x", "按知识库口径 1-3 个工作日到账")
    assert b.get("退款售后", "集成测试政策问题", "fp-x") == "按知识库口径 1-3 个工作日到账"


def test_cost_events_persist_in_real_postgres():
    """成本事件在真实 PG 下按决策落库并可按档位/阶段聚合。"""
    from src.db import cost_stats, get_cost_events, save_cost_events, save_decision

    did = save_decision(f"{TID}-COST", "退款多久到账", category="退款售后",
                        cost_tier="cheap", cost_tokens=600, cost_cny=0.0018)
    assert did > 0
    n = save_cost_events(did, f"{TID}-COST", "cheap", ["纯政策问答"], [
        {"stage": "draft", "model": "deepseek-chat", "prompt_tokens": 500,
         "completion_tokens": 100, "estimated_cost_cny": 0.0018, "priced": True},
    ])
    assert n == 1
    # 真实 PG 上再落一条 standard 档决策，作为 ROI 的实测基线
    did_std = save_decision(f"{TID}-COST-STD", "退款多久到账", category="退款售后",
                           cost_tier="standard", cost_tokens=1200, cost_cny=0.0036)
    assert save_cost_events(did_std, f"{TID}-COST-STD", "standard", ["风险"], [
        {"stage": "draft", "model": "deepseek-chat", "prompt_tokens": 1000,
         "completion_tokens": 200, "estimated_cost_cny": 0.0036, "priced": True},
    ]) == 1
    ev = get_cost_events(did)
    assert len(ev) == 1 and ev[0]["stage"] == "draft" and ev[0]["prompt_tokens"] == 500
    st = cost_stats(0)
    assert st["total_calls"] >= 2
    assert st["by_tier"]["cheap"]["calls"] >= 1
    assert st["prices"]["deepseek-chat"]["input"] > 0
    from src.cost import roi_report
    roi = roi_report(st)
    assert roi["baseline"]["available"] is True
    # 真实 PG 可能已有其它 standard 档业务决策，按同窗口实测均值自洽校验，
    # 不假设库里只有本用例的 1200 tokens 一条
    std_dec = st["decisions_by_tier"]["standard"]
    base_tok = std_dec["tokens"] / std_dec["n"]
    assert roi["baseline"]["per_decision_tokens"] == base_tok
    cheap = roi["by_tier"]["cheap"]
    assert cheap["n"] >= 1
    assert cheap["saved_tokens"] == round(base_tok * cheap["n"] - cheap["actual_tokens"], 2)
    assert roi["total"]["saved_tokens"] == round(
        sum(v["saved_tokens"] for v in roi["by_tier"].values()), 2)
    expected_rate = (round(roi["total"]["saved_cost_cny"] / roi["total"]["baseline_cost_cny"], 4)
                     if roi["total"]["baseline_cost_cny"] > 0 else None)
    assert roi["total"]["saving_rate"] == expected_rate


def test_compliance_audit_chain_in_real_postgres(monkeypatch):
    """第⑦项：真实 PG 下审计链、PII 脱敏与合规自检关键项。"""
    from src import audit, compliance

    assert audit.record_event(
        "key:op-real", "compliance.integration", target=TID, status=200,
        detail={"phone": "13812345678", "key": "sk-secret-value"},
    ) is True
    chain = audit.verify_chain()
    assert chain["ok"] is True and chain["total"] >= 1
    ev = audit.list_events(limit=5, action="compliance.integration")
    assert ev and ev[0]["actor"] == "key:op-real"
    assert "13812345678" not in ev[0]["detail"], "审计不得落明文 PII"
    assert "sk-secret-value" not in ev[0]["detail"], "审计不得落明文密钥"
    # conftest 为单元隔离关了鉴权；这里补回合规运行配置，验证真实 PG 下完整 9 项
    from src.config import settings
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "api_keys", "integration-key")
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "cors_allow_origins", "http://127.0.0.1:8501")
    chk = compliance.compliance_check()
    by_id = {x["id"]: x for x in chk["items"]}
    assert chk["summary"] == {"passed": 9, "failed": 0, "skipped": 0, "total": 9}
    assert chk["mode"] == "prod" and chk["ok"] is True
    assert by_id["audit_writable"]["ok"] is True
    assert by_id["audit_chain_intact"]["ok"] is True
    assert by_id["prod_backends_real"]["status"] == "pass"
    assert by_id["prod_backends_real"]["ok"] is True


def test_experiment_gray_rollback_in_real_postgres():
    """第⑧项：真实 PG 下稳定分桶、决策归因、护栏自动回滚与审计链完整。"""
    from src import audit, experiment as E
    from src.db import get_conn, save_decision

    name = "ab-integration-prod"
    with get_conn() as conn:
        conn.execute("DELETE FROM experiments WHERE name=?", (name,))
    try:
        E.create_experiment(name, [
            {"name": "control", "weight": 50, "tier_mode": "balanced"},
            {"name": "treatment", "weight": 50, "tier_mode": "aggressive"},
        ], primary_metric="need_human_rate",
            guardrails={"min_samples": 10, "max_need_human_rate": 0.2},
            actor="key:integration")
        E.start_experiment(name, traffic_pct=100, actor="key:integration")
        assert E.active_info()["name"] == name
        a1 = E.assign(TID + "-C1")
        assert a1 and a1["experiment"] == name
        assert E.assign(TID + "-C1")["variant"] == a1["variant"]

        for v, n, handoff in (("control", 5, 0), ("treatment", 5, 5)):
            for i in range(n):
                save_decision(ticket_id=f"{TID}-{v}-{i}", query="退款多久到账",
                              confidence=0.9, need_human=bool(i < handoff),
                              cost_cny=0.001, experiment_name=name, variant=v)
        rep = E.experiment_report(name)
        assert rep["total_samples"] == 10 and rep["sufficient_samples"] is True
        chk = E.guardrail_check(name, auto_rollback=True)
        assert chk["rolled_back"] is True and chk["breaches"]
        assert E.get_experiment(name)["status"] == "rolled_back"
        assert E.assign(TID + "-C1") is None
        assert audit.verify_chain()["ok"] is True
    finally:
        with get_conn() as conn:
            conn.execute("DELETE FROM experiments WHERE name=?", (name,))


def test_prompt_registry_in_real_postgres():
    """第⑨项：真实 PG 下版本登记、激活互斥、变体覆盖与按版本归因。"""
    from src import audit, experiment as E, prompt_registry as P
    from src.db import get_conn, save_decision
    from src.graph import run_ticket

    ver, exp_name = "v-int-9", "ab-prompt-int"
    with get_conn() as conn:
        conn.execute("DELETE FROM prompt_versions WHERE version=?", (ver,))
        conn.execute("DELETE FROM prompt_activation_log WHERE version=?", (ver,))
        conn.execute("DELETE FROM experiments WHERE name=?", (exp_name,))
        conn.execute("DELETE FROM prompt_versions WHERE name='draft' AND status='active'")
    try:
        base = P.get_version("draft", "builtin")
        assert base and len(base["content_sha256"]) == 64
        marker = "REAL-PG-PROMPT-V9"
        row = P.create_version("draft", ver, base["content"] + f"\n【版本标识】{marker}",
                               "真实 PG 集成验证", actor="key:integration")
        assert row["status"] == "draft"
        P.activate("draft", ver, actor="key:integration")
        assert P.active_versions()["draft"]["version"] == ver
        assert P.resolve("draft")["source"] == "active"
        assert marker in P.resolve("draft")["content"]
        assert P.resolve_all(ver)["resolved"]["draft"]["source"] == "experiment_variant"

        out = run_ticket(TID + "-PROMPT-1", "退货政策是什么")
        assert out.prompt_version == f"draft:{ver}"
        assert P.version_report()["total_samples"] >= 1
        assert P.activation_history("draft")

        # 回滚按激活日志回溯，不依赖可覆盖的时间戳
        P.rollback_active("draft", actor="key:integration")
        assert P.active_versions().get("draft", {}).get("version") != ver
        assert audit.verify_chain()["ok"] is True

        # 第⑧项实验变体的 prompt_version 联动（PG 分流结果跨实例一致）
        E.create_experiment(exp_name, [
            {"name": "control", "weight": 50, "prompt_version": ""},
            {"name": "treatment", "weight": 50, "prompt_version": ver},
        ], actor="key:integration")
        E.start_experiment(exp_name, traffic_pct=100, actor="key:integration")
        seen = set()
        for i in range(16):
            seen.add((E.assign(f"{TID}-PV-{i}") or {}).get("variant"))
        assert {"control", "treatment"} <= seen
        tagged = E.assign(f"{TID}-PV-0")
        assert tagged["prompt_version"] in ("", ver)
        assert P.resolve_all(tagged["prompt_version"])["prompt_version"] in (
            "builtin", f"draft:{ver}")
        E.rollback_experiment(exp_name, "集成结束", actor="key:integration")
    finally:
        with get_conn() as conn:
            conn.execute("UPDATE prompt_versions SET status='archived'"
                         " WHERE name='draft' AND status='active'")
            conn.execute("DELETE FROM prompt_versions WHERE version=?", (ver,))
            conn.execute("DELETE FROM prompt_activation_log WHERE version=?", (ver,))
            conn.execute("DELETE FROM experiments WHERE name=?", (exp_name,))


@pytest.mark.integration
def test_monitoring_metrics_in_real_postgres():
    """第⑩项：真实 PG 下 /metrics 格式、规则指标完整性与合规/审计 gauge 一致。"""
    from pathlib import Path
    import re
    import yaml
    from src import metrics, audit, compliance

    root = Path(__file__).resolve().parents[2]
    text = metrics.render()
    helps = {ln.split()[2] for ln in text.splitlines() if ln.startswith("# HELP ")}
    types = {ln.split()[2] for ln in text.splitlines() if ln.startswith("# TYPE ")}
    assert helps == types and len(helps) >= 20
    for line in text.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        assert re.match(r"^[a-zA-Z_:][a-zA-Z0-9_:]*(\{.*\})?\s+[-+0-9.eE]+$", line), line

    alerts = yaml.safe_load((root / "deploy/prometheus/alerts.yml").read_text(encoding="utf-8"))
    for rule in (r for g in alerts["groups"] for r in g["rules"]):
        refs = set(re.findall(r"\btickemate_[a-z0-9_]+\b", rule["expr"]))
        assert refs <= helps, f"{rule['alert']}: {refs - helps}"

    chk = compliance.compliance_check()
    chain = audit.verify_chain()
    snap = metrics.snapshot()
    assert snap["tickemate_compliance_check_failed"] == chk["summary"]["failed"]
    assert snap["tickemate_audit_chain_broken"] == (
        len(chain.get("tampered", [])) + len(chain.get("chain_breaks", [])))
