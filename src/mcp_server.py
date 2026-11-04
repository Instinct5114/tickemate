"""MCP Server：把订单查询和知识库检索以标准协议暴露出去。

MCP（Model Context Protocol）解决的是"每个 Agent 都要为每个数据源
写一遍私有适配代码"的问题。写成 MCP Server 之后，任何支持 MCP 的客户端
（Claude Desktop、Cursor、自研 Agent）都能直接插上使用。

本服务用 stdio 传输，只有一个进程、两个工具，够讲清楚原理。

运行：python -m src.mcp_server
依赖：pip install mcp
"""
from __future__ import annotations

import json

try:
    from mcp.server.fastmcp import FastMCP
except ImportError:  # pragma: no cover
    FastMCP = None  # type: ignore[assignment]


def build_server():
    if FastMCP is None:
        raise SystemExit("未安装 mcp，请先执行：pip install mcp")

    mcp = FastMCP("tickemate")

    @mcp.tool()
    def get_order_status(order_id: str) -> str:
        """查询订单物流状态与最新轨迹。order_id 形如 A1001。"""
        from .db import query_order

        row = query_order(order_id)
        return json.dumps(row or {"error": "not_found"}, ensure_ascii=False)

    @mcp.tool()
    def search_knowledge_base(query: str, top_k: int = 3) -> str:
        """检索客服知识库，返回最相关的处置规范片段。"""
        from .rag import search_kb

        return json.dumps([h.model_dump() for h in search_kb(query, top_k)],
                          ensure_ascii=False)

    return mcp


def main() -> None:
    build_server().run(transport="stdio")


if __name__ == "__main__":
    main()
