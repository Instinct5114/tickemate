"""LangGraph 图组装：多 Agent 编排（分诊 → 专家子图 → 审核 → 打回/转人工）。

为什么用图而不是一串 if-else：
1. 分支和回环是"Agent 自主决策"的骨架，写成图，"下一步去哪"是一等公民；
2. 图可以被可视化、被单测、被逐个节点替换，脚本不行；
3. checkpointer 直接给你多轮记忆和断点续跑，自己写要造一堆状态管理代码。

多 Agent 结构（角色分离，不是拆着玩）：
- **triage**（Supervisor）  ：只派单，不执行。判断"这是什么问题、该谁处理"
- **expert_\\***（专家子图） ：每个领域独立的子图，工具权限、岗位规范、知识域各不相同
- **review**（Critic）       ：独立审核，判不合格能**打回专家重写**（有回环、有收敛条件）

关键概念对照（面试常问，务必能讲）：
- State      ：全图唯一的数据载体，节点只读写自己关心的字段
- Node       ：一个函数，入 state，返回要更新的字段
- Edge       ：固定跳转
- 条件边      ：由一个函数返回"下一步去哪"，这就是"模型决定下一步"的落点
- 子图        ：可独立编译的专家单元，父子图共享同一份 State
- Checkpointer：把每次节点执行后的 state 存下来，支持多轮与恢复
"""
from __future__ import annotations

import atexit
import os
import re
from typing import Any

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from .config import settings
from .cost import summarize
from .experts import EXPERTS, build_specialist
from .logging_conf import log
from .metrics import inc as metric_inc
from .nodes import (
    clarify_node,
    classify_node,
    escalate_node,
    selfcheck_node,
)
from .pii import mask_pii
from .schema import ConversationTurn, Handoff, KbHit, TicketOut
from .textfmt import reply_similarity, to_plain_text
from .state import TicketState

_MAX_HISTORY = 12  # 只带最近 12 轮，避免 prompt 越滚越长

# 检索用的历史查询词上限。逐条查，不拼接：拼接会稀释 bigram 重合度，
# 把本来能命中的条款稀释到阈值以下。取最近 3 条客户发言够覆盖当前话题。
_MAX_HISTORY_TURNS = 3
_ACK_TOKENS = ("好的", "好", "谢谢", "感谢", "麻烦了", "辛苦了", "收到",
               "知道了", "明白了", "嗯", "ok", "OK", "可以", "行")


def _is_acknowledgement(text: str) -> bool:
    """识别"好的/谢谢/好的麻烦了"这类确认或致谢，不当作新咨询。"""
    s = re.sub(r"[。！!，,~\s呢啦呀吧哈哦]", "", to_plain_text(text))
    if not s or len(s) > 20:
        return False
    for tok in _ACK_TOKENS:
        s = s.replace(tok, "")
    return s == ""


# ------------------------------------------------------------------ 路由

def route_after_triage(state: dict) -> str:
    """分诊之后的去向：把工单派给对应领域的专家子图。

    Supervisor 的职责只有一件事——派单。它不写回复、不查工具，
    派完就退出。这是"编排"和"执行"分离的最小形态。
    """
    key = state.get("assigned_expert") or "general"
    return f"expert_{key}"


