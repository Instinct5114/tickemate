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

from fastapi import Body, Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse

from . import (__version__, audit, gateway, session_keys)
from .audit import record_event as audit_record
from .auth_users import ROLE_PERMISSIONS, authenticate
from .cache import DRAFT_CACHE
from .chat_feedback import (chat_feedback_stats, get_thread_feedback,
                            set_satisfaction, vote_message)
from .compliance import compliance_check, delete_subject, purge_expired
from .config import settings
from .cost_router import route_info
from . import experiment as exp_mod
from . import prompt_registry as prompt_mod
from .db import (add_hard_case, cost_stats, feedback_stats, feedback_stats_by_version,
                 get_conn, get_cost_events, get_decision, hard_case_stats, init_db,
                 list_hard_cases, mark_adopted, orders_by_customer, query_order,
                 resolve_hard_case, save_feedback, save_feedback_with_context, ticket_stats)
from .graph import run_ticket
from .human_loop import (REASON_POLICY, add_note, claim, get_queue_item,
                         latest_by_ticket, list_queue, queue_stats, reply as human_reply,
                         resolve, return_to_ai)
from .kb_registry import (archive, audit_log, delete_entry, detect_conflicts,
                          list_entries, publish, upsert_entry)
from .logging_conf import fallback_counts, log, read_trace, setup_logging
from .metrics import inc as metric_inc, render as render_metrics
from .pii import mask_pii
from .rag import get_kb, load_kb_chunks_managed, rebuild_index
from .schema import (ExperimentIn, HealthOut, HumanActionIn, MessageVoteIn,
                     PromptVersionIn, SatisfactionIn, TicketIn, TicketOut)
from .security import (auth_info, client_ip_hash, guard, limiter_info,
                       validate_auth_config)
from . import secret_provider, session_keys, session_state
from .session import (SESSION_COOKIE, cookie_kwargs, issue_user_session,
                      revoke_session, session_from_request)
from .storage import storage_info
from .tools import ALL_TOOLS

@asynccontextmanager
async def lifespan(_: FastAPI):
    """启动时初始化依赖，关闭时留空。

    注意：建库、预热检索放在这里，避免第一个请求承担初始化耗时。
    """
    setup_logging()
    validate_auth_config()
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
    # 先校验网关信任边界，再走全局鉴权/限流：任何端点都不可能漏掉
    dependencies=[Depends(gateway.verify_gateway), Depends(guard)],
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in settings.cors_allow_origins.split(",") if o.strip()],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-API-Key", "Authorization"],
)


def _audit_target(request: Request) -> str:
    """从 query 或 URL 路径提取审计目标（BaseHTTPMiddleware 外层取不到 path_params）。"""
    for k in ("ticket_id", "decision_id", "queue_id", "case_id", "source", "name", "version"):
        v = request.query_params.get(k)
        if v:
            return v
    parts = [p for p in request.url.path.split("/") if p]
    if not parts:
        return ""
    if parts[0] == "trace" and len(parts) >= 2:
        return parts[1]
    if parts[0] == "decisions" and len(parts) >= 2:
        return parts[1]
    if parts[0] == "human" and len(parts) >= 3 and parts[1] == "queue":
        return parts[2]
    if parts[0] == "hard-cases" and len(parts) >= 3 and parts[2] == "resolve":
        return parts[1]
    if parts[0] == "feedback" and len(parts) >= 3 and parts[2] == "adopt":
        return parts[1]
    if parts[0] == "experiments" and len(parts) >= 2:
        return parts[1]
    if parts[0] == "prompts" and parts[1:2] == ["versions"] and len(parts) >= 4:
        return f"{parts[2]}/{parts[3]}"
    return ""


@app.middleware("http")
async def _count_and_audit(request: Request, call_next):
    """统计请求量并写不可绕过的合规审计。

    path 用**路由模板**而不是真实 URL：/trace/T-123 与 /trace/T-456 归并成
    /trace/{ticket_id}，避免 Prometheus 标签基数爆炸。审计则只落指纹与脱敏摘要，
    健康探针与指标抓取成功时不刷审计表。
    """
    response = await call_next(request)
    route = request.scope.get("route")
    path = getattr(route, "path", None) or "__unmatched__"
    metric_inc("tickemate_http_requests_total",
               {"path": path, "status": response.status_code})
    status = response.status_code
    if status == 401:
        metric_inc("tickemate_auth_failed_total")
    elif status == 429:
        metric_inc("tickemate_rate_limited_total")
    if path in ("/metrics", "/health", "/") and status < 400:
        return response
    target = _audit_target(request)
    action = ("auth.denied" if status == 401 else
              "rate.limited" if status == 429 else
              f"{request.method} {path}")
    cert = getattr(request.state, "client_cert", None) or {}
    cert_hash = cert.get("subject_hash", "") if isinstance(cert, dict) else ""
    audit_record(
        getattr(request.state, "actor", "anonymous"),
        action,
        target=target,
        method=request.method,
        path=path,
        status=status,
        detail={"query": dict(request.query_params), "client_cert": cert_hash},
        ip_hash=client_ip_hash(request),
    )
    return response


@app.get("/metrics", response_class=PlainTextResponse)
def prometheus_metrics() -> str:
    """Prometheus 抓取端点（零依赖手写 exposition 格式，见 src/metrics.py）。"""
    return render_metrics()


