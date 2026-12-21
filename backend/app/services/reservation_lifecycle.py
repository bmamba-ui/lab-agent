"""第四阶段 · 预约全生命周期管理服务：
覆盖精准查询、审核进度追踪、详情分析、个人日程、自身冲突分析、设备维修/实验室异常影响分析、
个人历史使用分析、安全改期/换资源辅助与资源协调申请草稿构建。
"""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta
import re
from uuid import uuid4

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session, joinedload

from app.common.exception import BusinessException
from app.models.equipment import Equipment
from app.models.lab import Lab
from app.models.reservation import CoordinationRequest, Reservation
from app.services import reservation_planner
from app.services.reservation_recovery import recover_plan
from app.services.reservation_service import (
    ReservationConflict,
    explicit_headcount,
    reservation_ended,
    reservation_constraints,
    validated_draft,
)
from app.utils.time_utils import now_china

STATUS_NAMES = {
    0: "待审核",
    1: "已通过",
    2: "已拒绝",
    3: "已取消",
}

COORDINATION_TYPE_NAMES = {
    "equipment_swap": "设备故障/维修换机协调",
    "time_coordination": "预约时段协调",
    "special_permission": "特殊使用权限/超额申请",
    "other": "其他资源协调",
}

COORDINATION_STATUS_NAMES = {
    0: "待管理员处理",
    1: "已同意协调",
    2: "已拒绝",
    3: "已撤回",
}


def _parse_iso_date(value: str | None, field_name: str) -> str | None:
    if value is None or not str(value).strip():
        return None
    try:
        return date.fromisoformat(str(value).strip()).isoformat()
    except ValueError:
        raise BusinessException(code=400, message=f"{field_name}格式错误，请使用 YYYY-MM-DD")


def _hhmm_to_minutes(hhmm: str) -> int:
    parsed = datetime.strptime(hhmm, "%H:%M")
    return parsed.hour * 60 + parsed.minute


def _minutes_to_hhmm(total: int) -> str:
    h, m = divmod(total, 60)
    return f"{h:02d}:{m:02d}"


def _duration_minutes(start_time: str, end_time: str) -> int:
    try:
        return max(0, _hhmm_to_minutes(end_time) - _hhmm_to_minutes(start_time))
    except Exception:
        return 0


def _is_upcoming(res: Reservation, now_dt: datetime) -> bool:
    return not reservation_ended(res, now_dt)


def _has_started(res: Reservation, now_dt: datetime) -> bool:
    today_str = now_dt.strftime("%Y-%m-%d")
    now_hhmm = now_dt.strftime("%H:%M")
    return res.date < today_str or (res.date == today_str and res.start_time <= now_hhmm)


def _evaluate_resource_issues(res: Reservation, now_dt: datetime) -> list[dict]:
    """实时评估某笔预约关联的实验室与设备是否存在异常（维修、关闭、调动、越界或已过期）。"""
    issues: list[dict] = []
    if res.status not in (0, 1):
        return issues

    lab = res.lab
    equipment = res.equipment
    if lab is None:
        issues.append({"code": "lab_missing", "severity": "high", "message": "所属实验室记录不存在"})
    else:
        if lab.status != 1:
            issues.append(
                {
                    "code": "lab_closed",
                    "severity": "high",
                    "message": f"实验室「{lab.name}」当前处于关闭状态",
                }
            )
        try:
            open_t = datetime.strptime(lab.open_time, "%H:%M").time() if lab.open_time else None
            close_t = datetime.strptime(lab.close_time, "%H:%M").time() if lab.close_time else None
            s_t = datetime.strptime(res.start_time, "%H:%M").time()
            e_t = datetime.strptime(res.end_time, "%H:%M").time()
            if (open_t and s_t < open_t) or (close_t and e_t > close_t):
                issues.append(
                    {
                        "code": "hours_changed",
                        "severity": "high",
                        "message": f"预约时段 {res.start_time}-{res.end_time} 超出实验室当前开放时间（{lab.open_time}-{lab.close_time}）",
                    }
                )
        except ValueError:
            pass

    if res.equipment_id is not None:
        if equipment is None:
            issues.append(
                {"code": "equipment_missing", "severity": "high", "message": "关联设备记录不存在"}
            )
        else:
            if equipment.status != 1:
                issues.append(
                    {
                        "code": "equipment_maintenance",
                        "severity": "high",
                        "message": f"设备「{equipment.name}」当前处于维修状态，暂停使用",
                    }
                )
            if equipment.quantity < 1:
                issues.append(
                    {
                        "code": "equipment_unavailable",
                        "severity": "high",
                        "message": f"设备「{equipment.name}」当前可用数量不足",
                    }
                )
            if lab is not None and equipment.lab_id != lab.id:
                issues.append(
                    {
                        "code": "equipment_moved",
                        "severity": "medium",
                        "message": f"设备「{equipment.name}」已调动至其他实验室",
                    }
                )

    if res.status == 0 and _has_started(res, now_dt):
        issues.append(
            {
                "code": "pending_expired",
                "severity": "medium",
                "message": "该待审核预约已到/已过开始时间，系统无法再通过审核，将自动取消",
            }
        )
    return issues


def serialize_reservation(res: Reservation, now_dt: datetime | None = None) -> dict:
    now_dt = now_dt or now_china()
    issues = _evaluate_resource_issues(res, now_dt)
    lab = res.lab
    eq = res.equipment
    return {
        "id": res.id,
        "lab_id": res.lab_id,
        "lab_name": lab.name if lab else "未找到实验室",
        "lab_location": lab.location if lab else None,
        "lab_status": ("开放" if lab.status == 1 else "关闭") if lab else "未知",
        "equipment_id": res.equipment_id,
        "equipment_name": eq.name if eq else None,
        "equipment_status": (("正常" if eq.status == 1 else "维修") if eq else None),
        "date": res.date,
        "start_time": res.start_time,
        "end_time": res.end_time,
        "duration_minutes": _duration_minutes(res.start_time, res.end_time),
        "remark": res.remark or "",
        "status": res.status,
        "status_name": STATUS_NAMES.get(res.status, "未知状态"),
        "review_remark": res.review_remark,
        "reviewed_at": res.reviewed_at.isoformat(timespec="seconds") if res.reviewed_at else None,
        "rescheduled_from_id": res.rescheduled_from_id,
        "create_time": res.create_time.isoformat(timespec="seconds") if res.create_time else None,
        "is_upcoming": _is_upcoming(res, now_dt),
        "health_issues": issues,
    }


