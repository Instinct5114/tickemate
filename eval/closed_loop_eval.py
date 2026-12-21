"""评测闭环：把线上真实难例纳入回归，观察趋势而非追求虚高分数。

与 retrieval_eval.py 的区别（这点很关键，别混）：
- retrieval_eval.py 是**静态集**：20 条独立标注，用来证明"检索基本能用"，
  但它是自己出题自己答，样本永远那 20 条，刷到 100% 也不能说明线上好。
- 本脚本是**动态集**：从 hard_cases 表读线上真实沉淀的难例
  （人工大幅改写/弃用/转人工/低置信度自动进池），每条都是"Agent 真没做好"的样本。
  难例会随线上流量增长，回归分数会真实波动——这才是有意义的信号。

冷启动：本地没有线上流量时，加载 eval/hard_cases_coldstart.json
（一批对抗性探针：口语改写/跨句指代/语序颠倒/错别字/多意图混排），
一次性写入难例池。它们不追求 100% 命中，只作为观察基线。

用法：
    # 冷启动：把对抗探针写入难例池
    python eval/closed_loop_eval.py --seed

    # 回归：对难例池逐条跑检索，算 recall@3
    USE_LLM=0 EMBEDDING_BACKEND=keyword python eval/closed_loop_eval.py
    USE_LLM=0 EMBEDDING_BACKEND=keyword python eval/closed_loop_eval.py -v   # 逐条打印

    # 看难例池状态（按 reason / 已修复）
    python eval/closed_loop_eval.py --stats
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.db import (add_hard_case, hard_case_stats, init_db,  # noqa: E402
                    list_hard_cases)
from src.rag import search_kb  # noqa: E402

COLDSTART = Path(__file__).with_name("hard_cases_coldstart.json")


def seed_coldstart() -> int:
    """把对抗探针写入难例池（幂等：同 query+reason 不重复）。"""
    init_db()
    data = json.loads(COLDSTART.read_text(encoding="utf-8"))
    added = 0
    for c in data["cases"]:
        cid = add_hard_case(
            query=c["query"], source=c.get("source", ""),
            category=c.get("category", ""), reason=c.get("reason", "coldstart"),
        )
        if cid:
            added += 1
    print(f"冷启动写入完成：{len(data['cases'])} 条对抗探针，难例池现有 "
          f"{hard_case_stats()['total']} 条（open {hard_case_stats()['open']}）")
    return 0


def main() -> int:
    args = sys.argv[1:]
    if "--seed" in args:
        return seed_coldstart()
    init_db()

    stats = hard_case_stats()
    if "--stats" in args:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        for c in list_hard_cases(include_resolved=True):
            print(f"  #{c['id']:<3} [{c['resolved'] and '已修复' or '未解决'}] "
                  f"{c['reason']:<24} {c['query'][:40]}")
        return 0

    verbose = any(a in ("-v", "--verbose") for a in args)
    cases = [c for c in list_hard_cases() if c.get("source")]
    if not cases:
        print("难例池为空或没有标注 source。先跑 --seed 冷启动，或通过 /hard-cases 沉淀。")
        return 0

    k = 3
    hits = 0
    print("=" * 70)
    print(f"难例回归：{len(cases)} 条线上/对抗难例，k={k}")
    print(f"难例池状态：open {stats['open']} / resolved {stats['resolved']} / 总 {stats['total']}")
    print("=" * 70)

    failures = []
    for c in cases:
        found = search_kb(c["query"], top_k=k)
        sources = [h.source for h in found]
        want = c["source"]
        rank = next((i + 1 for i, s in enumerate(sources) if want in s), None)
        if rank:
            hits += 1
        else:
            failures.append(c)

        if verbose:
            flag = f"✓ 第 {rank} 名" if rank else "✗ 未命中"
            print(f"\n#{c['id']} [{c['reason']}] {flag}")
            print(f"   问：{c['query']}")
            print(f"   期望来源：{want}")
            for i, h in enumerate(found, 1):
                mark = "★" if want in h.source else " "
                print(f"   {mark} {i}. {h.score:.3f}  {h.source}")

    n = len(cases)
    rate = hits / n
    print(f"\nrecall@{k}：{hits}/{n} = {rate * 100:.1f}%")
    if failures:
        print(f"未命中 {len(failures)} 条（这些就是下一步要优化的真实目标）：")
        for c in failures[:10]:
            print(f"  #{c['id']} [{c['reason']}] {c['query'][:38]} → 期望[{c['source']}]")
    else:
        print("全部难例命中 ✓（注意：难例会随线上流量增长，别把这当成永久成绩）")

    # 难例回归不设高门槛：它用来观察趋势，不是卡 CI 的通过线。
    # 免费keywords兜底下能到 50% 已属可用，低于 30% 说明检索明显退化。
    return 0 if rate >= 0.3 else 1


if __name__ == "__main__":
    raise SystemExit(main())
