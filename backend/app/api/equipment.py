from fastapi import APIRouter, Depends, Query
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.common.exception import BusinessException
from app.common.response import Response
from app.database import get_db
from app.dependencies.auth import get_current_admin, get_current_user
from app.models.equipment import Equipment
from app.models.lab import Lab
from app.models.user import User
from app.services.proactive_service import (
    enqueue_domain_event,
    process_outbox_event_isolated,
)
from app.services.reservation_service import has_future_active_equipment_reservations
from app.schemas.equipment import (
    EquipmentCreateRequest,
    EquipmentResponse,
    EquipmentUpdateRequest,
)

router = APIRouter(prefix="/api/equipment", tags=["实验室设备管理"])


def check_lab_and_name(
    db: Session, lab_id: int, name: str, equipment_id: int | None = None
):
    lab = db.get(Lab, lab_id)
    if lab is None:
        raise BusinessException(code=400, message="实验室不存在")
    query = db.query(Equipment).filter(
        Equipment.lab_id == lab_id, Equipment.name == name
    )
    if equipment_id is not None:
        query = query.filter(Equipment.id != equipment_id)
    if query.first() is not None:
        raise BusinessException(code=400, message="该实验室已存在同名设备")
    return lab


def commit_equipment(
    db: Session, lab_id: int, name: str, equipment_id: int | None = None
):
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        # 并发新增同名设备、或实验室刚被删除时，也返回明确的业务提示。
        check_lab_and_name(db, lab_id, name, equipment_id)
        raise


@router.get("/list")
def get_equipment_list(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    lab_id: int | None = Query(None, gt=0),
    keywords: str | None = None,
):
    query = db.query(Equipment).options(joinedload(Equipment.lab))
    if current_user.role != "admin":
        query = query.filter(Equipment.lab.has(Lab.status == 1))
    if lab_id is not None:
        query = query.filter(Equipment.lab_id == lab_id)
    keywords = (keywords or "").strip()
    if keywords:
        query = query.filter(Equipment.name.ilike(f"%{keywords}%"))
    total = query.count()
    rows = (
        query.order_by(Equipment.id.asc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return Response.success(
        data={
            "list": [EquipmentResponse.model_validate(row) for row in rows],
            "total": total,
        }
    )


@router.post("")
def create_equipment(
    data: EquipmentCreateRequest,
    current_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    lab = check_lab_and_name(db, data.lab_id, data.name)
    equipment = Equipment(**data.model_dump(), lab=lab)
    db.add(equipment)
    commit_equipment(db, data.lab_id, data.name)
    db.refresh(equipment)
    return Response.success(
        message="新增设备成功", data=EquipmentResponse.model_validate(equipment)
    )


@router.put("/{equipment_id}")
def update_equipment(
    equipment_id: int,
    data: EquipmentUpdateRequest,
    current_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    # 与预约提交保持一致的加锁顺序：先锁 Equipment 行，再对未结束预约走当前读 FOR UPDATE
    equipment = (
        db.query(Equipment)
        .filter(Equipment.id == equipment_id)
        .with_for_update()
        .first()
    )
    if equipment is None:
        raise BusinessException(code=404, message="设备不存在")
    changes = data.model_dump(exclude_none=True)
    lab_id = changes.get("lab_id", equipment.lab_id)
    name = changes.get("name", equipment.name)
    if lab_id != equipment.lab_id and has_future_active_equipment_reservations(
        db, equipment_id, for_update=True
    ):
        raise BusinessException(
            code=400,
            message="该设备存在未结束的待审核或已通过预约，暂不能调动至其他实验室",
        )
    lab = check_lab_and_name(db, lab_id, name, equipment_id)
    for field, value in changes.items():
        setattr(equipment, field, value)
    equipment.lab = lab
    outbox_event = None
    if equipment.status != 1 or equipment.quantity < 1:
        outbox_event = enqueue_domain_event(
            db,
            "equipment_disrupted",
            {
                "equipment_id": equipment.id,
                "lab_id": equipment.lab_id,
                "equipment_name": equipment.name,
                "status": equipment.status,
                "quantity": equipment.quantity,
            },
        )
    commit_equipment(db, lab_id, name, equipment_id)
    db.refresh(equipment)
    if outbox_event is not None:
        process_outbox_event_isolated(outbox_event.id)
    return Response.success(
        message="修改设备成功", data=EquipmentResponse.model_validate(equipment)
    )


@router.delete("/{equipment_id}")
def delete_equipment(
    equipment_id: int,
    current_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    equipment = db.get(Equipment, equipment_id)
    if equipment is None:
        raise BusinessException(code=404, message="设备不存在")
    db.delete(equipment)
    db.commit()
    return Response.success(message="删除设备成功")
