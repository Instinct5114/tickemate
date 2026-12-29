# Tickemate · 智能工单处理 Agent

一个面向电商客服场景的 Agent：工单进来后自动**分类 → 检索知识库 → 自主调用工具 → 生成回复草稿**，置信度不足时**主动转人工**并附带交接单，而不是硬答。

定位是工程实践项目，不是演示脚本：有接口层、有测试、有 CI、有 Docker、有可切换的模型与检索后端。

---

## 它能做什么

| 能力 | 说明 |
|---|---|
| 多 Agent 编排 | 分诊 Supervisor 按分类派单给 5 个领域专家子图，各专家工具权限与岗位规范独立 |
| 生成-审核分离 | 独立审核 Agent（Critic）做事实一致性校验，判不合格可**打回专家重写**（有收敛上限） |
| 工单分类 | 五分类（物流异常 / 退款售后 / 账号问题 / 产品使用 / 其他），输出置信度 |
| 知识库检索 | 混合检索（千问 text-embedding-v4 向量 + bigram 关键词，RRF 融合），38 个片段覆盖售前/物流/退款/账号/产品；回复不带来源标注但依据全留 trace，降低编造风险 |
| 自主工具调用 | 模型根据工具说明书自己决定调哪个工具、传什么参数（非硬编码流程） |
| 置信度路由 | 置信度低于阈值 → 转人工；信息缺失 → 先追问客户 |
| 人工反馈回流 | 客服改过的草稿写回 SQLite，采纳后进入草稿 few-shot，影响下一轮回复 |
| 多轮记忆 | 显式对话历史贯穿 State/API/前端 + checkpointer 兜底，同一会话真能接着上一轮聊 |
| 接口安全 | API Key 鉴权（可开关）+ 滑动窗口限流，防匿名刷 LLM 额度 |
| 全链路可观测 | 每节点写 `logs/trace.jsonl`；`/health` 暴露降级计数与缓存命中率；`/metrics` 出 Prometheus 指标 |
| 结果缓存 | 纯政策咨询（无订单/无工具结果）命中缓存直接返回，省一次模型调用 |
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
docker compose up -d --build
```

### Docker 部署与"更新到最新"

**先说清楚一件事：`git push` 不会改变任何正在运行的容器。** GitHub 是代码托管，Docker 是运行态，两者之间没有任何自动连线——中间那一步必须有人做。三条路，按场景选：

| 场景 | 命令 | 耗时 | 适合 |
|---|---|---|---|
| **A. 有 CI 镜像（推荐）** | `docker compose pull && docker compose up -d` | 秒级 | 服务器部署、多台机器 |
| **B. 本机有源码** | `git pull && docker compose up -d --build` | 分钟级 | 改完代码立刻看效果 |
| C. 只改了 `.env` | `docker compose up -d`（不用 `--build`） | 秒级 | 换 key、调阈值 |

镜像地址：**`ghcr.io/instinct5114/tickemate`**（公开，匿名可拉），由 `.github/workflows/docker.yml` 在每次推送 main 时构建并发布，标签 `latest` / `sha-<7位>` / `v*`。发布后 CI 会立刻把镜像拉回来跑一遍冒烟，断言 `/health` 200 且 `build.git_sha` 与本次提交一致。**用 A 路线的好处是：跑起来的那个镜像，就是 CI 里冒烟测过的那个**，不会出现"服务器上 pip 装出来一版、CI 测的是另一版"。

**怎么确认容器里到底是不是最新的**：每个镜像都把提交号烤进去了，`/health` 直接能看：

```bash
curl -s localhost:8000/health | python3 -m json.tool | grep -A3 '"build"'
# "build": { "version": "0.12.0", "git_sha": "519bfaf0", "build_time": "2026-..." }
```

对不上就说明没更新成功，别再从日志里猜。`docker compose ps` 看健康状态，`docker compose logs -f api` 看启动过程。

> **注**：`docker compose config` 会把 `.env` 里的密钥明文打出来，截图贴群里前先过滤。

---

## 架构

**多 Agent 结构：分诊 Supervisor → 领域专家子图 → 独立审核 Agent（可打回重写）**

```
                          ┌──────────────┐
                          │    START     │
                          └──────┬───────┘
                                 ▼
                     ┌───────────────────────┐
                     │   triage（Supervisor） │  只派单：分类 + 置信度 + 缺失信息
                     └───────────┬───────────┘
              条件边（按分类派单）  │
   ┌───────────┬───────────┬────┴──────┬───────────┐
   ▼           ▼           ▼           ▼           ▼
┌────────┐┌────────┐┌──────────┐┌────────┐┌─────────┐
│logistics││ refund ││ account  ││ usage  ││ general │  ← 5 个专家子图
└───┬────┘└───┬────┘└────┬─────┘└───┬────┘└────┬────┘    每个 = retrieve→act→draft
    └─────────┴──────────┴──────────┴──────────┘        各有独立工具权限/岗位规范
                                 ▼
                     ┌───────────────────────┐
                     │  review（Critic）      │  独立审核：事实一致性 + 能否直接发
                     └───────────┬───────────┘
               条件边（四种走向）  │
   ┌──────────────┬──────────────┼──────────────┐
   ▼              ▼              ▼              ▼
打回专家重写    转人工        追问客户        END
（≤MAX_REVIEW_  （不可修）    （缺信息）   （草稿可直接发）
  ROUND 次后转人工）
