#!/usr/bin/env python3
"""生产第 2 步一键真实联调：独立 SESSION_SECRET 密钥环与运行期轮换。

无需 docker；脚本自动起多个 uvicorn 实例，用真实 HTTP + HttpOnly Cookie 验证：
  1. /health 披露 kid / 来源 / env_managed，且绝不泄露密钥明文
  2. 登录 RBAC：viewer/operator 无权查看或轮换，admin 可
  3. 轮换宽限期内旧会话在 A/B 两个实例（不同 API_KEYS）仍可验签
  4. 宽限期到期无需重启即失效；非法 grace_seconds 返回 400
  5. 审计记录 session.keys.rotate，actor 为真实用户
  6. 环境变量托管时 rotate 返回 409；prod 缺 SESSION_SECRET 拒绝启动
  7. scripts/rotate_session_secret.py 产出可直接写入 .env 的 <new>,<old> 配置行
"""
from __future__ import annotations

import json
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

KEY_A = "verify-keys-gate-alpha-7f3a91c2"
KEY_B = "verify-keys-gate-beta-9d2e4b80"
ENV_SECRET = "verify-env-secret-" + "a1b2c3d4" * 8
DEMO = {"admin": "Admin@2026!", "operator": "Operator@2026!", "viewer": "Viewer@2026!"}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _base_env(tmp: Path) -> dict[str, str]:
    env = os.environ.copy()
    env.update({
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "AUTH_ENABLED": "1",
        "DEMO_API_KEY": "",
        "SESSION_ENABLED": "1",
        "SESSION_SECRET": "",
        "SESSION_KEY_FILE": str(tmp / "session_keys.json"),
        "SESSION_ROTATE_GRACE": "300",
        "SESSION_STATE_BACKEND": "auto",
        "SESSION_MAX_CONCURRENT": "20",  # 避免并发上限干扰第 2 步密钥轮换用例
        "SESSION_SECRET_REQUIRED": "0",
        "APP_ENV": "dev",
        "SESSION_TTL": "28800",
        "LOGIN_ENABLED": "1",
        "AUTH_USERS": "",
        "RATE_LIMIT_ENABLED": "0",
        "USE_LLM": "0",
        "CACHE_ENABLED": "0",
        "EMBEDDING_BACKEND": "keyword",
        "CHECKPOINTER": "memory",
        "DB_BACKEND": "sqlite",
        "SQLITE_PATH": str(tmp / "ticket.db"),
        "LOG_DIR": str(tmp / "logs"),
    })
    return env


