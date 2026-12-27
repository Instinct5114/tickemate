"""开发同步模式配置契约：防止 compose 改动破坏「本地文件夹 ⇄ 容器代码」同步。"""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str) -> dict:
    return yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))


def test_dev_compose_exists_and_parses():
    dev = _load("docker-compose.dev.yml")
    assert set(dev["services"]) == {"api", "ui"}


def test_dev_mounts_source_into_both_services():
    dev = _load("docker-compose.dev.yml")
    for svc in ("api", "ui"):
        vols = dev["services"][svc]["volumes"]
        assert "./src:/app/src" in vols
        assert "./ui:/app/ui" in vols
    # 主演示页 web/demo.html 由 api 的 FileResponse 实时读盘，必须热挂载
    assert "./web:/app/web" in dev["services"]["api"]["volumes"]


def test_dev_enables_hot_reload_with_polling_for_windows_mounts():
    dev = _load("docker-compose.dev.yml")
    api = dev["services"]["api"]
    assert "--reload" in api["command"]
    assert "--reload-dir /app/src" in api["command"]
    assert api["environment"]["WATCHFILES_FORCE_POLLING"] == "1"
    ui = dev["services"]["ui"]
    assert "--server.runOnSave true" in ui["command"]
    assert ui["environment"]["STREAMLIT_SERVER_FILEWATCHERTYPE"] == "poll"


def test_dev_mounts_data_and_logs_into_both_services():
    dev = _load("docker-compose.dev.yml")
    for svc in ("api", "ui"):
        vols = dev["services"][svc]["volumes"]
        assert "./data:/app/data" in vols
        assert "./logs:/app/logs" in vols


def test_production_compose_keeps_source_isolated():
    """生产模式仍用镜像内代码，不挂载源码——这是两种模式的边界。"""
    base = _load("docker-compose.yml")
    for svc in ("api", "ui"):
        vols = base["services"][svc].get("volumes", [])
        assert not any(v.startswith("./src:") for v in vols)
        assert not any(v.startswith("./ui:") for v in vols)
    assert "./data:/app/data" in base["services"]["api"]["volumes"]
    assert "./logs:/app/logs" in base["services"]["api"]["volumes"]


def test_ui_service_reads_server_credentials_from_env_file():
    """ui(Streamlit) 与 api 同样从 .env 读取服务端凭据，页面不要求用户手填 API Key。"""
    base = _load("docker-compose.yml")
    for svc in ("api", "ui"):
        env_files = base["services"][svc].get("env_file", [])
        assert any((e.get("path") if isinstance(e, dict) else e) == ".env" for e in env_files)


def test_one_click_scripts_reference_dev_compose():
    for name in ("dev_sync.bat", "dev_sync.sh"):
        script = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert "docker-compose.dev.yml" in script
        assert "reindex" in script


def test_update_subcommand_syncs_via_git_pull_without_unzip():
    """工作目录靠 Git 同步，不靠解压 zip；依赖/镜像有变化时自动重建。"""
    for name in ("dev_sync.bat", "dev_sync.sh"):
        script = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert "update" in script
        assert "git pull --ff-only" in script


def test_dev_mode_uses_local_image_not_stale_ghcr_latest():
    """dev override 必须用本地镜像，否则 api 会跑不含 PG/Redis 驱动的旧 GHCR 镜像。"""
    dev = _load("docker-compose.dev.yml")
    for svc in ("api", "ui"):
        assert "tickemate:dev" in dev["services"][svc]["image"]


def test_dev_mode_dsn_points_to_compose_services():
    """dev 模式容器内 DSN 必须指向 compose 服务名，不能继承 .env 里的 127.0.0.1。"""
    dev = _load("docker-compose.dev.yml")
    env = dev["services"]["api"]["environment"]
    assert "@postgres:5432/" in env["DATABASE_URL"]
    assert "redis://redis:6379/" in env["REDIS_URL"]


def test_dev_sync_builds_local_image_on_start_and_dependency_changes():
    """start 必构建本地镜像；update 仅在依赖/镜像变化时重建，避免旧镜像降级假象。

    用「先 build 再 up -d」而不是 up -d --build：后者会让 Compose 把本地 tag
    解析成 docker.io/library/tickemate:dev 去远端查 manifest 并报
    failed to resolve reference。
    """
    for name in ("dev_sync.bat", "dev_sync.sh"):
        script = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert ("docker compose %COMPOSE% build" in script
                or "$COMPOSE build" in script)
        assert "up -d --build" not in script
        assert "docker image inspect tickemate:dev" in script
        assert "Dockerfile" in script and "requirements" in script


