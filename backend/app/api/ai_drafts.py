"""AI 草稿状态机与推荐方案一键选定路由：confirm-draft / dismiss-draft / select-recommendation。"""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends
from langchain_core.messages import AIMessage
from sqlalchemy.orm import Session, joinedload

from app.ai import agent as agent_mod
from app.common.exception import BusinessException
from app.common.response import Response
from app.database import SessionLocal, get_db
from app.dependencies.auth import get_current_user
from app.models.ai_session import AiCheckpointOutbox, AiMessage
from app.models.reservation import Reservation, ReservationIdempotency
from app.models.user import User
from app.schemas.ai import SelectRecommendationRequest
from app.services.ai_memory_service import learn_from_confirmed_reservation_isolated
from app.services.ai_session_service import (
    _build_confirmed_response_from_outbox,
    _format_reservation_receipt,
    _get_session_lock,
    _get_user_session_or_404,
    _parse_json_field,
    _resolve_message_session_id_or_404,
    _serialize_message,
    _supersede_pending_drafts,
    sync_pending_outbox_for_session,
)
from app.services.reservation_service import validate_reservation_rules
from app.utils.time_utils import now_china

logger = logging.getLogger("uvicorn.error")
router = APIRouter()


@router.post("/messages/{message_id}/confirm-draft")
async def confirm_draft(
    message_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """权威草稿确认接口：先持会话锁再开行锁事务，单事务完成状态机流转、业务执行、回执与 Outbox 落盘，随后解耦学习偏好并同步 Checkpointer。"""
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
    """用户一键选择结构化推荐卡片：持会话锁实时复核资源可用性与人数约束，生成权威待确认草稿并同步 Checkpointer。"""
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