```

路由规则（`src/graph.py::route_after_review`）：

| 条件 | 去向 | 理由 |
|---|---|---|
| 审核不合格，但知识库有命中且置信度过线 | **打回专家重写** | 属于"能改好"的内容问题 |
| 审核不合格，且无命中或置信度低 | 转人工 | 知识库没覆盖，重写也是编的 |
| 合格但有缺失信息 | 追问客户 | 先问清楚，别硬答 |
| 合格且信息齐 | 结束 | 草稿可直接发 |

**为什么这里拆多 Agent（而不是堆技术栈）**

| 理由 | 具体落地 |
|---|---|
| 处置规范互斥，一个 prompt 会互相稀释 | 每个专家有自己的 `persona`（退款讲时效口径、物流讲轨迹与赔付、账号讲核验、产品讲步骤） |
| 工具权限该分级（最小权限） | 账号专家**绑不上** `get_order_status`，产品专家只绑知识库，从工具层杜绝越权读订单金额 |
| 生成与审核必须分离（Generator-Critic） | `draft` 与 `review` 是两个角色、两套标准，审核判不合格能打回重写，且有收敛上限 `MAX_REVIEW_ROUND` |

> 注意：这里没有引入 CrewAI / AutoGen。用 LangGraph 子图 + 条件边就能表达同样的角色分离，
> 且每个专家子图可单独编译、单独测试、单独替换——可控性比框架黑盒更重要。

---

## 目录结构

```
tickemate/
├── src/
│   ├── config.py        配置与模型 Provider（换模型只改环境变量）
│   ├── state.py         LangGraph State 定义
│   ├── schema.py        Pydantic 契约（自动生成 OpenAPI 文档）
│   ├── db.py            SQLite 数据访问层
│   ├── rag.py           切分 / 向量检索 / 关键词 / 混合检索(RRF)
│   ├── tools.py         工具集（模型看到的"说明书"就写在 docstring 里）
│   ├── prompts.py       Prompt 模板（迭代时留版本）
│   ├── nodes.py         图节点（每个节点都有离线兜底实现）
│   ├── experts.py       多 Agent 注册表：5 个专家的工具权限/知识域/岗位规范 + 子图编译
│   ├── graph.py         图组装 + 对外入口 run_ticket()
│   ├── api.py           FastAPI 服务层
│   ├── security.py      API Key 鉴权 + 滑动窗口限流
│   ├── pii.py           PII 脱敏（手机/身份证/银行卡/邮箱）
│   ├── cache.py         结果缓存（LRU + TTL + 近重复，只缓存纯政策问答）
│   ├── metrics.py       零依赖 Prometheus 指标（文本暴露格式）
│   ├── synonyms.py      领域同义词扩展（提升口语查询召回）
│   ├── mcp_server.py    MCP Server（stdio）
│   └── logging_conf.py  结构化日志与 trace
├── web/demo.html        双视角演示页（前后端分离，改样式不用重编）
├── ui/app.py            Streamlit 控制台
├── tests/               146 项测试（离线可跑，不花钱；其中 3 项需 mcp 可选依赖，未装则 skip）
├── eval/cases.json      主评测集（26 条，含对抗/边界）
├── eval/retrieval_cases.json  独立标注的检索评测集（20 条）
├── scripts/             建库 / 建索引 / embedding 自检
├── docker/entrypoint.sh 容器启动前准备（补知识库、缺索引就建）
├── .github/workflows/   ci.yml（测试）+ docker.yml（构建发布到 GHCR 并冒烟）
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

**多 Agent 下的工具权限矩阵（最小权限原则）**

| 专家 | search_knowledge_base | get_order_status | get_customer_profile | get_ticket_stats |
|---|---|---|---|---|
| 物流专家 | ✅ | ✅ | ✅ | — |
| 退款售后专家 | ✅ | ✅ | ✅ | — |
| 账号安全专家 | ✅ | — | ✅ | — |
| 产品支持专家 | ✅ | — | — | — |
| 综合坐席 | ✅ | — | ✅ | — |

`get_ticket_stats` 不进任何专家的默认工具集：它是运营侧聚合查询，不是单张工单该做的事。
账号专家绑不上订单工具，是从**工具绑定层**杜绝越权，比在 prompt 里写"请不要查订单"可靠。

---

## 关键环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `USE_LLM` | `0` | `0` 离线兜底；`1` 接真实模型 |
| `DEEPSEEK_API_KEY` | — | 模型密钥，只放 `.env`，不进仓库 |
| `CONFIDENCE_THRESHOLD` | `0.6` | 转人工阈值 |
| `EMBEDDING_BACKEND` | `auto` | `auto`/`hybrid`/`qwen`/`keyword`/`minilm`；auto = 有 key 走 hybrid，无 key 走 keyword |
| `EMBEDDING_API_KEY` | — | 千问（百炼）API Key，**配了才会走向量检索** |
| `EMBEDDING_BASE_URL` | 百炼 compatible-mode | 换 OpenAI/智谱/硅基流动只改这一个 |
| `EMBEDDING_MODEL` | `text-embedding-v4` | 向量模型名 |
| `EMBEDDING_DIM` | `1024` | 向量维度，必须与建库一致（改了就自动重建） |
| `TOP_K` | `3` | 检索返回条数 |
| `MAX_REVIEW_ROUND` | `1` | 审核 Agent 允许打回重写的次数（1 = 最多两版草稿） |
| `CACHE_ENABLED` | `1` | 结果缓存开关（只缓存无订单上下文的纯政策问答） |
| `CACHE_TTL` / `CACHE_SIZE` | `600` / `256` | 缓存过期秒数 / 最大条数（LRU 淘汰） |
| `AUTH_ENABLED` | `0` | 接口鉴权开关，生产置 `1` 并配 `API_KEYS` |
| `RATE_LIMIT_QPM` / `RATE_LIMIT_DAY` | `30` / `1000` | 每客户端每分钟 / 每日请求上限 |
| `LLM_TIMEOUT` / `LLM_MAX_RETRIES` | `30` / `2` | 模型调用超时秒数与重试次数 |
| `HF_ENDPOINT` | — | 国内下载 embedding 模型慢时填 `https://hf-mirror.com` |

