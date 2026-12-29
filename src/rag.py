"""检索层：知识库切分 → 向量化 → 检索。

后端可切换，由 EMBEDDING_BACKEND 决定：
- auto    ：配了 EMBEDDING_API_KEY 就走 hybrid，否则 keyword
- hybrid  ：向量检索 + 关键词检索，RRF 融合（推荐，语义与精确词各管一段）
- qwen    ：纯向量检索（千问 text-embedding-v4）
- keyword ：纯本地字符重合打分，零依赖，永远可用
- minilm  ：Chroma 默认本地 ONNX 模型（英文模型，中文效果弱，需装 chromadb）

降级方向永远是"往更能跑通的一侧退"，绝不因为检索不可用而让整单失败。
"""
from __future__ import annotations

import os
import re
from typing import Optional

from .config import settings
from .logging_conf import log
from .schema import KbHit
from .synonyms import expand_query

# ------------------------------------------------------------------ 切分

def split_markdown(text: str, source: str, chunk_size: int = 500,
                   overlap: int = 60) -> list[dict]:
    """先按二级标题切成语义块，过长的块再按固定长度滑窗切。

    为什么不直接按固定长度切：markdown 的二级标题本身就是人工划好的
    语义边界，顺着它切，检索到的片段才是完整的一条规范。
    """
    blocks = re.split(r"\n(?=## )", text)
    out: list[dict] = []
    for b in blocks:
        b = b.strip()
        if len(b) < 20:
            continue
        title = b.split("\n", 1)[0].lstrip("# ").strip()
        sid = f"{source}#{title}"
        if len(b) <= chunk_size:
            out.append({"text": b, "source": sid})
            continue
        step = max(chunk_size - overlap, 1)
        for i in range(0, len(b), step):
            piece = b[i : i + chunk_size]
            if len(piece) < 60:
                continue
            out.append({"text": piece, "source": sid})
    return out


def load_kb_chunks(kb_dir: str | None = None) -> list[dict]:
    """读取 data/kb 下所有 md/txt 并切块（纯文件视角，不应用注册表策略）。

    保留这个"原始"函数供评测脚本和 build_kb 使用，避免改评测基线。
    线上检索走 load_kb_chunks_managed()，它会叠加注册表的生效/审核策略。
    """
    kb_dir = kb_dir or settings.kb_dir
    chunks: list[dict] = []
    if not os.path.isdir(kb_dir):
        return chunks
    for name in sorted(os.listdir(kb_dir)):
        if not name.endswith((".md", ".txt")):
            continue
        with open(os.path.join(kb_dir, name), encoding="utf-8") as f:
            chunks.extend(split_markdown(f.read(), name))
    return chunks


def load_kb_chunks_managed(kb_dir: str | None = None) -> list[dict]:
    """线上检索用的加载入口：切块后叠加注册表策略（草稿/过期/冲突消解）。

    未登记任何条目时，apply_policy 原样放行所有 chunks —— 行为与改造前
    完全一致，这是"注册表按需启用"的兼容保证。策略报告存到 kb_registry，
    供 /health 回答"为什么这条条款没被检索到"。
    """
    from .kb_registry import apply_policy, set_last_report

    chunks = load_kb_chunks(kb_dir)
    kept, report = apply_policy(chunks)
    set_last_report(report)
    return kept


# ------------------------------------------------------------------ 关键词兜底

def _keyword_score(query: str, text: str, title: str = "") -> float:
    """中文没有空格分词，用二元组（bigram）重合度近似语义相关度。

    标题（来源锚点，如"退款与售后.md#退款到账时间"）单独加权：
    标题命中的查询词往往正是这条片段的主题，比散落在长正文里的
    偶然重合更能说明相关性。
    """
    q = {query[i : i + 2] for i in range(len(query) - 1)} or set(query)
    if not q:
        return 0.0
    t = {text[i : i + 2] for i in range(len(text) - 1)}
    body = len(q & t) / len(q)
    if not title:
        return body
    h = {title[i : i + 2] for i in range(len(title) - 1)}
    title_score = len(q & h) / len(q)
    return 0.7 * body + 0.3 * title_score