def _build_id() -> str:
    """当前代码版本标识，供页面核对是否加载到最新前端/后端。"""
    import subprocess
    from pathlib import Path
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=Path(__file__).resolve().parent.parent,
            text=True, timeout=2,
        ).strip()
        return f"{__version__} ({sha})" if sha else __version__
    except Exception:  # noqa: BLE001 - 非 git 环境（如镜像构建）不影响服务
        return __version__


BUILD_ID = _build_id()


@app.get("/build")
def build_info() -> dict:
    """公开版本信息：验收时核对页面与服务端是否为同一构建。"""
    return {"build": BUILD_ID, "version": __version__}


@app.get("/", response_class=HTMLResponse)
def demo_home():
    """单端口演示首页：用 FileResponse 实时读 web/demo.html，改样式不必重启容器。

    前端零密钥：登录后由服务端下发 HttpOnly 用户会话，页面不接触 API_KEYS。
    禁止浏览器缓存，避免改版后仍显示旧页面导致验收结果失真。
    """
    from .demo_page import demo_html_path
    return FileResponse(demo_html_path(), media_type="text/html",
                        headers={"Cache-Control": "no-store, must-revalidate",
                                 "X-Tickemate-Build": BUILD_ID})


@app.post("/session/login")
def session_login(payload: dict, request: Request):
    """账号密码登录（公开路径）：PBKDF2 校验后签发带 user_id / role 的 HttpOnly 会话。"""
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    user = authenticate(username, password)
    if not user:
        audit_record(f"user:{username or 'anonymous'}", "auth.login_denied",
                     target=username, method="POST", path="/session/login", status=401)
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    resp = JSONResponse({"username": user["username"], "role": user["role"],
                         "permissions": sorted(ROLE_PERMISSIONS[user["role"]])})
    resp.set_cookie(value=issue_user_session(user), **cookie_kwargs())
    audit_record(f"user:{user['username']}", "auth.login_ok",
                 target=user["username"], method="POST", path="/session/login",
                 status=200, detail={"role": user["role"]})
    return resp


@app.get("/session/me")
def session_me(request: Request, _=Depends(guard)):
    """当前身份与角色；程序化 X-API-Key 调用等价 admin。"""
    sess = getattr(request.state, "session", None)
    if not sess:
        return {"auth_via": "api_key", "username": "api-client", "role": "admin",
                "permissions": sorted(ROLE_PERMISSIONS["admin"])}
    return {"auth_via": sess.get("auth_via", "session"),
            "username": str(sess.get("actor", "")).split(":", 1)[-1],
            "role": sess.get("role", ""),
            "sid": sess.get("sid", ""),
            "key_id": sess.get("kid", ""),
            "permissions": sorted(ROLE_PERMISSIONS.get(sess.get("role", ""), frozenset()))}


@app.get("/bff/bootstrap")
def bff_bootstrap(request: Request, _=Depends(guard)):
    """BFF 首屏聚合：单次往返返回身份、网关/mTLS、会话状态与限流摘要，减少前端扇出。"""
    sess = getattr(request.state, "session", None)
    identity = (
        {"auth_via": "api_key", "username": "api-client", "role": "admin",
         "permissions": sorted(ROLE_PERMISSIONS["admin"])}
        if not sess else
        {"auth_via": sess.get("auth_via", "session"),
         "username": str(sess.get("actor", "")).split(":", 1)[-1],
         "role": sess.get("role", ""),
         "sid": sess.get("sid", ""),
         "key_id": sess.get("kid", ""),
         "permissions": sorted(ROLE_PERMISSIONS.get(sess.get("role", ""), frozenset()))}
    )
    auth = auth_info()
    return {
        "identity": identity,
        "gateway": gateway.client_cert_info(request),
        "session_state": session_state.state_info(),
        "rate_limit": limiter_info(),
        "auth": {k: auth[k] for k in ("enabled", "session_enabled", "login_enabled",
                                      "roles", "session_key_id", "session_key_source",
                                      "secret_provider")},
    }


@app.post("/session/secrets/refresh")
def session_secrets_refresh(request: Request, _=Depends(guard)):
    """管理员主动刷新外部 KMS 密钥缓存：KMS 侧轮换后无需重启即生效。"""
    _require_admin(request)
    actor = getattr(request.state, "actor", "anonymous")
    try:
        info = secret_provider.refresh()
    except secret_provider.SecretUnavailable as e:
        audit_record(actor, "secret.refresh_failed", target="kms",
                     method="POST", path="/session/secrets/refresh", status=502)
        raise HTTPException(status_code=502, detail=str(e)) from e
    # 密钥环按 KMS 缓存版本号自动重载；立即校验一次让响应中的 kid 与当前签发一致
    session_keys.info()
    audit_record(actor, "secret.refresh", target=info["backend"],
                 method="POST", path="/session/secrets/refresh", status=200,
                 detail={"backend": info["backend"], "version": info["cache_version"]})
    return {**info, "session_key_id": session_keys.info()["active_kid"]}


@app.get("/session/keys")
def session_keys_info(request: Request, _=Depends(guard)):
    """会话签名密钥环元信息（仅管理员）：只暴露 kid / 来源 / 状态，绝不返回密钥明文。"""
    _require_admin(request)
    info = session_keys.info()
    return {"active_kid": info["active_kid"], "source": info["source"],
            "env_managed": info["env_managed"], "key_count": info["key_count"],
            "rotate_grace_seconds": info["rotate_grace_seconds"],
            "key_file": info["key_file"], "keys": info["keys"]}


