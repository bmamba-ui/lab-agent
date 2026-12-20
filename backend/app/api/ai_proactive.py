"""第五阶段 · 主动式 Agent 后台监控任务与站内通知 REST API 路由。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.common.response import Response
from app.database import get_db
from app.dependencies.auth import get_current_user
from app.models.user import User
from app.services.proactive_service import (
    list_user_notifications,
    list_watch_tasks,
    mark_notification_read,
    run_user_task_immediately,
    update_watch_task_status,
)

router = APIRouter()


@router.get("/tasks")
def get_my_proactive_tasks(
    status: str | None = Query(None, max_length=20),
    task_type: str | None = Query(None, max_length=32),
    limit: int = Query(20, ge=1, le=50),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """查询当前登录用户的后台监控、提醒与候补任务列表。"""
    return Response.success(
        data=list_watch_tasks(
            db,
            current_user.id,
            status=status,
            task_type=task_type,
            limit=limit,
        )
    )


@router.post("/tasks/{task_id}/pause")
def pause_proactive_task(
    task_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = update_watch_task_status(db, current_user.id, task_id, action="pause")
    return Response.success(message="后台任务已暂停", data=task)


@router.post("/tasks/{task_id}/resume")
def resume_proactive_task(
    task_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = update_watch_task_status(db, current_user.id, task_id, action="resume")
    return Response.success(message="后台任务已恢复运行", data=task)


@router.post("/tasks/{task_id}/cancel")
def cancel_proactive_task(
    task_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = update_watch_task_status(db, current_user.id, task_id, action="cancel")
    return Response.success(message="后台任务已取消", data=task)


@router.post("/tasks/{task_id}/run-now")
def run_proactive_task_now(
    task_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """立即执行一次本人名下的活跃后台监控任务检查。"""
    data = run_user_task_immediately(db, current_user.id, task_id)
    return Response.success(message="已完成实时检查", data=data)


@router.get("/notifications")
def get_my_proactive_notifications(
    unread_only: bool = Query(False),
    limit: int = Query(20, ge=1, le=50),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """查询当前登录用户的站内主动通知列表与未读数量。"""
    return Response.success(
        data=list_user_notifications(
            db, current_user.id, unread_only=unread_only, limit=limit
        )
    )


@router.post("/notifications/{notification_id}/read")
def read_single_notification(
    notification_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    data = mark_notification_read(
        db, current_user.id, notification_id=notification_id
    )
    return Response.success(message="通知已标记为已读", data=data)


@router.post("/notifications/read-all")
def read_all_notifications(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    data = mark_notification_read(db, current_user.id, mark_all=True)
    return Response.success(message="全部通知已标记为已读", data=data)
