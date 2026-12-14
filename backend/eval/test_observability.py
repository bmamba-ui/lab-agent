"""第二优先级专项回归测试：轻量级 AI Agent 全链路可观测性（Trace 采集 + 指标聚合 + 链路明细查询）。

零外网 LLM 开销，测试结束后精确清理本次生成的 AiTrace 测试数据。
"""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ai import agent as agent_mod
from app.api.ai import chat as chat_endpoint
from app.database import Base, SessionLocal, engine
from app.models.ai_trace import AiTrace
from app.models.user import User
from app.schemas.ai import ChatMessage, ChatRequest
from app.services.ai_observability import (
    TraceCollector,
    get_observability_summary,
    list_recent_traces,
)


async def main():
    Base.metadata.create_all(bind=engine)
    created_trace_ids: list[str] = []

    try:
        # [1] 流式事件采集 + RAG 质量 + 护栏拦截 + 工具错误落库
        c1 = TraceCollector(
            user_id=1,
            endpoint="chat_stream",
            user_query="RTX4090 单次能约几小时？",
            session_id=None,
            model_name="deepseek-flash",
        )
        c1.on_event(
            {
                "event": "on_tool_start",
                "name": "search_lab_policies",
                "run_id": "r_rag_1",
                "data": {"input": {"query": "RTX4090 单次预约时长"}},
            }
        )
        c1.on_event(
            {
                "event": "on_tool_end",
                "name": "search_lab_policies",
                "run_id": "r_rag_1",
                "data": {},
            }
        )
        c1.on_event(
            {
                "event": "on_tool_start",
                "name": "search_lab_equipment",
                "run_id": "r_guard_1",
                "data": {"input": {"lab_id": 999}},
            }
        )
        c1.on_event(
            {
                "event": "on_tool_end",
                "name": "search_lab_equipment",
                "run_id": "r_guard_1",
                "data": {},
            }
        )
        c1.on_event(
            {
                "event": "on_chat_model_stream",
                "name": "ChatDeepSeek",
                "run_id": "r_llm_1",
                "data": {"chunk": SimpleNamespace(content="单次最长 4 小时")},
            }
        )
        c1.on_event(
            {
                "event": "on_chat_model_end",
                "name": "ChatDeepSeek",
                "run_id": "r_llm_1",
                "data": {
                    "output": AIMessage(
                        content="单次最长 4 小时",
                        usage_metadata={
                            "input_tokens": 3200,
                            "output_tokens": 80,
                            "total_tokens": 3280,
                        },
                    )
                },
            }
        )
        final_state = {
            "messages": [
                HumanMessage(content="RTX4090 单次能约几小时？"),
                ToolMessage(
                    content=json.dumps(
                        {
                            "matched": 2,
                            "items": [
                                {"source": "GPU算力设备使用规范.md", "score": 0.9812, "content": "..."},
                                {"source": "学生使用常见问题FAQ.md", "score": 0.6510, "content": "..."},
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    name="search_lab_policies",
                    tool_call_id="tc_1",
                ),
                ToolMessage(
                    content=json.dumps(
                        {"error": "lab_id 尚未通过本轮查询核实，未执行此查询。"},
                        ensure_ascii=False,
                    ),
                    name="search_lab_equipment",
                    tool_call_id="tc_2",
                    status="error",
                ),
                AIMessage(content="单次最长 4 小时"),
            ]
        }
        c1.finalize_from_state(final_state, {"recommendations": []})
        c1.save()
        created_trace_ids.append(c1.trace_id)

        with SessionLocal() as db:
            row1 = db.query(AiTrace).filter(AiTrace.trace_id == c1.trace_id).first()
            assert row1 is not None
            assert row1.total_tokens == 3280
            assert row1.rag_triggered == 1 and row1.rag_doc_count == 2
            assert abs(row1.rag_top_score - 0.9812) < 1e-4
            assert row1.guardrail_hits == 1 and row1.tool_error_count == 1
            assert row1.ttft_ms is not None
        print(
            f"[1] 流式 Trace 采集落库: traceId={c1.trace_id}, tokens={row1.total_tokens}, "
            f"rag_top_score={row1.rag_top_score}, guardrail_hits={row1.guardrail_hits}"
        )

        # [2] 非流式 /chat 路由端到端 Trace 埋点与 traceId 返回
        class _FakeBound:
            async def ainvoke(self, msgs):
                return AIMessage(
                    content="你好，我是实验室预约助手。",
                    usage_metadata={
                        "input_tokens": 1200,
                        "output_tokens": 30,
                        "total_tokens": 1230,
                    },
                )

        class _FakeBase:
            def bind_tools(self, tools):
                return _FakeBound()

        orig_get_model = agent_mod.get_base_chat_model
        agent_mod.get_base_chat_model = lambda: _FakeBase()
        try:
            with SessionLocal() as db:
                user1 = db.get(User, 1)
                resp = await chat_endpoint(
                    ChatRequest(messages=[ChatMessage(role="user", content="你好")]),
                    current_user=user1,
                )
        finally:
            agent_mod.get_base_chat_model = orig_get_model

        t2_id = resp.data.get("traceId")
        assert t2_id, "/chat 返回应包含 traceId"
        created_trace_ids.append(t2_id)
        with SessionLocal() as db:
            row2 = db.query(AiTrace).filter(AiTrace.trace_id == t2_id).first()
            assert row2 is not None and row2.status == "ok" and row2.total_tokens == 1230
        print(f"[2] /chat 埋点端到端: traceId={t2_id}, llm_calls={row2.llm_calls}, tokens={row2.total_tokens}")

        # [3] 异常与中止状态记录
        c3 = TraceCollector(user_id=1, endpoint="chat_stream", user_query="测试中断")
        c3.mark_aborted()
        c3.save()
        created_trace_ids.append(c3.trace_id)

        c4 = TraceCollector(user_id=1, endpoint="chat_stream", user_query="测试异常")
        c4.mark_error("模拟上游超时")
        c4.save()
        created_trace_ids.append(c4.trace_id)
        print(f"[3] 中止/异常状态记录: aborted={c3.trace_id}, error={c4.trace_id}")

        # [4] 汇总聚合与明细查询校验
        with SessionLocal() as db:
            summary = get_observability_summary(db, days=7)
            assert summary["requests"]["total"] >= 4
            assert summary["requests"]["ok"] >= 2
            assert summary["requests"]["aborted"] >= 1
            assert summary["requests"]["error"] >= 1
            assert summary["latency"]["p50TotalMs"] is not None
            assert summary["latency"]["p95TotalMs"] is not None
            assert summary["tools"]["guardrailHits"] >= 1
            assert summary["rag"]["triggeredCount"] >= 1
            assert "confirmRate" in summary["funnel"]
            assert "pendingBacklog" in summary["outbox"]

            ok_traces = list_recent_traces(db, limit=10, status="ok")
            assert any(t["traceId"] == c1.trace_id for t in ok_traces)
            assert any(t["traceId"] == t2_id for t in ok_traces)
        print(
            f"[4] 聚合与查询验收: total={summary['requests']['total']}, "
            f"p50={summary['latency']['p50TotalMs']}ms, p95={summary['latency']['p95TotalMs']}ms, "
            f"outboxBacklog={summary['outbox']['pendingBacklog']}"
        )

        print("\n====== 全部 4 项 AI Agent 全链路可观测性专项测试 PASS！======")
    finally:
        if created_trace_ids:
            with SessionLocal() as db:
                db.query(AiTrace).filter(AiTrace.trace_id.in_(created_trace_ids)).delete(
                    synchronize_session=False
                )
                db.commit()


if __name__ == "__main__":
    asyncio.run(main())
