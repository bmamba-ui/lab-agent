"""AI 会话管理路由：创建、列表、消息记录、重命名与双库同步删除。"""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy.orm import Session

from app.ai import agent as agent_mod
from app.common.exception import BusinessException
from app.common.response import Response
from app.database import get_db
from app.dependencies.auth import get_current_user
from app.models.ai_session import AiMessage, AiSession
from app.models.user import User
from app.schemas.ai import CreateSessionRequest, RenameSessionRequest
from app.services.ai_session_service import (
    _get_session_lock,
    _get_user_session_or_404,
    _serialize_message,
    _serialize_session,
)

logger = logging.getLogger("uvicorn.error")
router = APIRouter()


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
