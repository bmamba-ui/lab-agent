from datetime import datetime
from sqlalchemy import and_, or_
from sqlalchemy.orm import Query, Session
from app.common.exception import BusinessException
from app.models.equipment import Equipment
from app.models.lab import Lab
from app.models.reservation import Reservation
from app.utils.time_utils import now_china


def build_active_resource_reservations_query(
    db: Session,
    *,
    lab_id: int | None,
    equipment_id: int | None,
    reservation_date: str,
    start_time: str | None = None,
    end_time: str | None = None,
    for_update: bool = False,
) -> Query:
    """统一的资源有效占用查询（正式预约校验、AI 占用查询、智能规划共用单一规则）：
    - 设备预约：仅按 equipment_id + 日期 + 有效状态(0/1) 判断，防止设备跨实验室调动后遗漏历史预约；
    - 仅实验室预约：按 lab_id + equipment_id IS NULL + 日期 + 有效状态(0/1) 判断。
    """
    query = db.query(Reservation).filter(
        Reservation.date == reservation_date,
        Reservation.status.in_([0, 1]),
    )
    if equipment_id is not None:
        query = query.filter(Reservation.equipment_id == equipment_id)
    else:
        query = query.filter(
            Reservation.lab_id == lab_id,
            Reservation.equipment_id.is_(None),
        )
    if start_time is not None and end_time is not None:
        query = query.filter(
            Reservation.start_time < end_time,
            Reservation.end_time > start_time,
        )
    if for_update:
        query = query.with_for_update()
    return query


def has_future_active_equipment_reservations(
    db: Session, equipment_id: int, *, for_update: bool = False
) -> bool:
    """检查设备是否存在尚未结束的待审核或已通过预约（用于拦截设备跨实验室调动）。"""
    now_dt = now_china()
    today_str = now_dt.strftime("%Y-%m-%d")
    now_hhmm = now_dt.strftime("%H:%M")
    query = db.query(Reservation.id).filter(
        Reservation.equipment_id == equipment_id,
        Reservation.status.in_([0, 1]),
        or_(
            Reservation.date > today_str,
            and_(Reservation.date == today_str, Reservation.end_time > now_hhmm),
        ),
    )
    if for_update:
        query = query.with_for_update()
    return query.first() is not None


def validate_reservation_rules(
    db: Session,
    *,
    lab_id: int,
    equipment_id: int | None,
    reservation_date: str,
    start_time_str: str,
    end_time_str: str,
    remark: str | None = "",
    min_capacity: int | None = None,
    for_update: bool = False,
) -> dict:
    """预约全量公共业务校验（正式预约接口与 AI 草稿工具共用，确保单一事实来源）。
    for_update=True 时开启 InnoDB 资源粒度行锁 + 当前读冲突校验（防止高并发超订）。
    """
    # 1. 校验实验室存在且开放（仅预约实验室且正式写入时锁 Lab 行）
    lab_query = db.query(Lab).filter(Lab.id == lab_id)
    if for_update and equipment_id is None:
        lab_query = lab_query.with_for_update()
    lab = lab_query.first()
    if lab is None:
        raise BusinessException(code=404, message="实验室不存在")
    if lab.status != 1:
        raise BusinessException(code=404, message="实验室暂未开放，不能预约")
    if min_capacity is not None and lab.capacity < min_capacity:
        raise BusinessException(
            code=400,
            message=f"该实验室当前容纳人数（{lab.capacity}人）已不满足最低 {min_capacity} 人要求，请重新规划",
        )

    # 2. 若预约设备，校验设备存在、归属、状态与数量（正式写入时锁 Equipment 行）
    equipment = None
    if equipment_id is not None:
        eq_query = db.query(Equipment).filter(Equipment.id == equipment_id)
        if for_update:
            eq_query = eq_query.with_for_update()
        equipment = eq_query.first()
        if equipment is None:
            raise BusinessException(code=404, message="设备不存在")
        if equipment.lab_id != lab.id:
            raise BusinessException(code=400, message="该设备不属于当前实验室")
        if equipment.status != 1:
            raise BusinessException(code=400, message="设备正在维修，不能预约")
        if equipment.quantity < 1:
            raise BusinessException(code=400, message="设备数量不足，不能预约")

    # 3. 校验日期时间格式、先后顺序及开始时间晚于当前北京时间
    try:
        day = datetime.strptime(reservation_date.strip(), "%Y-%m-%d").date()
        start_time = datetime.strptime(start_time_str.strip(), "%H:%M").time()
        end_time = datetime.strptime(end_time_str.strip(), "%H:%M").time()
    except ValueError:
        raise BusinessException(
            code=400, message="日期或时间格式错误，请使用 YYYY-MM-DD 和 HH:mm"
        )

    if end_time <= start_time:
        raise BusinessException(code=400, message="结束时间必须晚于开始时间")

    if datetime.combine(day, start_time) <= now_china():
        raise BusinessException(code=400, message="预约开始时间必须晚于当前时间")

    norm_date = day.strftime("%Y-%m-%d")
    norm_start = start_time.strftime("%H:%M")
    norm_end = end_time.strftime("%H:%M")

    # 4. 校验是否在实验室开放时间内
    try:
        open_time = (
            datetime.strptime(lab.open_time, "%H:%M").time() if lab.open_time else None
        )
        close_time = (
            datetime.strptime(lab.close_time, "%H:%M").time()
            if lab.close_time
            else None
        )
    except ValueError:
        raise BusinessException(
            code=400, message="实验室开放时间配置有误，请联系管理员"
        )

    if open_time is not None and start_time < open_time:
        raise BusinessException(code=400, message=f"实验室从 {lab.open_time} 开始开放")
    if close_time is not None and end_time > close_time:
        raise BusinessException(
            code=400, message=f"实验室在 {lab.close_time} 关闭，请提前结束"
        )

    # 5. 校验时段冲突（统一走公共冲突查询；设备按 equipment_id 判断，正式写入走当前读 FOR UPDATE）
    conflict_query = build_active_resource_reservations_query(
        db,
        lab_id=lab.id,
        equipment_id=equipment_id,
        reservation_date=norm_date,
        start_time=norm_start,
        end_time=norm_end,
        for_update=for_update,
    )

    if conflict_query.first() is not None:
        raise BusinessException(code=400, message="该时段已被预约，请选择其他时间")

    # 6. 校验备注长度
    clean_remark = (remark or "").strip()
    if len(clean_remark) > 500:
        raise BusinessException(code=400, message="预约备注不能超过500个字符")

    return {
        "lab": lab,
        "equipment": equipment,
        "date": norm_date,
        "start_time": norm_start,
        "end_time": norm_end,
        "remark": clean_remark,
        "min_capacity": min_capacity,
    }
