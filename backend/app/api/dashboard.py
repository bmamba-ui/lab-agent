from datetime import datetime

from fastapi import APIRouter, Depends
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session, joinedload

from app.common.response import Response
from app.database import get_db
from app.dependencies.auth import get_current_user
from app.models.equipment import Equipment
from app.models.lab import Lab
from app.models.reservation import Reservation
from app.models.user import User
from app.utils.time_utils import now_china


router = APIRouter(prefix="/api/dashboard", tags=["工作台"])


@router.get("")
def get_dashboard(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """工作台汇总：管理员查看全局待办，学生只查看自己的预约。"""
    now = now_china()
    is_admin = current_user.role == "admin"
    labs_query = db.query(Lab)
    reservations_query = db.query(Reservation)
    open_lab_count = db.query(Lab).filter(Lab.status == 1).count()

    if not is_admin:
        labs_query = labs_query.filter(Lab.status == 1)
        reservations_query = reservations_query.filter(
            Reservation.user_id == current_user.id
        )

    pending_query = reservations_query.filter(Reservation.status == 0)
    stats = {"open_lab_count": open_lab_count, "pending_count": pending_query.count()}

    if is_admin:
        stats.update(
            lab_count=labs_query.count(),
            user_count=db.query(User).count(),
            # 一条设备记录可能登记了多台设备，数量按 quantity 合计。
            equipment_quantity=int(
                db.query(func.coalesce(func.sum(Equipment.quantity), 0)).scalar()
            ),
        )
        agenda = pending_query.order_by(Reservation.id.asc()).limit(3)
    else:
        upcoming_query = reservations_query.filter(
            Reservation.status == 1,
            or_(
                Reservation.date > now.strftime("%Y-%m-%d"),
                and_(
                    Reservation.date == now.strftime("%Y-%m-%d"),
                    Reservation.start_time > now.strftime("%H:%M"),
                ),
            ),
        )
        stats.update(
            reservation_count=reservations_query.count(),
            upcoming_count=upcoming_query.count(),
        )
        agenda = upcoming_query.order_by(
            Reservation.date.asc(), Reservation.start_time.asc(), Reservation.id.asc()
        ).limit(3)

    agenda = agenda.options(
        joinedload(Reservation.lab),
        joinedload(Reservation.equipment),
        joinedload(Reservation.user),
    ).all()
    records = []
    for reservation in agenda:
        records.append(
            {
                "id": reservation.id,
                "lab_name": reservation.lab.name,
                "equipment_name": (
                    reservation.equipment.name
                    if reservation.equipment is not None
                    else None
                ),
                "user_name": reservation.user.name,
                "date": reservation.date,
                "start_time": reservation.start_time,
                "end_time": reservation.end_time,
                "status": reservation.status,
            }
        )

    labs = labs_query.order_by(Lab.id.asc()).limit(3).all()
    return Response.success(
        data={
            "user": {
                "name": current_user.name,
                "username": current_user.username,
                "role": current_user.role,
            },
            "stats": stats,
            "labs": [
                {
                    "id": lab.id,
                    "name": lab.name,
                    "location": lab.location,
                    "capacity": lab.capacity,
                    "img": lab.img,
                    "status": lab.status,
                }
                for lab in labs
            ],
            "reservations": records,
            "generated_at": now.isoformat(timespec="seconds"),
        }
    )
