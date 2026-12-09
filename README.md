# Tickemate · 智能工单处理 Agent

一个面向电商客服场景的 Agent：工单进来后自动**分类 → 检索知识库 → 自主调用工具 → 生成回复草稿**，置信度不足时**主动转人工**并附带交接单，而不是硬答。

定位是工程实践项目，不是演示脚本：有接口层、有测试、有 CI、有 Docker、有可切换的模型与检索后端。

---

## 它能做什么

| 能力 | 说明 |
|---|---|
| 工单分类 | 五分类（物流异常 / 退款售后 / 账号问题 / 产品使用 / 其他），输出置信度 |
| 知识库检索 | 检索处置规范（37 个片段，覆盖售前/物流/退款/账号/产品），回复不带来源标注但依据全留 trace，降低编造风险 |
| 自主工具调用 | 模型根据工具说明书自己决定调哪个工具、传什么参数（非硬编码流程） |
| 置信度路由 | 置信度低于阈值 → 转人工；信息缺失 → 先追问客户 |
| 人工反馈回流 | 客服改过的草稿写回 SQLite，采纳后进入草稿 few-shot，影响下一轮回复 |
| 多轮记忆 | 显式对话历史贯穿 State/API/前端 + checkpointer 兜底，同一会话真能接着上一轮聊 |
| 接口安全 | API Key 鉴权（可开关）+ 滑动窗口限流，防匿名刷 LLM 额度 |
| 全链路可观测 | 每个节点写 `logs/trace.jsonl`，降级/异常计数经 `/health` 暴露，可回放、可统计 |
| 双视角演示页 | 访问 API 根路径即得演示首页：客服工作台看决策过程，用户门户以聊天形式体验最终效果 |

---

## 三步跑起来

```bash
pip install -r requirements-full.txt -r requirements-dev.txt
cp .env.example .env          # 填入 DEEPSEEK_API_KEY（没有 key 也能先跑）
python scripts/init_db.py     # 建库 + 灌 50 条种子工单 / 45 订单 / 12 客户画像
python -m src.graph           # 命令行跑通 3 条示例工单
```

`USE_LLM=0`（默认）时全部节点走离线兜底逻辑，**没有 API key 也能跑通完整链路**，方便你先把结构跑顺。

一键起服务：

```bash
make api          # 后端，打开 http://127.0.0.1:8000/docs
make ui           # Streamlit 控制台
# 或
docker compose up --build
```

---

## 架构

```
                         ┌─────────────┐
                         │    START    │
                         └──────┬──────┘
                                ▼
                        ┌───────────────┐
                        │   classify    │  分类 + 置信度 + 缺失信息
                        └───────┬───────┘
                                ▼
                        ┌───────────────┐
                        │   retrieve    │  知识库检索 + 订单查询
                        └───────┬───────┘
                                ▼
                        ┌───────────────┐
                        │     act       │  模型自主决定调什么工具
                        └───────┬───────┘
                                ▼
                        ┌───────────────┐
                        │    draft      │  生成回复草稿（带来源标注）
                        └───────┬───────┘
                                ▼
                        ┌───────────────┐
                        │  selfcheck    │  能不能直接发？
                        └───────┬───────┘
                   条件边 ───────┼───────► END（草稿可直接发）
                                │
              ┌─────────────────┼─────────────────┐
              ▼                 ▼                 ▼
      ┌──────────────┐  ┌──────────────┐
      │  escalate    │  │   clarify    │
      │  转人工+交接单│  │  追问客户    │
      └──────────────┘  └──────────────┘
```

路由规则（`src/graph.py::route_after_selfcheck`）：

| 条件 | 去向 | 理由 |
|---|---|---|
| 置信度 < 阈值 或 知识库无命中 | 转人工 | 宁可不答，也不编 |
| 有缺失信息 | 追问客户 | 先问清楚，别硬答 |
| 都通过 | 结束 | 草稿可直接发 |

---

## 目录结构

```
tickemate/
├── src/
│   ├── config.py        配置与模型 Provider（换模型只改环境变量）
│   ├── state.py         LangGraph State 定义
│   ├── schema.py        Pydantic 契约（自动生成 OpenAPI 文档）
│   ├── db.py            SQLite 数据访问层
│   ├── rag.py           切分 / 向量检索 / 关键词降级
│   ├── tools.py         工具集（模型看到的"说明书"就写在 docstring 里）
│   ├── prompts.py       Prompt 模板（迭代时留版本）
│   ├── nodes.py         图节点（每个节点都有离线兜底实现）
│   ├── graph.py         图组装 + 对外入口 run_ticket()
│   ├── api.py           FastAPI 服务层
│   ├── mcp_server.py    MCP Server（stdio）
│   └── logging_conf.py  结构化日志与 trace
├── ui/app.py            Streamlit 控制台
├── tests/               17 项测试（离线可跑，不花钱）
├── eval/cases.json      评测用例集
├── scripts/             建库 / 建索引
└── data/kb/             知识库（markdown，改完记得重建索引）
```

---

## 工具清单

| 工具 | 作用 | 是否模型可自主调用 |
|---|---|---|
| `search_knowledge_base` | 检索处置规范片段 | 是 |
| `get_order_status` | 查订单物流状态 | 是 |
| `get_customer_profile` | 查客户等级与历史工单量 | 是 |
| `get_ticket_stats` | 工单分类分布统计 | 是 |
| `escalate_to_human` | 生成转人工交接单 | 否（图节点，不给模型调） |

