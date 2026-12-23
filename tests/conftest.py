"""测试环境：必须保证测试不依赖真实 key、不污染开发数据库。

注意顺序：环境变量要在 import src.* 之前设置好，
因为 settings 在模块加载时就把 env 读进内存了。
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TMP = tempfile.mkdtemp(prefix="tickemate-test-")

os.environ.update(
    {
        "USE_LLM": "0",                      # 测试永远走离线兜底，不花钱、不断网也能跑
        "SQLITE_PATH": os.path.join(TMP, "test.db"),
        "CHROMA_DIR": os.path.join(TMP, "chroma"),
        "LOG_DIR": os.path.join(TMP, "logs"),
        "EMBEDDING_BACKEND": "keyword",      # 关键词检索零依赖，测试可复现
        "KB_DIR": os.path.join(ROOT, "data", "kb"),
        "CHECKPOINTER": "memory",
        "RATE_LIMIT_ENABLED": "0",   # 测试不打限流，限流行为用专门用例直接测 limiter
        "AUTH_ENABLED": "0",
    }
)

import pytest  # noqa: E402

from src.db import init_db  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _db():
    init_db()
    yield


@pytest.fixture(autouse=True)
def _clear_draft_cache():
    """每个用例前清空进程内草稿缓存，避免同 query 的测试互相污染。"""
    from src.cache import DRAFT_CACHE
    DRAFT_CACHE.clear()
    yield


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    """结尾汇总 skip 原因，避免"xxx passed 1 skipped"让人误以为坏了。

    特别是 test_mcp.py 模块级 importorskip：没装 mcp 时会跳过 3 项，
    pytest 只显示 1 个 skipped 占位。这里动态打印实际通过数、缺哪个可选依赖、
    装什么能恢复，不写死总数以免版本升级后提示过时。
    """
    skipped = terminalreporter.stats.get("skipped", [])
    if not skipped:
        return
    terminalreporter.write_sep("-", "skip 汇总（可选依赖，非失败）")
    missing_optional = False
    for rep in skipped:
        reason = getattr(rep, "longrepr", "")
        if isinstance(reason, tuple) and len(reason) > 1:
            reason = reason[1]
        # 模块级 importorskip 的 longrepr 可能是行号数字，补一句可读说明
        detail = str(reason) if not str(reason).isdigit() else "模块级 importorskip"
        terminalreporter.write_line(f"  SKIPPED {rep.nodeid}: {detail}")
        if "mcp" in rep.nodeid:
            missing_optional = True
    if missing_optional:
        passed = len(terminalreporter.stats.get("passed", []))
        terminalreporter.write_line(
            "  提示：test_mcp.py 因缺 mcp 整模块跳过（pytest 记为 1 个 skipped，"
            f"实际跳过 3 项）；当前 {passed} passed。"
            f"运行 pip install -r requirements-full.txt 可恢复全部 {passed + 3} 项通过。"
        )
