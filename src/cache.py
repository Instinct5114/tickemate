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
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from difflib import SequenceMatcher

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


@dataclass
class _Entry:
    category: str
    norm: str
    fingerprint: str
    value: str
    ts: float


class DraftCache:
    """进程内 LRU + TTL 缓存，线程安全（uvicorn 同步端点跑在线程池里）。"""

    def __init__(self, ttl: int = 600, maxsize: int = 256, near_dup: float = 0.90):
        self.ttl = ttl
        self.maxsize = maxsize
        self.near_dup = near_dup
        self._data: OrderedDict[str, _Entry] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0
        self.skips = 0

    def _key(self, category: str, norm: str, fingerprint: str) -> str:
        raw = f"{category}\x00{norm}\x00{fingerprint}"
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
                if cand.category != category or cand.fingerprint != fingerprint:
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
            self._data[key] = _Entry(category, norm, fingerprint, value, time.time())
            self._data.move_to_end(key)
            while len(self._data) > self.maxsize:   # LRU 淘汰最久未用
                self._data.popitem(last=False)

    def stats(self) -> dict:
        with self._lock:
            total = self.hits + self.misses
            return {
                "size": len(self._data),
                "hits": self.hits,
                "misses": self.misses,
                "skips": self.skips,
                "hit_rate": round(self.hits / total, 3) if total else 0.0,
            }

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


# 模块级单例：进程内共享（多实例部署时应换成 Redis，这是已知边界）
DRAFT_CACHE = DraftCache()