def serialize_coordination(req: CoordinationRequest) -> dict:
    res = req.reservation
    return {
        "id": req.id,
        "user_id": req.user_id,
        "reservation_id": req.reservation_id,
        "reservation_summary": (
            f"#{res.id} {res.date} {res.start_time}-{res.end_time} "
            f"{res.lab.name if res.lab else ''}"
            + (f" · {res.equipment.name}" if res.equipment else "")
            if res
            else None
        ),
        "request_type": req.request_type,
        "request_type_name": COORDINATION_TYPE_NAMES.get(req.request_type, req.request_type),
        "title": req.title,
        "reason": req.reason,
        "desired_change": req.desired_change or "",
        "status": req.status,
        "status_name": COORDINATION_STATUS_NAMES.get(req.status, "未知状态"),
        "admin_reply": req.admin_reply,
        "create_time": req.create_time.isoformat(timespec="seconds") if req.create_time else None,
    }


def _make_reschedule_from(res: Reservation, *, cancel_original: bool = True) -> dict:
    return {
        "reservation_id": res.id,
        "lab_id": res.lab_id,
        "lab_name": res.lab.name if res.lab else "",
        "equipment_id": res.equipment_id,
        "equipment_name": res.equipment.name if res.equipment else None,
        "date": res.date,
        "start_time": res.start_time,
        "end_time": res.end_time,
        "status": res.status,
        "status_name": STATUS_NAMES.get(res.status, "未知状态"),
        "cancel_original": bool(cancel_original),
    }


def _describe_slot_changes(old_res: Reservation, candidate: dict) -> list[dict]:
    details: list[str] = []
    if old_res.date != candidate["date"]:
        details.append(f"日期 {old_res.date} → {candidate['date']}")
    old_lab_name = old_res.lab.name if old_res.lab else f"实验室#{old_res.lab_id}"
    if old_res.lab_id != candidate["lab_id"]:
        details.append(f"{old_lab_name} → {candidate['lab_name']}")
    if old_res.equipment_id != candidate.get("equipment_id"):
        old_eq = old_res.equipment.name if old_res.equipment else "整间实验室"
        new_eq = candidate.get("equipment_name") or "整间实验室"
        details.append(f"{old_eq} → {new_eq}")
    if (old_res.start_time, old_res.end_time) != (
        candidate["start_time"],
        candidate["end_time"],
    ):
        details.append(
            f"{old_res.start_time}–{old_res.end_time} → {candidate['start_time']}–{candidate['end_time']}"
        )
    return [{"date": candidate["date"], "details": details}] if details else []


def query_user_reservations(
    db: Session,
    user_id: int,
    *,
    reservation_id: int | None = None,
    status: int | None = None,
    lab_keyword: str = "",
    equipment_keyword: str = "",
    date_from: str | None = None,
    date_to: str | None = None,
    sort: str = "desc",
    page: int = 1,
    page_size: int = 10,
) -> dict:
    """精准筛选当前登录用户本人的预约，支持编号/实验室/设备/日期范围/状态和统一排序。"""
    if page < 1:
        raise BusinessException(code=400, message="页码必须大于等于1")
    safe_page_size = max(1, min(int(page_size), 50))
    d_from = _parse_iso_date(date_from, "开始日期")
    d_to = _parse_iso_date(date_to, "结束日期")
    if d_from and d_to and d_from > d_to:
        raise BusinessException(code=400, message="开始日期不能晚于结束日期")

    query = db.query(Reservation).filter(Reservation.user_id == user_id)
    if reservation_id is not None:
        query = query.filter(Reservation.id == reservation_id)
    if status is not None:
        query = query.filter(Reservation.status == status)
    if d_from:
        query = query.filter(Reservation.date >= d_from)
    if d_to:
        query = query.filter(Reservation.date <= d_to)

    lab_kw = (lab_keyword or "").strip()
    eq_kw = (equipment_keyword or "").strip()
    if lab_kw:
        query = query.join(Reservation.lab).filter(
            or_(Lab.name.ilike(f"%{lab_kw}%"), Lab.location.ilike(f"%{lab_kw}%"))
        )
    if eq_kw:
        query = query.join(Reservation.equipment).filter(Equipment.name.ilike(f"%{eq_kw}%"))

    total = query.count()
    if sort == "asc":
        ordered = query.order_by(
            Reservation.date.asc(), Reservation.start_time.asc(), Reservation.id.asc()
        )
    else:
        ordered = query.order_by(Reservation.id.desc())

    rows = (
        ordered.options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
        .offset((page - 1) * safe_page_size)
        .limit(safe_page_size)
        .all()
    )
    now_dt = now_china()
    return {
        "list": [serialize_reservation(r, now_dt) for r in rows],
        "total": total,
        "page": page,
        "page_size": safe_page_size,
        "sort": sort,
    }


