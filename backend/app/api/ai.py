"""AI 助手 FastAPI 路由层：对话流式接口、多会话 CRUD、权威草稿确认与 Outbox 记忆补偿。"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from langchain_core.messages import AIMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.errors import GraphRecursionError
from openai import APIError, AuthenticationError
from sqlalchemy.orm import Session, joinedload

from app.ai import agent as agent_mod
from app.ai.agent import (
    AI_TOOLS,
    LOCAL_ONLY_TOOLS,
    build_agent_graph,
    build_chat_result,
    build_pruned_messages,
    close_checkpointer,
    get_persistent_graph,
    graph,
    init_checkpointer,
)
from app.ai.prompts import SYSTEM_PROMPT, TOOLS_LABELS
from app.common.exception import BusinessException
from app.common.response import Response
from app.config import settings
from app.database import SessionLocal, get_db
from app.dependencies.auth import get_current_admin, get_current_user
from app.models.ai_session import AiCheckpointOutbox, AiMessage, AiSession
from app.models.reservation import Reservation, ReservationIdempotency
from app.models.user import User
from app.schemas.ai import (
    ChatRequest,
    CreateSessionRequest,
    RenameSessionRequest,
    SelectRecommendationRequest,
    UpdateUserMemoryRequest,
)
from app.services.ai_memory_service import (
    clear_user_memory,
    get_user_memory,
    learn_from_confirmed_reservation_isolated,
    update_user_memory,
)
from app.services.ai_observability import (
    TraceCollector,
    get_observability_summary,
    list_recent_traces,
)
from app.services.reservation_service import validate_reservation_rules
from app.utils.time_utils import now_china

logger = logging.getLogger("uvicorn.error")
router = APIRouter(prefix="/api/ai", tags=["AI助手"])

RESERVATION_STATUS_NAMES = {
    0: "待审核",
    1: "已通过",
    2: "已拒绝",
    3: "已取消",
}

_session_locks: dict[int, asyncio.Lock] = {}


def __getattr__(name: str):
    """保持对外部测试脚本访问 ai_mod._pg_pool / _persistent_graph 的向后兼容。"""
    if name in ("_pg_pool", "_persistent_graph"):
        return getattr(agent_mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def encode_sse(payload: dict) -> str:
    json_text = json.dumps(payload, ensure_ascii=False)
    return f"data:{json_text}\n\n"


def _get_session_lock(session_id: int) -> asyncio.Lock:
    lock = _session_locks.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _session_locks[session_id] = lock
    return lock


def _parse_json_field(raw: str | None, default):
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _get_user_session_or_404(db: Session, session_id: int, user_id: int) -> AiSession:
    """核心权限隔离：只能查到属于当前登录用户本人的会话。"""
    session = (
        db.query(AiSession)
        .filter(AiSession.id == session_id, AiSession.user_id == user_id)
        .first()
    )
    if session is None:
        raise BusinessException(code=404, message="会话不存在或无权访问")
    return session


def _serialize_session(s: AiSession) -> dict:
    return {
        "id": s.id,
        "title": s.title,
        "createTime": s.create_time.isoformat() if s.create_time else None,
        "updateTime": s.update_time.isoformat() if s.update_time else None,
    }


def _serialize_message(m: AiMessage) -> dict:
    return {
        "id": m.id,
        "role": m.role,
        "content": m.content,
        "sources": _parse_json_field(m.sources_json, []),
        "toolSteps": _parse_json_field(m.tool_steps_json, []),
        "reservationDraft": _parse_json_field(m.reservation_draft_json, None),
        "cancellationDraft": _parse_json_field(m.cancellation_draft_json, None),
        "recommendations": _parse_json_field(m.recommendations_json, []),
        "draftStatus": m.draft_status,
        "createTime": m.create_time.isoformat() if m.create_time else None,
    }


def _prepare_chat_execution(data: ChatRequest, user_id: int):
    """解析请求并决定走「持久化会话模式」还是「旧版无状态兼容模式」。"""
    use_persistent = data.session_id is not None or data.message is not None

    if not use_persistent:
        if not data.messages:
            raise BusinessException(code=400, message="请提供消息内容")
        if data.messages[-1].role != "user":
            raise BusinessException(code=400, message="最后一条消息必须是用户提问")
        history = []
        for m in data.messages:
            text = m.content.strip()
            if not text:
                raise BusinessException(code=400, message="消息内容不能为空")
            history.append({"role": m.role, "content": text})
        return (
            graph,
            {"messages": history, "user_id": user_id},
            {"recursion_limit": 24},
            None,
            None,
        )

    if data.message is not None:
        user_text = data.message.strip()
    elif data.messages and data.messages[-1].role == "user":
        user_text = data.messages[-1].content.strip()
    else:
        raise BusinessException(code=400, message="请提供本轮用户消息")

    if not user_text:
        raise BusinessException(code=400, message="消息内容不能为空")

    with SessionLocal() as db:
        if data.session_id is not None:
            session = _get_user_session_or_404(db, data.session_id, user_id)
            if session.title == "新对话":
                session.title = user_text[:30]
        else:
            session = AiSession(
                user_id=user_id,
                thread_id=f"u{user_id}_{uuid.uuid4().hex[:12]}",
                title=user_text[:30],
            )
            db.add(session)
            db.flush()

        db.add(AiMessage(session_id=session.id, role="user", content=user_text))
        db.commit()
        session_id = session.id
        session_title = session.title
        thread_id = session.thread_id

    return (
        get_persistent_graph(),
        {"messages": [{"role": "user", "content": user_text}], "user_id": user_id},
        {"configurable": {"thread_id": thread_id}, "recursion_limit": 24},
        session_id,
        session_title,
    )


def _supersede_pending_drafts(db: Session, session_id: int) -> None:
    """当同一会话产生新的待确认草稿时，将旧的未确认草稿标记为 superseded，防止误确认过期卡片。"""
    db.query(AiMessage).filter(
        AiMessage.session_id == session_id,
        AiMessage.draft_status == "pending",
    ).update({"draft_status": "superseded"}, synchronize_session=False)


def _save_assistant_message(session_id: int, result_data: dict) -> int:
    """将本轮 AI 回复、来源、工具步骤与草稿卡片存入 MySQL。"""
    has_draft = bool(
        result_data.get("reservationDraft") or result_data.get("cancellationDraft")
    )
    with SessionLocal() as db:
        if has_draft:
            _supersede_pending_drafts(db, session_id)
        msg = AiMessage(
            session_id=session_id,
            role="assistant",
            content=result_data["content"],
            sources_json=json.dumps(result_data.get("sources", []), ensure_ascii=False),
            tool_steps_json=json.dumps(
                result_data.get("toolSteps", []), ensure_ascii=False
            ),
            reservation_draft_json=(
                json.dumps(result_data["reservationDraft"], ensure_ascii=False)
                if result_data.get("reservationDraft")
                else None
            ),
            cancellation_draft_json=(
                json.dumps(result_data["cancellationDraft"], ensure_ascii=False)
                if result_data.get("cancellationDraft")
                else None
            ),
            recommendations_json=(
                json.dumps(result_data["recommendations"], ensure_ascii=False)
                if result_data.get("recommendations")
                else None
            ),
            draft_status="pending" if has_draft else None,
        )
        db.add(msg)
        session = db.get(AiSession, session_id)
        if session is not None:
            session.update_time = now_china()
        db.commit()
        db.refresh(msg)
        return msg.id


def _format_reservation_receipt(
    reservation: Reservation,
    lab_name: str,
    equipment_name: str | None,
    *,
    action: str = "create",
) -> str:
    """由后端依据真实数据库记录生成权威业务回执，绝不信任客户端拼接。"""
    status_name = RESERVATION_STATUS_NAMES.get(reservation.status, "未知状态")
    if action == "cancel":
        header = f"预约编号：{reservation.id} 已取消。"
    elif reservation.status == 0:
        header = f"预约提交成功，预约编号：{reservation.id}。"
    else:
        header = f"预约编号：{reservation.id} 已提交，当前最新状态为：{status_name}。"

    lines = [header, f"实验室：{lab_name}"]
    if equipment_name:
        lines.append(f"设备：{equipment_name}")
    lines.extend(
        [
            f"日期：{reservation.date}",
            f"时段：{reservation.start_time} 至 {reservation.end_time}",
            f"状态：{status_name}。可以到“我的预约”中查看。",
        ]
    )
    return "\n".join(lines)


async def sync_pending_outbox_for_session(session_id: int) -> dict:
    """将 MySQL 事务发件箱（Outbox）中未同步的权威回执按序补写到 LangGraph Checkpointer。
    每条记录使用稳定消息 ID `outbox_{id}`，配合 LangGraph add_messages 幂等去重，防止重试产生重复记忆。
    """
    with SessionLocal() as db:
        pending_rows = (
            db.query(AiCheckpointOutbox)
            .filter(
                AiCheckpointOutbox.session_id == session_id,
                AiCheckpointOutbox.synced == 0,
            )
            .order_by(AiCheckpointOutbox.id.asc())
            .all()
        )
        items = [
            (row.id, row.thread_id, row.content, row.state_patch_json)
            for row in pending_rows
        ]

    if not items:
        return {"synced": 0, "pending": 0, "pending_contents": [], "pending_items": []}

    p_graph = agent_mod._persistent_graph
    if p_graph is None:
        return {
            "synced": 0,
            "pending": len(items),
            "pending_contents": [c for _, _, c, _ in items],
            "pending_items": [
                {"id": f"outbox_{oid}", "content": c} for oid, _, c, _ in items
            ],
        }

    synced_count = 0
    for idx, (outbox_id, thread_id, content, state_patch_json) in enumerate(items):
        update_values: dict = {
            "messages": [AIMessage(id=f"outbox_{outbox_id}", content=content)]
        }
        state_patch = _parse_json_field(state_patch_json, None)
        if isinstance(state_patch, dict):
            update_values.update(state_patch)
        try:
            await p_graph.aupdate_state(
                {"configurable": {"thread_id": thread_id}},
                update_values,
            )
        except Exception:
            logger.exception(
                "Outbox 同步 Checkpointer 失败，待后续自动补偿: outbox_id=%s, thread_id=%s",
                outbox_id,
                thread_id,
            )
            remaining_rows = items[idx:]
            return {
                "synced": synced_count,
                "pending": len(remaining_rows),
                "pending_contents": [c for _, _, c, _ in remaining_rows],
                "pending_items": [
                    {"id": f"outbox_{oid}", "content": c}
                    for oid, _, c, _ in remaining_rows
                ],
            }

        with SessionLocal() as db:
            row = db.get(AiCheckpointOutbox, outbox_id)
            if row is not None and row.synced == 0:
                row.synced = 1
                db.commit()
        synced_count += 1

    return {"synced": synced_count, "pending": 0, "pending_contents": [], "pending_items": []}


async def run_outbox_sync_loop(interval_seconds: int = 60):
    """后台定时补偿任务：周期扫描全部未同步的 Outbox 记录，保证用户离开会话后也能最终一致。"""
    while True:
        try:
            if agent_mod._persistent_graph is not None:
                with SessionLocal() as db:
                    rows = (
                        db.query(AiCheckpointOutbox.session_id)
                        .filter(AiCheckpointOutbox.synced == 0)
                        .distinct()
                        .all()
                    )
                    session_ids = [r[0] for r in rows]

                for sid in session_ids:
                    lock = _get_session_lock(sid)
                    if lock.locked():
                        continue
                    async with lock:
                        await sync_pending_outbox_for_session(sid)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("后台 Outbox 定时补偿任务异常")

        await asyncio.sleep(interval_seconds)


def _build_confirmed_response_from_outbox(
    db: Session,
    outbox: AiCheckpointOutbox | None,
    *,
    idempotent: bool,
    sync_res: dict,
) -> dict:
    """构造确认接口返回数据；若关联预约存在，实时读取最新真实状态返回。"""
    reservation_info = None
    receipt = outbox.content if outbox else "该草稿已确认提交。"

    if outbox and outbox.reservation_id is not None:
        res = (
            db.query(Reservation)
            .options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
            .filter(Reservation.id == outbox.reservation_id)
            .first()
        )
        if res is not None:
            status_name = RESERVATION_STATUS_NAMES.get(res.status, "未知状态")
            reservation_info = {
                "id": res.id,
                "status": res.status,
                "statusName": status_name,
                "date": res.date,
                "startTime": res.start_time,
                "endTime": res.end_time,
            }
            if idempotent:
                lab_name = res.lab.name if res.lab else "未知实验室"
                eq_name = res.equipment.name if res.equipment else None
                receipt = _format_reservation_receipt(
                    res,
                    lab_name,
                    eq_name,
                    action=(
                        "cancel"
                        if res.status == 3 and "已取消" in outbox.content
                        else "create"
                    ),
                )

    return {
        "draftStatus": "confirmed",
        "idempotent": idempotent,
        "receipt": receipt,
        "receiptMessageId": outbox.receipt_message_id if outbox else None,
        "reservation": reservation_info,
        "checkpointSynced": sync_res["pending"] == 0,
    }


def _hydrate_pending_draft_from_db(session_id: int, graph_input: dict) -> None:
    """以 MySQL 最新 pending 草稿为准同步本轮工作记忆，确保极端故障下也不会出现过期草稿或草稿失忆。"""
    with SessionLocal() as db:
        pending_msg = (
            db.query(AiMessage)
            .filter(
                AiMessage.session_id == session_id,
                AiMessage.draft_status == "pending",
            )
            .order_by(AiMessage.id.desc())
            .first()
        )
        if pending_msg is None:
            graph_input["active_draft"] = None
            return
        res_draft = _parse_json_field(pending_msg.reservation_draft_json, None)
        can_draft = _parse_json_field(pending_msg.cancellation_draft_json, None)
        if isinstance(res_draft, dict):
            graph_input["active_draft"] = {"draft_type": "reservation", **res_draft}
            graph_input["active_task"] = {
                "type": "reservation_booking",
                "stage": "draft_pending",
                "draft_message_id": pending_msg.id,
            }
        elif isinstance(can_draft, dict):
            graph_input["active_draft"] = {"draft_type": "cancellation", **can_draft}
            graph_input["active_task"] = {
                "type": "reservation_cancellation",
                "stage": "draft_pending",
                "draft_message_id": pending_msg.id,
            }


def _load_user_memory_for_chat(user_id: int) -> dict | None:
    try:
        with SessionLocal() as db:
            return get_user_memory(db, user_id)
    except Exception:
        logger.exception("加载用户长期偏好失败: user_id=%s", user_id)
        return None


@router.post("/chat")
async def chat(data: ChatRequest, current_user: User = Depends(get_current_user)):
    if not settings.LLM_API_KEY.strip():
        raise BusinessException(code=503, message="AI服务尚未配置")

    lock = _get_session_lock(data.session_id) if data.session_id is not None else None
    if lock is not None and lock.locked():
        raise BusinessException(code=409, message="当前会话正在生成回答，请稍后再试")

    target_graph, graph_input, graph_config, session_id, session_title = (
        _prepare_chat_execution(data, current_user.id)
    )
    if lock is None and session_id is not None:
        lock = _get_session_lock(session_id)

    last_user_msg = (
        graph_input["messages"][-1]["content"]
        if graph_input.get("messages")
        else ""
    )
    collector = TraceCollector(
        user_id=current_user.id,
        endpoint="chat",
        user_query=str(last_user_msg),
        session_id=session_id,
    )

    async def _run():
        graph_input["user_memory"] = _load_user_memory_for_chat(current_user.id)
        if session_id is not None:
            sync_res = await sync_pending_outbox_for_session(session_id)
            graph_input["outbox_notices"] = sync_res["pending_items"]
            _hydrate_pending_draft_from_db(session_id, graph_input)
        else:
            graph_input["outbox_notices"] = []
        try:
            result = await target_graph.ainvoke(graph_input, config=graph_config)
            result_data = build_chat_result(result)
            collector.finalize_from_state(result, result_data)
            if session_id is not None:
                message_id = _save_assistant_message(session_id, result_data)
                collector.message_id = message_id
                result_data["sessionId"] = session_id
                result_data["sessionTitle"] = session_title
                result_data["messageId"] = message_id
            result_data["traceId"] = collector.trace_id
            return result_data
        except GraphRecursionError:
            collector.mark_error("GraphRecursionError")
            raise BusinessException(
                code=503, message="本次查询步骤过多，请缩小查询范围后重试"
            )
        except AuthenticationError:
            collector.mark_error("AuthenticationError")
            raise BusinessException(code=503, message="AI服务认证失败，请检查模型密钥")
        except APIError as exc:
            collector.mark_error(f"APIError: {exc}")
            raise BusinessException(code=502, message="AI服务暂不可用，请稍后再试")
        except BusinessException as exc:
            collector.mark_error(exc.message)
            raise
        except Exception as exc:
            collector.mark_error(f"{type(exc).__name__}: {exc}")
            raise

    try:
        if lock is not None:
            async with lock:
                result_data = await _run()
        else:
            result_data = await _run()
    finally:
        collector.save()

    return Response.success(data=result_data)


@router.post("/chat/stream")
async def chat_stream(
    data: ChatRequest, current_user: User = Depends(get_current_user)
):
    user_id = current_user.id

    async def generate_events():
        lock = None
        acquired = False
        collector: TraceCollector | None = None
        try:
            if not settings.LLM_API_KEY.strip():
                raise BusinessException(code=503, message="AI服务尚未配置")

            if data.session_id is not None:
                lock = _get_session_lock(data.session_id)
                if lock.locked():
                    raise BusinessException(
                        code=409, message="当前会话正在生成回答，请等待本轮完成后再发送"
                    )
                await lock.acquire()
                acquired = True

            target_graph, graph_input, graph_config, session_id, session_title = (
                _prepare_chat_execution(data, user_id)
            )
            if lock is None and session_id is not None:
                lock = _get_session_lock(session_id)
                await lock.acquire()
                acquired = True

            last_user_msg = (
                graph_input["messages"][-1]["content"]
                if graph_input.get("messages")
                else ""
            )
            collector = TraceCollector(
                user_id=user_id,
                endpoint="chat_stream",
                user_query=str(last_user_msg),
                session_id=session_id,
            )

            graph_input["user_memory"] = _load_user_memory_for_chat(user_id)
            if session_id is not None:
                sync_res = await sync_pending_outbox_for_session(session_id)
                graph_input["outbox_notices"] = sync_res["pending_items"]
                _hydrate_pending_draft_from_db(session_id, graph_input)
            else:
                graph_input["outbox_notices"] = []

            yield encode_sse({"type": "status", "message": "正在处理..."})
            has_text = False
            final_state = None
            async for event in target_graph.astream_events(
                graph_input,
                config=graph_config,
                version="v2",
            ):
                collector.on_event(event)
                if event["event"] == "on_chat_model_stream":
                    chunk = event["data"]["chunk"]
                    text = chunk.content
                    if isinstance(text, str) and text:
                        has_text = True
                        yield encode_sse({"type": "token", "content": text})
                elif event["event"] == "on_tool_start":
                    label = TOOLS_LABELS.get(event["name"], event["name"])
                    yield encode_sse(
                        {
                            "type": "tool_start",
                            "id": event["run_id"],
                            "label": label,
                            "message": f"正在{label}...",
                        }
                    )
                elif event["event"] == "on_tool_end":
                    label = TOOLS_LABELS.get(event["name"], event["name"])
                    yield encode_sse(
                        {
                            "type": "tool_end",
                            "id": event["run_id"],
                            "label": label,
                            "message": f"{label}已返回",
                        }
                    )
                elif event["event"] == "on_tool_error":
                    label = TOOLS_LABELS.get(event["name"], event["name"])
                    yield encode_sse(
                        {
                            "type": "tool_end",
                            "id": event["run_id"],
                            "label": label,
                            "message": f"{label}执行异常",
                        }
                    )
                elif event["event"] == "on_chain_end" and not event.get("parent_ids"):
                    final_state = event["data"]["output"]

            if not has_text:
                raise BusinessException(code=502, message="AI未返回有效回答")
            if not isinstance(final_state, dict):
                raise BusinessException(code=502, message="未取得完整的图运行结果")

            result_data = build_chat_result(final_state)
            collector.finalize_from_state(final_state, result_data)
            done_payload = {
                "type": "done",
                "traceId": collector.trace_id,
                "content": result_data["content"],
                "sources": result_data["sources"],
                "toolSteps": result_data["toolSteps"],
                "reservationDraft": result_data["reservationDraft"],
                "cancellationDraft": result_data["cancellationDraft"],
                "recommendations": result_data.get("recommendations", []),
            }
            if session_id is not None:
                message_id = _save_assistant_message(session_id, result_data)
                collector.message_id = message_id
                done_payload["sessionId"] = session_id
                done_payload["sessionTitle"] = session_title
                done_payload["messageId"] = message_id

            yield encode_sse(done_payload)
        except asyncio.CancelledError:
            if collector is not None:
                collector.mark_aborted()
            raise
        except BusinessException as error:
            if collector is not None:
                collector.mark_error(error.message)
            yield encode_sse({"type": "error", "message": error.message})
        except GraphRecursionError:
            if collector is not None:
                collector.mark_error("GraphRecursionError")
            yield encode_sse(
                {
                    "type": "error",
                    "message": "本次查询步骤过多，请缩小查询范围后重试",
                }
            )
        except Exception as exc:
            logger.exception("AI流式对话失败")
            if collector is not None:
                collector.mark_error(f"{type(exc).__name__}: {exc}")
            yield encode_sse(
                {
                    "type": "error",
                    "message": "AI服务暂不可用，请稍后重试",
                }
            )
        finally:
            if collector is not None:
                collector.save()
            if acquired and lock is not None:
                lock.release()

    return StreamingResponse(
        generate_events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/sessions")
def create_ai_session(
    data: CreateSessionRequest | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """新建一个 AI 对话会话。"""
    title = (data.title.strip() if data and data.title else "") or "新对话"
    thread_id = f"u{current_user.id}_{uuid.uuid4().hex[:12]}"
    session = AiSession(
        user_id=current_user.id,
        thread_id=thread_id,
        title=title[:100],
    )
    db.add(session)
    db.commit()
    db.refresh(session)
    return Response.success(data=_serialize_session(session))


@router.get("/sessions")
def list_ai_sessions(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """获取当前登录用户的历史会话列表。"""
    sessions = (
        db.query(AiSession)
        .filter(AiSession.user_id == current_user.id)
        .order_by(AiSession.update_time.desc(), AiSession.id.desc())
        .limit(50)
        .all()
    )
    return Response.success(data=[_serialize_session(s) for s in sessions])


@router.get("/sessions/{session_id}/messages")
def get_ai_session_messages(
    session_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """获取指定会话下的全部气泡消息。"""
    session = _get_user_session_or_404(db, session_id, current_user.id)
    messages = (
        db.query(AiMessage)
        .filter(AiMessage.session_id == session.id)
        .order_by(AiMessage.id.asc())
        .all()
    )
    return Response.success(
        data={
            "session": _serialize_session(session),
            "messages": [_serialize_message(m) for m in messages],
        }
    )


@router.put("/sessions/{session_id}")
def rename_ai_session(
    session_id: int,
    data: RenameSessionRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """重命名当前用户的会话标题。"""
    session = _get_user_session_or_404(db, session_id, current_user.id)
    title = data.title.strip()
    if not title:
        raise BusinessException(code=400, message="会话标题不能为空")
    session.title = title[:100]
    db.commit()
    db.refresh(session)
    return Response.success(data=_serialize_session(session))


def _resolve_message_session_id_or_404(
    db: Session, message_id: int, user_id: int
) -> int:
    """无锁预查询草稿所属 session_id 并校验归属，确保先获取会话锁再加数据库行锁（防死锁）。"""
    row = db.query(AiMessage.session_id).filter(AiMessage.id == message_id).first()
    if row is None:
        raise BusinessException(code=404, message="消息不存在")
    session = _get_user_session_or_404(db, row[0], user_id)
    session_id = session.id
    db.rollback()
    return session_id


@router.delete("/sessions/{session_id}")
async def delete_ai_session(
    session_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """删除当前用户的会话（统一走会话锁，同时清理 MySQL 消息与 PostgreSQL Checkpointer 存档）。"""
    _get_user_session_or_404(db, session_id, current_user.id)
    db.rollback()

    lock = _get_session_lock(session_id)
    if lock.locked():
        raise BusinessException(
            code=409, message="当前会话正在生成回答，请等待本轮完成后再删除"
        )

    async with lock:
        session = _get_user_session_or_404(db, session_id, current_user.id)
        thread_id = session.thread_id
        db.delete(session)
        db.commit()

        pg_pool = agent_mod.get_pg_pool()
        if pg_pool is not None:
            try:
                saver = AsyncPostgresSaver(pg_pool)
                await saver.adelete_thread(thread_id)
            except Exception:
                logger.exception(
                    "清理 PostgreSQL checkpoint 失败: thread_id=%s", thread_id
                )

    return Response.success(message="会话已删除")


@router.post("/messages/{message_id}/confirm-draft")
async def confirm_draft(
    message_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """权威草稿确认接口：先持会话锁再开行锁事务，单事务完成状态机流转、业务执行、回执与 Outbox 落盘，随后同步 Checkpointer。"""
    session_id = _resolve_message_session_id_or_404(db, message_id, current_user.id)
    lock = _get_session_lock(session_id)
    if lock.locked():
        raise BusinessException(
            code=409, message="当前会话正在生成回答，请等待本轮完成后再确认"
        )

    async with lock:
        msg = (
            db.query(AiMessage)
            .filter(AiMessage.id == message_id)
            .with_for_update()
            .first()
        )
        if msg is None:
            raise BusinessException(code=404, message="消息不存在")

        session = _get_user_session_or_404(db, msg.session_id, current_user.id)
        res_draft = _parse_json_field(msg.reservation_draft_json, None)
        can_draft = _parse_json_field(msg.cancellation_draft_json, None)
        if (res_draft is None and can_draft is None) or msg.draft_status is None:
            raise BusinessException(code=400, message="该消息不包含待确认草稿")

        if msg.draft_status == "cancelled":
            raise BusinessException(code=400, message="该草稿已放弃，不能再次确认")
        if msg.draft_status == "superseded":
            raise BusinessException(
                code=400, message="该草稿已被更新后的新方案替代，请确认最新的预约卡片"
            )

        if msg.draft_status == "confirmed":
            db.commit()
            sync_res = await sync_pending_outbox_for_session(session_id)
            with SessionLocal() as read_db:
                outbox_fresh = (
                    read_db.query(AiCheckpointOutbox)
                    .filter(AiCheckpointOutbox.source_message_id == message_id)
                    .first()
                )
                payload = _build_confirmed_response_from_outbox(
                    read_db, outbox_fresh, idempotent=True, sync_res=sync_res
                )
            return Response.success(message="操作已确认（幂等返回）", data=payload)

        # 二次核实：若同一会话存在更新的 pending 草稿（如旧数据遗留），自动将当前旧草稿置为 superseded 并拦截
        newer_pending = (
            db.query(AiMessage.id)
            .filter(
                AiMessage.session_id == session.id,
                AiMessage.draft_status == "pending",
                AiMessage.id > msg.id,
            )
            .first()
        )
        if newer_pending is not None:
            msg.draft_status = "superseded"
            db.commit()
            raise BusinessException(
                code=400, message="该草稿已被更新后的新方案替代，请确认最新的预约卡片"
            )

        learn_payload: dict | None = None
        if res_draft is not None:
            idem_key = f"ai_msg_{msg.id}"
            existing_idem = (
                db.query(ReservationIdempotency)
                .filter(
                    ReservationIdempotency.idempotency_key == idem_key,
                    ReservationIdempotency.user_id == current_user.id,
                )
                .first()
            )
            if existing_idem is not None:
                reservation = (
                    db.query(Reservation)
                    .options(
                        joinedload(Reservation.lab), joinedload(Reservation.equipment)
                    )
                    .filter(Reservation.id == existing_idem.reservation_id)
                    .first()
                )
                if reservation is None:
                    raise BusinessException(code=404, message="原预约记录不存在")
                lab_name = (
                    reservation.lab.name
                    if reservation.lab
                    else res_draft.get("lab_name", "")
                )
                eq_name = (
                    reservation.equipment.name
                    if reservation.equipment
                    else res_draft.get("equipment_name")
                )
            else:
                checked = validate_reservation_rules(
                    db,
                    lab_id=int(res_draft["lab_id"]),
                    equipment_id=res_draft.get("equipment_id"),
                    reservation_date=str(res_draft["date"]),
                    start_time_str=str(res_draft["start_time"]),
                    end_time_str=str(res_draft["end_time"]),
                    remark=res_draft.get("remark", ""),
                    min_capacity=res_draft.get("min_capacity"),
                    for_update=True,
                )
                reservation = Reservation(
                    user_id=current_user.id,
                    lab_id=checked["lab"].id,
                    equipment_id=res_draft.get("equipment_id"),
                    date=checked["date"],
                    start_time=checked["start_time"],
                    end_time=checked["end_time"],
                    remark=checked["remark"],
                    status=0,
                )
                db.add(reservation)
                db.flush()
                db.add(
                    ReservationIdempotency(
                        idempotency_key=idem_key,
                        user_id=current_user.id,
                        reservation_id=reservation.id,
                    )
                )
                lab_name = checked["lab"].name
                eq_name = checked["equipment"].name if checked["equipment"] else None

            receipt = _format_reservation_receipt(
                reservation, lab_name, eq_name, action="create"
            )
            learn_payload = {
                "user_id": current_user.id,
                "lab_name": lab_name,
                "equipment_name": eq_name,
                "start_time": reservation.start_time,
                "end_time": reservation.end_time,
                "remark": reservation.remark,
            }
            success_msg = "预约提交成功，请等待审核"
        else:
            target_res_id = int(can_draft["reservation_id"])
            reservation = (
                db.query(Reservation)
                .options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
                .filter(
                    Reservation.id == target_res_id,
                    Reservation.user_id == current_user.id,
                )
                .with_for_update()
                .first()
            )
            if reservation is None:
                raise BusinessException(code=404, message="未找到属于当前用户的该预约")
            if reservation.status not in (0, 1):
                raise BusinessException(
                    code=400, message="只有待审核、已通过的预约可以取消"
                )

            reservation.status = 3
            lab_name = (
                reservation.lab.name
                if reservation.lab
                else can_draft.get("lab_name", "")
            )
            eq_name = (
                reservation.equipment.name
                if reservation.equipment
                else can_draft.get("equipment_name")
            )
            receipt = _format_reservation_receipt(
                reservation, lab_name, eq_name, action="cancel"
            )
            success_msg = "预约已取消"

        msg.draft_status = "confirmed"
        receipt_msg = AiMessage(
            session_id=session.id,
            role="assistant",
            content=receipt,
        )
        db.add(receipt_msg)
        db.flush()

        completed_state_patch = {
            "active_draft": None,
            "active_task": {
                "type": (
                    "reservation_booking"
                    if res_draft is not None
                    else "reservation_cancellation"
                ),
                "stage": "completed",
                "reservation_id": reservation.id,
            },
        }
        db.add(
            AiCheckpointOutbox(
                session_id=session.id,
                source_message_id=msg.id,
                thread_id=session.thread_id,
                reservation_id=reservation.id,
                receipt_message_id=receipt_msg.id,
                content=receipt,
                state_patch_json=json.dumps(completed_state_patch, ensure_ascii=False),
                synced=0,
            )
        )
        session.update_time = now_china()
        db.commit()

        # 长期记忆学习与预约核心事务解耦：独立事务静默执行，绝不拖垮已提交预约
        if learn_payload is not None:
            learn_from_confirmed_reservation_isolated(**learn_payload)

        sync_res = await sync_pending_outbox_for_session(session_id)
        with SessionLocal() as read_db:
            outbox_fresh = (
                read_db.query(AiCheckpointOutbox)
                .filter(AiCheckpointOutbox.source_message_id == message_id)
                .first()
            )
            payload = _build_confirmed_response_from_outbox(
                read_db, outbox_fresh, idempotent=False, sync_res=sync_res
            )

        return Response.success(message=success_msg, data=payload)


@router.post("/messages/{message_id}/dismiss-draft")
async def dismiss_draft(
    message_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """权威草稿放弃接口：统一持会话锁 + 严格单向状态机（仅 pending -> cancelled），幂等防重并走 Outbox 同步。"""
    session_id = _resolve_message_session_id_or_404(db, message_id, current_user.id)
    lock = _get_session_lock(session_id)
    if lock.locked():
        raise BusinessException(
            code=409, message="当前会话正在生成回答，请等待本轮完成后再操作"
        )

    async with lock:
        msg = (
            db.query(AiMessage)
            .filter(AiMessage.id == message_id)
            .with_for_update()
            .first()
        )
        if msg is None:
            raise BusinessException(code=404, message="消息不存在")

        session = _get_user_session_or_404(db, msg.session_id, current_user.id)
        res_draft = _parse_json_field(msg.reservation_draft_json, None)
        can_draft = _parse_json_field(msg.cancellation_draft_json, None)
        if (res_draft is None and can_draft is None) or msg.draft_status is None:
            raise BusinessException(code=400, message="该消息不包含待确认草稿")

        if msg.draft_status == "confirmed":
            raise BusinessException(code=400, message="已确认的草稿不能改为已放弃")
        if msg.draft_status == "superseded":
            raise BusinessException(
                code=400, message="该草稿已被更新后的新方案替代，无需重复放弃"
            )

        if msg.draft_status == "cancelled":
            db.commit()
            sync_res = await sync_pending_outbox_for_session(session_id)
            return Response.success(
                message="草稿已放弃（幂等返回）",
                data={
                    "draftStatus": "cancelled",
                    "idempotent": True,
                    "checkpointSynced": sync_res["pending"] == 0,
                },
            )

        msg.draft_status = "cancelled"
        dismissed_state_patch = {
            "active_draft": None,
            "active_task": {"type": "idle", "stage": "dismissed"},
        }
        db.add(
            AiCheckpointOutbox(
                session_id=session.id,
                source_message_id=msg.id,
                thread_id=session.thread_id,
                reservation_id=None,
                receipt_message_id=None,
                content="用户已放弃本次待确认操作卡片，未执行提交。",
                state_patch_json=json.dumps(dismissed_state_patch, ensure_ascii=False),
                synced=0,
            )
        )
        session.update_time = now_china()
        db.commit()

        # 长期记忆学习与预约核心事务解耦：独立事务静默执行，绝不拖垮已提交预约
        if learn_payload is not None:
            learn_from_confirmed_reservation_isolated(**learn_payload)

        sync_res = await sync_pending_outbox_for_session(session_id)
        return Response.success(
            message="草稿已放弃",
            data={
                "draftStatus": "cancelled",
                "idempotent": False,
                "checkpointSynced": sync_res["pending"] == 0,
            },
        )


@router.post("/messages/{message_id}/select-recommendation")
async def select_recommendation(
    message_id: int,
    data: SelectRecommendationRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """用户一键选择结构化推荐卡片：持会话锁实时复核资源可用性，并直接生成权威待确认草稿（零模型开销）。"""
    session_id = _resolve_message_session_id_or_404(db, message_id, current_user.id)
    lock = _get_session_lock(session_id)
    if lock.locked():
        raise BusinessException(
            code=409, message="当前会话正在生成回答，请等待本轮完成后再选择方案"
        )

    async with lock:
        msg = db.query(AiMessage).filter(AiMessage.id == message_id).first()
        if msg is None:
            raise BusinessException(code=404, message="消息不存在")

        session = _get_user_session_or_404(db, msg.session_id, current_user.id)
        recs = _parse_json_field(msg.recommendations_json, [])
        if not isinstance(recs, list) or not recs:
            raise BusinessException(code=400, message="该消息不包含可选择的推荐方案")

        picked = next(
            (item for item in recs if isinstance(item, dict) and item.get("rank") == data.rank),
            None,
        )
        if picked is None:
            raise BusinessException(code=404, message=f"未找到序号为 {data.rank} 的推荐方案")

        # 实时复核当前数据库状态与冲突（含原始人数约束，与正式预约共用单一事实来源）
        req_min_capacity = picked.get("min_capacity")
        checked = validate_reservation_rules(
            db,
            lab_id=int(picked["lab_id"]),
            equipment_id=picked.get("equipment_id"),
            reservation_date=str(picked["date"]),
            start_time_str=str(picked["start_time"]),
            end_time_str=str(picked["end_time"]),
            remark=data.remark,
            min_capacity=req_min_capacity,
            for_update=False,
        )

        draft_dict = {
            "lab_id": checked["lab"].id,
            "lab_name": checked["lab"].name,
            "equipment_id": checked["equipment"].id if checked["equipment"] else None,
            "date": checked["date"],
            "start_time": checked["start_time"],
            "end_time": checked["end_time"],
            "remark": checked["remark"],
        }
        if checked["equipment"] is not None:
            draft_dict["equipment_name"] = checked["equipment"].name
        if req_min_capacity is not None:
            draft_dict["min_capacity"] = req_min_capacity

        lines = [
            f"已为你选中推荐方案 {data.rank}，并实时核验当前可用，整理待确认资料如下：",
            f"- 实验室：{draft_dict['lab_name']}",
        ]
        if draft_dict.get("equipment_name"):
            lines.append(f"- 设备：{draft_dict['equipment_name']}")
        else:
            lines.append("- 类型：仅预约实验室")
        lines.extend(
            [
                f"- 日期：{draft_dict['date']}",
                f"- 时段：{draft_dict['start_time']}–{draft_dict['end_time']}",
                f"- 备注：{draft_dict['remark'] or '无'}",
                "",
                "当前预约**尚未提交**，请核对下方卡片后点击「确认提交」。",
            ]
        )

        _supersede_pending_drafts(db, session.id)
        draft_msg = AiMessage(
            session_id=session.id,
            role="assistant",
            content="\n".join(lines),
            reservation_draft_json=json.dumps(draft_dict, ensure_ascii=False),
            draft_status="pending",
        )
        db.add(draft_msg)
        session.update_time = now_china()
        thread_id = session.thread_id
        db.commit()
        db.refresh(draft_msg)

        # 将卡片选定结果同步写入 LangGraph Checkpointer 显式任务状态，保证后续文字修改（推迟时间/改备注）无缝衔接
        checkpoint_synced = True
        p_graph = agent_mod._persistent_graph
        if p_graph is not None:
            try:
                await p_graph.aupdate_state(
                    {"configurable": {"thread_id": thread_id}},
                    {
                        "messages": [
                            AIMessage(
                                id=f"select_rec_{draft_msg.id}",
                                content=draft_msg.content,
                            )
                        ],
                        "active_draft": {"draft_type": "reservation", **draft_dict},
                        "active_task": {
                            "type": "reservation_booking",
                            "stage": "draft_pending",
                            "draft_message_id": draft_msg.id,
                        },
                    },
                )
            except Exception:
                checkpoint_synced = False
                logger.exception(
                    "推荐卡片状态同步 Checkpointer 失败: draft_msg_id=%s, thread_id=%s",
                    draft_msg.id,
                    thread_id,
                )

        return Response.success(
            message="已生成待确认预约卡片，请核对后提交",
            data={
                "messageId": draft_msg.id,
                "reservationDraft": draft_dict,
                "message": _serialize_message(draft_msg),
                "checkpointSynced": checkpoint_synced,
            },
        )


@router.get("/observability/summary")
def ai_observability_summary(
    days: int = 7,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin),
):
    """管理员专用：获取近 N 天 AI Agent 运行延迟、Token、RAG 质量、护栏、草稿转化率与 Outbox 健康度。"""
    return Response.success(data=get_observability_summary(db, days=days))


@router.get("/observability/traces")
def ai_observability_traces(
    limit: int = 20,
    status: str | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin),
):
    """管理员专用：查看近期 AI Agent 请求执行链路明细（按 trace_id 排查问题）。"""
    return Response.success(data=list_recent_traces(db, limit=limit, status=status))


@router.get("/memory")
def get_my_ai_memory(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """查看当前登录用户的跨会话长期偏好记忆。"""
    return Response.success(data=get_user_memory(db, current_user.id))


@router.put("/memory")
def update_my_ai_memory(
    data: UpdateUserMemoryRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """修改当前登录用户的跨会话长期偏好或启停开关。"""
    fields = data.model_fields_set
    kwargs: dict = {}
    for key in (
        "enabled",
        "auto_learn",
        "preferred_lab",
        "preferred_equipment",
        "preferred_period",
        "usual_duration",
        "default_remark",
        "custom_notes",
    ):
        if key in fields:
            kwargs[key] = getattr(data, key)
    updated = update_user_memory(db, current_user.id, **kwargs)
    return Response.success(message="个人预约偏好已保存", data=updated)


@router.delete("/memory")
def delete_my_ai_memory(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """一键清空当前登录用户的全部跨会话偏好记忆。"""
    cleared = clear_user_memory(db, current_user.id)
    return Response.success(message="个人预约偏好已清空", data=cleared)
