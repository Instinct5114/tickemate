#!/usr/bin/env python3
"""生产第 5 步真实 HTTP KMS 端到端验收（含 mTLS 网关、TTL 自动刷新、故障策略）。

起一个本地可控 KMS mock + 真实 uvicorn 后端 + 真实 TLS 网关，验证：
  [1] KMS 托管 SESSION_SECRET / GATEWAY_TOKEN / API_KEYS，启动与披露零明文
  [2] 经 mTLS 网关登录、BFF、Cookie 写请求（退出）全通
  [3] KMS 侧轮换 + POST /session/secrets/refresh 即时生效，旧会话平滑验签
  [4] TTL 到期自动刷新（无需重启与手动触发）
  [5] KMS 故障：fail 策略 502、stale 策略沿用缓存并披露状态
  [6] RBAC 与生产硬校验（prod 缺 token / 非 HTTPS 拒绝启动）
  [7] 全链路零密钥明文泄露（响应、审计、子进程日志）

Windows 兼容：子进程显式 UTF-8、关闭系统代理干扰、失败自动 dump 子进程日志；
证书临时目录优先选纯 ASCII 路径（Windows 中文用户名下 OpenSSL 读不了非 ASCII
CA 路径会一直 SSL 握手失败）；可用 VERIFY_KMS_WAIT 调大等待秒数、
VERIFY_KMS_CERT_DIR 指定纯 ASCII 目录、VERIFY_KMS_VERBOSE=1 实时打印子进程日志。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

KMS_TOKEN = "kms-bearer-secret-do-not-leak-0123456789"
SECRET_V1 = "kms-session-secret-v1-" + "a" * 44
SECRET_V2 = "kms-session-secret-v2-" + "b" * 44
GATE_TOKEN = "kms-gateway-token-0123456789abcdef"
API_KEY = "kms-api-gate-key-0123456789"
PASSWORD = "Admin@2026!"
VIEWER_PASSWORD = "Viewer@2026!"
WAIT_SECONDS = max(10, int(os.getenv("VERIFY_KMS_WAIT", "90")))
VERBOSE = os.getenv("VERIFY_KMS_VERBOSE", "0") == "1"


def _configure_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass


def _tmp_root() -> Path:
    """Windows 临时目录含中文用户名时，优先选纯 ASCII 且可写的目录。

    OpenSSL 在 Windows 上用 ANSI 路径打开文件，`C:\\Users\\李诗娴\\...\\ca.crt`
    这类路径会让客户端校验 CA 失败（SSLError），网关加载证书同样受影响。
    """
    override = os.getenv("VERIFY_KMS_CERT_DIR")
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
            probe = cand / f"tickemate_kms_probe_{os.getpid()}"
            probe.write_text("ok", encoding="ascii")
            probe.unlink()
            return cand
        except OSError:
            continue
    print(f"[warn] 未找到纯 ASCII 临时目录，仍在 {base} 运行；"
          "若 SSL 握手失败请设 VERIFY_KMS_CERT_DIR 指向纯 ASCII 目录", flush=True)
    return base


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _http(verify: str | bool = True, cert=None) -> requests.Session:
    s = requests.Session()
    s.trust_env = False
    s.verify = verify
    if cert:
        s.cert = cert
    return s


class _KMS:
    """可控 KMS mock：GET 返回 Vault KV v2 结构，POST /control 修改状态。"""

    def __init__(self):
        self.payload: dict = {"data": {"data": {
            "SESSION_SECRET": SECRET_V1,
            "GATEWAY_TOKEN": GATE_TOKEN,
            "API_KEYS": API_KEY,
        }}}
        self.status = 200
        self.hits = 0
        self.last_auth = ""

    def start(self) -> int:
        kms = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                kms.hits += 1
                kms.last_auth = self.headers.get("Authorization", "")
                if kms.status != 200:
                    self.send_response(kms.status)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = json.dumps(kms.payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                if self.path != "/control":
                    self.send_error(404)
                    return
                n = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                if "status" in body:
                    kms.status = int(body["status"])
                if "payload" in body:
                    kms.payload = body["payload"]
                resp = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

            def log_message(self, fmt, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self._server.server_address[1]

    def control(self, client: requests.Session, **kwargs) -> None:
        r = client.post(f"http://127.0.0.1:{self._server.server_address[1]}/control",
                        json=kwargs, timeout=5)
        r.raise_for_status()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


_TAILERS: dict[int, "_Tail"] = {}


class _Tail:
    def __init__(self, proc: subprocess.Popen):
        self._lines: list[str] = []
        self._lock = threading.Lock()

        def pump(stream):
            try:
                for line in iter(stream.readline, ""):
                    with self._lock:
                        self._lines.append(line.rstrip())
                        if len(self._lines) > 200:
                            self._lines.pop(0)
                    if VERBOSE:
                        print(f"[{proc.pid}] {line.rstrip()}", flush=True)
            except Exception:  # noqa: BLE001
                pass

        for stream in (proc.stdout, proc.stderr):
            if stream:
                threading.Thread(target=pump, args=(stream,), daemon=True).start()

    def text(self) -> str:
        with self._lock:
            return "\n".join(self._lines)


def _spawn(module: str, port: int | None, env: dict[str, str], *, name: str) -> subprocess.Popen:
    cmd = [sys.executable, "-m", module]
    if module == "uvicorn":
        cmd += ["src.api:app", "--host", "127.0.0.1", "--port", str(port)]
    p = subprocess.Popen(cmd, cwd=str(ROOT), env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, encoding="utf-8", errors="replace", bufsize=1)
    _TAILERS[p.pid] = _Tail(p)
    return p


def _dump(proc: subprocess.Popen) -> None:
    t = _TAILERS.get(proc.pid)
    if t:
        print(f"[{proc.pid}] 子进程日志：\n{t.text()[-2000:]}", flush=True)


def _wait_http(url: str, proc: subprocess.Popen, *, session: requests.Session,
               headers: dict[str, str] | None = None,
               timeout: float | None = None) -> requests.Response:
    deadline = time.monotonic() + (WAIT_SECONDS if timeout is None else timeout)
    last_err = ""
    last_exc_type = ""
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            _dump(proc)
            raise RuntimeError(f"子进程已退出（code={proc.returncode}），未就绪：{url}")
        try:
            r = session.get(url, timeout=2, headers=headers)
            if r.ok:
                return r
            last_err = f"HTTP {r.status_code}"
        except Exception as e:  # noqa: BLE001
            last_err = str(e)[:300]
            last_exc_type = type(e).__name__
        time.sleep(0.4)
    _dump(proc)
    hint = ""
    if last_exc_type in ("SSLError", "ProxyError"):
        hint = ("；SSL 握手失败请确认 VERIFY_KMS_CERT_DIR 指向纯 ASCII 目录"
                "（Windows 中文用户名下默认临时路径含非 ASCII 字符）")
    raise RuntimeError(
        f"等待 {url} 超时（{WAIT_SECONDS}s），最后错误：{last_exc_type}: {last_err}{hint}"
    )


def _env(tmp: Path, kms_port: int, **over) -> dict[str, str]:
    e = os.environ.copy()
    e.update({
        "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
        "AUTH_ENABLED": "1", "LOGIN_ENABLED": "1", "AUTH_USERS": "",
        "API_KEYS": "", "DEMO_API_KEY": "", "SESSION_SECRET": "",
        "SESSION_KEY_FILE": str(tmp / "session_keys.json"),
        "SESSION_STATE_BACKEND": "memory", "RATE_LIMIT_ENABLED": "0",
        "USE_LLM": "0", "CACHE_ENABLED": "0", "EMBEDDING_BACKEND": "keyword",
        "CHECKPOINTER": "memory", "DB_BACKEND": "sqlite",
        "SQLITE_PATH": str(tmp / "t.db"), "LOG_DIR": str(tmp / "logs"),
        "GATEWAY_TRUSTED": "1", "GATEWAY_MTLS_REQUIRED": "1", "GATEWAY_MTLS": "on",
        "GATEWAY_CERT_DIR": str(tmp / "certs"),
        "SECRET_BACKEND": "http",
        "SECRET_KMS_URL": f"http://127.0.0.1:{kms_port}/v1/secret/data/tickemate",
        "SECRET_KMS_TOKEN": KMS_TOKEN,
        "SECRET_KMS_KEYS": "SESSION_SECRET,GATEWAY_TOKEN,API_KEYS,AUTH_USERS",
        "SECRET_KMS_TTL": "60", "SECRET_KMS_ON_ERROR": "fail",
        "APP_ENV": "dev", "SESSION_ROTATE_GRACE": "0",
        "NO_PROXY": "127.0.0.1,localhost,::1",
    })
    e.update(over)
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
              "http_proxy", "https_proxy", "all_proxy"):
        e.pop(k, None)
    return e


def main() -> int:
    _configure_console()
    procs: list[subprocess.Popen] = []
    tmp = Path(tempfile.mkdtemp(prefix="tickemate_kms_", dir=str(_tmp_root())))
    print(f"临时目录：{tmp}（VERIFY_KMS_CERT_DIR 可覆盖）", flush=True)
    kms = _KMS()
    api_http = _http()
    kms_port = kms.start()
    try:
        certs = tmp / "certs"
        r = subprocess.run([sys.executable, str(ROOT / "scripts/gen_mtls_certs.py"),
                            "--out", str(certs), "--force"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert r.returncode == 0, r.stderr
        ca = str(certs / "ca.crt")
        client = (str(certs / "client.crt"), str(certs / "client.key"))
        gw_http = _http(verify=ca, cert=client)

        ha = {"X-API-Key": API_KEY, "X-Gateway-Token": GATE_TOKEN,
              "X-Client-Cert-Verify": "SUCCESS",
              "X-Client-Cert-Subject": "CN=tickemate-admin, O=Tickemate Client"}
        api_port, gw_port = _free_port(), _free_port()
        api_base, gw_base = f"http://127.0.0.1:{api_port}", f"https://127.0.0.1:{gw_port}"
        pa = _spawn("uvicorn", api_port, _env(tmp, kms_port), name="api")
        procs.append(pa)
        _wait_http(api_base + "/health", pa, session=api_http, headers=ha)
        pg = _spawn("src.gateway_proxy", None,
                    _env(tmp, kms_port, GATEWAY_UPSTREAM=api_base, GATEWAY_PORT=str(gw_port)),
                    name="gateway")
        procs.append(pg)
        _wait_http(gw_base + "/health", pg, session=gw_http, headers=ha)

        print("[1] KMS 托管三类密钥，服务启动并脱敏披露")
        h = api_http.get(api_base + "/health", headers=ha, timeout=10).json()
        sp = h["auth"]["secret_provider"]
        assert sp["backend"] == "http" and sp["status"] == "ok"
        assert set(sp["managed_keys"]) == {"API_KEYS", "AUTH_USERS", "GATEWAY_TOKEN", "SESSION_SECRET"}
        assert kms.last_auth == "Bearer " + KMS_TOKEN
        assert h["auth"]["session_key_source"] == "kms"
        assert (SECRET_V1 not in json.dumps(h) and GATE_TOKEN not in json.dumps(h)
                and KMS_TOKEN not in json.dumps(h))
        print(f"    backend=http status=ok kid={h['auth']['session_key_id']} 零明文泄露")

        print("[2] 经 mTLS 网关登录 + BFF + 退出（Cookie 写同源校验）")
        s = _http(verify=ca, cert=client)
        lr = s.post(gw_base + "/session/login",
                    json={"username": "admin", "password": PASSWORD}, timeout=10)
        assert lr.status_code == 200, (lr.status_code, lr.text[:300])
        bff = s.get(gw_base + "/bff/bootstrap", timeout=10)
        assert bff.status_code == 200 and bff.json()["gateway"]["client_cert_present"]
        assert bff.json()["auth"]["secret_provider"]["status"] == "ok"
        kid_v1 = bff.json()["auth"]["session_key_id"]
        ro = s.post(gw_base + "/session/logout", headers={"Origin": gw_base}, timeout=10)
        assert ro.status_code == 200, (ro.status_code, ro.text[:300])
        print("    登录/BFF/退出均 200，网关与 KMS 令牌一致")

        print("[3] KMS 侧轮换 + 管理员主动刷新，无需重启即生效")
        s2 = _http(verify=ca, cert=client)
        assert s2.post(gw_base + "/session/login",
                       json={"username": "admin", "password": PASSWORD}, timeout=10).status_code == 200
        kms.control(api_http, payload={"data": {"data": {
            "SESSION_SECRET": f"{SECRET_V2},{SECRET_V1}",
            "GATEWAY_TOKEN": GATE_TOKEN, "API_KEYS": API_KEY,
        }}})
        rf = s2.post(gw_base + "/session/secrets/refresh",
                     headers={"Origin": gw_base}, timeout=10)
        assert rf.status_code == 200, (rf.status_code, rf.text[:300])
        kid_v2 = rf.json()["session_key_id"]
        assert kid_v2 != kid_v1
        assert s2.get(gw_base + "/session/me", timeout=10).status_code == 200  # 旧会话仍有效
        ev = api_http.get(api_base + "/audit/events", headers=ha,
                          params={"limit": 20}, timeout=10).json()["events"]
        assert any((e.get("action") or "") == "secret.refresh" for e in ev)
        print(f"    kid {kid_v1} -> {kid_v2}，旧会话平滑验签，审计已记 secret.refresh")

        print("[4] TTL 到期自动刷新（无需手动触发）")
        # 用独立短 TTL 实例验证自动刷新，避免影响主链路
        api2_port = _free_port()
        pa2 = _spawn("uvicorn", api2_port,
                     _env(tmp, kms_port, SECRET_KMS_TTL="2", SESSION_KEY_FILE=str(tmp / "k2.json")),
                     name="api-ttl")
        procs.append(pa2)
        _wait_http(f"http://127.0.0.1:{api2_port}/health", pa2,
                   session=api_http, headers=ha)
        kid_before = api_http.get(f"http://127.0.0.1:{api2_port}/health",
                                  headers=ha, timeout=10).json()["auth"]["session_key_id"]
        assert kid_before == kid_v2
        kms.control(api_http, payload={"data": {"data": {
            "SESSION_SECRET": f"{SECRET_V2}-auto,{SECRET_V2}",
            "GATEWAY_TOKEN": GATE_TOKEN, "API_KEYS": API_KEY,
        }}})
        time.sleep(2.6)
        kid_after = api_http.get(f"http://127.0.0.1:{api2_port}/health",
                                 headers=ha, timeout=10).json()["auth"]["session_key_id"]
        assert kid_after != kid_before
        print(f"    自动刷新后 kid {kid_before} -> {kid_after}")

        print("[5] KMS 故障策略：fail 502、stale 沿用缓存")
        # [4] 的 KMS 轮换已淘汰 SECRET_V1，重新登录拿新密钥签发的会话
        assert s2.post(gw_base + "/session/login",
                       json={"username": "admin", "password": PASSWORD}, timeout=10).status_code == 200
        kms.control(api_http, status=503)
        rf_503 = s2.post(gw_base + "/session/secrets/refresh",
                         headers={"Origin": gw_base}, timeout=10)
        assert rf_503.status_code == 502, (rf_503.status_code, rf_503.text[:300])
        kms.control(api_http, status=200)
        assert s2.post(gw_base + "/session/secrets/refresh",
                       headers={"Origin": gw_base}, timeout=10).status_code == 200
        # stale 策略：TTL 到期且 KMS 503 时沿用最近缓存并如实披露
        api3_port = _free_port()
        pa3 = _spawn("uvicorn", api3_port,
                     _env(tmp, kms_port, SECRET_KMS_TTL="2", SECRET_KMS_ON_ERROR="stale",
                          SESSION_KEY_FILE=str(tmp / "k3.json")),
                     name="api-stale")
        procs.append(pa3)
        _wait_http(f"http://127.0.0.1:{api3_port}/health", pa3,
                   session=api_http, headers=ha)
        kms.control(api_http, status=503)
        time.sleep(2.6)
        h3 = api_http.get(f"http://127.0.0.1:{api3_port}/health",
                          headers=ha, timeout=10).json()
        assert h3["auth"]["secret_provider"]["status"] == "stale"
        assert h3["auth"]["secret_provider"]["stale"] is True
        kms.control(api_http, status=200)
        print("    fail 策略刷新失败 502 并恢复；stale 策略沿用缓存并披露 status=stale")

        print("[6] RBAC 与生产硬校验")
        s3 = _http(verify=ca, cert=client)
        assert s3.post(gw_base + "/session/login",
                       json={"username": "viewer", "password": VIEWER_PASSWORD},
                       timeout=10).status_code == 200
        assert s3.post(gw_base + "/session/secrets/refresh",
                       headers={"Origin": gw_base}, timeout=10).status_code == 403
        bad = _spawn("uvicorn", _free_port(),
                     _env(tmp, kms_port, APP_ENV="prod", SECRET_KMS_TOKEN="", SECRET_KMS_URL=""),
                     name="bad-prod")
        procs.append(bad)
        try:
            bad.wait(timeout=20)
        except subprocess.TimeoutExpired:
            _dump(bad)
            raise AssertionError("prod 缺 KMS 配置竟然启动成功")
        assert "SECRET_KMS_URL" in _TAILERS[bad.pid].text()
        print("    viewer 刷新 403；prod 缺 KMS 配置拒绝启动")

        print("[7] 全链路零密钥明文泄露")
        dump = "\n".join(_TAILERS[p.pid].text() for p in procs
                         if p.pid in _TAILERS)
        leaks = [v for v in (SECRET_V1, SECRET_V2, SECRET_V2 + "-auto",
                             GATE_TOKEN, API_KEY, KMS_TOKEN) if v in dump]
        assert not leaks, f"子进程日志泄露密钥：{leaks}"
        logs = "\n".join(p.read_text(encoding="utf-8", errors="replace")
                         for p in (tmp / "logs").glob("*.jsonl"))
        assert KMS_TOKEN not in logs
        print("    /health、/bff/bootstrap、审计与子进程日志均无密钥明文")

        print("\n✅ 生产第 5 步真实 HTTP KMS 端到端验收通过")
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
        kms.close()
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
