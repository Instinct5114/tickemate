"""全局配置：模型 Provider、检索后端、运行开关。

换模型只改环境变量，业务代码不动 —— 这是"不要和厂商绑死"的最小实践。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

from dotenv import load_dotenv

load_dotenv()


def _b(name: str, default: bool = False) -> bool:
    return os.getenv(name, "1" if default else "0").lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    # ---- 模型（DeepSeek 走 OpenAI 兼容协议，所以能直接用 ChatOpenAI 封装）
    api_key: str = os.getenv("DEEPSEEK_API_KEY", "")
    base_url: str = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
    model: str = os.getenv("MODEL_NAME", "deepseek-chat")
    temperature: float = float(os.getenv("TEMPERATURE", "0.0"))

    # ---- 主开关：USE_LLM=0 时全部节点走离线兜底逻辑
    # 0 = 离线兜底（无 key 也能跑通）；1 = 接真实模型，超时自动回退离线。
    use_llm: bool = _b("USE_LLM", False)

    # ---- 路由阈值
    confidence_threshold: float = float(os.getenv("CONFIDENCE_THRESHOLD", "0.6"))
    max_retry: int = int(os.getenv("MAX_RETRY", "1"))
    # 审核 Agent 允许打回重写的次数。默认 1 次（最多产出 2 版草稿）：
    # 打回一次还不合格，说明该问题的知识覆盖本身有问题，继续重写只是烧额度。
    max_review_round: int = int(os.getenv("MAX_REVIEW_ROUND", "1"))

    # ---- 存储路径
    sqlite_path: str = os.getenv("SQLITE_PATH", "./data/ticket.db")
    kb_dir: str = os.getenv("KB_DIR", "./data/kb")
    chroma_dir: str = os.getenv("CHROMA_DIR", "./data/chroma")
    log_dir: str = os.getenv("LOG_DIR", "./logs")

    # ---- 检索后端：auto | hybrid | qwen | keyword | minilm
    # auto    = 配了 EMBEDDING_API_KEY 就走 hybrid，没配就 keyword（不猜、不硬失败）
    # hybrid  = 向量检索 + 关键词检索，RRF 融合（推荐）
    # qwen    = 纯向量检索（千问 text-embedding-v4，OpenAI 兼容协议）
    # keyword = 零依赖字符重合，永远可用的兜底
    # minilm  = Chroma 默认本地 ONNX 模型（英文模型，需先装 chromadb，中文效果弱）
    embedding_backend: str = os.getenv("EMBEDDING_BACKEND", "auto")
    top_k: int = int(os.getenv("TOP_K", "3"))

    # ---- 远程 embedding（通义千问 / 任意 OpenAI 兼容厂商）
    # 换厂商只改下面三个环境变量，代码不动。
    embedding_api_key: str = os.getenv("EMBEDDING_API_KEY", "")
    embedding_base_url: str = os.getenv(
        "EMBEDDING_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1"
    )
    embedding_model: str = os.getenv("EMBEDDING_MODEL", "text-embedding-v4")
    embedding_dim: int = int(os.getenv("EMBEDDING_DIM", "1024"))
    # 早先这里有个 hybrid_vector_weight（加权求和用）。改成 RRF 倒数排名融合后
    # 就没有"权重"这个概念了 —— RRF 只看名次不看分数，两路天然对等。
    # 留着不删的后果是：改它完全没效果，却让人以为调过了（和 required_info
    # 那种"配置齐全但没人读"是同一类坑），所以直接删掉。

    # ---- 服务
    host: str = os.getenv("HOST", "127.0.0.1")
    port: int = int(os.getenv("PORT", "8000"))
    hf_endpoint: str = os.getenv("HF_ENDPOINT", "")

    # ---- 安全合规（第⑦项）：鉴权默认开，白名单不为空才允许启动
    auth_enabled: bool = _b("AUTH_ENABLED", True)
    api_keys: str = os.getenv("API_KEYS", "")          # 逗号分隔的白名单
    demo_api_key: str = os.getenv("DEMO_API_KEY", "")  # 演示控制台服务端签发会话所用凭据（前端不可见）
    # 服务端会话（前端零密钥）：GET / 自动下发 HttpOnly Cookie，浏览器不接触 API_KEYS
    session_enabled: bool = _b("SESSION_ENABLED", True)
    # 会话签名密钥（生产第 2 步）：与 API_KEYS 完全解耦，逗号分隔多值时第一个签发、其余仅验签
    session_secret: str = os.getenv("SESSION_SECRET", "")
    session_key_file: str = os.getenv("SESSION_KEY_FILE", "./data/session_keys.json")
    session_rotate_grace: int = int(os.getenv("SESSION_ROTATE_GRACE", "0"))  # 轮换后旧密钥验签宽限秒
    session_secret_required: bool = _b("SESSION_SECRET_REQUIRED", False)
    app_env: str = os.getenv("APP_ENV", "dev")  # prod/production 时强制显式配置 SESSION_SECRET
    session_ttl: int = int(os.getenv("SESSION_TTL", "28800"))
    # 会话状态/吊销/并发限制（生产第 3 步）：auto 下 Redis 可用即跨实例共享，redis 强制
    session_state_backend: str = os.getenv("SESSION_STATE_BACKEND", "auto")
    session_max_concurrent: int = max(0, int(os.getenv("SESSION_MAX_CONCURRENT", "3")))
    cookie_secure: bool = _b("COOKIE_SECURE", False)       # HTTPS 部署时打开
    # 真实登录与 RBAC（生产第 1 步）：默认开；留空 AUTH_USERS 时使用内置演示账号并告警
    login_enabled: bool = _b("LOGIN_ENABLED", True)
    auth_users: str = os.getenv("AUTH_USERS", "")
    # 网关 / BFF 与 mTLS（生产第 4 步）：默认不信任上游头，单机启动零影响
    gateway_trusted: bool = _b("GATEWAY_TRUSTED", False)
    gateway_token: str = os.getenv("GATEWAY_TOKEN", "")
    gateway_mtls_required: bool = _b("GATEWAY_MTLS_REQUIRED", False)
    gateway_mtls: str = os.getenv("GATEWAY_MTLS", "optional")  # on|optional|off
    gateway_host: str = os.getenv("GATEWAY_HOST", "127.0.0.1")
    gateway_port: int = int(os.getenv("GATEWAY_PORT", "8443"))
    gateway_upstream: str = os.getenv("GATEWAY_UPSTREAM", "http://127.0.0.1:8000")
    gateway_cert_dir: str = os.getenv("GATEWAY_CERT_DIR", "deploy/gateway/certs")
    # 密钥托管（生产第 5 步）：env 默认；http 从 Vault/KMS 拉取敏感凭据，内存缓存
    secret_backend: str = os.getenv("SECRET_BACKEND", "env")  # env|http
    secret_kms_url: str = os.getenv("SECRET_KMS_URL", "")
    secret_kms_token: str = os.getenv("SECRET_KMS_TOKEN", "")
    secret_kms_keys: str = os.getenv(
        "SECRET_KMS_KEYS", "SESSION_SECRET,GATEWAY_TOKEN,API_KEYS,AUTH_USERS"
    )
    secret_kms_ttl: int = max(1, int(os.getenv("SECRET_KMS_TTL", "60")))
    secret_kms_timeout: float = float(os.getenv("SECRET_KMS_TIMEOUT", "3"))
    secret_kms_on_error: str = os.getenv("SECRET_KMS_ON_ERROR", "fail")  # fail|stale
    secret_kms_verify_tls: bool = _b("SECRET_KMS_VERIFY_TLS", True)
    # CORS 不默认通配：只允许本机演示页来源，生产用 CORS_ALLOW_ORIGINS 显式配置
    cors_allow_origins: str = os.getenv(
        "CORS_ALLOW_ORIGINS", "http://127.0.0.1:8000,http://127.0.0.1:8501,https://127.0.0.1:8443"
    )
    # 限流默认开启：即使鉴权关闭，也能防匿名刷接口烧掉 LLM 额度。
    rate_limit_enabled: bool = _b("RATE_LIMIT_ENABLED", True)
    rate_limit_qpm: int = int(os.getenv("RATE_LIMIT_QPM", "60"))    # 写操作每客户端每分钟请求数
    rate_limit_day: int = int(os.getenv("RATE_LIMIT_DAY", "3000"))  # 写操作每客户端每日请求数
    # 只读轮询/看板查询独立配额，避免高频刷新挤占工单处理与 LLM 写额度
    rate_limit_read_qpm: int = int(os.getenv("RATE_LIMIT_READ_QPM", "180"))
    rate_limit_read_day: int = int(os.getenv("RATE_LIMIT_READ_DAY", "20000"))
    # auto：配了 REDIS_URL 且 Redis 可用则跨实例共享计数，否则退化为进程内内存
    rate_limit_backend: str = os.getenv("RATE_LIMIT_BACKEND", "auto")
    # 数据留存与 PII 策略（第⑦项）：业务数据默认 90 天，审计留 365 天
    data_retention_days: int = int(os.getenv("DATA_RETENTION_DAYS", "90"))
    audit_retention_days: int = int(os.getenv("AUDIT_RETENTION_DAYS", "365"))
    pii_policy: str = os.getenv("PII_POLICY", "strict")  # strict=mask + 入库前再脱敏

    # ---- 模型调用韧性：超时 + 重试
    # 不设超时是大忌：上游卡住会一直占着工作线程，几个请求就能把服务拖垮。
    llm_timeout: float = float(os.getenv("LLM_TIMEOUT", "30"))
    llm_max_retries: int = int(os.getenv("LLM_MAX_RETRIES", "2"))

    # ---- 结果缓存：相同/近似政策咨询不重复调 LLM
    # 只缓存"无订单、无工具结果"的纯政策问答；带上下文的一律不缓存（会答错）。
    cache_enabled: bool = _b("CACHE_ENABLED", True)
    cache_ttl: int = int(os.getenv("CACHE_TTL", "600"))       # 秒
    cache_size: int = int(os.getenv("CACHE_SIZE", "256"))     # 条

    # ---- 存储与缓存后端分级（第⑤项）
    # auto：配了 DATABASE_URL 且装了 psycopg 就走 PostgreSQL，否则 SQLite；
    # 显式 sqlite/postgres 时若依赖或连接不可用则启动失败并报明确原因，不静默骗人。
    db_backend: str = os.getenv("DB_BACKEND", "auto")
    database_url: str = os.getenv("DATABASE_URL", "")
    db_pool_size: int = int(os.getenv("DB_POOL_SIZE", "10"))
    # auto：配了 REDIS_URL 且装了 redis 就走 Redis+本地近重复双层缓存，否则纯内存
    cache_backend: str = os.getenv("CACHE_BACKEND", "auto")
    redis_url: str = os.getenv("REDIS_URL", "")
    redis_timeout: float = float(os.getenv("REDIS_TIMEOUT", "1.0"))

    extra: dict = field(default_factory=dict)


settings = Settings()


def get_llm(temperature: float | None = None):
    """统一获取 chat 模型。

    换成通义千问 / Kimi / 智谱时，只改 base_url 与 model 两个环境变量即可。
    没有 OpenAI 账号不影响：这里用的是 OpenAI 兼容协议，不是 OpenAI 的服务。
    """
    from langchain_openai import ChatOpenAI

    if not settings.api_key:
        raise RuntimeError(
            "未找到 DEEPSEEK_API_KEY。请 cp .env.example .env 并填入 key，"
            "或保持 USE_LLM=0 使用离线兜底链路。"
        )
    return ChatOpenAI(
        model=settings.model,
        api_key=settings.api_key,
        base_url=settings.base_url,
        temperature=settings.temperature if temperature is None else temperature,
        timeout=settings.llm_timeout,        # 单次调用超时，防上游卡死
        max_retries=settings.llm_max_retries,  # 网络抖动自动重试
    )