def test_bat_update_keeps_for_f_outside_if_block():
    """cmd 会把 if 块内 for /f 的单引号右括号当命令，必须用 goto 跳过。"""
    script = (ROOT / "scripts" / "dev_sync.bat").read_text(encoding="utf-8")
    assert "if not defined OLD_SHA goto :after_diff" in script
    assert ":after_diff" in script
    assert "if defined OLD_SHA (" not in script


def test_dev_api_tolerates_slow_windows_reload():
    """dev 模式不阻塞建向量索引、放宽健康检查，且 ui 不被 api 短暂 unhealthy 阻断。"""
    dev = _load("docker-compose.dev.yml")
    api = dev["services"]["api"]
    assert api["environment"]["PRECACHE_KB"] == "0"
    assert api["healthcheck"]["start_period"] == "120s"
    assert api["healthcheck"]["retries"] >= 12
    assert dev["services"]["ui"]["depends_on"]["api"]["condition"] == "service_started"


def test_compose_starts_real_postgres_and_redis():
    """一条 compose 命令起真实 PG/Redis，带健康检查与持久卷。"""
    base = _load("docker-compose.yml")
    for svc, image in (("postgres", "postgres:16"), ("redis", "redis:7")):
        assert image in base["services"][svc]["image"]
        assert "healthcheck" in base["services"][svc]
    assert "pgdata" in base["volumes"] and "redisdata" in base["volumes"]
    api = base["services"]["api"]
    for dep in ("postgres", "redis"):
        assert api["depends_on"][dep]["condition"] == "service_healthy"
    env = api["environment"]
    assert "DATABASE_URL" in env and "postgres:5432" in env["DATABASE_URL"]
    assert "REDIS_URL" in env and "redis:6379" in env["REDIS_URL"]
    assert env["CHECKPOINTER"] == "${CHECKPOINTER:-auto}"
    assert env["RATE_LIMIT_BACKEND"] == "${RATE_LIMIT_BACKEND:-auto}"


def test_dockerfile_installs_prod_drivers():
    """镜像必装 PG/Redis/PostgresSaver 驱动，否则容器会静默降级 SQLite。"""
    df = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "requirements-prod.txt" in df
    assert "-r requirements-prod.txt" in df


def test_ci_runs_real_integration_with_service_containers():
    ci = _load(".github/workflows/ci.yml")
    job = ci["jobs"]["integration"]
    assert "postgres:16" in job["services"]["postgres"]["image"]
    assert "redis:7" in job["services"]["redis"]["image"]
    assert "requirements-prod.txt" in " ".join(
        s.get("run", "") for s in job["steps"])
    step = [s for s in job["steps"]
            if "pytest" in s.get("run", "") and "-m integration" in s.get("run", "")]
    assert step, "CI 必须跑真实集成测试而非只跑 fake 契约测试"
    assert step[0]["env"]["CHECKPOINTER"] == "postgres"
    assert step[0]["env"]["RATE_LIMIT_BACKEND"] == "redis"


def test_verify_script_spawns_two_instances_and_checks_cross_instance():
    """双实例联调脚本必须覆盖跨实例限流与 PostgresSaver 多轮记忆。"""
    script = (ROOT / "scripts" / "verify_prod_stack.py").read_text(encoding="utf-8")
    assert "_spawn_instance" in script
    assert "_wait_ready" in script
    assert "429" in script and "跨实例限流" in script
    assert "PostgresSaver 跨实例多轮记忆" in script


def test_windows_crlf_cannot_break_container_shebang():
    """Windows git clone 的 CRLF 会让 shebang 变成 bash\\r，容器 Restarting(127)。

    三层防线：.gitattributes 强制 LF 检出、Dockerfile 构建时 sed 清洗 + bash
    显式调用、dev_sync.bat 构建前就地修复已有 CRLF 工作区。
    """
    attrs = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "*.sh text eol=lf" in attrs
    assert "docker/entrypoint.sh text eol=lf" in attrs
    df = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert r"sed -i 's/\r$//' docker/entrypoint.sh" in df
    assert 'ENTRYPOINT ["bash", "/app/docker/entrypoint.sh"]' in df
    bat = (ROOT / "scripts" / "dev_sync.bat").read_text(encoding="utf-8")
    assert "call :fix_eol" in bat
    assert "core.autocrlf false" in bat
    assert "fix_eol.py" in bat
    assert (ROOT / "scripts" / "fix_eol.py").is_file()
    for sh in [ROOT / "docker" / "entrypoint.sh", *sorted((ROOT / "scripts").glob("*.sh"))]:
        assert b"\r\n" not in sh.read_bytes(), f"{sh.name} 含 CRLF"


