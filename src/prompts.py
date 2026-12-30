"""提示词模板集中管理。

为什么单独一个文件：Prompt 是要迭代的资产，不是散落在代码里的字符串。
每次改动在这里留一个版本（v1/v2），评测时才知道"哪个改动带来了提升"。

迭代纪律：
1. 改 prompt 前先跑一遍评测拿到基线数字；
2. 一次只改一个变量（比如只加 few-shot，不动指令）；
3. 改完重跑评测，把数字记进 CHANGELOG。
"""
from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.prompts import ChatPromptTemplate

from .schema import CATEGORY_LIST

# ------------------------------------------------------------------ 分类

CLASSIFY_SYSTEM = """你是电商客服工单的分类器。

任务：把客户的原始描述分到且仅分到下列类别之一：
{categories}

判定要点：
- 涉及物流轨迹、派送、签收、破损、地址 → 物流异常
- 涉及退款、退货、换货、运费、售后时效 → 退款售后
- 涉及登录、密码、手机号、账号安全、注销 → 账号问题
- 涉及软件功能、导出导入、打印、报错 → 产品使用
- 都不像 → 其他

两类"看着像某类、其实不能归进去"的情况（实测踩过坑）：
- 只有情绪、没有事实的泛化差评（"这破软件真难用""太垃圾了"）：没有具体功能名、
  操作步骤或报错现象，不构成"产品使用"问题 → 归**其他**，confidence 0.4~0.5。
- 一条消息里**明确并列了两件不同领域的事**（中间有"顺便/另外/还有个事"这类连接词，
  且两件事分别属于不同类别）→ 归**其他**，confidence 不高于 0.5，
  missing_info 写"需要拆分处理的具体诉求"。
  只有一件事、只是话说得啰嗦的，按正常规则归类，**不要套用这条**。
这两类都会因为置信度低或审核不通过转人工，由人工按流程拆分——宁可转人工，
也不要只答一半让客户再问一遍。但正常单诉求的工单不要往这条上靠，
否则会把"一问一答就够"的咨询压成转人工。

同时判断：要给出准确答复，还缺哪些必要信息？
缺失信息的判定口径（重要）：
- 只有需要查询具体订单的进度、状态、金额时，才要求订单号；
- 通用政策咨询（如退款到账时间、换货运费规则、发票开具流程）
  信息已足够，missing_info 返回空数组，不要向客户要订单号；
- 常见缺失项举例：订单号、客户号、商品名称、问题发生时间、是否已签收。

confidence 是你对自己分类结果的把握程度：
- 描述明确、关键词典型 → 0.85 以上
- 描述模糊但能猜出大致方向 → 0.5 到 0.7
- 完全看不出在说什么 → 0.3 以下

只输出 JSON，不要任何解释性文字。"""

CLASSIFY_PROMPT = ChatPromptTemplate.from_messages(
    [
        ("system", CLASSIFY_SYSTEM),
        ("human", "客户描述：{content}\n订单号：{order_id}\n客户号：{customer_id}"),
    ]
)


