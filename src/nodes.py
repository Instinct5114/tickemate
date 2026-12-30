"""图节点：每个节点只做一件事，只读写自己关心的 State 字段。

设计约定（很重要，改代码时别破坏）：
1. 节点是纯函数：入参 state，返回要更新的字段字典，不碰全局变量；
2. 节点内部不抛异常：出错就写进 state，交给路由去转人工；
3. USE_LLM=0 时每个节点都有离线兜底实现，保证没有 key 也能跑通全链路。

LLM 分支与离线兜底共用同一输入输出契约，切换 USE_LLM 不需要改图。
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from .cache import DRAFT_CACHE
from .config import get_llm, settings
from .cost import record_usage
from .cost_router import get_llm_for, model_for, resolve_route, stage_allowed


def _llm_for(tier: str, stage: str, temperature: float | None = None):
    """标准档走本模块 get_llm（保持单一构造入口与测试可 patch 性），便宜档才换模型。"""
    if model_for(tier, stage) == settings.model:
        return get_llm(temperature=temperature)
    return get_llm_for(tier, stage, temperature=temperature)
from .db import query_customer, query_order, recent_feedback, save_ticket
from .experts import EXPERTS, expert_for
from .evidence import hard_check
from .logging_conf import log, trace_event
from .metrics import inc as metric_inc
from .prompts import (
    build_classify_messages,
    draft_prompt,
    selfcheck_prompt,
)
from .prompt_registry import system_template
from .rag import kb_context_for_prompt, search_kb
from .schema import Category, ClassifyResult, KbHit, SelfCheckResult
from .textfmt import reply_similarity, to_plain_text
from .tools import ALL_TOOLS, escalate_to_human

# 没有检索价值的泛类目：拿它们去查知识库只会匹配到"其他商品"这类
# 偶然字面重合，把真正相关的条款挤出 top_k。
_NOISE_CATEGORIES = {"", "其他", "未知", "其它"}

# 补充检索路径（类别名 / 专家主题词）的最低分。
# 高于主检索的 0.12：补充路径是"锦上添花"，宁可少收，不能引入噪声。
_SECONDARY_MIN_SCORE = 0.25


# ------------------------------------------------------------------ 离线兜底：规则分类

RULES: list[tuple[str, list[str]]] = [
    ("物流异常", ["快递", "物流", "签收", "派送", "包裹", "单号", "转运", "破损", "地址"]),
    ("退款售后", ["退款", "退货", "换货", "运费", "到账", "售后", "无理由"]),
    ("账号问题", ["登录", "密码", "账号", "手机号", "注销", "验证码", "登不上"]),
    ("产品使用", ["导出", "导入", "打印", "打不开", "报错", "乱码", "功能"]),
]

# 各类别为了给出准确答复通常需要的信息
REQUIRED_INFO = {
    "物流异常": ["订单号"],
    "退款售后": ["订单号", "是否已签收"],
    "账号问题": ["注册手机号后四位"],
    "产品使用": ["具体操作步骤"],
}


def _rule_classify(content: str, has_order: bool = False) -> ClassifyResult:
    """离线分类：按关键词命中数打分，LLM 不可用时的兜底实现。

    has_order：订单号可能来自登录态/工单系统（state 里的 order_id），
    不只在文本里。之前只看文本，导致"订单明明已在系统里"仍追问订单号。
    """
    best, best_hits = Category.OTHER.value, 0
    for cat, words in RULES:
        hits = sum(1 for w in words if w in content)
        if hits > best_hits:
            best, best_hits = cat, hits
    if best_hits == 0:
        return ClassifyResult(category=Category.OTHER, confidence=0.3,
                              missing_info=["问题类型的具体描述"], reason="无关键词命中")
    confidence = min(0.5 + 0.15 * best_hits, 0.85)
    missing = [i for i in REQUIRED_INFO.get(best, [])
               if not (i == "订单号" and (has_order or _has_order_id(content)))]
    return ClassifyResult(category=Category(best), confidence=round(confidence, 2),
                          missing_info=missing, reason=f"命中 {best_hits} 个关键词")


def _has_order_id(text: str) -> bool:
    return bool(re.search(r"[Aa]\d{4}", text))


def _extract_json(text: str) -> dict:
    """从模型输出里抠出 JSON。模型偶尔会加 ```json 前缀或多余解释。"""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return {}
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return {}



# ------------------------------------------------------------------ 缓存判定

def _kb_fingerprint(state: dict) -> str:
    """知识库/工具结果的版本指纹，编进缓存 key。

    知识库改了、订单状态变了，指纹就不同 → 旧缓存自动失配。
    没有这一步，缓存会把过期政策继续发给客户。
    """
    hits = state.get("kb_hits", [])
    import hashlib
    # 正文也进指纹：只按 source:score 时，改了条款内容但检索分不变，
    # 纯政策咨询会继续命中旧草稿——这是上线级合规风险。
    raw = "|".join(
        f"{h.get('source')}:{h.get('score')}:"
        f"{hashlib.sha1(str(h.get('text') or '').encode('utf-8')).hexdigest()[:10]}"
        for h in hits
    )
    if not raw:
        return "nokb"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _info_core(item: str) -> str:
    """去掉括号里的解释性说明，只留主干的比较键。"""
    return re.sub(r"[（(][^)）]*[)）]", "", item).strip()


def _merge_required_info(missing: list[str], spec) -> list[str]:
    """按专家岗位规范补齐"必问项"。

    模型抽的 missing_info 回答的是"这句话缺什么"，专家规范定义的是
    "这个岗位必须核验什么"，两者不是一回事。实测账号工单模型只问
    "手机号 + 问题发生时间"，而账号规范要求做身份核验——不补就会出现
    "没核验身份就直接处置账号"的合规漏洞。

    两个约束：
    1. 只在**已经进入追问流程**时补（missing 非空）。客户问"退款多久到账"
       是纯咨询，不能因为退款单通常需要订单号就反过来追客户要单号；
    2. 已问过的不再重复问（精确去重）。措辞不同但意思相同的（"手机号"
       vs "注册手机号后四位"）是刻意保留的：一个是排查短信，一个是核验身份。
    """
    out = list(missing)
    if not out:
        return out
    # 去重按"去掉括号注释后的主干"比：模型可能输出"注册手机号后四位"，
    # 规范里写的是"注册手机号后四位（身份核验）"，按字面比会重复问一遍
    # （实测 EVAL-024 就出现了两项同时列给客户）。
    cores = {_info_core(x) for x in out}
    for item in spec.required_info:
        core = _info_core(item)
        if core not in cores:
            out.append(item)
            cores.add(core)
    return out


def _cacheable(state: dict) -> bool:
    """是否允许读写缓存。

    两个硬条件，缺一不可：
    1. **无订单、无工具结果** —— 带上下文的一律不缓存：客户上午问"到哪了"
       和下午问"到哪了"，订单状态可能已经变了，缓存会答错；
    2. **不是审核打回的重写** —— 打回的目的就是重写，读缓存等于原地打转，
       永远改不出合格稿（这是缓存最容易埋的坑）。
    """
    if not settings.cache_enabled:
        return False
    if state.get("review_round", 0) > 0:
        return False
    if state.get("order_info") or state.get("tool_results"):
        return False
    return bool(state.get("category"))


# ------------------------------------------------------------------ 节点

def classify_node(state: dict) -> dict:
    """分诊节点（Supervisor）：判断工单类型、置信度、还缺什么信息，以及派给哪个专家。

    LLM 模式用 with_structured_output(ClassifyResult)，失败降级规则分类。
    "分类"只回答"问题是什么"，"派单"才决定"谁来处理"——两者用映射表解耦，
    以后新增分类但复用现有专家，只改 CATEGORY_TO_EXPERT，不动专家实现。
    """
    content = state["raw_text"]
    trace_event(state.get("ticket_id", ""), "classify", input=content[:80])

    route = resolve_route(state, "classify")
    usage = list(state.get("cost_usage", []))
    result: ClassifyResult
    if settings.use_llm and stage_allowed(route, "classify"):
        try:
            llm = _llm_for(route["tier"], "classify")
            few_shot = [(f["ai_draft"][:60], f["human_reply"][:60])
                        for f in recent_feedback(3)]
            # 分类前先取订单/客户详情：客户已登录、订单就在系统里，
            # 让模型看着数据判断，而不是反问客户"请补订单号"。
            oid = state.get("order_id", "")
            cid = state.get("customer_id", "")
            o_info = query_order(oid) if oid else None
            c_info = query_customer(cid) if cid else None
            msgs = build_classify_messages(
                content, oid, cid, few_shot, order_info=o_info, customer_info=c_info,
                history_summary=state.get("history_summary", ""),
                system_template=system_template(state, "classify"),
            )
            metric_inc("tickemate_llm_calls_total", {"stage": "classify"})
            result = llm.with_structured_output(ClassifyResult).invoke(msgs)
            usage.append(record_usage("classify", model_for(route["tier"], "classify"), result))
        except Exception as e:  # noqa: BLE001
            log("warning", "分类 LLM 调用失败，降级规则分类", error=str(e))
            route["reasons"].append("classify LLM 失败降级规则")
            result = _rule_classify(content, has_order=bool(state.get("order_id")))
    else:
        result = _rule_classify(content, has_order=bool(state.get("order_id")))

    trace_event(state.get("ticket_id", ""), "classify_done",
                category=result.category.value, confidence=result.confidence)
    spec = expert_for(result.category.value)
    trace_event(state.get("ticket_id", ""), "triage", expert=spec.key)
    clean_missing = [
        to_plain_text(item) for item in result.missing_info if str(item).strip()
    ]
    missing = _merge_required_info(clean_missing, spec)
    return {
        "category": result.category.value,
        "confidence": result.confidence,
        "missing_info": missing,
        "assigned_expert": spec.key,
        "expert_name": spec.name,
        "cost_tier": route["tier"],
        "cost_reasons": route["reasons"],
        "cost_usage": usage,
        "trace": state.get("trace", []) + [
            f"分诊：{result.category.value}（{result.confidence}）→ {spec.name}"],
    }


def retrieve_node(state: dict) -> dict:
    """专家子图的检索节点：查知识库 + 查订单。

    多路融合（三路取并集）：
    1. 客户原文——信息最全但最啰嗦，bigram 重合度会被无关内容稀释；
    2. 分类类别名——浓缩主题词，抗啰嗦；
    3. **专家领域主题词**——每个专家带自己的 kb_topics（如物流专家的
       "赔付口径/超时未更新"），把该领域条款顶上来，减少跨领域串味。
    这三路是"专家"和"通用 Agent"在检索层就拉开差距的地方。

    但 2、3 两路必须设**更高的分数门槛**，原因是实测出来的坑：
    拿类别名"其他"去检索会命中"换货流程与运费"并拿到 0.7 分，而真正
    相关的"物流异常"检索首条只有 0.533 —— 泛词的 bigram 在文档里
    往往完整出现（"其他商品"），重合度天然偏高，靠它做补充会把真结果挤掉。
    所以补充路径一律 0.25 起才收，且没有语义信息的泛类目直接不参与。
    """
    tid = state.get("ticket_id", "")
    content = state["raw_text"]

    # 多轮检索（分路，不拼接）：
    # 本轮 + 历史里客户说过的每句话各查一路，同一条款取最高分。
    # 拼接是错的 —— 打分公式是"重合 bigram / query 总 bigram"，拼长会稀释分母：
    # 实测"我的快递卡住了"给"快递停滞超过48小时"打 0.5 分，
    # 拼上"单号是A1002，你直接帮我查"后同一段直接掉出阈值变成 0 命中。
    # 注意订单号提取仍只看本轮原文，历史里的旧订单号不该覆盖本轮输入。
    queries = [content] + [q for q in (state.get("history_query") or []) if q]
    primary: dict[str, KbHit] = {}
    for q in queries:
        for h in search_kb(q):
            cur = primary.get(h.source)
            if cur is None or h.score > cur.score:
                primary[h.source] = h
    primary_ranked = sorted(primary.values(), key=lambda h: h.score, reverse=True)
    seen = set(primary)

    secondary: list[KbHit] = []

    def _collect_supplementary(extra, min_score: float = _SECONDARY_MIN_SCORE) -> None:
        """收补充路径（类别名 / 专家主题词）的结果。

        这些结果只证明"这条属于该领域"，不证明"它回答了客户这句话"。
        客户说"快递卡住了"，专家主题词"包裹破损赔付"照样能把破损条款
        顶上来，而且分数可能比原话命中还高（实测 0.6 vs 0.5）——
        于是草稿张口就讲破损，答非所问。
        所以补充结果**单独排队**：原话命中有位置就先不动，它们只补空位。
        """
        for h in extra:
            if h.source in seen or h.score < min_score:
                continue
            secondary.append(h)
            seen.add(h.source)

    category = state.get("category", "")
    spec = EXPERTS.get(state.get("assigned_expert", ""))
    # 补充路径一直启用（试过"原话命中就关掉"，实测会掉进更深的坑）：
    # "同城快递两天了还没到"原话只命中"时效承诺口径"，而"停滞超 48 小时"
    # 要靠领域主题词才进得来——关掉补充后草稿引用了 48 小时规则却没有依据，
    # 被审核判"编造"打回，最后转人工。宁可多给一条同领域参考，也不要让
    # 模型拿岗位规范里的口径去补知识库的空。
    # 窜味的风险由两处兜住：原话命中永远排在前面（分层拼装），
    # 以及审核 Agent 会查"草稿里的每个数字是否有出处"。
    if category and category not in _NOISE_CATEGORIES:
        _collect_supplementary(search_kb(category))
    if spec and spec.kb_topics:
        for topic in spec.kb_topics[:3]:      # 限 3 个主题，避免检索次数过多
            _collect_supplementary(search_kb(topic, top_k=2))
    secondary.sort(key=lambda h: h.score, reverse=True)
    # 分层拼装：原话命中的排完，补充路径才补空位。
    # 不做全局按分排序 —— 理由见 _collect_supplementary 的注释。
    hits = (primary_ranked + secondary)[: settings.top_k]
    order_info = None
    # 本轮原文明确提到的订单号优先于登录态下拉框：客户说"另一个单 A1002"
    # 时，不能还按登录态的 A1023 回答。原文没有才回退到会话绑定的订单号。
    m = re.search(r"[Aa]\d{4}", content)
    oid = (m.group(0) if m else state.get("order_id")) or None
    if oid:
        order_info = query_order(oid)
        cid = str(state.get("customer_id") or "").strip().upper()
        if order_info and cid and \
                str(order_info.get("customer_id") or "").strip().upper() != cid:
            # 客户在原文里报了别人的单号：入口校验拦不住，检索层必须兜住
            return {
                "kb_hits": [h.model_dump() for h in hits],
                "order_info": None,
                "order_id": "",
                "identity_error": "订单与当前登录客户不匹配，已停止读取该订单信息",
                "trace": state.get("trace", []) + ["检索：订单归属不匹配，已拒绝读取订单详情"],
            }

    trace_event(tid, "retrieve", kb_hits=len(hits), order=oid)
    return {
        "kb_hits": [h.model_dump() for h in hits],
        "order_info": order_info,
        "order_id": oid or "",
        "trace": state.get("trace", []) + [
            f"检索：知识库 {len(hits)} 条，订单 {'命中' if order_info else '未查'}"],
    }
def act_node(state: dict) -> dict:
    """专家子图的工具节点：专家在自己的**授权工具集**内自主决定调什么工具。

    这是"Agent 而不是脚本"的关键证据 —— 调不调、调哪个、传什么参数，
    全部由模型根据工具说明书决定，代码只负责执行。

    多 Agent 的关键差别在这里：绑定给模型的工具是**该岗位授权的子集**，
    不是全量工具。账号专家绑不上订单查询，从源头杜绝越权读订单金额——
    这是最小权限原则落到 Agent 上，比在 prompt 里写"请不要查订单"可靠得多。

    离线模式下本节点不动作，直接透传。
    """
    route = resolve_route(state, "act")
    usage = list(state.get("cost_usage", []))
    if not settings.use_llm or not stage_allowed(route, "act"):
        return {"cost_tier": route["tier"], "cost_reasons": route["reasons"],
                "cost_usage": usage}

    tid = state.get("ticket_id", "")
    # 没有客户号也没有订单号时，工具集里只剩知识库检索，而 retrieve 刚刚已经查过；
    # 再让模型跑一轮只会重复检索，白花一次调用。多 Agent 把每单 LLM 调用数
    # 从 3 次抬到 4 次，这类"确定无事可做"的环节必须收敛掉。
    if not state.get("customer_id") and not state.get("order_id"):
        metric_inc("tickemate_llm_calls_total", {"stage": "act_skipped"})
        return {"cost_tier": route["tier"], "cost_reasons": route["reasons"],
                "cost_usage": usage,
                "trace": state.get("trace", []) + [
                    "工具：无客户/订单上下文，跳过自主调用（省一次模型调用）"]}

    spec = EXPERTS.get(state.get("assigned_expert", ""))
    allowed = set(spec.tools) if spec else {t.name for t in ALL_TOOLS}
    tools = [t for t in ALL_TOOLS if t.name in allowed] or ALL_TOOLS

    llm = _llm_for(route["tier"], "act").bind_tools(tools)
    # 必须告诉模型当前会话的客户号/订单号，否则它调工具时只能瞎猜参数
    # （实测把 C002 查成了 C001 的"普通客户"）。
    context_lines = [
        f"客户问题：{state['raw_text']}",
        f"分类：{state.get('category', '')}",
        f"客户号：{state.get('customer_id') or '未提供'}",
        f"订单号：{state.get('order_id') or '未提供'}",
    ]
    if state.get("order_info"):
        oi = state["order_info"]
        context_lines.append(
            f"已查订单：状态{oi.get('status')}，金额¥{oi.get('amount')}，轨迹{oi.get('last_trace')}"
        )
    # 有历史消息时（多轮）保留，但把最新上下文作为最后一轮追加
    msgs = list(state.get("messages", []))
    msgs.append(HumanMessage("\n".join(context_lines)))
    try:
        ai: AIMessage = llm.invoke(msgs)
    except Exception as e:  # noqa: BLE001
        log("warning", "工具调用失败", error=str(e))
        return {"cost_tier": route["tier"], "cost_reasons": route["reasons"],
                "cost_usage": usage}

    usage.append(record_usage("act", model_for(route["tier"], "act"), ai))
    updates: dict[str, Any] = {"messages": [ai], "cost_tier": route["tier"],
                               "cost_reasons": route["reasons"], "cost_usage": usage}
    if not ai.tool_calls:
        return updates

    by_name = {t.name: t for t in tools}   # 只认该岗位授权的工具
    tool_msgs = []
    # 关键：工具结果不能只进 messages。draft_node 不读 messages，
    # 所以把「工具名 + 参数 + 返回」结构化写进 tool_results，供草稿消费。
    # 否则"自主调用"只是打印一行轨迹，对回复零影响。
    tool_results = list(state.get("tool_results", []))
    for call in ai.tool_calls:
        fn = by_name.get(call["name"])
        if not fn:
            continue
        args = dict(call["args"])
        # 防御：模型可能传错/编造 ID（实测把 C002 查成 C001）。
        # 会话里明确的客户号/订单号具有最高优先级。
        if "customer_id" in args and state.get("customer_id"):
            args["customer_id"] = state["customer_id"]
        if "order_id" in args and state.get("order_id"):
            args["order_id"] = state["order_id"]
        # 模型自主调订单工具时也可能编造/猜出他人单号，调用前按登录客户再做一次归属校验
        if call["name"] == "get_order_status" and args.get("order_id") and \
                state.get("customer_id"):
            row = query_order(str(args["order_id"]))
            if row and str(row.get("customer_id") or "").strip().upper() != \
                    str(state["customer_id"]).strip().upper():
                out = json.dumps({"error": "order_not_owned",
                                  "message": "订单与登录客户不匹配"}, ensure_ascii=False)
                tool_msgs.append(ToolMessage(content=out, tool_call_id=call["id"]))
                tool_results.append({"tool": call["name"], "args": args, "result": out})
                continue
        try:
            out = fn.invoke(args)
        except Exception as e:  # noqa: BLE001
            out = json.dumps({"error": str(e)}, ensure_ascii=False)
        tool_msgs.append(ToolMessage(content=str(out), tool_call_id=call["id"]))
        tool_results.append({
            "tool": call["name"],
            "args": args,  # 记实际执行的参数（已纠偏），不是模型原始瞎传的
            "result": str(out),
        })
        trace_event(tid, "tool_call", tool=call["name"], args=call["args"])

    updates["messages"] = [ai, *tool_msgs]
    updates["tool_results"] = tool_results
    updates["trace"] = state.get("trace", []) + [
        f"自主调用：{', '.join(c['name'] for c in ai.tool_calls)}"]
    return updates


def draft_node(state: dict) -> dict:
    """专家子图的草稿节点：按该专家的岗位规范写回复。

    LLM 模式强制"只能依据检索片段和工具结果作答"，离线兜底用模板拼接。
    审核打回时 review_issues 非空，注入 prompt 要求逐条修正——
    这是多 Agent 回环真正生效的地方（否则"打回"只是个日志）。
    """
    tid = state.get("ticket_id", "")
    hits = [KbHit(**h) for h in state.get("kb_hits", [])]
    ctx = kb_context_for_prompt(hits)
    category = state.get("category", "")
    spec = EXPERTS.get(state.get("assigned_expert", ""))
    persona = spec.persona if spec else "你是电商客服一线，按知识库口径作答，不编造。"

    route = resolve_route(state, "draft")
    usage = list(state.get("cost_usage", []))
    if settings.use_llm and stage_allowed(route, "draft"):
        # 先查缓存：纯政策咨询（无订单、无工具结果）重复率极高，
        # 命中就直接返回，省一次 LLM 调用。打回重写时 _cacheable 为假，不读缓存。
        # 缓存指纹带上生效 Prompt 版本：改版提示词后旧草稿必须立即失效，
        # 否则难例影子回放会命中旧缓存，误判"修复通过/未通过"。
        pv = (state.get("prompt_versions") or {}).get("prompt_version", "")
        last_reply = str(state.get("last_reply") or "")
        fp = _kb_fingerprint(state) + (f"|{pv}" if pv else "")
        if last_reply:
            fp += "|" + hashlib.sha1(last_reply.encode("utf-8")).hexdigest()[:10]
        if _cacheable(state):
            cached = DRAFT_CACHE.get(category, state["raw_text"], fp)
            if cached:
                cached = to_plain_text(cached)
                metric_inc("tickemate_cache_events_total", {"result": "hit"})
                trace_event(tid, "draft_cache_hit", category=category)
                who = spec.name if spec else "坐席"
                return {"draft_reply": _shorten_draft(cached),
                        "cost_tier": route["tier"], "cost_reasons": route["reasons"],
                        "cost_usage": usage,
                        "trace": state.get("trace", []) + [
                            f"{who}草稿：命中缓存（省一次模型调用，{len(cached)} 字）"]}
            metric_inc("tickemate_cache_events_total", {"result": "miss"})
        else:
            metric_inc("tickemate_cache_events_total", {"result": "skip"})

        try:
            llm = _llm_for(route["tier"], "draft", temperature=0.3)
            metric_inc("tickemate_llm_calls_total", {"stage": "draft"})
            # 把 act 节点自主调用的工具返回拼进草稿上下文。
            # 这是"Agent 而不是脚本"的关键一环：模型看到自己查到的数据，
            # 才能真正用它们作答（如查到客户是 VIP 就体现优先处理）。
            tool_ctx = "\n".join(
                f"- {r['tool']}({json.dumps(r.get('args', {}), ensure_ascii=False)}) → {r['result']}"
                for r in state.get("tool_results", [])
            ) or "无自主工具调用结果"
            # 反馈闭环：同类问题人工改过的回复作为 few-shot，只学语气结构。
            # 这是"反馈真正影响下一轮"的落点，而不只是写进库里没人用。
            fb = recent_feedback(2)
            fb = [f for f in fb if not category or not f.get("category")
                  or f["category"] == category][:2]
            fb_ctx = "\n".join(f"客户改后回复：{f['human_reply'][:120]}" for f in fb) \
                or "（暂无同类人工修正参考）"
            issues = state.get("review_issues", [])
            c_profile = state.get("customer_info") or {}
            profile_txt = (
                ("VIP " if c_profile.get("vip") or
                 str(state.get("customer_tier") or "").lower() == "vip" else "")
                + f"{c_profile.get('level') or '普通'}会员，历史工单 "
                + f"{c_profile.get('ticket_count', 0)} 条"
            ) if c_profile else "未提供"
            prompt = draft_prompt(system_template(state, "draft")).format(
                category=category,
                content=state["raw_text"],
                customer_profile=profile_txt,
                order_info=json.dumps(state.get("order_info"), ensure_ascii=False),
                kb_context=ctx,
                tool_results=tool_ctx,
                missing_info="、".join(state.get("missing_info", [])) or "无",
                history_summary=state.get("history_summary", ""),
                feedback_fewshot=fb_ctx,
                expert_persona=persona,
                review_issues="\n".join(f"- {i}" for i in issues) or "无（首版草稿）",
            )
            if last_reply:
                prompt += (
                    "\n【禁止复读】上一轮客服已回复：" + last_reply[:200]
                    + "。本轮不得逐字或几乎逐字重复这段话，须针对客户本轮的新内容作答；"
                    "若客户只是确认或致谢，用一句简短确认即可。"
                )
            if "VIP" in profile_txt:
                prompt += (
                    "\n【VIP 优先要求】该客户为 VIP 会员，必须在回复开头自然体现"
                    "「您是 VIP 会员，已为您优先处理」，不得编造具体优先时限。"
                )
            resp = llm.invoke(prompt)
            # 模型偶尔仍会带 **、# 或来源标注；这里做确定性净化，
            # 保证草稿、缓存、人工队列和快照里都是自然语言纯文本。
            draft = to_plain_text(resp.content)
            usage.append(record_usage("draft", model_for(route["tier"], "draft"), resp))
            if _cacheable(state):
                DRAFT_CACHE.put(category, state["raw_text"], fp, draft)
        except Exception as e:  # noqa: BLE001
            log("warning", "草稿生成失败，降级模板", error=str(e))
            draft = _template_draft(state, hits)
    else:
        draft = _template_draft(state, hits)
    if not draft:
        draft = _template_draft(state, hits)
    draft = _shorten_draft(draft)

    round_no = state.get("review_round", 0)
    trace_event(tid, "draft", length=len(draft), round=round_no)
    who = spec.name if spec else "坐席"
    tag = f"{who}草稿" if round_no == 0 else f"{who}按打回意见重写（第{round_no}次）"
    return {"draft_reply": draft,
            "cost_tier": route["tier"], "cost_reasons": route["reasons"],
            "cost_usage": usage,
            "trace": state.get("trace", []) + [f"{tag}：{len(draft)} 字"]}


def _shorten_draft(text: str, limit: int = 150) -> str:
    """草稿超 150 字时按句/按短语精简，不把数字或时效承诺从中间截断。

    prompt 里的字数要求只是软约束，模型常超；服务端兜底保证对客话术长度，
    缺的事实仍由后面的证据锚定硬校验负责拦截，不靠盲砍。
    """
    t = to_plain_text(text).strip()
    if len(t) <= limit:
        return t
    sentences = [p.strip() for p in re.split(r"(?<=[。！？!?；;])", t) if p.strip()]
    kept = ""
    for s in sentences:
        if len(kept) + len(s) <= limit:
            kept += s
        else:
            break
    if kept and len(sentences) > 1 and len(kept) >= 40:
        return kept.rstrip("；;")
    chunks = [c.strip() for c in re.split(r"(?<=[，,、])", t) if c.strip()]
    kept = ""
    for c in chunks:
        if len(kept) + len(c) <= limit:
            kept += c
        else:
            break
    return (kept or t[:limit]).rstrip("，,、；; ")


def _template_draft(state: dict, hits: list[KbHit]) -> str:
    """离线草稿：把最相关片段的第一句改写成客服话术。没什么文采，但结构完整。

    输出规范与 LLM 版一致：自然段落、无 Markdown 符号、不带来源标注；
    来源写入 trace 供内部追溯（kb_hits 与 /trace 接口均可查）。
    """
    category = state.get("category", "该问题")
    # 泛类目 + 弱命中时不要硬套条款。否则会产出
    # "关于您反馈的其他问题……根据换货规范：首次换货免运费" 这种答非所问的稿子 ——
    # 这比空着更糟，客户会认为客服没看懂就复制粘贴。
    unclassifiable = category in _NOISE_CATEGORIES and (
        not hits or hits[0].score < 0.4
    )
    first = "" if unclassifiable else (hits[0].text.split("\n")[-1][:80] if hits else "")
    topic = "其他问题" if category in ("", "其他", "其它") else category
    vip = bool((state.get("customer_info") or {}).get("vip")) or \
        str(state.get("customer_tier") or "").lower() == "vip"
    base = (f"您好，您是 VIP 会员，关于您反馈的{topic}已为您优先处理。"
            if vip else f"您好，关于您反馈的{topic}，我们已收到并开始核实。")
    if first:
        base += f"根据现行处理规范：{first}。"
    elif unclassifiable:
        base += "这类情况需要人工介入核实，我们已为您转接人工客服，稍后会有专人联系您。"
    if state.get("order_info"):
        base += f"您的订单当前状态为「{state['order_info'].get('status')}」。"
    # "问题类型的具体描述"等是内部诊断元数据，不对客输出
    missing = [
        to_plain_text(str(m)) for m in state.get("missing_info", [])
        if str(m).strip() and "问题类型的具体描述" not in str(m)
    ]
    if missing:
        base += "为了尽快处理，麻烦您补充：" + "、".join(missing) + "。"
    elif first:
        # 不写死具体时限：知识库没写明的时限就是编造，会被证据锚定硬校验拦下
        base += "我们会在核实后尽快给您明确答复。"
    # 硬拦截逐字复读：上一轮已给过几乎相同的话术时，改为承接客户本轮的新内容
    last_reply = str(state.get("last_reply") or "")
    if last_reply and reply_similarity(base, last_reply) >= 0.85:
        utterance = to_plain_text(state.get("raw_text", ""))
        if re.fullmatch(r"(好|好的|嗯|收到|谢谢|感谢|麻烦了|ok|OK|知道了|明白了)[。！!，,~\s]*", utterance):
            return "好的，已收到您的回复。如需继续处理或有其他问题，随时告诉我。"
        return "您补充的信息我们已收到，正在结合此前记录为您核实，有进展会第一时间回复您。"
    if hits and not unclassifiable:
        trace_event(state.get("ticket_id", ""), "kb_source",
                    source=hits[0].source)
    return base


POLICY_RISK_TERMS = ("保证赔", "必须赔", "赔偿", "索赔", "投诉", "曝光",
                     "举报", "监管", "起诉", "律师", "媒体", "消协")
POLICY_RISK_ISSUE = "涉及投诉/赔付/监管风险，按岗位规范须转人工"


def is_policy_risk(state: dict) -> bool:
    """确定性合规护栏：涉及投诉/赔付/监管等表达一律不得由 AI 直接答复。

    这条规则必须前置且不可被模型审核覆盖，否则"我要投诉你们"这类明确风险
    表达在知识库恰好有命中、置信度又过线时会被 AI 长话术直接放行。
    """
    text = str(state.get("raw_text", ""))
    return any(k in text for k in POLICY_RISK_TERMS)


def _rule_selfcheck(state: dict) -> tuple[bool, list[str]]:
    """规则版质检：快、稳、零成本，作为 LLM 不可用时的兜底。"""
    draft = state.get("draft_reply", "")
    hits = state.get("kb_hits", [])
    issues: list[str] = []
    if is_policy_risk(state):
        issues.append(POLICY_RISK_ISSUE)
        return True, issues
    if not draft:
        issues.append("草稿为空")
    if not hits:
        issues.append("知识库无命中，存在编造风险")
    if state.get("missing_info"):
        issues.append("关键信息缺失")
    if state.get("confidence", 1.0) < settings.confidence_threshold:
        issues.append(f"分类置信度低于 {settings.confidence_threshold}")
    need_human = bool(issues) and (
        not hits or state.get("confidence", 1.0) < settings.confidence_threshold
    )
    return need_human, issues


def selfcheck_node(state: dict) -> dict:
    """审核 Agent（Critic）：独立于撰写者，判定草稿能否直接发。

    多 Agent 的核心价值就在这里——**生成与审核是两个角色**：
    写草稿的是领域专家（draft_node），它的目标是"答得好"；
    审核的是本节点，它的目标是"找出不能发的理由"，两个目标天然对立，
    所以审核不会自我批准。判不合格时把 issues 写进 review_issues，
    由路由决定是"打回专家重写"还是"转人工"。

    LLM-as-judge：把草稿 + 知识库片段 + 工具结果一起交给模型，判断
    是否答非所问、是否编造了知识库里没有的数字/时效/承诺（事实一致性）。
    LLM 不可用时自动降级到规则版，链路不断。
    """
    tid = state.get("ticket_id", "")
    draft = state.get("draft_reply", "")
    hits = state.get("kb_hits", [])
    # 确定性证据锚定：先于 LLM 判，且结论不可被 LLM 覆盖。
    # 草稿里每个金额/时效/数量/承诺都必须能在 KB 或工具结果原文里找到依据。
    report = hard_check(draft, hits, state.get("tool_results", []))
    need_human: bool
    issues: list[str]
    method = "rule"

    route = resolve_route(state, "selfcheck")
    usage = list(state.get("cost_usage", []))
    if settings.use_llm and draft and stage_allowed(route, "selfcheck"):
        try:
            llm = _llm_for(route["tier"], "selfcheck", temperature=0.0)
            tool_ctx = "\n".join(
                f"- {r['tool']} → {r['result']}" for r in state.get("tool_results", [])
            ) or "（无工具调用）"
            prompt = selfcheck_prompt(system_template(state, "selfcheck")).format(
                content=state["raw_text"],
                kb_context=kb_context_for_prompt([KbHit(**h) for h in hits]),
                tool_results=tool_ctx,
                draft=draft,
            )
            verdict: SelfCheckResult = llm.with_structured_output(
                SelfCheckResult
            ).invoke(prompt)
            usage.append(record_usage("selfcheck", model_for(route["tier"], "selfcheck"), verdict))
            # LLM 质检 fail 即判不合格；同时叠加规则硬指标与证据锚定硬校验
            rule_need, rule_issues = _rule_selfcheck(state)
            need_human = (not verdict.passed) or rule_need or (not report.passed)
            issues = [
                to_plain_text(str(i)) for i in (verdict.issues + rule_issues + report.issues)
                if str(i).strip()
            ]
            issues = list(dict.fromkeys(issues))
            method = "llm"
        except Exception as e:  # noqa: BLE001
            log("warning", "LLM 质检失败，降级规则质检", error=str(e))
            rule_need, rule_issues = _rule_selfcheck(state)
            need_human = rule_need or (not report.passed)
            issues = list(dict.fromkeys(rule_issues + report.issues))
    else:
        rule_need, rule_issues = _rule_selfcheck(state)
        need_human = rule_need or (not report.passed)
        issues = list(dict.fromkeys(
            to_plain_text(str(i)) for i in (rule_issues + report.issues) if str(i).strip()
        ))

    # 合规护栏不可被 LLM 审核覆盖：命中即强制转人工，且不应交给专家重写。
    if is_policy_risk(state):
        need_human = True
        if POLICY_RISK_ISSUE not in issues:
            issues.insert(0, POLICY_RISK_ISSUE)

    # 审核轮次与结论留档：前端可看到"第几轮、为什么打回、重写后是否通过"，
    # 以及每条事实的原文证据链，这是多 Agent 协作可观测的最小单元。
    round_no = state.get("review_round", 0) + 1
    history = list(state.get("review_history", []))
    evidence_summary = report.to_dict()
    history.append({
        "round": round_no,
        "passed": not need_human,
        "issues": list(issues),
        "method": method,
        "evidence": {
            "passed": evidence_summary["passed"],
            "total_claims": evidence_summary["total_claims"],
            "anchored": evidence_summary["anchored"],
            "unanchored": evidence_summary["unanchored"],
            "chains": evidence_summary["chains"],
        },
    })
    metric_inc("tickemate_review_verdict_total",
               {"passed": str(not need_human).lower(), "method": method})
    trace_event(tid, "review", round=round_no, method=method,
                issues=issues, need_human=need_human,
                evidence_passed=report.passed)
    verdict_txt = "通过" if not need_human else ("打回（" + "；".join(issues) + "）")
    method_label = "模型审核" if method == "llm" else "规则审核"
    return {
        "need_human": need_human,
        "review_issues": list(issues) if need_human else [],
        "review_round": round_no,
        "review_history": history,
        "hard_check_passed": report.passed,
        "evidence_report": evidence_summary,
        "cost_tier": route["tier"], "cost_reasons": route["reasons"],
        "cost_usage": usage,
        "trace": state.get("trace", []) + [f"{method_label}第{round_no}轮：{verdict_txt}"],
    }


def escalate_node(state: dict) -> dict:
    """转人工：正常终点，不是异常兜底。

    交接单要写清楚"为什么转"和"还缺什么"，让二线不用重新问一遍客户。
    第④项：原因码与依据由确定性规则生成，并带分级 SLA，供人工队列直接派单。
    """
    from .human_loop import classify_handoff

    tid = state.get("ticket_id", "")
    info = classify_handoff(state)
    reason = info["reason"]
    handoff = escalate_to_human(
        tid, reason, state.get("missing_info", []),
        reason_code=info["reason_code"], evidence=info["evidence"],
        sla_minutes=info["sla_minutes"], order_id=state.get("order_id", ""),
    )
    save_ticket(tid, state.get("raw_text", ""), state.get("category", ""),
                state.get("confidence", 0.0), True)
    trace_event(tid, "escalate", reason=reason,
                reason_code=info["reason_code"], evidence=info["evidence"])
    return {"handoff": handoff,
            "trace": state.get("trace", []) + [f"转人工：{reason}，原因码已记入交接单与快照"]}


def clarify_node(state: dict) -> dict:
    """追问节点：信息不足时先问清楚，而不是硬答。

    多轮靠 checkpointer 保存的 messages 实现，第二轮进来能接着上一轮聊。
    """
    tid = state.get("ticket_id", "")
    missing = [
        to_plain_text(str(m)) for m in state.get("missing_info", []) if str(m).strip()
    ]
    question = "您好，为了尽快帮您处理，请补充：" + "、".join(missing) + "。"
    save_ticket(tid, state.get("raw_text", ""), state.get("category", ""),
                state.get("confidence", 0.0), False)
    trace_event(tid, "clarify", missing=missing)
    return {"draft_reply": question,
            "trace": state.get("trace", []) + [f"追问：{'、'.join(missing)}"]}