@app.post("/session/keys/rotate")
def session_keys_rotate(request: Request, payload: dict = Body(default={}),
                        _=Depends(guard)):
    """轮换会话签名密钥（仅管理员）：新会话用新 kid，旧会话按宽限期继续验签。"""
    _require_admin(request)
    raw_grace = payload.get("grace_seconds") if isinstance(payload, dict) else None
    try:
        grace = int(raw_grace) if raw_grace is not None else None
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="grace_seconds 必须为整数秒")
    if grace is not None and (grace < 0 or grace > 30 * 86400):
        raise HTTPException(status_code=400, detail="grace_seconds 取值范围 0 ~ 2592000")
    actor = getattr(request.state, "actor", "anonymous")
    try:
        result = session_keys.rotate(grace)
    except session_keys.EnvManagedSecret as e:
        audit_record(actor, "session.keys.rotate_denied", target="session-keyring",
                     method="POST", path="/session/keys/rotate", status=409)
        raise HTTPException(status_code=409, detail=str(e))
    audit_record(actor, "session.keys.rotate", target=result["new_kid"],
                 method="POST", path="/session/keys/rotate", status=200,
                 detail={"new_kid": result["new_kid"],
                         "retired_kids": result["retired_kids"],
                         "grace_seconds": result["grace_seconds"]})
    return {**result, "info": session_keys.info()}


@app.post("/session/logout")
def session_logout(request: Request, _=Depends(guard)):
    """退出控制台会话：服务端吊销令牌并清除 HttpOnly Cookie。"""
    revoke_session(session_from_request(request))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(key=SESSION_COOKIE, path="/")
    return resp


@app.get("/session/active")
def session_active(request: Request, _=Depends(guard)):
    """在线会话列表与状态后端实况（仅管理员）：只暴露 sid/用户/角色/kid，不含密钥明文。"""
    _require_admin(request)
    return {**session_state.state_info(), "sessions": session_state.active_sessions()}


@app.post("/session/kick")
def session_kick(request: Request, payload: dict = Body(default={}),
                 _=Depends(guard)):
    """强制下线（仅管理员）：按 sid 踢单个会话，或按 username 踢该用户全部会话。"""
    _require_admin(request)
    sid = str((payload or {}).get("sid") or "").strip()
    username = str((payload or {}).get("username") or "").strip()
    if not sid and not username:
        raise HTTPException(status_code=400, detail="必须提供 sid 或 username")
    actor = getattr(request.state, "actor", "anonymous")
    if username:
        n = session_state.kick_user(username)
        audit_record(actor, "session.kick_user", target=username, method="POST",
                     path="/session/kick", status=200, detail={"kicked": n})
        return {"by": "username", "username": username, "kicked": n}
    hit = session_state.kick(sid)
    audit_record(actor, "session.kick", target=sid, method="POST",
                 path="/session/kick", status=200, detail={"hit": hit})
    return {"by": "sid", "sid": sid, "kicked": 1 if hit else 0}


def _require_admin(request: Request) -> None:
    """会话路径下仅 admin 可操作；X-API-Key 程序化调用等价 admin，不受影响。"""
    sess = getattr(request.state, "session", None)
    if sess is not None and sess.get("role") != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可操作会话密钥")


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


def _kb_info() -> dict:
    """知识库治理实况：登记数、可用条款数、被过滤/冲突压掉的条款。"""
    from .kb_registry import detect_conflicts, last_policy_report

    report = last_policy_report()
    return {
        "registered": report.get("registered", 0),
        "total_chunks": report.get("total", 0),
        "available": report.get("available", 0),
        "dropped_count": len(report.get("dropped", [])),
        "suppressed_count": len(report.get("suppressed_conflicts", [])),
        "open_conflicts": len(detect_conflicts()),
    }


@app.get("/health", response_model=HealthOut)
def health(request: Request) -> HealthOut:
    # 确保 checkpointer 已初始化，/health 才能如实披露真实多轮记忆后端
    from .graph import get_graph
    get_graph()
    return HealthOut(
        model=settings.model,
        tools=len(ALL_TOOLS),
        use_llm=settings.use_llm,
        fallbacks=dict(fallback_counts()),
        auth_enabled=settings.auth_enabled,
        auth=auth_info(),
        rate_limit_enabled=settings.rate_limit_enabled,
        cache=DRAFT_CACHE.stats(),
        retrieval=_retrieval_info(),
        build=_build_info(),
        kb=_kb_info(),
        storage=storage_info(),
        rate_limit=limiter_info(),
        cost_routing=route_info(),
        experiment=exp_mod.active_info(),
        prompt_registry=prompt_mod.registry_info(),
        session_state=session_state.state_info(),
        gateway=gateway.client_cert_info(request),
    )


@app.get("/customers/{customer_id}/orders")
def customer_orders(customer_id: str, _=Depends(guard)) -> dict:
    """后端下发登录客户名下的订单，供用户对话门户绑定订单下拉框。"""
    return {"customer_id": customer_id.strip().upper(),
            "orders": orders_by_customer(customer_id)}


