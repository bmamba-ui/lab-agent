import re
from datetime import datetime, timedelta
from sqlalchemy import and_, or_
from sqlalchemy.orm import Query, Session
from app.common.exception import BusinessException
from app.models.equipment import Equipment
from app.models.lab import Lab
from app.models.reservation import Reservation
from app.models.user import User
from app.utils.time_utils import now_china


def reservation_ended(reservation: Reservation, now: datetime | None = None) -> bool:
    """预约时间以北京时间、ISO 日期和 HH:mm 存储，结束边界也属于历史记录。"""
    now = now or now_china()
    return (reservation.date, reservation.end_time) <= (now.date().isoformat(), now.strftime("%H:%M"))


def require_unfinished(reservation: Reservation) -> None:
    if reservation_ended(reservation):
        raise BusinessException(code=400, message="预约已结束，无法取消或改期，请另行提交新预约。")


def build_active_resource_reservations_query(
    db: Session,
    *,
    lab_id: int | None,
    equipment_id: int | None,
    reservation_date: str,
    start_time: str | None = None,
    end_time: str | None = None,
    for_update: bool = False,
    exclude_reservation_id: int | None = None,
) -> Query:
    """统一的资源有效占用查询（正式预约校验、AI 占用查询、智能规划共用单一规则）：
    - 设备预约：仅按 equipment_id + 日期 + 有效状态(0/1) 判断，防止设备跨实验室调动后遗漏历史预约；
    - 仅实验室预约：按 lab_id + equipment_id IS NULL + 日期 + 有效状态(0/1) 判断。
    """
    query = db.query(Reservation).filter(
        Reservation.date == reservation_date,
        Reservation.status.in_([0, 1]),
    )
    if exclude_reservation_id is not None:
        query = query.filter(Reservation.id != exclude_reservation_id)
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


CONSTRAINT_KEYS = ("min_capacity", "earliest_start", "latest_end", "duration_minutes")


class ReservationConflict(BusinessException):
    """仅可重新查找资源的失败进入恢复流程，不包含鉴权、参数和额度错误。"""

    def __init__(self, reason, message, code=400, *, day=None, equipment_id=None):
        super().__init__(message, code, data={"reason": reason, "date": day,
                                             "resourceType": "equipment" if equipment_id else "lab"})


def reservation_constraints(data: dict) -> dict:
    return {k: data[k] for k in CONSTRAINT_KEYS if data.get(k) is not None}


def explicit_headcount(text: str) -> int | None:
    """仅提取明确、唯一的人数，避开房间编号、日期、人数区间和多个备选人数。"""
    if re.search(r"\d+\s*(?:到|至|[-~～])\s*\d+\s*人", text):
        return None
    counts = set(re.findall(r"(?<![\d.])([1-9]\d{0,4})\s*(?:个\s*)?人(?!次|民|工)", text))
    return int(counts.pop()) if len(counts) == 1 else None


def _gpu_notice(
    db, lab, equipment, user_id, day, start, end, for_update, group_minutes,
    exclude_reservation_id: int | None = None,
):
    """GPU 使用规范。以周一为周首，待审核和已通过都计入已申请额度。"""
    if (not equipment or lab.name not in {
            "人工智能基础实验室", "人工智能计算实验室", "数据分析实验室", "计算机视觉实验室"
    } or not re.search(r"RTX\s*4090(?!\d)", equipment.name, re.I)):
        return None
    if user_id is not None:
        user = db.get(User, user_id)
        if user and user.role != "student":
            return None

    def minutes(value):
        h, m = map(int, value.split(":"))
        return h * 60 + m

    duration = minutes(end) - minutes(start)
    reasons = []
    if duration > 240:
        reasons.append("单次超过 4 小时")
    if user_id is not None:
        monday = day - timedelta(days=day.weekday())
        rows = db.query(Reservation).filter(
            Reservation.user_id == user_id, Reservation.equipment_id == equipment.id,
            Reservation.status.in_([0, 1]), Reservation.date >= monday.isoformat(),
            Reservation.date < (monday + timedelta(days=7)).isoformat(),
        )
        if exclude_reservation_id is not None:
            rows = rows.filter(Reservation.id != exclude_reservation_id)
        if for_update:
            rows = rows.with_for_update()
        used = sum(minutes(r.end_time) - minutes(r.start_time) for r in rows)
        if group_minutes is not None:
            key = (equipment.id, monday)
            used += group_minutes.get(key, 0)
            group_minutes[key] = group_minutes.get(key, 0) + duration
        if used + duration > 960:
            reasons.append(f"本周该设备含本组前序申请共 {used} 分钟，加上本次将超过 16 小时")
    if reasons:
        return "；".join(reasons) + "。特殊申请需由指导教师在备注中说明课题名称，交管理员审核。"
    return None


