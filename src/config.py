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
    # Day1-Day3 保持 0，让链路在没有 key 的情况下也能跑通、能演示；
    # Day4 接入真实模型后置 1。
    use_llm: bool = _b("USE_LLM", False)

    # ---- 路由阈值
    confidence_threshold: float = float(os.getenv("CONFIDENCE_THRESHOLD", "0.6"))
    max_retry: int = int(os.getenv("MAX_RETRY", "1"))

    # ---- 存储路径
    sqlite_path: str = os.getenv("SQLITE_PATH", "./data/ticket.db")
    kb_dir: str = os.getenv("KB_DIR", "./data/kb")
    chroma_dir: str = os.getenv("CHROMA_DIR", "./data/chroma")
    log_dir: str = os.getenv("LOG_DIR", "./logs")

    # ---- 检索后端：auto | minilm | keyword
    # auto = 优先向量检索，装不上 embedding 模型时自动退化为关键词检索。
    # 这个降级设计是为了让你在 Day3 不会因为下载模型失败而卡一整天。
    embedding_backend: str = os.getenv("EMBEDDING_BACKEND", "auto")
    top_k: int = int(os.getenv("TOP_K", "3"))

    # ---- 服务
    host: str = os.getenv("HOST", "127.0.0.1")
    port: int = int(os.getenv("PORT", "8000"))
    hf_endpoint: str = os.getenv("HF_ENDPOINT", "")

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
    )
