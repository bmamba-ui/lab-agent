from langchain.tools import tool, ToolRuntime
from sqlalchemy import or_
from app.common.exception import BusinessException
from app.database import SessionLocal
from app.models.lab import Lab
from app.models.equipment import Equipment
from app.models.reservation import Reservation
from app.models.user import User
from app.services.admin_analytics import (
    analyze_equipment_utilization,
    analyze_lab_utilization,
    analyze_peak_hours,
    analyze_pending_review_queue,
    detect_reservation_anomalies,
    execute_admin_readonly_sql,
    generate_operations_report,
    generate_scheduling_advice,
    simulate_maintenance_or_closure_impact,
)
from app.services.reservation_service import (
    build_active_resource_reservations_query,
    explicit_headcount,
    reservation_ended,
    reservation_constraints,
    ReservationConflict,
    validated_draft,
)
from app.services.reservation_planner import build_slot_plan
from app.services.reservation_recovery import recover_plan
from app.services.proactive_service import (
    create_watch_task,
    list_user_notifications,
    list_watch_tasks,
    mark_notification_read,
    update_watch_task_status,
)
from app.services.reservation_lifecycle import (
    analyze_maintenance_and_disruptions,
    analyze_reservation_detail,
    analyze_reservation_history,
    analyze_self_conflicts,
    get_personal_schedule,
    list_user_coordination_requests,
    prepare_coordination_draft,
    prepare_reschedule_plan_or_draft,
    query_user_reservations,
)
from typing import Literal
from sqlalchemy.orm import joinedload

# date:年月日，datetime：年月日时分秒+微秒,`datetime` 用于完整时间戳
# a=date(2026,12,8)  a=2026-12-08;b=datetime(2026, 12, 8, 14, 30, 0)  b=2026-12-08 14:30:00
from datetime import date, datetime, timedelta, timezone

import asyncio
import re

CHINA_TZ = timezone(timedelta(hours=8))


@tool
def search_open_labs(keyword: str = "") -> dict:
    """查询状态为开放的实验室，可按名称或位置搜索。
    返回名称、位置、容纳人数和开放时间，最多返回20条。
    开放状态不代表某个预约时段一定空闲。
    """
    keyword = keyword.strip()
    with SessionLocal() as db:
        base_query = db.query(Lab).filter(Lab.status == 1)

        def query_by_kw(kw: str):
            q = base_query
            if kw:
                q = q.filter(
                    or_(Lab.name.ilike(f"%{kw}%"), Lab.location.ilike(f"%{kw}%"))
                )
            return q.count(), q.order_by(Lab.id.asc()).limit(20).all()

        total, labs = query_by_kw(keyword)

        # 兜底：如搜“人工智能实验室”无结果，剥离常见后缀“实验室”后用核心词再查一次
        if total == 0 and keyword:
            for suffix in ("实验室", "实训室", "机房"):
                if keyword.endswith(suffix) and len(keyword) > len(suffix):
                    fallback_kw = keyword[: -len(suffix)].strip()
                    total, labs = query_by_kw(fallback_kw)
                    break

        items = [
            {
                "id": lab.id,
                "name": lab.name,
                "location": lab.location,
                "capacity": lab.capacity,
                "open_time": lab.open_time,
                "close_time": lab.close_time,
            }
            for lab in labs
        ]
        return {"total": total, "labs": items}


@tool
def search_lab_equipment(lab_id: int, keyword: str = "") -> dict:
    """查询某个开放实验室的设备，可按设备名称搜索，最多返回20条。
    lab_id 应使用 search_open_labs 返回的真实实验室ID，不要猜测。
    quantity 是设备登记数量，不是某个预约时段的剩余数量。
    """

    keyword = keyword.strip()

    with SessionLocal() as db:
        # 确认实验室存在，并且处于开放状态
        lab = (
            db.query(Lab)
            .filter(
                Lab.id == lab_id,
                Lab.status == 1,
            )
            .first()
        )

        if lab is None:
            return {"error": "未找到对应的开放实验室"}

        # 查询属于这个实验室的设备
        query = db.query(Equipment).filter(Equipment.lab_id == lab_id)

        if keyword:
            query = query.filter(Equipment.name.ilike(f"%{keyword}%"))

        total = query.count()

        rows = query.order_by(Equipment.id.asc()).limit(20).all()

        items = []

        for equipment in rows:
            items.append(
                {
                    "id": equipment.id,
                    "name": equipment.name,
                    "spec": equipment.spec,
                    "quantity": equipment.quantity,
                    "status": "正常" if equipment.status == 1 else "维修",
                }
            )

        return {
            "lab_id": lab.id,
            "lab_name": lab.name,
            "total": total,
            "equipment": items,
        }


@tool
def get_lab_booked_slots(lab_id: int, reservation_date: str) -> dict:
    """查询开放实验室在指定日期已经被占用的时段。
    日期格式为 YYYY-MM-DD，lab_id 使用实验室查询工具返回的真实ID。
    仅查询实验室预约，不包含设备预约。
    待审核、已通过的预约算占用。
    """
    try:
        day = date.fromisoformat(reservation_date.strip()).isoformat()
    except ValueError:
        return {"error": "日期格式错误，请使用YYYY-MM-DD"}
    with SessionLocal() as db:
        lab = db.query(Lab).filter(Lab.id == lab_id, Lab.status == 1).first()
        if lab is None:
            return {"error": "未找到对应的开放实验室"}
        reservations = (
            build_active_resource_reservations_query(
                db,
                lab_id=lab_id,
                equipment_id=None,
                reservation_date=day,
            )
            .order_by(Reservation.start_time.asc())
            .all()
        )
        slots = []
        for reservation in reservations:
            slots.append(
                {"start_time": reservation.start_time, "end_time": reservation.end_time}
            )
        return {
            "lab_id": lab.id,
            "lab_name": lab.name,
            "date": day,
            "open_time": lab.open_time,
            "close_time": lab.close_time,
            "booked_slots": slots,
        }


