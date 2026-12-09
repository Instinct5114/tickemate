"""反馈闭环效果对比：同样的 query，对比"用反馈"与"不用反馈"的草稿差异。

诚实的说明：
- 离线兜底模式的草稿是规则模板，不消费反馈 few-shot，因此离线 A/B 必然一致
  ——这恰恰证明"反馈只在 LLM 模式生效"，不会误导。
- 真正的效果对比要在 USE_LLM=1 下跑：先通过 /feedback 灌入人工修正，
  再对比有/无反馈时草稿与人工标准答案的字符重合度（近似采纳度）。

用法：
    USE_LLM=1 python eval/feedback_eval.py        # 真实 A/B（消耗少量 token）
    USE_LLM=0 EMBEDDING_BACKEND=keyword python eval/feedback_eval.py   # 机制自检
"""
from __future__ import annotations

import os
import sys
from difflib import SequenceMatcher
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.db import init_db, recent_feedback, save_feedback  # noqa: E402
from src.graph import run_ticket  # noqa: E402

PROBES = [
    ("F-1", "退款多久到账", "退款售后", "您好，退款一般在1到3个工作日到账，请您留意账户通知。"),
    ("F-2", "我的快递三天没动了", "物流异常", "您好，已帮您登记催件，物流停滞超48小时我们会优先跟进。"),
]


def similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def main() -> int:
    init_db()
    use_llm = os.getenv("USE_LLM") == "1"
    print("=" * 66)
    print(f"反馈闭环 A/B：{'LLM 真实模式' if use_llm else '离线模式(机制自检)'}")
    print("=" * 66)

    # 灌入人工标准答案作为反馈（采纳）
    for tid, _q, cat, gold in PROBES:
        save_feedback(tid, "（旧草稿）", gold, cat, adopted=True)

    scores_off: list[float] = []
    scores_on: list[float] = []
    for tid, q, _cat, gold in PROBES:
        # A 组：屏蔽反馈
        with patch("src.nodes.recent_feedback", return_value=[]):
            off = run_ticket(f"FB-OFF-{tid}", q).draft_reply
        # B 组：用真实反馈（LLM 模式下 draft 会读取）
        on = run_ticket(f"FB-ON-{tid}", q).draft_reply
        scores_off.append(similarity(off, gold))
        scores_on.append(similarity(on, gold))
        print(f"\n[{tid}] {q}")
        print(f"  无反馈草稿与人工答案相似度：{scores_off[-1]:.3f}")
        print(f"  有反馈草稿与人工答案相似度：{scores_on[-1]:.3f}")

    avg_off = sum(scores_off) / len(scores_off)
    avg_on = sum(scores_on) / len(scores_on)
    print("\n" + "-" * 66)
    print(f"平均相似度：无反馈 {avg_off:.3f} → 有反馈 {avg_on:.3f}")
    print(f"当前采纳反馈数：{len(recent_feedback(10))}")

    if not use_llm:
        print("提示：离线模式草稿不消费反馈，两组一致是预期行为；"
              "真实效果请在 USE_LLM=1 下测。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
