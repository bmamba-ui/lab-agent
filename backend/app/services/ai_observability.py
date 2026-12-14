"""轻量级 AI Agent 全链路可观测性采集与指标聚合服务。

职责：
1. TraceCollector：零侵入采集每次对话的 Trace ID、TTFT、总耗时、LLM 调用次数、Token 消耗、
   工具执行耗时与报错、确定性护栏命中、RAG 检索质量以及业务草稿产出，失败时静默降级不阻塞主对话。
2. get_observability_summary：实时聚合 P50/P95 延迟、TTFT、Token、工具分布、RAG 质量、
   草稿确认/放弃转化率与 Outbox 同步积压指标。
3. list_recent_traces：分页/筛选查询近期执行链路明细，支持线上故障定位。
"""

from __future__ import annotations

import json
import logging
import math
import time
import uuid
from datetime import timedelta
from typing import Any

from langchain_core.messages import AIMessage, ToolMessage
from sqlalchemy.orm import Session

from app.ai.agent import parse_tool_content_json
from app.config import settings
from app.database import SessionLocal
from app.models.ai_session import AiCheckpointOutbox, AiMessage
from app.models.ai_trace import AiTrace
from app.utils.time_utils import now_china

logger = logging.getLogger("uvicorn.error")


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 1)
    idx = (len(ordered) - 1) * p
    low = math.floor(idx)
    high = math.ceil(idx)
    if low == high:
        return round(ordered[low], 1)
    val = ordered[low] + (ordered[high] - ordered[low]) * (idx - low)
    return round(val, 1)


def _safe_preview(obj: Any, max_len: int = 160) -> str:
    try:
        text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    except Exception:
        text = str(obj)
    return text[:max_len]