def route_after_review(state: dict) -> str:
    """审核之后的去向。这是整个多 Agent 结构最核心的决策点（有回环）。

    四种走向，顺序有意义：
    1. 不合格且**可修**（知识库有命中、置信度过线）→ 打回专家重写（回环）；
    2. 不合格且不可修（无命中/置信度低）→ 转人工（重写也救不回来，别白烧额度）；
    3. 合格但缺信息 → 追问客户；
    4. 合格且信息齐 → 结束，草稿可直发。

    "可修/不可修"的划分是防死循环的关键：只有审核挑出的**内容问题**
    才值得重写；知识库根本没覆盖的问题，重写 10 次也是编的。
    """
    spec = EXPERTS.get(state.get("assigned_expert") or "general")

    if state.get("need_human"):
        from .nodes import is_policy_risk
        if is_policy_risk(state):
            # 合规风险不是"写得不够好"，重写只会继续生成承诺话术，直接转人工
            return "escalate"
        fixable = bool(state.get("kb_hits")) and \
            state.get("confidence", 0.0) >= settings.confidence_threshold
        can_retry = state.get("review_round", 0) <= settings.max_review_round
        if fixable and can_retry:
            log("info", "审核打回，交回专家重写",
                expert=spec.key if spec else "general",
                round=state.get("review_round"), issues=state.get("review_issues"))
            return f"expert_{spec.key if spec else 'general'}"
        return "escalate"

    if state.get("missing_info") and state.get("retry_count", 0) < settings.max_retry:
        return "clarify"
    return END


# ------------------------------------------------------------------ 组装

def build_graph():
    """组装多 Agent 图：分诊 → 专家子图 → 审核 → (重写|追问|转人工|结束)。

    与单 Agent 版本的差别不是"多了几个节点"，而是多了三样东西：
    1. **编排层**（triage）：只决定派给谁，不参与执行；
    2. **角色隔离**（每个 expert_* 是独立子图，各有工具权限与岗位规范）；
    3. **回环**（review → expert_*）：审核能打回重写，且有收敛条件
       （max_review_round）防止无限循环。
    """
    g = StateGraph(TicketState)

    # 编排层
    g.add_node("triage", classify_node)

    # 专家层：每个专家是独立编译的子图，父子图共享同一份 TicketState
    for spec in EXPERTS.values():
        g.add_node(f"expert_{spec.key}", build_specialist(spec))

    # 审核层 + 终态
    g.add_node("review", selfcheck_node)
    g.add_node("escalate", escalate_node)
    g.add_node("clarify", clarify_node)

    g.add_edge(START, "triage")
    g.add_conditional_edges(
        "triage",
        route_after_triage,
        {f"expert_{s.key}": f"expert_{s.key}" for s in EXPERTS.values()},
    )

    for spec in EXPERTS.values():
        g.add_edge(f"expert_{spec.key}", "review")

    review_targets = {f"expert_{s.key}": f"expert_{s.key}" for s in EXPERTS.values()}
    review_targets.update({"escalate": "escalate", "clarify": "clarify", END: END})
    g.add_conditional_edges("review", route_after_review, review_targets)

    g.add_edge("escalate", END)
    g.add_edge("clarify", END)

    return g.compile(checkpointer=_checkpointer())


_ckpt_state: dict[str, Any] = {"backend": "uninitialized", "requested": "auto",
                               "degraded_reason": "", "cm": None}


def checkpointer_info() -> dict[str, str]:
    """给 /health 披露多轮记忆的真实后端，不虚报。"""
    return {k: _ckpt_state[k] for k in ("backend", "requested", "degraded_reason")}