def _spawn(port: int, env: dict[str, str], *, pipe: bool = False) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "src.api:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT), env=env,
        stdout=subprocess.PIPE if pipe else subprocess.DEVNULL,
        stderr=subprocess.PIPE if pipe else subprocess.DEVNULL,
        text=True,
        encoding="utf-8", errors="replace",  # Windows 默认 gbk 解不了服务端的 UTF-8 中文报错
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
    with tempfile.TemporaryDirectory(prefix="tickemate-keys-") as tmpdir:
        tmp = Path(tmpdir)
        # 第 3 步后会话状态也跨实例共享：有 Redis 时 A/B 共享状态，无 Redis 时
        # 自动降级内存（本脚本仍可验证密钥环，只是不要求跨实例会话状态一致）。
        redis_url = os.getenv("VERIFY_KEYS_REDIS_URL", "redis://127.0.0.1:6379/14")
        shared_state = False
        try:
            import redis as redis_lib
            r = redis_lib.Redis.from_url(redis_url, socket_timeout=1.0)
            r.ping()
            r.delete("tickemate:sess:active", "tickemate:sess:revoked")
            shared_state = True
        except Exception:  # noqa: BLE001
            redis_url = ""
        env_a = _base_env(tmp)
        env_a["API_KEYS"] = KEY_A
        env_a["REDIS_URL"] = redis_url
        env_b = _base_env(tmp)
        env_b["API_KEYS"] = KEY_B          # 门禁口令不同，但共享同一密钥文件
        env_b["REDIS_URL"] = redis_url
        env_c = _base_env(tmp)
        env_c["API_KEYS"] = KEY_A
        env_c["SESSION_SECRET"] = ENV_SECRET
        env_c["SESSION_KEY_FILE"] = str(tmp / "env_keys.json")

        try:
            port_a, port_b, port_c = _free_port(), _free_port(), _free_port()
            base_a, base_b, base_c = (f"http://127.0.0.1:{p}" for p in (port_a, port_b, port_c))
            pa = _spawn(port_a, env_a); procs.append(pa)
            _wait_ready(base_a, pa)
            pb = _spawn(port_b, env_b); procs.append(pb)
            _wait_ready(base_b, pb)
            pc = _spawn(port_c, env_c); procs.append(pc)
            _wait_ready(base_c, pc)

            ha = {"X-API-Key": KEY_A}
            hc = {"X-API-Key": KEY_A}

            print("[1] /health 披露会话密钥元信息且不泄露明文")
            auth = requests.get(base_a + "/health", timeout=10).json()["auth"]
            assert auth["enabled"] and auth["session_enabled"] and auth["login_enabled"]
            assert auth["session_key_id"] and auth["session_key_source"] == "generated"
            assert auth["session_key_env_managed"] is False
            # 只校验真实密钥明文不泄露；auth 现含 secret_provider 等元信息字段名
            active = next((k["secret"] for k in
                           json.loads((tmp / "session_keys.json").read_text(encoding="utf-8"))["keys"]
                           if k.get("status") == "active"), "")
            assert active and active not in str(auth)
            assert auth["secret_provider"]["backend"] == "env"
            assert "secret_kms_token" not in str(auth).lower()
            print(f"    kid={auth['session_key_id']} source={auth['session_key_source']}")

            print("[2] 登录 RBAC：viewer/operator 无权查看与轮换，admin 可")
            assert requests.get(base_a + "/session/keys", timeout=10).status_code == 401
            for user in ("viewer", "operator"):
                s = _login(base_a, user)
                assert s.get(base_a + "/session/keys", timeout=10).status_code == 403
                assert s.post(base_a + "/session/keys/rotate", json={"grace_seconds": 300},
                              timeout=10).status_code == 403
            admin = _login(base_a, "admin")
            me = admin.get(base_a + "/session/me", timeout=10).json()
            old_kid = me["key_id"]
            assert me["role"] == "admin" and old_kid == auth["session_key_id"]
            info = admin.get(base_a + "/session/keys", timeout=10).json()
            assert info["active_kid"] == old_kid and info["key_count"] == 1
            assert all("secret" not in row for row in info["keys"])
            print(f"    admin kid={old_kid}，低权限角色已被 403 拦截")

            print("[3] 运行期轮换（grace=300）：宽限期内旧会话在 A/B 两实例均可验签")
            rot = admin.post(base_a + "/session/keys/rotate",
                             json={"grace_seconds": 300}, timeout=10).json()
            new_kid = rot["new_kid"]
            assert new_kid != old_kid and old_kid in rot["retired_kids"]
            assert admin.get(base_a + "/session/me", timeout=10).status_code == 200
            assert requests.get(base_b + "/health", timeout=10).json()["auth"]["session_key_id"] == new_kid
            if shared_state:
                assert admin.get(base_b + "/session/me", timeout=10).status_code == 200
            else:
                print("    （无 Redis，会话状态降级内存，仅校验两实例密钥环一致）")
            info = admin.get(base_a + "/session/keys", timeout=10).json()
            retired = [k for k in info["keys"] if k["kid"] == old_kid][0]
            assert retired["status"] == "retired" and retired["expires_at"]
            print(f"    {old_kid} -> {new_kid}，不同 API_KEYS 的实例共享验签通过")

            print("[4] 审计留痕与输入校验")
            events = requests.get(base_a + "/audit/events", headers=ha,
                                  params={"limit": 100}, timeout=10).json()["events"]
            assert any(e.get("action") == "session.keys.rotate"
                       and e.get("actor") == "user:admin" for e in events)
            assert admin.post(base_a + "/session/keys/rotate",
                              json={"grace_seconds": -1}, timeout=10).status_code == 400
            assert admin.post(base_a + "/session/keys/rotate",
                              json={"grace_seconds": "abc"}, timeout=10).status_code == 400
            print("    审计 actor=user:admin，非法宽限返回 400")

            print("[5] 宽限期到期无需重启即失效（运行期即时清理）")
            stale = _login(base_a, "admin")  # 用当前 active 签发，随后把它轮换为 retired
            stale_kid = stale.get(base_a + "/session/me", timeout=10).json()["key_id"]
            short = admin.post(base_a + "/session/keys/rotate",
                               json={"grace_seconds": 2}, timeout=10).json()
            assert stale_kid in short["retired_kids"]
            assert stale.get(base_a + "/session/me", timeout=10).status_code == 200
            time.sleep(3)
            assert stale.get(base_a + "/session/me", timeout=10).status_code == 401
            assert stale.get(base_b + "/session/me", timeout=10).status_code == 401
            assert all(k["kid"] != stale_kid for k in
                       admin.get(base_a + "/session/keys", timeout=10).json()["keys"])
            print("    到期后旧会话立即 401，密钥环元信息同步清理")

            print("[6] 环境变量托管：禁止运行期轮换，走配置驱动")
            auth_c = requests.get(base_c + "/health", timeout=10).json()["auth"]
            assert auth_c["session_key_env_managed"] is True
            assert auth_c["session_key_source"] == "env"
            assert requests.post(base_c + "/session/keys/rotate", json={"grace_seconds": 300},
                                 headers=hc, timeout=10).status_code == 409
            print(f"    env 托管 kid={auth_c['session_key_id']}，rotate 返回 409")

            print("[7] prod 缺 SESSION_SECRET 拒绝启动")
            env_prod = _base_env(tmp)
            env_prod["API_KEYS"] = KEY_A
            env_prod["APP_ENV"] = "prod"
            env_prod["SESSION_SECRET"] = ""
            p_prod = _spawn(_free_port(), env_prod, pipe=True)
            procs.append(p_prod)
            try:
                _, err = p_prod.communicate(timeout=25)
            except subprocess.TimeoutExpired:
                raise AssertionError("prod 缺 SESSION_SECRET 竟然启动成功")
            err = err or ""
            assert "必须显式配置 SESSION_SECRET" in err, (err or "无 stderr 输出")[-1200:]
            print("    APP_ENV=prod 且无 SESSION_SECRET：启动即拒绝")

            print("[8] 轮换脚本生成 <new>,<old> 配置行")
            out = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "rotate_session_secret.py"),
                 "--previous", ENV_SECRET],
                cwd=str(ROOT), capture_output=True, text=True, check=True,
                encoding="utf-8", errors="replace",
            ).stdout
            line = next(l for l in out.splitlines() if l.startswith("SESSION_SECRET="))
            new_val, prev_val = line.split("=", 1)[1].split(",")
            assert len(new_val) >= 64 and prev_val == ENV_SECRET and new_val != KEY_A
            print("    生成的新密钥独立于 API_KEYS，旧值保留在后位用于平滑轮换")

            print("\n✅ 生产第 2 步真实 HTTP 端到端验收通过")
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
