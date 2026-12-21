"""第五阶段 · 主动式 Agent 持久化任务调度、事件驱动分发、去重通知与失败重试引擎。

核心设计：
- 持久化执行（Durable Execution）：任务状态、触发条件、重试计数、下次执行时间与过期时间全落数据库，服务重启后自动续跑；
- 事件驱动 + 定时兜底双触发：取消/审核/设备维修/实验室变更实时触发领域事件，定时调度器负责开始前提醒与周期巡检；
- 幂等去重：UserNotification.dedup_key 数据库唯一约束 + savepoint，确保重复事件/并发巡检绝不重复通知；
- 安全边界：后台任务只做实时核验与主动通知，默认绝不自动替用户提交预约。
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
import hashlib
import json
import logging
from typing import Literal

from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.common.exception import BusinessException
from app.database import SessionLocal
from app.models.proactive_task import (
    AgentWatchTask,
    ProactiveEventLog,
    UserNotification,
)
from app.models.reservation import Reservation
from app.services import reservation_lifecycle, reservation_planner
from app.services.reservation_lifecycle import (
    STATUS_NAMES,
    _evaluate_resource_issues,
    _parse_iso_date,
    analyze_maintenance_and_disruptions,
)
from app.utils.time_utils import now_china

logger = logging.getLogger("uvicorn.error")

TASK_TYPE_NAMES = {
    "slot_watch": "资源空闲/候补监控",
    "start_reminder": "预约开始前提醒",
    "review_watch": "审核进度追踪通知",
    "disruption_watch": "设备故障/关闭预警",
}

TASK_STATUS_NAMES = {
    "active": "运行中",
    "paused": "已暂停",
    "completed": "已完成",
    "cancelled": "已取消",
    "expired": "已过期",
    "failed": "执行失败",
}

EVENT_TYPE_NAMES = {
    "slot_available": "资源空闲提醒",
    "start_reminder": "预约即将开始",
    "review_result": "审核结果通知",
    "coordination_result": "协调申请处理结果",
    "equipment_disruption": "设备/实验室异常预警",
    "task_failed": "后台任务异常",
}

MAX_WATCH_DAYS = 30
MAX_ACTIVE_TASKS_PER_USER = 20
DEFAULT_SLOT_COOLDOWN_SECONDS = 1800
EVENT_MAX_RETRIES = 5
EVENT_BASE_BACKOFF_SECONDS = 30
EVENT_MAX_BACKOFF_SECONDS = 3600


def _slot_fingerprint(card: dict) -> str:
    """生成单个可用候选资源的稳定指纹，用于集合差集对比与冷却期去重。"""
    return (
        f"{card['date']}:{card['lab_id']}:{card.get('equipment_id') or 0}:"
        f"{card['start_time']}-{card['end_time']}"
    )


def _parse_json(raw: str | None, default):
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _parse_hhmm_validate(value: str | None, field_name: str) -> str | None:
    if value is None or not str(value).strip():
        return None
    text = str(value).strip()
    try:
        datetime.strptime(text, "%H:%M")
    except ValueError:
        raise BusinessException(code=400, message=f"{field_name}格式错误，请使用 HH:mm")
    return text


def serialize_task(task: AgentWatchTask) -> dict:
    return {
        "id": task.id,
        "userId": task.user_id,
        "sessionId": task.session_id,
        "taskType": task.task_type,
        "taskTypeName": TASK_TYPE_NAMES.get(task.task_type, task.task_type),
        "title": task.title,
        "status": task.status,
        "statusName": TASK_STATUS_NAMES.get(task.status, task.status),
        "conditions": _parse_json(task.conditions_json, {}),
        "checkIntervalSeconds": task.check_interval_seconds,
        "nextRunAt": task.next_run_at.isoformat(timespec="seconds") if task.next_run_at else None,
        "lastRunAt": task.last_run_at.isoformat(timespec="seconds") if task.last_run_at else None,
        "lastTriggeredAt": (
            task.last_triggered_at.isoformat(timespec="seconds")
            if task.last_triggered_at
            else None
        ),
        "expiresAt": task.expires_at.isoformat(timespec="seconds") if task.expires_at else None,
        "retryCount": task.retry_count,
        "maxRetries": task.max_retries,
        "lastError": task.last_error,
        "triggerCount": task.trigger_count,
        "notifyOnce": bool(task.notify_once),
        "createTime": task.create_time.isoformat(timespec="seconds") if task.create_time else None,
    }


def serialize_notification(row: UserNotification) -> dict:
    return {
        "id": row.id,
        "userId": row.user_id,
        "taskId": row.task_id,
        "eventType": row.event_type,
        "eventTypeName": EVENT_TYPE_NAMES.get(row.event_type, row.event_type),
        "title": row.title,
        "content": row.content,
        "payload": _parse_json(row.payload_json, None),
        "dedupKey": row.dedup_key,
        "isRead": bool(row.is_read),
        "readAt": row.read_at.isoformat(timespec="seconds") if row.read_at else None,
        "createTime": row.create_time.isoformat(timespec="seconds") if row.create_time else None,
    }


def emit_notification(
    db: Session,
    *,
    user_id: int,
    event_type: str,
    title: str,
    content: str,
    dedup_key: str,
    task_id: int | None = None,
    payload: dict | None = None,
) -> tuple[UserNotification, bool]:
    """幂等写入站内通知：相同 dedup_key 命中唯一索引时安全跳过，避免重复通知。"""
    clean_key = dedup_key.strip()[:160]
    existing = (
        db.query(UserNotification)
        .filter(UserNotification.dedup_key == clean_key)
        .first()
    )
    if existing is not None:
        return existing, False

    row = UserNotification(
        user_id=user_id,
        task_id=task_id,
        event_type=event_type,
        title=title[:120],
        content=content,
        payload_json=(
            json.dumps(payload, ensure_ascii=False) if payload is not None else None
        ),
        dedup_key=clean_key,
        is_read=0,
    )
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
        return row, True
    except IntegrityError:
        dup = (
            db.query(UserNotification)
            .filter(UserNotification.dedup_key == clean_key)
            .first()
        )
        return dup, False


def create_watch_task(
    db: Session,
    user_id: int,
    *,
    task_type: Literal["slot_watch", "start_reminder", "review_watch", "disruption_watch"],
    session_id: int | None = None,
    reservation_id: int | None = None,
    resource_type: Literal["lab", "equipment", "bundle"] | None = None,
    lab_keyword: str = "",
    equipment_keyword: str = "",
    min_capacity: int | None = None,
    duration_minutes: int = 120,
    reservation_date: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    days: int | None = None,
    earliest_start: str | None = None,
    latest_end: str | None = None,
    preferred_location: str = "",
    remind_before_minutes: int = 30,
    notify_once: bool | None = None,
    expire_days: int | None = None,
    check_interval_seconds: int = 300,
    cooldown_seconds: int = DEFAULT_SLOT_COOLDOWN_SECONDS,
    title: str = "",
) -> dict:
    """创建持久化的主动监控/提醒/候补任务。"""
    if task_type not in TASK_TYPE_NAMES:
        raise BusinessException(code=400, message="不支持的后台任务类型")

    active_count = (
        db.query(AgentWatchTask)
        .filter(
            AgentWatchTask.user_id == user_id,
            AgentWatchTask.status.in_(["active", "paused"]),
        )
        .count()
    )
    if active_count >= MAX_ACTIVE_TASKS_PER_USER:
        raise BusinessException(
            code=400,
            message=f"当前进行中/暂停的后台任务已达上限（{MAX_ACTIVE_TASKS_PER_USER}个），请先取消不需要的任务。",
        )

    now_dt = now_china()
    safe_interval = max(30, min(int(check_interval_seconds), 3600))
    conditions: dict = {}
    eff_notify_once = True if notify_once is None else bool(notify_once)
    next_run_at = now_dt

    if task_type == "slot_watch":
        eq_kw = (equipment_keyword or "").strip()
        lab_kw = (lab_keyword or "").strip()
        eff_res_type = resource_type or ("equipment" if eq_kw else "lab")
        if eff_res_type not in ("lab", "equipment", "bundle"):
            raise BusinessException(code=400, message="资源类型应为 lab、equipment 或 bundle")
        if eff_res_type == "bundle" and not eq_kw:
            raise BusinessException(code=400, message="组合监控请明确设备关键词")
        if duration_minutes < 30 or duration_minutes > 480:
            raise BusinessException(code=400, message="监控时长需在 30 到 480 分钟之间")
        if min_capacity is not None and min_capacity < 1:
            raise BusinessException(code=400, message="最小容纳人数必须为正整数")

        e_start = _parse_hhmm_validate(earliest_start, "最早开始时间")
        l_end = _parse_hhmm_validate(latest_end, "最晚结束时间")
        if e_start and l_end and l_end <= e_start:
            raise BusinessException(code=400, message="最晚结束时间必须晚于最早开始时间")

        single_date = _parse_iso_date(reservation_date, "监控日期")
        d_from = _parse_iso_date(date_from, "开始日期")
        d_to = _parse_iso_date(date_to, "结束日期")
        today = now_dt.date()

        if single_date:
            if date.fromisoformat(single_date) < today:
                raise BusinessException(code=400, message="监控日期不能早于今天")
            d_from = single_date
            d_to = single_date
            if notify_once is None:
                eff_notify_once = True
        else:
            start_obj = date.fromisoformat(d_from) if d_from else today
            if start_obj < today:
                start_obj = today
            if d_to:
                end_obj = date.fromisoformat(d_to)
            else:
                span = max(1, min(int(days or 7), MAX_WATCH_DAYS))
                end_obj = start_obj + timedelta(days=span - 1)
            if end_obj < start_obj:
                raise BusinessException(code=400, message="结束日期不能早于开始日期")
            if (end_obj - start_obj).days + 1 > MAX_WATCH_DAYS:
                raise BusinessException(
                    code=400, message=f"单次监控时间跨度最多支持 {MAX_WATCH_DAYS} 天"
                )
            d_from = start_obj.isoformat()
            d_to = end_obj.isoformat()
            if notify_once is None:
                eff_notify_once = (d_from == d_to)

        safe_cooldown = max(60, min(int(cooldown_seconds or DEFAULT_SLOT_COOLDOWN_SECONDS), 86400))
        conditions = {
            "resource_type": eff_res_type,
            "lab_keyword": lab_kw,
            "equipment_keyword": eq_kw,
            "min_capacity": min_capacity,
            "duration_minutes": int(duration_minutes),
            "date_from": d_from,
            "date_to": d_to,
            "earliest_start": e_start,
            "latest_end": l_end,
            "preferred_location": (preferred_location or "").strip(),
            "known_slots": [],
            "notified_slots": {},
            "cooldown_seconds": safe_cooldown,
        }
        end_dt = datetime.combine(
            date.fromisoformat(d_to),
            datetime.strptime(l_end or "23:59", "%H:%M").time(),
        )
        max_exp = now_dt + timedelta(days=max(1, min(int(expire_days or MAX_WATCH_DAYS), MAX_WATCH_DAYS)))
        expires_at = min(end_dt, max_exp)
        if expires_at <= now_dt:
            raise BusinessException(code=400, message="监控目标时段已过期，请选择未来的日期或时段")

        target_desc = eq_kw or lab_kw or (f"≥{min_capacity}人实验室" if min_capacity else "可用实验室")
        date_desc = d_from if d_from == d_to else f"{d_from}~{d_to}"
        eff_title = (title or "").strip()[:120] or f"空闲监控：{target_desc}（{date_desc}）"

    elif task_type == "start_reminder":
        if reservation_id is None:
            raise BusinessException(code=400, message="设置预约开始提醒需要提供明确的预约编号")
        res = (
            db.query(Reservation)
            .options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
            .filter(Reservation.id == reservation_id, Reservation.user_id == user_id)
            .first()
        )
        if res is None:
            raise BusinessException(code=404, message=f"未找到属于当前用户的预约 #{reservation_id}")
        if res.status not in (0, 1):
            raise BusinessException(
                code=400,
                message=f"预约 #{res.id} 当前状态为「{STATUS_NAMES.get(res.status, '未知')}」，无需设置开始提醒",
            )
        safe_before = max(5, min(int(remind_before_minutes), 1440))
        start_dt = datetime.strptime(f"{res.date} {res.start_time}", "%Y-%m-%d %H:%M")
        end_dt = datetime.strptime(f"{res.date} {res.end_time}", "%Y-%m-%d %H:%M")
        if start_dt <= now_dt:
            raise BusinessException(code=400, message="该预约已开始或已结束，无法设置开始前提醒")

        remind_at = start_dt - timedelta(minutes=safe_before)
        next_run_at = max(now_dt, remind_at)
        expires_at = end_dt
        eff_notify_once = True
        conditions = {
            "reservation_id": res.id,
            "remind_before_minutes": safe_before,
            "start_at": start_dt.isoformat(timespec="minutes"),
        }
        res_name = f"{res.lab.name if res.lab else ''}" + (
            f"·{res.equipment.name}" if res.equipment else ""
        )
        eff_title = (
            (title or "").strip()[:120]
            or f"开始前{safe_before}分钟提醒：#{res.id} {res_name} ({res.date} {res.start_time})"
        )

    elif task_type == "review_watch":
        if reservation_id is not None:
            res = (
                db.query(Reservation)
                .options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
                .filter(Reservation.id == reservation_id, Reservation.user_id == user_id)
                .first()
            )
            if res is None:
                raise BusinessException(code=404, message=f"未找到属于当前用户的预约 #{reservation_id}")
            if res.status in (1, 2):
                raise BusinessException(
                    code=400,
                    message=f"预约 #{res.id} 已经审核完成（当前状态：{STATUS_NAMES[res.status]}），无需再创建审核监控。",
                )
            if res.status == 3:
                raise BusinessException(code=400, message=f"预约 #{res.id} 已取消，无需监控审核。")
            end_dt = datetime.strptime(f"{res.date} {res.end_time}", "%Y-%m-%d %H:%M")
            expires_at = max(now_dt + timedelta(hours=1), end_dt)
            conditions = {
                "reservation_id": res.id,
                "initial_status": res.status,
            }
            res_name = f"{res.lab.name if res.lab else ''}" + (
                f"·{res.equipment.name}" if res.equipment else ""
            )
            eff_title = (title or "").strip()[:120] or f"审核追踪：预约 #{res.id} {res_name}"
            eff_notify_once = True
        else:
            # 监控该用户全部当前及未来新建待审核预约的审核结果
            pending_ids = [
                row[0]
                for row in db.query(Reservation.id)
                .filter(Reservation.user_id == user_id, Reservation.status == 0)
                .all()
            ]
            baseline_max_id = (
                db.query(func.max(Reservation.id))
                .filter(Reservation.user_id == user_id, Reservation.status.in_([1, 2]))
                .scalar()
                or 0
            )
            span_days = max(1, min(int(expire_days or 14), MAX_WATCH_DAYS))
            expires_at = now_dt + timedelta(days=span_days)
            conditions = {
                "reservation_id": None,
                "tracked_ids": pending_ids,
                "baseline_max_id": int(baseline_max_id),
                "since": now_dt.isoformat(timespec="seconds"),
            }
            eff_notify_once = False if notify_once is None else bool(notify_once)
            eff_title = (title or "").strip()[:120] or "审核结果持续追踪（本人全部待审核预约）"

    else:  # disruption_watch
        if reservation_id is not None:
            res = (
                db.query(Reservation)
                .options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
                .filter(Reservation.id == reservation_id, Reservation.user_id == user_id)
                .first()
            )
            if res is None:
                raise BusinessException(code=404, message=f"未找到属于当前用户的预约 #{reservation_id}")
            if res.status not in (0, 1):
                raise BusinessException(code=400, message="只能为待审核或已通过的预约开启故障预警")
            end_dt = datetime.strptime(f"{res.date} {res.end_time}", "%Y-%m-%d %H:%M")
            expires_at = max(now_dt + timedelta(hours=1), end_dt)
            conditions = {"reservation_id": res.id}
            eff_title = (title or "").strip()[:120] or f"故障/异常预警：预约 #{res.id}"
        else:
            span_days = max(1, min(int(expire_days or 14), MAX_WATCH_DAYS))
            expires_at = now_dt + timedelta(days=span_days)
            conditions = {
                "reservation_id": None,
                "keyword": (equipment_keyword or lab_keyword or "").strip(),
            }
            eff_notify_once = False if notify_once is None else bool(notify_once)
            eff_title = (title or "").strip()[:120] or "设备维修与实验室异常持续预警"

    task = AgentWatchTask(
        user_id=user_id,
        session_id=session_id,
        task_type=task_type,
        title=eff_title,
        status="active",
        conditions_json=json.dumps(conditions, ensure_ascii=False),
        check_interval_seconds=safe_interval,
        next_run_at=next_run_at,
        expires_at=expires_at,
        retry_count=0,
        max_retries=3,
        trigger_count=0,
        notify_once=eff_notify_once,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return serialize_task(task)


def list_watch_tasks(
    db: Session,
    user_id: int,
    *,
    status: str | None = None,
    task_type: str | None = None,
    limit: int = 20,
) -> dict:
    query = db.query(AgentWatchTask).filter(AgentWatchTask.user_id == user_id)
    if status:
        query = query.filter(AgentWatchTask.status == status)
    if task_type:
        query = query.filter(AgentWatchTask.task_type == task_type)
    total = query.count()
    rows = (
        query.order_by(AgentWatchTask.id.desc())
        .limit(max(1, min(int(limit), 50)))
        .all()
    )
    return {
        "total": total,
        "list": [serialize_task(r) for r in rows],
    }


def update_watch_task_status(
    db: Session,
    user_id: int,
    task_id: int,
    *,
    action: Literal["pause", "resume", "cancel"],
) -> dict:
    task = (
        db.query(AgentWatchTask)
        .filter(AgentWatchTask.id == task_id, AgentWatchTask.user_id == user_id)
        .first()
    )
    if task is None:
        raise BusinessException(code=404, message=f"未找到属于当前用户的后台任务 #{task_id}")

    now_dt = now_china()
    if action == "pause":
        if task.status != "active":
            raise BusinessException(
                code=400,
                message=f"任务 #{task.id} 当前状态为「{TASK_STATUS_NAMES.get(task.status, task.status)}」，只有运行中的任务可以暂停",
            )
        task.status = "paused"
    elif action == "resume":
        if task.status != "paused":
            raise BusinessException(
                code=400,
                message=f"任务 #{task.id} 当前状态为「{TASK_STATUS_NAMES.get(task.status, task.status)}」，只有已暂停的任务可以恢复",
            )
        if task.expires_at <= now_dt:
            task.status = "expired"
            db.commit()
            raise BusinessException(code=400, message=f"任务 #{task.id} 已超过有效期，无法恢复")
        task.status = "active"
        task.retry_count = 0
        task.last_error = None
        task.next_run_at = now_dt
    elif action == "cancel":
        if task.status in ("completed", "cancelled", "expired"):
            raise BusinessException(
                code=400,
                message=f"任务 #{task.id} 已处于终态「{TASK_STATUS_NAMES.get(task.status, task.status)}」，无需重复取消",
            )
        task.status = "cancelled"
    else:
        raise BusinessException(code=400, message="不支持的任务操作类型")

    db.commit()
    db.refresh(task)
    return serialize_task(task)


def list_user_notifications(
    db: Session,
    user_id: int,
    *,
    unread_only: bool = False,
    limit: int = 20,
) -> dict:
    base = db.query(UserNotification).filter(UserNotification.user_id == user_id)
    unread_count = base.filter(UserNotification.is_read == 0).count()
    query = base.filter(UserNotification.is_read == 0) if unread_only else base
    total = query.count()
    rows = (
        query.order_by(UserNotification.id.desc())
        .limit(max(1, min(int(limit), 50)))
        .all()
    )
    return {
        "total": total,
        "unreadCount": unread_count,
        "list": [serialize_notification(r) for r in rows],
    }


def mark_notification_read(
    db: Session,
    user_id: int,
    *,
    notification_id: int | None = None,
    mark_all: bool = False,
) -> dict:
    now_dt = now_china()
    if mark_all:
        updated = (
            db.query(UserNotification)
            .filter(UserNotification.user_id == user_id, UserNotification.is_read == 0)
            .update(
                {UserNotification.is_read: 1, UserNotification.read_at: now_dt},
                synchronize_session=False,
            )
        )
        db.commit()
        return {"updated": updated}
    if notification_id is None:
        raise BusinessException(code=400, message="请提供要标记已读的通知编号")
    row = (
        db.query(UserNotification)
        .filter(
            UserNotification.id == notification_id,
            UserNotification.user_id == user_id,
        )
        .first()
    )
    if row is None:
        raise BusinessException(code=404, message="通知不存在或无权访问")
    if row.is_read == 0:
        row.is_read = 1
        row.read_at = now_dt
        db.commit()
    return {"updated": 1, "notification": serialize_notification(row)}


def _evaluate_slot_watch(db: Session, task: AgentWatchTask, now_dt: datetime) -> int:
    cond = _parse_json(task.conditions_json, {})
    d_from = cond.get("date_from")
    d_to = cond.get("date_to") or d_from
    if not d_from:
        return 0

    today = now_dt.date()
    start_d = max(today, date.fromisoformat(d_from))
    end_d = date.fromisoformat(d_to)
    if end_d < today:
        task.status = "expired"
        return 0

    all_dates: list[str] = []
    cur = start_d
    while cur <= end_d:
        all_dates.append(cur.isoformat())
        cur += timedelta(days=1)

    matched_cards: list[dict] = []
    # 分批每次最多 7 天调用规划器，支持长达两周/30天的空闲监控；放宽扫描上限避免新释放资源被已有空位遮蔽
    for offset in range(0, len(all_dates), 7):
        chunk = all_dates[offset : offset + 7]
        query = {
            "resource_type": cond.get("resource_type", "lab"),
            "duration_minutes": int(cond.get("duration_minutes", 120)),
            "lab_keyword": cond.get("lab_keyword", ""),
            "equipment_keyword": cond.get("equipment_keyword", ""),
            "min_capacity": cond.get("min_capacity"),
            "earliest_start": cond.get("earliest_start"),
            "latest_end": cond.get("latest_end"),
            "preferred_location": cond.get("preferred_location", ""),
            "date_mode": "any",
            "limit": 10,
        }
        if len(chunk) == 1:
            query["reservation_date"] = chunk[0]
        else:
            query["reservation_dates"] = chunk
        try:
            plan = reservation_planner.build_slot_plan(db, query)
        except BusinessException:
            continue
        matched_cards.extend(plan.get("recommendations", []))
        if len(matched_cards) >= 30:
            break

    # 按指纹去重并保持优先级排序
    current_map: dict[str, dict] = {}
    for card in matched_cards:
        fp = _slot_fingerprint(card)
        if fp not in current_map:
            current_map[fp] = card

    prev_known = set(cond.get("known_slots") or [])
    cooldown_sec = max(60, int(cond.get("cooldown_seconds") or DEFAULT_SLOT_COOLDOWN_SECONDS))
    raw_notified = cond.get("notified_slots") or {}
    notified_map: dict[str, str] = {}
    for fp, ts_str in raw_notified.items():
        try:
            ts_dt = datetime.fromisoformat(str(ts_str))
            if (now_dt - ts_dt).total_seconds() <= 7 * 86400:
                notified_map[fp] = str(ts_str)
        except ValueError:
            continue

    current_fps = list(current_map.keys())[:50]
    if not current_map:
        if prev_known or len(notified_map) != len(raw_notified):
            cond["known_slots"] = []
            cond["notified_slots"] = notified_map
            task.conditions_json = json.dumps(cond, ensure_ascii=False)
        return 0

    # 计算本次相对于上一次巡检的新增可用资源差集，并应用单资源冷却期避免频繁抢退刷屏
    new_cards: list[dict] = []
    new_fps: list[str] = []
    for fp, card in current_map.items():
        if fp in prev_known:
            continue
        last_ts = notified_map.get(fp)
        if last_ts:
            try:
                if (now_dt - datetime.fromisoformat(last_ts)).total_seconds() < cooldown_sec:
                    continue
            except ValueError:
                pass
        new_cards.append(card)
        new_fps.append(fp)

    cond["known_slots"] = current_fps
    cond["notified_slots"] = notified_map
    if not new_cards:
        task.conditions_json = json.dumps(cond, ensure_ascii=False)
        return 0

    created_count = 0
    top_cards = new_cards[:5]
    primary = top_cards[0]
    batch_sig = hashlib.sha1("|".join(sorted(new_fps)).encode("utf-8")).hexdigest()[:16]
    bucket = int(now_dt.timestamp() // cooldown_sec)
    dedup_key = f"slot_watch:{task.id}:{batch_sig}:{bucket}"

    is_incremental = bool(prev_known)
    lead_line = (
        f"你关注的「{task.title}」检测到新增可用空闲资源（实时核验可用，尚未自动下单）："
        if is_incremental
        else f"你关注的「{task.title}」已检测到可用空闲时段（实时核验可用，尚未自动下单）："
    )
    lines = [lead_line]
    for idx, card in enumerate(top_cards[:3], 1):
        eq_part = f" · {card['equipment_name']}" if card.get("equipment_name") else ""
        lines.append(
            f"{idx}. {card['date']} {card['start_time']}–{card['end_time']} | "
            f"{card['lab_name']}{eq_part}（{card.get('location') or ''}，容纳{card.get('capacity')}人）"
        )
    if len(new_cards) > 3:
        lines.append(f"……另有 {len(new_cards) - 3} 个新增可用时段，可在 AI 助手中查看完整列表。")
    lines.append("请尽快在 AI 助手中确认或前往预约页面提交申请。")

    title_prefix = "发现新增可用资源：" if is_incremental else "发现可用空闲资源："
    _, created = emit_notification(
        db,
        user_id=task.user_id,
        task_id=task.id,
        event_type="slot_available",
        title=f"{title_prefix}{primary['lab_name']}"
        + (f"·{primary['equipment_name']}" if primary.get("equipment_name") else ""),
        content="\n".join(lines),
        dedup_key=dedup_key,
        payload={
            "taskId": task.id,
            "slots": top_cards,
            "newlyAvailableSlots": top_cards,
            "allAvailableCount": len(current_map),
        },
    )
    if created:
        now_iso = now_dt.isoformat(timespec="seconds")
        for fp in new_fps:
            notified_map[fp] = now_iso
        cond["notified_slots"] = notified_map
        created_count += 1
        task.trigger_count += 1
        task.last_triggered_at = now_dt
        if task.notify_once:
            task.status = "completed"
    task.conditions_json = json.dumps(cond, ensure_ascii=False)
    return created_count


def _evaluate_start_reminder(db: Session, task: AgentWatchTask, now_dt: datetime) -> int:
    cond = _parse_json(task.conditions_json, {})
    res_id = cond.get("reservation_id")
    remind_before = int(cond.get("remind_before_minutes", 30))
    if not res_id:
        task.status = "completed"
        return 0

    res = (
        db.query(Reservation)
        .options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
        .filter(Reservation.id == res_id, Reservation.user_id == task.user_id)
        .first()
    )
    if res is None or res.status not in (0, 1):
        task.status = "completed"
        return 0

    start_dt = datetime.strptime(f"{res.date} {res.start_time}", "%Y-%m-%d %H:%M")
    end_dt = datetime.strptime(f"{res.date} {res.end_time}", "%Y-%m-%d %H:%M")
    if now_dt >= end_dt:
        task.status = "expired"
        return 0

    minutes_left = (start_dt - now_dt).total_seconds() / 60.0
    if minutes_left > remind_before:
        # 尚未到提醒窗口，精确把下次执行时间对准提醒点
        task.next_run_at = start_dt - timedelta(minutes=remind_before)
        return 0

    lab_name = res.lab.name if res.lab else f"实验室#{res.lab_id}"
    eq_part = f" · {res.equipment.name}" if res.equipment else ""
    left_desc = (
        f"约 {max(1, int(round(minutes_left)))} 分钟后开始"
        if minutes_left > 0
        else "已到开始时间"
    )
    status_tip = (
        "（注意：该预约目前仍处于「待审核」状态，请及时关注审核进度！）"
        if res.status == 0
        else "（已审核通过，请准时到场使用。）"
    )
    _, created = emit_notification(
        db,
        user_id=task.user_id,
        task_id=task.id,
        event_type="start_reminder",
        title=f"预约即将开始提醒：#{res.id} {lab_name}",
        content=(
            f"你的预约 #{res.id}（{lab_name}{eq_part}，{res.date} {res.start_time}–{res.end_time}）"
            f"将于{left_desc}{status_tip}"
        ),
        dedup_key=f"start_reminder:{task.user_id}:{res.id}:{remind_before}",
        payload={"reservationId": res.id, "date": res.date, "startTime": res.start_time},
    )
    task.status = "completed"
    if created:
        task.trigger_count += 1
        task.last_triggered_at = now_dt
        return 1
    return 0


def _evaluate_review_watch(
    db: Session,
    task: AgentWatchTask,
    now_dt: datetime,
    *,
    event_payload: dict | None = None,
) -> int:
    cond = _parse_json(task.conditions_json, {})
    res_id = cond.get("reservation_id")
    hint_res_id = (
        int(event_payload["reservation_id"])
        if isinstance(event_payload, dict) and event_payload.get("reservation_id") is not None
        else None
    )
    created_count = 0

    if res_id is not None:
        if hint_res_id is not None and int(res_id) != hint_res_id:
            return 0
        res = (
            db.query(Reservation)
            .options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
            .filter(Reservation.id == res_id, Reservation.user_id == task.user_id)
            .first()
        )
        if res is None or res.status == 3:
            task.status = "completed"
            return 0
        if res.status in (1, 2):
            created_count += _notify_review_result(db, res, task_id=task.id)
            task.status = "completed"
            if created_count:
                task.trigger_count += created_count
                task.last_triggered_at = now_dt
        return created_count

    # 监控用户所有待审核及后续新提交预约的审核状态变化：
    # 1) 事件驱动直达：优先按事件中的 reservation_id 精确查询；
    # 2) 定时扫描兜底：结合 tracked_ids、baseline_max_id 与 since 时间窗，避免两次巡检之间快速提交并审核完成导致漏发。
    tracked_ids = [int(x) for x in (cond.get("tracked_ids") or []) if x is not None]
    current_pending = [
        r[0]
        for r in db.query(Reservation.id)
        .filter(Reservation.user_id == task.user_id, Reservation.status == 0)
        .all()
    ]
    watch_ids = set(tracked_ids) | set(current_pending)
    if hint_res_id is not None:
        watch_ids.add(hint_res_id)

    match_clauses = []
    if watch_ids:
        match_clauses.append(Reservation.id.in_(sorted(watch_ids)))

    since_dt: datetime | None = None
    if cond.get("since"):
        try:
            since_dt = datetime.fromisoformat(str(cond["since"]))
        except ValueError:
            since_dt = None

    if "baseline_max_id" in cond and cond.get("baseline_max_id") is not None:
        match_clauses.append(Reservation.id > int(cond["baseline_max_id"]))
        if since_dt is not None:
            match_clauses.append(Reservation.reviewed_at > since_dt)
    elif since_dt is not None:
        match_clauses.append(Reservation.reviewed_at >= since_dt)

    if match_clauses:
        reviewed_rows = (
            db.query(Reservation)
            .options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
            .filter(
                Reservation.user_id == task.user_id,
                Reservation.status.in_([1, 2]),
                or_(*match_clauses),
            )
            .order_by(Reservation.id.asc())
            .all()
        )
        for res in reviewed_rows:
            created_count += _notify_review_result(db, res, task_id=task.id)

    cond["tracked_ids"] = current_pending
    task.conditions_json = json.dumps(cond, ensure_ascii=False)
    if created_count:
        task.trigger_count += created_count
        task.last_triggered_at = now_dt
        if task.notify_once:
            task.status = "completed"
    return created_count


def _notify_review_result(
    db: Session, res: Reservation, *, task_id: int | None
) -> int:
    status_name = STATUS_NAMES.get(res.status, "未知状态")
    lab_name = res.lab.name if res.lab else f"实验室#{res.lab_id}"
    eq_part = f" · {res.equipment.name}" if res.equipment else ""
    remark_part = f"\n审核说明：{res.review_remark}" if res.review_remark else ""
    _, created = emit_notification(
        db,
        user_id=res.user_id,
        task_id=task_id,
        event_type="review_result",
        title=f"预约审核{status_name}：#{res.id} {lab_name}",
        content=(
            f"你的预约 #{res.id}（{lab_name}{eq_part}，{res.date} {res.start_time}–{res.end_time}）"
            f"审核状态已更新为「{status_name}」。{remark_part}"
        ),
        dedup_key=f"review_result:{res.user_id}:{res.id}:{res.status}",
        payload={
            "reservationId": res.id,
            "status": res.status,
            "statusName": status_name,
            "reviewRemark": res.review_remark,
        },
    )
    return 1 if created else 0


def _evaluate_disruption_watch(db: Session, task: AgentWatchTask, now_dt: datetime) -> int:
    cond = _parse_json(task.conditions_json, {})
    target_res_id = cond.get("reservation_id")
    keyword = cond.get("keyword", "")

    report = analyze_maintenance_and_disruptions(
        db,
        task.user_id,
        keyword=keyword,
        include_alternatives=True,
        limit=2,
    )
    affected = report.get("affected_reservations") or []
    created_count = 0
    for item in affected:
        res_info = item["reservation"]
        if target_res_id is not None and res_info["id"] != target_res_id:
            continue
        issue_codes = ",".join(sorted(i["code"] for i in item["issues"]))
        issue_text = "；".join(i["message"] for i in item["issues"])
        dedup_key = f"disruption:{task.user_id}:{res_info['id']}:{issue_codes}"
        alt_recs = [
            r
            for r in (report.get("recommendations") or [])
            if (r.get("reschedule_from") or {}).get("reservation_id") == res_info["id"]
        ][:2]
        alt_tip = (
            f"\n已实时检索到 {len(alt_recs)} 个可用替代方案，可在 AI 助手中查看并确认安全改期。"
            if alt_recs
            else "\n当前时段暂无同类替代资源，建议在 AI 助手中调整时间或提交资源协调申请。"
        )
        _, created = emit_notification(
            db,
            user_id=task.user_id,
            task_id=task.id,
            event_type="equipment_disruption",
            title=f"预约资源异常预警：#{res_info['id']} {res_info['lab_name']}",
            content=(
                f"你的预约 #{res_info['id']}（{res_info['date']} {res_info['start_time']}–{res_info['end_time']}）"
                f"检测到异常：{issue_text}。原预约尚未自动取消。{alt_tip}"
            ),
            dedup_key=dedup_key,
            payload={
                "reservationId": res_info["id"],
                "issues": item["issues"],
                "alternatives": alt_recs,
            },
        )
        if created:
            created_count += 1

    if created_count:
        task.trigger_count += created_count
        task.last_triggered_at = now_dt
        if task.notify_once:
            task.status = "completed"
    return created_count


def _evaluate_task_core(
    db: Session,
    task: AgentWatchTask,
    now_dt: datetime,
    *,
    event_payload: dict | None = None,
) -> int:
    if task.task_type == "slot_watch":
        return _evaluate_slot_watch(db, task, now_dt)
    if task.task_type == "start_reminder":
        return _evaluate_start_reminder(db, task, now_dt)
    if task.task_type == "review_watch":
        return _evaluate_review_watch(db, task, now_dt, event_payload=event_payload)
    if task.task_type == "disruption_watch":
        return _evaluate_disruption_watch(db, task, now_dt)
    raise ValueError(f"未知任务类型: {task.task_type}")


def run_single_task(
    db: Session,
    task: AgentWatchTask,
    now_dt: datetime | None = None,
    *,
    event_payload: dict | None = None,
) -> dict:
    """执行单条持久化后台任务，包含过期控制与指数退避重试策略。"""
    now_dt = now_dt or now_china()
    if task.status != "active":
        return {"taskId": task.id, "status": task.status, "triggered": 0}

    if now_dt >= task.expires_at:
        task.status = "expired"
        task.last_run_at = now_dt
        return {"taskId": task.id, "status": "expired", "triggered": 0}

    try:
        if event_payload is not None:
            triggered = _evaluate_task_core(db, task, now_dt, event_payload=event_payload)
        else:
            triggered = _evaluate_task_core(db, task, now_dt)
        task.last_run_at = now_dt
        task.retry_count = 0
        task.last_error = None
        if task.status == "active" and task.next_run_at <= now_dt:
            task.next_run_at = now_dt + timedelta(seconds=task.check_interval_seconds)
        return {"taskId": task.id, "status": task.status, "triggered": triggered}
    except Exception as exc:
        task.last_run_at = now_dt
        task.retry_count += 1
        task.last_error = f"{type(exc).__name__}: {exc}"[:500]
        if task.retry_count >= task.max_retries:
            task.status = "failed"
            emit_notification(
                db,
                user_id=task.user_id,
                task_id=task.id,
                event_type="task_failed",
                title=f"后台任务执行失败：{task.title}",
                content=f"任务 #{task.id} 连续重试 {task.retry_count} 次后仍执行异常（{task.last_error}），已暂停并标记失败。",
                dedup_key=f"task_failed:{task.id}:{task.retry_count}",
                payload={"taskId": task.id, "error": task.last_error},
            )
        else:
            backoff_seconds = min(3600, 30 * (2 ** (task.retry_count - 1)))
            task.next_run_at = now_dt + timedelta(seconds=backoff_seconds)
        logger.exception("主动式后台任务执行失败: task_id=%s retry=%s", task.id, task.retry_count)
        return {
            "taskId": task.id,
            "status": task.status,
            "triggered": 0,
            "retryCount": task.retry_count,
            "error": task.last_error,
        }


def run_user_task_immediately(db: Session, user_id: int, task_id: int) -> dict:
    task = (
        db.query(AgentWatchTask)
        .filter(AgentWatchTask.id == task_id, AgentWatchTask.user_id == user_id)
        .first()
    )
    if task is None:
        raise BusinessException(code=404, message=f"未找到属于当前用户的后台任务 #{task_id}")
    if task.status != "active":
        raise BusinessException(
            code=400,
            message=f"任务 #{task.id} 当前状态为「{TASK_STATUS_NAMES.get(task.status, task.status)}」，无法立即执行",
        )
    res = run_single_task(db, task, now_china())
    db.commit()
    db.refresh(task)
    return {"result": res, "task": serialize_task(task)}


def enqueue_domain_event(
    db: Session,
    event_type: str,
    payload: dict,
    *,
    max_retries: int = EVENT_MAX_RETRIES,
) -> ProactiveEventLog:
    """Transactional Outbox：在当前业务事务内写入领域事件记录（不提前 commit）。

    调用方提交业务事务时，业务变更与事件记录原子落库；若业务回滚，事件一并回滚；
    若提交后即时消费失败或进程崩溃，后台调度器会自动按指数退避策略补偿处理。
    """
    ev = ProactiveEventLog(
        event_type=event_type,
        payload_json=json.dumps(payload, ensure_ascii=False),
        status="pending",
        retry_count=0,
        max_retries=max(1, int(max_retries)),
        next_retry_at=None,
    )
    db.add(ev)
    db.flush()
    return ev


def _process_single_outbox_event(
    db: Session, ev: ProactiveEventLog, now_dt: datetime
) -> dict:
    """消费单条 Outbox 领域事件：使用 savepoint 隔离业务副作用，失败后按指数退避安排重试，超限转死信。"""
    if ev.status in ("processed", "dead_letter"):
        return {"eventId": ev.id, "status": ev.status, "processed": False, "skipped": True, "triggered": 0}

    payload = _parse_json(ev.payload_json, {})
    was_retry = ev.status == "failed" or int(ev.retry_count or 0) > 0
    try:
        with db.begin_nested():
            res = _handle_domain_event(db, ev.event_type, payload, now_dt)
        ev.status = "processed"
        ev.processed_at = now_dt
        ev.error_message = None
        ev.next_retry_at = None
        return {
            "eventId": ev.id,
            "status": "processed",
            "processed": True,
            "retried": was_retry,
            "triggered": int(res.get("triggered", 0)),
        }
    except Exception as exc:
        ev.retry_count = int(ev.retry_count or 0) + 1
        ev.error_message = f"{type(exc).__name__}: {exc}"[:500]
        max_r = int(ev.max_retries or EVENT_MAX_RETRIES)
        if ev.retry_count >= max_r:
            ev.status = "dead_letter"
            ev.next_retry_at = None
            logger.error(
                "领域事件达到最大重试次数，已转入死信队列待排查: event_id=%s type=%s retries=%s/%s err=%s",
                ev.id,
                ev.event_type,
                ev.retry_count,
                max_r,
                ev.error_message,
            )
        else:
            ev.status = "failed"
            backoff_seconds = min(
                EVENT_MAX_BACKOFF_SECONDS,
                EVENT_BASE_BACKOFF_SECONDS * (2 ** (ev.retry_count - 1)),
            )
            ev.next_retry_at = now_dt + timedelta(seconds=backoff_seconds)
            logger.exception(
                "领域事件处理失败，将于 %s 秒后自动补偿重试: event_id=%s type=%s retry=%s/%s",
                backoff_seconds,
                ev.id,
                ev.event_type,
                ev.retry_count,
                max_r,
            )
        return {
            "eventId": ev.id,
            "status": ev.status,
            "processed": False,
            "retried": was_retry,
            "triggered": 0,
            "retryCount": ev.retry_count,
            "nextRetryAt": ev.next_retry_at.isoformat(timespec="seconds") if ev.next_retry_at else None,
            "error": ev.error_message,
        }


def process_outbox_event(
    db: Session, event_id: int, *, now_dt: datetime | None = None
) -> dict:
    """按事件 ID 幂等消费单条 Outbox 事件（MySQL/PG 使用 SKIP LOCKED 防并发重复消费）。"""
    now_dt = now_dt or now_china()
    q = db.query(ProactiveEventLog).filter(ProactiveEventLog.id == event_id)
    if db.bind is not None and db.bind.dialect.name != "sqlite":
        q = q.with_for_update(skip_locked=True)
    ev = q.first()
    if ev is None:
        return {"eventId": event_id, "status": "skipped", "processed": False, "triggered": 0}
    res = _process_single_outbox_event(db, ev, now_dt)
    db.commit()
    return res


def process_outbox_event_isolated(event_id: int) -> None:
    """业务提交后的低延迟即时消费包装器：独立会话运行，失败不影响已提交主业务，由调度器自动补偿重试。"""
    try:
        with SessionLocal() as db:
            process_outbox_event(db, event_id)
    except Exception:
        logger.exception("即时消费 Outbox 事件异常（已保留在发件箱等待后台补偿重试）: event_id=%s", event_id)


def process_due_tasks(db: Session, *, now_dt: datetime | None = None, limit: int = 50) -> dict:
    """扫描并执行所有到期 Outbox 事件（含失败退避重试）及持久化后台任务。支持服务重启后自动续跑。"""
    now_dt = now_dt or now_china()
    # 1. 先处理待消费与到达重试时间的失败 Outbox 事件（dead_letter 不再自动重试）
    due_events_q = (
        db.query(ProactiveEventLog)
        .filter(
            or_(
                ProactiveEventLog.status == "pending",
                and_(
                    ProactiveEventLog.status == "failed",
                    ProactiveEventLog.retry_count < ProactiveEventLog.max_retries,
                    or_(
                        ProactiveEventLog.next_retry_at.is_(None),
                        ProactiveEventLog.next_retry_at <= now_dt,
                    ),
                ),
            )
        )
        .order_by(ProactiveEventLog.id.asc())
        .limit(20)
    )
    if db.bind is not None and db.bind.dialect.name != "sqlite":
        due_events_q = due_events_q.with_for_update(skip_locked=True)

    due_events = due_events_q.all()
    events_processed = 0
    events_retried = 0
    events_failed = 0
    events_dead_letter = 0
    event_triggered = 0
    for ev in due_events:
        res = _process_single_outbox_event(db, ev, now_dt)
        if res.get("processed"):
            events_processed += 1
            event_triggered += int(res.get("triggered", 0))
            if res.get("retried"):
                events_retried += 1
        elif res.get("status") == "dead_letter":
            events_dead_letter += 1
        elif res.get("status") == "failed":
            events_failed += 1

    # 2. 扫描并执行所有到期（或已过期）的持久化后台任务
    query = (
        db.query(AgentWatchTask)
        .filter(
            AgentWatchTask.status == "active",
            or_(
                AgentWatchTask.next_run_at <= now_dt,
                AgentWatchTask.expires_at <= now_dt,
            ),
        )
        .order_by(AgentWatchTask.next_run_at.asc(), AgentWatchTask.id.asc())
        .limit(limit)
    )
    # 在 MySQL/PG 上启用 SKIP LOCKED 防止多实例重复执行同一任务；SQLite 自动回退普通查询
    if db.bind is not None and db.bind.dialect.name != "sqlite":
        query = query.with_for_update(skip_locked=True)

    tasks = query.all()
    checked = 0
    task_triggered = 0
    for task in tasks:
        res = run_single_task(db, task, now_dt)
        checked += 1
        task_triggered += res.get("triggered", 0)

    db.commit()
    return {
        "checked": checked,
        "triggered": task_triggered + event_triggered,
        "taskTriggered": task_triggered,
        "eventTriggered": event_triggered,
        "eventsProcessed": events_processed,
        "eventsRetried": events_retried,
        "eventsFailed": events_failed,
        "eventsDeadLetter": events_dead_letter,
    }


def _handle_domain_event(
    db: Session, event_type: str, payload: dict, now_dt: datetime
) -> dict:
    """事件驱动核心分发器：业务状态变化时立即唤醒相关订阅任务或推送故障预警。"""
    triggered = 0
    if event_type == "reservation_released":
        released_date = payload.get("date")
        tasks = (
            db.query(AgentWatchTask)
            .filter(
                AgentWatchTask.status == "active",
                AgentWatchTask.task_type == "slot_watch",
                AgentWatchTask.expires_at > now_dt,
            )
            .all()
        )
        for task in tasks:
            cond = _parse_json(task.conditions_json, {})
            d_from = cond.get("date_from")
            d_to = cond.get("date_to") or d_from
            if released_date and d_from and d_to and not (d_from <= released_date <= d_to):
                continue
            res = run_single_task(db, task, now_dt)
            triggered += res.get("triggered", 0)

    elif event_type == "reservation_reviewed":
        target_user_id = payload.get("user_id")
        target_res_id = payload.get("reservation_id")
        tasks = (
            db.query(AgentWatchTask)
            .filter(
                AgentWatchTask.status == "active",
                AgentWatchTask.task_type == "review_watch",
                AgentWatchTask.user_id == target_user_id,
                AgentWatchTask.expires_at > now_dt,
            )
            .all()
        )
        for task in tasks:
            cond = _parse_json(task.conditions_json, {})
            if cond.get("reservation_id") in (None, target_res_id):
                res = run_single_task(db, task, now_dt, event_payload=payload)
                triggered += res.get("triggered", 0)

        # 如果被管理员拒绝，也会释放原占用时段 -> 同步唤醒候补监控任务
        if payload.get("status") == 2 and payload.get("date"):
            sub = _handle_domain_event(db, "reservation_released", payload, now_dt)
            triggered += sub.get("triggered", 0)

    elif event_type == "coordination_handled":
        target_user_id = payload.get("user_id")
        req_id = payload.get("request_id")
        req_status = payload.get("status")
        if target_user_id and req_id and req_status in (1, 2):
            decision = "已同意" if req_status == 1 else "已拒绝"
            title_text = (payload.get("title") or "资源协调申请").strip()
            res_part = (
                f"（关联预约 #{payload['reservation_id']}）"
                if payload.get("reservation_id")
                else ""
            )
            reply_part = (
                f"\n管理员回复：{payload['admin_reply']}"
                if (payload.get("admin_reply") or "").strip()
                else ""
            )
            _, created = emit_notification(
                db,
                user_id=int(target_user_id),
                task_id=None,
                event_type="coordination_result",
                title=f"资源协调申请{decision}：#{req_id} {title_text}"[:120],
                content=(
                    f"你提交的资源协调申请 #{req_id}「{title_text}」{res_part}"
                    f"已由管理员处理，结果为「{decision}」。{reply_part}"
                ),
                dedup_key=f"coordination_result:{target_user_id}:{req_id}:{req_status}",
                payload={
                    "requestId": req_id,
                    "reservationId": payload.get("reservation_id"),
                    "requestType": payload.get("request_type"),
                    "status": req_status,
                    "statusName": decision,
                    "adminReply": payload.get("admin_reply"),
                },
            )
            if created:
                triggered += 1

    elif event_type in ("equipment_disrupted", "lab_disrupted"):
        # 1. 立即执行所有活跃的故障监控任务
        watch_tasks = (
            db.query(AgentWatchTask)
            .filter(
                AgentWatchTask.status == "active",
                AgentWatchTask.task_type == "disruption_watch",
                AgentWatchTask.expires_at > now_dt,
            )
            .all()
        )
        for task in watch_tasks:
            res = run_single_task(db, task, now_dt)
            triggered += res.get("triggered", 0)

        # 2. 对受此次故障/关闭影响的未结束有效预约，主动推送站内预警（同一 dedup_key 与任务通知完全去重）
        today_str = now_dt.strftime("%Y-%m-%d")
        now_hhmm = now_dt.strftime("%H:%M")
        q = (
            db.query(Reservation)
            .options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
            .filter(
                Reservation.status.in_([0, 1]),
                or_(
                    Reservation.date > today_str,
                    and_(Reservation.date == today_str, Reservation.end_time > now_hhmm),
                ),
            )
        )
        if event_type == "equipment_disrupted" and payload.get("equipment_id"):
            q = q.filter(Reservation.equipment_id == payload["equipment_id"])
        elif event_type == "lab_disrupted" and payload.get("lab_id"):
            q = q.filter(Reservation.lab_id == payload["lab_id"])

        for res_row in q.all():
            issues = _evaluate_resource_issues(res_row, now_dt)
            if not issues:
                continue
            issue_codes = ",".join(sorted(i["code"] for i in issues))
            issue_text = "；".join(i["message"] for i in issues)
            dedup_key = f"disruption:{res_row.user_id}:{res_row.id}:{issue_codes}"
            lab_name = res_row.lab.name if res_row.lab else f"实验室#{res_row.lab_id}"
            _, created = emit_notification(
                db,
                user_id=res_row.user_id,
                task_id=None,
                event_type="equipment_disruption",
                title=f"预约资源异常通知：#{res_row.id} {lab_name}",
                content=(
                    f"你的预约 #{res_row.id}（{res_row.date} {res_row.start_time}–{res_row.end_time}）"
                    f"受到最新变更影响：{issue_text}。系统未自动取消原预约，请在 AI 助手中查看替代方案或发起换机协调申请。"
                ),
                dedup_key=dedup_key,
                payload={"reservationId": res_row.id, "issues": issues},
            )
            if created:
                triggered += 1

    return {"triggered": triggered}


def dispatch_business_event(
    db: Session,
    event_type: str,
    payload: dict,
    *,
    now_dt: datetime | None = None,
) -> dict:
    """写入 Outbox 事件日志并立即尝试消费（失败后自动进入指数退避补偿队列）。"""
    now_dt = now_dt or now_china()
    ev = enqueue_domain_event(db, event_type, payload)
    res = _process_single_outbox_event(db, ev, now_dt)
    db.commit()
    return res


def dispatch_business_event_isolated(event_type: str, payload: dict) -> None:
    """故障隔离包装器：独立数据库会话触发事件，任何异常绝不影响主业务提交。"""
    try:
        with SessionLocal() as db:
            dispatch_business_event(db, event_type, payload)
    except Exception:
        logger.exception("隔离触发主动式领域事件失败（已忽略，不影响主业务）: %s", event_type)


async def run_proactive_scheduler_loop(interval_seconds: int = 30):
    """FastAPI 后台持久化任务定时调度循环。"""
    while True:
        try:
            def _tick():
                with SessionLocal() as db:
                    return process_due_tasks(db)

            stats = await asyncio.to_thread(_tick)
            if (
                stats["checked"]
                or stats["eventsProcessed"]
                or stats["eventsFailed"]
                or stats["eventsDeadLetter"]
            ):
                logger.info(
                    "主动式后台调度完成: checked=%s triggered=%s events=%s retried=%s failed=%s dead_letter=%s",
                    stats["checked"],
                    stats["triggered"],
                    stats["eventsProcessed"],
                    stats["eventsRetried"],
                    stats["eventsFailed"],
                    stats["eventsDeadLetter"],
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("主动式后台调度循环异常，稍后重试")

        await asyncio.sleep(interval_seconds)
