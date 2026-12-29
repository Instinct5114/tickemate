"""知识库增量重建的纯规划函数。

背景：VectorIndex 把整库 chunks 拼成一个 digest 当缓存指纹，任何一条改动都会
触发全量重算。这里提供按 source 粒度的规划：只把 content_hash 变化的条目送进
embedding，未变化复用、已删除丢弃；同 source 重复块去重后只算一次。

当前 /kb/reindex 仍走整库重建（条目量小，收益不明显），本模块只保留无副作用的
规划函数供单测与后续接入使用。
"""
from __future__ import annotations

from .kb_registry import content_hash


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

