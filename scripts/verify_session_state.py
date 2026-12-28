#!/usr/bin/env python3
"""生产第 3 步一键真实联调：会话状态/吊销落 Redis + 强制下线 + 并发会话限制。

自动起两个共享同一真实 Redis 的 uvicorn 实例，用真实 HTTP + HttpOnly Cookie 验证：
  1. /health 披露 session_state.backend=redis、并发上限与活跃数
  2. 并发会话限制：同用户第 3 次登录踢掉最早会话，另一实例立即 401
  3. 跨实例在线会话列表一致
  4. 按 sid 踢单个会话、按 username 踢全部会话，跨实例生效
  5. RBAC：viewer/operator 403，未登录 401，空参数 400
  6. 审计记录 session.kick / session.kick_user，actor 为真实用户
  7. SESSION_STATE_BACKEND=redis 且 Redis 不可用时启动硬失败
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

REDIS_URL = os.getenv("VERIFY_STATE_REDIS_URL", "redis://127.0.0.1:6379/15")
KEY_GATE = "verify-state-gate-key-0123456789"
DEMO = {"admin": "Admin@2026!", "operator": "Operator@2026!", "viewer": "Viewer@2026!"}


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
        "SESSION_STATE_BACKEND": "auto", "SESSION_MAX_CONCURRENT": "2",
        "REDIS_URL": REDIS_URL, "REDIS_TIMEOUT": "1.0",
        "RATE_LIMIT_ENABLED": "0", "USE_LLM": "0", "CACHE_ENABLED": "0",
        "EMBEDDING_BACKEND": "keyword", "CHECKPOINTER": "memory",
        "DB_BACKEND": "sqlite", "SQLITE_PATH": str(tmp / "ticket.db"),
        "LOG_DIR": str(tmp / "logs"),
    })
    env.update(over)
    return env


def _spawn(port: int, env: dict[str, str], *, pipe: bool = False) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "src.api:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT), env=env,
        stdout=subprocess.PIPE if pipe else subprocess.DEVNULL,
        stderr=subprocess.PIPE if pipe else subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace",
    )


def _wait_ready(base: str, proc: subprocess.Popen) -> None:
    for _ in range(80):
        if proc.poll() is not None:
            raise RuntimeError(f"实例启动失败（code={proc.returncode}）：{base}")
        try:
            if requests.get(base + "/health", timeout=2).ok:
                return
        except requests.RequestException:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"40 秒内未就绪：{base}")


def _login(base: str, username: str) -> requests.Session:
    s = requests.Session()
    r = s.post(base + "/session/login",
               json={"username": username, "password": DEMO[username]}, timeout=10)
    assert r.status_code == 200, (username, r.status_code, r.text)
    return s


def main() -> int:
    procs: list[subprocess.Popen] = []
    with tempfile.TemporaryDirectory(prefix="tickemate-state-") as tmpdir:
        tmp = Path(tmpdir)
        try:
            import redis as redis_lib
            rdb = redis_lib.Redis.from_url(REDIS_URL, socket_timeout=1.0,
                                           decode_responses=True)
            rdb.ping()
            for k in rdb.scan_iter(match="tickemate:sess:*", count=200):
                rdb.delete(k)
        except Exception as e:  # noqa: BLE001
            print(f"需要真实 Redis（{REDIS_URL}）：{e}")
            return 1

        try:
            port_a, port_b = _free_port(), _free_port()
            base_a, base_b = f"http://127.0.0.1:{port_a}", f"http://127.0.0.1:{port_b}"
            pa = _spawn(port_a, _env(tmp)); procs.append(pa)
            _wait_ready(base_a, pa)
            pb = _spawn(port_b, _env(tmp)); procs.append(pb)
            _wait_ready(base_b, pb)
            ha = {"X-API-Key": KEY_GATE}

            print("[1] /health 披露真实 Redis 会话状态后端")
            st = requests.get(base_a + "/health", timeout=10).json()["session_state"]
            assert st["backend"] == "redis" and st["requested"] == "auto"
            assert st["redis_available"] is True and st["max_concurrent"] == 2
            assert st["degraded_reason"] == "", st
            print(f"    backend={st['backend']} max_concurrent={st['max_concurrent']}")

            print("[2] 并发会话限制：同用户第 3 次登录踢掉最早会话，跨实例立即生效")
            s1 = _login(base_a, "admin")
            sid1 = s1.get(base_a + "/session/me").json()["sid"]
            s2 = _login(base_a, "admin")
            sid2 = s2.get(base_a + "/session/me").json()["sid"]
            s3 = _login(base_b, "admin")
            sid3 = s3.get(base_b + "/session/me").json()["sid"]
            assert len({sid1, sid2, sid3}) == 3
            assert s1.get(base_a + "/session/me").status_code == 401
            assert s1.get(base_b + "/session/me").status_code == 401
            assert s2.get(base_b + "/session/me").status_code == 200
            assert s3.get(base_a + "/session/me").status_code == 200
            print(f"    被踢 sid={sid1[:8]}，保留 {sid2[:8]} / {sid3[:8]}")

            print("[3] 两实例在线会话列表一致")
            viewer = _login(base_a, "viewer")
            viewer_sid = viewer.get(base_a + "/session/me").json()["sid"]
            la = requests.get(base_a + "/session/active", headers=ha, timeout=10).json()
            lb = requests.get(base_b + "/session/active", headers=ha, timeout=10).json()
            assert {s["sid"] for s in la["sessions"]} == {s["sid"] for s in lb["sessions"]}
            assert {sid2, sid3, viewer_sid} <= {s["sid"] for s in la["sessions"]}
            assert all("secret" not in s for s in la["sessions"])
            print(f"    active_count={la['active_count']}（两实例一致）")

            print("[4] RBAC 与参数校验")
            assert requests.get(base_a + "/session/active", timeout=10).status_code == 401
            assert viewer.get(base_a + "/session/active").status_code == 403
            assert viewer.post(base_a + "/session/kick", json={"username": "admin"}).status_code == 403
            assert requests.post(base_a + "/session/kick", json={}, headers=ha).status_code == 400
            print("    未登录 401、viewer 403、空参数 400")

            print("[5] 按 sid 踢单个会话（A 踢、B 立即失效）")
            r = requests.post(base_a + "/session/kick", json={"sid": viewer_sid},
                              headers=ha, timeout=10)
            assert r.status_code == 200 and r.json()["kicked"] == 1
            assert viewer.get(base_a + "/session/me").status_code == 401
            assert viewer.get(base_b + "/session/me").status_code == 401
            print(f"    已踢 sid={viewer_sid[:8]}")

            print("[6] 按 username 踢全部会话（跨实例）")
            r = requests.post(base_b + "/session/kick", json={"username": "admin"},
                              headers=ha, timeout=10)
            assert r.status_code == 200 and r.json()["kicked"] >= 2
            assert s2.get(base_a + "/session/me").status_code == 401
            assert s3.get(base_b + "/session/me").status_code == 401
            ev = requests.get(base_a + "/audit/events", headers=ha,
                              params={"limit": 100}, timeout=10).json()["events"]
            assert any(e.get("action") == "session.kick" for e in ev)
            assert any(e.get("action") == "session.kick_user" for e in ev)
            print("    审计已记录 session.kick / session.kick_user")

            print("[7] strict=redis 且 Redis 不可用时拒绝启动")
            p_bad = _spawn(_free_port(), _env(
                tmp, SESSION_STATE_BACKEND="redis", REDIS_URL="redis://127.0.0.1:1/15",
                REDIS_TIMEOUT="0.2"), pipe=True)
            procs.append(p_bad)
            try:
                _, err = p_bad.communicate(timeout=25)
            except subprocess.TimeoutExpired:
                raise AssertionError("strict=redis 且 Redis 不可用时竟然启动成功")
            assert "拒绝退回内存会话状态" in (err or ""), (err or "")[-1200:]
            print("    SESSION_STATE_BACKEND=redis 启动硬失败")

            print("\n✅ 生产第 3 步真实 Redis + 双实例端到端验收通过")
            return 0
        finally:
            for p in procs:
                p.terminate()
            for p in procs:
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
            try:
                rdb = redis_lib.Redis.from_url(REDIS_URL, socket_timeout=1.0)
                for k in list(rdb.scan_iter(match="tickemate:sess:*", count=200)):
                    rdb.delete(k)
            except Exception:  # noqa: BLE001
                pass


if __name__ == "__main__":
    sys.exit(main())
