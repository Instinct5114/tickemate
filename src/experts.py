"""多 Agent 架构：分诊 Supervisor + 领域专家子图 + 独立审核 Agent。

================================================================
为什么这个项目值得拆多 Agent（而不是为了看起来高级）
================================================================
不是为了"技术栈里多写一行 CrewAI"，而是三件真实存在的业务事实：

1. **处置规范互斥，一个 prompt 会互相稀释**
   退款讲《退款到账时效》《运费承担》，物流讲《轨迹停滞判定》《破损赔付》，
   账号讲《身份核验》《换绑》，产品讲《操作步骤》《兼容性》。塞进一个系统
   提示词，模型容易把退款时效套到物流赔付上——这正是单 Agent 的真实故障。

2. **工具权限本就该分级（最小权限原则）**
   账号类工单不需要、也不应该查订单金额；产品使用类连订单都不该查。
   单 Agent 把 4 个工具全绑上，等于让"账号问题"也有权读订单金额。
   多 Agent 把工具集收窄到岗位权限，这是安全设计不是拆着玩。

3. **生成与审核必须是两个角色（Generator-Critic）**
   写草稿的 Agent 自己判自己合格，等于没有质检。审核 Agent 独立 persona、
   独立标准，判不合格能**打回重写**——这才是多 Agent 的实质价值：
   有回环、有角色冲突、有收敛条件。

================================================================
结构
================================================================
    START → triage(分诊) ─┬→ expert_logistics ─┐
                          ├→ expert_refund    ─┤
                          ├→ expert_account   ─┼→ review(审核) ─┬→ END
                          ├→ expert_usage     ─┤                ├→ 打回专家重写
                          └→ expert_general   ─┘                ├→ clarify(追问)
                                                                 └→ escalate(转人工)

每个专家是一个**独立子图**（retrieve → act → draft），不是主图里的 if 分支：
子图可单独编译、单独测试、单独替换，换某个领域的处置逻辑不碰其它领域。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from langgraph.graph import END, START, StateGraph

from .state import TicketState


@dataclass(frozen=True)
class ExpertSpec:
    """一个领域专家的岗位说明书。

    expert 与单 Agent 的区别不在于"多一层函数调用"，而在于这张表里的
    tools / kb_topics / persona 三样东西确实是按岗位切的：

    - tools     ：该岗位被授权的工具集（越权工具根本绑不上）
    - kb_topics ：该领域的检索主题词，用来把该领域条款顶上来
    - persona   ：该岗位的处置规范与话术纪律
    """

    key: str                      # 路由键：logistics / refund / ...
    category: str                 # 对应工单分类
    name: str                     # 展示名：物流专家
    tools: tuple[str, ...]        # 授权的工具名
    kb_topics: tuple[str, ...]    # 领域检索主题词
    persona: str                  # 岗位处置规范（注入草稿 prompt）
    required_info: tuple[str, ...] = field(default_factory=tuple)


LOGISTICS = ExpertSpec(
    key="logistics",
    category="物流异常",
    name="物流专家",
    tools=("search_knowledge_base", "get_order_status", "get_customer_profile"),
    kb_topics=("物流轨迹停滞", "超时未更新", "包裹破损赔付", "派送失败", "改地址"),
    persona="""你是物流异常处置专家。

处置规范（按此判断，不要泛泛而谈）：
- 先看轨迹停滞了多久：超 48 小时无更新才谈"异常件核查"，不要一上来就承诺赔付。
- 破损/丢件：先确认是否已签收（signed=1 时客户主张破损需要举证），
  再按知识库的赔付口径说明，不得自行提高赔付标准。
- 改地址：仅在"未发货"或"运输中未派送"阶段可改，已派送只能联系快递员。
- 必须给客户明确下一步：谁去核实、多久回复。""",
    required_info=("订单号",),
)

REFUND = ExpertSpec(
    key="refund",
    category="退款售后",
    name="退款售后专家",
    tools=("search_knowledge_base", "get_order_status", "get_customer_profile"),
    kb_topics=("退款到账时效", "七天无理由退货", "退货运费承担", "换货流程", "售后处理时限"),
    persona="""你是退款售后处置专家。

处置规范：
- 退款到账时效只能引用知识库口径（如"原路退回 1-3 个工作日"），
  绝不承诺"24 小时到账"这类知识库没有的数字。
- 说清退款去向：原路退回 / 余额 / 需客户提供账户信息。
- 运费承担要区分责任方：质量问题商家承担，无理由退货客户承担。
- 若订单状态不支持直接退款（如已签收且超无理由期），要说明可走的路径，
  而不是直接拒绝。""",
    required_info=("订单号", "是否已签收"),
)

ACCOUNT = ExpertSpec(
    key="account",
    category="账号问题",
    name="账号安全专家",
    tools=("search_knowledge_base", "get_customer_profile"),
    # 注意：这里**不授权** get_order_status。账号类工单没有查订单的正当理由，
    # 少一个工具就少一条越权读取订单金额的路径。
    kb_topics=("登录异常", "密码重置", "换绑手机号", "账号注销", "验证码收不到", "账号安全"),
    persona="""你是账号安全处置专家。

