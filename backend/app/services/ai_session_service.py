"""AI 会话锁、消息序列化、草稿替代治理与 Transactional Outbox 记忆补偿服务。"""

from __future__ import annotations

import asyncio
import json
import logging

from langchain_core.messages import AIMessage
from sqlalchemy.orm import Session, joinedload

from app.ai import agent as agent_mod
from app.ai.task_context import build_task_context_from_state
from app.common.exception import BusinessException
from app.database import SessionLocal
from app.models.ai_session import AiCheckpointOutbox, AiMessage, AiSession
from app.models.reservation import CoordinationRequest, Reservation
from app.services.ai_memory_service import get_user_memory
from app.services.reservation_lifecycle import serialize_coordination
from app.utils.time_utils import now_china

logger = logging.getLogger("uvicorn.error")

RESERVATION_STATUS_NAMES = {
    0: "待审核",
    1: "已通过",
    2: "已拒绝",
    3: "已取消",
}

_session_locks: dict[int, asyncio.Lock] = {}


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


def _serialize_session(s: AiSession) -> dict:
    return {
        "id": s.id,
        "title": s.title,
        "createTime": s.create_time.isoformat() if s.create_time else None,
        "updateTime": s.update_time.isoformat() if s.update_time else None,
    }


def _read_plan(m: AiMessage):
    """兼容旧版直接保存的推荐数组，新版一起保存可重排的条件和逐日结果。"""
    data = _parse_json_field(m.recommendations_json, [])
    if isinstance(data, dict):
        return data.get("cards", []), data.get("planning")
    return (data if isinstance(data, list) else []), None


def _serialize_message(m: AiMessage) -> dict:
    cards, planning = _read_plan(m)
    return {
        "id": m.id,
        "role": m.role,
        "content": m.content,
        "sources": _parse_json_field(m.sources_json, []),
        "toolSteps": _parse_json_field(m.tool_steps_json, []),
        "reservationDraft": _parse_json_field(m.reservation_draft_json, None),
        "cancellationDraft": _parse_json_field(m.cancellation_draft_json, None),
        "coordinationDraft": _parse_json_field(m.coordination_draft_json, None),
        "charts": _parse_json_field(m.charts_json, []),
        "attachments": _parse_json_field(m.attachments_json, []),
        "recommendations": cards,
        "planning": planning,
        "recommendationsUpdated": m.recommendations_json is not None,
        "draftStatus": m.draft_status,
        "createTime": m.create_time.isoformat() if m.create_time else None,
    }


def _supersede_pending_drafts(db: Session, session_id: int) -> None:
    """当同一会话产生新的待确认草稿时，将旧的未确认草稿标记为 superseded，防止误确认过期卡片。"""
    db.query(AiMessage).filter(
        AiMessage.session_id == session_id,
        AiMessage.draft_status == "pending",
    ).update({"draft_status": "superseded"}, synchronize_session=False)