def test_bat_ready_hints_are_ascii_only():
    """chcp 65001 下含中文的 echo/REM 行会被 cmd 误解析成命令，整个 bat 保持纯 ASCII。"""
    script = (ROOT / "scripts" / "dev_sync.bat").read_text(encoding="utf-8")
    assert script.isascii(), "dev_sync.bat 含非 ASCII 字符，Windows cmd 可能误解析"
    ready = script.split("\n:ready\n", 1)[1].split("\n:update\n", 1)[0]
    hints = [ln for ln in ready.splitlines() if ln.strip().startswith("echo ")]
    assert len(hints) >= 4
    assert all(ln.isascii() for ln in hints), "就绪提示含非 ASCII 字符"


def test_explicit_prod_backends_never_degrade_and_dev_deps_install_drivers():
    """第⑤项：显式 PG/Redis 拒绝降级，dev 依赖自带驱动并提供一键自检。"""
    dev = (ROOT / "requirements-dev.txt").read_text(encoding="utf-8")
    assert "-r requirements-prod.txt" in dev
    assert (ROOT / "scripts" / "check_prod_deps.py").is_file()
    for name in ("dev_sync.bat", "dev_sync.sh"):
        script = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert "deps" in script and "requirements-dev.txt" in script
        assert "check_prod_deps.py" in script
    fixture = (ROOT / "tests" / "integration" / "test_prod_stack.py").read_text(encoding="utf-8")
    assert "pytest.fail(" in fixture
    assert "pip install -r requirements-dev.txt" in fixture


def test_integration_subprocess_decodes_utf8_on_windows():
    """Windows 默认 gbk 会让 text=True 子进程读线程解码失败，必须显式 UTF-8。"""
    script = (ROOT / "tests" / "integration" / "test_prod_stack.py").read_text(encoding="utf-8")
    assert 'encoding="utf-8"' in script
    assert 'errors="replace"' in script
    assert '"PYTHONIOENCODING": "utf-8"' in script
    assert "(r.stdout or \"\")" in script


def test_verify_scripts_adapt_to_default_auth():
    """第⑦项鉴权默认开后，所有验收脚本必须带 API Key；实验脚本还需清理 checkpointer 历史。"""
    for name in ("verify_kb_workflow.py", "verify_human_loop.py",
                 "verify_cost_routing.py", "verify_prod_stack.py"):
        text = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert "X-API-Key" in text, name
    for name in ("verify_cost_routing.py", "verify_prod_stack.py"):
        text = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert '"API_KEYS"' in text, name
    exp = (ROOT / "scripts" / "verify_experiment.py").read_text(encoding="utf-8")
    assert "checkpoint_writes" in exp and "checkpoint_blobs" in exp


def test_docker_workflow_smoke_provides_api_keys():
    """第⑦项后鉴权默认开且空白名单硬失败，CI 冒烟必须带 API_KEYS 并验证鉴权。"""
    import yaml

    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "docker.yml").read_text(encoding="utf-8"))
    steps = wf["jobs"]["smoke"]["steps"]
    smoke = next(s for s in steps if s.get("name") == "启动并检查健康")["run"]
    assert "-e AUTH_ENABLED=1" in smoke
    assert "-e API_KEYS=" in smoke
    assert "== 401" in smoke and "== 200" in smoke
    assert "publish" in wf["jobs"] and "smoke" in wf["jobs"]["publish"]["needs"]


def test_fix_eol_converts_crlf_shell_script(tmp_path):
    """实证：CRLF 的 entrypoint 经 fix_eol.py 处理后变成 LF。"""
    import subprocess
    import sys

    (tmp_path / "scripts").mkdir()
    (tmp_path / "docker").mkdir()
    fixer = tmp_path / "scripts" / "fix_eol.py"
    fixer.write_bytes((ROOT / "scripts" / "fix_eol.py").read_bytes())
    entry = tmp_path / "docker" / "entrypoint.sh"
    entry.write_bytes(b"#!/usr/bin/env bash\r\nset -u\r\necho ok\r\n")
    out = subprocess.run([sys.executable, str(fixer)], capture_output=True, text=True)
    assert out.returncode == 0
    assert "docker/entrypoint.sh" in out.stdout
    assert entry.read_bytes() == b"#!/usr/bin/env bash\nset -u\necho ok\n"
