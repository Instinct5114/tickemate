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
