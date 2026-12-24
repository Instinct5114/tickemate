"""结果缓存：相同/近似问题不重复调 LLM。

为什么工单场景值得做缓存：
客服工单的重复率远高于一般对话——"退款多久到账""运费谁承担""怎么改地址"
这类政策咨询会以几乎相同的措辞反复出现。每次调用都烧一次额度、多几百毫秒延迟，
缓存能直接省掉这部分。

为什么**只缓存"纯政策咨询"**（这是关键的安全边界）：
只要回复里含订单状态、物流轨迹、客户等级这类**会变的数据**，缓存就是错的——
客户上午问"到哪了"和下午问"到哪了"，答案必须不同。所以缓存条件里硬性要求
`order_info` 与 `tool_results` 都为空；带上下文的一律不缓存。

为什么不用向量语义缓存：
需要 embedding 模型（本项目离线链路不下载），且中文短句向量相似度阈值很难卡：
"退款多久到账"和"退款怎么申请"向量很近但答案完全不同。这里用
**归一化精确匹配 + 序列相似度近重复**（difflib，阈值 0.9），宁可少命中也不答错。

为什么不用 bigram Jaccard：
中文短句里插一个字就会显著拉低 Jaccard——
"退款多久能到账" vs "退款多久才能到账" 的 bigram 交并比只有 5/8=0.625，
但它显然是同一个问题。difflib 的序列匹配对插入/删除更宽容（该例为 0.93），
更贴合"客户多打了一个字"这种真实重复形态。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from difflib import SequenceMatcher

from . import __version__
from .config import settings
from .logging_conf import log

_PUNCT = re.compile(r"[\s，。！？、；：,.!?;:~…—\-_/\\()（）\[\]【】\"'“”‘’]+")


def _normalize(text: str) -> str:
    """归一化：去标点/空白、全角转半角、英文小写。

    "退款多久到账？" 与 "退款 多久到账" 归一后相同，才能命中同一份缓存。
    """
    s = text.strip().lower()
    s = s.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    return _PUNCT.sub("", s)


def _similarity(a: str, b: str) -> float:
    """序列相似度：对插入/删除一个字这类真实重复形态更宽容。"""
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def _scope() -> str:
    """缓存作用域：版本 + 模型。升级后旧草稿的精确与近重复命中都要失效。"""
    return f"{__version__}\x00{settings.model}"


@dataclass
class _Entry:
    category: str
    norm: str
    fingerprint: str
    value: str
    ts: float
    scope: str = ""


class DraftCache:
    """进程内 LRU + TTL 缓存，线程安全（uvicorn 同步端点跑在线程池里）。"""

    def __init__(self, ttl: int = 600, maxsize: int = 256, near_dup: float = 0.90):
        self.ttl = ttl
        self.maxsize = maxsize
        self.near_dup = near_dup
        self.backend = "memory"
        self.degraded_reason = ""
        self._data: OrderedDict[str, _Entry] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0
        self.skips = 0

    def _key(self, category: str, norm: str, fingerprint: str) -> str:
        # 版本 + 模型进 key：升级或换模型后旧草稿自动失配，不会把过期答案发给客户。
        raw = f"{__version__}\x00{settings.model}\x00{category}\x00{norm}\x00{fingerprint}"
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    def _expired(self, e: _Entry) -> bool:
        return (time.time() - e.ts) > self.ttl

    def get(self, category: str, text: str, fingerprint: str) -> str | None:
        """先精确匹配，再在同类别同指纹里找近重复。

        fingerprint 用来把"知识库/工具结果版本"编进 key：知识库改了，
        旧缓存自动失配，不会把过期政策继续发给客户。
        """
        norm = _normalize(text)
        if not norm:
            with self._lock:
                self.skips += 1
            return None
        key = self._key(category, norm, fingerprint)
        with self._lock:
            e = self._data.get(key)
            if e is not None and not self._expired(e):
                self._data.move_to_end(key)      # LRU：命中即刷新位置
                self.hits += 1
                return e.value
            if e is not None:
                self._data.pop(key, None)         # 过期即清，别留着占位
            # 近重复扫描：只在同类别 + 同指纹范围内比，跨类别绝不互相命中
            for k, cand in list(self._data.items()):
                if (cand.category != category or cand.fingerprint != fingerprint
                        or cand.scope != _scope()):
                    continue
                if self._expired(cand):
                    self._data.pop(k, None)
                    continue
                if _similarity(norm, cand.norm) >= self.near_dup:
                    self._data.move_to_end(k)
                    self.hits += 1
                    return cand.value
            self.misses += 1
            return None

    def put(self, category: str, text: str, fingerprint: str, value: str) -> None:
        norm = _normalize(text)
        if not norm or not value:
            return
        key = self._key(category, norm, fingerprint)
        with self._lock:
            self._data[key] = _Entry(category, norm, fingerprint, value, time.time(), _scope())
            self._data.move_to_end(key)
            while len(self._data) > self.maxsize:   # LRU 淘汰最久未用
                self._data.popitem(last=False)

    def stats(self) -> dict:
        with self._lock:
            total = self.hits + self.misses
            return {
                "backend": self.backend,
                "size": len(self._data),
                "hits": self.hits,
                "misses": self.misses,
                "skips": self.skips,
                "hit_rate": round(self.hits / total, 3) if total else 0.0,
                "degraded_reason": self.degraded_reason,
            }

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


class RedisDraftCache(DraftCache):
    """Redis 精确命中（跨进程共享）+ 本地 LRU 近重复。

    为什么不做 Redis 全表 keys 扫描找近重复：生产实例几十万 key 时 SCAN 会拖垮 Redis。
    所以精确重复走 Redis（多 worker 都能命中），近重复只在本进程内比——
    两层互补，Redis 不可用时自动退回纯本地，并在 /health 如实披露降级原因。
    """

    def __init__(self, url: str, timeout: float = 1.0, **kwargs):
        super().__init__(**kwargs)
        self.backend = "redis"
        self.redis_url = url
        self._prefix = f"tickemate:draft:v{__version__}:"
        self._redis = None
        try:
            import redis
            self._redis = redis.Redis.from_url(url, socket_timeout=timeout,
                                               decode_responses=True)
            self._redis.ping()
        except Exception as e:  # noqa: BLE001 - 缓存不可用药退本地，不能阻断工单
            self._redis = None
            self.degraded_reason = f"Redis 不可用，降级进程内缓存：{type(e).__name__}"
            log("warning", self.degraded_reason, url=url)

    @property
    def redis_available(self) -> bool:
        return self._redis is not None

    def _rkey(self, key: str) -> str:
        return self._prefix + key

    def get(self, category: str, text: str, fingerprint: str) -> str | None:
        norm = _normalize(text)
        if not norm:
            with self._lock:
                self.skips += 1
            return None
        key = self._key(category, norm, fingerprint)
        if self._redis is not None:
            try:
                raw = self._redis.get(self._rkey(key))
                if raw:
                    e = json.loads(raw)
                    if e.get("category") == category and e.get("fingerprint") == fingerprint:
                        with self._lock:
                            self.hits += 1
                        return e.get("value")
            except Exception as e:  # noqa: BLE001
                self._redis = None
                self.degraded_reason = f"Redis 读取失败，降级进程内缓存：{type(e).__name__}"
                log("warning", self.degraded_reason)
        return super().get(category, text, fingerprint)

    def put(self, category: str, text: str, fingerprint: str, value: str) -> None:
        super().put(category, text, fingerprint, value)
        norm = _normalize(text)
        if not norm or self._redis is None:
            return
        key = self._key(category, norm, fingerprint)
        payload = json.dumps({"category": category, "fingerprint": fingerprint,
                              "norm": norm, "value": value}, ensure_ascii=False)
        try:
            self._redis.setex(self._rkey(key), self.ttl, payload)
        except Exception as e:  # noqa: BLE001
            self._redis = None
            self.degraded_reason = f"Redis 写入失败，降级进程内缓存：{type(e).__name__}"
            log("warning", self.degraded_reason)

    def stats(self) -> dict:
        d = super().stats()
        d["redis_available"] = self.redis_available
        return d

    def clear(self) -> None:
        super().clear()
        if self._redis is None:
            return
        try:
            for k in self._redis.scan_iter(match=self._prefix + "*", count=200):
                self._redis.delete(k)
        except Exception as e:  # noqa: BLE001
            log("warning", "Redis 缓存清理失败，等待 TTL 自然过期", error=str(e))


def build_draft_cache() -> DraftCache:
    """按配置选择缓存后端；auto 下未配/不可用 Redis 退回纯内存，显式 redis 绝不退回。"""
    req = (settings.cache_backend or "auto").lower()
    if req == "redis":
        if not settings.redis_url:
            raise RuntimeError(
                "CACHE_BACKEND=redis 明确要求真实 Redis，拒绝退回内存缓存；REDIS_URL 未配置"
            )
        c = RedisDraftCache(settings.redis_url, settings.redis_timeout,
                            ttl=settings.cache_ttl, maxsize=settings.cache_size)
        if not c.redis_available:
            raise RuntimeError(
                "CACHE_BACKEND=redis 明确要求真实 Redis，拒绝退回内存缓存；"
                f"连接失败：{c.degraded_reason}"
            )
        return c
    if settings.redis_url and req == "auto":
        c = RedisDraftCache(settings.redis_url, settings.redis_timeout,
                            ttl=settings.cache_ttl, maxsize=settings.cache_size)
        if c.redis_available:
            return c
    return DraftCache(ttl=settings.cache_ttl, maxsize=settings.cache_size)


# 模块级单例：内存或 Redis+本地双层，由 CACHE_BACKEND / REDIS_URL 决定
DRAFT_CACHE = build_draft_cache()
