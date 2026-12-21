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
from app.models.reservation import (
    CoordinationRequest,
    Reservation,
    ReservationIdempotency,
)
from app.models.user import User
from app.schemas.ai import SelectRecommendationRequest
from app.services.ai_memory_service import learn_from_confirmed_reservation_isolated
from app.services.proactive_service import (
    enqueue_domain_event,
    process_outbox_event_isolated,
)
from app.services.ai_session_service import (
    _build_confirmed_response_from_outbox,
    _format_reservation_receipt,
    _get_session_lock,
    _latest_plan_or_draft,
    _get_user_session_or_404,
    _parse_json_field,
    _read_plan,
    _resolve_message_session_id_or_404,
    _serialize_message,
    _supersede_pending_drafts,
    sync_pending_outbox_for_session,
)
from app.services.reservation_service import ReservationConflict, require_unfinished, validated_draft
from app.services.reservation_recovery import recover_plan
from app.utils.time_utils import now_china

logger = logging.getLogger("uvicorn.error")
router = APIRouter()


def _close_recovery(db, session_id, draft_id):
    """重试原方案成功或主动放弃后，关闭仍绑定这张草稿的恢复卡片。"""
    latest = _latest_plan_or_draft(db, session_id)
    if latest and latest.recommendations_json:
        _, plan = _read_plan(latest)
        if ((plan or {}).get("recovery") or {}).get("draftMessageId") == draft_id:
            latest.recommendations_json = "[]"


def _save_recovery(db, source_id, session_id, user_id, data, failure, confirming):
    # 先释放确认路径的资源行锁，再从新的事务读取最新库存。
    db.rollback()
    source = db.query(AiMessage).filter_by(id=source_id, session_id=session_id).with_for_update().first()
    session = _get_user_session_or_404(db, session_id, user_id)
    latest = _latest_plan_or_draft(db, session_id)
    if not source or not latest or (confirming and source.draft_status != "pending"):
        return
    old_cards, old_plan = _read_plan(latest)
    previous = (old_plan or {}).get("recovery") or {}
    if latest.id != source_id and not (confirming and previous.get("draftMessageId") == source_id):
        return
    draft_id = source_id if confirming else previous.get("draftMessageId")
    result = recover_plan(db, data, failure, source_id=source_id, draft_id=draft_id, user_id=user_id)
    plan, cards = result["planning"], result["recommendations"]
    # 同一张草稿反复点击，结果未变时复用原消息与候选版本。
    def snapshot(rows):
        return [{k: v for k, v in r.items() if k != "candidate_id"} for r in rows]

    if previous == plan["recovery"] and snapshot(old_cards) == snapshot(cards) and latest.content == result["message"]:
        reply = latest
    else:
        reply = AiMessage(session_id=session_id, role="assistant", content=result["message"],
                          recommendations_json=json.dumps({"cards": cards, "planning": plan},
                                                          ensure_ascii=False, separators=(",", ":")))
        db.add(reply)
        session.update_time = now_china()
        db.flush()
    payload = _serialize_message(reply)
    db.commit()
    failure.data = {**plan["recovery"], "recoveryMessage": payload}


