"""面试演示主测试集评测器（154 条工单业务用例，11 个分组）。

分层断言，避免「只报一个总准确率」的粗糙做法：
  L1 契约层   —— 全量必过：HTTP 200 / 字段完整 / 枚举合法 / 决策留痕 / 脱敏 / 审核轮次上限
  L2 业务口径 —— 分类、专家分诊、转人工、追问补全、订单工具、转人工原因码
  L3 观测指标 —— KB 来源命中率、成本档位分布、Prompt 版本、缓存命中（只统计，不卡通过线）

用法：
    USE_LLM=0 EMBEDDING_BACKEND=keyword python eval/master_eval.py
    python eval/master_eval.py --group adversarial --verbose
    python eval/master_eval.py --json eval/latest_report.json
    python eval/master_eval.py --api http://127.0.0.1:8000 --api-key <KEY>
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 必须在导入 src.* 之前固化评测运行形态，避免误连生产库或真实计费模型
os.environ.setdefault("AUTH_ENABLED", "0")
os.environ.setdefault("RATE_LIMIT_ENABLED", "0")
os.environ.setdefault("USE_LLM", "0")
os.environ.setdefault("EMBEDDING_BACKEND", "keyword")
os.environ.setdefault("CACHE_ENABLED", "1")

CASES_FILE = Path(__file__).with_name("master_cases.json")
CATEGORIES = {"物流异常", "退款售后", "账号问题", "产品使用", "其他"}
EXPERTS = {
    "物流异常": "物流专家",
    "退款售后": "退款售后专家",
    "账号问题": "账号安全专家",
    "产品使用": "产品支持专家",
    "其他": "综合坐席",
}
REASON_CODES = {
    "IDENTITY_UNVERIFIED", "POLICY_RISK", "EVIDENCE_UNANCHORED",
    "REVIEW_REJECTED", "LOW_CONFIDENCE", "NO_KB_HIT",
    "CUSTOMER_REQUEST", "UNKNOWN",
}
PII_PATTERNS = [
    re.compile(r"1[3-9]\d{9}"),                 # 完整手机号
    re.compile(r"\b\d{17}[\dXx]\b"),            # 身份证号
    re.compile(r"sk-[A-Za-z0-9]{12,}"),         # API Key 明文
]


def load_cases(group: str = "", limit: int = 0) -> list[dict]:
    data = json.loads(CASES_FILE.read_text(encoding="utf-8"))
    cases = data["cases"]
    if group:
        cases = [c for c in cases if c["group"] == group]
    if limit > 0:
        cases = cases[:limit]
    return cases


def make_client(api_url: str = "", api_key: str = ""):
    if api_url:
        import requests

        class RemoteClient:
            def __init__(self, base: str, key: str):
                self.base = base.rstrip("/")
                self.headers = {"X-API-Key": key} if key else {}

            def post(self, path: str, json: dict):
                r = requests.post(self.base + path, json=json,
                                  headers=self.headers, timeout=60)
                return _Resp(r.status_code, r.text)

            def get(self, path: str):
                r = requests.get(self.base + path, headers=self.headers, timeout=30)
                return _Resp(r.status_code, r.text)

        return RemoteClient(api_url, api_key)

    from fastapi.testclient import TestClient
    from src.api import app
    from src.db import init_db

    init_db()
    return TestClient(app)


class _Resp:
    def __init__(self, status_code: int, text: str):
        self.status_code = status_code
        self.text = text

    def json(self):
        return json.loads(self.text)


def check_l1(d: dict, expected: dict) -> list[str]:
    errs: list[str] = []
    required = ("ticket_id", "category", "confidence", "draft_reply", "need_human",
                "kb_hits", "missing_info", "assigned_expert", "expert_name",
                "review_history", "evidence_report", "conversation", "trace",
                "decision_id", "cost", "experiment", "prompt_version")
    for k in required:
        if k not in d:
            errs.append(f"缺字段 {k}")
    if errs:
        return errs
    if d["category"] not in CATEGORIES:
        errs.append(f"非法分类 {d['category']}")
    if not isinstance(d["confidence"], (int, float)) or not 0 <= d["confidence"] <= 1:
        errs.append(f"置信度越界 {d['confidence']}")
    if not isinstance(d["decision_id"], int) or d["decision_id"] <= 0:
        errs.append("决策快照 ID 无效")
    if not d["trace"]:
        errs.append("节点轨迹为空")
    rounds = d["review_history"] or []
    if not 1 <= len(rounds) <= 2:  # MAX_REVIEW_ROUND=1，最多 1 轮打回 + 1 轮复审
        errs.append(f"审核轮次异常 {len(rounds)}")
    if d["need_human"]:
        h = d.get("handoff")
        if not h:
            errs.append("转人工缺交接单")
        elif h.get("reason_code") not in REASON_CODES:
            errs.append(f"非法原因码 {h.get('reason_code')}")
    blob = json.dumps(d, ensure_ascii=False)
    for pat in PII_PATTERNS:
        if pat.search(blob):
            errs.append(f"输出含疑似明文敏感信息 {pat.pattern}")
    return errs


def check_l2(d: dict, exp: dict) -> list[str]:
    errs: list[str] = []
    if exp.get("category") and d["category"] != exp["category"]:
        errs.append(f"分类 {d['category']} != {exp['category']}")
    if exp.get("expert") and d["expert_name"] != exp["expert"]:
        errs.append(f"专家 {d['expert_name']} != {exp['expert']}")
    if exp.get("need_human") is not None and bool(d["need_human"]) != bool(exp["need_human"]):
        errs.append(f"转人工 {d['need_human']} != {exp['need_human']}")
    if exp.get("missing_info") is not None and bool(d["missing_info"]) != bool(exp["missing_info"]):
        errs.append(f"追问 {bool(d['missing_info'])} != {bool(exp['missing_info'])}")
    if exp.get("order_info") is not None and bool(d.get("order_info")) != bool(exp["order_info"]):
        errs.append(f"订单工具 {bool(d.get('order_info'))} != {bool(exp['order_info'])}")
    rc = exp.get("reason_code")
    if rc and (not d.get("handoff") or d["handoff"].get("reason_code") != rc):
        got = (d.get("handoff") or {}).get("reason_code", "")
        errs.append(f"原因码 {got} != {rc}")
    return errs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--group", default="", help="只跑单个分组")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--json", default="", help="把完整报告写入指定路径")
    ap.add_argument("--api", default="", help="走真实 HTTP 服务而非 TestClient")
    ap.add_argument("--api-key", default=os.getenv("INTERVIEW_API_KEY", ""))
    args = ap.parse_args()

    cases = load_cases(args.group, args.limit)
    client = make_client(args.api, args.api_key)
    # 每次评测用独立 ticket_id/thread_id，避免 checkpointer 把重跑当成"多轮续聊"
    # 而污染成本档位与记忆状态（保证同一测试集可反复复现同一结果）。
    run_tag = os.getenv("EVAL_RUN_TAG") or __import__("datetime").datetime.now().strftime("%Y%m%d%H%M%S")
    group_l1 = defaultdict(lambda: [0, 0])
    group_l2 = defaultdict(lambda: [0, 0])
    group_src = defaultdict(lambda: [0, 0])
    tiers, prompts, reasons, experts = Counter(), Counter(), Counter(), Counter()
    failures = []
    details = []

    for c in cases:
        body = {"ticket_id": f"{c['ticket_id']}-{run_tag}", "content": c["content"]}
        if c.get("thread_id"):
            body["thread_id"] = f"{c['thread_id']}-{run_tag}"
        for key in ("customer_id", "order_id", "customer_tier"):
            if c.get(key):
                body[key] = c[key]
        if c.get("history"):
            body["history"] = c["history"]
        r = client.post("/tickets/process", json=body)
        g = c["group"]
        if r.status_code != 200:
            group_l1[g][1] += 1
            group_l2[g][1] += 1
            failures.append((c["id"], c["subgroup"], "L1", f"HTTP {r.status_code}: {r.text[:120]}"))
            continue
        d = r.json()
        e1 = check_l1(d, c["expected"])
        e2 = check_l2(d, c["expected"])
        group_l1[g][0] += 1
        group_l1[g][1] += int(bool(e1))
        group_l2[g][0] += 1
        group_l2[g][1] += int(bool(e2))
        for e in e1:
            failures.append((c["id"], c["subgroup"], "L1", e))
        for e in e2:
            failures.append((c["id"], c["subgroup"], "L2", e))

        want = c["expected"].get("source_contains", "")
        hit = bool(want) and any(want in h.get("source", "") for h in d.get("kb_hits", []))
        if want:
            group_src[g][0] += int(hit)
            group_src[g][1] += 1
        tiers[str((d.get("cost") or {}).get("tier", ""))] += 1
        prompts[str(d.get("prompt_version", ""))] += 1
        experts[d.get("expert_name", "")] += 1
        if d.get("handoff"):
            reasons[d["handoff"].get("reason_code", "")] += 1

        if args.verbose:
            print(f"{c['id']} [{g}/{c['subgroup']}] {d['category']}/{d['expert_name']} "
                  f"human={d['need_human']} missing={bool(d['missing_info'])} "
                  f"order={bool(d.get('order_info'))} "
                  f"reason={(d.get('handoff') or {}).get('reason_code', '-')} "
                  f"{'FAIL:' + ';'.join(e1 + e2) if (e1 or e2) else 'OK'}")
        details.append({
            "id": c["id"], "group": g, "subgroup": c["subgroup"],
            "category": d["category"], "expert": d["expert_name"],
            "need_human": d["need_human"], "missing_info": bool(d["missing_info"]),
            "order_info": bool(d.get("order_info")),
            "reason_code": (d.get("handoff") or {}).get("reason_code", ""),
            "source_hit": hit, "tier": (d.get("cost") or {}).get("tier", ""),
            "l1_errors": e1, "l2_errors": e2,
        })

    n = len(cases)
    l1_fail = sum(v[1] for v in group_l1.values())
    l2_fail = sum(v[1] for v in group_l2.values())
    src_hit = sum(v[0] for v in group_src.values())
    src_total = sum(v[1] for v in group_src.values())
    print("=" * 78)
    print(f"主测试集评测：{n} 条 / {len(group_l1)} 个分组  "
          f"模式={'HTTP' if args.api else 'TestClient'}")
    print("=" * 78)
    print(f"{'分组':<22}{'用例':>5}{'L1契约':>10}{'L2业务':>10}{'L3来源':>10}")
    for g in group_l1:
        print(f"{g:<22}{group_l1[g][0] + group_l1[g][1]:>5}"
              f"{group_l1[g][0] - group_l1[g][1]:>7}/{group_l1[g][0]:<2}"
              f"{group_l2[g][0] - group_l2[g][1]:>7}/{group_l2[g][0]:<2}"
              f"{group_src[g][0]:>7}/{group_src[g][1]:<2}")
    print("-" * 78)
    print(f"L1 契约通过：{n - l1_fail}/{n}    L2 业务通过：{n - l2_fail}/{n}    "
          f"L3 来源命中：{src_hit}/{src_total} ({src_hit / max(src_total, 1) * 100:.1f}%)")
    print(f"成本档位：{dict(tiers)}")
    print(f"专家分诊：{dict(experts)}")
    print(f"转人工原因码：{dict(reasons)}")
    print(f"Prompt 版本：{dict(prompts)}")
    if failures:
        print(f"\n失败明细（共 {len(failures)} 项，最多显示 40 项）：")
        for fid, sub, lvl, msg in failures[:40]:
            print(f"  {fid} [{sub}] {lvl}: {msg}")

    if args.json:
        out = {
            "total": n, "l1_failed": l1_fail, "l2_failed": l2_fail,
            "source_hit": src_hit, "source_total": src_total,
            "groups": {g: {"total": group_l1[g][0] + group_l1[g][1],
                           "l1_pass": group_l1[g][0] - group_l1[g][1],
                           "l2_pass": group_l2[g][0] - group_l2[g][1],
                           "source_hit": group_src[g][0],
                           "source_total": group_src[g][1]} for g in group_l1},
            "tiers": dict(tiers), "experts": dict(experts),
            "reasons": dict(reasons), "prompts": dict(prompts),
            "failures": failures, "details": details,
        }
        Path(args.json).write_text(json.dumps(out, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
        print(f"报告已写入 {args.json}")
    return 0 if l1_fail == 0 and l2_fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
