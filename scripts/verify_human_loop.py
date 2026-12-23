"""一键验证人工闭环（第④项）。

用法（先启动服务 scripts/dev_sync.bat start）：
    python scripts/verify_human_loop.py

跑完整链路：真实转人工 → 结构化原因码 → 自动入队 → 接单/备注/结单
→ 自动回流反馈与难例池 → 审计流水与 SLA 看板。跑完自动清理本脚本产生的记录。
"""
from __future__ import annotations

import sys

import requests

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
TID = "T-VERIFY-HUMAN"


def _get(path, **kwargs):
    r = requests.get(BASE + path, timeout=20, **kwargs)
    r.raise_for_status()
    return r.json()


def _post(path, **kwargs):
    r = requests.post(BASE + path, timeout=60, **kwargs)
    r.raise_for_status()
    return r.json()


def cleanup() -> None:
    """清掉本脚本写入的队项/反馈/难例/决策/轨迹，不污染生产库。"""
    from pathlib import Path
    db = Path(__file__).resolve().parents[1] / "data" / "ticket.db"
    if not db.exists():
        return
    import sqlite3
    conn = sqlite3.connect(str(db))
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='human_queue'"
        ).fetchone()
        if not has_table:
            return
        qids = [r[0] for r in conn.execute(
            "SELECT id FROM human_queue WHERE ticket_id=?", (TID,)).fetchall()]
        for qid in qids:
            conn.execute("DELETE FROM human_events WHERE queue_id=?", (qid,))
        for table in ("human_queue", "feedback", "hard_cases", "decisions", "tickets"):
            conn.execute(f"DELETE FROM {table} WHERE ticket_id=?", (TID,))
        try:
            conn.execute("DELETE FROM checkpoints WHERE thread_id=?", (TID,))
            conn.execute("DELETE FROM writes WHERE thread_id=?", (TID,))
        except Exception:
            pass
        conn.commit()
    finally:
        conn.close()


def main() -> int:
    print("=== 0) 检查服务版本 ===")
    health = _get("/health")
    ver = health.get("build", {}).get("version", "?")
    print(f"version={ver}  model={health.get('model')}")
    if ver < "0.17.0":
        print("❌ 服务代码还是旧版（缺 /human/* 接口）。请先 git pull 并热重载。")
        return 1

    try:
        print("\n=== 1) 原因码字典与分级 SLA ===")
        codes = _get("/human/reason-codes")["codes"]
        for k, v in codes.items():
            print(f"  {k:20s} {v['label']:12s} SLA={v['sla_minutes']} 分钟")

        print("\n=== 2) 触发真实转人工 ===")
        out = _post("/tickets/process", json={
            "ticket_id": TID,
            "content": "有个问题",
        })
        h = out.get("handoff") or {}
        assert out["need_human"], "该 query 应触发转人工"
        print(f"  decision_id={out['decision_id']}  分类={out['category']}")
        print(f"  reason_code={h.get('reason_code')}  reason={h.get('reason')}")
        print(f"  SLA={h.get('sla_minutes')} 分钟  依据={h.get('evidence')}")

        print("\n=== 3) 自动入坐席队列 ===")
        items = _get("/human/queue", params={"status": "pending"})["items"]
        item = next((i for i in items if i["ticket_id"] == TID and
                     i["decision_id"] == out["decision_id"]), None)
        assert item, "转人工后应自动入队"
        qid = item["id"]
        print(f"  queue_id={qid}  status={item['status']}  "
              f"wait={item['wait_minutes']}min  overdue={item['overdue']}")

        print("\n=== 4) 接单 → 备注 → 结单 ===")
        c = _post(f"/human/queue/{qid}/claim", params={"assignee": "坐席小李"})["item"]
        print(f"  ✓ 接单：{c['assignee']}  状态={c['status']}")
        c = _post(f"/human/queue/{qid}/note",
                  params={"note": "已核对客户身份与订单", "actor": "坐席小李"})["item"]
        print(f"  ✓ 备注：{c['note']}")
        c = _post(f"/human/queue/{qid}/resolve", params={
            "resolution": "您好，已由专人为核实处理，请补充订单号后我们立即跟进。",
            "actor": "坐席小李",
        })["item"]
        print(f"  ✓ 结单：status={c['status']}  feedback_id={c['feedback_id']}  "
              f"hard_case_id={c['hard_case_id']}  处理时长={c['handle_minutes']}min")
        assert c["feedback_id"] > 0, "结单应自动回流反馈"
        assert c["hard_case_id"] > 0, "大幅改写应自动沉淀难例"

        print("\n=== 5) 回流核对（第①项闭环）===")
        print("  反馈看板:", _get("/feedback/stats"))
        print("  难例池  :", _get("/hard-cases")["stats"])
        print("  人工看板:", _get("/human/stats"))

        print("\n=== 6) 审计流水 ===")
        detail = _get(f"/human/queue/{qid}")
        for ev in detail["events"]:
            print(f"  {ev['created_at']}  {ev['action']:8s}  by {ev['actor'] or '-':10s}  {ev['detail']}")
        assert [e["action"] for e in detail["events"]] == ["enqueue", "claim", "note", "resolve"]

        print("\n✅ 人工闭环全链路验证通过")
        return 0
    finally:
        print("\n=== 清理验证记录 ===")
        try:
            cleanup()
            print("✓ 已清理，未污染生产库")
        except Exception as exc:  # noqa: BLE001
            print(f"清理失败（不影响验证结论）: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
