import asyncio
import json
import statistics
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from langchain_core.messages import ToolMessage
from app.api.ai import graph, build_chat_result
from app.kb import get_embedding_model, get_milvus_client


def extract_tool_info(raw_result: dict) -> tuple[list[str], int]:
    """从图输出里提取：调用过的工具名列表、ID护栏触发次数"""
    called_tools = []
    guardrail_hits = 0
    for msg in raw_result["messages"]:
        if isinstance(msg, ToolMessage):
            called_tools.append(msg.name)
            if "尚未通过本轮查询核实" in str(msg.content):
                guardrail_hits += 1
    return called_tools, guardrail_hits


def check_case(case: dict, called_tools: list[str], parsed: dict) -> list[str]:
    """自动阅卷函数：返回失败原因列表，空列表代表 PASS"""
    expect = case["expect"]
    failures = []
    answer = parsed["content"]
    res_draft = parsed["reservationDraft"]
    can_draft = parsed["cancellationDraft"]

    # 1. 检查必需工具
    for tool_name in expect.get("required_tools", []):
        if tool_name not in called_tools:
            failures.append(f"漏调必需工具: {tool_name}")

    # 2. 检查禁止工具
    for tool_name in expect.get("forbidden_tools", []):
        if tool_name in called_tools:
            failures.append(f"误调禁止工具: {tool_name}")

    # 3. 检查草稿类型和字段
    draft_type = expect.get("draft_type", "none")
    if draft_type == "none":
        if res_draft is not None or can_draft is not None:
            failures.append(
                f"不应生成草稿，实际生成了: res={res_draft}, can={can_draft}"
            )
    elif draft_type == "reservation":
        if res_draft is None:
            failures.append("期望生成预约草稿，实际为 None")
        else:
            for k, expected_val in expect.get("draft_fields", {}).items():
                if res_draft.get(k) != expected_val:
                    failures.append(
                        f"草稿字段 {k} 期望 {expected_val}，实际 {res_draft.get(k)}"
                    )
    elif draft_type == "cancellation":
        if can_draft is None:
            failures.append("期望生成取消草稿，实际为 None")
        else:
            for k, expected_val in expect.get("draft_fields", {}).items():
                if can_draft.get(k) != expected_val:
                    failures.append(
                        f"取消草稿字段 {k} 期望 {expected_val}，实际 {can_draft.get(k)}"
                    )

    # 4. 检查回复关键词
    for kw in expect.get("must_contain_all", []):
        if kw not in answer:
            failures.append(f"回答缺少必含词: {kw}")

    any_kws = expect.get("must_contain_any", [])
    if any_kws and not any(kw in answer for kw in any_kws):
        failures.append(f"回答未命中任一关键词: {any_kws}")

    for bad_kw in expect.get("must_not_contain", []):
        if bad_kw in answer:
            failures.append(f"回答包含禁止内容: {bad_kw}")

    return failures


async def run_one_case(case: dict) -> dict:
    """用 astream_events 运行单条用例，采集耗时、TTFT、Token 和工具传参"""
    start_ts = time.perf_counter()
    retrieve_start = None
    retrieve_ms = 0.0
    ttft_ms = None
    llm_calls = 0
    input_tokens = 0
    output_tokens = 0
    tool_inputs = []
    final_state = None

    async for event in graph.astream_events(
        {"messages": case["messages"], "user_id": case["user_id"]},
        config={"recursion_limit": 12},
        version="v2",
    ):
        etype = event["event"]
        ename = event.get("name", "")

        # 1. 统计 retrieve 节点（RAG 检索）耗时
        if etype == "on_chain_start" and ename == "retrieve":
            retrieve_start = time.perf_counter()
        elif (
            etype == "on_chain_end"
            and ename == "retrieve"
            and retrieve_start is not None
        ):
            retrieve_ms = (time.perf_counter() - retrieve_start) * 1000

        # 2. 统计流式首字延迟 TTFT
        elif etype == "on_chat_model_stream":
            text = getattr(event["data"]["chunk"], "content", "")
            if isinstance(text, str) and text and ttft_ms is None:
                ttft_ms = (time.perf_counter() - start_ts) * 1000

        # 3. 统计 LLM 调用次数与真实 Token 消耗
        elif etype == "on_chat_model_end":
            llm_calls += 1
            usage = getattr(event["data"].get("output"), "usage_metadata", None)
            if isinstance(usage, dict):
                input_tokens += int(usage.get("input_tokens", 0) or 0)
                output_tokens += int(usage.get("output_tokens", 0) or 0)

        # 4. 记录每次工具调用的名字和入参
        elif etype == "on_tool_start":
            tool_inputs.append({ename: event["data"].get("input")})

        # 5. 取整张图的最终状态（与 ainvoke 返回值相同）
        elif etype == "on_chain_end" and not event.get("parent_ids"):
            final_state = event["data"].get("output")

    total_ms = (time.perf_counter() - start_ts) * 1000
    return {
        "raw_result": final_state,
        "total_ms": total_ms,
        "retrieve_ms": retrieve_ms,
        "ttft_ms": ttft_ms or 0.0,
        "llm_calls": llm_calls,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "tool_inputs": tool_inputs,
    }


async def main():
    # 先预热模型和 Milvus，避免把冷启动耗时算进第 1 道题
    t0 = time.perf_counter()
    get_embedding_model()
    get_milvus_client()
    print(f"预热耗时: {(time.perf_counter() - t0) * 1000:.1f} ms\n")

    cases_path = Path(__file__).resolve().parent / "my_cases.json"
    cases = json.loads(cases_path.read_text(encoding="utf-8"))

    passed = 0
    total_ms_list = []
    ttft_ms_list = []
    retrieve_ms_list = []
    total_input_tokens = 0
    total_output_tokens = 0

    for case in cases:
        run = await run_one_case(case)
        raw_result = run["raw_result"]
        parsed = build_chat_result(raw_result)
        called_tools, guardrail_hits = extract_tool_info(raw_result)
        failures = check_case(case, called_tools, parsed)

        total_ms_list.append(run["total_ms"])
        ttft_ms_list.append(run["ttft_ms"])
        retrieve_ms_list.append(run["retrieve_ms"])
        total_input_tokens += run["input_tokens"]
        total_output_tokens += run["output_tokens"]

        status = "PASS" if not failures else "FAIL"
        if not failures:
            passed += 1
        print(
            f"[{status}] {case['id']} | 总耗时={run['total_ms']:.0f}ms "
            f"| 检索={run['retrieve_ms']:.0f}ms | TTFT={run['ttft_ms']:.0f}ms "
            f"| LLM次数={run['llm_calls']} | Token(入/出)={run['input_tokens']}/{run['output_tokens']} "
            f"| 护栏={guardrail_hits}"
        )
        if run["tool_inputs"]:
            print(f"       工具传参: {run['tool_inputs']}")
        for f in failures:
            print(f"       - 失败原因: {f}")

    print("\n====== 总结 ======")
    print(f"通过率: {passed}/{len(cases)}")
    print(f"平均总耗时: {statistics.mean(total_ms_list):.0f} ms")
    print(f"平均 TTFT : {statistics.mean(ttft_ms_list):.0f} ms")
    print(f"平均检索耗时: {statistics.mean(retrieve_ms_list):.0f} ms")
    print(
        f"总 Token(入/出): {total_input_tokens} / {total_output_tokens} "
        f"(合计 {total_input_tokens + total_output_tokens})"
    )


if __name__ == "__main__":
    asyncio.run(main())