def validated_draft(
    db: Session,
    data: dict,
    user_id: int | None,
    *,
    for_update=False,
    exclude_reservation_id: int | None = None,
) -> dict:
    """仅展开服务端候选或已保存草稿。整组完成校验前不写入任何预约。"""
    reschedule_from = data.get("reschedule_from")
    if isinstance(reschedule_from, dict):
        source = db.get(Reservation, reschedule_from.get("reservation_id"))
        if source is None or source.user_id != user_id or source.status not in (0, 1):
            raise BusinessException(code=400, message="原预约已失效，无法继续改期。")
        require_unfinished(source)
        if data.get("items") or data.get("sessions") or data.get("bundle"):
            raise BusinessException(code=400, message="单笔改期不支持整组预约，请单独选择一个时段。")
        if source.equipment_id is not None and data.get("equipment_id") is None:
            raise BusinessException(code=400, message="设备预约改期需要指定替代设备，不能自动改为整间实验室。")
        if all(getattr(source, k) == data.get(k) for k in ("date", "start_time", "end_time", "lab_id", "equipment_id")):
            raise BusinessException(code=400, message="与原预约完全一致，无需改期。")
        exclude_reservation_id = source.id if reschedule_from.get("cancel_original", True) else None
    rows = data.get("items")
    if rows is None:
        rows = []
        for slot in data.get("sessions", [data]):
            if data.get("bundle"):
                if not slot.get("equipment_id"):
                    raise BusinessException(code=400, message="组合方案缺少设备，请重新规划。")
                rows.append({**slot, "equipment_id": None})
            rows.append(slot)
    if not rows or len(rows) > 14:
        raise BusinessException(code=400, message="预约明细数量异常，请重新规划。")
    if for_update and len(rows) > 1:
        # 多资源固定加锁顺序，各项仍执行与单笔相同的当前读和规则复核。
        lab_ids = {row["lab_id"] for row in rows}
        eq_ids = {row["equipment_id"] for row in rows if row.get("equipment_id")}
        db.query(Lab).filter(Lab.id.in_(lab_ids)).order_by(Lab.id).with_for_update().all()
        if eq_ids:
            db.query(Equipment).filter(Equipment.id.in_(eq_ids)).order_by(Equipment.id).with_for_update().all()
    seen, quota, items = set(), {}, []
    for row in rows:
        key = (row["date"], row["lab_id"], row.get("equipment_id"))
        if key in seen:
            raise BusinessException(code=400, message="同一天的资源重复，请重新规划。")
        seen.add(key)
        try:
            item = _validate_item(
                db,
                {**row, **reservation_constraints(data), "remark": data.get("remark", "")},
                user_id,
                for_update,
                quota,
                exclude_reservation_id=exclude_reservation_id,
            )
        except BusinessException as err:
            if len(rows) > 1:
                kind = "设备" if row.get("equipment_id") else "整间实验室"
                err.message = f"{row['date']} {kind}：{err.message}，整组未提交。"
                err.args = (err.message,)
            raise
        items.append(item)
    draft = dict(items[0])
    if len(items) > 1:
        draft["items"] = items
        notices = [f"{i['date']} {i['policy_notice']}" for i in items if i.get("policy_notice")]
        if notices:
            draft["policy_notice"] = " ".join(notices)
    if data.get("recovery_task_id"):
        draft["recovery_task_id"] = data["recovery_task_id"]
    if isinstance(reschedule_from, dict):
        draft["reschedule_from"] = dict(reschedule_from)
    if data.get("plan_query"):
        draft["plan_query"] = {**data["plan_query"], **reservation_constraints(draft)}
    return draft