@tool
def get_equipment_booked_slots(
    equipment_id: int,
    reservation_date: str,
) -> dict:
    """查询某台设备在指定日期已经被占用的时段。
    equipment_id 使用 search_lab_equipment 返回的真实设备ID。
    日期格式为 YYYY-MM-DD。
    待审核、已通过的设备预约算占用。
    """

    try:
        day = date.fromisoformat(reservation_date.strip()).isoformat()
    except ValueError:
        return {"error": "日期格式错误，请使用 YYYY-MM-DD"}

    with SessionLocal() as db:
        # 根据设备ID取得设备
        equipment = db.get(Equipment, equipment_id)

        if equipment is None:
            return {"error": "设备不存在"}

        # 确认设备所属实验室处于开放状态
        lab = (
            db.query(Lab)
            .filter(
                Lab.id == equipment.lab_id,
                Lab.status == 1,
            )
            .first()
        )

        if lab is None:
            return {"error": "设备所属实验室当前未开放"}

        reservations = (
            build_active_resource_reservations_query(
                db,
                lab_id=lab.id,
                equipment_id=equipment.id,
                reservation_date=day,
            )
            .order_by(Reservation.start_time.asc())
            .all()
        )

        slots = []

        for reservation in reservations:
            slots.append(
                {
                    "start_time": reservation.start_time,
                    "end_time": reservation.end_time,
                }
            )

        return {
            "lab_name": lab.name,
            "equipment_id": equipment.id,
            "equipment_name": equipment.name,
            "equipment_status": "正常" if equipment.status == 1 else "维修",
            "date": day,
            "open_time": lab.open_time,
            "close_time": lab.close_time,
            "booked_slots": slots,
        }


def _question(state: dict) -> str:
    return next((str(m.content) for m in reversed(state.get("messages", []))
                 if getattr(m, "type", None) == "human"), "")


def _prepare_draft(db, values, runtime, *, direct=False):
    state = runtime.state if runtime else {}
    active = state.get("active_draft") or {}
    if direct and active.get("items"):
        return {"error": "当前有待确认的组合预约，请先完成、重新规划或放弃整组，不能直接覆盖为单笔。"}
    if (direct and active.get("draft_type") == "reservation"
            and all(active.get(k) == values.get(k) for k in ("lab_id", "equipment_id", "date"))):
        # 同一资源同一天重复填单也不能悄悄丢掉待确认草稿上的硬约束。
        for key, limit in reservation_constraints(active).items():
            if key == "min_capacity":
                values[key] = max(limit, values.get(key) or 0)
            elif values.get(key) not in (None, limit):
                return {"error": "与待确认草稿的时间条件不同，请先重新规划或放弃原草稿。"}
            else:
                values[key] = limit
    count = explicit_headcount(_question(state))
    if count and (values.get("min_capacity") or 0) < count:
        values["min_capacity"] = count
    try:
        draft = validated_draft(db, values, state.get("user_id"))
    except ReservationConflict as err:
        if direct:
            return {"error": err.message, "conflict": err.data}
        task = state.get("active_task") or {}
        return recover_plan(db, values, err, source_id=task.get("plan_message_id") or task.get("draft_message_id"),
                            draft_id=task.get("draft_message_id"), user_id=state.get("user_id"))
    except BusinessException as err:
        return {"error": err.message}
    return {"reservationDraft": draft,
            "message": draft.get("policy_notice") or "预约资料已核验，尚未提交，请用户核对卡片后确认。"}


@tool
def prepare_lab_reservation(
    lab_id: int, reservation_date: str, start_time: str, end_time: str, remark: str = "",
    min_capacity: int | None = None, earliest_start: str | None = None,
    latest_end: str | None = None, duration_minutes: int | None = None,
    *, runtime: ToolRuntime = None,
) -> dict:
    """整理仅预约实验室的待确认资料，不提交。lab_id 来自本轮查询。
    日期 YYYY-MM-DD，时间 HH:mm，缺少起止时间先询问。
    明确人数必须传 min_capacity。仅将用户指定的硬性时间窗、固定时长传入对应可选字段。
    """
    with SessionLocal() as db:
        return _prepare_draft(db, dict(
            lab_id=lab_id, date=reservation_date, start_time=start_time, end_time=end_time,
            remark=remark, min_capacity=min_capacity, earliest_start=earliest_start,
            latest_end=latest_end, duration_minutes=duration_minutes,
        ), runtime, direct=True)


@tool
def prepare_equipment_reservation(
    equipment_id: int, reservation_date: str, start_time: str, end_time: str, remark: str = "",
    min_capacity: int | None = None, earliest_start: str | None = None,
    latest_end: str | None = None, duration_minutes: int | None = None,
    *, runtime: ToolRuntime = None,
) -> dict:
    """整理设备预约的待确认资料，不提交。equipment_id 来自本轮设备查询。
    日期 YYYY-MM-DD，时间 HH:mm，缺少起止时间先询问。
    明确人数必须传 min_capacity。仅将用户指定的硬性时间窗、固定时长传入对应可选字段。
    """
    with SessionLocal() as db:
        equipment = db.get(Equipment, equipment_id)
        if equipment is None:
            return {"error": "设备不存在"}
        return _prepare_draft(db, dict(
            lab_id=equipment.lab_id, equipment_id=equipment_id, date=reservation_date,
            start_time=start_time, end_time=end_time, remark=remark, min_capacity=min_capacity,
            earliest_start=earliest_start, latest_end=latest_end, duration_minutes=duration_minutes,
        ), runtime, direct=True)