处置规范（安全优先，宁可慢不可错）：
- 任何账号操作前先做身份核验：注册手机号后四位 + 最近一笔订单时间。
- 绝不透露账户内的敏感信息（余额、绑定卡号、完整手机号）。
- 换绑/注销属于高风险操作，只能引导客户走官方验证流程，不能由客服代操作。
- 验证码收不到：先排查短信拦截/号码停用，再给备选验证方式。""",
    # 身份核验是账号工单的**合规前置**，不是"客户懒得填的信息"：
    # 模型常只问"手机号（收验证码）"，那是排查短信，不是核验身份。
    # 所以这一项固定补进缺失清单，措辞里点明"身份核验"，与排查用途区分开。
    required_info=("注册手机号后四位（身份核验）",),
)

USAGE = ExpertSpec(
    key="usage",
    category="产品使用",
    name="产品支持专家",
    tools=("search_knowledge_base",),
    # 产品使用类工单与订单无关，只保留知识库工具。
    kb_topics=("导出失败", "导入报错", "打印乱码", "功能入口", "客户端版本", "浏览器兼容"),
    persona="""你是产品使用支持专家。

处置规范：
- 给可复现的操作步骤，按"第一步…第二步…"讲，不要只说"您再试一下"。
- 先定位环境：客户端还是网页、什么版本、什么浏览器——这些决定处置路径。
- 已知缺陷要给绕过方案，并说明修复计划，不要让客户反复试。
- 不涉及订单与金额，不要向客户索要订单号。""",
    required_info=("使用的客户端或浏览器环境",),
)

GENERAL = ExpertSpec(
    key="general",
    category="其他",
    name="综合坐席",
    tools=("search_knowledge_base", "get_customer_profile"),
    kb_topics=(),
    persona="""你是综合坐席，负责接住无法归类的诉求。

处置规范：
- 先判断客户真正想要什么（咨询 / 投诉 / 催办 / 情绪宣泄）。
- 只要诉求不清楚，就明确列出需要客户补充的信息，不要硬答。
- 涉及投诉、要求赔偿、要求上级介入的，一律建议转人工，不要自行承诺。""",
    # 综合坐席不预置必问项：客户诉求本身就模糊，模型逐单抽的 missing_info
    # 比固定清单准（实测"asdfghjkl"会问"具体问题描述"，固定清单只会问"具体诉求"）。
    required_info=(),
)


EXPERTS: dict[str, ExpertSpec] = {
    s.key: s for s in (LOGISTICS, REFUND, ACCOUNT, USAGE, GENERAL)
}

# 分类 → 专家 key。分类是"问题是什么"，专家是"谁来处理"，两者刻意分开：
# 以后新增"催办"分类但复用物流专家，只改这张映射表，不动专家实现。
CATEGORY_TO_EXPERT: dict[str, str] = {s.category: s.key for s in EXPERTS.values()}


def expert_for(category: str) -> ExpertSpec:
    """按分类取专家，未知分类落到综合坐席（不抛异常，链路不能断）。"""
    return EXPERTS.get(CATEGORY_TO_EXPERT.get(category, "general"), GENERAL)


def build_specialist(spec: ExpertSpec):
    """编译一个专家子图：检索 → 工具 → 草稿。

    子图 vs 主图里的 if 分支的区别（面试会问）：
    - 子图有自己的边界，可以单独 compile() 出来跑测试，不用拉起整张图；
    - 换某个领域的处置逻辑只碰这一个子图，其它专家零影响；
    - 父图只负责"派给谁"，专家内部怎么干对父图不可见（关注点分离）。
    """
    # 延迟导入：避免 nodes ← experts ← nodes 的循环导入
    from .nodes import act_node, draft_node, retrieve_node

    s = StateGraph(TicketState)
    s.add_node("retrieve", retrieve_node)
    s.add_node("act", act_node)
    s.add_node("draft", draft_node)

    s.add_edge("retrieve", "act")
    s.add_edge("act", "draft")
    s.add_edge("draft", END)

    # 入口是条件边，按需选择"全跑"还是"只重写草稿"。
    # 注意：START 只能有一个出边。早先这里同时写了 add_edge(START,"retrieve")
    # 和条件边，导致 retrieve 与 draft 并行执行、同一步写两次 trace
    # → InvalidUpdateError（LangGraph 的 last-value 通道一步只能收一个值）。
    def _entry(state: dict) -> str:
        if state.get("review_round", 0) > 0 and state.get("kb_hits"):
            return "draft"
        return "retrieve"

    s.add_conditional_edges(START, _entry, {"retrieve": "retrieve", "draft": "draft"})

    return s.compile()
