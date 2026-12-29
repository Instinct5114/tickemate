"""Streamlit 控制台：给演示和自测用的操作界面。

定位：它是"人看Agent在干什么"的窗口，不含业务逻辑，全部数据都走 API。
这样即使以后换成 Web 前端 / 企业微信，后端一行都不用改。

运行：streamlit run ui/app.py
"""
from __future__ import annotations

import os

import requests
import streamlit as st

API_BASE = os.getenv("API_BASE", "http://127.0.0.1:8000")


def _source_label(source: str) -> str:
    """把 账号问题.md#收不到验证码 这类内部来源标识转成可读名称。"""
    name, _, section = str(source or "").partition("#")
    name = name.strip()
    for suffix in (".md", ".markdown", ".txt", ".json"):
        if name.lower().endswith(suffix):
            name = name[: -len(suffix)]
            break
    section = section.strip()
    return f"{name} · {section}" if name and section else (name or section or "知识库")

st.set_page_config(page_title="Tickemate 工单 Agent", layout="wide")
st.title("Tickemate · 智能工单处理 Agent")
st.caption("分类 → 检索 → 自主工具调用 → 草稿 → 置信度不足转人工")

with st.sidebar:
    st.subheader("运行参数")
    st.code(f"API：{API_BASE}", language="text")
    # 凭据只留在服务端环境变量（与 api 同一内网），页面不提供 API Key 输入框。
    # X-API-Key 由本服务在服务端代持并调内部 api；浏览器永远看不到明文密钥。
    _server_key = (os.getenv("DEMO_API_KEY") or os.getenv("API_KEYS") or "").split(",")[0].strip()
    auth_headers = {"X-API-Key": _server_key} if _server_key else {}
    st.caption("鉴权：服务端凭据代持（前端零密钥）")
    try:
        h = requests.get(f"{API_BASE}/health", timeout=3).json()
        st.success(f"服务在线 · 模型 {h.get('model')} · 工具 {h.get('tools')} 个")
    except Exception:  # noqa: BLE001
        st.error("后端未启动：uvicorn src.api:app --reload")
        st.stop()

    ticket_id = st.text_input("工单号", value="T-201")
    order_id = st.text_input("订单号（可空）", value="")
    customer_id = st.text_input("客户号（可空）", value="")
    st.divider()
    if st.button("查看工单分布"):
        st.json(requests.get(f"{API_BASE}/tickets/stats", headers=auth_headers,
                             timeout=5).json())

content = st.text_area(
    "客户原始描述",
    value="我的快递三天没动了，单号 A1002，到底什么时候能到？",
    height=100,
)

if st.button("提交处理", type="primary"):
    with st.spinner("Agent 处理中…"):
        try:
            resp = requests.post(
                f"{API_BASE}/tickets/process",
                json={"ticket_id": ticket_id, "content": content,
                      "customer_id": customer_id or None, "order_id": order_id or None},
                headers=auth_headers,
                timeout=60,
            )
            resp.raise_for_status()
            out = resp.json()
        except Exception as e:  # noqa: BLE001
            st.error(f"调用失败：{e}")
            st.stop()

    st.session_state["last"] = out

    col1, col2, col3, col4 = st.columns(4)
    col1.metric("分类", out["category"] or "-")
    col2.metric("派单专家", out.get("expert_name") or "-")
    col3.metric("置信度", f"{out['confidence']:.2f}")
    col4.metric("是否转人工", "是" if out["need_human"] else "否")

    rounds = out.get("review_history") or []
    if rounds:
        st.caption("审核 Agent：" + " → ".join(
            f"第{r['round']}轮 {'通过' if r['passed'] else '打回'}"
            for r in rounds))
        for r in rounds:
            if r["issues"]:
                st.warning(f"第{r['round']}轮问题：" + "；".join(r["issues"]))

    with st.expander("节点轨迹", expanded=True):
        for t in out["trace"]:
            st.text(t)

    with st.expander("命中的知识库片段"):
        if out["kb_hits"]:
            for h in out["kb_hits"]:
                st.text(f"{_source_label(h['source'])}（相关度 {h['score']}）")
                st.text(h["text"][:300])
        else:
            st.warning("无命中，这是转人工的主要触发条件之一")

    if out["order_info"]:
        with st.expander("📦 订单信息"):
            st.json(out["order_info"])

    st.subheader("回复草稿")
    st.text_area("Agent 输出", value=out["draft_reply"], height=140, key="draft")

if out := st.session_state.get("last"):
    st.divider()
    st.subheader("人工复核")
    human = st.text_area("你的修改（提交后写入反馈表，可作为后续 few-shot）",
                         value=out["draft_reply"], height=120)
    if st.button("提交反馈"):
        r = requests.post(f"{API_BASE}/feedback",
                          params={"ticket_id": out["ticket_id"],
                                  "ai_draft": out["draft_reply"],
                                  "human_reply": human,
                                  "category": out["category"]},
                          headers=auth_headers, timeout=10).json()
        st.success(f"已保存，feedback_id={r['feedback_id']}")

    if out["need_human"] and out["handoff"]:
        st.info(
            f"转人工：{out['handoff']['reason']} ｜ 队列 {out['handoff']['queue']} ｜ "
            f"SLA {out['handoff']['sla']}\n\n"
            f"建议开场话术：{out['handoff']['suggested_opening']}"
        )
