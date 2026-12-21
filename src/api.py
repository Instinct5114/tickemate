"""FastAPI 服务层：把 Agent 包成一个可被任何前端调用的接口。

为什么要有这一层（而不是只写个 Streamlit）：
1. 真实项目里 Agent 是服务，不是脚本 —— 网页、企业微信、工单系统都能调；
2. FastAPI 自动生成 OpenAPI 文档（/docs），接口不用另外写文档；
3. 有了接口才有办法做集成测试和压测。

运行：uvicorn src.api:app --reload
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse

from . import __version__
from .cache import DRAFT_CACHE
from .config import settings
from .db import (add_hard_case, feedback_stats, feedback_stats_by_version,
                 get_decision, hard_case_stats, init_db, list_hard_cases,
                 mark_adopted, resolve_hard_case, save_feedback,
                 save_feedback_with_context, ticket_stats)
from .graph import run_ticket
from .logging_conf import fallback_counts, read_trace, setup_logging
from .metrics import inc as metric_inc, render as render_metrics
from .rag import get_kb
from .schema import HealthOut, TicketIn, TicketOut
from .security import guard
from .tools import ALL_TOOLS

@asynccontextmanager
async def lifespan(_: FastAPI):
    """启动时初始化依赖，关闭时留空。

    注意：建库、预热检索放在这里，避免第一个请求承担初始化耗时。
    """
    setup_logging()
    init_db()
    get_kb()
    yield


app = FastAPI(
    title="Tickemate · 智能工单处理 Agent",
    version="0.1.0",
    description=(
        "工单自动分类 → 知识库检索 → 自主工具调用 → 生成回复草稿 → "
        "置信度不足转人工。"
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _count_requests(request: Request, call_next):
    """统计请求量。path 用**路由模板**而不是真实 URL：

    /trace/T-123、/trace/T-456 必须归并成 /trace/{ticket_id}，
    否则每个工单号都成一个独立标签，时序库几天就被打爆
    （这是 Prometheus 标签基数最经典的坑）。
    """
    response = await call_next(request)
    route = request.scope.get("route")
    path = getattr(route, "path", None) or "__unmatched__"
    metric_inc("tickemate_http_requests_total",
               {"path": path, "status": response.status_code})
    return response


@app.get("/metrics", response_class=PlainTextResponse)
def prometheus_metrics() -> str:
    """Prometheus 抓取端点（零依赖手写 exposition 格式，见 src/metrics.py）。"""
    return render_metrics()


@app.get("/", response_class=HTMLResponse)
def demo_home():
    """单端口演示首页：打开根路径即可交互体验整条 Agent 链路。

    用 FileResponse 从磁盘实时读 web/demo.html：改样式不必重编 Python/重启容器。
    """
    from .demo_page import demo_html_path
    return FileResponse(demo_html_path(), media_type="text/html")


def _build_info() -> dict:
    """容器里跑的到底是哪个版本——排查"改了代码没生效"的第一现场。

    GIT_SHA 由 Dockerfile 的 ARG 注入（CI 里传 ${{ github.sha }}）；
    本地直接跑 python 时没有这两个变量，回落成 "dev"，不假装自己是某个镜像。
    """
    sha = os.getenv("GIT_SHA", "") or "dev"
    return {
        "version": __version__,
        "git_sha": sha[:8] if sha != "dev" else sha,
        "build_time": os.getenv("BUILD_TIME", "") or "",
    }


def _retrieval_info() -> dict:
    """检索后端实况。

    刻意同时给 configured 与 backend 两个字段：配置写的是 auto/hybrid，
    实际可能因为没配 key 或 API 挂了退到 keyword。只看配置会误判，
    这个项目已经因为"文档说走向量、实际跑关键词"吃过一次亏。
    """
    from .rag import active_backend, degradation_reason, target_backend

    has_key = bool(settings.embedding_api_key)
    return {
        "configured": settings.embedding_backend,
        "target": target_backend(),         # 配置解析出来的目标后端
        "backend": active_backend(),        # unknown = 本进程还没检索过
        # 配了 key 却仍是 keyword，看这里就知道是 key 无效还是模型不可用
        "degraded_reason": degradation_reason(),
        "model": settings.embedding_model if has_key else "",
        "dim": settings.embedding_dim if has_key else 0,
        "key_configured": has_key,
    }


@app.get("/health", response_model=HealthOut)
def health() -> HealthOut:
    return HealthOut(
        model=settings.model,
        tools=len(ALL_TOOLS),
        use_llm=settings.use_llm,
        fallbacks=dict(fallback_counts()),
        auth_enabled=settings.auth_enabled,
        rate_limit_enabled=settings.rate_limit_enabled,
        cache=DRAFT_CACHE.stats(),
        retrieval=_retrieval_info(),
        build=_build_info(),
    )


@app.post("/tickets/process", response_model=TicketOut)
def process_ticket(payload: TicketIn, _=Depends(guard)) -> TicketOut:
    """处理一条工单。thread_id 缺省用工单号，传入相同值即为同一会话（多轮）。"""
    try:
        return run_ticket(
            ticket_id=payload.ticket_id,
            content=payload.content,
            customer_id=payload.customer_id,
            order_id=payload.order_id,
            thread_id=payload.thread_id,
            history=[h.model_dump() for h in payload.history],
        )
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"处理失败：{e}") from e


@app.get("/tickets/stats")
def stats(days: Optional[int] = None) -> dict:
    """工单分类分布。days 省略为全量，传 N 统计最近 N 天。"""
    return ticket_stats(days)


@app.post("/feedback")
def feedback(ticket_id: str, ai_draft: str, human_reply: str,
             category: Optional[str] = None, adopted: bool = True,
             decision_id: Optional[int] = None, query: Optional[str] = None,
             _=Depends(guard)) -> dict:
    """人工改完草稿后回写，作为后续 few-shot 的素材来源。

    adopted=False 可标记脏反馈，这类不会被用于 few-shot。
    传 decision_id（来自工单响应的 decision_id）可关联当时的决策快照，
    从而按版本归因效果；不传则走兼容路径，行为与旧版一致。
    大幅改写/弃用/转人工的反馈会自动沉淀进难例池。
    """
    if decision_id is not None:
        return {"ok": True, **save_feedback_with_context(
            ticket_id, ai_draft, human_reply, category or "", adopted,
            decision_id, query or "")}
    fid = save_feedback(ticket_id, ai_draft, human_reply, category or "", adopted)
    return {"ok": True, "feedback_id": fid}


@app.patch("/feedback/{feedback_id}/adopt")
def set_feedback_adopted(feedback_id: int, adopted: bool, _=Depends(guard)) -> dict:
    """标记一条反馈是否采纳为 few-shot 素材。"""
    ok = mark_adopted(feedback_id, adopted)
    if not ok:
        raise HTTPException(status_code=404, detail="反馈记录不存在")
    return {"ok": True, "feedback_id": feedback_id, "adopted": adopted}


@app.get("/feedback/stats")
def feedback_overview() -> dict:
    """反馈闭环看板：总量/采纳率/分类分布。"""
    return feedback_stats()


@app.get("/feedback/stats/by-version")
def feedback_by_version() -> dict:
    """按构建版本归因：采纳率/改写幅度/转人工率。回答"这次改动有没有变好"。"""
    return feedback_stats_by_version()


@app.get("/decisions/{decision_id}")
def decision_detail(decision_id: int) -> dict:
    """回看某条决策快照：当时查询/分类/置信度/检索命中/模型版本。"""
    d = get_decision(decision_id)
    if not d:
        raise HTTPException(status_code=404, detail="决策快照不存在")
    return d


@app.get("/hard-cases")
def hard_cases(include_resolved: bool = False, limit: int = 200) -> dict:
    """难例池：线上真实 query 中 Agent 没做好的样本，按 reason 分类。"""
    return {"stats": hard_case_stats(), "cases": list_hard_cases(include_resolved, limit)}


@app.post("/hard-cases")
def add_hard_case_api(query: str, source: str = "", category: str = "",
                      reason: str = "manual", _=Depends(guard)) -> dict:
    """手动往难例池加一条（对抗难例/人工标注）。"""
    cid = add_hard_case(query, source, category, reason)
    return {"ok": True, "case_id": cid}


@app.patch("/hard-cases/{case_id}/resolve")
def resolve_hard_case_api(case_id: int, resolved: bool = True,
                          _=Depends(guard)) -> dict:
    """标记难例已修复（回归通过后），用于观察 open→resolved 趋势。"""
    ok = resolve_hard_case(case_id, resolved)
    if not ok:
        raise HTTPException(status_code=404, detail="难例不存在")
    return {"ok": True, "case_id": case_id, "resolved": resolved}


@app.get("/trace/{ticket_id}")
def trace(ticket_id: str) -> dict:
    """回看某条工单的节点轨迹，调试用。"""
    return {"ticket_id": ticket_id, "events": read_trace(ticket_id)}