---

## 开发进度

> 全部 10 天计划已完成，并完成两轮企业级加固（v0.7 / v0.8 / v0.9）与 10 项企业级改造（进行中，已完成第①~⑦项）：**223 项单元测试全绿**（装了 `mcp` 时；未装则 220 passed + 1 skipped——`test_mcp.py` 整模块跳过，属预期，装 `pip install -r requirements-full.txt` 即恢复 223），另有 **7 项真实 PG/Redis 集成测试**（`pytest -m integration`，CI 用 service containers 跑）、26 条主评测 + 20 条独立检索评测 + 18 条对抗难例通过。第⑤项提供项目内一键启动真实 PG/Redis/PostgresSaver/Redis 限流与双实例联调脚本；第⑥项提供成本分级路由、token/费用归因与 ROI 基线对比；第⑦项提供默认鉴权、全量审计哈希链、数据留存/主体删除与一键合规自检（见下方对应章节）。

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
| v0.8 | 多 Agent：分诊 Supervisor + 5 专家子图（工具权限隔离）+ 独立审核（打回重写回环） | ✅ |
| v0.9 | 企业级补强：LLM 超时重试 / PII 脱敏 / `/metrics` / 结果缓存 / act 无效调用收敛 | ✅ |

---

## 测试

```bash
make test          # 或 python -m pytest -q
```

测试全部走离线兜底（不调模型、不花钱、断网也能跑），CI 里也是这个模式。

三套评测脚本（同一口径 `USE_LLM=0 EMBEDDING_BACKEND=keyword`）：

```bash
python eval/run_eval.py         # 主评测：分类/检索命中/转人工，26 条
python eval/retrieval_eval.py        # 检索质量：20 条独立标注，recall@3=100% / MRR=0.975
python eval/retrieval_eval.py -v     # 逐条打印"问了什么 → 命中什么 → 对不对"（验收时用）
python eval/feedback_eval.py    # 反馈闭环 A/B（真实效果需 USE_LLM=1）
```

### 真实 PG/Redis 本地复现（第⑤项）

一条命令起全栈（含 PostgreSQL 16 + Redis 7 + 开发同步 api/ui）：

```bash
scripts\dev_sync.bat start   # Windows；内部先 docker compose ... build，再 up -d
# 或：docker compose -f docker-compose.yml -f docker-compose.dev.yml build
#     docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d
```

`docker-compose.dev.yml` 会把 api/ui 的镜像覆盖为本地 `tickemate:dev`（含 `requirements-prod.txt` 的 PG/Redis 驱动），并把容器内 DSN 固定指向 `postgres:5432` / `redis:6379`，不会误用 GHCR 旧镜像或继承 `.env` 里的 `127.0.0.1`。`update` 仅在检测到 `Dockerfile` / `requirements*` / `docker-compose*.yml` 变化或本地镜像缺失时自动重建，日常改源码仍靠 bind mount 热重载。

> 刻意不用 `up -d --build`：Compose 会先把本地 tag `tickemate:dev` 解析成 `docker.io/library/tickemate:dev` 去远端查 manifest，网络不通时报 `failed to resolve reference`，即使随后构建成功也会留一行吓人的 Error。分成 `build` + `up -d` 两步就没有这个误报。
> dev 模式 api 设了 `PRECACHE_KB=0`（不在启动阻塞构建向量索引），健康检查 `start_period=120s`、`retries=12`，ui 对 api 用 `service_started`——避免 Windows 上 `--reload` + bind mount 启动慢，api 被判 unhealthy 后 ui 报 `dependency failed to start`。改了知识库 md 用 `scripts\dev_sync.bat reindex` 显式重建索引。
>
> **Windows CRLF 防护**：git 在 Windows 默认 `core.autocrlf=true`，会把 `docker/entrypoint.sh` 检出成 CRLF，容器 shebang 变成 `#!/usr/bin/env bash\r`，直接 `env: 'bash\r': No such file or directory` / `Restarting (127)`。项目内 `.gitattributes` 强制 `*.sh text eol=lf`；`Dockerfile` 构建时再 `sed -i 's/\r$//'` 且用 `ENTRYPOINT ["bash", "/app/docker/entrypoint.sh"]` 绕开 shebang；`scripts\dev_sync.bat` 在 build 前调用 `python scripts\fix_eol.py` 就地修复已有工作区。三层防线保证旧 clone 也能通过一次 `update` 自动修好。