工具的入参出参写在 `src/tools.py` 的 docstring 里 —— 那段文字就是模型看到的说明书，写不清模型就会调错。

---

## 关键环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `USE_LLM` | `0` | `0` 离线兜底；`1` 接真实模型 |
| `DEEPSEEK_API_KEY` | — | 模型密钥，只放 `.env`，不进仓库 |
| `CONFIDENCE_THRESHOLD` | `0.6` | 转人工阈值 |
| `EMBEDDING_BACKEND` | `auto` | `auto`/`minilm`/`keyword`，向量装不上自动降级 |
| `TOP_K` | `3` | 检索返回条数 |
| `HF_ENDPOINT` | — | 国内下载 embedding 模型慢时填 `https://hf-mirror.com` |

---

## 开发进度

> 全部 10 天计划已完成，并完成企业级 Agent 加固：37 项测试全绿、26 条主评测 + 20 条独立检索评测通过。

| 天 | 任务 | 状态 |
|---|---|---|
| Day 0 | 工程外壳：目录、配置、测试、CI、Docker | ✅ |
| Day 1 | LangGraph 入门 + 空壳全链路 + 仓库初始化 | ✅ |
| Day 2 | 数据层 + 4 个工具 + 单测 | ✅ |
| Day 3 | Chroma 向量检索 + 切分调优 | ✅ |
| Day 4 | 接真实模型：分类 / 草稿 / 自主工具调用 | ✅ |
| Day 5 | 置信度路由 + 多轮记忆 + 反馈回流 | ✅ |
| Day 6 | FastAPI + Streamlit + trace | ✅ |
| Day 7 | 20 条评测集 + 回归测试 | ✅ |
| Day 8 | MCP Server + Docker 验证 + README 收尾 | ✅ |
| Day 9 | 缓冲 / 全量回归 | ✅ |
| v0.7 | 企业级加固：真多轮 / 鉴权限流 / LLM 自检 / 检索评测 / 反馈闭环 / 异常治理 / SQLite WAL / 前后端分离 | ✅ |

---

## 测试

```bash
make test          # 或 python -m pytest -q
```

测试全部走离线兜底（不调模型、不花钱、断网也能跑），CI 里也是这个模式。

三套评测脚本（同一口径 `USE_LLM=0 EMBEDDING_BACKEND=keyword`）：

```bash
python eval/run_eval.py         # 主评测：分类/检索命中/转人工，26 条
python eval/retrieval_eval.py   # 检索质量：独立标注 20 条，recall@3=100% / MRR=0.9
python eval/feedback_eval.py    # 反馈闭环 A/B（真实效果需 USE_LLM=1）
```

---

## 企业级 Agent 加固（v0.7）

针对工程师视角锐评出的致命伤/短板/瑕疵，逐项补齐：

| 问题（锐评原文） | 处理 |
|---|---|
| Function Calling 结果没进草稿 | `tool_results` 数据通路 + 参数纠偏 + 回归测试 |
| 多轮记忆是假的 | 显式对话历史贯穿 State/API/前端，分类与草稿接续上下文 |
| 无鉴权无限流 | API Key 白名单（可开关）+ 滑动窗口 QPM/日额度，防刷 LLM 额度 |
| 自检是规则不是模型 | LLM-as-judge 事实一致性校验（防编造数字/时效），异常降级规则版 |
| RAG 是字符重合 | 独立检索评测（recall@3/MRR/precision@3）+ 领域同义词扩展，口语召回 45%→100% |
| 评测集自己出题自己答 | 扩充至 26 条含对抗/边界用例；检索评测集独立标注视角 |
| 反馈回流死循环 | 采纳质量闸门 + 草稿消费人工修正 few-shot + A/B 效果对比 |
| 异常全吞 | 降级统一走结构化日志 + 计数告警（`/health` 可查） |
| SQLite 单文件并发风险 | WAL + busy_timeout，接口层已抽象便于切 PostgreSQL |
| `days` 参数是摆设 / HTML 内嵌 | `days` 按时间真过滤；HTML 拆到 `web/demo.html` 前后端分离 |

---

## 已知问题与取舍

1. **离线模式用关键词检索 + 同义词扩展**：无模型环境下用 bigram + 领域同义词兜底，独立标注集 recall@3 已达 100%；真向量检索（Chroma + 重排）仍是生产首选，`EMBEDDING_BACKEND=auto` 可开启，但需下载约 90MB 本地模型。
2. **离线分类是规则匹配**：不配模型 key 时只识别典型关键词；配 `DEEPSEEK_API_KEY` 后切换为模型语义分类。
3. **生产多实例需换 PostgreSQL + Redis 限流**：当前 SQLite WAL / 进程内限流是单机演示口径；`db.py` 与 `security.py` 的接口已抽象，替换实现不影响上层调用。
4. **鉴权默认关闭**：公网演示链接开箱可用，靠限流防滥用；生产环境设 `AUTH_ENABLED=1` 并配 `API_KEYS` 白名单。

---

## 常见问题

**没有 API key 能跑吗？** 能。`USE_LLM=0` 时全流程走离线兜底，链路完整可演示。

**为什么不直接用向量库？** 向量库是默认项，`EMBEDDING_BACKEND=auto` 会优先用；只有在模型下载失败时才降级到关键词检索 —— 这是为了避免在环境问题上卡掉一整天。

**DeepSeek 没有 embedding 接口怎么办？** 检索用的是 Chroma 默认的本地 ONNX 模型，不依赖任何厂商的 embedding API。