@tool
def get_my_reservation(
    runtime: ToolRuntime,
    status: Literal[0, 1, 2, 3] | None = None,
    page: int = 1,
    reservation_id: int | None = None,
    lab_keyword: str = "",
    equipment_keyword: str = "",
    date_from: str | None = None,
    date_to: str | None = None,
    sort: Literal["desc", "asc"] = "desc",
    page_size: int = 10,
) -> dict:
    """精准查询当前登录用户本人的预约记录，支持按预约编号、实验室、设备、日期范围和状态筛选。
    status 不传时查询全部状态：0待审核，1已通过，2已拒绝，3已取消。
    sort="desc" 默认按最新编号倒序；查日程顺序可传 sort="asc" 按日期时间升序。
    每条记录同时返回所属实验室与设备的当前实时状态及是否存在维修/关闭等异常。
    """
    user_id = runtime.state.get("user_id")
    if type(user_id) is not int or user_id < 1:
        return {"error": "未取得有效登录身份，请重新登录"}
    with SessionLocal() as db:
        try:
            return query_user_reservations(
                db,
                user_id,
                reservation_id=reservation_id,
                status=status,
                lab_keyword=lab_keyword,
                equipment_keyword=equipment_keyword,
                date_from=date_from,
                date_to=date_to,
                sort=sort,
                page=page,
                page_size=page_size,
            )
        except BusinessException as err:
            return {"error": err.message}


@tool
def analyze_my_reservations(
    runtime: ToolRuntime,
    focus: Literal["detail", "schedule", "impacts", "conflicts", "history", "coordination"],
    reservation_id: int | None = None,
    keyword: str = "",
    status: Literal[0, 1, 2, 3] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    days: int = 7,
    include_alternatives: bool = True,
    limit: int = 3,
) -> dict:
    """预约后全生命周期只读分析工具（仅查询当前登录用户本人数据）：
    - focus="detail": 预约详情分析与审核进度追踪（解释为何待审核/已拒绝/是否受异常影响及关联协调单），可传 reservation_id 或 keyword。
    - focus="schedule": 个人日程管理，按时间顺序汇总未来一周(days=7)/一个月(days=30)或指定日期范围的预约，并标注冲突和异常。
    - focus="impacts": 设备维修/实验室关闭影响分析，检查本人未结束预约是否受影响；include_alternatives=True 时附带替代方案卡片。
    - focus="conflicts": 本人预约冲突分析，检测本人多个有效预约是否存在时间重叠。
    - focus="history": 个人预约历史与习惯分析（默认过去90天，可通过 days 指定）。
    - focus="coordination": 查询本人已提交的资源协调/特殊权限申请记录与处理进展。
    """
    user_id = runtime.state.get("user_id")
    if type(user_id) is not int or user_id < 1:
        return {"error": "未取得有效登录身份，请重新登录"}
    with SessionLocal() as db:
        try:
            if focus == "detail":
                return analyze_reservation_detail(
                    db,
                    user_id,
                    reservation_id=reservation_id,
                    keyword=keyword,
                    status=status,
                )
            if focus == "schedule":
                return get_personal_schedule(
                    db,
                    user_id,
                    date_from=date_from,
                    date_to=date_to,
                    days=days,
                )
            if focus == "impacts":
                return analyze_maintenance_and_disruptions(
                    db,
                    user_id,
                    keyword=keyword,
                    date_from=date_from,
                    include_alternatives=include_alternatives,
                    limit=limit,
                )
            if focus == "conflicts":
                return analyze_self_conflicts(
                    db,
                    user_id,
                    date_from=date_from,
                    date_to=date_to,
                )
            if focus == "history":
                return analyze_reservation_history(
                    db,
                    user_id,
                    days=days if days != 7 else 90,
                )
            if focus == "coordination":
                return list_user_coordination_requests(db, user_id, limit=max(limit, 10))
            return {"error": "不支持的分析类型"}
        except BusinessException as err:
            return {"error": err.message}


@tool
def prepare_reschedule_reservation(
    runtime: ToolRuntime,
    reservation_id: int,
    target_date: str | None = None,
    target_dates: list[str] | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    earliest_start: str | None = None,
    latest_end: str | None = None,
    duration_minutes: int | None = None,
    new_lab_id: int | None = None,
    new_equipment_id: int | None = None,
    lab_keyword: str = "",
    equipment_keyword: str = "",
    min_capacity: int | None = None,
    preferred_location: str = "",
    remark: str | None = None,
    cancel_original: bool = True,
    search_alternatives: bool = False,
    limit: int = 5,
) -> dict:
    """预约改期或更换实验室/设备的安全辅助工具，绝不提前取消原预约。
    reservation_id 必须来自本轮查询或工作记忆中已核实的本人预约编号。
    - 若用户只给了目标日期/时间窗口或想找替代设备/实验室（如“改到周五下午”“换台可用的分析仪”），会保留原时长与条件搜索可用方案并返回结构化推荐卡片；
    - 若用户明确了新日期与起止时间，直接校验并生成带原预约关联的安全改期草稿（由用户点击确认后在同一事务内提交新申请并取消原单，任一步失败原单完好无损）。
    - 若用户希望保留原预约先提交新申请，传 cancel_original=False。
    """
    user_id = runtime.state.get("user_id")
    if type(user_id) is not int or user_id < 1:
        return {"error": "未取得有效登录身份，请重新登录"}
    if reservation_id < 1:
        return {"error": "预约编号必须大于等于1"}
    count = explicit_headcount(_question(runtime.state or {}))
    if count and (min_capacity is None or min_capacity < count):
        min_capacity = count
    with SessionLocal() as db:
        try:
            return prepare_reschedule_plan_or_draft(
                db,
                user_id,
                reservation_id=reservation_id,
                target_date=target_date,
                target_dates=target_dates,
                start_time=start_time,
                end_time=end_time,
                earliest_start=earliest_start,
                latest_end=latest_end,
                duration_minutes=duration_minutes,
                new_lab_id=new_lab_id,
                new_equipment_id=new_equipment_id,
                lab_keyword=lab_keyword,
                equipment_keyword=equipment_keyword,
                min_capacity=min_capacity,
                preferred_location=preferred_location,
                remark=remark,
                cancel_original=cancel_original,
                search_alternatives=search_alternatives,
                limit=limit,
            )
        except BusinessException as err:
            return {"error": err.message}


