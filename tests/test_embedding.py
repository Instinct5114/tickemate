"""embedding 与混合检索测试。

不依赖真实 API key：所有网络调用都被替换掉。
重点不是"能跑通"，而是锁住几条**错了会静默出错**的行为：
分片边界、响应乱序、缓存指纹、以及 auto 后端的决策逻辑。
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from src import rag
from src.config import settings
from src.embedding import (EmbeddingError, OpenAICompatEmbedder, cache_path,
                           load_vectors, save_vectors)


# ------------------------------------------------------------------ 工具

def _fake_response(vectors: list[list[float]], shuffle: bool = False):
    """构造一个 OpenAI 兼容格式的假响应。"""
    data = [{"index": i, "embedding": v, "object": "embedding"}
            for i, v in enumerate(vectors)]
    if shuffle:
        # 真实服务端不保证按序返回，必须靠 index 字段重排
        data = list(reversed(data))
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"data": data, "model": "text-embedding-v4"}
    return resp


def _vec(seed: int, dim: int = 8) -> list[float]:
    rng = np.random.default_rng(seed)
    return rng.normal(size=dim).tolist()


# ------------------------------------------------------------------ embedder

def test_embed_splits_into_batches_of_ten():
    """DashScope 单次最多 10 条输入，23 条必须拆成 3 次请求。

    这是硬约束：超了直接 400，而且报错信息不会告诉你"是批量太大"。
    """
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        n = len(json["input"])
        calls.append(n)
        return _fake_response([_vec(i) for i in range(n)])

    with patch("requests.post", side_effect=fake_post):
        emb = OpenAICompatEmbedder(api_key="sk-test")
        out = emb.embed([f"文本{i}" for i in range(23)])

    assert len(out) == 23
    assert calls == [10, 10, 3], f"分片应为 10/10/3，实际 {calls}"


def test_embed_reorders_by_index():
    """服务端乱序返回时，必须按 index 还原顺序。

    不还原的后果很隐蔽：向量和文本错位，检索结果看起来"有点相关"
    但总是不对，而且不会报错。
    """
    vecs = [[float(i)] * 4 for i in range(3)]

    with patch("requests.post", return_value=_fake_response(vecs, shuffle=True)):
        emb = OpenAICompatEmbedder(api_key="sk-test")
        out = emb.embed(["a", "b", "c"])

    assert [v[0] for v in out] == [0.0, 1.0, 2.0]


def test_embed_raises_on_http_error():
    """非 200 必须抛 EmbeddingError，不能返回空列表蒙混过关。"""
    resp = MagicMock()
    resp.status_code = 401
    resp.text = '{"error":"invalid api key"}'

    with patch("requests.post", return_value=resp):
        emb = OpenAICompatEmbedder(api_key="sk-test")
        with pytest.raises(EmbeddingError) as ei:
            emb.embed(["x"])
    assert "401" in str(ei.value)


def test_embed_requires_key():
    with pytest.raises(EmbeddingError, match="EMBEDDING_API_KEY"):
        OpenAICompatEmbedder(api_key="")


def test_embed_truncates_overlong_text():
    """单行最长 8192 token，超长要截断而不是让上游 400。"""
    seen = []

    def fake_post(url, headers=None, json=None, timeout=None):
        seen.append(len(json["input"][0]))
        return _fake_response([_vec(0)])

    with patch("requests.post", side_effect=fake_post):
        OpenAICompatEmbedder(api_key="sk-test").embed(["标" * 10000])
    assert seen[0] <= 6000


# ------------------------------------------------------------------ 向量缓存

def test_vector_cache_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "chroma_dir", str(tmp_path))
    vecs = [_vec(0), _vec(1)]
    path = save_vectors("fp123", ["a.md#t1", "a.md#t2"], vecs,
                        {"model": "m", "dim": 8})
    assert path.endswith(".npz")

    loaded = load_vectors("fp123")
    assert loaded is not None
    got, sources, meta = loaded
    assert sources == ["a.md#t1", "a.md#t2"]
    assert meta["dim"] == 8
    assert np.allclose(got, np.asarray(vecs, dtype="float32"))


def test_vector_cache_missing_returns_none(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "chroma_dir", str(tmp_path))
    assert load_vectors("not-exist") is None


# ------------------------------------------------------------------ auto 决策

def test_auto_without_key_falls_back_to_keyword(monkeypatch):
    monkeypatch.setattr(settings, "embedding_backend", "auto")
    monkeypatch.setattr(settings, "embedding_api_key", "")
    assert rag._resolve_backend() == "keyword"


def test_auto_with_key_uses_hybrid(monkeypatch):
    monkeypatch.setattr(settings, "embedding_backend", "auto")
    monkeypatch.setattr(settings, "embedding_api_key", "sk-test")
    assert rag._resolve_backend() == "hybrid"


def test_explicit_backend_is_respected(monkeypatch):
    monkeypatch.setattr(settings, "embedding_backend", "qwen")
    monkeypatch.setattr(settings, "embedding_api_key", "")
    assert rag._resolve_backend() == "qwen", "显式指定不该被 auto 逻辑改写"


# ------------------------------------------------------------------ 混合检索

def test_hybrid_fuses_both_sources():
    """向量独有和关键词独有的片段都要能进结果，这才叫融合。

    只保留一路的交集，就退化成"更严格的单路检索"了。
    """
    chunks = [
        {"text": "退款将在 1-3 个工作日原路退回，具体以银行处理为准。", "source": "退款.md#到账"},
        {"text": "快递停滞超过 48 小时需联系网点核实，可发起丢件理赔。", "source": "物流.md#停滞"},
        {"text": "账号密码连续输错 5 次会锁定 30 分钟。", "source": "账号.md#锁定"},
    ]

    class FakeVector:
        def search(self, q, k):
            from src.schema import KbHit
            # 只有第一条（模拟"语义相近但字面无重合"）
            return [KbHit(text=chunks[0]["text"], source=chunks[0]["source"], score=0.81)]

    kw = rag.KeywordIndex(chunks)
    hy = rag.HybridIndex(chunks, FakeVector(), kw)
    hits = hy.search("快递停滞赔付", top_k=3)

    sources = [h.source for h in hits]
    assert "物流.md#停滞" in sources, "关键词路命中应保留"
    assert "退款.md#到账" in sources, "向量路命中应保留"


def test_hybrid_survives_vector_failure():
    """向量检索抛异常时，混合检索必须还能用关键词给结果。

    这里模拟的是真实场景：embedding API 欠费/超时。
    """
    chunks = [{"text": "退款将在 1-3 个工作日原路退回。", "source": "退款.md#到账"}]

    class BrokenVector:
        def search(self, q, k):
            raise EmbeddingError("上游 429")

    hy = rag.HybridIndex(chunks, BrokenVector(), rag.KeywordIndex(chunks))
    hits = hy.search("退款多久到账", top_k=2)
    assert hits, "向量挂了仍应返回关键词结果"
    assert hits[0].source.startswith("退款")


def test_vector_search_normalizes_and_orders():
    """向量检索按余弦相似度降序，且过滤掉低分块。"""
    chunks = [
        {"text": "高度相关片段", "source": "a.md#1"},
        {"text": "中度相关片段", "source": "a.md#2"},
        {"text": "完全无关片段", "source": "a.md#3"},
    ]
    query = np.array([1.0, 0.0, 0.0], dtype="float32")

    class StubEmbedder:
        model = "stub"
        def fingerprint(self):
            return "stubfp"
        def embed(self, texts):
            return [
                [1.0, 0.0, 0.0],      # 相似度 1.0
                [0.6, 0.8, 0.0],      # 相似度 0.6
                [0.0, 1.0, 0.0],      # 相似度 0.0 → 应被 MIN_SCORE 过滤
            ]
        def embed_one(self, text):
            return query.tolist()

    with patch.object(rag.VectorIndex, "build", lambda self, force=False: {"cached": False}):
        vi = rag.VectorIndex(chunks, StubEmbedder())
        vi.vectors = rag._normalize_rows(StubEmbedder().embed(None))
        hits = vi.search("任意", top_k=3)

    assert [h.source for h in hits] == ["a.md#1", "a.md#2"]
    assert hits[0].score > hits[1].score


def test_zero_vector_does_not_produce_nan():
    """零向量不能除零。否则相似度变 nan，排序结果随机。"""
    m = rag._normalize_rows([[0.0, 0.0], [3.0, 4.0]])
    assert not np.isnan(m).any()
    assert np.allclose(m[1], [0.6, 0.8])


# ------------------------------------------------------------------ 检索分层

def test_supplementary_hits_never_outrank_primary(monkeypatch):
    """专家主题词命中的条款，不能压过客户原话命中的条款。

    真实踩过的坑：客户说"快递卡住了"，专家主题词"包裹破损赔付"把破损条款
    顶到第一位（0.6 分），而原话真正命中的"快递停滞超过48小时"是 0.5 分。
    草稿于是张口就讲破损——答非所问，且不会报错，只能靠读输出发现。
    所以补充路径只补空位，不与原话命中竞争排序。
    """
    from src import rag as rag_mod

    primary_chunk = {"text": "包裹在同一转运中心停留超过 48 小时视为停滞。",
                     "source": "物流异常处理.md#快递停滞超过 48 小时"}
    supp_chunk = {"text": "外包装或商品破损的，先请客户提供照片。",
                  "source": "物流异常处理.md#包裹破损赔付"}

    def fake_search(query, top_k=None):
        from src.schema import KbHit
        if "快递卡住" in query:          # 原话路径：命中停滞条款，分数较低
            return [KbHit(text=primary_chunk["text"],
                          source=primary_chunk["source"], score=0.50)]
        # 补充路径（类别名/主题词）：命中破损条款，分数更高
        return [KbHit(text=supp_chunk["text"], source=supp_chunk["source"], score=0.60)]

    monkeypatch.setattr("src.nodes.search_kb", fake_search)

    from src.nodes import retrieve_node
    out = retrieve_node({
        "ticket_id": "T-LAYER", "raw_text": "我的快递卡住了",
        "category": "物流异常", "assigned_expert": "logistics", "trace": [],
    })

    top = out["kb_hits"][0]
    assert top["source"] == primary_chunk["source"], (
        f"原话命中必须排第一，实际是 {top['source']}"
    )


def test_history_queries_are_searched_separately_not_concatenated(monkeypatch):
    """历史查询词必须逐条单独检索，不能拼成一条。

    拼接会稀释 bigram 分母：实测"我的快递卡住了"能命中（0.5），
    拼上"单号是A1002，你直接帮我查"之后直接变成 0 命中。
    """
    seen_queries = []

    def fake_search(query, top_k=None):
        seen_queries.append(query)
        return []

    monkeypatch.setattr("src.nodes.search_kb", fake_search)

    from src.nodes import retrieve_node
    retrieve_node({
        "ticket_id": "T-HQ", "raw_text": "单号是 A1002",
        "history_query": ["我的快递卡住了", "已经三天了"],
        "category": "", "assigned_expert": "logistics", "trace": [],
    })

    assert "我的快递卡住了" in seen_queries
    assert "已经三天了" in seen_queries
    assert all("单号是 A1002 我的快递卡住了" != q for q in seen_queries), \
        "不应出现拼接后的复合查询"
