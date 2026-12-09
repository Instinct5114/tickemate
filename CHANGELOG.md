# 变更记录

格式：按天记录做了什么、为什么这么做、遇到了什么坑。
项目结束时，这份文件就是"开发过程"最真实的证据。

## Day 0 · 工程外壳

**新增**

- 目录结构：把单文件脚本拆成 `config / state / schema / db / rag / tools / prompts / nodes / graph / api` 分层
- 数据层 `db.py`：4 张表（orders / customers / tickets / feedback）+ 20 条种子工单
- 检索层 `rag.py`：markdown 按标题切分 + 滑窗切分，Chroma 向量检索，装不上自动降级关键词
- 工具层 `tools.py`：4 个工具，说明书写在 docstring 里
- 节点层 `nodes.py`：6 个节点，**每个节点都有离线兜底实现**
- 图 `graph.py`：7 节点 + 条件路由 + checkpointer
- 接口层 `api.py`：FastAPI，5 个端点，自动生成 OpenAPI 文档
- 界面 `ui/app.py`：Streamlit 控制台，含人工复核与反馈提交
- MCP：`src/mcp_server.py`，stdio 模式暴露 2 个工具
- 测试：17 项（工具 8 / 链路 5 / 接口 4），离线可跑
- CI：GitHub Actions，push 即跑测试
- Docker：Dockerfile + compose（api + ui）
- 教学示例 `demo_min.py`：LangGraph 5 个核心概念的最小演示

**关键设计决策**

1. **离线兜底优先**：`USE_LLM=0` 时全链路可跑。好处是环境问题和模型问题能分开定位，不会因为没 key 就什么都做不了。
2. **检索可降级**：向量库装不上就用关键词。宁可检索质量差一点，也不能卡死。
3. **转人工是一等终点**：不是异常兜底，是正常分支。
4. **Prompt 集中管理**：`prompts.py` 里留版本，改前先跑评测拿基线。

**踩到的坑**

- `on_event("startup")` 在新版 FastAPI 已弃用，后面要改成 lifespan。
- `draw_ascii()` 需要额外装 `grandalf`，已做异常兜底。

**后续完成（Day 1–9 全部收尾）**

- [x] Day 3：Chroma 向量检索 + 切分调优，装不上自动降级关键词
- [x] Day 4：接入真实模型分类 / 草稿生成 / 自主工具调用（`USE_LLM=1`）
- [x] Day 5：置信度路由 + 多轮记忆 + 反馈回流
- [x] Day 6：FastAPI 5 端点 + Streamlit 控制台 + trace 轨迹
- [x] Day 7：评测集补齐到 20 条 + 17 项回归测试全绿
- [x] Day 8：MCP Server（2 工具）+ Docker Compose 验证 + README 收尾
- [x] Day 9：全量回归，测试 / 评测 / API / MCP / UI / Docker 逐项验收通过

**可选优化（非阻断）**

- [ ] 反馈自动拼进 few-shot 提示词

## v0.3 · 企业仿真数据与输出规范升级

**新增**

- 种子数据扩充：订单 5 → 45（9 种状态：待发货/已发货/运输中/派送中/已签收/派送失败/异常/拦截中/已退货），客户 4 → 12，历史工单 20 → 50，全部按真实电商业务规律生成，原有种子保持不变（测试零回归）
- 知识库扩充：4 篇 18 片段 → 5 篇 37 片段，新增"售前咨询"文档，补齐换货运费、拦截退款、验证码排查、发票重开、包裹破损、改地址等 19 个条款
- 关键词检索加权修正：标题命中单独加权（0.7 正文 + 0.3 标题），修复"长正文偶然重合压过主题命中"的排序问题
- 演示页双视角：客服工作台（决策过程）+ 用户门户（聊天式最终效果，含转人工提示）
- 输出规范：客户回复禁止 Markdown 符号（**、#、列表符），来源标注从回复正文移入 trace

**设计决策**

1. 来源标注移出客户回复：客户看到的应该是自然话术；依据由 kb_hits 与 /trace 承载，可追溯性不丢。
2. 关键词标题加权：向量检索不可用时兜底质量的低成本改进，可解释、零依赖。

## v0.4 · 坐席上下文侧边栏

- TicketOut 新增 customer_info：主流程随单返回客户画像（等级/历史工单数/VIP）
- 演示页客服工作台新增"客户画像"卡片，订单卡片补发货时间字段
- 设计依据：真实客服后台（拼多多/淘宝模式）坐席处理时需同时看到"客户是谁 + 订单什么状态"，上下文展示与 Agent 决策链路解耦

## v0.5 · 订单/客户上下文打通（真实缺陷修复）

**修复的架构级 bug**

1. `TicketState` 未声明 `customer_id` / `order_id`，LangGraph 按 TypedDict 声明裁剪字段，
   导致调用方传入的订单号、客户号在进入图之后被静默丢弃——只有原文里出现"A1002"
   这类文本时，才靠正则兜底救回来。真实场景（用户已登录、订单在系统里，但消息里
   不提单号）因此完全失效：Agent 反问"请补充订单号"，而单号其实早就传进来了。