class TraceCollector:
    """单次 Agent 请求生命周期内的遥测采集器。"""

    def __init__(
        self,
        *,
        user_id: int,
        endpoint: str,
        user_query: str = "",
        session_id: int | None = None,
        model_name: str | None = None,
    ):
        self.trace_id = uuid.uuid4().hex[:16]
        self.user_id = user_id
        self.session_id = session_id
        self.message_id: int | None = None
        self.endpoint = endpoint
        self.model_name = model_name or settings.LLM_MODEL
        self.user_query_preview = (user_query or "").strip()[:200]

        self.start_ts = time.perf_counter()
        self.ttft_ms: float | None = None
        self.llm_calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.total_tokens = 0

        self._active_tools: dict[str, dict[str, Any]] = {}
        self.tool_events: list[dict[str, Any]] = []
        self.rag_ms = 0.0
        self.rag_triggered = False
        self.rag_doc_count = 0
        self.rag_top_score: float | None = None
        self.guardrail_hits = 0
        self.tool_error_count = 0
        self.draft_type = "none"
        self.recommendations_count = 0

        self.status = "ok"
        self.error_message: str | None = None
        self._saved = False

    def on_event(self, event: dict[str, Any]) -> None:
        """消费 LangGraph astream_events(version='v2') 事件流，记录精确时间与 Token。"""
        etype = event.get("event", "")
        ename = str(event.get("name", ""))
        run_id = str(event.get("run_id", ""))

        if etype == "on_chat_model_stream":
            chunk = event.get("data", {}).get("chunk")
            text = getattr(chunk, "content", "")
            if isinstance(text, str) and text and self.ttft_ms is None:
                self.ttft_ms = round((time.perf_counter() - self.start_ts) * 1000, 1)
        elif etype == "on_chat_model_end":
            self.llm_calls += 1
            output_msg = event.get("data", {}).get("output")
            usage = getattr(output_msg, "usage_metadata", None)
            if isinstance(usage, dict):
                self.input_tokens += int(usage.get("input_tokens", 0) or 0)
                self.output_tokens += int(usage.get("output_tokens", 0) or 0)
                self.total_tokens += int(usage.get("total_tokens", 0) or 0)
        elif etype == "on_tool_start":
            tool_input = event.get("data", {}).get("input")
            self._active_tools[run_id] = {
                "name": ename,
                "start_ts": time.perf_counter(),
                "args_preview": _safe_preview(tool_input, 160),
            }
            if ename == "search_lab_policies":
                self.rag_triggered = True
        elif etype in ("on_tool_end", "on_tool_error"):
            started = self._active_tools.pop(run_id, None)
            dur_ms = (
                round((time.perf_counter() - started["start_ts"]) * 1000, 1)
                if started
                else 0.0
            )
            if ename == "search_lab_policies":
                self.rag_ms = round(self.rag_ms + dur_ms, 1)
            self.tool_events.append(
                {
                    "name": ename,
                    "duration_ms": dur_ms,
                    "status": "error" if etype == "on_tool_error" else "ok",
                    "has_error": etype == "on_tool_error",
                    "guardrail_blocked": False,
                    "args_preview": started["args_preview"] if started else "",
                }
            )

    def finalize_from_state(
        self,
        final_state: dict[str, Any] | None,
        result_data: dict[str, Any] | None = None,
    ) -> None:
        """从本轮最终图状态提取准确的工具报错、护栏命中、RAG 质量以及（非流式下的）Token 统计。"""
        if isinstance(result_data, dict):
            if result_data.get("reservationDraft"):
                self.draft_type = "reservation"
            elif result_data.get("cancellationDraft"):
                self.draft_type = "cancellation"
            recs = result_data.get("recommendations") or []
            self.recommendations_count = len(recs) if isinstance(recs, list) else 0

        if not isinstance(final_state, dict):
            return

        messages = final_state.get("messages") or []
        last_human_idx = -1
        for idx, m in enumerate(messages):
            if getattr(m, "type", None) == "human":
                last_human_idx = idx
        turn_msgs = messages[last_human_idx + 1 :]

        # 若为非流式 /chat（未经过 on_chat_model_end 事件），从本轮 AIMessage.usage_metadata 补齐统计
        if self.llm_calls == 0:
            for m in turn_msgs:
                if isinstance(m, AIMessage):
                    self.llm_calls += 1
                    usage = getattr(m, "usage_metadata", None)
                    if isinstance(usage, dict):
                        self.input_tokens += int(usage.get("input_tokens", 0) or 0)
                        self.output_tokens += int(usage.get("output_tokens", 0) or 0)
                        self.total_tokens += int(usage.get("total_tokens", 0) or 0)

        # 解析本轮所有 ToolMessage，精确统计错误、护栏拦截与 RAG 得分
        parsed_tools: list[dict[str, Any]] = []
        guardrail_hits = 0
        tool_errors = 0
        rag_docs = 0
        rag_scores: list[float] = []

        for m in turn_msgs:
            if not isinstance(m, ToolMessage):
                continue
            has_error = m.status == "error"
            parsed = parse_tool_content_json(m.content)
            if isinstance(parsed, dict) and "error" in parsed:
                has_error = True
            is_guardrail = isinstance(parsed, dict) and "尚未通过本轮查询核实" in str(
                parsed.get("error", "")
            )
            if is_guardrail:
                guardrail_hits += 1
            if has_error:
                tool_errors += 1

            if m.name == "search_lab_policies":
                self.rag_triggered = True
                if not has_error and isinstance(parsed, dict):
                    items = parsed.get("items") or []
                    rag_docs += len(items)
                    for it in items:
                        if isinstance(it, dict) and isinstance(
                            it.get("score"), (int, float)
                        ):
                            rag_scores.append(float(it["score"]))

            parsed_tools.append(
                {
                    "name": m.name,
                    "status": "error" if has_error else "ok",
                    "has_error": has_error,
                    "guardrail_blocked": is_guardrail,
                }
            )

        self.guardrail_hits = guardrail_hits
        self.tool_error_count = tool_errors
        self.rag_doc_count = rag_docs
        if rag_scores:
            self.rag_top_score = round(max(rag_scores), 4)

        # 以最终 ToolMessage 为权威基准对账工具轨迹，避免护栏提前拦截或并发乱序导致漏记
        if parsed_tools:
            stream_by_name: dict[str, list[dict[str, Any]]] = {}
            for ev in self.tool_events:
                stream_by_name.setdefault(str(ev.get("name", "")), []).append(ev)

            reconciled: list[dict[str, Any]] = []
            for pt in parsed_tools:
                matched_ev = None
                if not pt["guardrail_blocked"]:
                    bucket = stream_by_name.get(pt["name"])
                    if bucket:
                        matched_ev = bucket.pop(0)
                reconciled.append(
                    {
                        "name": pt["name"],
                        "duration_ms": matched_ev["duration_ms"] if matched_ev else 0.0,
                        "status": pt["status"],
                        "has_error": pt["has_error"],
                        "guardrail_blocked": pt["guardrail_blocked"],
                        "args_preview": matched_ev["args_preview"] if matched_ev else "",
                    }
                )
            self.tool_events = reconciled

    def mark_error(self, message: str) -> None:
        self.status = "error"
        self.error_message = (message or "unknown error")[:255]

    def mark_aborted(self) -> None:
        self.status = "aborted"
        self.error_message = "client_disconnected"

    def save(self) -> None:
        """持久化链路记录至 MySQL；采集异常仅打日志，绝不影响主流程。"""
        if self._saved:
            return
        self._saved = True
        total_ms = round((time.perf_counter() - self.start_ts) * 1000, 1)
        try:
            with SessionLocal() as db:
                record = AiTrace(
                    trace_id=self.trace_id,
                    user_id=self.user_id,
                    session_id=self.session_id,
                    message_id=self.message_id,
                    endpoint=self.endpoint,
                    model_name=self.model_name,
                    status=self.status,
                    error_message=self.error_message,
                    user_query_preview=self.user_query_preview,
                    total_ms=total_ms,
                    ttft_ms=self.ttft_ms,
                    llm_calls=self.llm_calls,
                    input_tokens=self.input_tokens,
                    output_tokens=self.output_tokens,
                    total_tokens=self.total_tokens,
                    tool_calls_count=len(self.tool_events),
                    tool_error_count=self.tool_error_count,
                    guardrail_hits=self.guardrail_hits,
                    rag_triggered=1 if self.rag_triggered else 0,
                    rag_ms=self.rag_ms,
                    rag_doc_count=self.rag_doc_count,
                    rag_top_score=self.rag_top_score,
                    draft_type=self.draft_type,
                    recommendations_count=self.recommendations_count,
                    tool_trace_json=json.dumps(self.tool_events, ensure_ascii=False),
                )
                db.add(record)
                db.commit()
        except Exception:
            logger.exception("保存 AI Trace 失败: trace_id=%s", self.trace_id)


