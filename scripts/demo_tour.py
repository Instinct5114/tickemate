"""一键跑完整个 Agent 的演示脚本。

用途：面试现场或自测时，不需要手点页面，一条命令就能看到
「自动处理 / 追问补全 / 转人工 / 多轮记忆 / 审核打回 / 缓存 / 脱敏 / 指标」
这八件事各自真实发生。

用法：
    python3.11 -m scripts.demo_tour              # 全量（会调用模型，产生费用）
    python3.11 -m scripts.demo_tour --no-llm     # 纯离线（不花钱，链路完整）

设计说明：
- 走 HTTP（TestClient）而不是直接调 run_ticket：演示的应该是**真实接口**，
  这样鉴权、限流、缓存、序列化都在链路上，跟线上一致。
- 每幕只断言"该发生的确实发生了"，不做脆弱的文本匹配：草稿措辞由模型决定，
  拿它做断言的话一次 prompt 微调就要改测试。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

# 必须在导入 src.* 之前设环境变量：settings 是模块级单例，导入时就固化了。
os.environ.setdefault("EMBEDDING_BACKEND", "keyword")
# 演示脚本会连发二十几条请求，默认 30 QPM 会被自己限流挡住
os.environ.setdefault("RATE_LIMIT_ENABLED", "0")


def _banner(title: str, note: str = "") -> None:
    print("\n" + "=" * 74)
    print(f"  {title}")
    if note:
        print(f"  {note}")
    print("=" * 74)


def _row(label: str, value) -> None:
    print(f"  {label:<12}{value}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-llm", action="store_true", help="强制离线模式（不调模型）")
    args = ap.parse_args()

    if args.no_llm:
        os.environ["USE_LLM"] = "0"

    from fastapi.testclient import TestClient

    from src.api import app
    from src.db import init_db

    init_db()
    client = TestClient(app)

    from src.config import settings
    print(f"\n模式：USE_LLM={settings.use_llm}  "
          f"检索={settings.embedding_backend}  模型={settings.model}")

    def process(tid, text, cid=None, oid=None, history=None, thread=None):
        body = {"ticket_id": tid, "content": text}
        if cid:
            body["customer_id"] = cid
        if oid:
            body["order_id"] = oid
        if history:
            body["history"] = history
        if thread:
            body["thread_id"] = thread
        r = client.post("/tickets/process", json=body)
        r.raise_for_status()
        return r.json()

    def show(d, text, expect=""):
        print(f"\n  工单：{text}")
        _row("派单专家", d.get("expert_name", "-"))
        _row("分类", f"{d['category']}  置信度 {d['confidence']}")
        _row("知识库命中", f"{len(d['kb_hits'])} 条")
        _row("工具结果", "有订单信息" if d.get("order_info") else "无")
        _row("审核轮次", len(d.get("review_history") or []))
        _row("结论", "→ 转人工" if d["need_human"] else "→ 自动处理")
        if expect:
            _row("预期", expect)
        draft = (d.get("draft_reply") or "").replace("\n", " ")
        print(f"  草稿：{draft[:150]}{'…' if len(draft) > 150 else ''}")

    # ---------------------------------------------------------------- 第一幕
    _banner("第一幕 · 自动处理（信息齐全，有知识库依据，直接出稿）",
            "三条分别派给物流 / 退款 / 账号专家，验证分诊 Supervisor 真的在派单")

    cases = [
        ("D1", "我的快递三天没动了，单号 A1002，到底什么时候能到", "C002", "A1002", "物流专家"),
        ("D2", "退款一般多久能到账", None, None, "退款专家"),
        ("D3", "登录不上，密码是对的，验证码也收不到", "C003", None, "账号专家"),
    ]
    for tid, text, cid, oid, want in cases:
        d = process(tid, text, cid, oid)
        show(d, text, f"期望派给{want}")
        assert d["expert_name"], "派单不能为空"

    # ---------------------------------------------------------------- 第二幕
    _banner("第二幕 · 追问补全（信息不足，Agent 不该硬答）",
            "没给订单号，正确行为是先问清楚，而不是编一个物流状态")

    d = process("D4", "我的快递一直没动静", "C002")
    show(d, "我的快递一直没动静（未给订单号）", "应列缺失信息 / 追问")
    print(f"  缺失信息：{d.get('missing_info')}")

    # ---------------------------------------------------------------- 第三幕
    _banner("第三幕 · 转人工（不该 AI 独自决定的三类场景）",
            "无意义输入 / 情绪投诉 / 知识库没覆盖 —— 宁可不答也不编")

    for tid, text, why in [
        ("D5", "asdfghjkl qwerty", "无意义输入"),
        ("D6", "我要投诉你们客服，态度太差了，必须给我个说法", "情绪投诉，需人工安抚"),
        ("D7", "你们能不能帮我把货直接送到我朋友家然后改开发票给公司", "跨流程复合诉求：应追问缺失信息或转人工，不能直接承诺"),
    ]:
        d = process(tid, text)
        show(d, text, why)

    # ---------------------------------------------------------------- 第四幕
    _banner("第四幕 · 多轮记忆（同一 thread_id 接着聊）",
            "第一轮缺订单号，第二轮补上；第二轮的回答必须用上第一轮的上下文")

    t1 = process("D8", "我的快递卡住了", "C002", thread="DEMO-THREAD-1")
    print(f"\n  第 1 轮：我的快递卡住了")
    print(f"    缺失信息：{t1.get('missing_info')}  草稿：{(t1.get('draft_reply') or '')[:90]}")
    hist = [{"role": "user", "content": "我的快递卡住了"},
            {"role": "assistant", "content": t1.get("draft_reply") or ""}]
    t2 = process("D8", "单号是 A1002，你直接帮我查", "C002", "A1002",
                 history=hist, thread="DEMO-THREAD-1")
    print(f"\n  第 2 轮：单号是 A1002，你直接帮我查")
    print(f"    识别到订单：{bool(t2.get('order_info'))}  "
          f"草稿：{(t2.get('draft_reply') or '')[:120]}")
    print(f"    对话轮次：{len(t2.get('conversation') or [])} 条")

    # ---------------------------------------------------------------- 第五幕
    _banner("第五幕 · 审核 Agent 打回重写（生成与审核分离）",
            "看 review_history：每轮谁判的、判了什么、有没有被打回")

    # 两条工单对比着看才有意义：
    #   一条是"答得对就放行"（审核不是见草稿就挑刺）；
    #   一条是"越界承诺必须拦"（AI 无权答应的赔付，两轮都过不了就转人工）。
    for tid, text, cust, oid, note in [
        ("D9", "退款要几天到账，能不能加急", "C002", "A1002", "规范内答复，正常应首轮通过"),
        ("D9B", "我这个是不是能赔 500？", "C007", "A1008", "越界赔付，守住边界就过、越界就被打回"),
    ]:
        d = process(tid, text, cust, oid)
        print(f"\n  工单：{text}（{note}）")
        for r in d.get("review_history") or []:
            flag = "通过" if r["passed"] else "打回重写"
            print(f"    第 {r['round']} 轮 [{r.get('method')}] {flag}"
                  f"  问题={r.get('issues') or '无'}")
        _row("最终结论", "→ 转人工" if d["need_human"] else "→ 自动处理")
        print(f"  最终草稿：{(d.get('draft_reply') or '')[:150]}")
    print("\n  说明：审核结论是动态的——草稿合格就放行，越界就退回重写，"
          "\n        所以真实模型下打回不是每次都能碰上（这本身是对的）。")
    print("        想稳定复现「打回→重写→复审」这条回环，用桩模型跑测试：")
    print("        python3.11 -m pytest tests/test_multi_agent.py -k review -v")
    if not settings.use_llm:
        print("        （离线模式走规则质检：不合格直接转人工，不走重写回环）")

    # ---------------------------------------------------------------- 第六幕
    _banner("第六幕 · 缓存与 PII 脱敏",
            "同一句政策咨询问两次 → 第二次应命中缓存；手机号应被掩码")

    process("D10", "发票怎么开", None, None)
    d = process("D11", "发票怎么开", None, None)
    stats = client.get("/health").json()["cache"]
    _row("缓存统计", json.dumps(stats, ensure_ascii=False))
    if not settings.use_llm:
        # 离线模式草稿走模板拼接，成本为零，缓存没有意义——代码里就只在
        # LLM 分支读写缓存。这里必须说清楚，否则看到全 0 会误判"缓存坏了"。
        _row("说明", "离线模式不读写缓存（模板零成本），看命中率请设 USE_LLM=1")

    d = process("D12", "我手机号 13812345678，身份证 110101199001011234，帮我改收货地址", "C002")
    draft = d.get("draft_reply") or ""
    leaked = "13812345678" in draft or "110101199001011234" in draft
    _row("手机号是否泄露到草稿", "是（有问题）" if leaked else "否（已掩码）")

    # ---------------------------------------------------------------- 第七幕
    _banner("第七幕 · 运维面（可观测性）")

    h = client.get("/health").json()
    _row("检索实况", json.dumps(h["retrieval"], ensure_ascii=False))
    _row("降级计数", json.dumps(h["fallbacks"], ensure_ascii=False))
    m = client.get("/metrics").text
    key_lines = [ln for ln in m.splitlines()
                 if ln.startswith(("tickemate_tickets_total",
                                   "tickemate_review_verdict_total"))]
    print("  /metrics 关键指标：")
    for ln in key_lines[:8]:
        print(f"    {ln}")

    # ---------------------------------------------------------------- 收尾
    _banner("跑完了")
    print("  下一步可以做的事：")
    print("    1. 起服务看页面：python3.11 -m uvicorn src.api:app --port 8000")
    print("    2. 跑量化评测：  python3.11 eval/run_eval.py")
    print("                     python3.11 eval/retrieval_eval.py")
    print("    3. 看单工单轨迹：GET /trace/{ticket_id}")
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
