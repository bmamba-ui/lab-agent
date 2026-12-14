import asyncio
import sys
from pathlib import Path

from langchain_mcp_adapters.client import MultiServerMCPClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
MCP_SERVER_SCRIPT = BACKEND_DIR / "app" / "mcp_server.py"


async def main():
    client = MultiServerMCPClient(
        {
            "labspace_resources": {
                "transport": "stdio",
                "command": sys.executable,
                "args": [str(MCP_SERVER_SCRIPT)],
            }
        }
    )

    tools = await client.get_tools()
    tool_names = [t.name for t in tools]
    print("通过 MCP 协议动态发现的工具列表:", tool_names)
    assert len(tools) == 5
    assert "recommend_reservation_slots" in tool_names

    # 找到 search_open_labs 工具，通过标准 MCP 协议跨进程调用一次
    search_tool = next(t for t in tools if t.name == "search_open_labs")
    result = await search_tool.ainvoke({"keyword": "人工智能实验室"})
    print("MCP 调用 search_open_labs('人工智能实验室') 返回:\n", result)
    print("\n====== 标准 MCP Server 协议验通 PASS！======")


if __name__ == "__main__":
    asyncio.run(main())
