from app.schemas.reservation import (
    CoordinationCreateRequest,
    CoordinationHandleRequest,
    ReservationCreateRequest,
    ReservationReviewRequest,
)
from fastapi import APIRouter, Depends, Query, Header
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload
from app.common.exception import BusinessException
from app.common.response import Response
from app.models.user import User
from app.models.lab import Lab
from app.models.equipment import Equipment
from app.models.reservation import (
    CoordinationRequest,
    Reservation,
    ReservationIdempotency,
)
from app.database import get_db, SessionLocal
from app.dependencies.auth import get_current_user, get_current_admin
from app.services.proactive_service import (
    enqueue_domain_event,
    process_outbox_event_isolated,
)
from app.services.reservation_lifecycle import (
    COORDINATION_TYPE_NAMES,
    serialize_coordination,
)
from app.services.reservation_service import require_unfinished, reservation_ended, validate_reservation_rules
from app.utils.time_utils import now_china
from sqlalchemy import or_, and_
from datetime import datetime
import asyncio
import logging

router = APIRouter(prefix="/api/reservation", tags=["预约管理"])
logger = logging.getLogger("uvicorn.error")


@router.post("")
def create_reservation(
    data: ReservationCreateRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    idem_key = (
        idempotency_key.strip()[:64]
        if isinstance(idempotency_key, str) and idempotency_key.strip()
        else None
    )
    if idem_key:
        existing_idem = (
            db.query(ReservationIdempotency)
            .filter(
                ReservationIdempotency.idempotency_key == idem_key,
                ReservationIdempotency.user_id == current_user.id,
            )
            .first()
        )
        if existing_idem is not None:
            existing_res = db.get(Reservation, existing_idem.reservation_id)
            if existing_res is not None:
                return Response.success(
                    message="预约已提交（幂等返回）",
                    data={"id": existing_res.id, "status": existing_res.status},
                )
    checked = validate_reservation_rules(
        db,
        lab_id=data.lab_id,
        equipment_id=data.equipment_id,
        reservation_date=data.date,
        start_time_str=data.start_time,
        end_time_str=data.end_time,
        remark=data.remark,
        min_capacity=data.min_capacity,
        user_id=current_user.id,
        for_update=True,
    )
    reservation = Reservation(
        user_id=current_user.id,
        lab_id=checked["lab"].id,
        equipment_id=data.equipment_id,
        date=checked["date"],
        start_time=checked["start_time"],
        end_time=checked["end_time"],
        remark=checked["remark"],
        status=0,
    )
    db.add(reservation)
    if idem_key:
        db.flush()
        db.add(
            ReservationIdempotency(
                idempotency_key=idem_key,
                user_id=current_user.id,
                reservation_id=reservation.id,
            )
        )
    try:
        db.commit()
    # 捕获数据完整性约束异常，例如违反了unique=True
    except IntegrityError:
        db.rollback()
        if idem_key:
            existing_idem = (
                db.query(ReservationIdempotency)
                .filter(
                    ReservationIdempotency.idempotency_key == idem_key,
                    ReservationIdempotency.user_id == current_user.id,
                )
                .first()
            )
            if existing_idem is not None:
                existing_res = db.get(Reservation, existing_idem.reservation_id)
                if existing_res is not None:
                    return Response.success(
                        message="预约已提交（幂等返回）",
                        data={"id": existing_res.id, "status": existing_res.status},
                    )
        raise BusinessException(code=409, message="重复提交，请稍后刷新查看预约结果")
    db.refresh(reservation)
    return Response.success(
        message="预约提交成功，请等待审核",
        data={
            "id": reservation.id,
            "status": reservation.status,
        },
    )


@router.get("/my")
def get_my_reservation(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    status: int | None = Query(None, ge=0, le=3),
    reservation_id: int | None = Query(None, ge=1),
    date_from: str | None = Query(None, max_length=10),
    date_to: str | None = Query(None, max_length=10),
    keyword: str | None = Query(None, max_length=100),
):
    query = db.query(Reservation).filter(Reservation.user_id == current_user.id)
    # 不传状态时查询全部；0 是“待审核”，也需要参与筛选。
    if status is not None:
        query = query.filter(Reservation.status == status)
    if reservation_id is not None:
        query = query.filter(Reservation.id == reservation_id)
    if date_from:
        query = query.filter(Reservation.date >= date_from.strip())
    if date_to:
        query = query.filter(Reservation.date <= date_to.strip())
    kw = (keyword or "").strip()
    if kw:
        query = (
            query.join(Reservation.lab)
            .outerjoin(Reservation.equipment)
            .filter(
                or_(
                    Lab.name.ilike(f"%{kw}%"),
                    Equipment.name.ilike(f"%{kw}%"),
                    Reservation.remark.ilike(f"%{kw}%"),
                )
            )
        )
    total = query.count()

    reservations = (
        # 查询预约时，把每条预约对应的实验室和设备资料也一起读取。
        query.options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
        .order_by(Reservation.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    records = []
    current_time = now_china()
    for reservation in reservations:
        records.append(
            {
                "id": reservation.id,
                "lab_id": reservation.lab_id,
                "lab_name": reservation.lab.name,
                "lab_status": reservation.lab.status,
                "equipment_id": reservation.equipment_id,
                "equipment_name": (
                    reservation.equipment.name
                    if reservation.equipment is not None
                    else None
                ),
                "equipment_status": (
                    reservation.equipment.status
                    if reservation.equipment is not None
                    else None
                ),
                "date": reservation.date,
                "start_time": reservation.start_time,
                "end_time": reservation.end_time,
                "remark": reservation.remark,
                "status": reservation.status,
                "review_remark": reservation.review_remark,
                "reviewed_at": (
                    reservation.reviewed_at.isoformat(timespec="seconds")
                    if reservation.reviewed_at
                    else None
                ),
                "rescheduled_from_id": reservation.rescheduled_from_id,
                "can_cancel": reservation.status in (0, 1) and not reservation_ended(reservation, current_time),
            }
        )
    return Response.success(data={"list": records, "total": total})


@router.put("/{reservation_id}/cancel")
def cancel_reservation(
    reservation_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # 查询要取消的预约
    reservation = db.query(Reservation).filter(Reservation.id == reservation_id).first()

    if reservation is None:
        raise BusinessException(
            code=404,
            message="预约不存在",
        )

    # 只能取消自己的预约
    if reservation.user_id != current_user.id:
        raise BusinessException(
            code=403,
            message="不能取消他人的预约",
        )

    # 只有待审核、已通过的预约允许取消
    if reservation.status not in (0, 1):
        raise BusinessException(
            code=400,
            message="当前预约状态不允许取消",
        )

    require_unfinished(reservation)
    # 更新时再次检查状态，避免覆盖另一个管理员刚做出的拒绝结果。
    updated = (
        db.query(Reservation)
        .filter(
            Reservation.id == reservation_id,
            Reservation.user_id == current_user.id,
            Reservation.status.in_([0, 1]),
        )
        .update({Reservation.status: 3}, synchronize_session=False)
    )
    if updated != 1:
        db.rollback()
        raise BusinessException(code=400, message="预约状态已变化，请刷新后重试")
    released_payload = {
        "reservation_id": reservation.id,
        "lab_id": reservation.lab_id,
        "equipment_id": reservation.equipment_id,
        "date": reservation.date,
        "start_time": reservation.start_time,
        "end_time": reservation.end_time,
    }
    outbox_event = enqueue_domain_event(db, "reservation_released", released_payload)
    db.commit()
    process_outbox_event_isolated(outbox_event.id)

    return Response.success(message="预约已取消")


@router.get("/list")
def get_reservation_list(
    current_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    keywords: str | None = Query(None, max_length=100),
    status: int | None = Query(None, ge=0, le=3),
):
    """管理员查看所有用户的预约，支持状态筛选和名称搜索。"""
    query = db.query(Reservation)
    if status is not None:
        query = query.filter(Reservation.status == status)

    keywords = (keywords or "").strip()
    if keywords:
        query = (
            query.join(Reservation.user)
            .join(Reservation.lab)
            .outerjoin(Reservation.equipment)
            .filter(
                or_(
                    User.username.ilike(f"%{keywords}%"),
                    User.name.ilike(f"%{keywords}%"),
                    Lab.name.ilike(f"%{keywords}%"),
                    Equipment.name.ilike(f"%{keywords}%"),
                )
            )
        )

    total = query.count()
    reservations = (
        query.options(
            joinedload(Reservation.user),
            joinedload(Reservation.lab),
            joinedload(Reservation.equipment),
        )
        .order_by(Reservation.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    records = []
    for reservation in reservations:
        records.append(
            {
                "id": reservation.id,
                "user_id": reservation.user_id,
                "username": reservation.user.username,
                "user_name": reservation.user.name,
                "lab_id": reservation.lab_id,
                "lab_name": reservation.lab.name,
                "equipment_id": reservation.equipment_id,
                "equipment_name": (
                    reservation.equipment.name
                    if reservation.equipment is not None
                    else None
                ),
                "date": reservation.date,
                "start_time": reservation.start_time,
                "end_time": reservation.end_time,
                "remark": reservation.remark,
                "status": reservation.status,
                "review_remark": reservation.review_remark,
                "reviewed_at": (
                    reservation.reviewed_at.isoformat(timespec="seconds")
                    if reservation.reviewed_at
                    else None
                ),
            }
        )
    return Response.success(data={"list": records, "total": total})


@router.put("/{reservation_id}/review")
def review_reservation(
    reservation_id: int,
    data: ReservationReviewRequest,
    current_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """管理员审核：待审核只能变为已通过或已拒绝。"""
    reservation = (
        db.query(Reservation)
        .options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
        .filter(Reservation.id == reservation_id)
        .first()
    )
    if reservation is None:
        raise BusinessException(code=404, message="预约不存在")
    if reservation.status != 0:
        raise BusinessException(
            code=400, message="只有待审核的预约可以审核，请刷新列表"
        )

    # 拒绝可以直接处理；通过之前重新检查时间和资源当前是否可用。
    if data.status == 1:
        try:
            start_datetime = datetime.strptime(
                f"{reservation.date} {reservation.start_time}", "%Y-%m-%d %H:%M"
            )
            start_time = start_datetime.time()
            end_time = datetime.strptime(reservation.end_time, "%H:%M").time()
        except ValueError:
            raise BusinessException(code=400, message="预约时间数据有误，不能通过审核")
        if end_time <= start_time:
            raise BusinessException(code=400, message="预约时段有误，不能通过审核")
        if start_datetime <= now_china():
            raise BusinessException(code=400, message="预约开始时间已过，不能通过审核")

        lab = reservation.lab
        if lab is None or lab.status != 1:
            raise BusinessException(code=400, message="实验室暂未开放，不能通过审核")
        try:
            open_time = (
                datetime.strptime(lab.open_time, "%H:%M").time()
                if lab.open_time
                else None
            )
            close_time = (
                datetime.strptime(lab.close_time, "%H:%M").time()
                if lab.close_time
                else None
            )
        except ValueError:
            raise BusinessException(
                code=400, message="实验室开放时间配置有误，不能通过审核"
            )
        if (open_time is not None and start_time < open_time) or (
            close_time is not None and end_time > close_time
        ):
            raise BusinessException(code=400, message="预约时段不在实验室开放时间内")

        if reservation.equipment_id is not None:
            equipment = reservation.equipment
            if (
                equipment is None
                or equipment.lab_id != lab.id
                or equipment.status != 1
                or equipment.quantity < 1
            ):
                raise BusinessException(
                    code=400, message="设备当前不可预约，不能通过审核"
                )

    # 带上旧状态进行更新。用户先取消后，这次审核就不能再把它改成“通过”。
    clean_review_remark = (data.review_remark or "").strip() or None
    updated = (
        db.query(Reservation)
        .filter(Reservation.id == reservation_id, Reservation.status == 0)
        .update(
            {
                Reservation.status: data.status,
                Reservation.review_remark: clean_review_remark,
                Reservation.reviewed_at: now_china(),
            },
            synchronize_session=False,
        )
    )
    if updated != 1:
        db.rollback()
        raise BusinessException(code=400, message="预约状态已变化，请刷新后重试")
    review_payload = {
        "reservation_id": reservation.id,
        "user_id": reservation.user_id,
        "status": data.status,
        "review_remark": clean_review_remark,
        "lab_id": reservation.lab_id,
        "equipment_id": reservation.equipment_id,
        "date": reservation.date,
        "start_time": reservation.start_time,
        "end_time": reservation.end_time,
    }
    outbox_event = enqueue_domain_event(db, "reservation_reviewed", review_payload)
    db.commit()
    process_outbox_event_isolated(outbox_event.id)
    return Response.success(
        message="预约已通过" if data.status == 1 else "预约已拒绝",
        data={
            "id": reservation_id,
            "status": data.status,
            "review_remark": clean_review_remark,
        },
    )


@router.post("/coordination")
def create_coordination_request(
    data: CoordinationCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """用户提交资源协调或特殊使用权限申请（需管理员审核，绝不绕过审批权限）。"""
    if data.reservation_id is not None:
        owned = (
            db.query(Reservation.id)
            .filter(
                Reservation.id == data.reservation_id,
                Reservation.user_id == current_user.id,
            )
            .first()
        )
        if owned is None:
            raise BusinessException(code=404, message="关联预约不存在或不属于当前用户")

    req = CoordinationRequest(
        user_id=current_user.id,
        reservation_id=data.reservation_id,
        request_type=data.request_type,
        title=(data.title or "").strip() or COORDINATION_TYPE_NAMES[data.request_type],
        reason=data.reason.strip(),
        desired_change=(data.desired_change or "").strip() or None,
        status=0,
    )
    db.add(req)
    db.commit()
    db.refresh(req)
    req = (
        db.query(CoordinationRequest)
        .options(
            joinedload(CoordinationRequest.reservation).joinedload(Reservation.lab),
            joinedload(CoordinationRequest.reservation).joinedload(Reservation.equipment),
        )
        .filter(CoordinationRequest.id == req.id)
        .first()
    )
    return Response.success(
        message="资源协调申请已提交，请等待管理员处理",
        data=serialize_coordination(req),
    )


@router.get("/coordination/my")
def get_my_coordination_requests(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=50),
):
    query = db.query(CoordinationRequest).filter(
        CoordinationRequest.user_id == current_user.id
    )
    total = query.count()
    rows = (
        query.options(
            joinedload(CoordinationRequest.reservation).joinedload(Reservation.lab),
            joinedload(CoordinationRequest.reservation).joinedload(Reservation.equipment),
        )
        .order_by(CoordinationRequest.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return Response.success(
        data={"list": [serialize_coordination(r) for r in rows], "total": total}
    )


@router.get("/coordination/list")
def get_coordination_list(
    current_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    status: int | None = Query(None, ge=0, le=3),
    keywords: str | None = Query(None, max_length=100),
):
    """管理员查看所有资源协调申请，支持状态筛选与关键字搜索。"""
    query = db.query(CoordinationRequest)
    if status is not None:
        query = query.filter(CoordinationRequest.status == status)
    kw = (keywords or "").strip()
    if kw:
        query = query.join(CoordinationRequest.user).filter(
            or_(
                User.username.ilike(f"%{kw}%"),
                User.name.ilike(f"%{kw}%"),
                CoordinationRequest.title.ilike(f"%{kw}%"),
                CoordinationRequest.reason.ilike(f"%{kw}%"),
                CoordinationRequest.desired_change.ilike(f"%{kw}%"),
            )
        )
    total = query.count()
    rows = (
        query.options(
            joinedload(CoordinationRequest.user),
            joinedload(CoordinationRequest.reservation).joinedload(Reservation.lab),
            joinedload(CoordinationRequest.reservation).joinedload(Reservation.equipment),
        )
        .order_by(CoordinationRequest.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    records = []
    for r in rows:
        item = serialize_coordination(r)
        item["username"] = r.user.username if r.user else ""
        item["user_name"] = r.user.name if r.user else ""
        records.append(item)
    return Response.success(data={"list": records, "total": total})


@router.put("/coordination/{request_id}/handle")
def handle_coordination_request(
    request_id: int,
    data: CoordinationHandleRequest,
    current_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """管理员处理资源协调申请（同意或拒绝并填写回复），同事务写入 Outbox 通知申请人。"""
    req = db.query(CoordinationRequest).filter(CoordinationRequest.id == request_id).first()
    if req is None:
        raise BusinessException(code=404, message="协调申请不存在")
    if req.status != 0:
        raise BusinessException(code=400, message="该协调申请已处理，请刷新列表")

    reply_text = (data.admin_reply or "").strip() or None
    updated = (
        db.query(CoordinationRequest)
        .filter(CoordinationRequest.id == request_id, CoordinationRequest.status == 0)
        .update(
            {
                CoordinationRequest.status: data.status,
                CoordinationRequest.admin_reply: reply_text,
            },
            synchronize_session=False,
        )
    )
    if updated != 1:
        db.rollback()
        raise BusinessException(code=400, message="协调申请状态已变化，请刷新后重试")
    outbox_event = enqueue_domain_event(
        db,
        "coordination_handled",
        {
            "request_id": req.id,
            "user_id": req.user_id,
            "reservation_id": req.reservation_id,
            "request_type": req.request_type,
            "title": req.title,
            "status": data.status,
            "admin_reply": reply_text,
        },
    )
    db.commit()
    process_outbox_event_isolated(outbox_event.id)
    return Response.success(
        message="协调申请已同意" if data.status == 1 else "协调申请已拒绝",
        data={"id": request_id, "status": data.status, "admin_reply": reply_text},
    )


def expire_pending_reservations():
    # 取得这次检查的北京时间日期和时间
    now = now_china()
    today = now.strftime("%Y-%m-%d")
    current_time = now.strftime("%H:%M")

    # 创建数据库会话，离开 with 时自动关闭
    with SessionLocal() as db:
        changed_count = (
            db.query(Reservation)
            .filter(
                Reservation.status == 0,
                or_(
                    Reservation.date < today,
                    and_(
                        Reservation.date == today,
                        Reservation.end_time <= current_time,
                    ),
                ),
            )
            .update(
                {Reservation.status: 3},
                synchronize_session=False,
            )
        )

        db.commit()
        return changed_count


async def run_expire_scan():
    while True:
        try:
            changed_count = await asyncio.to_thread(expire_pending_reservations)

            logger.info(
                "预约过期检查完成，本次自动取消 %s 条",
                changed_count,
            )

        except Exception:
            logger.exception("预约过期检查失败，30 分钟后重试")

        await asyncio.sleep(30 * 60)