# 长句稀释的补丁参数（实测出来的，不是拍脑袋）：
#
#   查询"我的快递三天没动了，单号 A1002，到底什么时候能到"共 25 字，
#   与"快递停滞超过 48 小时"只有 2 个 bigram 重合 → 2/25 = 0.08，低于阈值，
#   真条款直接漏召回（连带 3 条补充路径的无关片段进了 top-3）。
#   断言"The quick brown fox"越长越难命中同一个道理：分母是查询总长。
#
# 做法：长查询再按 12 字窗口滑一遍取最高分，等价于"查询里只要有一处
# 说到了条款，就算命中"。窗口门槛单独设 0.15（而不是 0.12）：
# 窗口变短后偶然重合天然变多，不另设门槛会放进"批量导入失败"这类噪音。
_WIN_WINDOW = 12
_WIN_QUERY_MIN = 16
_WIN_MIN_SCORE = 0.15


def _score_with_window(query: str, text: str, title: str = "") -> float:
    """整句分 + 长句滑窗分取最大。短句不受影响（评测集分数不变）。"""
    best = _keyword_score(query, text, title)
    if len(query) <= _WIN_QUERY_MIN:
        return best
    step = 3
    for i in range(0, len(query) - _WIN_WINDOW + 1, step):
        sub = query[i : i + _WIN_WINDOW]
        s = _keyword_score(sub, text, title)
        if s > max(best, _WIN_MIN_SCORE):
            best = s
    return best


class KeywordIndex:
    """零依赖检索：内存里存块，查询时算 bigram 重合度。"""

    def __init__(self, chunks: list[dict]):
        self.chunks = chunks

    def search(self, query: str, top_k: int = 3) -> list[KbHit]:
        # 多路检索：原 query + 同义词扩展 query，取每块的最高分。
        # 书面语走原路（分数不变，评测集稳定）；口语走扩展路拉高召回。
        queries = expand_query(query)
        scored: list[KbHit] = []
        for c in self.chunks:
            best = max(
                _score_with_window(q, c["text"], c.get("source", "")) for q in queries
            )
            if best > 0.12:
                scored.append(
                    KbHit(text=c["text"], source=c["source"], score=round(best, 3))
                )
        scored.sort(key=lambda x: x.score, reverse=True)
        return scored[:top_k]


# ------------------------------------------------------------------ 向量检索

def _chunks_digest(chunks: list[dict]) -> str:
    """知识库内容的指纹。片段变了就必须重算向量，不能复用旧缓存。"""
    import hashlib

    raw = "".join(c["text"] + c["source"] for c in chunks)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