def _checkpointer():
    """按存储后端选择多轮记忆：PG 用 PostgresSaver，否则 SQLite，再退回内存。

    CHECKPOINTER=auto|postgres|sqlite|memory。auto 下跟随 DB_BACKEND，
    所以切到真实 PostgreSQL 时多轮记忆自动落到 checkpoint 表，跨进程共享。
    """
    req = os.getenv("CHECKPOINTER", "auto").lower()
    _ckpt_state.update(requested=req, degraded_reason="")
    if req == "memory":
        _ckpt_state["backend"] = "memory"
        return MemorySaver()

    from .storage import resolve_backend
    explicit_pg = req == "postgres"
    want_pg = explicit_pg or (req == "auto" and resolve_backend() == "postgres")
    if want_pg:
        if not settings.database_url:
            reason = "CHECKPOINTER=postgres 但缺 DATABASE_URL"
            _ckpt_state["degraded_reason"] = reason
            raise RuntimeError(
                "CHECKPOINTER=postgres 明确要求 PostgresSaver 跨实例多轮记忆，"
                "拒绝退回 SQLite；DATABASE_URL 未配置"
            )
        try:
            from langgraph.checkpoint.postgres import PostgresSaver

            cm = PostgresSaver.from_conn_string(settings.database_url)
            saver = cm.__enter__()
            saver.setup()  # 幂等建 checkpoint 表与迁移
            _ckpt_state.update(backend="postgres", cm=cm)

            def _close(cm=cm):
                try:
                    cm.__exit__(None, None, None)
                except Exception:  # noqa: BLE001
                    pass

            atexit.register(_close)
            return saver
        except Exception as e:  # noqa: BLE001
            reason = f"PostgresSaver 不可用（{e}）"
            _ckpt_state["degraded_reason"] = reason
            log("warning", reason, error=str(e))
            if explicit_pg:
                raise RuntimeError(
                    "CHECKPOINTER=postgres 明确要求 PostgresSaver 跨实例多轮记忆，"
                    f"拒绝退回 SQLite；{reason}（pip install -r requirements-prod.txt）"
                ) from e

    try:
        import sqlite3

        from langgraph.checkpoint.sqlite import SqliteSaver

        os.makedirs(os.path.dirname(os.path.abspath(settings.sqlite_path)), exist_ok=True)
        # from_conn_string() 在新版返回上下文管理器而非实例，直接传 conn 才兼容
        saver = SqliteSaver(sqlite3.connect(settings.sqlite_path, check_same_thread=False))
        _ckpt_state["backend"] = "sqlite"
        return saver
    except Exception as e:  # noqa: BLE001
        reason = f"SQLite checkpointer 不可用（{e}），降级内存（多轮不再跨进程）"
        log("warning", reason, error=str(e))
        _ckpt_state.update(backend="memory", degraded_reason=reason)
        return MemorySaver()


_graph = None


def get_graph():
    """图单例：编译一次，反复调用。"""
    global _graph
    if _graph is None:
        _graph = build_graph()
    return _graph


# ------------------------------------------------------------------ 对外入口

def _history_to_summary(history: list[dict]) -> str:
    """把对话历史压成一段可读摘要，注入分类/草稿 prompt。

    只取文本，不塞结构化 messages——分类节点用 with_structured_output，
    混入多轮 tool message 反而干扰它。摘要是"客户上一轮说了什么、Agent 怎么答的"
    的自然语言，让模型知道"这单之前聊过"。
    """
    turns = [h for h in history if h.get("content")]
    if not turns:
        return ""
    lines = []
    for h in turns[-_MAX_HISTORY:]:
        if h.get("role") == "user":
            who = "客户"
        elif h.get("speaker") == "human":
            who = "人工客服"
        else:
            who = "智能客服"
        lines.append(f"{who}：{h['content'][:160]}")
    return "「本单历史对话（当前为第 %d 轮）」\n%s" % (
        len(turns) // 2 + 1, "\n".join(lines)
    )


