"""知识库工程化测试（第②项）。

锁住几条"错了会静默出错"的行为：
- 未登记条目必须默认放行（否则现有 5 个 md 和评测全挂）；
- 草稿/归档/过期/未生效的条款不能进检索；
- 同 topic 多条 published 时 priority 高者胜，其余被压制；
- 审核流水可追溯；
- 增量索引只重算 content_hash 变化的条目。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src import kb_registry as kr
from src.incremental_index import plan_reindex


# ------------------------------------------------------------------ 默认放行（兼容）

def test_unregistered_chunks_pass_through():
    """没有任何登记时，所有 chunks 原样通过——这是兼容底线。"""
    chunks = [
        {"text": "退款 1-3 个工作日到账", "source": "退款.md#到账"},
        {"text": "快递停滞 48 小时", "source": "物流.md#停滞"},
    ]
    # 用 topic 隔离，避免测试库里其它登记干扰
    kept, report = kr.apply_policy(chunks)
    sources = {c["source"] for c in kept}
    assert "退款.md#到账" in sources
    assert "物流.md#停滞" in sources


# ------------------------------------------------------------------ 状态过滤

def test_draft_is_filtered_out():
    src = "测试.md#草稿条款"
    kr.upsert_entry(src, topic="t_draft", status="draft", actor="tester")
    try:
        chunks = [{"text": "草稿内容", "source": src}]
        kept, report = kr.apply_policy(chunks)
        assert kept == [], "草稿不能进检索"
        assert any(d["source"] == src for d in report["dropped"])
    finally:
        kr.delete_entry(src)


def test_published_entry_passes():
    src = "测试.md#已发布条款"
    kr.upsert_entry(src, topic="t_pub", status="published", actor="tester")
    try:
        chunks = [{"text": "发布内容", "source": src}]
        kept, _ = kr.apply_policy(chunks)
        assert len(kept) == 1
    finally:
        kr.delete_entry(src)


def test_archived_is_filtered_out():
    src = "测试.md#归档条款"
    kr.upsert_entry(src, topic="t_arch", status="published")
    kr.archive(src, actor="tester")
    try:
        chunks = [{"text": "归档内容", "source": src}]
        kept, _ = kr.apply_policy(chunks)
        assert kept == []
    finally:
        kr.delete_entry(src)


# ------------------------------------------------------------------ 生效窗口

def test_not_yet_effective_is_filtered():
    src = "测试.md#未来条款"
    future = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
    kr.upsert_entry(src, topic="t_future", status="published", effective_from=future)
    try:
        kept, report = kr.apply_policy([{"text": "未来内容", "source": src}])
        assert kept == []
        assert any(d.get("reason") == "out_of_effective_window" for d in report["dropped"])
    finally:
        kr.delete_entry(src)


def test_expired_is_filtered():
    src = "测试.md#过期条款"
    past = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
    kr.upsert_entry(src, topic="t_exp", status="published", effective_to=past)
    try:
        kept, _ = kr.apply_policy([{"text": "过期内容", "source": src}])
        assert kept == []
    finally:
        kr.delete_entry(src)


def test_currently_effective_passes():
    src = "测试.md#生效中条款"
    past = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
    future = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
    kr.upsert_entry(src, topic="t_now", status="published",
                    effective_from=past, effective_to=future)
    try:
        kept, _ = kr.apply_policy([{"text": "生效中内容", "source": src}])
        assert len(kept) == 1
    finally:
        kr.delete_entry(src)


# ------------------------------------------------------------------ 版本与审核

def test_bump_version_increments():
    src = "测试.md#版本条款"
    kr.upsert_entry(src, topic="t_ver", status="draft")
    try:
        e2 = kr.upsert_entry(src, topic="t_ver", status="draft",
                             change_note="改了措辞", bump_version=True)
        assert e2["version"] == 2
    finally:
        kr.delete_entry(src)


def test_publish_and_audit_trail():
    src = "测试.md#审核条款"
    kr.upsert_entry(src, topic="t_audit", status="draft", actor="author")
    try:
        assert kr.publish(src, actor="reviewer", priority=5)
        e = kr.get_entry(src)
        assert e["status"] == "published"
        assert e["priority"] == 5
        assert e["reviewed_by"] == "reviewer"
        events = kr.audit_log(src)
        actions = {ev["action"] for ev in events}
        assert "register" in actions and "publish" in actions
    finally:
        kr.delete_entry(src)


def test_delete_entry_restores_default_pass():
    """删除登记后回到"未登记=默认放行"，且审计流水留痕。"""
    src = "测试.md#可删除条款"
    kr.upsert_entry(src, topic="t_del", status="draft", actor="tester")
    assert kr.apply_policy([{"text": "内容", "source": src}])[0] == []
    assert kr.delete_entry(src, actor="tester")
    assert kr.get_entry(src) is None
    assert len(kr.apply_policy([{"text": "内容", "source": src}])[0]) == 1
    assert any(e["action"] == "delete" for e in kr.audit_log(src))


def test_invalid_effective_window_rejected():
    with pytest.raises(ValueError, match="effective_from"):
        kr.upsert_entry("测试.md#非法", topic="t_bad", status="draft",
                        effective_from="2026-12-31", effective_to="2026-01-01")


# ------------------------------------------------------------------ 冲突消解

def test_conflict_priority_higher_wins():
    topic = "t_conflict_priority"
    low, high = "测试.md#低优先级", "测试.md#高优先级"
    kr.upsert_entry(low, topic=topic, status="published", priority=1)
    kr.upsert_entry(high, topic=topic, status="published", priority=9)
    try:
        chunks = [
            {"text": "低优先内容", "source": low},
            {"text": "高优先内容", "source": high},
        ]
        kept, report = kr.apply_policy(chunks)
        assert len(kept) == 1
        assert kept[0]["source"] == high
        assert any(s["winner"] == high for s in report["suppressed_conflicts"])
        # 主动检测也要能看到冲突
        conflicts = kr.detect_conflicts()
        assert any(c["topic"] == topic for c in conflicts)
    finally:
        kr.delete_entry(low)
        kr.delete_entry(high)


def test_same_source_not_conflict_with_itself():
    """未登记条目各自独立 topic，不该互相压制。"""
    chunks = [
        {"text": "内容A", "source": "甲.md#x"},
        {"text": "内容B", "source": "乙.md#x"},
    ]
    kept, report = kr.apply_policy(chunks)
    assert len(kept) == 2
    assert report["suppressed_conflicts"] == []


# ------------------------------------------------------------------ 增量索引

def test_incremental_reindex_only_recomputes_changed():
    """改一条只重算一条，其余复用——这是"改一条不用全量重建"的核心。"""
    chunks = [
        {"text": "退款 1-3 天", "source": "退款.md#到账"},
        {"text": "快递停滞 48 小时", "source": "物流.md#停滞"},
        {"text": "密码错误锁定 30 分钟", "source": "账号.md#锁定"},
    ]
    h0 = kr.content_hash(chunks[0]["text"])
    h1 = kr.content_hash(chunks[1]["text"])
    h2 = kr.content_hash(chunks[2]["text"])
    cache = {
        "退款.md#到账": (h0, [0.1] * 8),
        "物流.md#停滞": (h_old := "OLDHASH", [0.2] * 8),  # 内容变了
        "账号.md#锁定": (h2, [0.3] * 8),
    }
    plan = plan_reindex(chunks, cache)
    assert [c["source"] for c in plan["to_embed"]] == ["物流.md#停滞"]
    assert set(plan["reused"]) == {"退款.md#到账", "账号.md#锁定"}
    assert plan["removed"] == []


def test_incremental_plan_detects_added_and_removed():
    chunks = [{"text": "新条款", "source": "新.md#x"}]
    cache = {"废弃.md#y": ("h", [0.0] * 8)}
    plan = plan_reindex(chunks, cache)
    assert [c["source"] for c in plan["to_embed"]] == ["新.md#x"]
    assert plan["removed"] == ["废弃.md#y"]


def test_content_hash_changes_with_text():
    assert kr.content_hash("旧文本") != kr.content_hash("新文本")
    assert kr.content_hash("相同") == kr.content_hash("相同")
