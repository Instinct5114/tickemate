"""按条目粒度的增量向量索引。

与 VectorIndex 的区别（为什么单独写一个而不是改旧的）：

VectorIndex 把整库 chunks 拼成一个 digest 当缓存指纹 —— 任何一条改动，
digest 变化，38 条向量全部重算（4 次 embedding API 请求）。知识条目从 38
涨到几千条时，改一条就要重算几千条，费用和延迟都不可接受。

这里改成"每个 source 一个指纹"：
- 缓存里存 {source: (content_hash, vector)}；
- 重建时只把 content_hash 变化的 source 送进 embedding API；
- 未变化、已删除的条目直接复用/丢弃。

旧的 VectorIndex 保持不动：评测脚本、test_embedding 都依赖它的整库指纹语义，
而且条目数很少时增量收益不明显。增量索引是"按需启用"的能力，由 KB 管理
接口 /kb/reindex 显式触发，不默认替换线上路径。
"""
from __future__ import annotations

import json
import os
from typing import Optional

from .config import settings
from .kb_registry import content_hash


def _cache_path(fingerprint: str) -> str:
    return os.path.join(settings.chroma_dir, f"kb_incremental_{fingerprint}.npz")


def _load_cache(fingerprint: str) -> dict[str, tuple[str, list[float]]]:
    """读增量缓存。返回 {source: (hash, vector)}。损坏/不存在返回空。"""
    import numpy as np

    path = _cache_path(fingerprint)
    if not os.path.exists(path):
        return {}
    try:
        with np.load(path, allow_pickle=True) as z:
            sources = [str(s) for s in z["sources"]]
            hashes = [str(h) for h in z["hashes"]]
            vectors = z["vectors"]
        return {
            src: (h, vec.tolist())
            for src, h, vec in zip(sources, hashes, vectors)
        }
    except (OSError, ValueError, KeyError) as e:
        from .logging_conf import log
        log("warning", "增量向量缓存读取失败，将全量重建该指纹",
            error=f"{type(e).__name__}: {e}")
        return {}


def _save_cache(fingerprint: str, cache: dict[str, tuple[str, list[float]]]) -> str:
    import numpy as np

    path = _cache_path(fingerprint)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    sources = list(cache.keys())
    hashes = [cache[s][0] for s in sources]
    vectors = [cache[s][1] for s in sources]
    arr = np.asarray(vectors, dtype="float32") if vectors else np.empty((0, 0), dtype="float32")
    np.savez_compressed(
        path, sources=np.asarray(sources, dtype=object),
        hashes=np.asarray(hashes, dtype=object), vectors=arr,
    )
    return path


def plan_reindex(
    chunks: list[dict],
    cache: dict[str, tuple[str, list[float]]],
) -> dict:
    """纯规划函数：算出哪些要重算、哪些复用、哪些删除。不调 embedding。

    单独抽出来是为了可测试——不用真 key 也能验证"改一条只重算一条"。
    """
    wanted: dict[str, str] = {}
    for c in chunks:
        src = c.get("source", "")
        wanted[src] = content_hash(c.get("text", ""))

    to_embed: list[dict] = []
    reused: list[str] = []
    for c in chunks:
        src = c.get("source", "")
        h = wanted[src]
        cached = cache.get(src)
        if cached and cached[0] == h:
            reused.append(src)
        else:
            to_embed.append(c)

    removed = [src for src in cache if src not in wanted]

    # 同 source 重复（md 里同标题被滑窗切成多块）时 hash 相同，
    # 去重后再 embed —— 避免同一段文本重复收费。
    seen: set[str] = set()
    deduped: list[dict] = []
    for c in to_embed:
        key = (c.get("source", ""), wanted.get(c.get("source", ""), ""))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(c)

    return {
        "to_embed": deduped, "reused": reused, "removed": removed,
        "total": len(chunks), "wanted": wanted,
    }


def incremental_rebuild(
    chunks: list[dict],
    embedder=None,
    force: bool = False,
) -> dict:
    """增量重建向量缓存。返回本次统计（重算/复用/删除条数 + API 请求数）。

    force=True 时忽略缓存，全量重算（等同旧 VectorIndex.build(force=True)）。
    """
    from .embedding import get_embedder

    embedder = embedder or get_embedder()
    fp = embedder.fingerprint()
    cache = {} if force else _load_cache(fp)

    plan = plan_reindex(chunks, cache)
    to_embed = plan["to_embed"]
    new_vectors: dict[str, list[float]] = {}
    if to_embed:
        vecs = embedder.embed([c["text"] for c in to_embed])
        if len(vecs) != len(to_embed):
            raise RuntimeError(
                f"向量条数不匹配：输入 {len(to_embed)}，返回 {len(vecs)}"
            )
        # 同 source 多块共享同一向量（它们文本相同）；按 source 建索引
        for c, vec in zip(to_embed, vecs):
            new_vectors.setdefault(c["source"], vec)

    for src in plan["removed"]:
        cache.pop(src, None)
    for src, h in plan["wanted"].items():
        if src in new_vectors:
            cache[src] = (h, new_vectors[src])

    path = _save_cache(fp, cache)
    # 每批 10 条（embedding._BATCH），统计实际 API 请求数
    batch = 10
    requests = (len(to_embed) + batch - 1) // batch
    return {
        "backend": "incremental", "total": plan["total"],
        "reembedded": len(to_embed), "reused": len(plan["reused"]),
        "removed": len(plan["removed"]), "api_requests": requests,
        "cache_entries": len(cache), "fingerprint": fp, "path": path,
        "model": getattr(embedder, "model", ""),
    }


def incremental_stats() -> dict:
    """读当前增量缓存的概况（给 /health 和排障用）。"""
    import glob

    files = glob.glob(os.path.join(settings.chroma_dir, "kb_incremental_*.npz"))
    return {"cache_files": len(files), "paths": [os.path.basename(f) for f in files]}
