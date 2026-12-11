"""远程 embedding 后端：OpenAI 兼容协议的通用客户端。

为什么需要这一层（这是本轮改造的真实动机）：

1. Chroma 自带的默认 embedding 是 **all-MiniLM-L6-v2** —— 英文模型。
   拿它做中文客服知识库检索，跨语言对齐很弱，"快递卡住了"和
   "物流停滞"在它的向量空间里并不接近。
2. 它首次使用要**下载 90MB ONNX 模型**。CI、内网、演示机经常卡在这里，
   项目为此被迫长期跑关键词检索，向量检索等于没做。
3. 企业里更常见的做法是直接调云厂商的 embedding API：中英文都靠得住，
   不占本地内存，也不影响镜像体积。

用 OpenAI 兼容协议（`POST {base}/embeddings`）而不是各家私有 SDK，
是为了保持 config.py 里那句承诺：**换厂商只改两个环境变量，业务代码不动**。
通义千问、OpenAI、智谱、硅基流动都支持这个协议。

约束（写死在这里，别让调用方踩坑）：
- DashScope text-embedding-v4 单次最多 **10 条**输入 → 必须分片
- 单行最长 8192 token → 超长文本要截断
- 向量维度必须与建库时一致，否则余弦相似度算出来是垃圾
"""
from __future__ import annotations

import hashlib
import json
import os
from typing import Sequence

from .config import settings
from .logging_conf import log

# DashScope 单次请求的输入条数上限。其它厂商多数也是 10~16，取下界最安全。
_BATCH = 10
# 单行 token 上限（v4 是 8192）。按中文字符≈1 token 保守截断到 6000 字符。
_MAX_CHARS = 6000


class EmbeddingError(RuntimeError):
    """embedding 调用失败。上层据此降级，不吞异常。"""


class OpenAICompatEmbedder:
    """调 OpenAI 兼容协议的 embeddings 接口。

    只用 requests 而非 openai SDK：这条链路只有一个 POST，
    为它多引一个 SDK 不值得（项目约定：核心依赖装完就能跑）。
    """

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        dimensions: int | None = None,
        timeout: float = 20.0,
    ):
        self.base_url = (base_url or settings.embedding_base_url).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.embedding_api_key
        self.model = model or settings.embedding_model
        self.dimensions = dimensions or settings.embedding_dim
        self.timeout = timeout
        if not self.api_key:
            raise EmbeddingError(
                "未配置 EMBEDDING_API_KEY。用千问 embedding 需要："
                "EMBEDDING_API_KEY=sk-xxx（百炼控制台获取）"
            )

    # ---------------------------------------------------------------- 指纹
    def fingerprint(self) -> str:
        """模型 + 维度的指纹，编进向量缓存的文件名。

        换了模型或维度，旧向量必须作废 —— 维度不同的向量放一起算余弦
        相似度会直接报错或给出无意义的分数，而且这种错很难查。
        """
        raw = f"{self.model}|{self.dimensions}"
        return hashlib.sha1(raw.encode()).hexdigest()[:10]

    # ---------------------------------------------------------------- 调用
    def _post(self, texts: list[str]) -> list[list[float]]:
        import requests

        payload: dict = {
            "model": self.model,
            "input": texts,
            "encoding_format": "float",
        }
        # 部分厂商不接受 dimensions 字段（会 400），只在明确配置时带。
        if self.dimensions:
            payload["dimensions"] = self.dimensions

        try:
            resp = requests.post(
                f"{self.base_url}/embeddings",
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=self.timeout,
            )
        except requests.RequestException as e:
            raise EmbeddingError(f"embedding 请求失败：{type(e).__name__}: {e}") from e

        if resp.status_code != 200:
            # 把上游返回体截断带上，否则排查时只能看到"400 Bad Request"
            raise EmbeddingError(
                f"embedding 返回 {resp.status_code}：{resp.text[:300]}"
            )
        try:
            body = resp.json()
            data = body["data"]
            # 服务端不保证按输入顺序返回，按 index 重排（OpenAI 协议里有这个字段）
            data = sorted(data, key=lambda d: d.get("index", 0))
            return [d["embedding"] for d in data]
        except (KeyError, TypeError, ValueError) as e:
            raise EmbeddingError(f"embedding 响应格式异常：{e}") from e

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """把一批文本转成向量。自动分片、自动截断。"""
        clean = [(t or "")[:_MAX_CHARS] for t in texts]
        if not clean:
            return []
        out: list[list[float]] = []
        for i in range(0, len(clean), _BATCH):
            out.extend(self._post(clean[i : i + _BATCH]))
        if len(out) != len(clean):
            raise EmbeddingError(
                f"向量条数不匹配：输入 {len(clean)} 条，返回 {len(out)} 条"
            )
        return out

    def embed_one(self, text: str) -> list[float]:
        vecs = self.embed([text])
        if not vecs:
            raise EmbeddingError("embedding 返回空结果")
        return vecs[0]


def get_embedder() -> OpenAICompatEmbedder:
    """按配置构造 embedder。配置缺失或 key 没填时抛 EmbeddingError。"""
    return OpenAICompatEmbedder()


# ------------------------------------------------------------------ 向量缓存

def cache_path(fingerprint: str) -> str:
    return os.path.join(settings.chroma_dir, f"kb_vectors_{fingerprint}.npz")


def save_vectors(fingerprint: str, sources: list[str], vectors, meta: dict) -> str:
    """把知识库向量落盘。

    为什么要落盘：38 个片段 × 1024 维不多，但每次进程启动都重新调一次
    API 既慢又花钱（每批 10 条、共 4 次请求）。缓存到本地后冷启动零调用，
    之后直接读文件；只有知识库内容变了（指纹变化）才重建。
    """
    import numpy as np

    path = cache_path(fingerprint)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    np.savez_compressed(
        path,
        vectors=np.asarray(vectors, dtype="float32"),
        sources=np.asarray(sources, dtype=object),
        meta=np.asarray([json.dumps(meta, ensure_ascii=False)], dtype=object),
    )
    return path


def load_vectors(fingerprint: str):
    """读回向量缓存。文件不存在或损坏都返回 None（上层重建）。"""
    import numpy as np

    path = cache_path(fingerprint)
    if not os.path.exists(path):
        return None
    try:
        with np.load(path, allow_pickle=True) as z:
            vectors = z["vectors"]
            sources = [str(s) for s in z["sources"]]
            meta = json.loads(str(z["meta"][0])) if "meta" in z else {}
    except (OSError, ValueError, KeyError) as e:
        log("warning", "向量缓存读取失败，将重建", error=f"{type(e).__name__}: {e}")
        return None
    return vectors, sources, meta