def _find_self_overlaps(rows: list[Reservation]) -> tuple[list[dict], list[dict]]:
    """分析同一用户的多笔有效预约是否存在时间重叠。
    返回 (real_conflicts, paired_bundles)。
    """
    ordered = sorted(rows, key=lambda r: (r.date, r.start_time, r.end_time, r.id))
    conflicts: list[dict] = []
    paired_bundles: list[dict] = []

    for i in range(len(ordered)):
        a = ordered[i]
        for j in range(i + 1, len(ordered)):
            b = ordered[j]
            if b.date != a.date:
                break
            if b.start_time >= a.end_time:
                break
            overlap_start = max(a.start_time, b.start_time)
            overlap_end = min(a.end_time, b.end_time)
            overlap_mins = _duration_minutes(overlap_start, overlap_end)
            if overlap_mins <= 0:
                continue

            entry = {
                "date": a.date,
                "overlap_window": f"{overlap_start}-{overlap_end}",
                "overlap_minutes": overlap_mins,
                "reservation_a": {
                    "id": a.id,
                    "lab_name": a.lab.name if a.lab else "",
                    "equipment_name": a.equipment.name if a.equipment else None,
                    "start_time": a.start_time,
                    "end_time": a.end_time,
                    "status_name": STATUS_NAMES.get(a.status, "未知"),
                },
                "reservation_b": {
                    "id": b.id,
                    "lab_name": b.lab.name if b.lab else "",
                    "equipment_name": b.equipment.name if b.equipment else None,
                    "start_time": b.start_time,
                    "end_time": b.end_time,
                    "status_name": STATUS_NAMES.get(b.status, "未知"),
                },
            }
            # 同一天、同一间实验室里，一笔整间预约 + 一笔该实验室内的设备预约，通常是配套组合而非冲突
            same_room_bundle = (
                a.lab_id == b.lab_id
                and (a.equipment_id is None) != (b.equipment_id is None)
            )
            if same_room_bundle:
                entry["relation"] = "same_lab_bundle"
                entry["note"] = "同实验室整间与同室设备配套预约，通常属正常组合"
                paired_bundles.append(entry)
            else:
                entry["relation"] = "schedule_conflict"
                entry["note"] = (
                    "同一时段预约了不同场地或不同设备，存在日程冲突，建议改期或取消其中一笔"
                )
                conflicts.append(entry)
    return conflicts, paired_bundles


