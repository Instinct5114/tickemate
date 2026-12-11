"""检索质量评测：独立标注集上算 recall@k / MRR / precision@k。

为什么必须单独评检索：
分类准、转人工准，不代表 RAG 真的找到了对的条款。关键词兜底检索
（bigram 重合）到底行不行，要靠一组"没参与写知识库"的 query 来量。
本脚本的 query 与 eval/cases.json 不重复，属于独立视角标注。

用法：
    USE_LLM=0 EMBEDDING_BACKEND=keyword python eval/retrieval_eval.py

指标口径（每条 query 只标 1 个相关片段）：
- recall@k    ：正确 source 是否出现在 top-k，占比。最关心。
- MRR         ：正确 source 首次出现的排名倒数均值，衡量"排得多靠前"。
- precision@k ：top-k 里相关的条数 / k，衡量结果纯度。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.rag import search_kb  # noqa: E402


def load_cases() -> list[dict]:
    with open(Path(__file__).with_name("retrieval_cases.json"), encoding="utf-8") as f:
        return json.load(f)["cases"]


def main() -> int:
    # --verbose / -v：逐条打印"问了什么 → 命中什么 → 对不对"
    # 默认只打汇总，因为 20 条全展开会刷屏；但答辩/验收时逐条看才有说服力。
    verbose = any(a in ("-v", "--verbose") for a in sys.argv[1:])

    cases = load_cases()
    k = 3
    rec_hits = mrr_sum = prec_sum = 0
    failures: list[str] = []

    print("=" * 66)
    print(f"检索评测：{len(cases)} 条独立标注 query，k={k}")
    print("=" * 66)

    for c in cases:
        hits = search_kb(c["query"], top_k=k)
        sources = [h.source for h in hits]
        want = c["relevant_source"]
        rank = next((i + 1 for i, s in enumerate(sources) if want in s), None)
        if rank:
            rec_hits += 1
            mrr_sum += 1.0 / rank
            prec_sum += 1.0 / k  # 单相关文档，命中即 1/k
        else:
            failures.append(f"#{c['id']:<2} {c['query'][:26]:<28} 期望[{want}] 实际{sources[:2]}")

        if verbose:
            flag = f"✓ 第 {rank} 名命中" if rank else "✗ 未命中"
            print(f"\n#{c['id']:<2} {flag}")
            print(f"   问：{c['query']}")
            print(f"   期望：{want}")
            for i, (h, s) in enumerate(zip(hits, sources), 1):
                mark = "★" if want in s else " "
                print(f"   {mark} {i}. {h.score:.3f}  {s}")

    n = len(cases)
    print(f"recall@{k}   ：{rec_hits}/{n} = {rec_hits / n * 100:.1f}%")
    print(f"MRR@{k}      ：{mrr_sum / n:.3f}")
    print(f"precision@{k}：{prec_sum / n:.3f}")

    if failures:
        print("\n未召回（关键词兜底的已知短板，向量检索可改善）：")
        for f in failures:
            print("  " + f)
    else:
        print("\n全部 query 均召回正确片段 ✓")

    # recall 是核心门槛：低于 70% 视为检索不可用，退出码非 0
    return 0 if rec_hits / n >= 0.7 else 1


if __name__ == "__main__":
    raise SystemExit(main())
