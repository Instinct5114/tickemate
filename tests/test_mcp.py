"""MCP Server 测试。

MCP 是"能力出口"而不是"内部调用路径"：Agent 自己调工具走 Function Calling，
MCP 只是把同样这几项能力再开一个标准口给外部客户端（Claude Desktop / Cursor）。

最值得锁的一条：**MCP 暴露的工具集必须与内部工具集一致**。
只开一半的话外部客户端拿到的能力是残缺的，而这种事不会报错，
只能靠人发现——所以用测试兜住。
"""
from __future__ import annotations

import pytest

pytest.importorskip("mcp", reason="未安装 mcp，跳过 MCP 测试")


def test_mcp_exposes_same_tools_as_internal():
    from src.mcp_server import tool_names
    from src.tools import ALL_TOOLS

    internal = sorted(t.name for t in ALL_TOOLS)
    exposed = tool_names()
    assert exposed == internal, (
        f"MCP 暴露的工具与内部不一致。\n内部：{internal}\nMCP：{exposed}\n"
        "新增工具时记得同步 src/mcp_server.py"
    )


def test_mcp_tools_have_descriptions():
    """MCP 工具的 description 就是外部模型看到的说明书，不能为空。"""
    from src.mcp_server import build_server

    srv = build_server()
    for name, tool in srv._tool_manager._tools.items():
        assert tool.description and len(tool.description) > 8, (
            f"工具 {name} 缺少可用描述，外部模型无法判断何时调用"
        )


def test_mcp_tool_call_returns_json():
    """实际调一次工具，确认返回值是可解析的 JSON（协议要求可序列化）。"""
    import json

    from src.db import init_db
    from src.mcp_server import build_server

    init_db()
    srv = build_server()
    tool = srv._tool_manager._tools["get_order_status"]
    out = tool.fn(order_id="A1002")
    data = json.loads(out)
    assert data.get("order_id") == "A1002"
