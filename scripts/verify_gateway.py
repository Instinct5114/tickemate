#!/usr/bin/env python3
"""生产第 4 步一键端到端验收：真实 TLS 网关 + mTLS 双向认证 + BFF + 防绕过。

自动完成：
  1. 生成临时 CA / server / client 证书（Windows 优先纯 ASCII 临时目录）
  2. 起真实 uvicorn（网关信任模式 + 强制 mTLS）与内置 TLS 网关代理
  3. 真实 HTTPS 验证：无客户端证书握手失败、带证书登录与 BFF 聚合、
     安全响应头、证书指纹审计（不落明文 DN）、直连后端伪造头被拒
  4. optional 灰度模式：无证书可访问但无证书身份
  5. 不安全网关配置启动硬失败

Windows 兼容：子进程 stdout/stderr 全程捕获并在超时/异常时打印最近日志；
忽略系统 HTTP(S)_PROXY 避免 127.0.0.1 被代理劫持；UTF-8 解码；
可用 VERIFY_GATEWAY_WAIT 调大等待秒数、VERIFY_GATEWAY_CERT_DIR 指定纯 ASCII 证书目录。
"""
from __future__ import annotations

import collections
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TOKEN = "verify-gateway-token-0123456789abcdef"
KEY_GATE = "verify-gateway-gate-key-0123456789"
DEMO = {"admin": "Admin@2026!"}
WAIT_SECONDS = max(10, int(os.getenv("VERIFY_GATEWAY_WAIT", "90")))
VERBOSE = os.getenv("VERIFY_GATEWAY_VERBOSE", "0") == "1"

# 控制台在 Windows GBK 代码页下打印中文/✅ 可能抛 UnicodeEncodeError
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - 非标准流可忽略
        pass

# 所有本机请求显式绕过系统代理（Windows 上 HTTPS_PROXY 常把 127.0.0.1 也代理掉）
HTTP = requests.Session()
HTTP.trust_env = False


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _tmp_root() -> Path:
    """Windows 临时目录含中文用户名时，优先选纯 ASCII 且可写的目录。

    OpenSSL 在 Windows 上按 ANSI 路径打开证书，非 ASCII 路径会导致 CA 校验
    与证书加载失败；`C:\\Users\\Public` 可写且为纯 ASCII，优先级最高。
    """
    override = os.getenv("VERIFY_GATEWAY_CERT_DIR")
    if override:
        path = Path(override)
        path.mkdir(parents=True, exist_ok=True)
        return path
    base = Path(tempfile.gettempdir())
    if os.name != "nt" or base.as_posix().isascii():
        return base
    candidates = [
        Path(os.environ.get("PUBLIC", "C:/Users/Public")),
        Path(os.environ.get("SystemRoot", "C:/Windows")) / "Temp",
        Path(os.environ.get("ProgramData", "C:/ProgramData")),
    ]
    for cand in candidates:
        try:
            if not cand.as_posix().isascii():
                continue
            cand.mkdir(parents=True, exist_ok=True)
            probe = cand / f"tickemate_gw_probe_{os.getpid()}"
            probe.write_text("ok", encoding="ascii")
            probe.unlink()
            return cand
        except OSError:
            continue
    print(f"[warn] 未找到纯 ASCII 临时目录，仍在 {base} 运行；"
          "若 SSL 握手失败请设 VERIFY_GATEWAY_CERT_DIR 指向纯 ASCII 目录", flush=True)
    return base