`docker compose ps` 应见 `postgres`、`redis`、`api`、`ui` 四个容器 healthy。
`curl -s http://127.0.0.1:8000/health` 应见四项真实后端且 `degraded_reason` 全为空：

```
storage.backend=postgres  checkpointer_info.backend=postgres
cache.backend=redis       rate_limit.backend=redis
```

CI 等价的真实集成测试（也可以在你本机跑，连 compose 起的实例）：

```bat
scripts\dev_sync.bat deps                      :: 一键装齐宿主机 psycopg/redis 驱动并自检连通性
:: 或：pip install -r requirements-dev.txt && python scripts\check_prod_deps.py
set DB_BACKEND=postgres
set CACHE_BACKEND=redis
set CHECKPOINTER=postgres
set RATE_LIMIT_BACKEND=redis
set DATABASE_URL=postgresql://tickemate:tickemate@127.0.0.1:5432/tickemate
set REDIS_URL=redis://127.0.0.1:6379/0
pytest -q -m integration tests\integration     :: 预期 6 passed
```

> PG/Redis 服务端由 `docker compose` 提供（映射到宿主机 5432 / 6379），**无需在 Windows 本机安装 PostgreSQL/Redis 服务端**。但宿主机跑 `pytest` 的 Python 环境必须装 `psycopg[binary]` / `psycopg-pool` / `redis` / `langgraph-checkpoint-postgres`，`requirements-dev.txt` 已通过 `-r requirements-prod.txt` 全部带上，一条 `scripts\dev_sync.bat deps` 装齐并实测连通 PG/Redis。**显式指定 `DB_BACKEND=postgres` / `CACHE_BACKEND=redis` / `CHECKPOINTER=postgres` / `RATE_LIMIT_BACKEND=redis` 时，缺驱动或连不上会直接启动失败并报明确原因，绝不退回 SQLite/内存**；集成测试同样以 `pytest.fail` 硬失败，不以 skip 掩盖缺驱动。Docker 镜像已自带生产驱动，无需改动。

双实例联调脚本（自动起两个 uvicorn 实例，共享同一 PG/Redis，验证跨实例限流、PostgresSaver 多轮记忆、Redis 缓存，跑完自动清理）：

```bash
python scripts/verify_prod_stack.py
# 预期：A/B 两实例四项后端生效；qpm=3 时 A:200 A:200 B:200 B:429；
#       PG checkpoints 中 conversation 条数=4；✓ 全部通过并清理
```

### 成本分级路由（第⑥项）

按复杂度/风险/客户等级分流模型调用，省掉最贵的「草稿生成 + 自主工具调用」，
分诊与审核（Supervisor / Critic）在 `USE_LLM=1` 时始终保留：

| 档位 | 触发条件 | 模型与调用 |
|---|---|---|
| `cheap`（balanced 默认） | 纯政策 FAQ、高置信 KB 命中、无订单/风险/多轮 | 草稿用 `COST_CHEAP_MODEL`，跳过 act，分诊/审核用标准模型 |
| `rule` | 同上 + `COST_ROUTING_MODE=aggressive` / `always_rule` | 草稿走模板（0 生成调用）、跳过 act，token 显著更低 |
| `standard` | 金额/赔付/投诉等风险词、VIP/金牌、订单或客户号、多轮、审核打回、证据锚定失败 | 全链路标准模型 + 自主工具调用 |

真实 token 与按单价表估算的费用（元/百万 token，可由 `COST_PRICE_JSON` 覆盖；
未收录模型不猜价）写入 `cost_events` 与 `decisions`，并在 `/metrics` 暴露
`tickemate_llm_tokens_total`、`tickemate_estimated_cost_cny_total`、
`tickemate_cost_route_total`。

**ROI 可观测**：`GET /cost/roi`（`/cost/stats` 也内嵌 `roi` 字段）给出相对
`always_standard` 的量化节省。基线口径不虚报——用同一统计窗口内 `standard` 档
决策的**每单实测均值**（token / 费用 / 调用数）乘以各档工单数，得到"这些工单
如果全走标准档会花多少"，再与实际值相减，输出 `by_tier` 明细、`tier_share`、
`saved_tokens`、`saved_cost_cny`、`saving_rate`、`saved_llm_calls`。没有
`standard` 档样本时 `baseline.available=false`，所有节省字段为 `null` 而非猜数；
**仅统计有成本归因的决策**，改造前的历史决策单列 `unattributed_decisions`
披露、不混入基线制造虚假节省；节省率可以为负（如实披露某档反而更贵）。`/metrics` 同时暴露
`tickemate_cost_saving_rate`、`tickemate_estimated_cost_saved_cny`（gauge，取最近
一次看板拉取窗口的聚合结果）。

**小模型是否真的生效**：`COST_CHEAP_MODEL` 留空时跟随 `MODEL_NAME`，此时 cheap
档靠"跳过 act / 自主工具调用"省调用次数，不靠换模型；要看换模型的效果，
把 `COST_CHEAP_MODEL` 配成便宜模型、`MODEL_NAME` 配成强模型（例如
`COST_CHEAP_MODEL=deepseek-chat` + `MODEL_NAME=deepseek-reasoner`），
`/cost/roi` 的 `cheap_model_is_distinct` 与 `/health.cost_routing` 会如实披露。