class VectorIndex:
    """向量检索：numpy 余弦相似度 + 本地向量缓存。

    为什么不用向量数据库：知识库只有几十个片段，暴力算一遍矩阵乘法是
    微秒级，HNSW 索引的收益为零；而 chromadb 起步带来一个重依赖，
    还附带"首次使用下载 90MB ONNX 模型"的风险。规模上到十万级再换
    FAISS / pgvector，这一层的对外接口不用变。
    """

    # 余弦相似度阈值。中文 embedding 的相关片段通常落在 0.4~0.8，
    # 0.2 只用来挡掉明显无关的块，不做精细排序（排序靠相对次序）。
    MIN_SCORE = 0.2

    def __init__(self, chunks: list[dict], embedder=None):
        self.chunks = chunks
        self.embedder = embedder
        self.vectors = None
        self._dim = None

    # -------------------------------------------------------------- 建索引
    def build(self, force: bool = False) -> dict:
        from .embedding import get_embedder, load_vectors, save_vectors

        self.embedder = self.embedder or get_embedder()
        fp = f"{self.embedder.fingerprint()}_{_chunks_digest(self.chunks)}"

        if not force:
            cached = load_vectors(fp)
            if cached is not None:
                self.vectors, self._dim = cached[0], cached[2].get("dim")
                log("info", "向量缓存命中", chunks=len(self.chunks), dim=self._dim)
                return {"backend": "vector", "chunks": len(self.chunks),
                        "cached": True, "dim": self._dim,
                        "model": self.embedder.model}

        vectors = self.embedder.embed([c["text"] for c in self.chunks])
        self.vectors = _normalize_rows(vectors)
        self._dim = len(vectors[0]) if vectors else 0
        path = save_vectors(
            fp,
            [c["source"] for c in self.chunks],
            vectors,
            {"model": self.embedder.model, "dim": self._dim},
        )
        log("info", "向量库已重建", chunks=len(self.chunks),
            dim=self._dim, path=path)
        return {"backend": "vector", "chunks": len(self.chunks),
                "cached": False, "dim": self._dim, "model": self.embedder.model}

    def _ensure_ready(self) -> None:
        if self.vectors is None:
            self.build()

    # -------------------------------------------------------------- 检索
    def search(self, query: str, top_k: int = 3) -> list[KbHit]:
        self._ensure_ready()
        if self.vectors is None or len(self.vectors) == 0:
            return []
        qv = _normalize_rows([self.embedder.embed_one(query)])[0]
        scores = self.vectors @ qv          # 向量已归一化 → 点积即余弦
        order = scores.argsort()[::-1][:top_k]
        hits: list[KbHit] = []
        for i in order:
            s = float(scores[i])
            if s < self.MIN_SCORE:
                continue
            hits.append(KbHit(text=self.chunks[i]["text"],
                              source=self.chunks[i]["source"],
                              score=round(s, 3)))
        return hits


def _normalize_rows(vectors) -> "object":
    """按行做 L2 归一化。归一化后点积 == 余弦相似度，省一次除法。"""
    import numpy as np

    m = np.asarray(vectors, dtype="float32")
    if m.ndim == 1:
        m = m.reshape(1, -1)
    norms = np.linalg.norm(m, axis=1, keepdims=True)
    norms[norms == 0] = 1.0     # 零向量不能除，否则出 nan
    return m / norms


# ------------------------------------------------------------------ 混合检索

class HybridIndex:
    """向量 + 关键词，倒数排名融合（RRF）。

    为什么不是简单加权求和：两个后端的分数尺度完全不同 —— 余弦相似度
    在 0.4~0.9 之间，关键词重合度在 0~1 之间且分布极不均匀。直接加权
    等于让关键词那一路单方面决定排序。RRF 只看**名次**不看分数，
    天然免疫尺度问题，是工业界混合检索的默认做法。

    两路各管一段：
    - 向量：同义改写、口语表达（"件儿卡半道了" → 物流停滞）
    - 关键词：精确 token（订单号 A1002、"7 天无理由"）
    """

    RRF_K = 60      # RRF 平滑常数，沿用原论文取值

    def __init__(self, chunks: list[dict], vector: VectorIndex | None,
                 keyword: KeywordIndex):
        self.chunks = chunks
        self.vector = vector
        self.keyword = keyword

    def search(self, query: str, top_k: int = 3) -> list[KbHit]:
        vh: list[KbHit] = []
        if self.vector is not None:
            try:
                # 多取一些候选：融合后要靠前 top_k，单路候选太少融合没意义
                vh = self.vector.search(query, top_k * 3)
            except Exception as e:      # noqa: BLE001
                log("warning", "向量检索失败，本轮退化为关键词检索",
                    error=f"{type(e).__name__}: {e}")
        kh = self.keyword.search(query, top_k * 3)
        if not vh:
            return kh[:top_k]

        fused: dict[str, dict] = {}
        for hits in (vh, kh):
            for rank, h in enumerate(hits, 1):
                key = h.text            # 用正文做 key：两路索引的块顺序可能不同
                slot = fused.setdefault(
                    key, {"hit": h, "score": 0.0, "from": set()}
                )
                slot["score"] += 1.0 / (self.RRF_K + rank)
                slot["from"].add("vec" if hits is vh else "kw")

        ranked = sorted(fused.values(), key=lambda x: x["score"], reverse=True)
        out: list[KbHit] = []
        for slot in ranked[:top_k]:
            h = slot["hit"]
            out.append(KbHit(
                text=h.text,
                source=h.source,
                # 用 RRF 分归一化到 0~1 便于页面展示；量级不代表概率
                score=round(min(1.0, slot["score"] * (self.RRF_K + 1) / 2), 3),
            ))
        return out