def analyze_reservation_detail(
    db: Session,
    user_id: int,
    *,
    reservation_id: int | None = None,
    keyword: str = "",
    status: int | None = None,
) -> dict:
    """精准定位并分析单笔预约的详情、审核进度、潜在阻碍与下一步建议。"""
    now_dt = now_china()
    query = (
        db.query(Reservation)
        .options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
        .filter(Reservation.user_id == user_id)
    )
    if reservation_id is not None:
        res = query.filter(Reservation.id == reservation_id).first()
        if res is None:
            return {"error": f"未找到属于当前用户的预约 #{reservation_id}"}
    else:
        kw = (keyword or "").strip()
        if status is not None:
            query = query.filter(Reservation.status == status)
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
        candidates = query.order_by(Reservation.id.desc()).limit(5).all()
        if not candidates:
            return {"error": "未找到匹配的本人预约记录，请确认预约编号或关键词。"}
        # 若只有一条，直接分析；若有多条，优先取最新一条待审核/有效记录，但若有多条同关键词活跃记录则列出请用户明确
        active_matches = [c for c in candidates if c.status in (0, 1)]
        if len(candidates) == 1:
            res = candidates[0]
        elif len(active_matches) == 1:
            res = active_matches[0]
        elif kw:
            return {
                "ambiguous": True,
                "matches": [serialize_reservation(c, now_dt) for c in candidates],
                "message": f"找到 {len(candidates)} 条相关预约，请明确要查看哪一条预约编号。",
            }
        else:
            res = candidates[0]

    info = serialize_reservation(res, now_dt)
    issues = info["health_issues"]

    # 审核进度与业务解读
    progress_notes: list[str] = []
    if res.status == 0:
        if res.create_time:
            wait_mins = max(0, int((now_dt - res.create_time).total_seconds() // 60))
            if wait_mins >= 60:
                progress_notes.append(f"已提交约 {wait_mins // 60} 小时 {wait_mins % 60} 分钟，当前仍在待审核队列中。")
            else:
                progress_notes.append(f"已提交约 {wait_mins} 分钟，处于待审核状态。")
        # 结合常规工作时间与特殊审核提示
        weekday = now_dt.weekday()
        hm = now_dt.strftime("%H:%M")
        if weekday >= 5 or hm < "08:30" or hm > "17:30":
            progress_notes.append("当前处于审核老师常规在岗时间（工作日 08:30–17:30）之外，审核可能顺延至下一工作日。")
        else:
            progress_notes.append("常规预约通常由管理员在工作日 08:30–17:30 内审核（一般 1 个工作日内处理）。")

        if res.equipment and re.search(r"RTX\s*4090(?!\d)", res.equipment.name, re.I):
            dur = info["duration_minutes"]
            if dur > 240:
                progress_notes.append(
                    "该笔 GPU 申请单次超过 4 小时，属于特殊申请，需要管理员结合备注中的导师/课题说明重点复核。"
                )
            if not (res.remark or "").strip():
                progress_notes.append("当前预约备注为空，若涉及超额或特殊实验需求，建议补充说明或发起协调申请。")

        if issues:
            progress_notes.append(
                "检测到资源或时间异常，可能影响管理员通过审核：" + "；".join(i["message"] for i in issues)
            )
    elif res.status == 1:
        progress_notes.append("该预约已审核通过。")
        if info["is_upcoming"]:
            progress_notes.append("请按预约时段准时到场使用；如行程变化，可提前申请改期或取消。")
        else:
            progress_notes.append("该预约时段已结束。")
        if issues:
            progress_notes.append(
                "重要提醒：审核通过后关联资源出现异常（"
                + "；".join(i["message"] for i in issues)
                + "），建议查看替代方案或提交设备换机协调申请。"
            )
    elif res.status == 2:
        reason_text = f"审核说明：{res.review_remark}" if res.review_remark else "管理员未填写具体拒绝说明。"
        progress_notes.append(f"该预约已被拒绝。{reason_text}")
    else:
        progress_notes.append("该预约已取消（用户主动取消或过期待审核自动取消）。")

    # 检查是否有后续改期生成的新单
    replaced_by = (
        db.query(Reservation)
        .filter(
            Reservation.user_id == user_id,
            Reservation.rescheduled_from_id == res.id,
        )
        .order_by(Reservation.id.desc())
        .first()
    )

    # 关联协调申请
    coord_rows = (
        db.query(CoordinationRequest)
        .options(joinedload(CoordinationRequest.reservation))
        .filter(
            CoordinationRequest.user_id == user_id,
            CoordinationRequest.reservation_id == res.id,
        )
        .order_by(CoordinationRequest.id.desc())
        .all()
    )

    # 当天是否与本人其他活跃预约冲突
    same_day_rows = (
        db.query(Reservation)
        .options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
        .filter(
            Reservation.user_id == user_id,
            Reservation.date == res.date,
            Reservation.status.in_([0, 1]),
        )
        .all()
    )
    day_conflicts, _ = _find_self_overlaps(same_day_rows)
    related_conflicts = [
        c
        for c in day_conflicts
        if c["reservation_a"]["id"] == res.id or c["reservation_b"]["id"] == res.id
    ]

    return {
        "focus": "detail",
        "reservation": info,
        "audit_progress": {
            "status": res.status,
            "status_name": info["status_name"],
            "review_remark": res.review_remark,
            "reviewed_at": info["reviewed_at"],
            "notes": progress_notes,
        },
        "replaced_by_reservation_id": replaced_by.id if replaced_by else None,
        "self_conflicts": related_conflicts,
        "coordination_requests": [serialize_coordination(c) for c in coord_rows],
        "can_cancel": res.status in (0, 1) and not reservation_ended(res, now_dt),
        "can_reschedule": res.status in (0, 1) and not reservation_ended(res, now_dt),
    }


def get_personal_schedule(
    db: Session,
    user_id: int,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    days: int = 7,
    include_pending: bool = True,
) -> dict:
    """按时间顺序汇总本人未来一周/一个月/指定区间的预约安排，附带冲突和异常告警。"""
    now_dt = now_china()
    today = now_dt.date()
    start_str = _parse_iso_date(date_from, "开始日期") or today.isoformat()
    if date_to:
        end_str = _parse_iso_date(date_to, "结束日期")
    else:
        safe_days = max(1, min(int(days), 90))
        end_str = (date.fromisoformat(start_str) + timedelta(days=safe_days - 1)).isoformat()
    if start_str > end_str:
        raise BusinessException(code=400, message="开始日期不能晚于结束日期")

    statuses = [0, 1] if include_pending else [1]
    rows = (
        db.query(Reservation)
        .options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
        .filter(
            Reservation.user_id == user_id,
            Reservation.status.in_(statuses),
            Reservation.date >= start_str,
            Reservation.date <= end_str,
        )
        .order_by(Reservation.date.asc(), Reservation.start_time.asc(), Reservation.id.asc())
        .all()
    )

    # 过滤掉当天已经结束的旧时段（若起始日为今天）
    today_str = today.isoformat()
    now_hhmm = now_dt.strftime("%H:%M")
    active_rows = [
        r
        for r in rows
        if not (r.date == today_str and r.end_time <= now_hhmm and date_from is None)
    ]

    items = [serialize_reservation(r, now_dt) for r in active_rows]
    conflicts, paired_bundles = _find_self_overlaps(active_rows)
    affected = [it for it in items if it["health_issues"]]
    total_minutes = sum(it["duration_minutes"] for it in items)

    by_date: dict[str, list[dict]] = {}
    for it in items:
        by_date.setdefault(it["date"], []).append(it)

    return {
        "focus": "schedule",
        "range": {"date_from": start_str, "date_to": end_str},
        "total": len(items),
        "approved_count": sum(1 for it in items if it["status"] == 1),
        "pending_count": sum(1 for it in items if it["status"] == 0),
        "total_hours": round(total_minutes / 60, 2),
        "schedule": items,
        "by_date": by_date,
        "conflicts": conflicts,
        "paired_bundles": paired_bundles,
        "disrupted_count": len(affected),
        "message": (
            f"{start_str} 至 {end_str} 共有 {len(items)} 笔有效预约"
            + (f"（含 {len(conflicts)} 处时间冲突" if conflicts else "")
            + (
                f"{'，' if conflicts else '（'}{len(affected)} 笔存在资源异常"
                if affected
                else ""
            )
            + ("）" if (conflicts or affected) else "")
            + "。"
            if items
            else f"{start_str} 至 {end_str} 暂无待审核或已通过的预约安排。"
        ),
    }


def analyze_self_conflicts(
    db: Session,
    user_id: int,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict:
    """专门分析本人多个有效预约之间是否存在时间重叠冲突。"""
    now_dt = now_china()
    start_str = _parse_iso_date(date_from, "开始日期") or now_dt.date().isoformat()
    end_str = _parse_iso_date(date_to, "结束日期")

    query = (
        db.query(Reservation)
        .options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
        .filter(
            Reservation.user_id == user_id,
            Reservation.status.in_([0, 1]),
            Reservation.date >= start_str,
        )
    )
    if end_str:
        query = query.filter(Reservation.date <= end_str)

    rows = query.order_by(
        Reservation.date.asc(), Reservation.start_time.asc(), Reservation.id.asc()
    ).all()
    conflicts, paired_bundles = _find_self_overlaps(rows)
    return {
        "focus": "conflicts",
        "checked_reservations": len(rows),
        "conflict_count": len(conflicts),
        "conflicts": conflicts,
        "paired_bundles": paired_bundles,
        "message": (
            f"检测到 {len(conflicts)} 处本人预约时间冲突，建议调整其中一笔的时间或取消。"
            if conflicts
            else "未发现本人预约存在时间冲突。"
        ),
    }


def analyze_maintenance_and_disruptions(
    db: Session,
    user_id: int,
    *,
    keyword: str = "",
    date_from: str | None = None,
    include_alternatives: bool = True,
    limit: int = 3,
) -> dict:
    """检查本人未结束的有效预约是否受设备维修、调动、实验室关闭或开放时间变化影响，
    并可实时计算最小变动的替代方案卡片（绑定 reschedule_from）。
    """
    now_dt = now_china()
    today_str = now_dt.strftime("%Y-%m-%d")
    now_hhmm = now_dt.strftime("%H:%M")
    start_str = _parse_iso_date(date_from, "开始日期")

    query = (
        db.query(Reservation)
        .options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
        .filter(
            Reservation.user_id == user_id,
            Reservation.status.in_([0, 1]),
        )
    )
    if start_str:
        query = query.filter(Reservation.date >= start_str)
    else:
        query = query.filter(
            or_(
                Reservation.date > today_str,
                and_(Reservation.date == today_str, Reservation.end_time > now_hhmm),
            )
        )

    rows = query.order_by(
        Reservation.date.asc(), Reservation.start_time.asc(), Reservation.id.asc()
    ).all()

    kw = (keyword or "").strip().casefold()
    if kw:
        rows = [
            r
            for r in rows
            if kw in ((r.lab.name if r.lab else "")).casefold()
            or kw in ((r.equipment.name if r.equipment else "")).casefold()
            or kw in ((r.remark or "")).casefold()
        ]

    affected_items: list[dict] = []
    unaffected_count = 0
    all_recommendations: list[dict] = []
    primary_planning: dict | None = None

    for res in rows:
        issues = _evaluate_resource_issues(res, now_dt)
        # 过滤掉纯 pending_expired 以外的资源故障；pending_expired 也一并提示
        if not issues:
            unaffected_count += 1
            continue

        serialized = serialize_reservation(res, now_dt)
        alt_cards: list[dict] = []
        if include_alternatives:
            dur = max(30, min(480, serialized["duration_minutes"] or 60))
            resource_type = "equipment" if res.equipment_id else "lab"
            eq_kw = res.equipment.name if res.equipment else ""
            # 若原设备维修，去掉过细的编号后缀以便匹配同类设备
            if eq_kw and re.search(r"[#\-]?\d+$", eq_kw):
                base_eq_kw = re.sub(r"\s*[#\-]?\d+$", "", eq_kw).strip()
                if len(base_eq_kw) >= 2:
                    eq_kw = base_eq_kw
            plan_date = res.date if res.date >= today_str else today_str
            min_cap = explicit_headcount(res.remark or "")
            query_dict = {
                "resource_type": resource_type,
                "reservation_date": plan_date,
                "duration_minutes": dur,
                "equipment_keyword": eq_kw if resource_type == "equipment" else "",
                "lab_keyword": "",
                "min_capacity": min_cap,
                "preferred_start_time": res.start_time,
                "preferred_location": res.lab.location if res.lab and res.lab.location else "",
                "limit": max(1, min(int(limit), 5)),
            }
            try:
                plan = reservation_planner.build_slot_plan(
                    db, query_dict, exclude_reservation_id=res.id
                )
                reschedule_meta = _make_reschedule_from(res, cancel_original=True)
                for card in plan.get("recommendations", []):
                    card["reschedule_from"] = dict(reschedule_meta)
                    card["plan_query"] = plan["planning"]["query"]
                    card["remark"] = res.remark or ""
                    card["changes"] = _describe_slot_changes(res, card)
                    try:
                        checked = validated_draft(
                            db, card, user_id, exclude_reservation_id=res.id
                        )
                    except BusinessException:
                        continue
                    if checked.get("policy_notice"):
                        card["policy_notice"] = checked["policy_notice"]
                    alt_cards.append(card)
                if alt_cards and primary_planning is None and plan.get("planning"):
                    primary_planning = plan["planning"]
                    primary_planning.update(reschedule_from=reschedule_meta, remark=res.remark or "")
            except BusinessException:
                pass

        for c in alt_cards:
            c["rank"] = len(all_recommendations) + 1
            all_recommendations.append(c)

        affected_items.append(
            {
                "reservation": serialized,
                "issues": issues,
                "alternatives_count": len(alt_cards),
                "recommended_action": (
                    "可从替代方案中选择直接生成安全改期草稿（确认时同步取消原预约），或提交设备换机协调申请交由管理员处理。"
                    if alt_cards
                    else "当前日期暂无同类可用替代资源，建议调整日期/时间窗或提交资源协调申请由管理员协助处理。"
                ),
            }
        )

    result: dict = {
        "focus": "impacts",
        "checked_count": len(rows),
        "unaffected_count": unaffected_count,
        "affected_count": len(affected_items),
        "affected_reservations": affected_items,
        "message": (
            f"共检查 {len(rows)} 笔未结束有效预约，发现 {len(affected_items)} 笔受设备维修或实验室异常影响。"
            if affected_items
            else f"已检查 {len(rows)} 笔未结束有效预约，目前均未受到设备维修或实验室关闭影响。"
        ),
    }
    if all_recommendations:
        result["recommendations"] = all_recommendations[:8]
        if len({c["reschedule_from"]["reservation_id"] for c in all_recommendations}) > 1:
            # 不同原单的搜索条件不能合并。点选卡片后再恢复对应的规划。
            primary_planning = None
        result["planning"] = primary_planning or {
            "revision": uuid4().hex[:16],
            "replan": False,
            "query": {},
            "availability": [],
            "message": result["message"],
        }
    return result


def analyze_reservation_history(
    db: Session,
    user_id: int,
    *,
    days: int = 90,
) -> dict:
    """统计个人历史预约使用情况、常约实验室/设备、时段偏好及取消率/通过率。"""
    now_dt = now_china()
    safe_days = max(7, min(int(days), 365))
    since_str = (now_dt.date() - timedelta(days=safe_days)).isoformat()

    rows = (
        db.query(Reservation)
        .options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
        .filter(
            Reservation.user_id == user_id,
            Reservation.date >= since_str,
        )
        .order_by(Reservation.date.desc(), Reservation.start_time.desc())
        .all()
    )

    total = len(rows)
    if total == 0:
        return {
            "focus": "history",
            "window_days": safe_days,
            "total": 0,
            "message": f"过去 {safe_days} 天内暂无预约记录。",
        }

    status_counter = Counter(r.status for r in rows)
    lab_counter = Counter(r.lab.name for r in rows if r.lab)
    eq_counter = Counter(r.equipment.name for r in rows if r.equipment)
    period_counter: Counter[str] = Counter()
    durations: list[int] = []

    for r in rows:
        dur = _duration_minutes(r.start_time, r.end_time)
        if dur > 0:
            durations.append(dur)
        try:
            hour = int(r.start_time.split(":")[0])
            if hour < 12:
                period_counter["上午(08:00-12:00)"] += 1
            elif hour < 18:
                period_counter["下午(12:00-18:00)"] += 1
            else:
                period_counter["晚上(18:00-22:00)"] += 1
        except Exception:
            pass

    approved = status_counter.get(1, 0)
    rejected = status_counter.get(2, 0)
    cancelled = status_counter.get(3, 0)
    pending = status_counter.get(0, 0)
    reviewed_total = approved + rejected
    total_hours = round(sum(durations) / 60, 2)
    avg_duration = round(sum(durations) / len(durations)) if durations else 0

    return {
        "focus": "history",
        "window_days": safe_days,
        "since_date": since_str,
        "total": total,
        "by_status": {
            "pending": pending,
            "approved": approved,
            "rejected": rejected,
            "cancelled": cancelled,
        },
        "approval_rate": round(approved / reviewed_total, 3) if reviewed_total else None,
        "cancel_rate": round(cancelled / total, 3),
        "total_hours": total_hours,
        "avg_duration_minutes": avg_duration,
        "top_labs": [{"name": k, "count": v} for k, v in lab_counter.most_common(3)],
        "top_equipment": [{"name": k, "count": v} for k, v in eq_counter.most_common(3)],
        "preferred_periods": [{"period": k, "count": v} for k, v in period_counter.most_common(3)],
    }


def list_user_coordination_requests(db: Session, user_id: int, limit: int = 10) -> dict:
    rows = (
        db.query(CoordinationRequest)
        .options(
            joinedload(CoordinationRequest.reservation).joinedload(Reservation.lab),
            joinedload(CoordinationRequest.reservation).joinedload(Reservation.equipment),
        )
        .filter(CoordinationRequest.user_id == user_id)
        .order_by(CoordinationRequest.id.desc())
        .limit(max(1, min(int(limit), 30)))
        .all()
    )
    return {
        "focus": "coordination",
        "total": len(rows),
        "list": [serialize_coordination(r) for r in rows],
    }


def prepare_reschedule_plan_or_draft(
    db: Session,
    user_id: int,
    *,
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
    """预约改期或资源变更辅助：
    - 绝不提前取消原预约；
    - 提供精确目标时段与资源时生成带 reschedule_from 的待确认草稿；
    - 提供日期/时间窗口或资源关键词时，基于原预约约束搜索替代方案并返回结构化候选卡片。
    """
    res = (
        db.query(Reservation)
        .options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
        .filter(Reservation.id == reservation_id, Reservation.user_id == user_id)
        .first()
    )
    if res is None:
        return {"error": f"未找到属于当前用户的预约 #{reservation_id}"}
    if res.status not in (0, 1):
        return {"error": f"预约 #{res.id} 当前状态为「{STATUS_NAMES.get(res.status, '未知')}」，只有待审核或已通过的预约可以改期或变更资源"}

    if reservation_ended(res):
        return {"error": "预约已结束，无法改期，请另行提交新预约。"}
    orig_duration = _duration_minutes(res.start_time, res.end_time) or 60
    eff_duration = duration_minutes if duration_minutes is not None else orig_duration
    eff_remark = remark.strip() if remark is not None else (res.remark or "")
    eff_min_cap = min_capacity if min_capacity is not None else explicit_headcount(eff_remark)
    reschedule_meta = _make_reschedule_from(res, cancel_original=cancel_original)
    exclude_id = res.id if cancel_original else None

    # 判断走“直接生成改期草稿”还是“智能搜索替代方案”
    has_multi_dates = bool(target_dates and len(target_dates) > 0)
    explicit_time = bool(start_time and start_time.strip())
    if end_time and end_time.strip() and not explicit_time:
        return {"error": "仅提供了结束时间，请补充开始时间，或用最晚结束时间搜索可用时段。"}
    target_lab = db.get(Lab, new_lab_id) if new_lab_id is not None else None
    if new_lab_id is not None and target_lab is None:
        return {"error": "目标实验室不存在"}
    changing_device_lab = (res.equipment_id is not None and new_equipment_id is None
                           and new_lab_id is not None and new_lab_id != res.lab_id)
    want_search = (
        search_alternatives
        or has_multi_dates
        or not explicit_time
        or changing_device_lab
        or (bool(lab_keyword.strip()) and new_lab_id is None)
        or (bool(equipment_keyword.strip()) and new_equipment_id is None)
    )

    if explicit_time:
        dest_start = start_time.strip()
        try:
            s_min = _hhmm_to_minutes(dest_start)
            if end_time and end_time.strip():
                eff_duration = _hhmm_to_minutes(end_time.strip()) - s_min
                if duration_minutes is not None and duration_minutes != eff_duration:
                    return {"error": "起止时间与指定时长不一致，请核对。"}
        except ValueError:
            return {"error": "时间格式错误，请使用 HH:mm"}
        if eff_duration <= 0 or s_min + eff_duration >= 1440:
            return {"error": "结束时间必须晚于开始时间，且不能跨天。"}
        dest_start = _minutes_to_hhmm(s_min)
        dest_end = _minutes_to_hhmm(s_min + eff_duration)
        if want_search and not search_alternatives:
            # 换设备需要通过搜索核实，精确时段仍是硬约束。
            earliest_start, latest_end = dest_start, dest_end

    if not want_search:
        dest_date = _parse_iso_date(target_date, "目标日期") or res.date

        dest_eq_id = new_equipment_id if new_equipment_id is not None else res.equipment_id
        if new_equipment_id is not None:
            eq_obj = db.get(Equipment, new_equipment_id)
            if eq_obj is None:
                return {"error": "目标设备不存在"}
            dest_lab_id = new_lab_id if new_lab_id is not None else eq_obj.lab_id
        else:
            dest_lab_id = new_lab_id if new_lab_id is not None else res.lab_id

        if (
            dest_date == res.date
            and dest_start == res.start_time
            and dest_end == res.end_time
            and dest_lab_id == res.lab_id
            and dest_eq_id == res.equipment_id
        ):
            return {"error": "改期后的日期、时段和资源与原预约完全一致，无需变更。"}

        draft_input = {
            "lab_id": dest_lab_id,
            "equipment_id": dest_eq_id,
            "date": dest_date,
            "start_time": dest_start,
            "end_time": dest_end,
            "remark": eff_remark,
            "min_capacity": eff_min_cap,
            "earliest_start": earliest_start,
            "latest_end": latest_end,
            "duration_minutes": duration_minutes,
            "reschedule_from": reschedule_meta,
        }
        try:
            draft = validated_draft(
                db, draft_input, user_id, exclude_reservation_id=exclude_id
            )
        except ReservationConflict as err:
            # 目标时段不可用时，复用恢复引擎查找最小变动备选，并保留 reschedule_from
            lab = target_lab or db.get(Lab, dest_lab_id)
            device = db.get(Equipment, dest_eq_id) if dest_eq_id is not None else None
            draft_input.update(lab_name=lab.name if lab else f"实验室#{dest_lab_id}",
                               equipment_name=device.name if device else None)
            return recover_plan(db, draft_input, err, user_id=user_id)
        except BusinessException as err:
            return {"error": err.message}

        policy_tip = f" {draft['policy_notice']}" if draft.get("policy_notice") else ""
        action_note = (
            f"确认后将在同一事务内提交新申请并取消原预约 #{res.id}（若新时段校验失败，原预约不会受影响）。"
            if cancel_original
            else f"确认后将提交新申请，同时保留原预约 #{res.id}。"
        )
        return {
            "reservationDraft": draft,
            "message": f"已整理安全改期待确认资料，尚未执行任何取消或提交。{action_note}{policy_tip}",
        }

    # 智能搜索替代时间 / 替代资源模式
    if has_multi_dates:
        norm_dates = [_parse_iso_date(d, "目标日期") for d in target_dates]
    else:
        norm_dates = [_parse_iso_date(target_date, "目标日期") or res.date]

    if new_equipment_id is not None:
        eq_obj = db.get(Equipment, new_equipment_id)
        if eq_obj is None:
            return {"error": "目标设备不存在"}
        resource_type = "equipment"
        eff_eq_kw = eq_obj.name
        eff_lab_kw = lab_keyword.strip() or (eq_obj.lab.name if eq_obj.lab else "")
    elif equipment_keyword.strip():
        resource_type = "equipment"
        eff_eq_kw = equipment_keyword.strip()
        eff_lab_kw = lab_keyword.strip()
    elif res.equipment_id is not None:
        resource_type = "equipment"
        eff_eq_kw = res.equipment.name if res.equipment else ""
        if not eff_eq_kw:
            return {"error": "原设备信息缺失，请明确指定替代设备。"}
        # 如果原设备当前处于维修状态，放开实验室限定以查找同类可用设备；否则优先保持原实验室
        if lab_keyword.strip():
            eff_lab_kw = lab_keyword.strip()
        elif res.equipment and res.equipment.status != 1:
            eff_lab_kw = ""
        else:
            eff_lab_kw = res.lab.name if res.lab else ""
    else:
        resource_type = "lab"
        eff_eq_kw = ""
        if lab_keyword.strip():
            eff_lab_kw = lab_keyword.strip()
        elif target_date or has_multi_dates or earliest_start or latest_end:
            # 仅改期未要求换实验室时，优先保持原实验室（若原实验室仍开放）
            eff_lab_kw = res.lab.name if (res.lab and res.lab.status == 1) else ""
        else:
            eff_lab_kw = ""

    if target_lab:
        eff_lab_kw = target_lab.name
    plan_query = {
        "resource_type": resource_type,
        "duration_minutes": eff_duration,
        "lab_keyword": eff_lab_kw,
        "equipment_keyword": eff_eq_kw,
        "min_capacity": eff_min_cap,
        "earliest_start": earliest_start,
        "latest_end": latest_end,
        "preferred_start_time": start_time.strip() if explicit_time else res.start_time,
        "preferred_location": preferred_location.strip()
        or (res.lab.location if res.lab and res.lab.location else ""),
        "date_mode": "any",
        "limit": max(1, min(int(limit), 8)),
    }
    if len(norm_dates) == 1:
        plan_query["reservation_date"] = norm_dates[0]
    else:
        plan_query["reservation_dates"] = norm_dates

    try:
        plan = reservation_planner.build_slot_plan(
            db, plan_query, exclude_reservation_id=exclude_id
        )
        # 如果锁定原实验室无解，自动放开实验室关键词兜底找同类/满足条件的替代方案
        if not plan["recommendations"] and eff_lab_kw and not lab_keyword.strip() and new_lab_id is None:
            relaxed_query = {**plan_query, "lab_keyword": ""}
            relaxed = reservation_planner.build_slot_plan(
                db, relaxed_query, exclude_reservation_id=exclude_id
            )
            if relaxed["recommendations"]:
                plan = relaxed
                plan_query = relaxed_query
    except BusinessException as err:
        return {"error": err.message}

    return _reschedule_cards(db, res, plan, reschedule_meta, eff_remark,
                             new_lab_id=new_lab_id, new_equipment_id=new_equipment_id)


def direct_reschedule_query(draft: dict) -> dict:
    """直接指定时段的草稿没有初始搜索条件。仅在用户主动重排时重建。"""
    return {
        "resource_type": "equipment" if draft.get("equipment_id") else "lab",
        "reservation_date": draft["date"],
        "duration_minutes": _duration_minutes(draft["start_time"], draft["end_time"]),
        "preferred_start_time": draft["start_time"],
        "equipment_keyword": draft.get("equipment_name") or "",
        "lab_keyword": draft["lab_name"],
        **reservation_constraints(draft),
    }


def replan_reschedule(db, user_id, source, remark, query, *, lock_window):
    """原预约只来自已保存的任务或草稿。禁止把排除占用的 ID 交给模型指定。"""
    res = db.get(Reservation, source.get("reservation_id"))
    if res is None or res.user_id != user_id or res.status not in (0, 1) or reservation_ended(res):
        return {"error": "原预约已失效或已结束，无法继续改期。请重新查询我的预约。"}
    if query.get("date_mode") == "all" or query.get("resource_type") == "bundle":
        return {"error": "一次改期只能替换一笔预约，请选择单个时段或单日备选。"}
    if res.equipment_id is not None and (query.get("resource_type") != "equipment"
                                         or not query.get("equipment_keyword", "").strip()):
        return {"error": "设备改期需保留设备需求，请明确替代设备。"}
    cancel = source.get("cancel_original", True)
    plan = reservation_planner.build_slot_plan(
        db, query, replan=True, lock_window=lock_window, exclude_reservation_id=res.id if cancel else None
    )
    return _reschedule_cards(db, res, plan, _make_reschedule_from(res, cancel_original=cancel),
                             remark if remark is not None else res.remark or "")


def _reschedule_cards(db, res, plan, reschedule_meta, eff_remark, *, new_lab_id=None, new_equipment_id=None):
    """初次搜索和后续重排共享原单关联、校验和确认语义。"""
    cancel_original = reschedule_meta["cancel_original"]
    exclude_id = res.id if cancel_original else None
    cards: list[dict] = []
    for card in plan["recommendations"]:
        if new_lab_id is not None and card["lab_id"] != new_lab_id:
            continue
        if new_equipment_id is not None and card.get("equipment_id") != new_equipment_id:
            continue
        # 跳过与原预约完全一样的槽位
        if (
            card["date"] == res.date
            and card["lab_id"] == res.lab_id
            and card.get("equipment_id") == res.equipment_id
            and card["start_time"] == res.start_time
            and card["end_time"] == res.end_time
        ):
            continue
        card["reschedule_from"] = dict(reschedule_meta)
        card["remark"] = eff_remark
        card["changes"] = _describe_slot_changes(res, card)
        try:
            checked = validated_draft(
                db, card, res.user_id, exclude_reservation_id=exclude_id
            )
        except BusinessException:
            continue
        if checked.get("policy_notice"):
            card["policy_notice"] = checked["policy_notice"]
        card["rank"] = len(cards) + 1
        cards.append(card)

    plan["recommendations"] = cards
    plan["planning"].update(reschedule_from=reschedule_meta, remark=eff_remark)
    if cards:
        action = "取消原预约" if cancel_original else "保留原预约"
        plan["message"] = (
            f"已为预约 #{res.id} 找到 {len(cards)} 个安全改期/替代方案（原预约当前保持不变）。"
            f"选择任一方案后将生成改期确认卡片，需你确认后才会提交新申请并{action}。"
        )
    else:
        plan["message"] = (
            f"暂未找到符合条件的替代时段或资源（原预约 #{res.id} 未做任何改动）。"
            "可放宽日期、时间窗口或更换实验室后再试。"
        )
    plan["planning"]["message"] = plan["message"]
    return plan


def prepare_coordination_draft(
    db: Session,
    user_id: int,
    *,
    request_type: str,
    reason: str,
    reservation_id: int | None = None,
    desired_change: str = "",
    title: str = "",
) -> dict:
    """整理资源协调或特殊使用权限待确认草稿，不直接写库。"""
    if request_type not in COORDINATION_TYPE_NAMES:
        return {
            "error": "申请类型无效，应为 equipment_swap、time_coordination、special_permission 或 other"
        }
    clean_reason = (reason or "").strip()
    if len(clean_reason) < 2:
        return {"error": "请补充协调申请的具体原因或说明"}
    if len(clean_reason) > 500:
        return {"error": "申请原因不能超过500个字符"}

    res_summary = None
    if reservation_id is not None:
        res = (
            db.query(Reservation)
            .options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
            .filter(Reservation.id == reservation_id, Reservation.user_id == user_id)
            .first()
        )
        if res is None:
            return {"error": f"未找到属于当前用户的预约 #{reservation_id}"}
        res_summary = {
            "id": res.id,
            "lab_name": res.lab.name if res.lab else "",
            "equipment_name": res.equipment.name if res.equipment else None,
            "date": res.date,
            "start_time": res.start_time,
            "end_time": res.end_time,
            "status": res.status,
            "status_name": STATUS_NAMES.get(res.status, "未知状态"),
        }

    clean_title = (title or "").strip()[:100] or COORDINATION_TYPE_NAMES[request_type]
    clean_desired = (desired_change or "").strip()[:300]

    return {
        "coordinationDraft": {
            "request_type": request_type,
            "request_type_name": COORDINATION_TYPE_NAMES[request_type],
            "reservation_id": reservation_id,
            "reservation_summary": res_summary,
            "title": clean_title,
            "reason": clean_reason,
            "desired_change": clean_desired,
        },
        "message": "已整理资源协调/特殊权限申请资料，尚未提交。请核对卡片后点击「确认提交协调申请」，提交后需由管理员审核处理。",
    }
