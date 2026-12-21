"""AI 对话路由：普通对话与 SSE 流式对话（含会话锁、工作记忆同步与全链路 Trace 埋点）。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from langgraph.errors import GraphRecursionError
from openai import APIError, AuthenticationError

from app.ai.agent import build_chat_result, get_persistent_graph, graph
from app.ai.prompts import TOOLS_LABELS
from app.ai.response_guard import risky_sentence
from app.common.exception import BusinessException
from app.common.response import Response
from app.config import settings
from app.database import SessionLocal
from app.dependencies.auth import get_current_user
from app.models.ai_session import AiMessage, AiSession
from app.models.user import User
from app.schemas.ai import ChatRequest
from app.services.ai_observability import TraceCollector
from app.services.multimodal_service import (
    format_attachments_for_prompt,
    load_owned_attachments,
    serialize_attachment,
)
from app.services.ai_session_service import (
    _get_session_lock,
    _get_user_session_or_404,
    _hydrate_pending_draft_from_db,
    _load_user_memory_for_chat,
    _save_assistant_message,
    sync_pending_outbox_for_session,
)

logger = logging.getLogger("uvicorn.error")
router = APIRouter()


def encode_sse(payload: dict) -> str:
    json_text = json.dumps(payload, ensure_ascii=False)
    return f"data:{json_text}\n\n"


def _prepare_chat_execution(data: ChatRequest, user_id: int, user_role: str = "student"):
    """解析请求并决定走「持久化会话模式」还是「旧版无状态兼容模式」。"""
    has_attachments = bool(data.attachment_ids)
    use_persistent = (
        data.session_id is not None or data.message is not None or has_attachments
    )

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
            {
                "messages": history,
                "user_id": user_id,
                "user_role": user_role,
                "attachment_context": "",
            },
            {"recursion_limit": 24},
            None,
            None,
        )

    if data.message is not None:
        user_text = data.message.strip()
    elif data.messages and data.messages[-1].role == "user":
        user_text = data.messages[-1].content.strip()
    elif has_attachments:
        user_text = ""
    else:
        raise BusinessException(code=400, message="请提供本轮用户消息")

    if not user_text and not has_attachments:
        raise BusinessException(code=400, message="消息内容不能为空")

    with SessionLocal() as db:
        attachments = (
            load_owned_attachments(db, user_id, data.attachment_ids)
            if has_attachments
            else []
        )
        attachment_meta = [serialize_attachment(a) for a in attachments]
        attachment_context = format_attachments_for_prompt(attachments)

        if not user_text and attachments:
            names = "、".join(a.filename for a in attachments[:3])
            user_text = f"我上传了附件（{names}），请结合附件内容帮我分析并给出下一步建议。"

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

        user_msg = AiMessage(
            session_id=session.id,
            role="user",
            content=user_text,
            attachments_json=(
                json.dumps(attachment_meta, ensure_ascii=False)
                if attachment_meta
                else None
            ),
        )
        db.add(user_msg)
        db.flush()
        for att in attachments:
            att.session_id = session.id
            att.message_id = user_msg.id
        db.commit()
        session_id = session.id
        session_title = session.title
        thread_id = session.thread_id

    return (
        get_persistent_graph(),
        {
            "messages": [{"role": "user", "content": user_text}],
            "user_id": user_id,
            "user_role": user_role,
            "attachment_context": attachment_context,
        },
        {"configurable": {"thread_id": thread_id}, "recursion_limit": 24},
        session_id,
        session_title,
    )


@router.post("/chat")
async def chat(data: ChatRequest, current_user: User = Depends(get_current_user)):
    if not settings.LLM_API_KEY.strip():
        raise BusinessException(code=503, message="AI服务尚未配置")

    lock = _get_session_lock(data.session_id) if data.session_id is not None else None
    if lock is not None and lock.locked():
        raise BusinessException(code=409, message="当前会话正在生成回答，请稍后再试")

    target_graph, graph_input, graph_config, session_id, session_title = (
        _prepare_chat_execution(data, current_user.id, current_user.role)
    )
    if lock is None and session_id is not None:
        lock = _get_session_lock(session_id)

    last_user_msg = (
        graph_input["messages"][-1]["content"] if graph_input.get("messages") else ""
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
    user_role = current_user.role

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
                _prepare_chat_execution(data, user_id, user_role)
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
            # 跨分片检查完整句子，含操作结果的文本等待服务端核验后再显示。
            pending_text = ""
            hold_response = False
            emitted = ""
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
                    if isinstance(text, str) and text and not hold_response:
                        pending_text += text
                        while match := re.search(r"[。！？!?]", pending_text):
                            part = pending_text[:match.end()]
                            pending_text = pending_text[match.end():]
                            if risky_sentence(part):
                                hold_response = True
                                break
                            emitted += part
                            yield encode_sse({"type": "token", "content": part})
                elif event["event"] == "on_tool_start":
                    pending_text = ""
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

            if not isinstance(final_state, dict):
                raise BusinessException(code=502, message="未取得完整的图运行结果")

            result_data = build_chat_result(final_state)
            if result_data["content"].startswith(emitted):
                tail = result_data["content"][len(emitted):]
                if tail:
                    yield encode_sse({"type": "token", "content": tail})
            collector.finalize_from_state(final_state, result_data)
            done_payload = {
                "type": "done",
                "traceId": collector.trace_id,
                "content": result_data["content"],
                "sources": result_data["sources"],
                "toolSteps": result_data["toolSteps"],
                "reservationDraft": result_data["reservationDraft"],
                "cancellationDraft": result_data["cancellationDraft"],
                "coordinationDraft": result_data.get("coordinationDraft"),
                "recommendations": result_data.get("recommendations", []),
                "charts": result_data.get("charts", []),
                "recommendationsUpdated": result_data["recommendationsUpdated"],
                "planning": result_data["planning"],
                "requiresMemoryClearConfirmation": result_data["requiresMemoryClearConfirmation"],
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
