import asyncio
import sys
import time
import uuid
from pathlib import Path

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from app.api.ai import (
    _pg_pool,
    build_chat_result,
    close_checkpointer,
    init_checkpointer,
)

TURNS = [
    "实验室的 RTX4090 单次最长能约几小时？每周上限是多少？",
    "工业机械臂首次调试速度倍率上限是多少？能一个人操作吗？",
    "系统里现在有哪些开放的实验室？帮我列一下。",
    "电子技术实验室里面有哪些设备？",
    "查一下我目前全部的预约记录。",
    "好的，帮我预约刚才说的那个实验室里的测试·示波器，后天 14:00 到 16:00，备注波形实验。",
]


async def run_turn(graph, thread_id: str, user_text: str):
    start = time.perf_counter()
    llm_calls = 0
    input_tokens = 0
    output_tokens = 0
    final_state = None
    tools_called = []

    async for event in graph.astream_events(
        {"messages": [{"role": "user", "content": user_text}], "user_id": 1},
        config={"configurable": {"thread_id": thread_id}, "recursion_limit": 16},
        version="v2",
    ):
        etype = event["event"]
        if etype == "on_chat_model_end":
            llm_calls += 1
            usage = getattr(event["data"].get("output"), "usage_metadata", None)
            if isinstance(usage, dict):
                input_tokens += int(usage.get("input_tokens", 0) or 0)
                output_tokens += int(usage.get("output_tokens", 0) or 0)
        elif etype == "on_chain_end" and not event.get("parent_ids"):
            final_state = event["data"].get("output")
        elif etype == "on_tool_start":
            tools_called.append(event.get("name"))

    cost_ms = (time.perf_counter() - start) * 1000
    parsed = build_chat_result(final_state)
    return {
        "ms": cost_ms,
        "llm_calls": llm_calls,
        "in_tok": input_tokens,
        "out_tok": output_tokens,
        "draft": parsed["reservationDraft"],
    }


async def main():
    graph = await init_checkpointer()
    thread_id = f"bench_ctx_{uuid.uuid4().hex[:8]}"
    total_in = 0
    total_out = 0
    total_ms = 0.0

    try:
        print(f"=== 开始 6 轮长对话压测 (thread_id={thread_id}) ===")
        for idx, text in enumerate(TURNS, start=1):
            res = await run_turn(graph, thread_id, text)
            total_in += res["in_tok"]
            total_out += res["out_tok"]
            total_ms += res["ms"]
            print(
                f"第 {idx} 轮 | 耗时={res['ms']:.0f}ms | LLM次数={res['llm_calls']} "
                f"| Input={res['in_tok']} | Output={res['out_tok']} | 草稿={'有' if res['draft'] else '无'}"
            )
            if idx == len(TURNS):
                print(f"   第6轮预约草稿校验: {res['draft']}")

        print("\n====== 6 轮压测汇总 ======")
        print(f"累计 Input Token : {total_in}")
        print(f"累计 Output Token: {total_out}")
        print(f"累计总 Token     : {total_in + total_out}")
        print(f"累计总耗时       : {total_ms:.0f} ms")
    finally:
        # 清理本次压测临时存档，不污染 PostgreSQL
        from app.api import ai as ai_mod

        if ai_mod._pg_pool is not None:
            saver = AsyncPostgresSaver(ai_mod._pg_pool)
            await saver.adelete_thread(thread_id)
        await close_checkpointer()


if __name__ == "__main__":
    asyncio.run(main())
