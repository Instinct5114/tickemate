"""网关 / BFF 信任边界（生产演进第 4 步）。

单端口 FastAPI 直接暴露公网有三个硬伤：
1. TLS 终止、双向 TLS 客户端证书校验让应用框架各自实现，容易漏配；
2. 安全响应头（HSTS / CSP / nosniff）散落在各入口，无法统一治理；
3. 网关透传的客户端证书身份头若被外部伪造，后端直接信任等于零防护。

这里把边界划清：
- 网关（Nginx 或内置 Python TLS 代理）负责 TLS 终止、mTLS、安全头，
  并清除客户端伪造的 X-Client-Cert-* / X-Forwarded-* 后重新注入；
- 后端只在 GATEWAY_TRUSTED=1 时信任网关头，且必须校验共享 GATEWAY_TOKEN
  （常量时间比对）；直连后端无法伪造证书身份；
- GATEWAY_MTLS_REQUIRED=1 要求每次请求都有网关验签成功的客户端证书，
  否则 403；该开关不允许在未开启 GATEWAY_TRUSTED 时单独打开（防假安全）；
- 证书 DN 只以 SHA-256 前 12 位指纹进入审计，不把明文身份写进日志。
"""
from __future__ import annotations

import hashlib
import hmac
from typing import Any

from fastapi import HTTPException, Request

from . import secret_provider
from .config import settings

CERT_SUBJECT_HEADER = "X-Client-Cert-Subject"
CERT_VERIFY_HEADER = "X-Client-Cert-Verify"
CERT_SERIAL_HEADER = "X-Client-Cert-Serial"
GATEWAY_TOKEN_HEADER = "X-Gateway-Token"


def cert_subject_hash(subject: str | None) -> str:
    """证书主体只留指纹，避免 DN 中的组织/姓名明文进入审计表。"""
    if not subject:
        return ""
    return hashlib.sha256(subject.encode("utf-8")).hexdigest()[:12]


def gateway_token() -> str:
    """共享令牌可能来自环境变量或外部 KMS，统一入口避免多处不一致。"""
    return str(secret_provider.get("GATEWAY_TOKEN", settings.gateway_token) or "").strip()


def validate_gateway_config() -> None:
    """启动自检：网关信任模式必须配足共享密钥，mTLS 强制必须建立在可信网关之上。"""
    trusted = bool(settings.gateway_trusted)
    token = gateway_token()
    if trusted and len(token) < 16:
        raise RuntimeError(
            "GATEWAY_TRUSTED=1 必须配置至少 16 字符的 GATEWAY_TOKEN（与 API_KEYS 独立），"
            "拒绝以无共享密钥状态信任上游头"
        )
    if settings.gateway_mtls_required and not trusted:
        raise RuntimeError(
            "GATEWAY_MTLS_REQUIRED=1 要求同时开启 GATEWAY_TRUSTED=1；"
            "否则客户端可直连后端伪造证书头，属于假安全"
        )
    if settings.gateway_mtls not in ("on", "optional", "off"):
        raise RuntimeError(
            f"GATEWAY_MTLS 只能是 on / optional / off，当前为 {settings.gateway_mtls!r}"
        )


def verify_gateway(request: Request) -> None:
    """全局 FastAPI 依赖：校验网关共享令牌并把验签后的证书身份挂到 request.state。"""
    headers = getattr(request, "headers", {}) or {}
    trusted = bool(settings.gateway_trusted)
    request.state.client_cert = None
    request.state.gateway_verified = False
    if not trusted:
        # 未声明信任网关时一律忽略 X-Client-Cert-*，防止绕过直连注入身份
        return

    token = headers.get(GATEWAY_TOKEN_HEADER, "")
    expected = gateway_token()
    if not token or not expected or not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=401, detail="未经网关授权的请求")

    # 仅通过共享令牌校验后，才允许下游信任网关注入的 X-Forwarded-* / 证书身份头
    request.state.gateway_verified = True

    verify = headers.get(CERT_VERIFY_HEADER, "")
    subject = headers.get(CERT_SUBJECT_HEADER, "")
    serial = headers.get(CERT_SERIAL_HEADER, "")
    if settings.gateway_mtls_required and (verify != "SUCCESS" or not subject):
        raise HTTPException(status_code=403, detail="该入口要求双向 TLS 客户端证书")

    if verify == "SUCCESS" and subject:
        request.state.client_cert = {
            "subject": subject,
            "subject_hash": cert_subject_hash(subject),
            "serial": serial,
        }


def client_cert_info(request: Request) -> dict[str, Any]:
    """给 /bff/bootstrap 与合规页披露当前请求的证书身份（仅指纹）。"""
    cert = getattr(getattr(request, "state", None), "client_cert", None)
    return {
        "trusted_gateway": bool(settings.gateway_trusted),
        "mtls_required": bool(settings.gateway_mtls_required),
        "token_configured": bool(gateway_token()),
        "client_cert_present": bool(cert),
        "client_cert_subject_hash": cert["subject_hash"] if cert else "",
        "client_cert_serial": cert.get("serial", "") if cert else "",
    }
