"""一键自检：embedding 配置到底能不能用。

为什么单独写这个脚本：
key 配错的原因五花八门，而 `build_kb` 的报错只有一行 401，看不出是
"key 无效""key 抄错""用错产品"还是"没开通"。这个脚本只做一件事——
花 1 次调用、几百 token，把结论和下一步直接打在屏幕上。

用法：
    python3.11 -m scripts.check_embedding
"""
from __future__ import annotations

import sys
import time

from src.config import settings
from src.embedding import EmbeddingError, get_embedder


def _mask(key: str) -> str:
    return f"{key[:6]}…{key[-4:]}" if len(key) > 12 else "(未配置)"


def _diagnose(err: str) -> list[str]:
    """把上游报错翻译成"人话 + 下一步"。"""
    low = err.lower()
    hints: list[str] = []
    if "401" in low or "invalid_api_key" in low or "token is invalid" in low:
        hints += [
            "key 被服务端拒绝。按可能性从高到低排查：",
            "  1) **用错产品**：DashVector（向量检索服务）的 key 不能调百炼的 "
            "/embeddings 接口。两个是不同产品：",
            "     - DashVector = 存向量 + 查相似度（相当于云端 Chroma）",
            "     - 百炼 DashScope = 算 embedding / 跑大模型（这里要的是它）",
            "     正确入口：https://bailian.console.aliyun.com/ → API-KEY 管理",
            "  2) key 没复制全 / 复制时多了空格；百炼 key 形如 sk- + 32 位小写十六进制",
            "  3) 账号没开通百炼，或 key 已被删除 / 轮换",
        ]
    elif "404" in low or "model" in low and "not" in low:
        hints += [
            "服务通了但模型名不对：确认 EMBEDDING_MODEL 与平台一致。",
            "  百炼：text-embedding-v4；硅基流动：BAAI/bge-m3",
        ]
    elif "403" in low:
        hints += ["key 有效但无权限：检查是否欠费、模型是否已开通。"]
    elif "timeout" in low or "connection" in low:
        hints += [
            "网络不通：确认 EMBEDDING_BASE_URL 可访问（国内环境别用国际站域名）。",
        ]
    else:
        hints.append("未识别的问题，把上面这段原文发给服务商工单最快。")
    return hints


def main() -> int:
    base = settings.embedding_base_url
    model = settings.embedding_model
    key = settings.embedding_api_key

    print("=" * 66)
    print("embedding 自检")
    print("=" * 66)
    print(f"  backend  : {settings.embedding_backend}")
    print(f"  base_url : {base}")
    print(f"  model    : {model}")
    print(f"  dim      : {settings.embedding_dim}")
    print(f"  api_key  : {_mask(key)}")

    if not key:
        print("\n✗ 没读到 EMBEDDING_API_KEY：检查 .env 是否存在、变量名有没有写错。")
        return 1

    print("\n  正在调用 /embeddings（1 条输入，几百 token）...")
    t0 = time.time()
    try:
        vec = get_embedder().embed_one("退款多久到账")
    except EmbeddingError as e:
        print(f"\n✗ 失败（{time.time() - t0:.1f}s）")
        print(f"  原文：{str(e)[:400]}")
        print("\n可能的下一步：")
        for line in _diagnose(str(e)):
            print(f"  {line}")
        return 1

    print(f"\n✓ 成功（{time.time() - t0:.1f}s）")
    print(f"  返回维度：{len(vec)}（配置写的是 {settings.embedding_dim}）")
    if len(vec) != settings.embedding_dim:
        print("  ⚠ 维度不一致：EMBEDDING_DIM 必须与模型实际输出一致，"
              "否则建库后相似度计算会错。请按上面的实际维度改 .env。")
        return 1
    print("\n下一步：")
    print("  python3.11 -m scripts.build_kb        # 建索引（38 个片段）")
    print("  python3.11 eval/retrieval_eval.py     # 看 hybrid 的 recall@3 / MRR")
    return 0


if __name__ == "__main__":
    sys.exit(main())