@tool
def prepare_coordination_request(
    runtime: ToolRuntime,
    request_type: Literal["equipment_swap", "time_coordination", "special_permission", "other"],
    reason: str,
    reservation_id: int | None = None,
    desired_change: str = "",
    title: str = "",
) -> dict:
    """准备资源协调或特殊使用权限申请的待确认草稿，不直接提交，也不代替管理员审批或换机。
    - equipment_swap: 已预约设备维修/故障需管理员协调同类设备；
    - time_coordination: 需管理员协助调整时段；
    - special_permission: 超出常规 GPU 额度或特殊使用权限申请；
    - other: 其他协调诉求。
    关联已有预约时必须传已核实的本人 reservation_id。生成草稿后需用户点击确认卡片提交。
    """
    user_id = runtime.state.get("user_id")
    if type(user_id) is not int or user_id < 1:
        return {"error": "未取得有效登录身份，请重新登录"}
    with SessionLocal() as db:
        try:
            return prepare_coordination_draft(
                db,
                user_id,
                request_type=request_type,
                reason=reason,
                reservation_id=reservation_id,
                desired_change=desired_change,
                title=title,
            )
        except BusinessException as err:
            return {"error": err.message}


@tool
def prepare_cancel_reservation(runtime: ToolRuntime, reservation_id: int) -> dict:
    """准备取消当前登录用户本人的一条预约，不执行取消。
    reservation_id 是预约编号。
    未明确要取消哪一条时，先查询本人预约并让用户选择。
    """
    user_id = runtime.state.get("user_id")
    if type(user_id) is not int or user_id < 1:
        return {"error": "未取得有效登录身份，请重新登录"}

    if reservation_id < 1:
        return {"error": "预约编号必须大于等于1"}
    with SessionLocal() as db:
        query = db.query(Reservation).filter(
            Reservation.user_id == user_id, Reservation.id == reservation_id
        )
        reservation = query.options(
            joinedload(Reservation.lab), joinedload(Reservation.equipment)
        ).first()
        if reservation is None:
            return {"error": "未找到属于当前用户的这条预约"}

        if reservation.status not in (0, 1):
            return {"error": "只有待审核、已通过的预约可以取消"}
        if reservation_ended(reservation):
            return {"error": "预约已结束，无法取消。"}
        return {
            "cancellationDraft": {
                "reservation_id": reservation.id,
                "lab_name": (
                    reservation.lab.name if reservation.lab else "未找到实验室"
                ),
                "equipment_name": (
                    reservation.equipment.name if reservation.equipment else None
                ),
                "date": reservation.date,
                "start_time": reservation.start_time,
                "end_time": reservation.end_time,
                "status": reservation.status,
                "status_name": ("待审核" if reservation.status == 0 else "已通过"),
            },
            "message": "请用户核对取消确认卡片，当前尚未取消预约。",
        }


@tool
async def search_lab_policies(query: str) -> dict:
    """检索实验室预约规则、取消政策、安全准入、门禁、大型仪器/设备操作规范、故障报修及常见问题手册。
    仅在用户询问规章制度、流程规则、设备使用注意事项或常见疑问时调用。
    普通问候或纯查询实验室/设备/占用/本人预约数据时不需要调用。
    """
    query = query.strip()
    if not query:
        return {"error": "检索关键词不能为空"}
    from app.kb import search_kb_rerank

    docs = await asyncio.to_thread(search_kb_rerank, query)
    if not docs:
        return {
            "matched": 0,
            "items": [],
            "message": "知识库中未检索到与该问题相关的规则或操作说明。",
        }

    items = [
        {
            "source": d["source"],
            "section": d.get("section", ""),
            "score": d.get("score", 0.0),
            "content": d["text"],
        }
        for d in docs
    ]
    return {"matched": len(items), "items": items}


@tool
def recommend_reservation_slots(
    resource_type: Literal["lab", "equipment", "bundle"] | None = None,
    reservation_date: str | None = None,
    duration_minutes: int = 120,
    lab_keyword: str = "",
    equipment_keyword: str = "",
    min_capacity: int | None = None,
    earliest_start: str | None = None,
    latest_end: str | None = None,
    preferred_start_time: str | None = None,
    limit: int = 5,
    lock_window: bool = True,
    reservation_dates: list[str] | None = None,
    date_mode: Literal["any", "all"] = "any",
    same_resource: bool = True,
    same_time: bool = False,
    day_starts: dict[str, str] | None = None,
    preferred_location: str = "",
    replan: bool = False,
) -> dict:
    """按约束规划预约。lab 仅房间，equipment 仅设备，bundle 同时预订整间房和同室指定设备。
    单日 reservation_date，多日 reservation_dates（至多7天），any 任选一天，all 每天都要。
    all 时默认固定资源，same_time 指定每天同一时段。preferred_location 是软偏好。
    修改上次规划用 replan=true，只提交变化字段，服务端合并其他条件并实时复查占用。
    """
    query = dict(resource_type=resource_type, duration_minutes=duration_minutes,
                 reservation_date=reservation_date, reservation_dates=reservation_dates,
                 lab_keyword=lab_keyword, equipment_keyword=equipment_keyword,
                 min_capacity=min_capacity, earliest_start=earliest_start, latest_end=latest_end,
                 preferred_start_time=preferred_start_time, preferred_location=preferred_location,
                 date_mode=date_mode, same_resource=same_resource, same_time=same_time,
                 day_starts=day_starts, limit=limit)
    with SessionLocal() as db:
        try:
            return build_slot_plan(db, query, lock_window=lock_window, replan=replan)
        except BusinessException as err:
            return {"error": err.message}