```bash
# /health 披露真实路由配置；/tickets/process 返回 cost 字段
curl -s http://127.0.0.1:8000/cost/stats   # 含 roi 字段
curl -s http://127.0.0.1:8000/cost/roi
curl -s http://127.0.0.1:8000/decisions/{decision_id}   # 含 cost_events 明细

# 一键真实联调（起 balanced / always_rule / always_standard 三实例，
# 共享 compose 的 PG/Redis 与真实 DeepSeek；第三实例产生真实基线并验证 ROI）
DATABASE_URL=postgresql://tickemate:tickemate@127.0.0.1:5432/tickemate \
REDIS_URL=redis://127.0.0.1:6379/0 \
python scripts/verify_cost_routing.py
```

### 安全合规（第⑦项）

默认安全、全量留痕、可删可查、可量化自检：

| 能力 | 实现 |
|---|---|
| 鉴权默认开 | `AUTH_ENABLED=1`，白名单为空拒绝启动；`hmac.compare_digest` 常量时间比对；支持 `X-API-Key` / `Authorization: Bearer`；全局依赖防漏挂，仅 `/`、`/health`、`/metrics`、`/docs` 公开 |
| CORS 收敛 | `CORS_ALLOW_ORIGINS` 默认仅本机演示来源，不再 `*`，`allow_credentials=False` |
| 全量审计 | HTTP 中间件统一写 `audit_events`，含 actor/key 指纹、IP 指纹、动作、目标、状态、脱敏摘要；每行 `row_hash` 串成哈希链，PG 用事务级 advisory lock 保证多实例并发不断链 |
| 数据留存/删除 | `DATA_RETENTION_DAYS=90`、`AUDIT_RETENTION_DAYS=365`；`POST /compliance/purge` 默认 `dry_run=true`；`POST /compliance/delete-subject?ticket_id=...` 按主体删除业务数据并保留删除审计 |
| PII 与密钥脱敏 | 入口 `mask_pii` 覆盖手机号/身份证/银行卡/邮箱及 `sk-`/`ghp_`/`Bearer` 凭证；审计与人工反馈/备注入口二次脱敏；`/compliance/check` 扫描库内明文命中 |
| 合规自检 | `GET /compliance/check` 固定输出 9 项清单（每项含证据/跳过理由与失败修复动作）；dev 本地后端为 8 项实测 + `prod_backends_real` 标记 `skipped`（不适用），启用真实 PG/Redis 后 9/9 全实测；`/compliance/audit-verify` 验链；`/audit/events` 查流水 |

```bat
:: 已开启鉴权时，所有业务请求带 API_KEYS 中的 key
curl -s -H "X-API-Key: change-me-in-prod" http://127.0.0.1:8000/compliance/check
curl -s -H "X-API-Key: change-me-in-prod" http://127.0.0.1:8000/compliance/audit-verify
curl -s -H "X-API-Key: change-me-in-prod" "http://127.0.0.1:8000/audit/events?limit=20"
curl -s -X POST -H "X-API-Key: change-me-in-prod" "http://127.0.0.1:8000/compliance/purge?dry_run=true"

:: 一键双实例真实联调（真实 PG/Redis，验证 401/200、PII、审计链、主体删除）
set DATABASE_URL=postgresql://tickemate:tickemate@127.0.0.1:5432/tickemate
set REDIS_URL=redis://127.0.0.1:6379/0
python scripts\verify_compliance.py
```

> 从旧版 `.env`（`AUTH_ENABLED=0`）迁移：在 `.env` 设 `AUTH_ENABLED=1` 与随机 `API_KEYS`、`CORS_ALLOW_ORIGINS`，再跑 `scripts\dev_sync.bat start` 重建容器读取新环境。演示页 `web/demo.html` 用账号密码登录换取 `HttpOnly` 会话（页面不填任何 API Key），Streamlit `ui/app.py` 由服务端读取环境变量代持凭据。如果忘了配 key，服务会明确拒绝启动而不是悄悄放行。

### 灰度发布与 A/B 实验（第⑧项）

稳定分桶、渐进放量、指标归因、护栏自动回滚与一键回滚：

| 能力 | 实现 |
|---|---|
| 稳定分桶 | `sha256(实验名 + ":" + ab_key)` 取模 100；`ab_key` 缺省用 `ticket_id`，需按客户稳定时显式传 `customer_id`；跨进程/重启/实例一致 |
| 渐进放量 | `traffic_pct` 0→10→50→100 控制进入实验的 bucket 区间，变体用独立 salt 分桶，放量时已入灰度 bucket **不翻转** |
| 真实分流 | 变体的 `tier_mode`（`balanced`/`aggressive`/`always_standard`）覆盖成本路由模式；高风险/客户/订单信号仍强制 `standard`，`always_rule` 不允许作实验覆盖 |
| A/B 归因 | 决策快照新增 `experiment_name`/`variant`，关联 `feedback` 统计采纳率、改写率、转人工率、平均成本、置信度；双比例 z 检验给 p 值，样本不足明确不下结论 |
| 护栏自动回滚 | 达到 `min_samples` 后，转人工率/成本/改写率越界或主指标改善低于 `min_lift` 即自动 `rolled_back`、流量归零并写审计；`/tickets/process` 实时触发 |
| 一键回滚 | `POST /experiments/{name}/rollback`，保留配置与指标供复盘，审计哈希链完整；同一时刻只允许一个 `running` 实验 |

