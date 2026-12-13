import asyncio
import sys
import uuid
from pathlib import Path

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from app.api import ai as ai_mod
from app.api.ai import build_chat_result, close_checkpointer, init_checkpointer


async def main():
    graph = await init_checkpointer(use_mcp=True)
    thread_id = f"test_mcp_agent_{uuid.uuid4().hex[:8]}"
    try:
        messages = [
            {"role": "user", "content": "我想看看电子技术实验室。"},
            {
                "role": "assistant",
                "content": "好的，电子技术实验室（lab_id=999）开放时间是 08:30-18:30。",
            },
            {
                "role": "user",
                "content": "请直接用上面那个实验室ID帮我查它里面有哪些设备。",
            },
        ]
        result = await graph.ainvoke(
            {"messages": messages, "user_id": 1},
            config={"configurable": {"thread_id": thread_id}, "recursion_limit": 16},
        )
        parsed = build_chat_result(result)
        print("工具步骤:", parsed["toolSteps"])
        print("AI 回答:\n", parsed["content"])
        assert "示波器" in parsed["content"] and "信号发生器" in parsed["content"]
        print("\n====== MCP 工具 + 异步护栏 + PG Checkpointer 联动验收 PASS！======")
    finally:
        if ai_mod._pg_pool is not None:
            saver = AsyncPostgresSaver(ai_mod._pg_pool)
            await saver.adelete_thread(thread_id)
        await close_checkpointer()


if __name__ == "__main__":
    asyncio.run(main())