@app.post("/tickets/process", response_model=TicketOut)
def process_ticket(payload: TicketIn, request: Request, _=Depends(guard)) -> TicketOut:
    """处理一条工单。thread_id 缺省用工单号，传入相同值即为同一会话（多轮）。"""
    if not payload.content.strip():
        raise HTTPException(status_code=400, detail="请输入您想咨询的问题")
    # 身份归属校验：登录客户不能查询别人的订单，在入口直接拒绝，不落脏决策
    if payload.customer_id and payload.order_id:
        row = query_order(payload.order_id)
        if row and str(row.get("customer_id") or "").strip().upper() != \
                payload.customer_id.strip().upper():
            raise HTTPException(status_code=400,
                                detail="订单与当前登录客户不匹配，请核对订单号")
    try:
        out = run_ticket(
            ticket_id=payload.ticket_id,
            content=payload.content,
            customer_id=payload.customer_id,
            order_id=payload.order_id,
            thread_id=payload.thread_id,
            # 只有客户端确实传了历史才覆盖；否则让 run_ticket 从 checkpointer 恢复
            history=[h.model_dump() for h in payload.history] or None,
            customer_tier=payload.customer_tier,
            ab_key=payload.ab_key,
        )
        audit_record(getattr(request.state, "actor", "anonymous"), "ticket.process",
                     target=payload.ticket_id, method="POST", path="/tickets/process",
                     status=200, detail={"category": out.category,
                                         "assigned_expert": out.assigned_expert,
                                         "need_human": out.need_human,
                                         "experiment": out.experiment.get("experiment", ""),
                                         "variant": out.experiment.get("variant", "")})
        # 第⑧项：有灰度实验在跑时实时核对护栏，越界自动回滚（检查失败不影响工单）
        act = exp_mod.active_info()
        if act["active"]:
            try:
                exp_mod.guardrail_check(act["name"])
            except Exception as e:  # noqa: BLE001
                log("warning", "实验护栏检查失败", experiment=act["name"], error=str(e))
        return out
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"处理失败：{e}") from e