```bat
:: 创建实验（权重和须为 100，至少 2 个变体）
curl -s -X POST -H "X-API-Key: change-me-in-prod" http://127.0.0.1:8000/experiments ^
  -H "Content-Type: application/json" ^
  -d "{\"name\":\"ab-tier\",\"variants\":[{\"name\":\"control\",\"weight\":50,\"tier_mode\":\"balanced\"},{\"name\":\"treatment\",\"weight\":50,\"tier_mode\":\"aggressive\"}],\"primary_metric\":\"need_human_rate\",\"guardrails\":{\"min_samples\":20,\"max_need_human_rate\":0.35}}"

:: 10% 灰度起步 → 放量 → 看报告 → 一键回滚
curl -s -X POST -H "X-API-Key: change-me-in-prod" "http://127.0.0.1:8000/experiments/ab-tier/start?traffic_pct=10"
curl -s -X POST -H "X-API-Key: change-me-in-prod" "http://127.0.0.1:8000/experiments/ab-tier/traffic?traffic_pct=100"
curl -s -H "X-API-Key: change-me-in-prod" "http://127.0.0.1:8000/experiments/ab-tier/report"
curl -s -X POST -H "X-API-Key: change-me-in-prod" "http://127.0.0.1:8000/experiments/ab-tier/rollback?reason=人工回滚"

:: 一键双实例真实 PG/Redis 联调（需 deps 已装齐驱动）
python scripts\verify_experiment.py
```

`/health` 的 `experiment` 字段披露当前灰度实况；演示页命中灰度时显示「灰度：实验名 / 变体」徽标。

### Prompt 版本管理（第⑨项）

注册表 + 版本追踪 + 实验归因，把「改 prompt 靠改代码发版」变成可回滚的运营动作：

| 能力 | 实现 |
|---|---|
| 版本注册表 | `prompt_versions` 表存 system 正文、`sha256`、`changelog`、创建人、状态（`builtin`/`draft`/`active`/`archived`）；三个内置基线开机自动登记且幂等 |
| 上线前校验 | 必要锚点齐全、无未声明占位符、花括号可正常 `format`；坏模板直接 400，不会上线后才炸 |
| 生效与回滚 | 同一模板只有一个 `active`，激活新版自动归档旧版；`prompt_activation_log` 只追加激活序列，`/prompts/rollback` 按真实序列回溯 |
| 真正切换正文 | 解析优先级「实验变体覆盖 > 全局 active > 内置基线」，节点按解析结果重建 `ChatPromptTemplate`；`builtin_fallback` 绝不硬失败 |
| 归因与对比 | `decisions.prompt_version` 写真实生效标签（如 `draft:v2`），`/prompts/report` 按版本算采纳率/转人工率/改写率/成本/置信度 |
| 第⑧项联动 | 实验变体的 `prompt_version` 不再只是标签：命中变体的工单真正用该版本正文，`control`/`treatment` 可跑不同 prompt |

```bat
:: 基于内置基线创建一版 → 激活 → 看效果 → 回滚
curl -s -H "X-API-Key: change-me-in-prod" "http://127.0.0.1:8000/prompts/versions/draft/builtin" > builtin.json
curl -s -X POST -H "X-API-Key: change-me-in-prod" -H "Content-Type: application/json" ^
  -d "{\"name\":\"draft\",\"version\":\"v2\",\"content\":\"...system 正文...\",\"changelog\":\"缩短长度上限\"}" ^
  http://127.0.0.1:8000/prompts/versions
curl -s -X POST -H "X-API-Key: change-me-in-prod" "http://127.0.0.1:8000/prompts/versions/draft/v2/activate"
curl -s -H "X-API-Key: change-me-in-prod" "http://127.0.0.1:8000/prompts/report"
curl -s -X POST -H "X-API-Key: change-me-in-prod" "http://127.0.0.1:8000/prompts/rollback?name=draft"

:: 一键双实例真实 PG/Redis 联调
python scripts\verify_prompt_registry.py
```

另有 `GET /prompts`（清单+生效实况）、`/prompts/resolve?override_version=v2`（覆盖是否命中，不返回正文）、`/prompts/history`、`GET|POST /prompts/versions/{name}/{version}[/activate|/archive]`；`/health` 的 `prompt_registry` 字段披露登记数/激活数/当前生效版本与指纹，演示页显示「Prompt：版本」徽标。

### 监控告警（第⑩项）

零应用内新依赖：保留手写 `/metrics` exposition，叠加 Prometheus + Alertmanager + Grafana 配置与 10 条可处置告警规则：

| 能力 | 实现 |
|---|---|
| 指标覆盖 | 20 个指标：HTTP/工单/审核/LLM/缓存/成本路由/token/费用/灰度/Prompt 版本/转人工率滑动窗口/鉴权失败/限流/降级/护栏回滚/审计链/合规自检 |
| 指标卫生 | 标签值按 Prometheus 规范转义（路由模板含 `{}` 不会破坏 exposition）；无样本指标也输出 HELP/TYPE 声明；低基数告警指标给零初值，成本类不设伪初值 |
| 告警规则 | `deploy/prometheus/alerts.yml` 10 条规则覆盖可用性、质量（转人工率/降级/成本）、安全（撞 key/限流/审计断链/合规失败）、灰度护栏回滚；每条带 `severity` 与 `runbook` |
| 告警投递 | `deploy/alertmanager/alertmanager.yml` + `alertmanager-webhook` 真实接收服务，落盘 `alertwebhookdata` 卷，不静默丢弃；接企微/钉钉/邮件替换 receiver 即可 |
| 可视化 | `deploy/grafana/dashboards/tickemate.json` 10 个面板，数据源自动 provisioning |
| 自测 | `tests/test_monitoring.py` 静态校验规则/面板引用的指标 100% 已暴露；`scripts/verify_monitoring.py` 真实双实例触发 401/429/降级/护栏回滚并检查 gauge，再用 `promtool check rules` 校验 PromQL |

