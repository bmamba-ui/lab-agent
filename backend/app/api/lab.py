from app.schemas.lab import LabCreateRequest, LabResponse, LabUpdateRequest
from fastapi import APIRouter, Depends, Query
import re
from app.database import get_db
from app.dependencies.auth import get_current_admin, get_current_user
from sqlalchemy.orm import Session
from app.models.user import User
from app.models.lab import Lab
from app.models.equipment import Equipment
from app.common.exception import BusinessException
from app.common.response import Response
from app.services.proactive_service import (
    enqueue_domain_event,
    process_outbox_event_isolated,
)
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

router = APIRouter(prefix="/api/lab", tags=["实验室管理"])


@router.post("")
def create_lab(
    data: LabCreateRequest,
    current_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    name = data.name.strip()
    if not name:
        raise BusinessException(code=400, message="实验室名称不能为空")
    for time in (data.open_time, data.close_time):
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", time):
            raise BusinessException(
                code=400,
                message="开放时间请使用 HH:mm 格式，例如 08:00",
            )
    if data.close_time <= data.open_time:
        raise BusinessException(
            code=400,
            message="结束时间必须晚于开始时间",
        )
    existing_lab = db.query(Lab).filter(Lab.name == data.name).first()
    if existing_lab is not None:
        raise BusinessException(code=400, message="实验室名称已存在")
    lab = Lab(
        name=name,
        location=data.location,
        capacity=data.capacity,
        open_time=data.open_time,
        close_time=data.close_time,
        description=data.description,
        img=data.img,
        status=data.status,
    )
    db.add(lab)
    db.commit()
    db.refresh(lab)
    return Response.success(
        message="新增实验室成功", data={"id": lab.id, "name": lab.name}
    )


@router.get("/list")
def get_lab_list(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    keywords: str | None = None,
    status: int | None = Query(None, ge=0, le=1),
):
    query = db.query(Lab)
    if current_user.role != "admin":
        query = query.filter(Lab.status == 1)
    if status is not None:
        query = query.filter(Lab.status == status)
    keywords = (keywords or "").strip()
    if keywords:
        query = query.filter(
            or_(Lab.name.ilike(f"%{keywords}%"), Lab.location.ilike(f"%{keywords}%"))
        )
    total = query.count()
    skip_count = (page - 1) * page_size
    # 这里的labs得到的是一个符合条件的列表
    labs = query.order_by(Lab.id.asc()).offset(skip_count).limit(page_size).all()
    return Response.success(
        data={"list": [LabResponse.model_validate(lab) for lab in labs], "total": total}
    )


@router.get("/{lab_id}")
def get_lab(
    lab_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    lab = db.query(Lab).filter(Lab.id == lab_id).first()

    if lab is None:
        raise BusinessException(
            code=404,
            message="实验室不存在",
        )

    if current_user.role != "admin" and lab.status != 1:
        raise BusinessException(
            code=403,
            message="实验室暂未开放",
        )

    return Response.success(
        data=LabResponse.model_validate(lab),
    )


@router.put("/{lab_id}")
def update_lab(
    lab_id: int,
    data: LabUpdateRequest,
    current_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    # 1. 找到要修改的实验室
    lab = db.query(Lab).filter(Lab.id == lab_id).first()

    if lab is None:
        raise BusinessException(code=404, message="实验室不存在")

    # 2. 取出需要修改的字段
    changes = data.model_dump(exclude_none=True)

    # 3. 如果修改名称，检查空白和重名
    if "name" in changes:
        name = changes["name"].strip()

        if not name:
            raise BusinessException(
                code=400,
                message="实验室名称不能为空",
            )

        existing_lab = (
            db.query(Lab)
            .filter(
                Lab.name == name,
                Lab.id != lab_id,
            )
            .first()
        )

        if existing_lab is not None:
            raise BusinessException(
                code=400,
                message="实验室名称已存在",
            )

        changes["name"] = name

    # 4. 如果修改开放时间，检查修改后的时间组合
    if "open_time" in changes or "close_time" in changes:
        open_time = changes.get("open_time", lab.open_time)
        close_time = changes.get("close_time", lab.close_time)

        for value in (open_time, close_time):
            if not value or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value):
                raise BusinessException(
                    code=400,
                    message="开放时间请使用 HH:mm 格式，例如 08:00",
                )

        if close_time <= open_time:
            raise BusinessException(
                code=400,
                message="结束时间必须晚于开始时间",
            )

    # 5. 将修改写入实验室对象
    for field, value in changes.items():
        setattr(lab, field, value)

    # 6. 同事务写入 Outbox 事件并保存返回结果
    outbox_event = None
    if lab.status != 1 or "open_time" in changes or "close_time" in changes:
        outbox_event = enqueue_domain_event(
            db,
            "lab_disrupted",
            {
                "lab_id": lab.id,
                "lab_name": lab.name,
                "status": lab.status,
                "open_time": lab.open_time,
                "close_time": lab.close_time,
            },
        )
    db.commit()
    db.refresh(lab)
    if outbox_event is not None:
        process_outbox_event_isolated(outbox_event.id)

    return Response.success(
        message="修改实验室成功",
        data=LabResponse.model_validate(lab),
    )


@router.delete("/{lab_id}")
def delete_lab(
    lab_id: int,
    current_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    lab = db.query(Lab).filter(Lab.id == lab_id).first()
    if lab is None:
        raise BusinessException(code=404, message="实验室不存在")

    if db.query(Equipment.id).filter(Equipment.lab_id == lab_id).first() is not None:
        raise BusinessException(
            code=400, message="实验室下还有设备，请先删除或转移设备"
        )
    db.delete(lab)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise BusinessException(code=400, message="实验室下还有关联记录，无法删除")

    return Response.success(message="删除实验室成功")
