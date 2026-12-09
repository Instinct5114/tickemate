"""结果缓存测试：命中条件、失效条件、以及"什么时候绝对不能缓存"。

缓存最危险的不是不命中，而是**在错误场景命中**（带订单状态的问题被缓存后
答案永远停在旧状态）。所以这里重点测边界，不只是测能命中。
"""
import time
from unittest.mock import MagicMock, patch

import pytest

from src.cache import DraftCache, DRAFT_CACHE
from src.nodes import _cacheable, draft_node

BASE = {
    "ticket_id": "T-C1",
    "raw_text": "退款多久到账",
    "category": "退款售后",
    "assigned_expert": "refund",
    "kb_hits": [{"text": "退款1-3个工作日到账", "source": "退款.md#到账", "score": 0.8}],
    "order_info": None,
    "tool_results": [],
    "missing_info": [],
    "trace": [],
}


@pytest.fixture(autouse=True)
def _clean_cache():
    DRAFT_CACHE.clear()
    yield
    DRAFT_CACHE.clear()


# ------------------------------------------------------------------ 基础命中

def test_normalized_exact_hit():
    """标点/空格不同但语义相同，应当命中同一份缓存。"""
    c = DraftCache()
    c.put("退款售后", "退款多久到账", "fp", "1-3 个工作日到账")
    assert c.get("退款售后", "退款 多久到账？", "fp") == "1-3 个工作日到账"
    assert c.stats()["hits"] == 1


def test_near_duplicate_hit():
    """措辞略有差异（字 bigram 相似度≥0.92）也算重复问题。"""
    c = DraftCache()
    c.put("退款售后", "退款多久能到账", "fp", "1-3 个工作日")
    assert c.get("退款售后", "退款多久才能到账", "fp") == "1-3 个工作日"


def test_cross_category_never_hits():
    """跨类别绝不互相命中——同一个问法在不同部门答案完全不同。"""
    c = DraftCache()
    c.put("退款售后", "多久能到账", "fp", "退款1-3工作日")
    assert c.get("物流异常", "多久能到账", "fp") is None


def test_fingerprint_change_invalidates():
    """知识库版本变了，旧缓存必须失效，不能继续发过期政策。"""
    c = DraftCache()
    c.put("退款售后", "退款多久到账", "kb-v1", "1-3 个工作日")
    assert c.get("退款售后", "退款多久到账", "kb-v2") is None


def test_ttl_expired():
    c = DraftCache(ttl=0)
    c.put("退款售后", "退款多久到账", "fp", "1-3 个工作日")
    time.sleep(0.01)
    assert c.get("退款售后", "退款多久到账", "fp") is None


def test_lru_eviction():
    c = DraftCache(maxsize=2)
    c.put("退款售后", "问题一", "fp", "答案一")
    c.put("退款售后", "问题二", "fp", "答案二")
    c.put("退款售后", "问题三", "fp", "答案三")
    assert c.stats()["size"] == 2
    assert c.get("退款售后", "问题一", "fp") is None, "最久未用应被淘汰"


# ------------------------------------------------------------------ 绝对不能缓存的场景

def test_cacheable_false_when_order_context_present():
    """有订单信息时不缓存：订单状态会变，缓存会答错。"""
    assert _cacheable(BASE) is True
    assert _cacheable(dict(BASE, order_info={"status": "运输中"})) is False
    assert _cacheable(dict(BASE, tool_results=[{"tool": "get_order_status"}])) is False


def test_cacheable_false_on_review_rewrite():
    """打回重写时不读缓存，否则永远改不出合格稿（原地打转）。"""
    assert _cacheable(dict(BASE, review_round=1)) is False


# ------------------------------------------------------------------ 与节点集成

def test_draft_node_hits_cache_and_skips_llm_call():
    """第二次问同样的问题，不应该再调一次模型。"""
    calls = {"n": 0}

    def fake_invoke(*a, **k):
        calls["n"] += 1
        return MagicMock(content="退款原路退回，1-3 个工作日到账。")

    with patch("src.nodes.settings.use_llm", True), patch("src.nodes.get_llm") as mock_llm:
        mock_llm.return_value.invoke.side_effect = fake_invoke
        first = draft_node(dict(BASE, ticket_id="T-C2"))
        second = draft_node(dict(BASE, ticket_id="T-C3"))

    assert calls["n"] == 1, "第二次应命中缓存，不再调用模型"
    assert first["draft_reply"] == second["draft_reply"]
    assert any("命中缓存" in t for t in second["trace"])


def test_draft_node_does_not_cache_order_specific_answer():
    """带订单的答案不进缓存：同一问题换个订单状态必须是新答案。"""
    calls = {"n": 0}

    def fake_invoke(*a, **k):
        calls["n"] += 1
        return MagicMock(content="您的包裹在运输中。")

    state = dict(BASE, order_info={"status": "运输中", "order_id": "A1002"})
    with patch("src.nodes.settings.use_llm", True), patch("src.nodes.get_llm") as mock_llm:
        mock_llm.return_value.invoke.side_effect = fake_invoke
        draft_node(dict(state))
        draft_node(dict(state))

    assert calls["n"] == 2, "带上下文不应命中缓存"
