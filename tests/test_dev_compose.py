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


def test_one_click_scripts_reference_dev_compose():
    for name in ("dev_sync.bat", "dev_sync.sh"):
        script = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert "docker-compose.dev.yml" in script
        assert "reindex" in script


def test_update_subcommand_syncs_via_git_pull_without_unzip():
    """工作目录靠 Git 同步，不靠解压 zip、也不靠重新构建镜像。"""
    for name in ("dev_sync.bat", "dev_sync.sh"):
        script = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert "update" in script
        assert "git pull --ff-only" in script