@tool
def update_active_reservation_draft(
    runtime: ToolRuntime,
    recommendation_rank: int | None = None,
    reservation_date: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    shift_minutes: int | None = None,
    edit_date: str | None = None,
    candidate_id: str | None = None,
    min_capacity: int | None = None,
    remark: str | None = None,
) -> dict:
    """按 candidate_id 选推荐，单批可用 recommendation_rank。修改待确认草稿可平移 shift_minutes、改备注、日期、时间或增加人数。
    组合草稿只改某天时用 edit_date 和 shift_minutes 或 start_time，保留其余场次。
    选方案时 reservation_date 仅用于核对日期。跨批方案必须用最新的 candidate_id，不得猜测。
    """
    state = runtime.state or {}
    if candidate_id is not None or recommendation_rank is not None:
        recs = state.get("recommendations") or []
        batches = {r["candidate_id"].rsplit("-", 1)[0] for r in recs if r.get("candidate_id")}
        if not candidate_id and (len(batches) > 1 or (state.get("active_task") or {}).get("multiple_batches")):
            return {"error": "有多批方案，请按日期和资源核实对应的 candidate_id 或请用户点选卡片。"}
        base = next((r for r in recs if
                     (candidate_id is None or r.get("candidate_id") == candidate_id)
                     and (recommendation_rank is None or r.get("rank") == recommendation_rank)), None)
        days = {int(d) for d in re.findall(r"(?<!\d)([0-3]?\d)\s*[日号](?!实验室|教室|楼|设备|会议室)", _question(state))}
        if (not base or (reservation_date and reservation_date.strip() != base["date"])
                or (len({r["date"] for r in recs}) > 1 and len(days) == 1 and int(base["date"][-2:]) not in days)):
            return {"error": "方案不存在、已过期或日期不匹配，请核对最新方案或重新规划。"}
        base = {**base, "plan_query": state.get("constraints") or base.get("plan_query")}
    else:
        base = state.get("active_draft")
        if not isinstance(base, dict) or base.get("draft_type") != "reservation":
            return {"error": "当前没有正在编辑的待确认预约草稿，请先明确目标或查询推荐方案。"}

    if edit_date and not base.get("items"):
        return {"error": "edit_date 仅用于已选定的组合草稿。"}
    if base.get("items") or base.get("sessions") or base.get("bundle"):
        if edit_date:
            edit_date = edit_date.strip()
            dates = {i["date"] for i in base["items"]}
            if edit_date not in dates or (shift_minutes is None and not start_time):
                return {"error": "请核实要调整的日期，提供新的开始时间或平移分钟数。"}
            if len(dates) > 1 and (base.get("plan_query") or {}).get("same_time"):
                return {"error": "原条件要求每天同一时段，单日修改前请确认是否放宽并重新规划。"}
        if end_time or (start_time and not edit_date) or (base.get("items") and reservation_date):
            return {"error": "调整整组日期或起止时间，请用 replan=true 重新规划并重新选择。"}
        if edit_date and start_time:
            if shift_minutes is not None:
                return {"error": "不能同时指定开始时间和平移分钟数。"}
            original = next(i for i in base["items"] if i["date"] == edit_date)
            try:
                delta = datetime.strptime(start_time.strip(), "%H:%M") - datetime.strptime(original["start_time"], "%H:%M")
            except ValueError:
                return {"error": "开始时间格式错误，请使用 HH:mm。"}
            shift_minutes = int(delta.total_seconds() // 60)
            start_time = None
        if shift_minutes is not None:
            if not shift_minutes or abs(shift_minutes) > 720:
                return {"error": "平移幅度需在 -720 到 720 分钟之间且不为 0。"}
            field = "items" if base.get("items") else "sessions"
            shifted = []
            for slot in base.get(field, [base]):
                row = dict(slot)
                if not edit_date or row["date"] == edit_date:
                    for k in ("start_time", "end_time"):
                        dt = datetime.strptime(row[k], "%H:%M")
                        moved = dt + timedelta(minutes=shift_minutes)
                        if dt.date() != moved.date():
                            return {"error": "平移后时段跨天，请重新规划。"}
                        row[k] = moved.strftime("%H:%M")
                shifted.append(row)
            base = {**base, field: shifted}
            if base.get("plan_query"):
                base["plan_query"] = dict(base["plan_query"],
                                          day_starts={i["date"]: i["start_time"] for i in shifted})
            shift_minutes = None
    if shift_minutes is not None and (start_time or end_time):
        return {"error": "平移分钟数与指定起止时间不能同时使用"}
    if min_capacity is not None and min_capacity < (base.get("min_capacity") or 1):
        return {"error": "降低人数要求请重新规划。"}
    target_date = reservation_date.strip() if reservation_date else base["date"]
    target_start = start_time.strip() if start_time else base["start_time"]
    target_end = end_time.strip() if end_time else base["end_time"]
    target_remark = remark.strip() if remark is not None else base.get("remark", "")

    if shift_minutes is not None and start_time is None and end_time is None:
        if shift_minutes == 0 or abs(shift_minutes) > 720:
            return {"error": "时间平移幅度需在 -720 到 720 分钟之间且不为 0"}
        try:
            day_obj = datetime.strptime(target_date, "%Y-%m-%d").date()
            s_dt = datetime.combine(
                day_obj, datetime.strptime(target_start, "%H:%M").time()
            ) + timedelta(minutes=shift_minutes)
            e_dt = datetime.combine(
                day_obj, datetime.strptime(target_end, "%H:%M").time()
            ) + timedelta(minutes=shift_minutes)
        except ValueError:
            return {"error": "草稿原有日期或时间格式无效，请重新指定起止时间"}
        if s_dt.date() != day_obj or e_dt.date() != day_obj:
            return {"error": "调整后的时段跨天，超出单日预约范围，请指定当天有效时段"}
        target_start = s_dt.strftime("%H:%M")
        target_end = e_dt.strftime("%H:%M")

    with SessionLocal() as db:
        return _prepare_draft(db, {
            **base, "date": target_date, "start_time": target_start, "end_time": target_end,
            "remark": target_remark, "min_capacity": min_capacity or base.get("min_capacity"),
        }, runtime)


@tool
def manage_user_memory(
    runtime: ToolRuntime,
    action: Literal["get", "update", "clear"],
    preferred_lab: str | None = None,
    preferred_equipment: str | None = None,
    preferred_period: str | None = None,
    usual_duration: int | None = None,
    default_remark: str | None = None,
    custom_notes: str | None = None,
) -> dict:
    """查看、更新或清空当前登录用户的跨会话预约偏好（长期记忆）。
    用户明确要求保存或清空时调用 update 或 clear。询问本人偏好优先直接使用本轮已加载的信息，
    仅在信息不可用或需要重新核实时调用 get。
    """
    user_id = runtime.state.get("user_id")
    if type(user_id) is not int or user_id < 1:
        return {"error": "未取得有效登录身份，请重新登录"}

    from app.services.ai_memory_service import (
        get_user_memory,
        update_user_memory,
    )

    with SessionLocal() as db:
        try:
            if action == "get":
                return {"memory": get_user_memory(db, user_id)}
            question = _question(runtime.state)
            if action == "clear":
                if not re.search(r"清空|清除|删除|忘掉|忘记|重置", question) or re.search(
                    r"不要|不许|禁止|别|不用|如何|怎么|只(?:想)?(?:查|看|问)", question
                ):
                    return {"error": "没有明确的清空请求，未更改个人偏好。"}
                return {"requiresMemoryClearConfirmation": True,
                        "message": "偏好尚未清空。请用户点击「清空偏好」并确认。"}
            if (not re.search(r"记住|记一下|记下|保存|设为|设置|设成|改成|改为|更新|修改|以后.{0,10}(?:都|默认)", question)
                    or re.search(r"不要|别(?:再)?(?:记|改|存|保存|修改)|不许|禁止|无需|不用|只(?:想)?(?:查|看|问)"
                                 r"|什么|哪些|怎么|如何|吗[？?]?$|是否|有没有|是不是|查看|查询", question)):
                return {"error": "没有明确的保存请求，未更改个人偏好。请用户确认要记录的偏好。"}

            kwargs: dict = {}
            if preferred_lab is not None:
                kwargs["preferred_lab"] = preferred_lab
            if preferred_equipment is not None:
                kwargs["preferred_equipment"] = preferred_equipment
            if preferred_period is not None:
                kwargs["preferred_period"] = preferred_period
            if usual_duration is not None:
                kwargs["usual_duration"] = usual_duration
            if default_remark is not None:
                kwargs["default_remark"] = default_remark
            if custom_notes is not None:
                kwargs["custom_notes"] = custom_notes
            if not kwargs or any(isinstance(v, str) and not v.strip() for v in kwargs.values()):
                return {"error": "请至少提供一项需要记住的偏好内容"}

            updated = update_user_memory(db, user_id, **kwargs)
            return {"memory": updated, "message": "已更新你的跨会话预约偏好。"}
        except BusinessException as err:
            return {"error": err.message}


_TASK_ACTIONS = {"pause": "暂停", "resume": "恢复|重启|继续", "cancel": "取消|删除|退订|停止"}


def _authorized_task_change(question: str, action: str, task_id: int | None) -> bool:
    """只信当前用户原话。歧义时保留原状态，让用户补充任务编号或使用任务面板。"""
    text = re.sub(r"\s+", "", question).strip("。！!，,")
    if action in _TASK_ACTIONS:
        # 仅接受单个明确指令，避免把预约号、其他任务编号或询问操作方法当作授权。
        verb = f"(?:{_TASK_ACTIONS[action]})"
        target = rf"(?:我的)?(?:后台)?(?:(?:监控|提醒|订阅|候补)?任务|提醒|订阅)(?:编号|号)?[:：]?[#＃]?{task_id}号?"
        return bool(re.fullmatch(
            rf"(?:麻烦|请|帮忙)?(?:帮我|为我|给我)?(?:把|将)?(?:{verb}(?:一下|掉)?{target}|{target}{verb})(?:一下|吧)?",
            text,
        ))
    # “告诉我有没有空位”是查询；“一有空位就告诉我”才包含后续通知的委托。
    if re.search(
        r"不要|别再|别给|别帮|别.{0,6}(?:提醒|通知|关注|监控|订阅|盯|候补|创建)|不必|不用|不想|不需要|无需|禁止|"
        r"如何|怎么|是否|有哪些|查看|查询|看看|只(?:想)?(?:查|看|问)|已(?:经)?订阅|"
        r"不(?:再|要再)?(?:提醒|通知|关注|监控|订阅|盯|候补|创建)|有没有.{0,8}(?:给我|帮我|订阅|提醒|通知)|"
        r"(?:取消|暂停|恢复|停止|删除|退订)(?:我的|后台)?(?:任务|监控|提醒|通知|订阅|候补)|退订",
        text,
    ):
        return False
    return bool(re.search(
        r"(?:提醒|通知|叫)我|(?:请|帮我|给我|替我|为我|持续|一直|时刻)(?:持续)?(?:盯|留意|关注|监控|候补|订阅)|"
        r"(?:^|[，,。])(?:盯着|持续关注|监控|订阅|候补)|"
        r"(?:设置|添加|开启|创建|开通|安排|加入|设个|设一个).{0,24}(?:通知|提醒|监控|订阅|候补)|"
        r"(?:一旦|如果|空出来|有空位|有结果|审核通过|开始前).{0,16}(?:就|再|及时|马上|立即)告诉我|"
        r"(?:空出来|有空位|有结果|审核通过)(?:了)?[，,]?告诉我",
        text,
    ))


@tool
def manage_proactive_tasks(
    runtime: ToolRuntime,
    action: Literal["create", "list", "pause", "resume", "cancel"],
    task_id: int | None = None,
    task_type: Literal["slot_watch", "start_reminder", "review_watch", "disruption_watch"] | None = None,
    reservation_id: int | None = None,
    resource_type: Literal["lab", "equipment", "bundle"] | None = None,
    lab_keyword: str = "",
    equipment_keyword: str = "",
    min_capacity: int | None = None,
    duration_minutes: int = 120,
    reservation_date: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    days: int | None = None,
    earliest_start: str | None = None,
    latest_end: str | None = None,
    preferred_location: str = "",
    remind_before_minutes: int = 30,
    notify_once: bool | None = None,
    expire_days: int | None = None,
    status: str | None = None,
    title: str = "",
) -> dict:
    """管理当前登录用户的持久化后台任务（空闲/候补监控、开始前提醒、审核结果追踪、设备故障预警）。
    - action="create"：仅在用户明确要求监控、盯着、候补、提醒或持续关注时创建持久化任务（后台只会主动通知，绝不自动下单）：
      * slot_watch：资源空闲订阅或候补任务（可传 reservation_date 或 date_from/date_to/days、equipment_keyword/lab_keyword、min_capacity、earliest_start/latest_end、duration_minutes）。
      * start_reminder：预约开始前提醒（传 reservation_id 和 remind_before_minutes，默认30分钟）。
      * review_watch：审核进度追踪通知（传 reservation_id 追踪单笔，或不传追踪本人全部待审核预约）。
      * disruption_watch：设备维修/实验室关闭异常预警。
    - action="list"：查询本人已有后台任务列表。
    - action="pause" / "resume" / "cancel"：仅当用户本轮明确指明操作和任务编号时调用，否则先列出任务。
    """
    user_id = runtime.state.get("user_id")
    if type(user_id) is not int or user_id < 1:
        return {"error": "未取得有效登录身份，请重新登录"}

    with SessionLocal() as db:
        try:
            if action == "list":
                return list_watch_tasks(db, user_id, status=status, task_type=task_type)
            question = _question(runtime.state or {})
            if not _authorized_task_change(question, action, task_id):
                if action == "create":
                    return {"error": "未检测到明确的后台监控或提醒委托，未创建后台任务。"}
                return {"error": "未更改后台任务。请明确操作和任务编号，例如“暂停任务 #3”，或在提醒面板操作。"}
            if action in ("pause", "resume", "cancel"):
                if task_id is None or task_id < 1:
                    return {"error": "请提供有效的后台任务编号 task_id"}
                task = update_watch_task_status(db, user_id, task_id, action=action)
                verb = {"pause": "已暂停", "resume": "已恢复运行", "cancel": "已取消"}[action]
                return {"task": task, "message": f"后台任务 #{task['id']} {verb}。"}

            if not task_type:
                return {"error": "请明确要创建的后台任务类型（slot_watch / start_reminder / review_watch / disruption_watch）"}

            count = explicit_headcount(question)
            if count and (min_capacity is None or min_capacity < count):
                min_capacity = count

            task = create_watch_task(
                db,
                user_id,
                task_type=task_type,
                reservation_id=reservation_id,
                resource_type=resource_type,
                lab_keyword=lab_keyword,
                equipment_keyword=equipment_keyword,
                min_capacity=min_capacity,
                duration_minutes=duration_minutes,
                reservation_date=reservation_date,
                date_from=date_from,
                date_to=date_to,
                days=days,
                earliest_start=earliest_start,
                latest_end=latest_end,
                preferred_location=preferred_location,
                remind_before_minutes=remind_before_minutes,
                notify_once=notify_once,
                expire_days=expire_days,
                title=title,
            )
            return {
                "task": task,
                "message": (
                    f"已为你创建后台任务 #{task['id']}（{task['title']}），将在后台持续监控并在满足条件时发送站内通知。"
                    "请注意：后台任务不会自动替你提交预约，你可以随时暂停或取消该任务。"
                ),
            }
        except BusinessException as err:
            return {"error": err.message}


@tool
def get_my_notifications(
    runtime: ToolRuntime,
    action: Literal["list", "mark_read", "mark_all_read"] = "list",
    unread_only: bool = False,
    notification_id: int | None = None,
    limit: int = 20,
) -> dict:
    """查看或已读当前登录用户的主动站内通知（资源空闲提醒、预约开始提醒、审核结果通知、设备故障预警）。"""
    user_id = runtime.state.get("user_id")
    if type(user_id) is not int or user_id < 1:
        return {"error": "未取得有效登录身份，请重新登录"}
    with SessionLocal() as db:
        try:
            if action == "list":
                return list_user_notifications(
                    db, user_id, unread_only=unread_only, limit=limit
                )
            if action == "mark_all_read":
                res = mark_notification_read(db, user_id, mark_all=True)
                return {**res, "message": f"已将 {res['updated']} 条未读通知标记为已读。"}
            res = mark_notification_read(db, user_id, notification_id=notification_id)
            return {"updated": res["updated"], "notification": res["notification"], "message": "通知已标记为已读。"}
        except BusinessException as err:
            return {"error": err.message}


def _require_admin_in_tool(db, runtime: ToolRuntime) -> str | None:
    """工具层强制 RBAC 校验：回查数据库确认当前用户具备管理员角色。"""
    state = runtime.state if runtime else {}
    user_id = state.get("user_id")
    if type(user_id) is not int or user_id < 1:
        return "未取得有效登录身份，请重新登录"
    user = db.get(User, user_id)
    if user is None or user.role != "admin":
        return "权限不足：该管理端分析功能仅限管理员使用。"
    return None


@tool
def admin_business_analytics(
    runtime: ToolRuntime,
    focus: Literal[
        "review_queue",
        "lab_utilization",
        "equipment_utilization",
        "peak_hours",
        "anomalies",
        "impact_simulation",
        "scheduling_advice",
        "report",
    ],
    days: int = 30,
    date_from: str | None = None,
    date_to: str | None = None,
    lab_keyword: str = "",
    equipment_keyword: str = "",
    target_date: str | None = None,
    period_label: str | None = None,
    limit: int = 20,
) -> dict:
    """管理员专用只读业务分析与决策辅助工具（不执行任何审批、取消或改库操作）：
    - focus="review_queue": 智能审核辅助，汇总待审核预约并按风险/紧急度排序（识别资源异常、超长时段、GPU缺说明、高频取消申请人等）。
    - focus="lab_utilization": 实验室利用率分析（支持近N天或自定义日期范围，返回全部实验室利用率、利用率最低/最高的3个实验室与图表）。
    - focus="equipment_utilization": 设备利用率分析（使用频次、累计时长、维修与空闲设备清单）。
    - focus="peak_hours": 热门预约时段与星期分布分析。
    - focus="anomalies": 异常预约检测（高频预约后取消学生、异常长时间占用、重复预约模式）。
    - focus="impact_simulation": 设备维护或实验室临时关闭 What-if 影响评估，并实时检索可替代实验室或同类设备。
    - focus="scheduling_advice": 综合利用率、拥堵与维保情况提出资源优化调度建议。
    - focus="report": 自动生成实验室周报/月报/指定周期运行分析报告与多张可视化图表。
    """
    with SessionLocal() as db:
        err_msg = _require_admin_in_tool(db, runtime)
        if err_msg:
            return {"error": err_msg}
        try:
            if focus == "review_queue":
                return analyze_pending_review_queue(db, limit=limit)
            if focus == "lab_utilization":
                return analyze_lab_utilization(
                    db, days=days, date_from=date_from, date_to=date_to
                )
            if focus == "equipment_utilization":
                return analyze_equipment_utilization(
                    db,
                    days=days,
                    date_from=date_from,
                    date_to=date_to,
                    lab_keyword=lab_keyword,
                )
            if focus == "peak_hours":
                return analyze_peak_hours(
                    db, days=days, date_from=date_from, date_to=date_to
                )
            if focus == "anomalies":
                return detect_reservation_anomalies(
                    db, days=days, date_from=date_from, date_to=date_to
                )
            if focus == "impact_simulation":
                return simulate_maintenance_or_closure_impact(
                    db,
                    lab_keyword=lab_keyword,
                    equipment_keyword=equipment_keyword,
                    target_date=target_date,
                    days=days if days != 30 else 14,
                    include_alternatives=True,
                )
            if focus == "scheduling_advice":
                return generate_scheduling_advice(
                    db, days=days, date_from=date_from, date_to=date_to
                )
            if focus == "report":
                return generate_operations_report(
                    db,
                    days=days,
                    date_from=date_from,
                    date_to=date_to,
                    period_label=period_label,
                )
            return {"error": "不支持的管理端分析类型"}
        except BusinessException as err:
            return {"error": err.message}


@tool
def admin_readonly_sql_query(
    runtime: ToolRuntime,
    sql: str,
    purpose: str = "",
) -> dict:
    """管理员专用受控只读 SQL 统计工具，用于回答标准分析工具未覆盖的长尾自然语言统计查询。
    仅允许单条 SELECT / WITH 只读查询，优先使用脱敏分析视图 v_analytics_users、v_analytics_reservations，
    允许白名单表：lab, equipments, reservations, coordination_requests, agent_watch_tasks, users, v_analytics_users, v_analytics_reservations。
    禁止写操作、禁止跨库/系统 Schema 访问、禁止查询 password 等敏感字段与耗时探针函数，结果最多返回 50 行并全量审计留痕。
    reservations.status: 0待审核, 1已通过, 2已拒绝, 3已取消；lab.status: 0关闭, 1开放；equipments.status: 0维修, 1正常。
    """
    with SessionLocal() as db:
        err_msg = _require_admin_in_tool(db, runtime)
        if err_msg:
            return {"error": err_msg}
        try:
            operator_id = runtime.state.get("user_id") if runtime and runtime.state else None
            return execute_admin_readonly_sql(
                db, sql, purpose=purpose, operator_user_id=operator_id
            )
        except BusinessException as err:
            return {"error": err.message}
