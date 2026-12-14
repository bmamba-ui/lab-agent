"""AI 可观测性监控与跨会话长期记忆路由。"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.common.response import Response
from app.database import get_db
from app.dependencies.auth import get_current_admin, get_current_user
from app.models.user import User
from app.schemas.ai import UpdateUserMemoryRequest
from app.services.ai_memory_service import (
    clear_user_memory,
    get_user_memory,
    update_user_memory,
)
from app.services.ai_observability import (
    get_observability_summary,
    list_recent_traces,
)

router = APIRouter()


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
