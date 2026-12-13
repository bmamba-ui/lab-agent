import argparse
import asyncio
import sys
from pathlib import Path

# Windows 下 psycopg 3 异步连接必须使用 SelectorEventLoop
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from app.api.ai import build_chat_result, close_checkpointer, init_checkpointer


async def main(step: int, thread_id: str):
    graph = await init_checkpointer()
    try:
        config = {
            "configurable": {"thread_id": thread_id},
            "recursion_limit": 12,
        }
        if step == 1:
            msg = "机器人实验室平时几点开放？"
        else:
            # 故意不传第 1 轮历史，只发一句指代，验证是否真从 PostgreSQL 读档恢复记忆
            msg = "好的，那帮我仅预约这个实验室，后天上午 10 点到 12 点。"

        result = await graph.ainvoke(
            {"messages": [{"role": "user", "content": msg}], "user_id": 1},
            config=config,
        )
        parsed = build_chat_result(result)
        print(f"=== Step {step} (thread_id={thread_id}) ===")
        print("工具步骤:", parsed["toolSteps"])
        print("预约草稿:", parsed["reservationDraft"])
        print("AI 回答:\n", parsed["content"])
    finally:
        await close_checkpointer()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--step", type=int, choices=[1, 2], required=True)
    parser.add_argument("--thread", type=str, default="demo_pg_room_1")
    args = parser.parse_args()
    asyncio.run(main(args.step, args.thread))