@app.post("/chat/messages/vote")
def chat_message_vote(payload: MessageVoteIn, request: Request) -> dict:
    """对一条 AI / 人工回复点赞或点踩；重复提交同一消息覆盖，空 vote 取消。"""
    try:
        out = vote_message(payload.thread_id, payload.msg_key,
                           payload.vote, payload.ticket_id,
                           payload.decision_id, payload.speaker, payload.reply_text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record(getattr(request.state, "actor", "anonymous"), "chat.message_vote",
                 target=payload.msg_key[:64], method="POST", path="/chat/messages/vote",
                 status=200, detail={"vote": out["vote"],
                                     "hard_case_id": out["hard_case_id"]})
    return out


@app.post("/chat/satisfaction")
def chat_satisfaction(payload: SatisfactionIn, request: Request) -> dict:
    """人工结单后的满意度评分（1-5），仅已结单人工工单可评价。"""
    try:
        out = set_satisfaction(payload.thread_id, payload.queue_id,
                               payload.rating, payload.comment)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    audit_record(getattr(request.state, "actor", "anonymous"), "chat.satisfaction",
                 target=str(payload.queue_id), method="POST", path="/chat/satisfaction",
                 status=200, detail={"rating": out["rating"],
                                     "hard_case_id": out["hard_case_id"]})
    return out


@app.get("/chat/feedback")
def chat_feedback(thread_id: str) -> dict:
    """回读一个会话内已提交的赞踩与满意度，刷新页面不丢状态。"""
    try:
        return get_thread_feedback(thread_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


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
    # 人工录入可能带明文 PII，入库前统一脱敏（第⑦项）
    ai_draft, human_reply = mask_pii(ai_draft), mask_pii(human_reply)
    if decision_id is not None:
        return {"ok": True, **save_feedback_with_context(
            ticket_id, ai_draft, human_reply, category or "", adopted,
            decision_id, mask_pii(query or ""))}
    fid = save_feedback(ticket_id, ai_draft, human_reply, category or "", adopted)
    return {"ok": True, "feedback_id": fid}


@app.patch("/feedback/{feedback_id}/adopt")
def set_feedback_adopted(feedback_id: int, adopted: bool, _=Depends(guard)) -> dict:
    """标记一条反馈是否采纳为 few-shot 素材。"""
    ok = mark_adopted(feedback_id, adopted)
    if not ok:
        raise HTTPException(status_code=404, detail="反馈记录不存在")
    return {"ok": True, "feedback_id": feedback_id, "adopted": adopted}


def _readable_hard_case_error(fn):
    """评测/难例接口出错时给出中文原因，不让前端只看到裸 Internal Server Error。"""
    from functools import wraps

    @wraps(fn)
    def _wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001 - 统一转译并记录堆栈线索
            log("error", "评测与难例接口失败", endpoint=fn.__name__, error=str(e))
            raise HTTPException(status_code=500,
                                detail=f"评测与难例处理失败（{fn.__name__}）：{e}") from e
    return _wrapper


@app.get("/feedback/stats")
@_readable_hard_case_error
def feedback_overview() -> dict:
    """反馈闭环看板：总量/采纳率/分类分布 + 用户侧赞踩与满意度。"""
    out = feedback_stats()
    out["chat_feedback"] = chat_feedback_stats()
    return out


@app.get("/feedback/stats/by-version")
@_readable_hard_case_error
def feedback_by_version() -> dict:
    """按构建版本归因：采纳率/改写幅度/转人工率。回答"这次改动有没有变好"。"""
    return feedback_stats_by_version()


@app.get("/decisions/{decision_id}")
def decision_detail(decision_id: int) -> dict:
    """回看某条决策快照，并串起「AI 草稿 → 人工终稿 → 反馈/难例池」完整闭环。"""
    d = get_decision(decision_id)
    if not d:
        raise HTTPException(status_code=404, detail="决策快照不存在")
    d["cost_events"] = get_cost_events(decision_id)
    with get_conn() as conn:
        d["human_queue"] = [dict(r) for r in conn.execute(
            "SELECT id, status, assignee, reason_code, reason, evidence, ai_draft,"
            " resolution, feedback_id, hard_case_id, sla_minutes, created_at, resolved_at"
            " FROM human_queue WHERE decision_id=? ORDER BY id DESC", (decision_id,)
        ).fetchall()]
        d["feedback"] = [dict(r) for r in conn.execute(
            "SELECT id, ai_draft, human_reply, adopted, edit_ratio, created_at"
            " FROM feedback WHERE decision_id=? ORDER BY id DESC", (decision_id,)
        ).fetchall()]
        d["hard_cases"] = [dict(r) for r in conn.execute(
            "SELECT id, decision_id, reason, resolved, resolved_by, resolved_at,"
            " resolved_note, last_check_result, created_at FROM hard_cases"
            " WHERE decision_id=? ORDER BY id DESC", (decision_id,)
        ).fetchall()]
        d["chat_feedback"] = [dict(r) for r in conn.execute(
            "SELECT kind, msg_key, vote, rating, comment, queue_id, hard_case_id,"
            " speaker, reply_text, updated_at FROM chat_feedback"
            " WHERE decision_id=? ORDER BY id DESC", (decision_id,)
        ).fetchall()]
    return d


def _cost_report(days: int) -> dict:
    """成本看板 + ROI 基线对比；顺便把节省率/节省额刷成 /metrics 的 gauge。

    gauge 取的是最近一次拉取窗口的聚合结果，不是进程内累计猜值。
    """
    from .cost import roi_report
    from .metrics import set_gauge as metric_set_gauge

    out = cost_stats(days)
    out["routing"] = route_info()
    out["roi"] = roi_report(out)
    if out["roi"]["baseline"]["available"]:
        metric_set_gauge("tickemate_cost_saving_rate",
                         float(out["roi"]["total"]["saving_rate"] or 0))
        metric_set_gauge("tickemate_estimated_cost_saved_cny",
                         float(out["roi"]["total"]["saved_cost_cny"] or 0))
    return out


@app.get("/cost/stats")
def cost_stats_api(days: int = 7) -> dict:
    """成本分级路由看板：按档位/阶段/模型统计 token 与估算费用，附 ROI 对比。"""
    return _cost_report(days)


@app.get("/cost/roi")
def cost_roi_api(days: int = 7) -> dict:
    """ROI 可观测：相对 always_standard 实测基线的节省额/节省率与各档占比。"""
    return _cost_report(days)["roi"]


@app.get("/hard-cases")
@_readable_hard_case_error
def hard_cases(include_resolved: bool = False, limit: int = 200) -> dict:
    """难例池：线上真实 query 中 Agent 没做好的样本，按 reason 分类。"""
    return {"stats": hard_case_stats(), "cases": list_hard_cases(include_resolved, limit)}


@app.post("/hard-cases")
@_readable_hard_case_error
def add_hard_case_api(query: str, source: str = "", category: str = "",
                      reason: str = "manual", _=Depends(guard)) -> dict:
    """手动往难例池加一条（对抗难例/人工标注）。"""
    cid = add_hard_case(query, source, category, reason)
    return {"ok": True, "case_id": cid}


@app.patch("/hard-cases/{case_id}/resolve")
@_readable_hard_case_error
def resolve_hard_case_api(case_id: int, resolved: bool = True, note: str = "",
                          _=Depends(guard)) -> dict:
    """人工确认修复 / 重新打开难例。自动复测见 POST /hard-cases/recheck。"""
    ok = resolve_hard_case(case_id, resolved, by="manual",
                           note=note or ("人工确认修复" if resolved else ""))
    if not ok:
        raise HTTPException(status_code=404, detail="难例不存在")
    return {"ok": True, "case_id": case_id, "resolved": resolved}


@app.post("/hard-cases/recheck")
@_readable_hard_case_error
def hard_cases_recheck(limit: int = 10, force: bool = False,
                       _=Depends(guard)) -> dict:
    """服务端影子回放复测未解决难例（修复后自动收敛，不依赖人工点按钮）。

    回放使用难例当时保存的上下文在后台重跑，不写用户会话、不再入人工队列；
    配置指纹未变时跳过，避免重复调用模型。
    """
    from .hard_case_loop import recheck_open_cases

    return {"ok": True, **recheck_open_cases(limit=limit, force=force)}


# ---------------------------------------------------------------- 人工闭环（第④项）

@app.get("/human/reason-codes")
def human_reason_codes() -> dict:
    """原因码字典与分级 SLA 分钟数——前端派单/坐席培训用。"""
    return {"codes": {k: {"label": v[0], "sla_minutes": v[1]}
                      for k, v in REASON_POLICY.items()}}


@app.get("/human/queue")
def human_queue_list(status: Optional[str] = None, assignee: Optional[str] = None,
                     overdue: Optional[bool] = None, limit: int = 100) -> dict:
    """坐席队列：支持按状态/坐席/是否超时过滤，每项附带 wait_minutes 与 overdue。"""
    try:
        items = list_queue(status, assignee, overdue, limit)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"stats": queue_stats(), "items": items}


@app.get("/human/queue/ticket/{ticket_id}")
def human_queue_by_ticket(ticket_id: str) -> dict:
    """按会话/工单号取最近一张人工工单（含状态与结单回复），供对话面板接收人工回复。"""
    return {"item": latest_by_ticket(ticket_id)}


@app.get("/human/queue/{queue_id}")
def human_queue_detail(queue_id: int) -> dict:
    """单条人工工单详情，含完整状态变更流水。"""
    item = get_queue_item(queue_id)
    if not item:
        raise HTTPException(status_code=404, detail="人工工单不存在")
    return item


def _body_value(query_value, body: Optional[HumanActionIn], field: str, default=""):
    """同时兼容 query 参数与 JSON 请求体：query 显式给了就优先，否则取 body。"""
    if query_value not in (None, ""):
        return query_value
    if body is not None:
        value = getattr(body, field, None)
        if value is not None:
            return value
    return default


@app.post("/human/queue/{queue_id}/claim")
def human_claim(queue_id: int, assignee: str = "",
                body: Optional[HumanActionIn] = None, _=Depends(guard)) -> dict:
    """坐席接单：pending/returned → claimed。"""
    assignee = _body_value(assignee, body, "assignee", "")
    try:
        return {"ok": True, "item": claim(queue_id, assignee)}
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/human/queue/{queue_id}/note")
def human_note(queue_id: int, note: str = "", actor: str = "",
               body: Optional[HumanActionIn] = None, _=Depends(guard)) -> dict:
    """追加处置备注，不改变工单状态。"""
    note = _body_value(note, body, "note", "")
    actor = _body_value(actor, body, "actor", "")
    try:
        return {"ok": True, "item": add_note(queue_id, mask_pii(note), actor)}
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/human/queue/{queue_id}/reply")
def human_reply_to_customer(queue_id: int, resolution: str = "", actor: str = "",
                            body: Optional[HumanActionIn] = None, _=Depends(guard)) -> dict:
    """人工中间回复：送达客户并保持接管中，不结单、不回流反馈/难例。"""
    resolution = _body_value(resolution, body, "resolution", "")
    actor = _body_value(actor, body, "actor", "")
    try:
        return {"ok": True, "item": human_reply(queue_id, resolution, actor)}
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/human/queue/{queue_id}/resolve")
def human_resolve(queue_id: int, resolution: str = "", actor: str = "",
                  adopted: bool = True, to_hard_case: bool = True,
                  body: Optional[HumanActionIn] = None, _=Depends(guard)) -> dict:
    """结单并自动回流：写反馈、算改写幅度、按规则沉淀难例，无需再手工调 /feedback。"""
    resolution = _body_value(resolution, body, "resolution", "")
    actor = _body_value(actor, body, "actor", "")
    if body is not None:
        if body.adopted is not None:
            adopted = body.adopted
        if body.to_hard_case is not None:
            to_hard_case = body.to_hard_case
    try:
        return {"ok": True, "item": resolve(queue_id, mask_pii(resolution), actor,
                                            adopted, to_hard_case)}
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/human/queue/{queue_id}/return")
def human_return(queue_id: int, actor: str = "", reason: str = "",
                 body: Optional[HumanActionIn] = None, _=Depends(guard)) -> dict:
    """退回重跑：立即用当前配置重跑 AI；解决了就回填用户对话，未解决则回到待处置队列。"""
    actor = _body_value(actor, body, "actor", "")
    reason = _body_value(reason, body, "reason", "")
    try:
        return {"ok": True, "item": return_to_ai(queue_id, actor, reason)}
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/human/stats")
def human_stats() -> dict:
    """人工闭环看板：待办/超时/原因码分布/平均处置时长/回流数。"""
    return queue_stats()


# ---------------------------------------------------------------- KB 工程化（第②项）

@app.get("/kb/entries")
def kb_list(status: Optional[str] = None, limit: int = 200) -> dict:
    """列出知识条目登记（版本/状态/生效窗口/优先级/审核人）。"""
    return {"entries": list_entries(status, limit), "conflicts": detect_conflicts()}


@app.get("/kb/sources")
def kb_sources() -> dict:
    """全部正文来源清单（md 切块视角）与登记状态合并。

    为什么单独给这个接口：注册表只存"已登记"的元信息，线上库没登记过任何
    条目时 /kb/entries 返回空，页面既看不到 38 条正文来源，也没有任何可点的
    登记/发布入口。这里把"未登记（默认生效）"的来源也列出来，页面才能对
    未登记条款执行登记，形成 登记→草稿→发布→下架→注销 的完整闭环。
    """
    from .rag import load_kb_chunks

    registry = {e["source"]: e for e in list_entries(limit=1000)}
    rows: dict[str, dict] = {}
    for chunk in load_kb_chunks():
        src = chunk.get("source") or ""
        if not src:
            continue
        row = rows.setdefault(src, {
            "source": src, "chars": 0, "registered": False, "status": "unregistered",
            "version": None, "priority": 0, "effective_from": None,
            "effective_to": None, "updated_at": None, "change_note": "",
        })
        row["chars"] += len(chunk.get("text") or "")
    for src, row in rows.items():
        entry = registry.get(src)
        if entry:
            row.update({
                "registered": True, "status": entry["status"], "version": entry["version"],
                "priority": entry["priority"], "effective_from": entry["effective_from"],
                "effective_to": entry["effective_to"], "updated_at": entry["updated_at"],
                "change_note": entry["change_note"],
            })
    return {"total": len(rows), "registered": sum(1 for r in rows.values() if r["registered"]),
            "sources": list(rows.values())}


@app.post("/kb/entries")
def kb_upsert(
    source: str,
    topic: str = "",
    status: str = "draft",
    priority: int = 0,
    effective_from: Optional[str] = None,
    effective_to: Optional[str] = None,
    content_hash_value: str = "",
    change_note: str = "",
    actor: str = "",
    bump_version: bool = False,
    _=Depends(guard),
) -> dict:
    """登记/更新一个条目。默认 draft——登记后不会立刻进检索，需 publish。

    source 必须与 md 切块里的 source 一致（形如 退款与售后.md#退款到账时间），
    否则这条登记"挂不上"任何正文，策略过滤时对现有条款无影响。
    """
    try:
        entry = upsert_entry(
            source, topic, status, priority, effective_from, effective_to,
            content_hash_value, change_note, actor, bump_version,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "entry": entry}


@app.delete("/kb/entries")
def kb_delete(source: str, actor: str = "", _=Depends(guard)) -> dict:
    """删除登记（不删 md 正文）。删除后该 source 回到"未登记=默认放行"。

    用于验证脚本收尾清理，避免演示/测试留下脏登记。
    """
    if not delete_entry(source, actor):
        raise HTTPException(status_code=404, detail="条目不存在")
    return {"ok": True, "source": source}


@app.post("/kb/publish")
def kb_publish(source: str, actor: str = "", priority: Optional[int] = None,
               _=Depends(guard)) -> dict:
    """审核通过：draft → published，可同时调整冲突优先级。

    source 用 query 参数而非 path：source 形如 `退款与售后.md#退款到账时间`，
    `#` 在 URL 里是 fragment 分隔符，放 path 中会被截断导致 404（踩过这个坑）。
    """
    if not publish(source, actor, priority):
        raise HTTPException(status_code=404, detail="条目不存在")
    return {"ok": True, "source": source, "status": "published"}


@app.post("/kb/archive")
def kb_archive(source: str, actor: str = "", _=Depends(guard)) -> dict:
    """下架：条目不再进检索，但保留版本历史。source 同样用 query 参数。"""
    if not archive(source, actor):
        raise HTTPException(status_code=404, detail="条目不存在")
    return {"ok": True, "source": source, "status": "archived"}


@app.get("/kb/conflicts")
def kb_conflicts() -> dict:
    """检测同 topic 多条 published 的潜在冲突（发布前先看这里）。"""
    conflicts = detect_conflicts()
    return {"count": len(conflicts), "conflicts": conflicts}


@app.get("/kb/audit")
def kb_audit_log(source: Optional[str] = None, limit: int = 100) -> dict:
    """审核/变更流水：谁在何时发布/下架了哪条。合规追溯用。"""
    return {"events": audit_log(source, limit)}


@app.post("/kb/reindex")
def kb_reindex(apply_policy: bool = True, _=Depends(guard)) -> dict:
    """重建检索索引。改完 md 或发布/下架条目后调一次，立即生效无需重启。"""
    return rebuild_index(apply_policy=apply_policy)


@app.get("/kb/preview")
def kb_preview() -> dict:
    """预览当前"策略过滤后真正进入检索的条款"——验证草稿/过期/冲突是否生效。"""
    from .kb_registry import last_policy_report
    chunks = load_kb_chunks_managed()
    return {
        "available": len(chunks),
        "sources": [c["source"] for c in chunks],
        "policy": last_policy_report(),
    }


@app.get("/trace/{ticket_id}")
def trace(ticket_id: str) -> dict:
    """回看某条工单的节点轨迹，调试用。"""
    return {"ticket_id": ticket_id, "events": read_trace(ticket_id)}


# ------------------------------------------------------------------ 合规（第⑦项）

@app.get("/compliance/check")
def compliance_check_api() -> dict:
    """可执行合规自检：鉴权/CORS/审计链/PII/留存/真实后端逐项实测。"""
    return compliance_check()


@app.get("/compliance/audit-verify")
def compliance_audit_verify() -> dict:
    """校验审计哈希链，返回篡改行与断链位置；同步刷新告警 gauge。"""
    chain = audit.verify_chain()
    from .metrics import set_gauge
    set_gauge("tickemate_audit_chain_broken",
              len(chain.get("tampered", [])) + len(chain.get("chain_breaks", [])))
    return chain


@app.get("/audit/events")
def audit_events_api(limit: int = 100, action: Optional[str] = None,
                     actor: Optional[str] = None) -> dict:
    """按操作人/动作查询审计流水（只含 key 指纹与脱敏摘要）。"""
    return {
        "events": audit.list_events(limit=limit, action=action, actor=actor),
        "stats": audit.audit_stats(),
    }


@app.post("/compliance/purge")
def compliance_purge_api(dry_run: bool = True) -> dict:
    """按留存策略清理过期业务/审计数据；默认 dry_run=true 只统计。"""
    return purge_expired(dry_run=dry_run)


@app.post("/compliance/delete-subject")
def compliance_delete_subject_api(ticket_id: str, actor: str = "system") -> dict:
    """按工单主体删除全部关联业务数据，并留一条删除审计。"""
    try:
        return delete_subject(ticket_id, actor=actor)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


# ------------------------------------------------------------------ 灰度 / A-B（第⑧项）

def _actor(request: Request) -> str:
    return getattr(request.state, "actor", "system") or "system"


@app.get("/experiments")
def experiments_list() -> dict:
    """实验清单与当前灰度实况。"""
    return {"experiments": exp_mod.list_experiments(),
            "active": exp_mod.active_info()}


@app.post("/experiments")
def experiments_create(payload: ExperimentIn, request: Request) -> dict:
    """创建 draft 实验；校验变体权重、指标与护栏。"""
    try:
        return exp_mod.create_experiment(
            name=payload.name, variants=payload.variants,
            baseline_variant=payload.baseline_variant,
            primary_metric=payload.primary_metric,
            guardrails=payload.guardrails, traffic_pct=payload.traffic_pct,
            actor=_actor(request),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.get("/experiments/{name}")
def experiments_detail(name: str) -> dict:
    """实验配置 + 实时 A/B 指标报告。"""
    exp = exp_mod.get_experiment(name)
    if not exp:
        raise HTTPException(status_code=404, detail=f"实验 {name} 不存在")
    return {"experiment": exp, "report": exp_mod.experiment_report(name)}


@app.get("/experiments/{name}/report")
def experiments_report(name: str) -> dict:
    """A/B 指标、相对 lift 与显著性（样本不足时不下结论）。"""
    try:
        return exp_mod.experiment_report(name)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


@app.post("/experiments/{name}/start")
def experiments_start(name: str, request: Request, traffic_pct: int = 10) -> dict:
    """启动灰度，默认 10% 流量起步。"""
    try:
        return exp_mod.start_experiment(name, traffic_pct=traffic_pct,
                                        actor=_actor(request))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.post("/experiments/{name}/traffic")
def experiments_traffic(name: str, traffic_pct: int, request: Request) -> dict:
    """渐进调整灰度比例 0..100；已入灰度 bucket 的变体不变。"""
    try:
        return exp_mod.set_traffic(name, traffic_pct, actor=_actor(request))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.post("/experiments/{name}/pause")
def experiments_pause(name: str, request: Request, reason: str = "") -> dict:
    """暂停实验，流量立即归零。"""
    try:
        return exp_mod.pause_experiment(name, actor=_actor(request), reason=reason)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.post("/experiments/{name}/rollback")
def experiments_rollback(name: str, request: Request, reason: str = "人工回滚") -> dict:
    """一键回滚：流量归零、状态 rolled_back、原因入审计。"""
    try:
        return exp_mod.rollback_experiment(name, reason=reason, actor=_actor(request))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.post("/experiments/{name}/complete")
def experiments_complete(name: str, request: Request) -> dict:
    """胜出归档，结束实验分流。"""
    try:
        return exp_mod.complete_experiment(name, actor=_actor(request))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.post("/experiments/{name}/guardrail-check")
def experiments_guardrail_check(name: str, auto_rollback: bool = True) -> dict:
    """手动/定时触发护栏核对；越界时按 auto_rollback 自动回滚。"""
    try:
        return exp_mod.guardrail_check(name, auto_rollback=auto_rollback)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


# ------------------------------------------------------------------ Prompt 版本管理（第⑨项）

def _public_prompt_resolve(override_version: str = "") -> dict:
    """解析实况的展示版：只给版本/来源等元信息，不把模板正文整段吐给页面。"""
    r = prompt_mod.resolve_all(override_version)
    return {"prompt_version": r["prompt_version"],
            "override_version": r["override_version"],
            "override_miss": r["override_miss"],
            "resolved": {n: {k: v for k, v in d.items() if k != "content"}
                         for n, d in r["resolved"].items()}}


@app.get("/prompts")
def prompts_overview() -> dict:
    """版本清单、当前生效与解析实况。"""
    return {"versions": prompt_mod.list_versions(),
            "active": prompt_mod.active_versions(),
            "registry": prompt_mod.registry_info(),
            "resolve": _public_prompt_resolve()}


@app.get("/prompts/report")
def prompts_report() -> dict:
    """按 prompt_version 归因的效果对比：哪一版更好，用数据说话。"""
    return prompt_mod.version_report()


@app.get("/prompts/history")
def prompts_history(name: str = "", limit: int = 20) -> dict:
    """激活历史（最近在前），用于定位回滚目标与复盘。"""
    return {"history": prompt_mod.activation_history(name or None, min(limit, 100))}


@app.get("/prompts/resolve")
def prompts_resolve(override_version: str = "") -> dict:
    """解析实况：实验变体覆盖是否命中、最终生效哪版正文（不返回正文）。"""
    return _public_prompt_resolve(override_version)


@app.post("/prompts/versions")
def prompts_create(payload: PromptVersionIn, request: Request) -> dict:
    """登记一版 prompt（draft，不自动生效）；上线前校验锚点与占位符。"""
    try:
        return prompt_mod.create_version(payload.name, payload.version, payload.content,
                                         changelog=payload.changelog, actor=_actor(request))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.get("/prompts/versions/{name}/{version}")
def prompts_detail(name: str, version: str) -> dict:
    """版本详情，含正文与 sha256，便于核对线上到底跑了什么。"""
    row = prompt_mod.get_version(name, version)
    if not row:
        raise HTTPException(status_code=404, detail=f"版本 {name}/{version} 不存在")
    return row


@app.post("/prompts/versions/{name}/{version}/activate")
def prompts_activate(name: str, version: str, request: Request) -> dict:
    """设为全局生效；同 name 的旧 active 自动归档，写 prompt.activate 审计。"""
    try:
        return {"version": prompt_mod.activate(name, version, actor=_actor(request)),
                "active": prompt_mod.active_versions()}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.post("/prompts/versions/{name}/{version}/archive")
def prompts_archive(name: str, version: str, request: Request) -> dict:
    """下线当前生效版本，回到代码内置基线。"""
    try:
        return {"version": prompt_mod.archive_version(name, version, actor=_actor(request)),
                "active": prompt_mod.active_versions()}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.post("/prompts/rollback")
def prompts_rollback(name: str, request: Request) -> dict:
    """一键回滚到上一个激活过的版本；无历史则下线当前版本回到内置基线。"""
    try:
        return prompt_mod.rollback_active(name, actor=_actor(request))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