def _env(tmp: Path, **over) -> dict[str, str]:
    env = os.environ.copy()
    env.update({
        "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
        "NO_PROXY": "127.0.0.1,localhost,::1",
        "no_proxy": "127.0.0.1,localhost,::1",
        "HTTP_PROXY": "", "HTTPS_PROXY": "", "ALL_PROXY": "",
        "http_proxy": "", "https_proxy": "", "all_proxy": "",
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


class _LogTailer:
    """后台读子进程 stdout/stderr，防管道写满阻塞，并保留最近日志供失败诊断。"""

    def __init__(self, name: str, proc: subprocess.Popen):
        self.name = name
        self.proc = proc
        self.lines: collections.deque[str] = collections.deque(maxlen=80)
        self._lock = threading.Lock()
        for stream in (proc.stdout, proc.stderr):
            if stream:
                threading.Thread(target=self._pump, args=(stream,), daemon=True).start()

    def _pump(self, stream) -> None:
        try:
            for line in iter(stream.readline, ""):
                line = line.rstrip()
                with self._lock:
                    self.lines.append(line)
                if VERBOSE:
                    print(f"[{self.name}] {line}", file=sys.stderr, flush=True)
        finally:
            try:
                stream.close()
            except Exception:  # noqa: BLE001
                pass

    def text(self) -> str:
        with self._lock:
            return "\n".join(self.lines)

    def dump(self) -> None:
        body = self.text()
        if not body:
            print(f"--- {self.name} 无子进程日志（code={self.proc.poll()}） ---", file=sys.stderr)
            return
        print(f"--- {self.name} 最近日志（code={self.proc.poll()}） ---", file=sys.stderr)
        print(body[-3000:], file=sys.stderr)


_TAILERS: dict[int, _LogTailer] = {}


def _dump(proc: subprocess.Popen) -> None:
    t = _TAILERS.get(proc.pid)
    if t:
        t.dump()


def _spawn(module: str, port: int | None, env: dict[str, str], *,
           name: str = "child") -> subprocess.Popen:
    cmd = [sys.executable, "-m", module]
    if module == "uvicorn":
        cmd += ["src.api:app", "--host", "127.0.0.1", "--port", str(port)]
    proc = subprocess.Popen(
        cmd, cwd=str(ROOT), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
    )
    _TAILERS[proc.pid] = _LogTailer(name, proc)
    return proc


def _wait_http(url: str, proc: subprocess.Popen, verify: str | bool = True,
               cert: tuple[str, str] | None = None,
               headers: dict[str, str] | None = None) -> None:
    deadline = time.monotonic() + WAIT_SECONDS
    last_err = ""
    last_exc_type = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            _dump(proc)
            raise RuntimeError(f"进程启动失败 code={proc.returncode}：{url}")
        try:
            HTTP.get(url, timeout=3, verify=verify, cert=cert, headers=headers)
            return
        except requests.RequestException as e:
            last_err, last_exc_type = str(e)[:300], type(e).__name__
        time.sleep(0.5)
    _dump(proc)
    hint = ""
    if os.name == "nt" and last_exc_type in ("ProxyError", "ConnectTimeout", "ConnectionError"):
        hint = "；若仍超时请检查系统 HTTPS_PROXY/NO_PROXY 或换 VERIFY_GATEWAY_CERT_DIR 指向纯 ASCII 目录"
    raise RuntimeError(f"{WAIT_SECONDS} 秒内未就绪：{url}（{last_exc_type}: {last_err}）{hint}")


def main() -> int:
    procs: list[subprocess.Popen] = []
    root = _tmp_root()
    tmp = Path(tempfile.mkdtemp(prefix="tickemate_gw_", dir=str(root)))
    print(f"临时目录：{tmp}（VERIFY_GATEWAY_CERT_DIR 可覆盖）", flush=True)
    try:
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

        api_port, gw_port = _free_port(), _free_port()
        api_base, gw_base = f"http://127.0.0.1:{api_port}", f"https://127.0.0.1:{gw_port}"
        pa = _spawn("uvicorn", api_port, _env(tmp), name="api")
        procs.append(pa)
        _wait_http(api_base + "/health", pa)
        env_gw = _env(tmp, GATEWAY_UPSTREAM=api_base,
                      GATEWAY_HOST="127.0.0.1", GATEWAY_PORT=str(gw_port))
        pg = _spawn("src.gateway_proxy", None, env_gw, name="gateway")
        procs.append(pg)
        # 网关要求客户端证书，就绪探测需带证书
        _wait_http(gw_base + "/health", pg, verify=ca, cert=client)

        print("[1] mTLS=on：无客户端证书握手失败")
        try:
            HTTP.get(gw_base + "/health", verify=ca, timeout=8)
            raise AssertionError("无客户端证书竟然通过了 mTLS 网关")
        except requests.exceptions.SSLError:
            print("    TLS 握手被拒绝（要求客户端证书）")

        print("[2] 带客户端证书经网关登录并访问 BFF")
        s = requests.Session()
        s.trust_env = False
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

        print("[2b] 经网关的 Cookie 写请求同源校验（退出登录 / 跨站拒绝）")
        r_cross = s.post(gw_base + "/session/logout",
                         headers={"Origin": "https://evil.example"},
                         verify=ca, cert=client, timeout=10)
        assert r_cross.status_code == 403, (r_cross.status_code, r_cross.text[:300])
        fb_before = HTTP.get(api_base + "/health", headers=ha,
                             timeout=10).json()["fallbacks"]
        base_cross = sum(v for k, v in fb_before.items() if "跨站" in str(k))
        r_out = s.post(gw_base + "/session/logout",
                       headers={"Origin": gw_base},
                       verify=ca, cert=client, timeout=10)
        assert r_out.status_code == 200, (r_out.status_code, r_out.text[:300])
        assert s.get(gw_base + "/session/me", verify=ca, cert=client,
                     timeout=10).status_code == 401
        fb_after = HTTP.get(api_base + "/health", headers=ha,
                            timeout=10).json()["fallbacks"]
        assert sum(v for k, v in fb_after.items() if "跨站" in str(k)) == base_cross, fb_after
        print("    同源 Origin 退出 200；跨站 Origin 403；同源退出未增加「跨站会话请求被拒绝」")

        print("[3] 网关统一注入安全响应头")
        for k in ("Strict-Transport-Security", "X-Content-Type-Options",
                  "X-Frame-Options", "Referrer-Policy", "Content-Security-Policy"):
            assert k in bff.headers, (k, dict(bff.headers))
        print("    HSTS / nosniff / DENY / Referrer-Policy / CSP 均存在")

        print("[4] 直连后端伪造证书身份被拒（无法绕过网关）")
        assert HTTP.get(api_base + "/bff/bootstrap", headers={
            "X-Client-Cert-Verify": "SUCCESS",
            "X-Client-Cert-Subject": "CN=fake"}, timeout=10).status_code == 401
        assert HTTP.get(api_base + "/bff/bootstrap", headers={
            "X-Gateway-Token": "wrong",
            "X-Client-Cert-Verify": "SUCCESS",
            "X-Client-Cert-Subject": "CN=fake"}, timeout=10).status_code == 401
        assert HTTP.get(api_base + "/bff/bootstrap", headers={
            "X-Gateway-Token": TOKEN}, timeout=10).status_code == 403
        print("    无令牌 401、错令牌 401、有令牌无证书 403")

        print("[5] 审计留痕只记证书指纹，不落明文 DN")
        ar = HTTP.get(api_base + "/audit/events", headers=ha,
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
        pa2 = _spawn("uvicorn", opt_api_port, _env(tmp, GATEWAY_MTLS_REQUIRED="0"),
                     name="api-optional")
        procs.append(pa2)
        _wait_http(opt_api_base + "/health", pa2, headers={"X-Gateway-Token": TOKEN})
        env_opt = _env(tmp, GATEWAY_UPSTREAM=opt_api_base,
                       GATEWAY_HOST="127.0.0.1", GATEWAY_PORT=str(opt_port),
                       GATEWAY_MTLS="optional", GATEWAY_MTLS_REQUIRED="0")
        po = _spawn("src.gateway_proxy", None, env_opt, name="gateway-optional")
        procs.append(po)
        _wait_http(f"https://127.0.0.1:{opt_port}/health", po, verify=ca)
        opt_bff = HTTP.get(f"https://127.0.0.1:{opt_port}/bff/bootstrap",
                           headers=ha, verify=ca, timeout=10)
        assert opt_bff.status_code == 200, (opt_bff.status_code, opt_bff.text[:400])
        assert opt_bff.json()["gateway"]["client_cert_present"] is False
        print("    无证书 200，client_cert_present=false")

        print("[7] 不安全网关配置启动硬失败")
        p_bad1 = _spawn("uvicorn", _free_port(), _env(tmp, GATEWAY_TOKEN=""),
                        name="bad-empty-token")
        procs.append(p_bad1)
        try:
            p_bad1.wait(timeout=25)
        except subprocess.TimeoutExpired:
            _dump(p_bad1)
            raise AssertionError("信任网关但空 token 竟然启动成功")
        assert "GATEWAY_TOKEN" in _TAILERS[p_bad1.pid].text(), _TAILERS[p_bad1.pid].text()[-800:]
        p_bad2 = _spawn("uvicorn", _free_port(),
                        _env(tmp, GATEWAY_TRUSTED="0", GATEWAY_MTLS_REQUIRED="1"),
                        name="bad-mtls-without-trust")
        procs.append(p_bad2)
        try:
            p_bad2.wait(timeout=25)
        except subprocess.TimeoutExpired:
            _dump(p_bad2)
            raise AssertionError("未信任网关却强制 mTLS 竟然启动成功")
        assert "GATEWAY_TRUSTED=1" in _TAILERS[p_bad2.pid].text(), _TAILERS[p_bad2.pid].text()[-800:]
        print("    空共享密钥 / 未信任网关强开 mTLS 均拒绝启动")

        print("\n✅ 生产第 4 步真实 TLS + mTLS + BFF 端到端验收通过")
        return 0
    except Exception:
        for p in procs:
            if p.poll() is None:
                _dump(p)
        raise
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