def _save_assistant_message(session_id: int, result_data: dict) -> int:
    """将本轮 AI 回复、来源、工具步骤与草稿卡片存入 MySQL。"""
    has_draft = bool(
        result_data.get("reservationDraft")
        or result_data.get("cancellationDraft")
        or result_data.get("coordinationDraft")
    )
    with SessionLocal() as db:
        planning = result_data.get("planning")
        if has_draft or (planning and planning.get("replan")):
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
            coordination_draft_json=(
                json.dumps(result_data["coordinationDraft"], ensure_ascii=False)
                if result_data.get("coordinationDraft")
                else None
            ),
            charts_json=(
                json.dumps(result_data["charts"], ensure_ascii=False)
                if result_data.get("charts")
                else None
            ),
            recommendations_json=(
                json.dumps({"cards": result_data["recommendations"], "planning": planning},
                           ensure_ascii=False, separators=(",", ":"))
                if result_data.get("recommendations") or result_data.get("recommendationsUpdated")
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
    """将 MySQL 事务发件箱（Outbox）中未同步的权威回执与状态补丁按序补写到 LangGraph Checkpointer。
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
    coordination_info = None
    cancelled_original_id = None
    receipt = outbox.content if outbox else "该草稿已确认提交。"

    group = []
    patch = _parse_json_field(outbox.state_patch_json, {}) if outbox else {}
    task_info = (patch or {}).get("active_task") or {}
    cancelled_original_id = task_info.get("cancelled_original_id")
    coord_id = task_info.get("coordination_request_id")
    if coord_id is not None:
        coord_row = (
            db.query(CoordinationRequest)
            .options(
                joinedload(CoordinationRequest.reservation).joinedload(Reservation.lab),
                joinedload(CoordinationRequest.reservation).joinedload(Reservation.equipment),
            )
            .filter(CoordinationRequest.id == coord_id)
            .first()
        )
        if coord_row is not None:
            coordination_info = serialize_coordination(coord_row)

    if outbox and outbox.reservation_id is not None:
        ids = task_info.get("reservation_ids") or [outbox.reservation_id]
        rows = (db.query(Reservation).options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
                .filter(Reservation.id.in_(ids)).order_by(Reservation.id).all())
        for res in rows:
            group.append({
                "id": res.id, "status": res.status,
                "statusName": RESERVATION_STATUS_NAMES.get(res.status, "未知状态"),
                "date": res.date, "startTime": res.start_time, "endTime": res.end_time,
                "labId": res.lab_id, "labName": res.lab.name if res.lab else "",
                "equipmentId": res.equipment_id,
                "equipmentName": res.equipment.name if res.equipment else None,
                "rescheduledFromId": res.rescheduled_from_id,
            })
        if group:
            reservation_info = group[0]
        if len(ids) == 1 and rows and task_info.get("type") not in (
            "reservation_reschedule",
            "resource_coordination",
        ):
            res = rows[0]
            if idempotent:
                receipt = _format_reservation_receipt(
                    res,
                    reservation_info["labName"],
                    reservation_info["equipmentName"],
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
        "reservations": group,
        "cancelledOriginalId": cancelled_original_id,
        "coordinationRequest": coordination_info,
        "checkpointSynced": sync_res["pending"] == 0,
    }


def _latest_plan_or_draft(db: Session, session_id: int) -> AiMessage | None:
    """新规划（含无解）、新草稿均结束上一批候选；普通聊天不影响。"""
    return (db.query(AiMessage).filter(
        AiMessage.session_id == session_id,
        AiMessage.recommendations_json.is_not(None) | AiMessage.draft_status.is_not(None),
    ).order_by(AiMessage.id.desc()).first())


def _hydrate_pending_draft_from_db(session_id: int, graph_input: dict) -> None:
    """以 MySQL 最新 pending 草稿为准同步本轮工作记忆，确保极端故障下也不会出现过期草稿或草稿失忆。"""
    with SessionLocal() as db:
        latest = _latest_plan_or_draft(db, session_id)
        cards, planning = [], None
        if not latest or latest.draft_status is not None:
            graph_input.update(recommendations=[], constraints={})
        else:
            # 以用户实际收到的那版卡片为准，避免图已更新但消息保存失败时选错。
            cards, planning = _read_plan(latest)
            graph_input["recommendations"] = cards
            graph_input["constraints"] = (planning or {}).get("query", {})
        recovery = (planning or {}).get("recovery")
        if planning and not recovery:
            graph_input["active_task"] = {
                "type": "reservation_planning", "stage": "recommendations_ready" if cards else "no_match",
                "plan_message_id": latest.id,
            }
        if recovery:
            graph_input["active_task"] = {
                "type": "reservation_recovery", "stage": recovery["status"],
                "recovery": recovery, "draft_message_id": recovery.get("draftMessageId"),
                "plan_message_id": latest.id,
            }
        if planning and planning.get("reschedule_from"):
            if not recovery:
                graph_input["active_task"]["type"] = "reservation_reschedule"
            graph_input["active_task"].update(reschedule_from=planning["reschedule_from"],
                                              remark=planning.get("remark"))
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
            graph_input["task_context"] = build_task_context_from_state(graph_input).model_dump(mode="json")
            return
        res_draft = _parse_json_field(pending_msg.reservation_draft_json, None)
        can_draft = _parse_json_field(pending_msg.cancellation_draft_json, None)
        coord_draft = _parse_json_field(pending_msg.coordination_draft_json, None)
        if isinstance(res_draft, dict):
            graph_input["active_draft"] = {"draft_type": "reservation", **res_draft}
            if not planning:
                graph_input["active_task"] = {
                    "type": (
                        "reservation_reschedule"
                        if isinstance(res_draft.get("reschedule_from"), dict)
                        else "reservation_booking"
                    ),
                    "stage": "draft_pending",
                    "draft_message_id": pending_msg.id,
                }
        elif isinstance(can_draft, dict):
            graph_input["active_draft"] = {"draft_type": "cancellation", **can_draft}
            if not planning:
                graph_input["active_task"] = {
                    "type": "reservation_cancellation",
                    "stage": "draft_pending",
                    "draft_message_id": pending_msg.id,
                }
        elif isinstance(coord_draft, dict):
            graph_input["active_draft"] = {"draft_type": "coordination", **coord_draft}
            if not planning:
                graph_input["active_task"] = {
                    "type": "resource_coordination",
                    "stage": "draft_pending",
                    "draft_message_id": pending_msg.id,
                }
        graph_input["task_context"] = build_task_context_from_state(graph_input).model_dump(mode="json")


def _load_user_memory_for_chat(user_id: int) -> dict | None:
    try:
        with SessionLocal() as db:
            return get_user_memory(db, user_id)
    except Exception:
        logger.exception("加载用户长期偏好失败: user_id=%s", user_id)
        return None