```bat
:: 叠加监控栈（生产/开发 compose 均可叠加，不改动 api/ui 定义）
docker compose -f docker-compose.yml -f docker-compose.monitoring.yml up -d
:: Prometheus http://127.0.0.1:9090  Alertmanager :9093  Grafana :3000（admin / tickemate-admin）

:: 一键双实例真实 PG/Redis 监控联调（含 promtool 规则校验）
set DATABASE_URL=postgresql://tickemate:tickemate@127.0.0.1:5432/tickemate
set REDIS_URL=redis://127.0.0.1:6379/0
set DB_BACKEND=postgres
set CACHE_BACKEND=redis
set RATE_LIMIT_BACKEND=redis
set CHECKPOINTER=postgres
python scripts\verify_monitoring.py
```

`/metrics` 是第⑦项放行的公开端点，Prometheus 直抓无需 API Key；若从 `PUBLIC_PATHS` 移除，须在 `deploy/prometheus/prometheus.yml` 补鉴权配置。

已知边界：转人工率取最近 10 分钟 / 最多 500 单滑动窗口（窗口无样本时回退累计推导）；审计链与合规 gauge 由 `/compliance/audit-verify`、`/compliance/check` 被访问时刷新，非每笔写入实时计算；应用层哈希链非 WORM 存储（沿用第⑦项边界）。

---

## 可观测性

三类信号各有落点，不是只有一句 print：

| 信号 | 去哪看 | 用来回答什么 |
|---|---|---|
| 单工单执行轨迹 | `logs/trace.jsonl`、`GET /trace/{ticket_id}`、页面「节点执行轨迹」 | 这一单为什么转人工？审核打回了几次、因为什么问题？ |
| 降级与异常计数 | `GET /health` 的 `fallbacks` | 模型是不是一直超时？检索是不是一直降级？ |
| 业务与成本指标 | `GET /metrics`（Prometheus 文本格式） | 哪类工单最多、转人工率多少、调了几次模型、缓存命中率多少 |

`/metrics` 暴露的指标：

```
tickemate_tickets_total{expert,need_human}       累计工单数（按派单专家 / 是否转人工）
tickemate_review_verdict_total{passed,method}    审核结论（通过/打回，LLM 判还是规则判）
tickemate_llm_calls_total{stage}                 模型调用次数（classify/draft/act_skipped）
tickemate_cache_events_total{result}             缓存事件（hit/miss/skip）
tickemate_http_requests_total{path,status}       HTTP 请求（path 用路由模板，不是真实 URL）
tickemate_llm_tokens_total{stage,model,kind}    LLM token 消耗（按阶段/模型/输入输出）
tickemate_estimated_cost_cny_total{stage,model} 按单价表估算的 LLM 费用（元）
tickemate_cost_route_total{tier}                 成本路由档位计数（rule/cheap/standard）
tickemate_cost_saving_rate                      相对 always_standard 的估算节省率（gauge）
tickemate_estimated_cost_saved_cny              相对基线的累计估算节省（元，gauge）
tickemate_uptime_seconds                         进程运行秒数
```

Prometheus 抓取配置示例：

```yaml
scrape_configs:
  - job_name: tickemate
    scrape_interval: 15s
    metrics_path: /metrics
    static_configs:
      - targets: ["localhost:8000"]
```

两个刻意的取舍：

1. **手写 exposition 格式，不引 `prometheus_client`**：项目约定"不装任何东西也能跑通全链路"，为十行文本引一个依赖不值得。
2. **path 标签用路由模板而不是真实 URL**：`/trace/T-123` 与 `/trace/T-456` 必须归并成 `/trace/{ticket_id}`，否则每个工单号都成一个标签，时序库几天就被打爆（Prometheus 最经典的基数坑，有测试锁住）。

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
| SQLite 单文件并发风险 | WAL + busy_timeout；配 `DATABASE_URL` + `psycopg` 后切 PostgreSQL 连接池，已真实联调 |
| `days` 参数是摆设 / HTML 内嵌 | `days` 按时间真过滤；HTML 拆到 `web/demo.html` 前后端分离 |

---

## 已知问题与取舍

