"""接口安全：API Key 鉴权 + 滑动窗口限流。

为什么要有这一层：
公网演示链接对所有人开放，若不设防，任何人都能刷 /tickets/process，
直接烧掉 DeepSeek 额度。企业级接口至少要能回答两个问题：
    1. 谁在调？（鉴权）
    2. 调多快、调多少？（限流）

设计取舍：
- 鉴权默认关闭（AUTH_ENABLED=0），保证演示链接开箱可用；生产置 1 并配白名单。
- 限流默认开启，即便鉴权关闭也能兜住匿名刷量；阈值可用环境变量调。
- 演示页通过 DEMO_API_KEY 带上一个公共 key，纳入同一套限流口径。
- 实现是进程内内存版：单机演示足够；多实例生产应换成 Redis 共享计数器
  （接口已抽象成 check()，替换实现不影响调用方）。
"""
from __future__ import annotations

import threading
import time
from collections import defaultdict, deque

from fastapi import Header, HTTPException, Request

from .config import settings
from .logging_conf import log


class SlidingWindowLimiter:
    """按 client key 分别计数的滑动窗口限流器。

    两个窗口：
    - qpm：最近 60 秒内请求数 <= rate_limit_qpm
    - day：最近 24 小时内请求数 <= rate_limit_day
    超限时返回 (False, 窗口名)，调用方据此回 429。
    """

    def __init__(self, qpm: int, per_day: int):
        self.qpm = max(qpm, 1)
        self.per_day = max(per_day, 1)
        self._minute: dict[str, deque[float]] = defaultdict(deque)
        self._day: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str) -> tuple[bool, str]:
        now = time.monotonic()
        with self._lock:
            mq = self._minute[key]
            while mq and mq[0] <= now - 60:
                mq.popleft()
            dq = self._day[key]
            while dq and dq[0] <= now - 86400:
                dq.popleft()
            if len(mq) >= self.qpm:
                return False, "每分钟"
            if len(dq) >= self.per_day:
                return False, "每日"
            mq.append(now)
            dq.append(now)
            return True, ""

    def reset(self, key: str | None = None) -> None:
        """清计数，测试用。"""
        with self._lock:
            if key is None:
                self._minute.clear()
                self._day.clear()
            else:
                self._minute.pop(key, None)
                self._day.pop(key, None)


_limiter = SlidingWindowLimiter(settings.rate_limit_qpm, settings.rate_limit_day)


def reset_limiter() -> None:
    _limiter.reset()


def _client_id(request: Request, api_key: str | None) -> str:
    """限流口径：有 key 用 key，无 key 退回 IP。"""
    if api_key:
        return f"key:{api_key}"
    forwarded = request.headers.get("x-forwarded-for", "")
    ip = forwarded.split(",")[0].strip() if forwarded else (request.client.host if request.client else "unknown")
    return f"ip:{ip}"


def guard(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> None:
    """FastAPI 依赖：先鉴权，再限流。任一不过直接抛 HTTPException。"""
    if settings.auth_enabled:
        allowed = {k.strip() for k in settings.api_keys.split(",") if k.strip()}
        if not x_api_key or x_api_key not in allowed:
            log("warning", "鉴权失败", client=_client_id(request, x_api_key))
            raise HTTPException(status_code=401, detail="无效或缺失的 API Key")

    if settings.rate_limit_enabled:
        cid = _client_id(request, x_api_key)
        ok, window = _limiter.check(cid)
        if not ok:
            log("warning", "触发限流", client=cid, window=window)
            raise HTTPException(status_code=429, detail=f"请求过于频繁，请稍后再试（{window}额度已用尽）")