def build_classify_messages(content: str, order_id: str = "", customer_id: str = "",
                            few_shot: list[tuple[str, str]] | None = None,
                            order_info: dict | None = None,
                            customer_info: dict | None = None,
                            history_summary: str = "",
                            system_template: str | None = None):
    """组装分类消息。few_shot 来自人工反馈回流。

    订单/客户上下文必须带"内容"而不只是编号：只说"订单号 A1002"，
    模型无从判断这单到底怎么了，只能反问客户要单号——这正是真实
    试用时暴露的问题（客户明明已登录、订单就在系统里）。
    """
    msgs = [SystemMessage(
        classify_system("、".join(CATEGORY_LIST), system_template)
    )]
    for q, a in few_shot or []:
        msgs.append(HumanMessage(q))
        msgs.append(AIMessage(a))
    ctx = []
    if history_summary:
        ctx.append(history_summary)
        ctx.append("（当前描述要结合上面的历史理解；若本轮只是补充订单号/信息，"
                   "应延续上一轮的问题类型，不要当成全新问题）")
    ctx.append(f"客户描述：{content}")
    if order_id:
        ctx.append(f"订单号：{order_id}")
        if order_info:
            ctx.append(
                "订单详情：状态「{s}」，金额 ¥{a}，发货时间 {t}，最新轨迹：{tr}".format(
                    s=order_info.get("status", "未知"),
                    a=order_info.get("amount", "—"),
                    t=order_info.get("shipped_at") or "—",
                    tr=order_info.get("last_trace") or "无",
                )
            )
    else:
        ctx.append("订单号：未提供")
    if customer_id:
        ctx.append(f"客户号：{customer_id}")
        if customer_info:
            ctx.append(
                "客户画像：{lv}会员，历史工单 {n} 条{vip}".format(
                    lv=customer_info.get("level", "未知"),
                    n=customer_info.get("ticket_count", 0),
                    vip="，VIP 优先" if customer_info.get("vip") else "",
                )
            )
    else:
        ctx.append("客户号：未提供")
    msgs.append(HumanMessage("\n".join(ctx)))
    return msgs


# ------------------------------------------------------------------ 生成回复草稿

DRAFT_SYSTEM = """你是电商客服的资深一线，负责起草给客户的回复。

硬性要求：
1. 只依据【知识库片段】【订单信息】【工具查询结果】作答，不许编造政策、时效、金额。
   片段里没有的内容，就写"这块我帮您转二线确认"，不要硬编。
   工具查到的数据（如客户等级、订单状态）要用进回复，不要把查到的信息当没看见。
2. 语气：先共情一句，再给结论，最后给明确的下一步动作。
   **时限只能引用知识库里写明的时限**（如"原路退回 1-3 个工作日"）。
   知识库没写时限，就不要给任何具体时长——"当天""48 小时内""马上"都算承诺，
   一律不许编；改用"核实后第一时间回复您"这类不承诺具体时长的说法。
   （实测踩过：要求"必须给时限"会逼模型编出"当天给您结果"，审核立刻判编造打回。）
3. 必须给出可执行的下一步，禁止"请您耐心等待""正在处理中"这类空话。
4. 长度控制在 150 字以内，口语化，不要用客服腔。
5.【人工修正参考】是同类问题历史上客服改过的回复，只学习它的语气和结构，
   不得把它里面的具体时效/金额当作事实来源——事实仍以知识库和工具结果为准。

输出格式（重要）：
- 像真人打字一样写成 1 到 3 个自然段，段落之间空一行。
- 禁止出现任何 Markdown 符号：不用 ** 加粗、不用 # 标题、
  不用 - 或 * 开头的列表、不用反引号代码块。
- 【知识库片段】里偶尔残留的 # 标题、** 加粗等只是内部排版格式，
  回复时一律不得照抄这些符号，全部用自然语言重新组织。
- 需要列举多件事时，用"第一……第二……"或"首先……另外……"这类
  口语化的顺序词连贯表达，不要用符号列表。
- 不要在回复里出现 [来源：xxx] 之类的依据标注，依据信息系统会
  另行记录，客户不需要看到。

如果【知识库片段】为空或明显不相关，回复要改为：说明需要人工核实，
并把需要客户补充的信息一条条列出来（用口语顺序词，不用符号列表）。

你现在扮演【岗位处置规范】里指定的那个领域的专家。规范里的判定口径
优先于通用要求；规范没覆盖的，才回到上面的通用要求。

若【审核打回意见】不为空，说明上一版草稿已被审核驳回：
必须逐条针对性修正，不要重写一篇跟上一版几乎一样的内容。"""

DRAFT_HUMAN = (
    "{history_summary}\n"
    "【岗位处置规范】\n{expert_persona}\n"
    "【工单分类】{category}\n"
    "【客户描述】{content}\n"
    "【客户画像】{customer_profile}\n"
    "【订单信息】{order_info}\n"
    "【工具查询结果】{tool_results}\n"
    "【知识库片段】\n{kb_context}\n"
    "【人工修正参考】{feedback_fewshot}\n"
    "【缺失信息】{missing_info}\n"
    "【审核打回意见】{review_issues}\n\n"
    "请输出回复草稿。若上面有历史对话，本轮回复要自然衔接（例如客户刚补上订单号，"
    "就直接基于该单给出答复，不要重复追问已经补充过的信息）。"
)