class ChromaIndex:
    """Chroma 持久化向量库。首次使用会自动下载 embedding 模型。"""

    def __init__(self, persist_dir: str | None = None):
        import chromadb  # 延迟导入，没装也能走关键词路线

        self.persist_dir = persist_dir or settings.chroma_dir
        os.makedirs(self.persist_dir, exist_ok=True)
        if settings.hf_endpoint:
            os.environ.setdefault("HF_ENDPOINT", settings.hf_endpoint)
        self.client = chromadb.PersistentClient(path=self.persist_dir)
        self.collection = self.client.get_or_create_collection(
            name="tickemate_kb",
            metadata={"hnsw:space": "cosine"},
        )

    def build(self, chunks: list[dict]) -> int:
        if not chunks:
            return 0
        # 先清掉旧数据，避免重复灌库导致检索出重复片段
        existing = self.collection.get()
        if existing and existing.get("ids"):
            self.collection.delete(ids=existing["ids"])
        self.collection.add(
            ids=[f"c{i}" for i in range(len(chunks))],
            documents=[c["text"] for c in chunks],
            metadatas=[{"source": c["source"]} for c in chunks],
        )
        return len(chunks)

    def search(self, query: str, top_k: int = 3) -> list[KbHit]:
        res = self.collection.query(query_texts=[query], n_results=top_k)
        hits: list[KbHit] = []
        docs = (res.get("documents") or [[]])[0]
        metas = (res.get("metadatas") or [[]])[0]
        dists = (res.get("distances") or [[]])[0]
        for doc, meta, dist in zip(docs, metas, dists):
            hits.append(
                KbHit(text=doc, source=(meta or {}).get("source", ""),
                      score=round(1.0 - float(dist), 3))
            )
        return hits


# ------------------------------------------------------------------ 统一入口

_kb: Optional[object] = None
_active_backend: str = "unknown"
_degraded_reason: str = ""


def active_backend() -> str:
    """当前实际生效的检索后端。给 /health 用 —— 运维要能看见"真的在跑什么"。"""
    return _active_backend


def target_backend() -> str:
    """配置解析出来的**目标**后端（auto → hybrid/keyword），与实际生效的不是一回事。

    两者分开报，是因为"配了 key 但 key 无效"这种情况必须能一眼看出来：
    只报 backend=keyword，会被误读成"没配向量"；只报 target=hybrid，
    又会让人以为向量真的在跑。
    """
    return _resolve_backend()


def degradation_reason() -> str:
    """向量检索降级到关键词的原因（空字符串表示没降级）。"""
    return _degraded_reason


def _resolve_backend() -> str:
    """把 auto 解析成具体后端。

    auto 的语义必须诚实：**配了 embedding key 才走向量**。
    此前 auto 的实现是"先试 Chroma，失败再降级"，而 Chroma 的默认模型是
    英文的 all-MiniLM —— 中文场景下那不算"优先向量检索"，算"赌一把再退回"，
    而且失败时会静默降级，让人误以为向量检索在工作。现在按 key 是否存在
    显式决策，不猜。
    """
    b = (settings.embedding_backend or "auto").strip().lower()
    if b == "auto":
        return "hybrid" if settings.embedding_api_key else "keyword"
    return b