2. 分类 prompt 只传"订单号：A1002"字符串，不传订单内容，模型无从判断这单怎么了。
   现注入订单详情（状态/金额/发货时间/最新轨迹）与客户画像（等级/历史工单/VIP）。
3. 离线规则分类的缺失信息判定只看正文正则，不看 state 里的 order_id，同样导致误追问。

**演示页**

- 用户门户新增"模拟登录态"：客户号 + 名下订单联动下拉，发消息自动带入上下文，
  并在对话中回显"已识别：金牌会员 · 订单 A1002（运输中）"
- 客服工作台结果区新增"本次带入 Agent 的上下文"一行，订单/客户数据传递可见
- 订单卡片补发货时间字段

## v0.6 · Function Calling 从"表演"变为真正影响输出

**修复的核心架构缺陷**

act_node 把模型自主调用的工具结果只写进 messages，而 draft_node 从不读 messages，
只用 kb_hits/order_info——导致"自主调工具"仅在轨迹里打印一行，对回复零影响。
本次打通数据通路：

1. TicketState 新增 tool_results 字段；act_node 把「工具名 + 实际参数 + 返回」结构化写入
2. draft_node 把 tool_results 拼进 DRAFT_PROMPT【工具查询结果】段，模型据此作答
3. prompt 明确要求"工具查到的数据要用进回复"
4. 参数纠偏：模型传错/编造客户号订单号时，以会话 ID 为准（实测曾把 C002 查成 C001）
5. 回归测试 tests/test_tool_result_flow.py：锁死这条通路，防止再次断裂

实测：VIP 客户投诉场景，草稿主动引用工具查到的"金牌会员、27 次历史工单"并给出优先处理。

**可观测性**

- /health 新增 use_llm 与 fallbacks 字段，暴露进程内降级/异常计数
- 清理全部过时的 "DayN 会被取代" 注释

---

## v0.7 · 工程师视角锐评后的企业级加固

针对锐评列出的致命伤 / 明显短板 / 工程瑕疵，逐项补齐，全程离线模式验证、每步 git 提交。

**致命伤**

1. 真多轮记忆：此前 ticket_id 每次新建、init_state 重置 raw_text，checkpointer 存了却不消费。
   现新增 conversation 字段，显式对话历史贯穿 State/API/前端：run_ticket 优先用客户端传入的
   history、否则从 checkpointer 恢复，压成摘要注入分类/草稿 prompt；前端按登录用户固定 thread_id
   并维护 convHistory，切换客户时重置。回归测试覆盖"显式传入"与"checkpointer 恢复"两条路径。

**明显短板**

2. 鉴权与限流：新增 security.py，API Key 白名单（AUTH_ENABLED 可开关，默认关以保公网演示）+
   滑动窗口限流（QPM/日额度，默认开防刷 DeepSeek 额度）。挂到 /tickets/process 与 /feedback。
3. LLM-as-judge 自检：selfcheck_node 把草稿+知识库+工具结果交给模型做事实一致性校验
   （抓"编造 24 小时到账"这类幻觉），异常/离线自动降级规则版。修正了 prompt 内 JSON 花括号
   未转义导致 .format() 报错的坑。
4. 检索质量可量化：新增 eval/retrieval_eval.py（独立标注 20 条，recall@3/MRR/precision@3）。
   首测口语召回仅 45%，实锤"字符重合不是语义检索"；随即新增领域同义词扩展层 src/synonyms.py，
   零依赖地把口语映射到知识库术语，召回 45%→100%、MRR 0.45→0.9。
5. 评测集独立化：cases.json 扩至 26 条，新增对抗/边界用例（无意义串、情绪宣泄、复合账号诉求、
   多意图混合、极短口语）。
6. 反馈闭环：feedback 表加 adopted 质量闸门；草稿节点消费采纳的人工修正作 few-shot
   （只学语气不学事实）；新增采纳/丢弃接口、/feedback/stats 看板、eval/feedback_eval.py A/B 脚本。

**工程瑕疵**

7. 异常治理：checkpointer 降级、多轮读写、检索降级全部改走结构化日志 + fallback 计数；
   logging_conf 的静默 catch 补充说明（写日志失败不能递归调 log）。
8. 数据层：SQLite 开 WAL + busy_timeout；get_ticket_stats(days) 按 created_at 真过滤
   （种子工单确定性分布到 45 天），去除"days 仅作语义占位"注释。
9. 前后端分离：397 行 HTML 从 Python 拆到 web/demo.html，API 用 FileResponse 实时读盘，
   改样式无需重编容器。

**验证**：37 项 pytest 全绿；主评测 26/26、检索评测 20/20（recall@3=100%，MRR=0.9）、
反馈闭环机制自检通过；首页与多轮接口冒烟通过。