def get_observability_summary(db: Session, days: int = 7) -> dict[str, Any]:
    """实时聚合近 N 天 Agent 运行可观测性指标与业务漏斗转化率。"""
    safe_days = max(1, min(int(days), 90))
    since = now_china() - timedelta(days=safe_days)

    traces = (
        db.query(AiTrace)
        .filter(AiTrace.create_time >= since)
        .order_by(AiTrace.id.desc())
        .all()
    )

    total = len(traces)
    ok_count = sum(1 for t in traces if t.status == "ok")
    err_count = sum(1 for t in traces if t.status == "error")
    aborted_count = sum(1 for t in traces if t.status == "aborted")

    total_ms_list = [float(t.total_ms) for t in traces if t.total_ms is not None]
    ttft_ms_list = [float(t.ttft_ms) for t in traces if t.ttft_ms is not None]
    sum_tokens = sum(t.total_tokens for t in traces)
    sum_llm_calls = sum(t.llm_calls for t in traces)
    total_tool_calls = sum(t.tool_calls_count for t in traces)
    total_tool_errors = sum(t.tool_error_count for t in traces)
    total_guardrail_hits = sum(t.guardrail_hits for t in traces)

    rag_traces = [t for t in traces if t.rag_triggered == 1]
    rag_scores = [
        float(t.rag_top_score) for t in rag_traces if t.rag_top_score is not None
    ]

    tool_stats: dict[str, dict[str, Any]] = {}
    for t in traces:
        if not t.tool_trace_json:
            continue
        try:
            events = json.loads(t.tool_trace_json)
        except ValueError:
            continue
        if not isinstance(events, list):
            continue
        for ev in events:
            if not isinstance(ev, dict):
                continue
            name = str(ev.get("name", "unknown"))
            bucket = tool_stats.setdefault(
                name, {"name": name, "count": 0, "error_count": 0, "total_ms": 0.0}
            )
            bucket["count"] += 1
            if ev.get("has_error"):
                bucket["error_count"] += 1
            bucket["total_ms"] += float(ev.get("duration_ms", 0.0) or 0.0)

    top_tools = sorted(
        [
            {
                "name": b["name"],
                "count": b["count"],
                "errorCount": b["error_count"],
                "avgMs": round(b["total_ms"] / b["count"], 1) if b["count"] else 0.0,
            }
            for b in tool_stats.values()
        ],
        key=lambda x: (-x["count"], x["name"]),
    )[:8]

    # 业务漏斗与 Outbox 健康度（直接从 MySQL 事实表聚合）
    draft_msgs = (
        db.query(AiMessage.draft_status)
        .filter(AiMessage.draft_status.is_not(None), AiMessage.create_time >= since)
        .all()
    )
    status_counts = {"pending": 0, "confirmed": 0, "cancelled": 0, "superseded": 0}
    for (st,) in draft_msgs:
        if st in status_counts:
            status_counts[st] += 1

    decided = status_counts["confirmed"] + status_counts["cancelled"]
    confirm_rate = (
        round(status_counts["confirmed"] / decided * 100, 1) if decided > 0 else None
    )
    dismiss_rate = (
        round(status_counts["cancelled"] / decided * 100, 1) if decided > 0 else None
    )

    outbox_total = (
        db.query(AiCheckpointOutbox)
        .filter(AiCheckpointOutbox.create_time >= since)
        .count()
    )
    outbox_pending = (
        db.query(AiCheckpointOutbox).filter(AiCheckpointOutbox.synced == 0).count()
    )

    return {
        "windowDays": safe_days,
        "requests": {
            "total": total,
            "ok": ok_count,
            "error": err_count,
            "aborted": aborted_count,
            "successRate": round(ok_count / total * 100, 1) if total > 0 else None,
        },
        "latency": {
            "avgTotalMs": (
                round(sum(total_ms_list) / len(total_ms_list), 1)
                if total_ms_list
                else None
            ),
            "p50TotalMs": _percentile(total_ms_list, 0.50),
            "p95TotalMs": _percentile(total_ms_list, 0.95),
            "avgTtftMs": (
                round(sum(ttft_ms_list) / len(ttft_ms_list), 1)
                if ttft_ms_list
                else None
            ),
            "p95TtftMs": _percentile(ttft_ms_list, 0.95),
        },
        "tokens": {
            "totalTokens": sum_tokens,
            "avgTokens": round(sum_tokens / total, 1) if total > 0 else 0.0,
            "avgLlmCalls": round(sum_llm_calls / total, 2) if total > 0 else 0.0,
        },
        "tools": {
            "totalCalls": total_tool_calls,
            "errorCount": total_tool_errors,
            "guardrailHits": total_guardrail_hits,
            "topTools": top_tools,
        },
        "rag": {
            "triggeredCount": len(rag_traces),
            "triggerRate": (
                round(len(rag_traces) / total * 100, 1) if total > 0 else 0.0
            ),
            "avgRagMs": (
                round(sum(t.rag_ms for t in rag_traces) / len(rag_traces), 1)
                if rag_traces
                else None
            ),
            "avgTopScore": (
                round(sum(rag_scores) / len(rag_scores), 4) if rag_scores else None
            ),
        },
        "funnel": {
            "draftsGenerated": sum(status_counts.values()),
            "draftsConfirmed": status_counts["confirmed"],
            "draftsCancelled": status_counts["cancelled"],
            "draftsSuperseded": status_counts["superseded"],
            "draftsPending": status_counts["pending"],
            "confirmRate": confirm_rate,
            "dismissRate": dismiss_rate,
        },
        "outbox": {
            "windowTotal": outbox_total,
            "pendingBacklog": outbox_pending,
        },
    }