def _check_or_recover(db, msg, user_id, data, *, confirming=False):
    """在任何写入前复核。只处理明确的资源冲突，保留原业务错误码和失败语义。"""
    try:
        return validated_draft(db, data, user_id, for_update=confirming)
    except ReservationConflict as failure:
        try:
            _save_recovery(db, msg.id, msg.session_id, user_id, data, failure, confirming)
        except Exception:
            db.rollback()
            logger.exception("生成预约备选失败，保留原有错误和草稿")
        raise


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
        coord_draft = _parse_json_field(msg.coordination_draft_json, None)
        if (
            res_draft is None
            and can_draft is None
            and coord_draft is None
        ) or msg.draft_status is None:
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
        released_event_payload: dict | None = None
        group_ids = []
        cancelled_original_id: int | None = None
        coord_request_id: int | None = None
        task_type = (
            "resource_coordination"
            if coord_draft is not None
            else (
                "reservation_reschedule"
                if isinstance(res_draft, dict)
                and isinstance(res_draft.get("reschedule_from"), dict)
                else (
                    "reservation_booking"
                    if res_draft is not None
                    else "reservation_cancellation"
                )
            )
        )
        reservation = None
        if res_draft and res_draft.get("items"):
            # 草稿行锁串行化并发确认。整组只生成一份回执，提交和 Outbox 在同一个事务。
            checked = _check_or_recover(db, msg, current_user.id, res_draft, confirming=True)
            receipts = []
            for index, row in enumerate(checked["items"]):
                reservation = Reservation(
                    user_id=current_user.id, lab_id=row["lab_id"], equipment_id=row.get("equipment_id"),
                    date=row["date"], start_time=row["start_time"], end_time=row["end_time"],
                    remark=row["remark"], status=0)
                db.add(reservation)
                db.flush()
                group_ids.append(reservation.id)
                db.add(ReservationIdempotency(
                    idempotency_key=f"ai_msg_{msg.id}_{index}", user_id=current_user.id,
                    reservation_id=reservation.id))
                receipts.append(f"#{reservation.id} {row['date']} {row['start_time']}–{row['end_time']} "
                                f"{row['lab_name']} · {row.get('equipment_name') or '整间实验室'}")
            success_msg = f"已一次提交 {len(group_ids)} 笔申请，请等待逐笔审核"
            receipt = "\n".join([success_msg, *receipts])
        elif res_draft is not None:
            reschedule_from = res_draft.get("reschedule_from")
            orig_res = None
            cancel_original = False
            orig_id = None
            if isinstance(reschedule_from, dict):
                orig_id = int(reschedule_from["reservation_id"])
                cancel_original = bool(reschedule_from.get("cancel_original", True))
                orig_res = (
                    db.query(Reservation)
                    .options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
                    .filter(
                        Reservation.id == orig_id,
                        Reservation.user_id == current_user.id,
                    )
                    .with_for_update()
                    .first()
                )
                if orig_res is None:
                    raise BusinessException(code=404, message=f"原预约 #{orig_id} 不存在或不属于当前用户")
                if orig_res.status not in (0, 1):
                    raise BusinessException(
                        code=400,
                        message=f"原预约 #{orig_id} 状态已变更，无法继续改期，未创建新预约",
                    )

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
                checked = _check_or_recover(db, msg, current_user.id, res_draft, confirming=True)
                reservation = Reservation(
                    user_id=current_user.id,
                    lab_id=checked["lab_id"],
                    equipment_id=res_draft.get("equipment_id"),
                    date=checked["date"],
                    start_time=checked["start_time"],
                    end_time=checked["end_time"],
                    remark=checked["remark"],
                    status=0,
                    rescheduled_from_id=orig_id,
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
                if orig_res is not None and cancel_original:
                    orig_res.status = 3
                    cancelled_original_id = orig_res.id
                    released_event_payload = {
                        "reservation_id": orig_res.id,
                        "lab_id": orig_res.lab_id,
                        "equipment_id": orig_res.equipment_id,
                        "date": orig_res.date,
                        "start_time": orig_res.start_time,
                        "end_time": orig_res.end_time,
                    }
                lab_name = checked["lab_name"]
                eq_name = checked.get("equipment_name")

            if orig_res is not None:
                orig_note = (
                    f"原预约 #{orig_res.id} 已同步取消。"
                    if cancel_original
                    else f"原预约 #{orig_res.id} 已按要求保留。"
                )
                receipt = "\n".join(
                    [
                        f"改期申请已提交，新预约编号：{reservation.id}（待审核）。{orig_note}",
                        f"新实验室：{lab_name}",
                        *([f"新设备：{eq_name}"] if eq_name else []),
                        f"新日期：{reservation.date}",
                        f"新时段：{reservation.start_time} 至 {reservation.end_time}",
                        "状态：待审核。可以到“我的预约”中查看最新进度。",
                    ]
                )
                success_msg = (
                    "改期申请已提交，原预约已同步取消"
                    if cancel_original
                    else "新预约申请已提交，原预约已保留"
                )
            else:
                receipt = _format_reservation_receipt(
                    reservation, lab_name, eq_name, action="create"
                )
                success_msg = "预约提交成功，请等待审核"

            learn_payload = {
                "user_id": current_user.id,
                "lab_name": lab_name,
                "equipment_name": eq_name,
                "start_time": reservation.start_time,
                "end_time": reservation.end_time,
                "remark": reservation.remark,
            }
        elif coord_draft is not None:
            coord_idem_key = f"ai_coord_{msg.id}"
            existing_coord = (
                db.query(CoordinationRequest)
                .filter(
                    CoordinationRequest.idempotency_key == coord_idem_key,
                    CoordinationRequest.user_id == current_user.id,
                )
                .first()
            )
            if existing_coord is None:
                linked_res_id = coord_draft.get("reservation_id")
                if linked_res_id is not None:
                    owned = (
                        db.query(Reservation.id)
                        .filter(
                            Reservation.id == int(linked_res_id),
                            Reservation.user_id == current_user.id,
                        )
                        .first()
                    )
                    if owned is None:
                        raise BusinessException(
                            code=404, message=f"关联预约 #{linked_res_id} 不存在或不属于当前用户"
                        )
                existing_coord = CoordinationRequest(
                    user_id=current_user.id,
                    reservation_id=int(linked_res_id) if linked_res_id is not None else None,
                    request_type=coord_draft["request_type"],
                    title=coord_draft.get("title") or coord_draft.get("request_type_name") or "资源协调申请",
                    reason=coord_draft["reason"],
                    desired_change=coord_draft.get("desired_change") or None,
                    status=0,
                    idempotency_key=coord_idem_key,
                )
                db.add(existing_coord)
                db.flush()
            coord_request_id = existing_coord.id
            res_part = (
                f"关联预约：#{existing_coord.reservation_id}"
                if existing_coord.reservation_id
                else "关联预约：无"
            )
            receipt = "\n".join(
                [
                    f"资源协调申请已提交，申请编号：#{existing_coord.id}。",
                    f"申请类型：{coord_draft.get('request_type_name', existing_coord.request_type)}",
                    res_part,
                    f"说明：{existing_coord.reason}",
                    *(
                        [f"期望方案：{existing_coord.desired_change}"]
                        if existing_coord.desired_change
                        else []
                    ),
                    "当前状态：待管理员处理（提交协调申请不代表已完成换机或审批通过）。",
                ]
            )
            success_msg = "资源协调申请已提交，请等待管理员处理"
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

            require_unfinished(reservation)
            reservation.status = 3
            released_event_payload = {
                "reservation_id": reservation.id,
                "lab_id": reservation.lab_id,
                "equipment_id": reservation.equipment_id,
                "date": reservation.date,
                "start_time": reservation.start_time,
                "end_time": reservation.end_time,
            }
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

        _close_recovery(db, session.id, msg.id)
        msg.draft_status = "confirmed"
        receipt_msg = AiMessage(
            session_id=session.id,
            role="assistant",
            content=receipt,
        )
        db.add(receipt_msg)
        db.flush()

        primary_id = (
            group_ids[0]
            if group_ids
            else (reservation.id if reservation is not None else None)
        )
        completed_state_patch = {
            "active_draft": None,
            "recommendations": [],
            "constraints": {},
            "active_task": {
                "type": task_type,
                "stage": "completed",
                "reservation_id": primary_id,
                "reservation_ids": group_ids,
                "cancelled_original_id": cancelled_original_id,
                "coordination_request_id": coord_request_id,
            },
        }
        db.add(
            AiCheckpointOutbox(
                session_id=session.id,
                source_message_id=msg.id,
                thread_id=session.thread_id,
                reservation_id=primary_id,
                receipt_message_id=receipt_msg.id,
                content=receipt,
                state_patch_json=json.dumps(completed_state_patch, ensure_ascii=False),
                synced=0,
            )
        )
        session.update_time = now_china()
        outbox_event = (
            enqueue_domain_event(db, "reservation_released", released_event_payload)
            if released_event_payload is not None
            else None
        )
        db.commit()

        if learn_payload is not None:
            learn_from_confirmed_reservation_isolated(**learn_payload)
        if outbox_event is not None:
            process_outbox_event_isolated(outbox_event.id)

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
        coord_draft = _parse_json_field(msg.coordination_draft_json, None)
        if (
            res_draft is None
            and can_draft is None
            and coord_draft is None
        ) or msg.draft_status is None:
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

        _close_recovery(db, session.id, msg.id)
        msg.draft_status = "cancelled"
        dismissed_state_patch = {
            "active_draft": None,
            "recommendations": [],
            "constraints": {},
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
        latest = _latest_plan_or_draft(db, session.id)
        if latest is None or latest.id != msg.id:
            raise BusinessException(code=409, message="该组推荐已过期，请选择最新方案或重新规划")
        recs, planning = _read_plan(msg)
        if not isinstance(recs, list) or not recs:
            raise BusinessException(code=400, message="该消息不包含可选择的推荐方案")

        picked = next(
            (item for item in recs if isinstance(item, dict) and item.get("rank") == data.rank),
            None,
        )
        if picked is None:
            raise BusinessException(code=404, message=f"未找到序号为 {data.rank} 的推荐方案")

        if data.candidate_id and data.candidate_id != picked.get("candidate_id"):
            raise BusinessException(code=409, message="方案标识与序号不匹配，请刷新后重试")
        draft_dict = _check_or_recover(db, msg, current_user.id, {
            **picked, "remark": data.remark or picked.get("remark", ""),
            "plan_query": (planning or {}).get("query") or picked.get("plan_query"),
        })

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

        if isinstance(draft_dict.get("reschedule_from"), dict):
            rf = draft_dict["reschedule_from"]
            action_tip = (
                f"确认后将提交新申请并同步取消原预约 #{rf['reservation_id']}（新时段校验失败则原单保留）。"
                if rf.get("cancel_original", True)
                else f"确认后将提交新申请，同时保留原预约 #{rf['reservation_id']}。"
            )
            lines = [
                f"已为你选中替代方案 {data.rank}，整理安全改期待确认资料如下：",
                f"- 原预约：#{rf['reservation_id']} {rf.get('lab_name')} "
                + (f"· {rf['equipment_name']} " if rf.get("equipment_name") else "")
                + f"({rf.get('date')} {rf.get('start_time')}–{rf.get('end_time')})",
                f"- 新实验室：{draft_dict['lab_name']}",
                *([f"- 新设备：{draft_dict['equipment_name']}"] if draft_dict.get("equipment_name") else ["- 类型：仅预约实验室"]),
                f"- 新日期：{draft_dict['date']}",
                f"- 新时段：{draft_dict['start_time']}–{draft_dict['end_time']}",
                f"- 备注：{draft_dict['remark'] or '无'}",
                "",
                f"当前**尚未取消原预约或提交新申请**。{action_tip}请核对下方卡片后点击「确认改期并提交」。",
            ]
        elif draft_dict.get("items"):
            lines = [f"已选中方案 {data.rank}，共 {len(draft_dict['items'])} 笔，尚未提交。"]
            lines.extend(f"- {i['date']} {i['start_time']}–{i['end_time']} {i['lab_name']} · "
                         f"{i.get('equipment_name') or '整间实验室'}" for i in draft_dict["items"])
            lines.append("请核对整组。确认时一次性提交，管理员逐笔审核。")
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
                        "recommendations": [],
                        "constraints": {},
                        "active_draft": {"draft_type": "reservation", **draft_dict},
                        "active_task": {
                            "type": (
                                "reservation_reschedule"
                                if isinstance(draft_dict.get("reschedule_from"), dict)
                                else "reservation_booking"
                            ),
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