def get_kb(rebuild: bool = False) -> object:
    """获取检索实例（进程内单例）。

    降级策略分两类，这个区分很重要：
    - `hybrid` / `auto`：本身就是"组合/自动"语义，向量挂了就退到关键词，
      链路继续（客服系统宁可答得粗一点，也不能整个接口 500）。
    - `qwen` / `minilm`：用户显式点名要这个后端，失败必须**抛出去**，
      否则评测和排障会被静默降级骗掉——前一版就吃过这个亏。
    """
    global _kb, _active_backend, _degraded_reason
    if _kb is not None and not rebuild:
        return _kb

    chunks = load_kb_chunks_managed()
    backend = _resolve_backend()
    strict = backend in ("qwen", "minilm")

    if backend in ("hybrid", "qwen"):
        try:
            vi = VectorIndex(chunks)
            info = vi.build(force=rebuild)
            _kb = vi if backend == "qwen" else HybridIndex(chunks, vi, KeywordIndex(chunks))
            _active_backend = backend
            _degraded_reason = ""
            print(f"[rag] {backend} 检索，{len(chunks)} 个片段，"
                  f"{info.get('model', '-')} / {info.get('dim', '-')} 维"
                  f"{'（缓存命中）' if info.get('cached') else '（新建索引）'}")
            return _kb
        except Exception as e:  # noqa: BLE001
            if strict:
                raise
            _degraded_reason = f"{type(e).__name__}: {e}"
            log("warning", "向量检索不可用，降级关键词检索",
                error=f"{type(e).__name__}: {e}", backend=backend)

    if backend == "minilm":
        try:
            idx = ChromaIndex()
            if rebuild or idx.collection.count() == 0:
                n = idx.build(chunks)
                print(f"[rag] Chroma 向量库已灌入 {n} 个片段 -> {settings.chroma_dir}")
            else:
                print(f"[rag] 复用已有 Chroma 向量库，{idx.collection.count()} 个片段")
            _kb = idx
            _active_backend = "minilm"
            return _kb
        except Exception as e:  # noqa: BLE001
            log("warning", "Chroma 检索不可用", error=f"{type(e).__name__}: {e}")
            raise

    print(f"[rag] 关键词检索，{len(chunks)} 个片段")
    _kb = KeywordIndex(chunks)
    _active_backend = "keyword"
    return _kb


def search_kb(query: str, top_k: int | None = None) -> list[KbHit]:
    kb = get_kb()
    return kb.search(query, top_k or settings.top_k)


def build_index() -> dict:
    """重建索引，供 scripts/build_kb.py 调用。"""
    global _kb
    _kb = None
    chunks = load_kb_chunks_managed()
    backend = _resolve_backend()

    if backend in ("hybrid", "qwen"):
        info = VectorIndex(chunks).build(force=True)
        return {"backend": backend, **info}

    if backend == "minilm":
        idx = ChromaIndex()
        return {"backend": "chroma", "chunks": idx.build(chunks)}

    return {"backend": "keyword", "chunks": len(chunks)}


def rebuild_index(apply_policy: bool = True) -> dict:
    """重建检索索引（KB 管理接口用）。

    apply_policy=True 时先用注册表过滤（草稿/过期/冲突落选的条款不进索引），
    这是"改一条知识不用重启、发布后立即生效"的落点。
    返回本次索引的片段数与策略报告，便于接口回显"为什么少了几条"。
    """
    global _kb
    _kb = None
    if apply_policy:
        chunks = load_kb_chunks_managed()
    else:
        chunks = load_kb_chunks()
    backend = _resolve_backend()
    info: dict = {"backend": backend, "chunks": len(chunks)}

    if backend in ("hybrid", "qwen"):
        vinfo = VectorIndex(chunks).build(force=True)
        info.update(vinfo)
    elif backend == "minilm":
        info["chunks"] = ChromaIndex().build(chunks)

    from .kb_registry import last_policy_report
    info["policy"] = last_policy_report() if apply_policy else None
    return info


def kb_context_for_prompt(hits: list[KbHit]) -> str:
    """把命中片段拼成 prompt 里可读的上下文。

    标题符号、加粗星号和内部来源编号先在展示副本里清洗成自然语言，
    避免模型照抄 Markdown 格式；索引原文与证据锚定仍使用 KB 原文。
    """
    if not hits:
        return "（无命中）"
    from .textfmt import source_label, to_plain_text
    return "\n\n".join(
        f"【知识片段 {i+1}】来源：{source_label(h.source)}\n{to_plain_text(h.text)}"
        for i, h in enumerate(hits)
    )
