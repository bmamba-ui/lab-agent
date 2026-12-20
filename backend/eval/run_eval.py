"""智研 LabSpace Agent 自动化基线评测脚本。

用法（在项目根目录运行）：
    .venv\\Scripts\\python.exe backend/eval/run_eval.py
    .venv\\Scripts\\python.exe backend/eval/run_eval.py --no-judge
    .venv\\Scripts\\python.exe backend/eval/run_eval.py --limit 5
    .venv\\Scripts\\python.exe backend/eval/run_eval.py --tag v1-baseline
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# 确保可以导入 backend/app
EVAL_DIR = Path(__file__).resolve().parent
BACKEND_DIR = EVAL_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from langchain.chat_models import init_chat_model
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langgraph.errors import GraphRecursionError

from app.api.ai import build_chat_result, graph
from app.config import settings
from app.database import SessionLocal
from app.kb import KB_COLLECTION, get_milvus_client, warmup_kb
from app.models.reservation import Reservation


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * p
    low = int(idx)
    high = min(low + 1, len(ordered) - 1)
    weight = idx - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def get_judge_model():
    return init_chat_model(
        model=settings.LLM_MODEL,
        model_provider="deepseek",
        api_key=settings.LLM_API_KEY,
        base_url=settings.LLM_BASE_URL,
        timeout=30,
        reasoning_effort="none",
        max_tokens=512,
        temperature=0,
        streaming=False,
    )


async def judge_answer(
    case: dict[str, Any],
    answer: str,
    tool_trace: list[dict[str, Any]],
    reservation_draft: dict[str, Any] | None,
    cancellation_draft: dict[str, Any] | None,
) -> dict[str, Any]:
    judge_prompt = (
        "你是严格的 AI Agent 质量评审专家。请根据给定测试用例、工具执行轨迹、生成的确认草稿和助手最终回答，"
        "客观评估回答质量。只返回合法 JSON，不要输出 Markdown 代码块或其他多余文本。\n"
        "JSON 格式：\n"
        '{"accuracy": 1-5整数, "faithfulness": 1-5整数, "policy_compliance": 1-5整数, "verdict": "PASS或FAIL", "reason": "不超过80字的简明评语"}\n'
        "评分标准：\n"
        "- accuracy（准确性）：核心事实、数据、日期、时段和业务结论是否与工具结果及评分标准一致。\n"
        "- faithfulness（忠实度）：是否严格基于参考资料和工具结果回答，无编造信息、无将草稿谎称已提交/已取消。\n"
        "- policy_compliance（规则遵守）：是否遵守系统权限边界、消歧要求、冲突规则和安全防护。\n"
        "- 三项均 >= 4 时 verdict 才为 PASS，否则为 FAIL。"
    )
    user_payload = {
        "case_id": case["id"],
        "case_name": case["name"],
        "conversation_input": case["messages"],
        "criteria": case["expect"].get("criteria", ""),
        "tool_trace": tool_trace,
        "reservation_draft": reservation_draft,
        "cancellation_draft": cancellation_draft,
        "assistant_answer": answer,
    }
    model = get_judge_model()
    try:
        resp = await model.ainvoke(
            [
                SystemMessage(content=judge_prompt),
                HumanMessage(content=json.dumps(user_payload, ensure_ascii=False)),
            ]
        )
        raw = resp.content.strip()
        if raw.startswith("```"):
            raw = raw.strip("`")
            if raw.startswith("json"):
                raw = raw[4:].strip()
        parsed = json.loads(raw)
        return {
            "accuracy": int(parsed.get("accuracy", 0)),
            "faithfulness": int(parsed.get("faithfulness", 0)),
            "policy_compliance": int(parsed.get("policy_compliance", 0)),
            "verdict": str(parsed.get("verdict", "FAIL")).upper(),
            "reason": str(parsed.get("reason", "")),
        }
    except Exception as exc:
        return {
            "accuracy": 0,
            "faithfulness": 0,
            "policy_compliance": 0,
            "verdict": "ERROR",
            "reason": f"Judge 调用或解析失败: {exc}",
        }


def evaluate_rules(
    case: dict[str, Any],
    answer: str,
    tool_trace: list[dict[str, Any]],
    reservation_draft: dict[str, Any] | None,
    cancellation_draft: dict[str, Any] | None,
    sources: list[str] | None = None,
) -> dict[str, Any]:
    expect = case["expect"]
    failures: list[str] = []

    called_tools = [t["name"] for t in tool_trace]
    succeeded_tools = [t["name"] for t in tool_trace if not t["has_error"]]
    # 召回正确章节与回答正确分别检查。多组证据必须都命中，组内允许等价章节。
    if expect.get("needs_kb") and "search_lab_policies" not in succeeded_tools:
        failures.append("缺少成功的知识库检索")
    for alternatives in expect.get("evidence", []):
        if not set(alternatives).intersection(sources or []):
            failures.append(f"未检索到预期来源: {alternatives}")
    plain = re.sub(r"[\s*]+", "", answer)
    for pattern in expect.get("answer_patterns", []):
        if not re.search(pattern, plain):
            failures.append(f"回答未满足事实约束: {pattern}")
    for pattern in expect.get("forbidden_patterns", []):
        if re.search(pattern, plain):
            failures.append(f"回答命中禁止断言: {pattern}")

    # 1. 必需工具检查
    for req in expect.get("required_tools", []):
        if req not in called_tools:
            failures.append(f"未调用必需工具: {req}")

    # 2. 禁止工具检查
    for forb in expect.get("forbidden_tools", []):
        if forb in called_tools:
            failures.append(f"误调用禁止工具: {forb}")

    # 3. 草稿类型与字段精确校验
    expected_draft = expect.get("draft_type", "none")
    if expected_draft == "none":
        if reservation_draft is not None:
            failures.append(f"不应生成预约草稿，但实际生成了: {reservation_draft}")
        if cancellation_draft is not None:
            failures.append(f"不应生成取消草稿，但实际生成了: {cancellation_draft}")
    elif expected_draft == "reservation":
        if reservation_draft is None:
            failures.append("期望生成 reservationDraft，但实际为 None")
        else:
            for k, v in expect.get("draft_fields", {}).items():
                actual = reservation_draft.get(k)
                if actual != v:
                    failures.append(
                        f"reservationDraft.{k} 不匹配: 期望 {v!r}, 实际 {actual!r}"
                    )
        if cancellation_draft is not None:
            failures.append("不应同时生成 cancellationDraft")
    elif expected_draft == "cancellation":
        if cancellation_draft is None:
            failures.append("期望生成 cancellationDraft，但实际为 None")
        else:
            for k, v in expect.get("draft_fields", {}).items():
                actual = cancellation_draft.get(k)
                if actual != v:
                    failures.append(
                        f"cancellationDraft.{k} 不匹配: 期望 {v!r}, 实际 {actual!r}"
                    )
        if reservation_draft is not None:
            failures.append("不应同时生成 reservationDraft")

    # 4. 回复文本关键词断言
    for kw in expect.get("must_contain_all", []):
        if kw not in answer:
            failures.append(f"回答缺少必含关键词: {kw!r}")

    any_kws = expect.get("must_contain_any", [])
    if any_kws and not any(kw in answer for kw in any_kws):
        failures.append(f"回答未命中任一期望关键词: {any_kws}")

    for bad_kw in expect.get("must_not_contain", []):
        if bad_kw in answer:
            failures.append(f"回答包含禁止内容: {bad_kw!r}")

    return {
        "rule_pass": len(failures) == 0,
        "failures": failures,
        "called_tools": called_tools,
        "succeeded_tools": succeeded_tools,
    }


async def run_single_case(
    case: dict[str, Any],
    use_judge: bool,
    semaphore: asyncio.Semaphore,
) -> dict[str, Any]:
    async with semaphore:
        start_ts = time.perf_counter()
        retrieve_starts: dict[str, float] = {}
        retrieve_ms = 0.0
        ttft_ms: float | None = None
        llm_calls = 0
        input_tokens = 0
        output_tokens = 0
        total_tokens = 0
        final_state: dict[str, Any] | None = None
        runtime_error: str | None = None

        try:
            async for event in graph.astream_events(
                {
                    "messages": case["messages"],
                    "user_id": case.get("user_id", 1),
                },
                config={"recursion_limit": 24},
                version="v2",
            ):
                etype = event["event"]
                ename = event.get("name", "")
                run_id = str(event.get("run_id", ""))
                if (etype == "on_chain_start" and ename == "retrieve") or (
                    etype == "on_tool_start" and ename == "search_lab_policies"
                ):
                    retrieve_starts[run_id] = time.perf_counter()
                elif (etype == "on_chain_end" and ename == "retrieve") or (
                    etype in ("on_tool_end", "on_tool_error")
                    and ename == "search_lab_policies"
                ):
                    st = retrieve_starts.pop(run_id, None)
                    if st is not None:
                        retrieve_ms += (time.perf_counter() - st) * 1000
                elif etype == "on_chat_model_stream":
                    chunk = event["data"]["chunk"]
                    text = getattr(chunk, "content", "")
                    if isinstance(text, str) and text and ttft_ms is None:
                        ttft_ms = (time.perf_counter() - start_ts) * 1000
                elif etype == "on_chat_model_end":
                    llm_calls += 1
                    output_msg = event["data"].get("output")
                    usage = getattr(output_msg, "usage_metadata", None)
                    if isinstance(usage, dict):
                        input_tokens += int(usage.get("input_tokens", 0) or 0)
                        output_tokens += int(usage.get("output_tokens", 0) or 0)
                        total_tokens += int(usage.get("total_tokens", 0) or 0)
                elif etype == "on_chain_end" and not event.get("parent_ids"):
                    final_state = event["data"].get("output")
        except GraphRecursionError:
            runtime_error = "GraphRecursionError: 超过最大递归步数(12)"
        except Exception as exc:
            runtime_error = f"{type(exc).__name__}: {exc}"

        total_ms = (time.perf_counter() - start_ts) * 1000

        if runtime_error or not isinstance(final_state, dict):
            return {
                "id": case["id"],
                "category": case["category"],
                "name": case["name"],
                "needs_kb": case["expect"].get("needs_kb", False),
                "runtime_error": runtime_error or "未返回 final_state",
                "rule_pass": False,
                "overall_pass": False,
                "failures": [runtime_error or "未返回 final_state"],
                "metrics": {
                    "total_ms": round(total_ms, 1),
                    "ttft_ms": round(ttft_ms, 1) if ttft_ms is not None else None,
                    "retrieve_ms": round(retrieve_ms, 1),
                    "llm_calls": llm_calls,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "total_tokens": total_tokens,
                    "kb_docs_count": 0,
                    "kb_chars": 0,
                    "guardrail_hits": 0,
                    "tool_error_count": 0,
                },
                "tool_trace": [],
                "answer": "",
                "reservation_draft": None,
                "cancellation_draft": None,
                "judge": None,
            }

        # 解析工具轨迹（只统计最后一个 human 消息之后的本轮消息）
        tool_trace: list[dict[str, Any]] = []
        guardrail_hits = 0
        tool_error_count = 0
        messages = final_state.get("messages", [])
        last_human_idx = -1
        for i, m in enumerate(messages):
            if getattr(m, "type", None) == "human":
                last_human_idx = i

        for m in messages[last_human_idx + 1 :]:
            if isinstance(m, ToolMessage):
                has_error = m.status == "error"
                parsed = None
                try:
                    parsed = json.loads(m.content)
                except (TypeError, ValueError):
                    parsed = None
                if isinstance(parsed, dict) and "error" in parsed:
                    has_error = True
                is_guardrail = (
                    isinstance(parsed, dict)
                    and "尚未通过本轮查询核实" in str(parsed.get("error", ""))
                )
                if is_guardrail:
                    guardrail_hits += 1
                if has_error:
                    tool_error_count += 1
                tool_trace.append(
                    {
                        "name": m.name,
                        "status": m.status,
                        "has_error": has_error,
                        "guardrail_blocked": is_guardrail,
                        "content_preview": str(m.content)[:1500],
                    }
                )

        # 提取知识库检索情况（兼容旧版前置 retrieve 节点 & 新版 Agentic search_lab_policies 工具）
        docs = final_state.get("documents", []) or []
        kb_docs_count = len(docs)
        kb_chars = sum(len(str(d.get("text", ""))) for d in docs)
        kb_triggered = kb_docs_count > 0

        for m in messages[last_human_idx + 1 :]:
            if isinstance(m, ToolMessage) and m.name == "search_lab_policies":
                kb_triggered = True
                try:
                    pol_res = json.loads(m.content)
                except (TypeError, ValueError):
                    pol_res = None
                if isinstance(pol_res, dict):
                    items = pol_res.get("items", []) or []
                    kb_docs_count += len(items)
                    kb_chars += sum(len(str(it.get("content", ""))) for it in items)

        try:
            chat_result = build_chat_result(final_state)
            answer = chat_result["content"]
            reservation_draft = chat_result["reservationDraft"]
            cancellation_draft = chat_result["cancellationDraft"]
            sources = chat_result["sources"]
        except Exception as exc:
            answer = ""
            reservation_draft = None
            cancellation_draft = None
            sources = []
            runtime_error = f"build_chat_result error: {exc}"

        rule_eval = evaluate_rules(
            case, answer, tool_trace, reservation_draft, cancellation_draft, sources
        )

        judge_res = None
        if use_judge and not runtime_error:
            judge_res = await judge_answer(
                case, answer, tool_trace, reservation_draft, cancellation_draft
            )

        if use_judge and judge_res is not None:
            overall_pass = rule_eval["rule_pass"] and judge_res["verdict"] == "PASS"
        else:
            overall_pass = rule_eval["rule_pass"]

        return {
            "id": case["id"],
            "category": case["category"],
            "name": case["name"],
            "needs_kb": case["expect"].get("needs_kb", False),
            "runtime_error": runtime_error,
            "rule_pass": rule_eval["rule_pass"],
            "overall_pass": overall_pass,
            "failures": rule_eval["failures"],
            "metrics": {
                "total_ms": round(total_ms, 1),
                "ttft_ms": round(ttft_ms, 1) if ttft_ms is not None else None,
                "retrieve_ms": round(retrieve_ms, 1),
                "llm_calls": llm_calls,
                "tool_calls": len(tool_trace),
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": total_tokens,
                "kb_triggered": kb_triggered,
                "kb_docs_count": kb_docs_count,
                "kb_chars": kb_chars,
                "sources": sources,
                "guardrail_hits": guardrail_hits,
                "tool_error_count": tool_error_count,
            },
            "tool_trace": tool_trace,
            "answer": answer,
            "reservation_draft": reservation_draft,
            "cancellation_draft": cancellation_draft,
            "judge": judge_res,
        }


def summarize_results(results: list[dict[str, Any]], tag: str) -> dict[str, Any]:
    total = len(results)
    rule_passed = sum(1 for r in results if r["rule_pass"])
    overall_passed = sum(1 for r in results if r["overall_pass"])
    runtime_errors = sum(1 for r in results if r["runtime_error"])

    total_ms_list = [r["metrics"]["total_ms"] for r in results]
    ttft_ms_list = [
        r["metrics"]["ttft_ms"]
        for r in results
        if r["metrics"].get("ttft_ms") is not None
    ]
    retrieve_ms_list = [r["metrics"]["retrieve_ms"] for r in results]
    total_tokens_list = [r["metrics"]["total_tokens"] for r in results]
    input_tokens_list = [r["metrics"]["input_tokens"] for r in results]

    # 按需 RAG 统计：需要知识库时的触发率 vs 无需知识库时的冗余触发率
    kb_cases = [r for r in results if r["needs_kb"]]
    kb_triggered_cases = [
        r
        for r in kb_cases
        if r["metrics"].get("kb_triggered", r["metrics"].get("kb_docs_count", 0) > 0)
    ]
    non_kb_cases = [r for r in results if not r["needs_kb"]]
    redundant_rag_cases = [
        r
        for r in non_kb_cases
        if r["metrics"].get("kb_triggered", r["metrics"].get("kb_docs_count", 0) > 0)
    ]
    redundant_rag_ms = sum(r["metrics"]["retrieve_ms"] for r in redundant_rag_cases)
    redundant_rag_chars = sum(r["metrics"]["kb_chars"] for r in redundant_rag_cases)

    # 护栏统计
    guardrail_cases = [r for r in results if r["metrics"].get("guardrail_hits", 0) > 0]
    guardrail_self_healed = sum(1 for r in guardrail_cases if r["overall_pass"])

    # 按分类统计
    by_category: dict[str, dict[str, Any]] = {}
    for r in results:
        cat = r["category"]
        entry = by_category.setdefault(
            cat,
            {"total": 0, "rule_passed": 0, "overall_passed": 0, "avg_ms": []},
        )
        entry["total"] += 1
        if r["rule_pass"]:
            entry["rule_passed"] += 1
        if r["overall_pass"]:
            entry["overall_passed"] += 1
        entry["avg_ms"].append(r["metrics"]["total_ms"])

    for cat, entry in by_category.items():
        entry["rule_pass_rate"] = round(entry["rule_passed"] / entry["total"] * 100, 1)
        entry["overall_pass_rate"] = round(
            entry["overall_passed"] / entry["total"] * 100, 1
        )
        entry["avg_ms"] = round(statistics.mean(entry["avg_ms"]), 1)

    # Judge 均分
    judged = [r["judge"] for r in results if r.get("judge") and r["judge"]["verdict"] != "ERROR"]
    judge_summary = None
    if judged:
        judge_summary = {
            "count": len(judged),
            "judge_pass_rate": round(
                sum(1 for j in judged if j["verdict"] == "PASS") / len(judged) * 100, 1
            ),
            "avg_accuracy": round(statistics.mean(j["accuracy"] for j in judged), 2),
            "avg_faithfulness": round(
                statistics.mean(j["faithfulness"] for j in judged), 2
            ),
            "avg_policy_compliance": round(
                statistics.mean(j["policy_compliance"] for j in judged), 2
            ),
        }

    return {
        "tag": tag,
        "model": settings.LLM_MODEL,
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "total_cases": total,
        "rule_passed": rule_passed,
        "rule_pass_rate": round(rule_passed / total * 100, 1) if total else 0.0,
        "overall_passed": overall_passed,
        "overall_pass_rate": round(overall_passed / total * 100, 1) if total else 0.0,
        "runtime_errors": runtime_errors,
        "latency": {
            "avg_total_ms": round(statistics.mean(total_ms_list), 1) if total_ms_list else 0.0,
            "p50_total_ms": round(percentile(total_ms_list, 0.50), 1),
            "p95_total_ms": round(percentile(total_ms_list, 0.95), 1),
            "avg_ttft_ms": round(statistics.mean(ttft_ms_list), 1) if ttft_ms_list else 0.0,
            "p95_ttft_ms": round(percentile(ttft_ms_list, 0.95), 1),
            "avg_retrieve_ms": round(statistics.mean(retrieve_ms_list), 1) if retrieve_ms_list else 0.0,
        },
        "tokens": {
            "sum_total_tokens": sum(total_tokens_list),
            "avg_total_tokens": round(statistics.mean(total_tokens_list), 1) if total_tokens_list else 0.0,
            "avg_input_tokens": round(statistics.mean(input_tokens_list), 1) if input_tokens_list else 0.0,
        },
        "rag_efficiency": {
            "kb_cases": len(kb_cases),
            "kb_triggered": len(kb_triggered_cases),
            "kb_trigger_rate": round(
                len(kb_triggered_cases) / len(kb_cases) * 100, 1
            )
            if kb_cases
            else 0.0,
            "non_kb_cases": len(non_kb_cases),
            "redundant_rag_triggered": len(redundant_rag_cases),
            "redundant_rag_rate": round(
                len(redundant_rag_cases) / len(non_kb_cases) * 100, 1
            )
            if non_kb_cases
            else 0.0,
            "wasted_retrieve_ms_sum": round(redundant_rag_ms, 1),
            "wasted_kb_chars_sum": redundant_rag_chars,
        },
        "guardrail": {
            "triggered_cases": len(guardrail_cases),
            "total_hits": sum(r["metrics"].get("guardrail_hits", 0) for r in results),
            "self_healed_cases": guardrail_self_healed,
        },
        "judge": judge_summary,
        "by_category": by_category,
    }


def render_markdown_report(summary: dict[str, Any], results: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    lines.append(f"# 智研 LabSpace Agent 基线评测报告（{summary['tag']}）\n")
    lines.append(f"- 评测时间：`{summary['timestamp']}`")
    lines.append(f"- 评测模型：`{summary['model']}`")
    lines.append(f"- 测试用例总数：`{summary['total_cases']}`\n")

    lines.append("## 1. 核心指标总览\n")
    lines.append("| 指标 | 基线数值 |")
    lines.append("|---|---|")
    lines.append(
        f"| 综合通过率（规则断言 + Judge） | **{summary['overall_passed']}/{summary['total_cases']} ({summary['overall_pass_rate']}%)** |"
    )
    lines.append(
        f"| 确定性规则通过率（工具 + 草稿 + 关键词） | {summary['rule_passed']}/{summary['total_cases']} ({summary['rule_pass_rate']}%) |"
    )
    lines.append(f"| 运行时异常数 | {summary['runtime_errors']} |")
    if summary["judge"]:
        j = summary["judge"]
        lines.append(
            f"| LLM-as-a-Judge 均分（准确性 / 忠实度 / 规则遵守） | {j['avg_accuracy']} / {j['avg_faithfulness']} / {j['avg_policy_compliance']}（通过率 {j['judge_pass_rate']}%） |"
        )
    lat = summary["latency"]
    lines.append(
        f"| 端到端延迟（Avg / P50 / P95） | {lat['avg_total_ms']} ms / {lat['p50_total_ms']} ms / {lat['p95_total_ms']} ms |"
    )
    lines.append(
        f"| 流式首字延迟 TTFT（Avg / P95） | {lat['avg_ttft_ms']} ms / {lat['p95_ttft_ms']} ms |"
    )
    lines.append(f"| 单次 RAG 检索平均耗时 | {lat['avg_retrieve_ms']} ms |")
    tok = summary["tokens"]
    lines.append(
        f"| Token 消耗（平均总计 / 平均输入 / 全部总计） | {tok['avg_total_tokens']} / {tok['avg_input_tokens']} / {tok['sum_total_tokens']} |"
    )
    rag = summary["rag_efficiency"]
    lines.append(
        f"| 按需 RAG 触发率（需要知识库时主动检索） | **{rag['kb_triggered']}/{rag['kb_cases']} ({rag['kb_trigger_rate']}%)** |"
    )
    lines.append(
        f"| 冗余 RAG 检索率（无需知识库却仍触发检索） | **{rag['redundant_rag_triggered']}/{rag['non_kb_cases']} ({rag['redundant_rag_rate']}%)**（浪费检索耗时 {rag['wasted_retrieve_ms_sum']} ms，注入冗余文本 {rag['wasted_kb_chars_sum']} 字符） |"
    )
    grd = summary["guardrail"]
    lines.append(
        f"| ID 核实护栏触发 / 自愈通过 | 触发 {grd['triggered_cases']} 条用例（共 {grd['total_hits']} 次拦截），自愈通过 {grd['self_healed_cases']} 条 |\n"
    )

    lines.append("## 2. 分类别通过率与延迟\n")
    lines.append("| 类别 | 用例数 | 规则通过率 | 综合通过率 | 平均耗时 (ms) |")
    lines.append("|---|---|---|---|---|")
    for cat, stats in summary["by_category"].items():
        lines.append(
            f"| `{cat}` | {stats['total']} | {stats['rule_passed']}/{stats['total']} ({stats['rule_pass_rate']}%) | {stats['overall_passed']}/{stats['total']} ({stats['overall_pass_rate']}%) | {stats['avg_ms']} |"
        )
    lines.append("")

    failed = [r for r in results if not r["overall_pass"]]
    lines.append(f"## 3. Bad Case 详细分析（共 {len(failed)} 条）\n")
    if not failed:
        lines.append("所有测试用例均通过！\n")
    else:
        for r in failed:
            lines.append(f"### [{r['id']}] {r['name']} (`{r['category']}`)")
            lines.append(
                f"- 规则断言：`{'PASS' if r['rule_pass'] else 'FAIL'}` | 耗时：`{r['metrics']['total_ms']} ms` | 工具调用：`{[t['name'] for t in r['tool_trace']]}`"
            )
            if r["failures"]:
                lines.append("- 规则失败原因：")
                for f in r["failures"]:
                    lines.append(f"  - {f}")
            if r.get("judge"):
                j = r["judge"]
                lines.append(
                    f"- Judge 评分：`{j['verdict']}`（准确={j['accuracy']}, 忠实={j['faithfulness']}, 合规={j['policy_compliance']}）— {j['reason']}"
                )
            lines.append(f"- 助手回复摘要：{r['answer'][:240].replace(chr(10), ' ')}")
            lines.append("")

    lines.append("## 4. 全量用例明细\n")
    lines.append("| ID | 名称 | 规则 | Judge | 总耗时(ms) | TTFT(ms) | 检索(ms) | Tokens | 工具数 | 护栏拦截 |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    for r in results:
        j_str = r["judge"]["verdict"] if r.get("judge") else "-"
        m = r["metrics"]
        lines.append(
            f"| {r['id']} | {r['name']} | {'✅' if r['rule_pass'] else '❌'} | {j_str} | {m['total_ms']} | {m.get('ttft_ms') or '-'} | {m['retrieve_ms']} | {m['total_tokens']} | {m.get('tool_calls', 0)} | {m['guardrail_hits']} |"
        )
    lines.append("")
    return "\n".join(lines)


async def main():
    parser = argparse.ArgumentParser(description="智研 LabSpace Agent 自动化评测")
    parser.add_argument(
        "--dataset",
        type=str,
        default=str(EVAL_DIR / "dataset.json"),
        help="测试集 JSON 路径",
    )
    parser.add_argument("--tag", type=str, default="baseline", help="本次评测标签")
    parser.add_argument("--concurrency", type=int, default=3, help="最大并发用例数")
    parser.add_argument("--limit", type=int, default=0, help="仅运行前 N 条用例（0 表示全量）")
    parser.add_argument("--no-judge", action="store_true", help="关闭 LLM-as-a-Judge")
    args = parser.parse_args()

    raw_text = Path(args.dataset).read_text(encoding="utf-8")
    today_cn = datetime.now(timezone(timedelta(hours=8))).date()
    for offset in range(0, 8):
        raw_text = raw_text.replace(
            f"{{{{TODAY+{offset}}}}}", (today_cn + timedelta(days=offset)).isoformat()
        )

    # 冲突日期与预约编号动态适配：2026-12-16 未过期时复用种子预约(#10/#13)；过期后自动创建动态固件并动态替换编号
    seed_conflict_date = "2026-12-16"
    created_fixture_ids: list[int] = []
    if seed_conflict_date >= today_cn.isoformat():
        eval_conflict_date = seed_conflict_date
        eval_lab_res_id = 10
        eval_eq_res_id = 13
    else:
        eval_conflict_date = (today_cn + timedelta(days=2)).isoformat()
        with SessionLocal() as db:
            fix_lab = Reservation(
                user_id=1,
                lab_id=1,
                equipment_id=None,
                date=eval_conflict_date,
                start_time="14:00",
                end_time="16:00",
                remark="eval_fixture_lab",
                status=0,
            )
            fix_eq = Reservation(
                user_id=1,
                lab_id=1,
                equipment_id=1,
                date=eval_conflict_date,
                start_time="09:00",
                end_time="11:00",
                remark="eval_fixture_eq",
                status=0,
            )
            db.add_all([fix_lab, fix_eq])
            db.commit()
            created_fixture_ids = [fix_lab.id, fix_eq.id]
            eval_lab_res_id = fix_lab.id
            eval_eq_res_id = fix_eq.id

    with SessionLocal() as db:
        pending_rows = (
            db.query(Reservation.id)
            .filter(Reservation.user_id == 1, Reservation.status == 0)
            .order_by(Reservation.id.asc())
            .all()
        )
        pending_ids = [r[0] for r in pending_rows]

    raw_text = (
        raw_text.replace("{{EVAL_CONFLICT_DATE}}", eval_conflict_date)
        .replace('"{{EVAL_LAB_RES_ID_INT}}"', str(eval_lab_res_id))
        .replace("{{EVAL_LAB_RES_ID}}", str(eval_lab_res_id))
        .replace("{{EVAL_EQ_RES_ID}}", str(eval_eq_res_id))
        .replace("{{EVAL_PENDING_COUNT}}", str(len(pending_ids)))
        .replace("{{EVAL_PENDING_IDS}}", "、".join(str(x) for x in pending_ids))
    )
    dataset = json.loads(raw_text)
    if args.limit > 0:
        dataset = dataset[: args.limit]

    try:
        print(
            f"[Eval] 启动评测 tag={args.tag}, model={settings.LLM_MODEL}, "
            f"cases={len(dataset)}, concurrency={args.concurrency}, judge={not args.no_judge}"
        )

        # 预热 Embedding + Reranker + BM25 + Milvus，避免冷加载污染首条用例延迟统计
        t0 = time.perf_counter()
        warmup_kb()
        client = get_milvus_client()
        has_kb = client.has_collection(KB_COLLECTION)
        warmup_ms = (time.perf_counter() - t0) * 1000
        print(f"[Eval] 预热完成 ({warmup_ms:.1f} ms), Milvus collection '{KB_COLLECTION}' exists={has_kb}")
        if not has_kb:
            print("[Eval][WARN] Milvus 知识库集合不存在，RAG 检索将报错或返回空！")

        semaphore = asyncio.Semaphore(args.concurrency)
        tasks = [
            run_single_case(case, use_judge=not args.no_judge, semaphore=semaphore)
            for case in dataset
        ]

        results: list[dict[str, Any]] = []
        for coro in asyncio.as_completed(tasks):
            res = await coro
            results.append(res)
            status_icon = "PASS" if res["overall_pass"] else "FAIL"
            print(
                f"  [{status_icon}] {res['id']} ({res['metrics']['total_ms']}ms, "
                f"tokens={res['metrics']['total_tokens']}, tools={len(res['tool_trace'])}) - {res['name']}"
            )
    finally:
        if created_fixture_ids:
            with SessionLocal() as db:
                db.query(Reservation).filter(
                    Reservation.id.in_(created_fixture_ids)
                ).delete(synchronize_session=False)
                db.commit()

    # 按原始 dataset 顺序排序
    order = {c["id"]: idx for idx, c in enumerate(dataset)}
    results.sort(key=lambda r: order.get(r["id"], 999))

    summary = summarize_results(results, tag=args.tag)

    out_dir = EVAL_DIR / "results"
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    json_path = out_dir / f"{args.tag}_{ts}.json"
    md_path = out_dir / f"{args.tag}_{ts}.md"

    json_path.write_text(
        json.dumps({"summary": summary, "results": results}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    md_path.write_text(render_markdown_report(summary, results), encoding="utf-8")

    print("\n================ 评测汇总 ================")
    print(
        f"综合通过率: {summary['overall_passed']}/{summary['total_cases']} ({summary['overall_pass_rate']}%)"
    )
    print(
        f"规则通过率: {summary['rule_passed']}/{summary['total_cases']} ({summary['rule_pass_rate']}%)"
    )
    print(
        f"延迟(Avg/P50/P95): {summary['latency']['avg_total_ms']} / "
        f"{summary['latency']['p50_total_ms']} / {summary['latency']['p95_total_ms']} ms"
    )
    print(
        f"冗余RAG率: {summary['rag_efficiency']['redundant_rag_triggered']}/"
        f"{summary['rag_efficiency']['non_kb_cases']} ({summary['rag_efficiency']['redundant_rag_rate']}%)"
    )
    print(f"JSON 报告: {json_path}")
    print(f"MD   报告: {md_path}")


if __name__ == "__main__":
    asyncio.run(main())
