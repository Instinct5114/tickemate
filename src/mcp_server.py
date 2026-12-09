"""MCP Server：把内部能力以标准协议暴露出去。

MCP（Model Context Protocol）解决的是"每个 Agent 都要为每个数据源
写一遍私有适配代码"的问题。写成 MCP Server 之后，任何支持 MCP 的客户端
（Claude Desktop、Cursor、自研 Agent）都能直接插上使用。

注意方向：本项目是 MCP 的**提供方（Server）**，不是消费方。
Agent 自己调工具走的是 Function Calling（src/tools.py）；MCP 是把它
同样这几项能力**再开一个标准出口**，让外部工具复用，不用另写适配层。

暴露的工具与内部 ALL_TOOLS 保持一一对应 —— 只开一半的话，外部客户端
拿到的能力是残缺的，MCP 这层就退化成演示了。

本服务用 stdio 传输。
运行：python -m src.mcp_server
依赖：pip install mcp（在 requirements-full.txt 里，Docker 镜像已含）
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
    def get_customer_profile(customer_id: str) -> str:
        """查询客户画像（等级、VIP、历史工单数），用于判断处理优先级。"""
        from .db import query_customer

        row = query_customer(customer_id)
        return json.dumps(row or {"error": "not_found"}, ensure_ascii=False)

    @mcp.tool()
    def search_knowledge_base(query: str, top_k: int = 3) -> str:
        """检索客服知识库，返回最相关的处置规范片段。"""
        from .rag import search_kb

        return json.dumps([h.model_dump() for h in search_kb(query, top_k)],
                          ensure_ascii=False)

    @mcp.tool()
    def get_ticket_stats(days: int = 7) -> str:
        """统计工单分类分布（运营侧聚合查询，不针对单个工单）。"""
        from .db import ticket_stats

        return json.dumps(ticket_stats(days), ensure_ascii=False)

    return mcp


def tool_names() -> list[str]:
    """已注册的工具名。给测试用，避免靠读源码数个数。"""
    return sorted(build_server()._tool_manager._tools.keys())


def main() -> None:
    build_server().run(transport="stdio")


if __name__ == "__main__":
    main()
