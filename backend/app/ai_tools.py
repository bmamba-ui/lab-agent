from langchain.tools import tool, ToolRuntime
from sqlalchemy import or_
from app.common.exception import BusinessException
from app.database import SessionLocal
from app.models.lab import Lab
from app.models.equipment import Equipment
from app.models.reservation import Reservation
from app.services.reservation_service import (
    build_active_resource_reservations_query,
    validate_reservation_rules,
)
from app.services.reservation_planner import plan_reservation_slots
from typing import Literal
from sqlalchemy.orm import joinedload

# date:年月日，datetime：年月日时分秒+微秒,`datetime` 用于完整时间戳
# a=date(2026,12,8)  a=2026-12-08;b=datetime(2026, 12, 8, 14, 30, 0)  b=2026-12-08 14:30:00
from datetime import date, datetime, timedelta, timezone

import asyncio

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


@tool
def prepare_lab_reservation(
    lab_id: int,
    reservation_date: str,
    start_time: str,
    end_time: str,
    remark: str = "",
) -> dict:
    """整理仅预约实验室的待确认资料，不提交预约。
    lab_id 必须来自 search_open_labs 的真实查询结果。
    日期格式为 YYYY-MM-DD，时间格式为 HH:mm。
    缺少日期或明确的起止时间时，应先询问用户。
    """
    with SessionLocal() as db:
        try:
            checked = validate_reservation_rules(
                db,
                lab_id=lab_id,
                equipment_id=None,
                reservation_date=reservation_date,
                start_time_str=start_time,
                end_time_str=end_time,
                remark=remark,
                for_update=False,
            )
        except BusinessException as err:
            return {"error": err.message}

        return {
            "reservationDraft": {
                "lab_id": checked["lab"].id,
                "lab_name": checked["lab"].name,
                "equipment_id": None,
                "date": checked["date"],
                "start_time": checked["start_time"],
                "end_time": checked["end_time"],
                "remark": checked["remark"],
            },
            "message": "预约资料已整理，请用户核对卡片后确认提交。",
        }


@tool
def prepare_equipment_reservation(
    equipment_id: int,
    reservation_date: str,
    start_time: str,
    end_time: str,
    remark: str = "",
) -> dict:
    """整理设备预约的待确认资料，不提交预约。
    equipment_id 必须来自 search_lab_equipment 的真实查询结果。
    日期格式为 YYYY-MM-DD，时间格式为 HH:mm。
    缺少明确的设备、日期或起止时间时，应先询问用户。
    """
    with SessionLocal() as db:
        equipment = db.get(Equipment, equipment_id)
        if equipment is None:
            return {"error": "设备不存在"}
        try:
            checked = validate_reservation_rules(
                db,
                lab_id=equipment.lab_id,
                equipment_id=equipment.id,
                reservation_date=reservation_date,
                start_time_str=start_time,
                end_time_str=end_time,
                remark=remark,
                for_update=False,
            )
        except BusinessException as err:
            return {"error": err.message}

        return {
            "reservationDraft": {
                "lab_id": checked["lab"].id,
                "lab_name": checked["lab"].name,
                "equipment_id": checked["equipment"].id,
                "equipment_name": checked["equipment"].name,
                "date": checked["date"],
                "start_time": checked["start_time"],
                "end_time": checked["end_time"],
                "remark": checked["remark"],
            },
            "message": "预约资料已整理，请用户核对卡片后确认提交。",
        }


