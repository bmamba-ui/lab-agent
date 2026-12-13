from app.schemas.reservation import ReservationCreateRequest, ReservationReviewRequest
from fastapi import APIRouter, Depends, Query, Header
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload
from app.common.exception import BusinessException
from app.common.response import Response
from app.models.user import User
from app.models.lab import Lab
from app.models.equipment import Equipment
from app.models.reservation import Reservation, ReservationIdempotency
from app.database import get_db, SessionLocal
from app.dependencies.auth import get_current_user, get_current_admin
from app.services.reservation_service import validate_reservation_rules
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
):
    query = db.query(Reservation).filter(Reservation.user_id == current_user.id)
    # 不传状态时查询全部；0 是“待审核”，也需要参与筛选。
    if status is not None:
        query = query.filter(Reservation.status == status)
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
    for reservation in reservations:
        records.append(
            {
                "id": reservation.id,
                "lab_name": reservation.lab.name,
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
    db.commit()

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
    updated = (
        db.query(Reservation)
        .filter(Reservation.id == reservation_id, Reservation.status == 0)
        .update({Reservation.status: data.status}, synchronize_session=False)
    )
    if updated != 1:
        db.rollback()
        raise BusinessException(code=400, message="预约状态已变化，请刷新后重试")
    db.commit()
    return Response.success(
        message="预约已通过" if data.status == 1 else "预约已拒绝",
        data={"id": reservation_id, "status": data.status},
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