def _validate_item(db, data, user_id, for_update, quota, *, exclude_reservation_id: int | None = None):
    """从已校验的业务数据重建草稿，不信任传入的名称和展示字段。"""
    checked = validate_reservation_rules(
        db, lab_id=data["lab_id"], equipment_id=data.get("equipment_id"),
        reservation_date=data["date"], start_time_str=data["start_time"],
        end_time_str=data["end_time"], remark=data.get("remark", ""),
        user_id=user_id, for_update=for_update, group_minutes=quota,
        exclude_reservation_id=exclude_reservation_id,
        **reservation_constraints(data),
    )
    eq = checked["equipment"]
    draft = dict(lab_id=checked["lab"].id, lab_name=checked["lab"].name,
                 equipment_id=eq.id if eq else None, date=checked["date"],
                 start_time=checked["start_time"], end_time=checked["end_time"],
                 remark=checked["remark"], **reservation_constraints(checked))
    if eq:
        draft["equipment_name"] = eq.name
    if checked["policy_notice"]:
        draft["policy_notice"] = checked["policy_notice"]
    return draft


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
    earliest_start: str | None = None,
    latest_end: str | None = None,
    duration_minutes: int | None = None,
    user_id: int | None = None,
    for_update: bool = False,
    group_minutes: dict | None = None,
    exclude_reservation_id: int | None = None,
) -> dict:
    """预约全量公共业务校验（正式预约接口与 AI 草稿工具共用，确保单一事实来源）。
    for_update=True 时开启 InnoDB 资源粒度行锁 + 当前读冲突校验（防止高并发超订）。
    """
    def conflict(reason, message, code=400, *, device=False):
        return ReservationConflict(reason, message, code, day=reservation_date,
                                   equipment_id=equipment_id if device else None)

    # 1. 校验实验室存在且开放（仅预约实验室且正式写入时锁 Lab 行）
    lab_query = db.query(Lab).filter(Lab.id == lab_id)
    if for_update and equipment_id is None:
        lab_query = lab_query.with_for_update()
    lab = lab_query.first()
    if lab is None:
        raise conflict("lab_missing", "实验室不存在", 404)
    if lab.status != 1:
        raise conflict("lab_closed", "实验室暂未开放，不能预约", 404)
    if min_capacity is not None and min_capacity < 1:
        raise BusinessException(code=400, message="人数必须为正整数")
    count = explicit_headcount(remark or "")
    if count is not None:
        min_capacity = max(min_capacity or 0, count)
    if min_capacity is not None and lab.capacity < min_capacity:
        raise conflict(
            "capacity_changed", f"该实验室当前容纳人数（{lab.capacity}人）已不满足最低 {min_capacity} 人要求，请重新规划",
        )

    # 2. 若预约设备，校验设备存在、归属、状态与数量（正式写入时锁 Equipment 行）
    equipment = None
    if equipment_id is not None:
        eq_query = db.query(Equipment).filter(Equipment.id == equipment_id)
        if for_update:
            eq_query = eq_query.with_for_update()
        equipment = eq_query.first()
        if equipment is None:
            raise conflict("equipment_missing", "设备不存在", 404, device=True)
        if equipment.lab_id != lab.id:
            raise conflict("equipment_moved", "该设备不属于当前实验室", device=True)
        if equipment.status != 1:
            raise conflict("equipment_maintenance", "设备正在维修，不能预约", device=True)
        if equipment.quantity < 1:
            raise conflict("equipment_unavailable", "设备数量不足，不能预约", device=True)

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
        raise conflict("start_elapsed", "预约开始时间必须晚于当前时间")

    norm_date = day.strftime("%Y-%m-%d")
    norm_start = start_time.strftime("%H:%M")
    norm_end = end_time.strftime("%H:%M")

    try:
        earliest = datetime.strptime(earliest_start, "%H:%M").time() if earliest_start else None
        latest = datetime.strptime(latest_end, "%H:%M").time() if latest_end else None
    except ValueError:
        raise BusinessException(code=400, message="时间窗口格式错误，请使用 HH:mm")
    if (earliest and start_time < earliest) or (latest and end_time > latest):
        reason = f"超出原时间窗口 {earliest_start or '00:00'}–{latest_end or '23:59'}。"
        if latest and end_time > latest and duration_minutes:
            deadline = datetime.combine(day, latest)
            remaining = int((deadline - datetime.combine(day, start_time)).total_seconds() // 60)
            # 这里只解释时间边界，改动仍需用户确认并重新检查占用。
            if 0 < remaining < duration_minutes <= 1440:
                last = deadline - timedelta(minutes=duration_minutes)
                if last.date() == day and (not earliest or last.time() >= earliest):
                    reason += (f"保留 {duration_minutes} 分钟需最晚 {last:%H:%M} 开始，"
                               f"保留 {norm_start} 开始最多可用 {remaining} 分钟。")
        raise BusinessException(code=400, message=reason + "请用户选择调整时段、时长或放宽限制后重新规划。")
    actual = (datetime.combine(day, end_time) - datetime.combine(day, start_time)).seconds // 60
    if duration_minutes is not None and actual != duration_minutes:
        raise BusinessException(code=400, message=f"需连续使用 {duration_minutes} 分钟，请调整时段或重新规划")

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
        raise conflict("hours_changed", f"实验室从 {lab.open_time} 开始开放")
    if close_time is not None and end_time > close_time:
        raise conflict(
            "hours_changed", f"实验室在 {lab.close_time} 关闭，请提前结束"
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
        exclude_reservation_id=exclude_reservation_id,
    )

    if conflict_query.first() is not None:
        raise conflict("slot_taken", "该时段已被预约，请选择其他时间", device=True)

    # 6. 校验备注长度
    clean_remark = (remark or "").strip()
    if len(clean_remark) > 500:
        raise BusinessException(code=400, message="预约备注不能超过500个字符")
    notice = _gpu_notice(
        db, lab, equipment, user_id, day, norm_start, norm_end, for_update, group_minutes,
        exclude_reservation_id=exclude_reservation_id,
    )
    if for_update and notice and not clean_remark:
        raise BusinessException(code=400, message=notice)

    return {
        "lab": lab,
        "equipment": equipment,
        "date": norm_date,
        "start_time": norm_start,
        "end_time": norm_end,
        "remark": clean_remark,
        "min_capacity": min_capacity,
        "earliest_start": earliest_start,
        "latest_end": latest_end,
        "duration_minutes": duration_minutes,
        "policy_notice": notice,
    }