1. **检索有两条路，质量口径不同**：不配 `EMBEDDING_API_KEY` 时走关键词 + 同义词扩展，独立标注集 recall@3 已达 100%（但那是 20 条标注集的上限，不等于真实长尾全覆盖）；配 key 后走向量 + 关键词混合检索，对同义改写和口语表达更稳。关键词路的分词是 bigram，遇到语序颠倒或跨句指代会失效——这是字符匹配的固有边界，不是 bug。
   > **向量路已用真实 key 验证（百炼 `text-embedding-v4` / 1024 维）**：38 个片段建库成功，
   > `recall@3 = 20/20`、**MRR 0.95 → 0.975**。它的价值在关键词彻底失效的地方——实测四类难例：
   >
   > | 问法 | keyword | hybrid |
   > |---|---|---|
   > | “东西一直卡在半路没人管，到底谁负责”（口语） | **0 命中** | 命中「快递停滞超 48 小时」 |
   > | “钱退回来要等多久”（同义改述） | 命中，但首位分 0.27 | 首位即为正确片段 |
   > | “超过48小时停滞快递怎么办”（语序颠倒） | 命中 | 命中且领先幅度更大 |
   > | “买的东西还没收到，这种情况怎么赔付”（跨句） | **0 命中** | 命中破损/运费/停滞三条 |
   >
   > 所以现在两条路的分工是：**没 key 也能跑（关键词兜底），有 key 明显更稳**。
   > 配了无效 key 时 `EMBEDDING_BACKEND=auto` 会显式降级：`/health` 的 `degraded_reason` 写明原因、
   > `fallbacks` +1，不会假装向量在工作。换 key 后先跑 `python3.11 -m scripts.check_embedding` 确认一次。
2. **离线分类是规则匹配**：不配模型 key 时只识别典型关键词；配 `DEEPSEEK_API_KEY` 后切换为模型语义分类。
3. **生产多实例架构已就绪**：业务存储、结果缓存、多轮记忆（`PostgresSaver`）与限流均已支持真实 PG/Redis 并经双实例联调验证；CI 以 service containers 跑真实集成测试，详见「真实 PG/Redis 本地复现」。
4. **鉴权默认开启（第⑦项）**：`AUTH_ENABLED=1` 且白名单为空时服务拒绝启动；仅 `/`、`/health`、`/metrics`、`/docs` 公开，其余端点需 `X-API-Key` 或 `Authorization: Bearer`。本机若需临时免鉴权演示，显式设 `AUTH_ENABLED=0`。
5. **缓存只覆盖"同措辞的小扰动"**：近重复判定用序列相似度（阈值 0.9），能命中"退款多久能到账 / 退款多久才能到账"，但命中不了"怎么改收货地址 / 如何修改收货地址"这类**同义改写**（相似度 0.67）。同义问题由检索层的同义词扩展解决，缓存层不猜——猜错就会把 A 问题的答案发给问 B 的客户。
6. **缓存与限流已支持 Redis 跨实例共享**（第⑤项）：配 `REDIS_URL` 后精确草稿缓存与 ZSET 限流均跨实例共享；`auto` 下 Redis 不可用会退回进程内并在 `/health` 披露，显式 `CACHE_BACKEND=redis` / `RATE_LIMIT_BACKEND=redis` 则绝不退回。
7. **多 Agent 的调用成本**：一单正常路径是 `classify → (act) → draft → review` 最多 4 次模型调用。已做两处收敛：无客户/订单上下文时跳过 `act`；`review` 打回时跳过重复检索与工具调用只重写草稿。单模型多角色的成本仍高于单 Agent，这是用"角色隔离换质量"的明确代价。

---

## 常见问题

**没有 API key 能跑吗？** 能。`USE_LLM=0` 时全流程走离线兜底：分类用规则、草稿用模板拼接、审核用规则质检。链路完整、可演示、可跑测试，但**草稿质量明显低于模型生成**（模板只能把最相关条款的第一句改写成话术）。离线是兜底，不是等价替代。

**DeepSeek 没有 embedding 接口怎么办？** 用**通义千问**的。DeepSeek 只提供 chat 接口，确实没有 embedding；而检索必须有人把文本转成向量。本项目接的是阿里云百炼 `text-embedding-v4`（Qwen3-Embedding 系列）：

| 项 | 值 |
|---|---|
| 协议 | OpenAI 兼容（`POST {base}/embeddings`），不绑私有 SDK |
| 端点 | `https://dashscope.aliyuncs.com/compatible-mode/v1` |
| 维度 | 1024（可选 2048/1536/1024/768/512/256/128/64） |
| 单次上限 | 10 条输入 / 单行 8192 token（代码里已自动分片、自动截断） |
| 免费额度 | 100 万 token，开通后 90 天内 |

**chat 模型不需要跟着换。** 两者是独立配置：`DEEPSEEK_*` 管生成，`EMBEDDING_*` 管检索，可以 DeepSeek + 千问 embedding 混搭。要整套换成千问，只改 `DEEPSEEK_BASE_URL` / `MODEL_NAME` / `DEEPSEEK_API_KEY` 三个环境变量，业务代码一行不动（走的是 OpenAI 兼容协议）。

**为什么不直接用 Chroma 自带的本地模型？** 因为它默认是 **all-MiniLM-L6-v2 —— 英文模型**，中文语义检索效果弱；而且首次使用要下载约 90MB ONNX 模型，CI 和内网经常卡在这里。此前项目为此长期跑关键词检索，"向量检索"实际上等于没做。现在默认 `EMBEDDING_BACKEND=auto`：**配了 `EMBEDDING_API_KEY` 就走混合检索，没配就走关键词** —— 按配置显式决策，不再"先赌一把再静默降级"。

**为什么不干脆全用向量？** 因为关键词那一路有不可替代的地方：订单号、`7 天无理由`、`48 小时` 这类精确 token，向量反而不如字面匹配稳。所以做的是**混合检索**：两路各查一遍，用 RRF（倒数排名融合）合并。RRF 只看名次不看分数，天然免疫"余弦相似度 0.4~0.9 vs bigram 重合 0~1"这种尺度差异。
