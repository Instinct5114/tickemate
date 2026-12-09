"""检索层：知识库切分 → 向量化 → 检索。

后端可切换，由 EMBEDDING_BACKEND 决定：
- auto    ：优先向量检索，装不上 embedding 模型时自动退回关键词检索
- minilm  ：Chroma 默认 ONNX 模型（首次会下载约 90MB）
- keyword ：纯本地字符重合打分，零依赖，永远可用

这个降级设计是有意为之：做项目最怕在"下载模型失败"上卡掉一整天。
检索质量可以后面再调，链路先跑通。
"""
from __future__ import annotations

import json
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
    """读取 data/kb 下所有 md/txt 并切块。"""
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
                _keyword_score(q, c["text"], c.get("source", "")) for q in queries
            )
            if best > 0.12:
                scored.append(
                    KbHit(text=c["text"], source=c["source"], score=round(best, 3))
                )
        scored.sort(key=lambda x: x.score, reverse=True)
        return scored[:top_k]


# ------------------------------------------------------------------ 向量检索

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


def get_kb(rebuild: bool = False) -> object:
    """获取检索实例（进程内单例）。失败自动降级到关键词检索。"""
    global _kb
    if _kb is not None and not rebuild:
        return _kb

    chunks = load_kb_chunks()
    backend = settings.embedding_backend

    if backend in ("auto", "minilm"):
        try:
            idx = ChromaIndex()
            if rebuild or idx.collection.count() == 0:
                n = idx.build(chunks)
                print(f"[rag] 向量库已灌入 {n} 个片段 -> {settings.chroma_dir}")
            else:
                print(f"[rag] 复用已有向量库，{idx.collection.count()} 个片段")
            _kb = idx
            return _kb
        except Exception as e:  # noqa: BLE001
            log("warning", "向量检索不可用，降级关键词检索", error=f"{type(e).__name__}: {e}")
            if backend == "minilm":
                raise

    print(f"[rag] 关键词检索，{len(chunks)} 个片段")
    _kb = KeywordIndex(chunks)
    return _kb


def search_kb(query: str, top_k: int | None = None) -> list[KbHit]:
    kb = get_kb()
    return kb.search(query, top_k or settings.top_k)


def build_index() -> dict:
    """重建索引，供 scripts/build_kb.py 调用。"""
    chunks = load_kb_chunks()
    backend = settings.embedding_backend
    if backend in ("auto", "minilm"):
        try:
            idx = ChromaIndex()
            n = idx.build(chunks)
            return {"backend": "chroma", "chunks": n}
        except Exception as e:  # noqa: BLE001
            if backend == "minilm":
                raise
            log("warning", "重建向量索引失败，降级关键词", error=str(e))
    return {"backend": "keyword", "chunks": len(chunks)}


def kb_context_for_prompt(hits: list[KbHit]) -> str:
    """把命中片段拼成 prompt 里可读的上下文。"""
    if not hits:
        return "（无命中）"
    return "\n\n".join(f"[{i+1}] 来源：{h.source}\n{h.text}" for i, h in enumerate(hits))