def list_recent_traces(
    db: Session, *, limit: int = 20, status: str | None = None
) -> list[dict[str, Any]]:
    """查询近期 Agent 执行链路明细。"""
    safe_limit = max(1, min(int(limit), 100))
    query = db.query(AiTrace)
    if status and status.strip():
        query = query.filter(AiTrace.status == status.strip())
    rows = query.order_by(AiTrace.id.desc()).limit(safe_limit).all()

    result = []
    for r in rows:
        try:
            tool_trace = json.loads(r.tool_trace_json) if r.tool_trace_json else []
        except ValueError:
            tool_trace = []
        result.append(
            {
                "traceId": r.trace_id,
                "userId": r.user_id,
                "sessionId": r.session_id,
                "messageId": r.message_id,
                "endpoint": r.endpoint,
                "modelName": r.model_name,
                "status": r.status,
                "errorMessage": r.error_message,
                "queryPreview": r.user_query_preview,
                "totalMs": r.total_ms,
                "ttftMs": r.ttft_ms,
                "llmCalls": r.llm_calls,
                "inputTokens": r.input_tokens,
                "outputTokens": r.output_tokens,
                "totalTokens": r.total_tokens,
                "toolCallsCount": r.tool_calls_count,
                "toolErrorCount": r.tool_error_count,
                "guardrailHits": r.guardrail_hits,
                "ragTriggered": bool(r.rag_triggered),
                "ragMs": r.rag_ms,
                "ragDocCount": r.rag_doc_count,
                "ragTopScore": r.rag_top_score,
                "draftType": r.draft_type,
                "recommendationsCount": r.recommendations_count,
                "toolTrace": tool_trace,
                "createTime": r.create_time.isoformat() if r.create_time else None,
            }
        )
    return result
