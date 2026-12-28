"""内置 TLS 网关代理（生产演进第 4 步）：无 Docker/Nginx 也能真实演示 mTLS。

生产推荐用 deploy/gateway/nginx.conf（性能与功能更完整）；本代理提供等价的
TLS 终止 + mTLS 双向认证 + 安全响应头 + 上游身份头注入，便于本地/Windows 一键验收。

启动：
    python -m src.gateway_proxy
环境变量见 GATEWAY_*（src/config.py）。
"""
from __future__ import annotations

import http.client
import os
import ssl
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from .config import settings
from . import gateway as gw
from . import secret_provider

MAX_BODY = 10 * 1024 * 1024  # 10 MiB
HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade",
})
SECURITY_HEADERS = {
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "connect-src 'self'; frame-ancestors 'none'"
    ),
}
FORBIDDEN_FROM_CLIENT = frozenset({
    "x-client-cert-subject", "x-client-cert-verify", "x-client-cert-serial",
    "x-gateway-token", "x-forwarded-for", "x-forwarded-proto", "x-forwarded-host",
})


def _cert_paths() -> tuple[Path, Path, Path]:
    d = Path(settings.gateway_cert_dir)
    return d / "server.crt", d / "server.key", d / "ca.crt"


def _ssl_context() -> ssl.SSLContext:
    cert, key, ca = _cert_paths()
    for p in (cert, key, ca):
        if not p.is_file():
            raise RuntimeError(
                f"缺少 TLS 证书 {p}；先运行 python scripts/gen_mtls_certs.py 生成"
            )
    mode = settings.gateway_mtls
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
    ctx.load_verify_locations(cafile=str(ca))
    ctx.verify_mode = {
        "on": ssl.CERT_REQUIRED,
        "optional": ssl.CERT_OPTIONAL,
        "off": ssl.CERT_NONE,
    }[mode]
    return ctx


class _GatewayHTTPSServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: tuple[str, int], ctx: ssl.SSLContext):
        self._ctx = ctx
        super().__init__(addr, _ProxyHandler)

    def get_request(self):  # noqa: N802 - 覆盖标准库钩子以在 accept 时完成 TLS 握手
        sock, addr = self.socket.accept()
        try:
            return self._ctx.wrap_socket(sock, server_side=True), addr
        except (ssl.SSLError, OSError) as e:
            sock.close()
            raise e


class _ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _GatewayHTTPSServer

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("[gateway] " + (fmt % args) + "\n")

    def _proxy(self) -> None:
        length = self.headers.get("Content-Length", "0")
        try:
            size = max(0, int(length))
        except ValueError:
            self.send_error(400, "Invalid Content-Length")
            return
        if size > MAX_BODY:
            self.send_error(413, "Payload Too Large")
            return
        body = self.rfile.read(size) if size else b""

        up = urlparse(settings.gateway_upstream)
        conn = http.client.HTTPConnection(up.hostname or "127.0.0.1",
                                          up.port or 80, timeout=30)
        fwd: dict[str, str] = {}
        for k, v in self.headers.items():
            lk = k.lower()
            if lk in HOP_BY_HOP or lk in FORBIDDEN_FROM_CLIENT:
                continue
            fwd[k] = v
        fwd[gw.GATEWAY_TOKEN_HEADER] = secret_provider.get(
            "GATEWAY_TOKEN", settings.gateway_token)
        # 把外部原始 Host 与协议传给后端，供 Cookie 写请求的同源校验使用；
        # 浏览器 Origin 是 https://127.0.0.1:8443，而上游 Host 是 127.0.0.1:8000
        fwd["X-Forwarded-Host"] = self.headers.get("Host", "")
        fwd["X-Forwarded-Proto"] = "https"
        fwd["X-Forwarded-For"] = self.client_address[0]
        fwd["Host"] = up.netloc

        peer = self.connection
        if isinstance(peer, ssl.SSLSocket) and peer.version() and \
                getattr(peer, "getpeercert", None):
            cert = peer.getpeercert()
            if cert:
                fwd[gw.CERT_VERIFY_HEADER] = "SUCCESS"
                fwd[gw.CERT_SUBJECT_HEADER] = _dn_to_str(cert.get("subject", ()))
                fwd[gw.CERT_SERIAL_HEADER] = cert.get("serialNumber", "")
            else:
                fwd[gw.CERT_VERIFY_HEADER] = "NONE"
        else:
            fwd[gw.CERT_VERIFY_HEADER] = "NONE"

        try:
            conn.request(self.command, self.path, body=body, headers=fwd)
            resp = conn.getresponse()
            raw = resp.read()
            status, headers = resp.status, resp.getheaders()
        except Exception as e:  # noqa: BLE001 - 上游不可达时网关返回 502，不泄露内部细节
            self.send_error(502, f"Bad Gateway: {type(e).__name__}")
            return
        finally:
            conn.close()

        self.send_response(status)
        for k, v in headers:
            lk = k.lower()
            if lk in HOP_BY_HOP or lk in ("server", "date"):
                continue
            self.send_header(k, v)
        for k, v in SECURITY_HEADERS.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_HEAD = _proxy


def _dn_to_str(subject) -> str:
    """把 OpenSSL 解析出的 subject tuple 还原成可读 DN。"""
    parts = []
    for rdn in subject:
        for k, v in rdn:
            parts.append(f"{k}={v}")
    return ", ".join(parts)


def main() -> int:
    from .gateway import validate_gateway_config
    try:
        validate_gateway_config()
        ctx = _ssl_context()
    except RuntimeError as e:
        print(f"[gateway] 配置错误：{e}", file=sys.stderr)
        return 1
    host = settings.gateway_host
    port = settings.gateway_port
    srv = _GatewayHTTPSServer((host, port), ctx)
    print(f"[gateway] HTTPS 监听 https://{host}:{port} "
          f"mTLS={settings.gateway_mtls} -> {settings.gateway_upstream}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