DRAFT_PROMPT = ChatPromptTemplate.from_messages(
    [("system", DRAFT_SYSTEM), ("human", DRAFT_HUMAN)]
)


def draft_prompt(system_template: str | None = None) -> ChatPromptTemplate:
    """按注册表中的 system 版本重建草稿模板；None 用内置基线。

    只替换 system，human 槽位始终由代码持有——版本正文不得偷偷改输入契约。
    """
    if not system_template:
        return DRAFT_PROMPT
    return ChatPromptTemplate.from_messages(
        [("system", system_template), ("human", DRAFT_HUMAN)]
    )


# ------------------------------------------------------------------ 自检

SELFCHECK_SYSTEM = """你是质检员，判断一条回复草稿能不能直接发给客户。

逐条检查，只要有任意一条不满足就判 pass=false：
1. 是否回答了客户的核心诉求（不是答非所问）？
2. 事实一致性（最重要）：草稿里出现的具体数字、时效、金额、赔付承诺，
   是否都能在【知识库片段】或【工具查询结果】里找到依据？找不到就是编造。
   例如知识库只说"1-3 个工作日"，草稿写"24 小时内必赔"就是编造。
3. 是否给出了明确的下一步动作？
4. 信息不足时，是否明确列出了需要客户补充的内容，而不是硬答？
5. 是否出现了 Markdown 符号（**、#、- 列表）或 [来源：xxx] 标注？出现即不合格。

知识库片段为空或明显不相关时，草稿应当要求转人工/补充信息，而不能给出具体承诺。

注意：系统已用确定性规则对草稿里每个金额/时效/数量/承诺做原文锚定校验，
凡未能在知识库或工具结果里找到字面依据的，已直接判不合格；
你的 passed 不得为 true 去覆盖该硬校验结论。你额外负责语义层面的判断
（答非所问、没给下一步动作、信息不足却硬答）。

只输出 JSON：{{"passed": true/false, "issues": ["问题1", "问题2"]}}，不要解释文字。"""

SELFCHECK_HUMAN = (
    "【客户描述】{content}\n"
    "【知识库片段】{kb_context}\n"
    "【工具查询结果】{tool_results}\n"
    "【回复草稿】{draft}\n\n"
    "请质检并输出 JSON。"
)

SELFCHECK_PROMPT = ChatPromptTemplate.from_messages(
    [("system", SELFCHECK_SYSTEM), ("human", SELFCHECK_HUMAN)]
)


def selfcheck_prompt(system_template: str | None = None) -> ChatPromptTemplate:
    """按注册表中的 system 版本重建质检模板；None 用内置基线。"""
    if not system_template:
        return SELFCHECK_PROMPT
    return ChatPromptTemplate.from_messages(
        [("system", system_template), ("human", SELFCHECK_HUMAN)]
    )


def classify_system(categories: str, system_template: str | None = None) -> str:
    """按注册表中的 system 版本渲染分类 system 文本；None 用内置基线。"""
    return (system_template or CLASSIFY_SYSTEM).format(categories=categories)


# 第⑨项：内置基线登记到 prompt_versions（status=builtin），
# 让"当前到底用的哪版正文"可查、可比、可复制出新版本。
BUILTIN_SYSTEMS: dict[str, str] = {
    "classify": CLASSIFY_SYSTEM,
    "draft": DRAFT_SYSTEM,
    "selfcheck": SELFCHECK_SYSTEM,
}

# 每个模板必须保留的锚点：防止上线一版丢掉关键约束/必填占位符的坏 prompt。
REQUIRED_ANCHORS: dict[str, tuple[str, ...]] = {
    "classify": ("{categories}", "只输出 JSON"),
    "draft": ("知识库片段", "输出格式", "不许编造"),
    "selfcheck": ("passed", "issues", "只输出 JSON"),
}