def run_ticket(
    ticket_id: str,
    content: str,
    customer_id: str | None = None,
    order_id: str | None = None,
    thread_id: str | None = None,
    history: list[dict] | None = None,
    customer_tier: str | None = None,
    ab_key: str | None = None,
    persist: bool = True,
    auto_enqueue: bool = True,
    rerun_hint: str = "",
) -> TicketOut:
    """处理一条工单，返回统一出参。

    多轮记忆的两种来源（优先用客户端显式传入）：
    1. history：客户端持久化的对话历史，跨服务重启也不丢，推荐；
    2. checkpointer：同 thread_id 上一次执行留下的 conversation，作为兜底。
    拿到历史后压成摘要注入 state，分类/草稿节点据此"接着上一轮聊"。

    persist=False 是"影子回放"模式：用于难例修复后的自动复测——按当时保存的
    上下文（原话、客户、订单、多轮历史）在新配置下重跑一遍，但不写决策快照、
    不写多轮记忆、不重新入人工队列、不向用户会话发消息。线上已发生的对话不可
    篡改，验证修复只能靠这种不产生用户可见影响的重放。

    auto_enqueue=False 供人工"退回重跑"使用：重跑后仍转人工时由原工单回到待接单，
    避免再生成一张重复待办。
    rerun_hint 是坐席退回时写的处理意见，拼进 history_summary 让模型据此重做。
    """
    sid = thread_id or ticket_id
    graph = get_graph()
    config = {"configurable": {"thread_id": sid}}

    # 0) PII 脱敏：手机号/身份证/银行卡/邮箱不进模型、不落 trace。
    #    在入口统一做，保证后续所有节点看到的都是脱敏文本。
    content = mask_pii(content)

    # 0.1) 身份归属校验：登录客户只能读取属于自己的订单，防止越权查询
    identity_verified = True
    identity_error = ""
    if customer_id and order_id:
        from .db import query_order
        row = query_order(order_id)
        owner = str((row or {}).get("customer_id") or "").strip().upper()
        if row and owner != customer_id.strip().upper():
            order_id = ""
            identity_verified = False
            identity_error = "订单与当前登录客户不匹配，已停止读取该订单信息"
            log("warning", "订单归属校验失败，已拒绝读取", customer_id=customer_id)
        elif not row:
            order_id = ""

    # 0.5) 灰度/A-B 分流（第⑧项）：按 ab_key（默认 ticket_id）稳定分桶。
    #      刻意不默认用 customer_id：它本身会触发第⑥项"涉及客户数据→standard"，
    #      若拿它当分流键，实验档位覆盖将永远无法生效；需要按客户稳定时显式传 ab_key。
    from . import experiment as exp_mod
    from . import prompt_registry as prompt_mod
    assignment = exp_mod.assign(ab_key or ticket_id)
    if assignment and persist:
        metric_inc("tickemate_experiment_assign_total", {
            "experiment": assignment["experiment"], "variant": assignment["variant"],
        })
    # 第⑨项：一次解析三个模板的生效正文；实验变体的 prompt_version 在此真正生效，
    # 不再只是写进 decisions 的标签。节点只读 state，不各自查库。
    prompt_bundle = prompt_mod.resolve_all((assignment or {}).get("prompt_version", ""))
    if persist:
        metric_inc("tickemate_prompt_version_applied_total",
                   {"prompt_version": prompt_bundle["prompt_version"]})

    # 1) 取历史：显式传入优先，否则从 checkpointer 恢复
    prior = history
    if prior is None:
        try:
            snap = graph.get_state(config)
            prior = (snap.values or {}).get("conversation", []) if snap else []
        except Exception as e:  # noqa: BLE001 - 取不到历史不该让本轮失败
            log("warning", "读取多轮历史失败，按单轮处理", error=str(e))
            prior = []
    prior = [h for h in (prior or []) if isinstance(h, dict) and h.get("content")][-_MAX_HISTORY:]
    prior = [{
        "role": h.get("role", "user"),
        "content": mask_pii(h["content"]),
        "speaker": "human" if h.get("speaker") == "human" else "ai",
    } for h in prior]
    last_reply = next(
        (h["content"] for h in reversed(prior) if h.get("role") == "assistant"), ""
    )
    summary = _history_to_summary(prior)
    if rerun_hint:
        hint = rerun_hint.strip()
        summary = (summary + "\n" if summary else "") + f"坐席退回意见（请据此重新处理）：{hint}"

    # 检索专用的历史查询词：只取**客户说过的每一句话，逐条保留**。
    # 多轮里本轮 utterance 常常只是"单号是 A1002"这种碎片，拿它单独去检索
    # 什么也召不回。但**也不能拼成一条**：关键词打分是"重合 bigram / query 总 bigram"，
    # 拼长会把分母拉大，把真命中的分数稀释到阈值以下
    # （实测"我的快递卡住了"得 0.5，拼上"单号是A1002，你直接帮我查"后变成 0 命中）。
    # 所以保留成列表，检索时各查一路再取最高分。
    # 不取客服回复：客服话术里全是"我们已收到并开始核实"，只会引入噪声。
    history_query = [
        h["content"][:120] for h in prior if h.get("role", "user") == "user"
    ][-_MAX_HISTORY_TURNS:]

    # 2) 本轮历史文化：历史 + 当前客户消息（尚未有回复）
    convo = [{"role": h.get("role", "user"), "content": h["content"],
              "speaker": h.get("speaker", "ai")} for h in prior]
    convo.append({"role": "user", "content": content})

    # 2.5) 人工接管态：会话已有未结人工工单时，AI 暂停自动答复，
    #      客户补充只同步给坐席，避免 AI 与人工争抢发言权、重复转人工。
    #      已结单（resolved）或 AI 重跑已解决（rerun_resolved）不算接管，
    #      此时用户发言按新咨询正常进入 AI 链路。
    if persist and auto_enqueue:
        from .human_loop import active_by_thread, append_customer_supplement
        takeover = active_by_thread(sid)
        if takeover:
            append_customer_supplement(int(takeover["id"]), content)
            from .db import query_customer
            return TicketOut(
                ticket_id=ticket_id,
                need_human=True,
                session_mode="human_takeover",
                customer_reply="当前由人工客服为您服务，您的补充已同步给坐席。",
                human_queue_id=int(takeover["id"]),
                customer_info=query_customer(customer_id) if customer_id else None,
                identity_verified=identity_verified,
                conversation=[ConversationTurn(**t) for t in convo],
            )

    # 2.6) 多轮确认/致谢承接：客户回"好的/谢谢"不是新咨询，
    #      避免离线分类把它判成 OTHER + 低置信度后误转人工、污染坐席队列。
    if persist and last_reply and _is_acknowledgement(content):
        ack = "好的，已收到您的回复。如有其他问题，随时告诉我。"
        if reply_similarity(ack, last_reply) >= 0.88:
            ack = "收到，祝您生活愉快，有需要随时找我。"
        full_ack = convo + [{"role": "assistant", "content": ack, "speaker": "ai"}]
        try:
            graph.update_state(config, {"conversation": full_ack[-_MAX_HISTORY:]})
        except Exception as e:  # noqa: BLE001
            log("warning", "确认消息写回失败", error=str(e))
        return TicketOut(
            ticket_id=ticket_id,
            customer_reply=ack,
            draft_reply=ack,
            need_human=False,
            session_mode="ai",
            identity_verified=identity_verified,
            conversation=[ConversationTurn(**t) for t in full_ack[-_MAX_HISTORY:]],
        )

    from .db import query_customer
    customer_info = query_customer(customer_id) if customer_id else None
    init_state: dict[str, Any] = {
        "ticket_id": ticket_id,
        "raw_text": content,
        "customer_id": customer_id or "",
        "order_id": order_id or "",
        "customer_info": customer_info,
        "identity_error": identity_error,
        "last_reply": last_reply,
        "retry_count": 0,
        "review_round": 0,
        "review_history": [],
        "trace": [],
        "conversation": convo,
        "history_summary": summary,
        "history_query": history_query,
        "customer_tier": customer_tier or "",
        "cost_usage": [],
        "routing_mode_override": (assignment or {}).get("tier_mode", ""),
        "experiment_name": (assignment or {}).get("experiment", ""),
        "variant": (assignment or {}).get("variant", ""),
        "prompt_versions": prompt_bundle,
    }
    result = graph.invoke(init_state, config=config)

    draft = to_plain_text(result.get("draft_reply", ""))
    trace = list(result.get("trace") or [])
    need_human = bool(result.get("need_human"))
    # 服务端重复硬校验：Prompt 里的"不要重复"是软约束，这里用确定性相似度兜底
    if not need_human and draft and last_reply and reply_similarity(draft, last_reply) >= 0.88:
        draft = "好的，已收到您的回复。如需继续处理或有其他问题，随时告诉我。"
        trace.append("重复拦截：草稿与上一轮回复高度相似，已改为简短承接")
    # 对客话术与内部草稿分离：转人工时用统一交接话术（含真实 SLA），
    # 内部草稿仍保留给坐席复盘、反馈改写幅度与难例池，不直接发给客户。
    customer_reply = draft
    if need_human:
        raw_handoff = result.get("handoff") or {}
        customer_reply = to_plain_text(
            raw_handoff.get("customer_message") or raw_handoff.get("suggested_opening") or ""
        ) or draft
    # 3) 把本轮对客回复写回 conversation 并落 checkpointer，
    #    下一次同 thread_id 调用即便不传 history 也能接续。
    full_convo = list(result.get("conversation") or convo)
    if customer_reply and (not full_convo or full_convo[-1].get("role") != "assistant"):
        full_convo.append({"role": "assistant", "content": customer_reply, "speaker": "ai"})
    full_convo = full_convo[-_MAX_HISTORY:]
    if persist:
        try:
            graph.update_state(config, {"conversation": full_convo})
        except Exception as e:  # noqa: BLE001 - 多轮持久化失败不影响本轮返回
            log("warning", "多轮对话写回失败，本轮结果仍返回", error=str(e))

    # 客户画像随单返回：客服坐席需要看到"这是谁"才能定处理策略，
    # 与订单信息同属坐席侧边栏的上下文，不属于 Agent 决策链路。
    if persist:
        metric_inc("tickemate_tickets_total", {
            "expert": result.get("assigned_expert", "unknown"),
            "need_human": str(bool(result.get("need_human"))).lower(),
        })
        from .metrics import record_ticket_outcome
        record_ticket_outcome(bool(result.get("need_human")))

    usage = [u for u in (result.get("cost_usage") or []) if isinstance(u, dict)]
    cost_tier = result.get("cost_tier") or ("standard" if usage else "rule")
    cost_reasons = list(result.get("cost_reasons") or [])
    cost_report = summarize(usage, tier=cost_tier, reasons=cost_reasons)
    if persist:
        metric_inc("tickemate_cost_route_total", {"tier": cost_tier})

    # 3.5) 决策快照：记录"这次 query 当时是怎么决策的"，供反馈归因与难例沉淀。
    #      这是评测闭环的地基——没有它，反馈只有草稿文本，无法归因到版本/检索/置信度。
    #      写入失败不影响主流程（save_decision 内部已吞异常）。
    decision_id = 0
    if persist:
        try:
            from .db import save_cost_events, save_decision
            decision_id = save_decision(
                ticket_id=ticket_id,
                query=content,
                category=result.get("category", ""),
                confidence=result.get("confidence", 0.0),
                assigned_expert=result.get("assigned_expert", ""),
                kb_sources=[h.get("source", "") for h in (result.get("kb_hits") or [])],
                draft_reply=draft,
                need_human=bool(result.get("need_human")),
                handoff_reason=(result.get("handoff") or {}).get("reason", ""),
                handoff_reason_code=(result.get("handoff") or {}).get("reason_code", ""),
                model=settings.model if settings.use_llm else "offline",
                git_sha=os.getenv("GIT_SHA", "dev"),
                prompt_version=prompt_bundle["prompt_version"],
                cost_tier=cost_tier,
                cost_tokens=cost_report["total_tokens"],
                cost_cny=cost_report["estimated_cost_cny"],
                experiment_name=(assignment or {}).get("experiment", ""),
                variant=(assignment or {}).get("variant", ""),
                customer_id=customer_id or "",
                order_id=order_id or "",
                history=prior,
            )
            save_cost_events(decision_id, ticket_id, cost_tier, cost_reasons, usage)
        except Exception:  # noqa: BLE001 - 埋点失败绝不影响工单返回
            pass

    # 3.6) 转人工自动入坐席队列（第④项）：与决策快照靠 decision_id 关联，
    #      结单时据此自动回流反馈/难例池。幂等、失败不影响工单返回。
    human_queue_id = 0
    if result.get("need_human") and persist and auto_enqueue:
        try:
            from .human_loop import enqueue
            h = result.get("handoff") or {}
            human_queue_id = int(enqueue(
                decision_id=decision_id,
                ticket_id=ticket_id,
                query=content,
                category=result.get("category", ""),
                reason_code=h.get("reason_code", ""),
                reason=h.get("reason", ""),
                evidence=h.get("evidence", ""),
                ai_draft=draft,
                sla_minutes=h.get("sla_minutes"),
            ) or 0)
        except Exception:  # noqa: BLE001
            pass

    def _plain(value):
        if isinstance(value, str):
            return to_plain_text(value)
        if isinstance(value, list):
            return [_plain(v) for v in value]
        return value

    display_hits = [
        KbHit(
            text=to_plain_text(h.get("text", "")),
            # 保留内部来源标识供评测与审计追溯；页面展示由前端 sourceLabel 转自然名称
            source=h.get("source", ""),
            score=h.get("score", 0.0),
        )
        for h in (result.get("kb_hits") or [])
    ]
    raw_handoff = result.get("handoff")
    clean_handoff = None
    if raw_handoff:
        clean_handoff = Handoff(**{
            k: _plain(v) if k in ("reason", "evidence", "suggested_opening",
                                  "customer_message", "sla", "queue")
            or k == "missing_info" else v
            for k, v in raw_handoff.items()
        })
    clean_history = []
    for item in (result.get("review_history") or []):
        row = dict(item)
        row["issues"] = [
            to_plain_text(str(i)) for i in (item.get("issues") or []) if str(i).strip()
        ]
        clean_history.append(row)

    return TicketOut(
        ticket_id=ticket_id,
        category=result.get("category", ""),
        confidence=result.get("confidence", 0.0),
        draft_reply=draft,
        customer_reply=customer_reply,
        need_human=need_human,
        session_mode="ai",
        identity_verified=identity_verified,
        handoff=clean_handoff,
        kb_hits=display_hits,
        order_info=result.get("order_info"),
        customer_info=customer_info,
        missing_info=[to_plain_text(str(m)) for m in (result.get("missing_info") or []) if str(m).strip()],
        assigned_expert=result.get("assigned_expert", ""),
        expert_name=result.get("expert_name", ""),
        review_history=clean_history,
        evidence_report=result.get("evidence_report", {}),
        conversation=[ConversationTurn(**t) for t in full_convo],
        trace=[to_plain_text(str(t)) for t in trace],
        decision_id=decision_id,
        human_queue_id=human_queue_id,
        cost=cost_report,
        experiment=assignment or {},
        prompt_version=prompt_bundle["prompt_version"],
    )


# ------------------------------------------------------------------ 命令行自测

DEMO_CASES = [
    ("T-101", "我的快递三天没动了，单号 A1002", None, "A1002"),
    ("T-102", "退款多久到账", None, None),
    ("T-103", "有个问题", None, None),
]


def main() -> None:
    from .db import init_db
    from .logging_conf import setup_logging

    setup_logging()
    init_db()
    print(f"模式：{'LLM' if settings.use_llm else '离线兜底'}  模型：{settings.model}\n")
    for tid, content, cid, oid in DEMO_CASES:
        out = run_ticket(tid, content, cid, oid)
        print("=" * 60)
        print(f"工单 {tid}：{content}")
        print(f"  分诊     ：{out.category} → {out.expert_name}")
        print(f"  置信度   ：{out.confidence}")
        print(f"  知识库   ：{len(out.kb_hits)} 条命中")
        print(f"  审核     ：{'打回 ' if out.need_human else '通过 '}"
              f"{len(out.review_history)} 轮")
        print(f"  转人工   ：{'是 → ' + out.handoff.reason if out.need_human else '否'}")
        print(f"  草稿     ：{out.draft_reply[:120]}")
        print(f"  轨迹     ：{' → '.join(out.trace)}")


if __name__ == "__main__":
    main()
