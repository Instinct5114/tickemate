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

# 集成测试（pytest -m integration）必须保留外部传入的真实 DATABASE_URL /
# REDIS_URL / CHECKPOINTER=postgres / RATE_LIMIT_BACKEND=redis，不能被下面的
# 单元测试隔离设置覆盖；只有默认单元测试才强制内存 checkpointer 与临时库。
_m_expr = sys.argv[sys.argv.index("-m") + 1] if "-m" in sys.argv else ""
_IS_INTEGRATION = "integration" in _m_expr and "not integration" not in _m_expr

_test_env = {
    "USE_LLM": "0",                      # 测试永远走离线兜底，不花钱、不断网也能跑
    "SQLITE_PATH": os.path.join(TMP, "test.db"),
    "CHROMA_DIR": os.path.join(TMP, "chroma"),
    "LOG_DIR": os.path.join(TMP, "logs"),
    "EMBEDDING_BACKEND": "keyword",      # 关键词检索零依赖，测试可复现
    "KB_DIR": os.path.join(ROOT, "data", "kb"),
    "AUTH_ENABLED": "0",                 # 单测隔离；鉴权默认开与失败路径由 test_compliance.py 专测
    "API_KEYS": "",
    "DEMO_API_KEY": "",
    "LOGIN_ENABLED": "0",                # 单测隔离；真实登录与 RBAC 由 test_auth_users.py 专测
    "AUTH_USERS": "",
    "APP_ENV": "dev",
    "SESSION_SECRET": "",                 # 单测默认走临时密钥文件，不读开发机 env
    "SESSION_KEY_FILE": os.path.join(TMP, "session_keys.json"),
    "SESSION_ROTATE_GRACE": "0",
    "SESSION_STATE_BACKEND": "memory",  # 单测不连开发机 Redis；跨实例共享由真实集成验收覆盖
    "SESSION_MAX_CONCURRENT": "3",
}
if not _IS_INTEGRATION:
    _test_env.update({
        "CHECKPOINTER": "memory",
        "RATE_LIMIT_ENABLED": "0",   # 测试不打限流，限流行为用专门用例直接测 limiter
    })
os.environ.update(_test_env)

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
