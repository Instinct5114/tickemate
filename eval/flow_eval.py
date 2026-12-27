"""企业级治理链路评测器（eval/governance_flows.json，10 项能力 / 37 条 API 契约用例）。

与 master_eval.py 的分工：
- master_eval.py 测「工单业务主链路」的 154 条分层用例；
- 本脚本测「治理与运维闭环」的 10 项企业级能力，按序执行并注入依赖 ID。

用法：
    USE_LLM=0 EMBEDDING_BACKEND=keyword python eval/flow_eval.py
    python eval/flow_eval.py --json eval/latest_flow_report.json
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("AUTH_ENABLED", "0")
os.environ.setdefault("RATE_LIMIT_ENABLED", "0")
os.environ.setdefault("USE_LLM", "0")
os.environ.setdefault("EMBEDDING_BACKEND", "keyword")

FLOWS_FILE = Path(__file__).with_name("governance_flows.json")
PLACEHOLDER = re.compile(r"\$\{([A-Z_]+)\}")


def dig(obj, path: str):
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit():
            idx = int(part)
            cur = cur[idx] if idx < len(cur) else None
        else:
            return None
    return cur


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    from fastapi.testclient import TestClient
    from src.api import app
    from src.db import init_db

    init_db()
    client = TestClient(app)
    # 测试隔离：清理历次演示留下的 v_demo_* 激活版本，保证主测试集始终看到 builtin
    from src.prompt_registry import active_versions, archive_version

    def _cleanup_demo_prompts() -> None:
        for name, row in list(active_versions().items()):
            ver = str(row.get("version") or "")
            if ver.startswith("v_demo_"):
                archive_version(name, ver, actor="interview_cleanup")

    _cleanup_demo_prompts()
    data = json.loads(FLOWS_FILE.read_text(encoding="utf-8"))
    tag = datetime.datetime.now().strftime("%H%M%S")
    ctx = {
        "RUN_TAG": tag,
        "EXP": f"demo_{tag}",
        "PV": f"v_demo_{tag}",
    }
    by_cap = defaultdict(lambda: [0, 0])
    failures = []
    details = []

    for c in data["cases"]:
        def subst(v):
            if isinstance(v, str):
                return PLACEHOLDER.sub(lambda m: str(ctx.get(m.group(1), m.group(0))), v)
            if isinstance(v, dict):
                return {k: subst(x) for k, x in v.items()}
            if isinstance(v, list):
                return [subst(x) for x in v]
            return v

        method = c["method"]
        path = subst(c["path"])
        raw = subst(c.get("json"))
        # FastAPI 的简单标量参数在 query，Pydantic 模型在 body；测试集用 as 显式声明
        body = raw if c.get("as") == "body" else None
        params = subst(c.get("params")) or {}
        if c.get("as") != "body" and isinstance(raw, dict):
            params = {**params, **raw}
        try:
            if method == "GET":
                r = client.get(path, params=params)
            elif method == "POST":
                r = client.post(path, json=body, params=params)
            elif method == "PATCH":
                r = client.patch(path, json=body, params=params)
            elif method == "DELETE":
                r = client.delete(path, params=params)
            else:
                raise ValueError(f"未知方法 {method}")
        except Exception as exc:  # noqa: BLE001
            errs = [f"请求异常：{exc}"]
            resp = None
        else:
            resp = None
            if r.status_code < 400 and "application/json" in r.headers.get("content-type", ""):
                resp = r.json()
            errs = []
            a = c.get("assert", {})
            if r.status_code != a.get("status", 200):
                errs.append(f"HTTP {r.status_code} != {a.get('status', 200)}: {r.text[:160]}")
            if isinstance(resp, dict):
                for k, want in a.get("json", {}).items():
                    got = dig(resp, k)
                    if got != want:
                        errs.append(f"字段 {k}={got!r} != {want!r}")
                for k in a.get("json_path", []):
                    if dig(resp, k) is None:
                        errs.append(f"缺字段 {k}")
            elif a.get("json") or a.get("json_path"):
                errs.append("响应不是 JSON 对象")
            if a.get("contains") and a["contains"] not in r.text:
                errs.append(f"响应不含 {a['contains']!r}")
            if not errs:
                for key, src in c.get("capture", {}).items():
                    val = dig(resp, src) if isinstance(resp, dict) else None
                    if val is None and key == "QUEUE_ID" and isinstance(resp, dict):
                        items = resp.get("items") or resp.get("queue") or []
                        if items:
                            val = items[0].get("id") or items[0].get("queue_id")
                    if val is not None:
                        ctx[key] = val
                    elif key != "QUEUE_ID":
                        errs.append(f"capture 失败：{key} <- {src}")

        cap = c["capability"]
        by_cap[cap][0] += 1
        by_cap[cap][1] += int(bool(errs))
        failures.extend((c["id"], c["title"], e) for e in errs)
        if args.verbose or errs:
            print(f"{c['id']} [{cap}] {c['title']} -> "
                  + ("OK" if not errs else "FAIL: " + "; ".join(errs)))
        details.append({"id": c["id"], "capability": cap, "title": c["title"],
                        "method": method, "path": path, "errors": errs})

    _cleanup_demo_prompts()

    total = len(data["cases"])
    failed = sum(v[1] for v in by_cap.values())
    print("=" * 78)
    print(f"治理链路评测：{total - failed}/{total} 通过，覆盖 {len(by_cap)} 项能力")
    print("=" * 78)
    for cap, (n, f) in by_cap.items():
        print(f"  {cap:<20} {n - f:>2}/{n:<2} {'OK' if f == 0 else 'FAIL'}")
    if failures:
        print("\n失败明细：")
        for fid, title, e in failures:
            print(f"  {fid} {title}: {e}")
    if args.json:
        Path(args.json).write_text(json.dumps({
            "total": total, "failed": failed,
            "capabilities": {k: {"total": v[0], "passed": v[0] - v[1]}
                             for k, v in by_cap.items()},
            "failures": failures, "details": details,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"报告已写入 {args.json}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
