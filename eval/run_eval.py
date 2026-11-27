"""评测脚本：跑 eval/cases.json，输出各项准确率。

用法（在项目根目录）：
    # 1) 离线模式先跑通（不花钱，验证评测脚本本身没 bug）
    USE_LLM=0 EMBEDDING_BACKEND=keyword python eval/run_eval.py

    # 2) 接真实模型后的正式评测（Day5-Day6 用这个）
    USE_LLM=1 python eval/run_eval.py

三项指标：
    - 分类准确率   ：predicted_category == expected_category 的占比
    - 检索命中率   ：expected_source_contains 出现在任一命中的 source 里（只统计填了该字段的用例）
    - 转人工准确率 ：need_human == expect_escalate 的占比
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

# 让脚本能在任意 cwd 下 import src
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.db import init_db  # noqa: E402
from src.graph import run_ticket  # noqa: E402


def load_cases() -> list[dict]:
    with open(Path(__file__).with_name("cases.json"), encoding="utf-8") as f:
        return json.load(f)["cases"]


def main() -> int:
    init_db()
    cases = load_cases()

    n_cat = n_src = n_esc = 0
    ok_cat = ok_src = ok_esc = 0
    failures: list[tuple[int, str, str]] = []

    print("=" * 66)
    print(f"评测模式：{'LLM 真模型' if os.getenv('USE_LLM') == '1' else '离线兜底'}")
    print(f"用例总数：{len(cases)}\n")

    for c in cases:
        out = run_ticket(
            ticket_id=f"EVAL-{c['id']:03d}",
            content=c["input"],
            order_id=c.get("order_id"),
        )

        # 1) 分类
        n_cat += 1
        cat_ok = out.category == c["expected_category"]
        ok_cat += int(cat_ok)

        # 2) 检索命中（source 格式是 "文件名#标题"，用包含判断）
        exp_src = c.get("expected_source_contains", "")
        if exp_src:
            n_src += 1
            src_ok = any(exp_src in h.source for h in out.kb_hits)
            ok_src += int(src_ok)
        else:
            src_ok = True

        # 3) 转人工判定
        n_esc += 1
        esc_ok = out.need_human == c["expect_escalate"]
        ok_esc += int(esc_ok)

        if not (cat_ok and src_ok and esc_ok):
            failures.append((c["id"], c["input"], f"分类[{out.category}] 转人工[{out.need_human}]"))

    print(f"分类准确率   ：{ok_cat}/{n_cat} = {ok_cat / n_cat * 100:.1f}%")
    print(f"检索命中率   ：{ok_src}/{n_src} = {ok_src / n_src * 100:.1f}%")
    print(f"转人工准确率 ：{ok_esc}/{n_esc} = {ok_esc / n_esc * 100:.1f}%")

    if failures:
        print("\n失败用例：")
        for cid, text, info in failures:
            print(f"  #{cid:<3} {text[:30]:<32} -> {info}")
    else:
        print("\n全部用例通过 ✓")

    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
