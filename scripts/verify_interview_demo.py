"""面试演示一键验收：跑完全部测试集并汇总分层报告。

用法（项目根目录）：
    python3.11 scripts/verify_interview_demo.py

会依次执行：
  1. eval/master_eval.py  —— 154 条工单业务用例（L1 契约 / L2 业务 / L3 观测）
  2. eval/flow_eval.py    —— 37 条治理链路用例（10 项企业级能力）
  3. 校验 43 条压力探针与演示脚本完整性，输出总览
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _run(script: str, report: str) -> int:
    env = dict(os.environ)
    env.setdefault("AUTH_ENABLED", "0")
    env.setdefault("RATE_LIMIT_ENABLED", "0")
    env.setdefault("USE_LLM", "0")
    env.setdefault("EMBEDDING_BACKEND", "keyword")
    cmd = [sys.executable, str(ROOT / "eval" / script), "--json",
           str(ROOT / "eval" / report)]
    p = subprocess.run(cmd, cwd=ROOT, env=env, text=True,
                       encoding="utf-8", errors="replace")
    return p.returncode


def main() -> int:
    r1 = _run("master_eval.py", "latest_report.json")
    r2 = _run("flow_eval.py", "latest_flow_report.json")

    master = json.loads((ROOT / "eval" / "latest_report.json").read_text(encoding="utf-8"))
    flow = json.loads((ROOT / "eval" / "latest_flow_report.json").read_text(encoding="utf-8"))
    stress = json.loads((ROOT / "eval" / "stress_probes.json").read_text(encoding="utf-8"))
    playbook = ROOT / "docs" / "INTERVIEW_DEMO.md"

    print("\n" + "=" * 78)
    print("面试演示资产总览")
    print("=" * 78)
    print(f"  工单业务主集   ：{master['total']} 条 / {len(master['groups'])} 组  "
          f"L1 {master['total'] - master['l1_failed']}/{master['total']}  "
          f"L2 {master['total'] - master['l2_failed']}/{master['total']}  "
          f"L3 来源 {master['source_hit']}/{master['source_total']}")
    print(f"  治理链路集     ：{flow['total'] - flow['failed']}/{flow['total']} 条  "
          f"覆盖 {len(flow['capabilities'])} 项能力")
    print(f"  压力探针集     ：{len(stress['cases'])} 条（含 {stress.get('known_gap_count', 0)} 条已知边界）")
    print(f"  演示脚本       ：{playbook.name} "
          f"{'存在' if playbook.is_file() else '缺失'} "
          f"({len(playbook.read_text(encoding='utf-8').splitlines()) if playbook.is_file() else 0} 行)")
    total = master["total"] + flow["total"] + len(stress["cases"])
    print(f"  测试资产合计   ：{total} 条")
    ok = (r1 == 0 and r2 == 0 and playbook.is_file()
          and len(stress["cases"]) >= 40)
    print("  验收结论       ：" + ("PASS" if ok else "FAIL"))
    print("=" * 78)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
