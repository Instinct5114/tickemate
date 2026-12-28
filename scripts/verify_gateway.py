#!/usr/bin/env python3
"""生产第 4 步一键端到端验收：真实 TLS 网关 + mTLS 双向认证 + BFF + 防绕过。

自动完成：
  1. 生成临时 CA / server / client 证书
  2. 起真实 uvicorn（网关信任模式 + 强制 mTLS）与内置 TLS 网关代理
  3. 真实 HTTPS 验证：无客户端证书握手失败、带证书登录与 BFF 聚合、
     安全响应头、证书指纹审计（不落明文 DN）、直连后端伪造头被拒
  4. optional 灰度模式：无证书可访问但无证书身份
  5. 不安全网关配置启动硬失败
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TOKEN = "verify-gateway-token-0123456789abcdef"
KEY_GATE = "verify-gateway-gate-key-0123456789"
DEMO = {"admin": "Admin@2026!"}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _env(tmp: Path, **over) -> dict[str, str]:
    env = os.environ.copy()
    env.update({
        "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
        "AUTH_ENABLED": "1", "API_KEYS": KEY_GATE, "DEMO_API_KEY": "",
        "SESSION_ENABLED": "1", "SESSION_SECRET": "",
        "SESSION_KEY_FILE": str(tmp / "session_keys.json"),
        "SESSION_ROTATE_GRACE": "0", "APP_ENV": "dev",
        "LOGIN_ENABLED": "1", "AUTH_USERS": "",
        "SESSION_STATE_BACKEND": "memory", "SESSION_MAX_CONCURRENT": "3",
        "RATE_LIMIT_ENABLED": "0", "USE_LLM": "0", "CACHE_ENABLED": "0",
        "EMBEDDING_BACKEND": "keyword", "CHECKPOINTER": "memory",
        "DB_BACKEND": "sqlite", "SQLITE_PATH": str(tmp / "ticket.db"),
        "LOG_DIR": str(tmp / "logs"),
        "GATEWAY_TRUSTED": "1", "GATEWAY_TOKEN": TOKEN,
        "GATEWAY_MTLS_REQUIRED": "1", "GATEWAY_MTLS": "on",
        "GATEWAY_CERT_DIR": str(tmp / "certs"),
    })
    env.update(over)
    return env


def _spawn(module: str, port: int | None, env: dict[str, str], *, pipe: bool = False) -> subprocess.Popen:
    cmd = [sys.executable, "-m", module]
    if module == "uvicorn":
        cmd += ["src.api:app", "--host", "127.0.0.1", "--port", str(port)]
    return subprocess.Popen(
        cmd, cwd=str(ROOT), env=env,
        stdout=subprocess.PIPE if pipe else subprocess.DEVNULL,
        stderr=subprocess.PIPE if pipe else subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace",
    )


def _wait_http(url: str, proc: subprocess.Popen, verify: str | bool = True,
               cert: tuple[str, str] | None = None) -> None:
    for _ in range(80):
        if proc.poll() is not None:
            raise RuntimeError(f"进程启动失败 code={proc.returncode}：{url}")
        try:
            requests.get(url, timeout=2, verify=verify, cert=cert)
            return
        except requests.RequestException:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"40 秒内未就绪：{url}")


def main() -> int:
    procs: list[subprocess.Popen] = []
    with tempfile.TemporaryDirectory(prefix="tickemate-gw-") as tmpdir:
        tmp = Path(tmpdir)
        certs = tmp / "certs"
        r = subprocess.run([sys.executable, str(ROOT / "scripts/gen_mtls_certs.py"),
                            "--out", str(certs), "--force"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert r.returncode == 0, r.stderr
        ca = str(certs / "ca.crt")
        client = (str(certs / "client.crt"), str(certs / "client.key"))
        # 直连后端读取审计须带网关注入的全套头（模拟网关行为；伪造头无法绕过令牌校验）
        ha = {"X-API-Key": KEY_GATE, "X-Gateway-Token": TOKEN,
              "X-Client-Cert-Verify": "SUCCESS",
              "X-Client-Cert-Subject": "CN=tickemate-admin, O=Tickemate Client"}

        try:
            api_port, gw_port = _free_port(), _free_port()
            api_base, gw_base = f"http://127.0.0.1:{api_port}", f"https://127.0.0.1:{gw_port}"
            env_api = _env(tmp)
            pa = _spawn("uvicorn", api_port, env_api); procs.append(pa)
            _wait_http(api_base + "/health", pa)
            env_gw = _env(tmp, GATEWAY_UPSTREAM=api_base,
                          GATEWAY_HOST="127.0.0.1", GATEWAY_PORT=str(gw_port))
            pg = _spawn("src.gateway_proxy", None, env_gw); procs.append(pg)
            # 网关要求客户端证书，就绪探测需带证书
            _wait_http(gw_base + "/health", pg, verify=ca, cert=client)

            print("[1] mTLS=on：无客户端证书握手失败")
            try:
                requests.get(gw_base + "/health", verify=ca, timeout=8)
                raise AssertionError("无客户端证书竟然通过了 mTLS 网关")
            except requests.exceptions.SSLError:
                print("    TLS 握手被拒绝（要求客户端证书）")

            print("[2] 带客户端证书经网关登录并访问 BFF")
            s = requests.Session()
            lr = s.post(gw_base + "/session/login", json={"username": "admin",
                                                          "password": DEMO["admin"]},
                        verify=ca, cert=client, timeout=10)
            assert lr.status_code == 200, (lr.status_code, lr.text)
            bff = s.get(gw_base + "/bff/bootstrap", verify=ca, cert=client, timeout=10)
            assert bff.status_code == 200, (bff.status_code, bff.text)
            g = bff.json()["gateway"]
            assert g["trusted_gateway"] and g["mtls_required"] and g["client_cert_present"]
            assert g["client_cert_subject_hash"] and len(g["client_cert_subject_hash"]) == 12
            print(f"    证书指纹={g['client_cert_subject_hash']}、身份={bff.json()['identity']['username']}")

            print("[3] 网关统一注入安全响应头")
            for k in ("Strict-Transport-Security", "X-Content-Type-Options",
                      "X-Frame-Options", "Referrer-Policy", "Content-Security-Policy"):
                assert k in bff.headers, (k, dict(bff.headers))
            print("    HSTS / nosniff / DENY / Referrer-Policy / CSP 均存在")

            print("[4] 直连后端伪造证书身份被拒（无法绕过网关）")
            assert requests.get(api_base + "/bff/bootstrap", headers={
                "X-Client-Cert-Verify": "SUCCESS",
                "X-Client-Cert-Subject": "CN=fake"}, timeout=10).status_code == 401
            assert requests.get(api_base + "/bff/bootstrap", headers={
                "X-Gateway-Token": "wrong",
                "X-Client-Cert-Verify": "SUCCESS",
                "X-Client-Cert-Subject": "CN=fake"}, timeout=10).status_code == 401
            assert requests.get(api_base + "/bff/bootstrap", headers={
                "X-Gateway-Token": TOKEN}, timeout=10).status_code == 403
            print("    无令牌 401、错令牌 401、有令牌无证书 403")

            print("[5] 审计留痕只记证书指纹，不落明文 DN")
            ar = requests.get(api_base + "/audit/events", headers=ha,
                              params={"limit": 50}, timeout=10)
            assert "events" in ar.json(), (ar.status_code, ar.text[:600])
            ev = ar.json()["events"]
            import json as _json
            def _detail(e):
                d = e.get("detail") or {}
                return _json.loads(d) if isinstance(d, str) else d
            assert any(_detail(e).get("client_cert") == g["client_cert_subject_hash"] for e in ev)
            assert all("tickemate-admin" not in str(e) for e in ev)
            print("    审计 client_cert 与 BFF 指纹一致，无明文 subject")

            print("[6] optional 灰度：无客户端证书也可访问，但证书身份为空")
            opt_api_port, opt_port = _free_port(), _free_port()
            opt_api_base = f"http://127.0.0.1:{opt_api_port}"
            pa2 = _spawn("uvicorn", opt_api_port, _env(tmp, GATEWAY_MTLS_REQUIRED="0"))
            procs.append(pa2)
            for _ in range(80):
                try:
                    if requests.get(opt_api_base + "/health",
                                    headers={"X-Gateway-Token": TOKEN}, timeout=2).ok:
                        break
                except requests.RequestException:
                    pass
                time.sleep(0.5)
            env_opt = _env(tmp, GATEWAY_UPSTREAM=opt_api_base,
                           GATEWAY_HOST="127.0.0.1", GATEWAY_PORT=str(opt_port),
                           GATEWAY_MTLS="optional", GATEWAY_MTLS_REQUIRED="0")
            po = _spawn("src.gateway_proxy", None, env_opt); procs.append(po)
            _wait_http(f"https://127.0.0.1:{opt_port}/health", po, verify=ca)
            opt_bff = requests.get(f"https://127.0.0.1:{opt_port}/bff/bootstrap",
                                   headers=ha, verify=ca, timeout=10)
            assert opt_bff.status_code == 200, (opt_bff.status_code, opt_bff.text[:400])
            assert opt_bff.json()["gateway"]["client_cert_present"] is False
            print("    无证书 200，client_cert_present=false")

            print("[7] 不安全网关配置启动硬失败")
            bad_port = _free_port()
            p_bad1 = _spawn("uvicorn", bad_port, _env(tmp, GATEWAY_TOKEN=""), pipe=True)
            procs.append(p_bad1)
            try:
                _, err1 = p_bad1.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                raise AssertionError("信任网关但空 token 竟然启动成功")
            assert "GATEWAY_TOKEN" in (err1 or ""), (err1 or "")[-800:]
            p_bad2 = _spawn("uvicorn", _free_port(),
                            _env(tmp, GATEWAY_TRUSTED="0", GATEWAY_MTLS_REQUIRED="1"), pipe=True)
            procs.append(p_bad2)
            try:
                _, err2 = p_bad2.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                raise AssertionError("未信任网关却强制 mTLS 竟然启动成功")
            assert "GATEWAY_TRUSTED=1" in (err2 or ""), (err2 or "")[-800:]
            print("    空共享密钥 / 未信任网关强开 mTLS 均拒绝启动")

            print("\n✅ 生产第 4 步真实 TLS + mTLS + BFF 端到端验收通过")
            return 0
        finally:
            for p in procs:
                p.terminate()
            for p in procs:
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()


if __name__ == "__main__":
    sys.exit(main())