@tool
def get_my_reservation(
    runtime: ToolRuntime, status: Literal[0, 1, 2, 3] | None = None, page: int = 1
) -> dict:
    """分页查询当前登录用户自己的预约，每页10条。
    status 不传时查询全部状态。
    0：待审核，1：已通过，2：已拒绝，3：已取消。
    """
    user_id = runtime.state.get("user_id")
    if type(user_id) is not int or user_id < 1:
        return {"error": "未取得有效登录身份，请重新登录"}
    if page < 1:
        return {"error": "页码必须大于等于1"}
    page_size = 10
    status_names = {
        0: "待审核",
        1: "已通过",
        2: "已拒绝",
        3: "已取消",
    }
    with SessionLocal() as db:
        query = db.query(Reservation).filter(Reservation.user_id == user_id)
        if status is not None:
            query = query.filter(Reservation.status == status)
        total = query.count()
        reservations = (
            query.options(
                joinedload(Reservation.lab), joinedload(Reservation.equipment)
            )
            .order_by(Reservation.id.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        items = []
        for reservation in reservations:
            items.append(
                {
                    "id": reservation.id,
                    "lab_name": (
                        reservation.lab.name if reservation.lab else "未找到实验室"
                    ),
                    "equipment_id": reservation.equipment_id,
                    "equipment_name": (
                        reservation.equipment.name if reservation.equipment else None
                    ),
                    "date": reservation.date,
                    "start_time": reservation.start_time,
                    "end_time": reservation.end_time,
                    "status": reservation.status,
                    "status_name": status_names.get(reservation.status, "未知状态"),
                }
            )
        return {"list": items, "total": total, "page": page, "page_size": page_size}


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

    docs = await asyncio.to_thread(search_kb_rerank, query, 3, 5)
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
    resource_type: Literal["lab", "equipment"],
    reservation_date: str,
    duration_minutes: int = 120,
    lab_keyword: str = "",
    equipment_keyword: str = "",
    min_capacity: int | None = None,
    earliest_start: str | None = None,
    latest_end: str | None = None,
    preferred_start_time: str | None = None,
    limit: int = 5,
) -> dict:
    """智能预约规划：按日期、时长、人数、设备/实验室关键词与时间窗一次性计算推荐可用方案（不生成草稿）。
    适用于开放式找空/选设备，或时段冲突后的最近备选推荐（传 preferred_start_time）。
    """
    with SessionLocal() as db:
        try:
            plan = plan_reservation_slots(
                db,
                resource_type=resource_type,
                reservation_date=reservation_date,
                duration_minutes=duration_minutes,
                lab_keyword=lab_keyword,
                equipment_keyword=equipment_keyword,
                min_capacity=min_capacity,
                earliest_start=earliest_start,
                latest_end=latest_end,
                preferred_start_time=preferred_start_time,
                limit=limit,
            )
        except BusinessException as err:
            return {"error": err.message}

        # 精简返回给大模型的字段，减少上下文 Token 消耗（完整明细仍由 plan_reservation_slots 服务保留）
        compact_recs = []
        for item in plan["recommendations"]:
            entry = {
                "rank": item["rank"],
                "lab_id": item["lab_id"],
                "lab_name": item["lab_name"],
                "location": item["location"],
                "capacity": item["capacity"],
                "open_time": item["open_time"],
                "close_time": item["close_time"],
                "date": item["date"],
                "start_time": item["start_time"],
                "end_time": item["end_time"],
                "match_reason": item["match_reason"],
            }
            if item["equipment_id"] is not None:
                entry["equipment_id"] = item["equipment_id"]
                entry["equipment_name"] = item["equipment_name"]
            if item.get("min_capacity") is not None:
                entry["min_capacity"] = item["min_capacity"]
            compact_recs.append(entry)

        return {
            "resource_type": plan["resource_type"],
            "date": plan["date"],
            "duration_minutes": plan["duration_minutes"],
            "total_candidates": plan["total_candidates"],
            "recommendations": compact_recs,
            "message": plan["message"],
        }


@tool
def update_active_reservation_draft(
    runtime: ToolRuntime,
    recommendation_rank: int | None = None,
    reservation_date: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    shift_minutes: int | None = None,
    remark: str | None = None,
) -> dict:
    """基于当前会话工作记忆选定推荐方案或增量修改待确认预约草稿（不提交预约）。
    适用场景：
    - 用户从刚才的推荐方案中选择某一项（如“选第二个”），传 recommendation_rank；
    - 用户对当前待确认预约草稿修改日期、起止时间、顺延/提前（传 shift_minutes，如往后推半小时传 30）或补充备注（传 remark）。
    """
    state = runtime.state or {}
    base: dict | None = None

    if recommendation_rank is not None:
        recs = state.get("recommendations") or []
        picked = next(
            (
                item
                for item in recs
                if isinstance(item, dict) and item.get("rank") == recommendation_rank
            ),
            None,
        )
        if picked is None:
            return {
                "error": f"当前会话中未找到序号为 {recommendation_rank} 的推荐方案，请先重新规划或查询。"
            }
        base = {
            "lab_id": int(picked["lab_id"]),
            "equipment_id": picked.get("equipment_id"),
            "date": str(picked["date"]),
            "start_time": str(picked["start_time"]),
            "end_time": str(picked["end_time"]),
            "remark": "",
            "min_capacity": picked.get("min_capacity"),
        }
    else:
        active = state.get("active_draft")
        if not isinstance(active, dict) or active.get("draft_type") != "reservation":
            return {
                "error": "当前没有正在编辑的待确认预约草稿，请先明确目标实验室/设备或先查询推荐方案。"
            }
        base = {
            "lab_id": int(active["lab_id"]),
            "equipment_id": active.get("equipment_id"),
            "date": str(active["date"]),
            "start_time": str(active["start_time"]),
            "end_time": str(active["end_time"]),
            "remark": str(active.get("remark") or ""),
            "min_capacity": active.get("min_capacity"),
        }

    target_date = reservation_date.strip() if reservation_date else base["date"]
    target_start = start_time.strip() if start_time else base["start_time"]
    target_end = end_time.strip() if end_time else base["end_time"]
    target_remark = remark.strip() if remark is not None else base["remark"]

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
        try:
            checked = validate_reservation_rules(
                db,
                lab_id=base["lab_id"],
                equipment_id=base["equipment_id"],
                reservation_date=target_date,
                start_time_str=target_start,
                end_time_str=target_end,
                remark=target_remark,
                min_capacity=base.get("min_capacity"),
                for_update=False,
            )
        except BusinessException as err:
            return {"error": err.message}

        draft = {
            "lab_id": checked["lab"].id,
            "lab_name": checked["lab"].name,
            "equipment_id": checked["equipment"].id if checked["equipment"] else None,
            "date": checked["date"],
            "start_time": checked["start_time"],
            "end_time": checked["end_time"],
            "remark": checked["remark"],
        }
        if checked["equipment"] is not None:
            draft["equipment_name"] = checked["equipment"].name
        if base.get("min_capacity") is not None:
            draft["min_capacity"] = base["min_capacity"]

        return {
            "reservationDraft": draft,
            "message": "已实时复核并更新待确认预约草稿，请用户核对卡片后点击确认提交。",
        }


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
    仅当用户明确要求“记住我的常用设备/时段/实验室”“查看你记住了哪些偏好”“清空我的偏好记忆”时调用。
    """
    user_id = runtime.state.get("user_id")
    if type(user_id) is not int or user_id < 1:
        return {"error": "未取得有效登录身份，请重新登录"}

    from app.services.ai_memory_service import (
        clear_user_memory,
        get_user_memory,
        update_user_memory,
    )

    with SessionLocal() as db:
        try:
            if action == "get":
                return {"memory": get_user_memory(db, user_id)}
            if action == "clear":
                return {
                    "memory": clear_user_memory(db, user_id),
                    "message": "已清空你的全部跨会话预约偏好。",
                }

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
            if not kwargs:
                return {"error": "请至少提供一项需要记住的偏好内容"}

            updated = update_user_memory(db, user_id, **kwargs)
            return {"memory": updated, "message": "已更新你的跨会话预约偏好。"}
        except BusinessException as err:
            return {"error": err.message}
