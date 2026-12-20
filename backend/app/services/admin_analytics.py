"""第六阶段 · 管理端智能决策、业务分析、What-if 影响模拟、自动报告与受控只读 SQL 服务。

安全与准确性原则：
- 严格只读：所有管理端分析工具绝不直接修改、审批或取消任何预约；
- 统一业务口径：有效占用统计与预约规则服务一致（status in (0, 1)，整间与设备分维度统计）；
- 受控 Text-to-SQL：强制单条 SELECT、表白名单、敏感列拦截、自动 LIMIT 上限。
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
import re

from sqlalchemy import and_, or_, text
from sqlalchemy.orm import Session, joinedload

from app.common.exception import BusinessException
from app.models.equipment import Equipment
from app.models.lab import Lab
from app.models.reservation import CoordinationRequest, Reservation
from app.models.user import User
from app.services import reservation_planner
from app.services.reservation_lifecycle import (
    STATUS_NAMES,
    _duration_minutes,
    _evaluate_resource_issues,
    _find_self_overlaps,
    _hhmm_to_minutes,
    _parse_iso_date,
)
from app.utils.time_utils import now_china

ALLOWED_SQL_TABLES = {
    "lab",
    "equipments",
    "reservations",
    "coordination_requests",
    "agent_watch_tasks",
    "users",
}

_FORBIDDEN_SQL_KEYWORDS = re.compile(
    r"\b("
    r"INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|TRUNCATE|ATTACH|DETACH|"
    r"PRAGMA|GRANT|REVOKE|EXEC|EXECUTE|CALL|INTO|OUTFILE|DUMPFILE|LOAD_FILE|"
    r"SLEEP|BENCHMARK|HANDLER|LOCK|UNLOCK|SET|SHOW|USE|DESCRIBE|EXPLAIN"
    r")\b",
    re.I,
)

_SENSITIVE_COLUMNS = re.compile(r"\b(password)\b", re.I)


def _date_window(
    days: int = 30,
    date_from: str | None = None,
    date_to: str | None = None,
) -> tuple[str, str, int]:
    now_dt = now_china()
    today = now_dt.date()
    safe_days = max(1, min(int(days), 365))
    d_to = _parse_iso_date(date_to, "结束日期") or today.isoformat()
    if date_from:
        d_from = _parse_iso_date(date_from, "开始日期")
    else:
        d_from = (date.fromisoformat(d_to) - timedelta(days=safe_days - 1)).isoformat()
    if d_from > d_to:
        raise BusinessException(code=400, message="开始日期不能晚于结束日期")
    span = (date.fromisoformat(d_to) - date.fromisoformat(d_from)).days + 1
    return d_from, d_to, span


def _lab_daily_open_minutes(lab: Lab) -> int:
    try:
        if lab.open_time and lab.close_time:
            diff = _hhmm_to_minutes(lab.close_time) - _hhmm_to_minutes(lab.open_time)
            if diff > 0:
                return diff
    except Exception:
        pass
    return 600


def _merge_booked_minutes(intervals: list[tuple[int, int]]) -> int:
    if not intervals:
        return 0
    ordered = sorted(intervals)
    cur_s, cur_e = ordered[0]
    total = 0
    for s, e in ordered[1:]:
        if s <= cur_e:
            cur_e = max(cur_e, e)
        else:
            total += max(0, cur_e - cur_s)
            cur_s, cur_e = s, e
    total += max(0, cur_e - cur_s)
    return total


def analyze_pending_review_queue(db: Session, *, limit: int = 20) -> dict:
    """智能审核辅助：汇总全部待审核预约并识别高风险、异常或紧急申请。"""
    now_dt = now_china()
    since_30 = (now_dt.date() - timedelta(days=29)).isoformat()

    pending_rows = (
        db.query(Reservation)
        .options(
            joinedload(Reservation.user),
            joinedload(Reservation.lab),
            joinedload(Reservation.equipment),
        )
        .filter(Reservation.status == 0)
        .order_by(Reservation.date.asc(), Reservation.start_time.asc(), Reservation.id.asc())
        .all()
    )

    if not pending_rows:
        return {
            "focus": "review_queue",
            "total_pending": 0,
            "high_risk_count": 0,
            "urgent_count": 0,
            "items": [],
            "message": "当前没有待审核的预约申请。",
        }

    # 预先统计涉及申请人的近 30 天取消情况，以及当天的本人重叠预约
    user_ids = {r.user_id for r in pending_rows}
    recent_user_rows = (
        db.query(Reservation)
        .filter(Reservation.user_id.in_(user_ids), Reservation.date >= since_30)
        .all()
    )
    user_total = Counter(r.user_id for r in recent_user_rows)
    user_cancels = Counter(r.user_id for r in recent_user_rows if r.status == 3)

    active_by_user: dict[int, list[Reservation]] = defaultdict(list)
    active_rows = (
        db.query(Reservation)
        .options(joinedload(Reservation.lab), joinedload(Reservation.equipment))
        .filter(Reservation.user_id.in_(user_ids), Reservation.status.in_([0, 1]))
        .all()
    )
    for r in active_rows:
        active_by_user[r.user_id].append(r)

    overlap_res_ids: set[int] = set()
    for uid, rows in active_by_user.items():
        conflicts, _ = _find_self_overlaps(rows)
        for c in conflicts:
            overlap_res_ids.add(c["reservation_a"]["id"])
            overlap_res_ids.add(c["reservation_b"]["id"])

    analyzed: list[dict] = []
    risk_counter: Counter[str] = Counter()

    for res in pending_rows:
        flags: list[dict] = []
        risk_score = 0
        dur = _duration_minutes(res.start_time, res.end_time)

        issues = _evaluate_resource_issues(res, now_dt)
        for iss in issues:
            flags.append({"code": iss["code"], "level": "high", "reason": iss["message"]})
            risk_score += 40
            risk_counter["资源或时间异常"] += 1

        if dur > 240:
            flags.append(
                {
                    "code": "long_duration",
                    "level": "medium",
                    "reason": f"单次预约时长 {round(dur / 60, 1)} 小时，超过常规 4 小时上限",
                }
            )
            risk_score += 25
            risk_counter["超长时段申请"] += 1

        if res.equipment and re.search(r"RTX\s*4090(?!\d)", res.equipment.name, re.I):
            if dur > 240 and not (res.remark or "").strip():
                flags.append(
                    {
                        "code": "gpu_missing_justification",
                        "level": "high",
                        "reason": "RTX4090 超时特殊申请未填写导师/课题说明",
                    }
                )
                risk_score += 35
                risk_counter["GPU规范缺失说明"] += 1

        u_tot = user_total.get(res.user_id, 0)
        u_can = user_cancels.get(res.user_id, 0)
        if u_can >= 2 and u_tot > 0 and (u_can / u_tot) >= 0.5:
            flags.append(
                {
                    "code": "high_cancel_applicant",
                    "level": "medium",
                    "reason": f"申请人近30天取消 {u_can}/{u_tot} 次（取消率 {round(u_can * 100 / u_tot)}%）",
                }
            )
            risk_score += 20
            risk_counter["高频取消申请人"] += 1

        if res.id in overlap_res_ids:
            flags.append(
                {
                    "code": "self_overlap",
                    "level": "medium",
                    "reason": "与申请人同日其他有效预约存在时间重叠",
                }
            )
            risk_score += 20
            risk_counter["本人时段重叠"] += 1

        try:
            start_dt = datetime.strptime(f"{res.date} {res.start_time}", "%Y-%m-%d %H:%M")
            hours_left = (start_dt - now_dt).total_seconds() / 3600.0
        except ValueError:
            hours_left = 999.0
        urgent = 0 < hours_left <= 24
        if urgent:
            flags.append(
                {
                    "code": "urgent_start",
                    "level": "info",
                    "reason": f"距开始不足 24 小时（约 {max(1, round(hours_left))} 小时），建议优先处理",
                }
            )
            risk_score += 10

        priority = "high" if risk_score >= 40 else ("medium" if risk_score >= 20 else "normal")
        analyzed.append(
            {
                "id": res.id,
                "user_id": res.user_id,
                "user_name": res.user.name if res.user else "",
                "username": res.user.username if res.user else "",
                "lab_id": res.lab_id,
                "lab_name": res.lab.name if res.lab else "",
                "equipment_id": res.equipment_id,
                "equipment_name": res.equipment.name if res.equipment else None,
                "date": res.date,
                "start_time": res.start_time,
                "end_time": res.end_time,
                "duration_minutes": dur,
                "remark": res.remark or "",
                "priority": priority,
                "risk_score": risk_score,
                "urgent": urgent,
                "risk_flags": flags,
            }
        )

    analyzed.sort(key=lambda item: (-item["risk_score"], item["date"], item["start_time"], item["id"]))
    safe_limit = max(1, min(int(limit), 50))
    high_risk = sum(1 for a in analyzed if a["priority"] == "high")
    urgent_cnt = sum(1 for a in analyzed if a["urgent"])

    chart = None
    if risk_counter:
        chart = {
            "type": "bar",
            "title": "待审核申请风险类型分布",
            "unit": "条",
            "items": [
                {"label": k, "value": v} for k, v in risk_counter.most_common(6)
            ],
        }

    return {
        "focus": "review_queue",
        "total_pending": len(analyzed),
        "high_risk_count": high_risk,
        "urgent_count": urgent_cnt,
        "items": analyzed[:safe_limit],
        "charts": [chart] if chart else [],
        "message": (
            f"当前共有 {len(analyzed)} 笔待审核预约，其中高风险 {high_risk} 笔、24小时内即将开始 {urgent_cnt} 笔。"
            "所有审批动作仍需由管理员在审核页面确认执行。"
        ),
    }


def analyze_lab_utilization(
    db: Session,
    *,
    days: int = 30,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict:
    """分析各实验室在指定周期内的利用率、预约次数与最低/最高利用率排行。"""
    d_from, d_to, span = _date_window(days, date_from, date_to)
    labs = db.query(Lab).order_by(Lab.id.asc()).all()
    rows = (
        db.query(Reservation)
        .filter(Reservation.date >= d_from, Reservation.date <= d_to)
        .all()
    )

    by_lab_day_intervals: dict[int, dict[str, list[tuple[int, int]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    active_count: Counter[int] = Counter()
    approved_count: Counter[int] = Counter()
    cancel_count: Counter[int] = Counter()
    lab_only_mins: Counter[int] = Counter()
    eq_mins: Counter[int] = Counter()

    for r in rows:
        if r.status == 3:
            cancel_count[r.lab_id] += 1
            continue
        if r.status not in (0, 1):
            continue
        active_count[r.lab_id] += 1
        if r.status == 1:
            approved_count[r.lab_id] += 1
        try:
            s_m = _hhmm_to_minutes(r.start_time)
            e_m = _hhmm_to_minutes(r.end_time)
            if e_m > s_m:
                by_lab_day_intervals[r.lab_id][r.date].append((s_m, e_m))
                if r.equipment_id is None:
                    lab_only_mins[r.lab_id] += e_m - s_m
                else:
                    eq_mins[r.lab_id] += e_m - s_m
        except Exception:
            continue

    items: list[dict] = []
    for lab in labs:
        daily_open = _lab_daily_open_minutes(lab)
        available_minutes = daily_open * span
        # 按日合并重叠时段计算真实占用时长，确保利用率严格处于 0%~100%
        occupied_minutes = sum(
            _merge_booked_minutes(intervals)
            for intervals in by_lab_day_intervals.get(lab.id, {}).values()
        )
        util_pct = (
            round(min(100.0, occupied_minutes * 100.0 / available_minutes), 2)
            if available_minutes > 0
            else 0.0
        )
        items.append(
            {
                "lab_id": lab.id,
                "lab_name": lab.name,
                "location": lab.location or "",
                "capacity": lab.capacity,
                "status": "开放" if lab.status == 1 else "关闭",
                "active_bookings": active_count.get(lab.id, 0),
                "approved_bookings": approved_count.get(lab.id, 0),
                "cancelled_bookings": cancel_count.get(lab.id, 0),
                "occupied_hours": round(occupied_minutes / 60, 2),
                "available_hours": round(available_minutes / 60, 2),
                "lab_only_hours": round(lab_only_mins.get(lab.id, 0) / 60, 2),
                "equipment_hours": round(eq_mins.get(lab.id, 0) / 60, 2),
                "utilization_rate": util_pct,
            }
        )

    open_items = [i for i in items if i["status"] == "开放"]
    lowest_source = open_items if open_items else items
    lowest_3 = sorted(
        lowest_source, key=lambda x: (x["utilization_rate"], x["active_bookings"], x["lab_id"])
    )[:3]
    highest_3 = sorted(
        items, key=lambda x: (-x["utilization_rate"], -x["active_bookings"], x["lab_id"])
    )[:3]
    avg_util = (
        round(sum(i["utilization_rate"] for i in open_items) / len(open_items), 2)
        if open_items
        else 0.0
    )

    ranked_for_chart = sorted(
        items, key=lambda x: (-x["utilization_rate"], x["lab_id"])
    )[:10]
    chart = {
        "type": "bar",
        "title": f"实验室利用率统计（{d_from} 至 {d_to}）",
        "unit": "%",
        "items": [
            {
                "label": i["lab_name"],
                "value": i["utilization_rate"],
                "detail": f"{i['occupied_hours']}h / {i['active_bookings']}次",
            }
            for i in ranked_for_chart
        ],
    }

    return {
        "focus": "lab_utilization",
        "range": {"date_from": d_from, "date_to": d_to, "days": span},
        "lab_count": len(items),
        "avg_open_utilization_rate": avg_util,
        "labs": sorted(items, key=lambda x: (-x["utilization_rate"], x["lab_id"])),
        "lowest_utilized": lowest_3,
        "highest_utilized": highest_3,
        "charts": [chart] if ranked_for_chart else [],
    }


def analyze_equipment_utilization(
    db: Session,
    *,
    days: int = 30,
    date_from: str | None = None,
    date_to: str | None = None,
    lab_keyword: str = "",
) -> dict:
    """分析设备使用频率、累计时长、利用率与空闲/维修设备清单。"""
    d_from, d_to, span = _date_window(days, date_from, date_to)
    eq_query = db.query(Equipment).options(joinedload(Equipment.lab))
    kw = (lab_keyword or "").strip()
    if kw:
        eq_query = eq_query.join(Equipment.lab).filter(
            or_(Lab.name.ilike(f"%{kw}%"), Lab.location.ilike(f"%{kw}%"))
        )
    equipments = eq_query.order_by(Equipment.id.asc()).all()
    eq_ids = [e.id for e in equipments]

    rows = (
        db.query(Reservation)
        .filter(
            Reservation.equipment_id.in_(eq_ids),
            Reservation.date >= d_from,
            Reservation.date <= d_to,
            Reservation.status.in_([0, 1]),
        )
        .all()
        if eq_ids
        else []
    )
    mins_by_eq: Counter[int] = Counter()
    cnt_by_eq: Counter[int] = Counter()
    for r in rows:
        dur = _duration_minutes(r.start_time, r.end_time)
        mins_by_eq[r.equipment_id] += dur
        cnt_by_eq[r.equipment_id] += 1

    items: list[dict] = []
    for eq in equipments:
        avail_mins = (_lab_daily_open_minutes(eq.lab) if eq.lab else 600) * span
        booked_mins = mins_by_eq.get(eq.id, 0)
        util_pct = round(min(100.0, booked_mins * 100.0 / avail_mins), 2) if avail_mins else 0.0
        items.append(
            {
                "equipment_id": eq.id,
                "equipment_name": eq.name,
                "lab_id": eq.lab_id,
                "lab_name": eq.lab.name if eq.lab else "",
                "spec": eq.spec or "",
                "quantity": eq.quantity,
                "status": "正常" if eq.status == 1 else "维修",
                "active_bookings": cnt_by_eq.get(eq.id, 0),
                "booked_hours": round(booked_mins / 60, 2),
                "utilization_rate": util_pct,
            }
        )

    ranked = sorted(items, key=lambda x: (-x["booked_hours"], -x["active_bookings"], x["equipment_id"]))
    idle = [i for i in items if i["active_bookings"] == 0 and i["status"] == "正常"]
    maintenance = [i for i in items if i["status"] == "维修"]

    chart = {
        "type": "bar",
        "title": f"设备累计预约时长排行（{d_from} 至 {d_to}）",
        "unit": "小时",
        "items": [
            {
                "label": f"{i['equipment_name']}({i['lab_name']})",
                "value": i["booked_hours"],
                "detail": f"{i['active_bookings']}次 · {i['utilization_rate']}%",
            }
            for i in ranked[:10]
        ],
    }

    return {
        "focus": "equipment_utilization",
        "range": {"date_from": d_from, "date_to": d_to, "days": span},
        "equipment_count": len(items),
        "maintenance_count": len(maintenance),
        "idle_count": len(idle),
        "equipment": ranked,
        "most_used": ranked[:5],
        "idle_equipment": idle[:10],
        "maintenance_equipment": maintenance,
        "charts": [chart] if ranked else [],
    }


def analyze_peak_hours(
    db: Session,
    *,
    days: int = 30,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict:
    """统计预约高峰小时段与星期分布。"""
    d_from, d_to, span = _date_window(days, date_from, date_to)
    rows = (
        db.query(Reservation)
        .filter(
            Reservation.date >= d_from,
            Reservation.date <= d_to,
            Reservation.status.in_([0, 1]),
        )
        .all()
    )

    hour_counter: Counter[int] = Counter()
    weekday_counter: Counter[int] = Counter()
    weekday_names = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

    for r in rows:
        try:
            d_obj = date.fromisoformat(r.date)
            weekday_counter[d_obj.weekday()] += 1
            s_m = _hhmm_to_minutes(r.start_time)
            e_m = _hhmm_to_minutes(r.end_time)
            for hour in range(s_m // 60, (max(s_m + 1, e_m) - 1) // 60 + 1):
                if 0 <= hour <= 23:
                    hour_counter[hour] += 1
        except Exception:
            continue

    hourly = [
        {"hour": f"{h:02d}:00", "count": hour_counter.get(h, 0)}
        for h in range(8, 22)
    ]
    by_weekday = [
        {"weekday": weekday_names[idx], "count": weekday_counter.get(idx, 0)}
        for idx in range(7)
    ]
    peak_hours = sorted(hourly, key=lambda x: (-x["count"], x["hour"]))[:3]
    peak_weekdays = sorted(by_weekday, key=lambda x: -x["count"])[:2]

    chart = {
        "type": "bar",
        "title": f"预约高峰小时段分布（{d_from} 至 {d_to}）",
        "unit": "次",
        "items": [{"label": h["hour"], "value": h["count"]} for h in hourly],
    }

    return {
        "focus": "peak_hours",
        "range": {"date_from": d_from, "date_to": d_to, "days": span},
        "total_active_bookings": len(rows),
        "hourly_distribution": hourly,
        "weekday_distribution": by_weekday,
        "peak_hours": [h for h in peak_hours if h["count"] > 0],
        "peak_weekdays": [w for w in peak_weekdays if w["count"] > 0],
        "charts": [chart],
    }


def detect_reservation_anomalies(
    db: Session,
    *,
    days: int = 30,
    date_from: str | None = None,
    date_to: str | None = None,
    min_cancels: int = 2,
    cancel_rate_threshold: float = 0.5,
    long_duration_minutes: int = 240,
) -> dict:
    """异常预约检测：高频预约后取消学生、异常长时间占用、重复/重叠预约。"""
    d_from, d_to, span = _date_window(days, date_from, date_to)
    rows = (
        db.query(Reservation)
        .options(
            joinedload(Reservation.user),
            joinedload(Reservation.lab),
            joinedload(Reservation.equipment),
        )
        .filter(Reservation.date >= d_from, Reservation.date <= d_to)
        .order_by(Reservation.id.desc())
        .all()
    )

    by_user: dict[int, list[Reservation]] = defaultdict(list)
    long_sessions: list[dict] = []
    same_day_resource_counts: dict[tuple[int, str, int, int | None], list[Reservation]] = defaultdict(list)

    for r in rows:
        by_user[r.user_id].append(r)
        dur = _duration_minutes(r.start_time, r.end_time)
        if r.status in (0, 1) and dur > long_duration_minutes:
            long_sessions.append(
                {
                    "reservation_id": r.id,
                    "user_id": r.user_id,
                    "user_name": r.user.name if r.user else "",
                    "lab_name": r.lab.name if r.lab else "",
                    "equipment_name": r.equipment.name if r.equipment else None,
                    "date": r.date,
                    "start_time": r.start_time,
                    "end_time": r.end_time,
                    "duration_hours": round(dur / 60, 2),
                    "status_name": STATUS_NAMES.get(r.status, "未知"),
                }
            )
        same_day_resource_counts[(r.user_id, r.date, r.lab_id, r.equipment_id)].append(r)

    high_cancel_users: list[dict] = []
    for uid, urows in by_user.items():
        total = len(urows)
        cancelled = sum(1 for r in urows if r.status == 3)
        rate = cancelled / total if total else 0.0
        if cancelled >= min_cancels and (rate >= cancel_rate_threshold or cancelled >= 3):
            u = urows[0].user
            high_cancel_users.append(
                {
                    "user_id": uid,
                    "username": u.username if u else "",
                    "user_name": u.name if u else "",
                    "role": u.role if u else "",
                    "total_bookings": total,
                    "cancelled_count": cancelled,
                    "cancel_rate": round(rate * 100, 1),
                }
            )
    high_cancel_users.sort(key=lambda x: (-x["cancelled_count"], -x["cancel_rate"], x["user_id"]))

    repeated_bookings: list[dict] = []
    for (uid, d_str, lid, eq_id), group in same_day_resource_counts.items():
        if len(group) >= 2:
            first = group[0]
            repeated_bookings.append(
                {
                    "user_id": uid,
                    "user_name": first.user.name if first.user else "",
                    "date": d_str,
                    "lab_name": first.lab.name if first.lab else "",
                    "equipment_name": first.equipment.name if first.equipment else None,
                    "count": len(group),
                    "reservation_ids": [g.id for g in group],
                }
            )

    charts = []
    if high_cancel_users:
        charts.append(
            {
                "type": "bar",
                "title": f"高频取消预约用户（{d_from} 至 {d_to}）",
                "unit": "次",
                "items": [
                    {
                        "label": u["user_name"] or u["username"],
                        "value": u["cancelled_count"],
                        "detail": f"取消率 {u['cancel_rate']}% ({u['cancelled_count']}/{u['total_bookings']})",
                    }
                    for u in high_cancel_users[:8]
                ],
            }
        )

    return {
        "focus": "anomalies",
        "range": {"date_from": d_from, "date_to": d_to, "days": span},
        "high_cancel_users": high_cancel_users,
        "long_duration_bookings": long_sessions[:20],
        "repeated_bookings": repeated_bookings[:20],
        "summary": {
            "high_cancel_user_count": len(high_cancel_users),
            "long_duration_count": len(long_sessions),
            "repeated_pattern_count": len(repeated_bookings),
        },
        "charts": charts,
    }


def simulate_maintenance_or_closure_impact(
    db: Session,
    *,
    lab_keyword: str = "",
    equipment_keyword: str = "",
    target_date: str | None = None,
    days: int = 14,
    include_alternatives: bool = True,
) -> dict:
    """设备维护/实验室临时关闭 What-if 影响面模拟（只读，不修改数据库）。"""
    l_kw = (lab_keyword or "").strip()
    e_kw = (equipment_keyword or "").strip()
    if not l_kw and not e_kw:
        raise BusinessException(code=400, message="请指定要模拟关闭的实验室名称或要模拟维修的设备名称")

    now_dt = now_china()
    today_str = now_dt.strftime("%Y-%m-%d")
    now_hhmm = now_dt.strftime("%H:%M")

    if target_date:
        d_from = _parse_iso_date(target_date, "目标日期")
        d_to = d_from
    else:
        d_from = today_str
        d_to = (now_dt.date() + timedelta(days=max(1, min(int(days), 30)) - 1)).isoformat()

    target_labs: list[Lab] = []
    target_equipments: list[Equipment] = []
    if e_kw:
        eq_q = db.query(Equipment).options(joinedload(Equipment.lab)).filter(
            Equipment.name.ilike(f"%{e_kw}%")
        )
        if l_kw:
            eq_q = eq_q.join(Equipment.lab).filter(Lab.name.ilike(f"%{l_kw}%"))
        target_equipments = eq_q.order_by(Equipment.id.asc()).all()
        if not target_equipments:
            raise BusinessException(code=404, message=f"未找到名称匹配「{e_kw}」的设备")
    else:
        target_labs = (
            db.query(Lab)
            .filter(or_(Lab.name.ilike(f"%{l_kw}%"), Lab.location.ilike(f"%{l_kw}%")))
            .order_by(Lab.id.asc())
            .all()
        )
        if not target_labs:
            # 去掉“实验室”后缀兜底匹配
            for suffix in ("实验室", "实训室", "机房"):
                if l_kw.endswith(suffix) and len(l_kw) > len(suffix):
                    core = l_kw[: -len(suffix)].strip()
                    target_labs = db.query(Lab).filter(Lab.name.ilike(f"%{core}%")).all()
                    break
        if not target_labs:
            raise BusinessException(code=404, message=f"未找到名称匹配「{l_kw}」的实验室")

    target_lab_ids = {l.id for l in target_labs}
    target_eq_ids = {e.id for e in target_equipments}

    res_query = (
        db.query(Reservation)
        .options(
            joinedload(Reservation.user),
            joinedload(Reservation.lab),
            joinedload(Reservation.equipment),
        )
        .filter(
            Reservation.status.in_([0, 1]),
            Reservation.date >= d_from,
            Reservation.date <= d_to,
        )
    )
    if target_eq_ids:
        res_query = res_query.filter(Reservation.equipment_id.in_(target_eq_ids))
    else:
        res_query = res_query.filter(Reservation.lab_id.in_(target_lab_ids))

    rows = res_query.order_by(
        Reservation.date.asc(), Reservation.start_time.asc(), Reservation.id.asc()
    ).all()
    # 过滤掉当天已结束的预约
    active_rows = [
        r for r in rows if not (r.date == today_str and r.end_time <= now_hhmm)
    ]

    affected: list[dict] = []
    for r in active_rows:
        alts: list[dict] = []
        if include_alternatives and r.date >= today_str:
            dur = max(30, min(480, _duration_minutes(r.start_time, r.end_time) or 60))
            res_type = "equipment" if r.equipment_id else "lab"
            eq_search = r.equipment.name if r.equipment else ""
            if eq_search and re.search(r"[#\-]?\d+$", eq_search):
                base = re.sub(r"\s*[#\-]?\d+$", "", eq_search).strip()
                if len(base) >= 2:
                    eq_search = base
            try:
                plan = reservation_planner.build_slot_plan(
                    db,
                    {
                        "resource_type": res_type,
                        "reservation_date": r.date,
                        "duration_minutes": dur,
                        "equipment_keyword": eq_search if res_type == "equipment" else "",
                        "min_capacity": r.lab.capacity if (res_type == "lab" and r.lab) else None,
                        "preferred_start_time": r.start_time,
                        "limit": 8,
                    },
                )
                for c in plan.get("recommendations", []):
                    # 排除被模拟关闭/维修的实验室或设备本身
                    if target_lab_ids and c["lab_id"] in target_lab_ids:
                        continue
                    if target_eq_ids and c.get("equipment_id") in target_eq_ids:
                        continue
                    alts.append(
                        {
                            "lab_id": c["lab_id"],
                            "lab_name": c["lab_name"],
                            "location": c["location"],
                            "capacity": c["capacity"],
                            "equipment_id": c.get("equipment_id"),
                            "equipment_name": c.get("equipment_name"),
                            "date": c["date"],
                            "start_time": c["start_time"],
                            "end_time": c["end_time"],
                            "match_reason": c["match_reason"],
                        }
                    )
                    if len(alts) >= 3:
                        break
            except BusinessException:
                pass

        affected.append(
            {
                "reservation_id": r.id,
                "user_name": r.user.name if r.user else "",
                "username": r.user.username if r.user else "",
                "lab_name": r.lab.name if r.lab else "",
                "equipment_name": r.equipment.name if r.equipment else None,
                "date": r.date,
                "start_time": r.start_time,
                "end_time": r.end_time,
                "status_name": STATUS_NAMES.get(r.status, "未知"),
                "alternatives": alts,
            }
        )

    target_desc = (
        [f"{e.lab.name if e.lab else ''}·{e.name}" for e in target_equipments]
        if target_equipments
        else [l.name for l in target_labs]
    )
    return {
        "focus": "impact_simulation",
        "simulated_targets": target_desc,
        "range": {"date_from": d_from, "date_to": d_to},
        "affected_count": len(affected),
        "affected_reservations": affected,
        "message": (
            f"模拟影响评估（只读，未修改任何数据）：若 {', '.join(target_desc)} 在 {d_from} 至 {d_to} 临时停用，"
            f"将影响 {len(affected)} 笔未结束有效预约。"
        ),
    }


def generate_scheduling_advice(db: Session, *, days: int = 30) -> dict:
    """结合利用率、高峰时段、维修设备和异常情况输出可落地的资源调度建议。"""
    lab_stat = analyze_lab_utilization(db, days=days)
    eq_stat = analyze_equipment_utilization(db, days=days)
    peak_stat = analyze_peak_hours(db, days=days)
    anom_stat = detect_reservation_anomalies(db, days=days)
    review_stat = analyze_pending_review_queue(db, limit=10)
    pending_coords = (
        db.query(CoordinationRequest).filter(CoordinationRequest.status == 0).count()
    )

    advice: list[dict] = []
    low_labs = [l for l in lab_stat["lowest_utilized"] if l["utilization_rate"] < 15.0]
    if low_labs:
        names = "、".join(f"{l['lab_name']}({l['utilization_rate']}%)" for l in low_labs)
        advice.append(
            {
                "category": "闲置资源盘活",
                "priority": "medium",
                "suggestion": f"近 {days} 天利用率偏低的开放实验室包括 {names}，建议合并开放时段、开放给跨院系预约或调整设备配置以提升使用率。",
            }
        )
    hot_labs = [l for l in lab_stat["highest_utilized"] if l["utilization_rate"] >= 60.0]
    if hot_labs:
        names = "、".join(f"{l['lab_name']}({l['utilization_rate']}%)" for l in hot_labs)
        advice.append(
            {
                "category": "热门资源扩容",
                "priority": "high",
                "suggestion": f"热门实验室 {names} 利用率较高，建议延长晚间/周末开放时间或引导分流至同位置低负载实验室。",
            }
        )
    if peak_stat["peak_hours"]:
        top_h = "、".join(h["hour"] for h in peak_stat["peak_hours"][:2])
        advice.append(
            {
                "category": "高峰错峰引导",
                "priority": "medium",
                "suggestion": f"预约高峰集中在 {top_h}，建议在高峰时段对热门 GPU/仪器设置更严格的连续时长审核，并鼓励错峰预约上午/晚间时段。",
            }
        )
    if eq_stat["maintenance_count"] > 0:
        eq_names = "、".join(
            f"{e['equipment_name']}({e['lab_name']})" for e in eq_stat["maintenance_equipment"][:3]
        )
        advice.append(
            {
                "category": "设备维保跟进",
                "priority": "high",
                "suggestion": f"当前有 {eq_stat['maintenance_count']} 台设备处于维修状态（{eq_names}），建议优先安排维修并核查相关受影响预约。",
            }
        )
    if anom_stat["summary"]["high_cancel_user_count"] > 0:
        advice.append(
            {
                "category": "取消行为治理",
                "priority": "medium",
                "suggestion": f"近 {days} 天检测到 {anom_stat['summary']['high_cancel_user_count']} 名高频预约后取消用户，建议设置提前取消提醒或引入取消频次预警规则。",
            }
        )
    if review_stat["high_risk_count"] > 0 or pending_coords > 0:
        advice.append(
            {
                "category": "审批与协调待办",
                "priority": "high",
                "suggestion": f"当前有 {review_stat['total_pending']} 笔待审核预约（高风险 {review_stat['high_risk_count']} 笔）及 {pending_coords} 条待处理资源协调申请，建议优先处理。",
            }
        )
    if not advice:
        advice.append(
            {
                "category": "运行平稳",
                "priority": "low",
                "suggestion": f"近 {days} 天实验室与设备负载整体均衡，无明显拥堵或异常积压，保持当前调度策略即可。",
            }
        )

    return {
        "focus": "scheduling_advice",
        "window_days": days,
        "advice": advice,
        "charts": lab_stat["charts"][:1],
    }


def generate_operations_report(
    db: Session,
    *,
    days: int = 30,
    date_from: str | None = None,
    date_to: str | None = None,
    period_label: str | None = None,
) -> dict:
    """自动生成实验室周报/月报/自定义周期运行分析报告与可视化图表。"""
    d_from, d_to, span = _date_window(days, date_from, date_to)
    label = period_label or (
        "周报" if span <= 7 else ("月报" if 28 <= span <= 31 else f"近 {span} 天运行报告")
    )

    all_rows = (
        db.query(Reservation)
        .filter(Reservation.date >= d_from, Reservation.date <= d_to)
        .all()
    )
    total = len(all_rows)
    by_status = Counter(r.status for r in all_rows)
    approved = by_status.get(1, 0)
    pending = by_status.get(0, 0)
    rejected = by_status.get(2, 0)
    cancelled = by_status.get(3, 0)
    reviewed = approved + rejected

    lab_stat = analyze_lab_utilization(db, date_from=d_from, date_to=d_to)
    eq_stat = analyze_equipment_utilization(db, date_from=d_from, date_to=d_to)
    peak_stat = analyze_peak_hours(db, date_from=d_from, date_to=d_to)
    anom_stat = detect_reservation_anomalies(db, date_from=d_from, date_to=d_to)
    review_stat = analyze_pending_review_queue(db, limit=10)
    advice_stat = generate_scheduling_advice(db, days=span)
    pending_coords = (
        db.query(CoordinationRequest).filter(CoordinationRequest.status == 0).count()
    )

    overview = {
        "period_label": label,
        "date_from": d_from,
        "date_to": d_to,
        "days": span,
        "total_reservations": total,
        "approved": approved,
        "pending": pending,
        "rejected": rejected,
        "cancelled": cancelled,
        "approval_rate": round(approved * 100 / reviewed, 1) if reviewed else None,
        "cancel_rate": round(cancelled * 100 / total, 1) if total else 0.0,
        "avg_open_lab_utilization": lab_stat["avg_open_utilization_rate"],
        "maintenance_equipment_count": eq_stat["maintenance_count"],
        "high_risk_pending_count": review_stat["high_risk_count"],
        "pending_coordination_count": pending_coords,
    }

    low_text = (
        "、".join(
            f"{l['lab_name']}（{l['utilization_rate']}%）"
            for l in lab_stat["lowest_utilized"]
        )
        or "无"
    )
    peak_text = (
        "、".join(f"{h['hour']}（{h['count']}次）" for h in peak_stat["peak_hours"])
        or "暂无明显高峰"
    )
    advice_lines = "\n".join(
        f"- **[{a['category']}]** {a['suggestion']}" for a in advice_stat["advice"]
    )
    md = (
        f"## 实验室运行情况分析{label}（{d_from} 至 {d_to}）\n\n"
        f"### 1. 核心运行指标\n"
        f"- 累计预约总数：**{total}** 笔（已通过 {approved} / 待审核 {pending} / 已拒绝 {rejected} / 已取消 {cancelled}）\n"
        f"- 整体取消率：**{overview['cancel_rate']}%**；开放实验室平均利用率：**{overview['avg_open_lab_utilization']}%**\n"
        f"- 当前待审核高风险申请：**{overview['high_risk_pending_count']}** 笔；维修中设备：**{overview['maintenance_equipment_count']}** 台；待处理协调单：**{pending_coords}** 条\n\n"
        f"### 2. 资源负载与高峰洞察\n"
        f"- 利用率最低的开放实验室：{low_text}\n"
        f"- 预约高峰时段：{peak_text}\n"
        f"- 异常检测：高频取消用户 {anom_stat['summary']['high_cancel_user_count']} 人，超长时段预约 {anom_stat['summary']['long_duration_count']} 笔\n\n"
        f"### 3. 资源优化与调度建议\n"
        f"{advice_lines}"
    )

    charts = []
    if lab_stat["charts"]:
        charts.append(lab_stat["charts"][0])
    if peak_stat["charts"]:
        charts.append(peak_stat["charts"][0])
    if eq_stat["charts"]:
        charts.append(eq_stat["charts"][0])

    return {
        "focus": "report",
        "overview": overview,
        "lowest_utilized_labs": lab_stat["lowest_utilized"],
        "highest_utilized_labs": lab_stat["highest_utilized"],
        "peak_hours": peak_stat["peak_hours"],
        "anomalies_summary": anom_stat["summary"],
        "advice": advice_stat["advice"],
        "markdown_report": md,
        "charts": charts,
    }


def _validate_readonly_sql(sql: str, *, max_rows: int = 50) -> str:
    """严格校验管理员只读 SQL：仅允许单条 SELECT、白名单业务表、禁止敏感列与写操作。"""
    cleaned = (sql or "").strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].strip()
    if not cleaned:
        raise BusinessException(code=400, message="SQL 查询语句不能为空")
    if ";" in cleaned:
        raise BusinessException(code=400, message="仅允许执行单条只读 SELECT 查询，禁止多语句")
    if "--" in cleaned or "/*" in cleaned or "*/" in cleaned:
        raise BusinessException(code=400, message="只读 SQL 查询不允许包含注释符")
    if not re.match(r"^(SELECT|WITH)\b", cleaned, re.I):
        raise BusinessException(code=400, message="仅允许执行只读 SELECT / WITH 查询")
    if _FORBIDDEN_SQL_KEYWORDS.search(cleaned):
        raise BusinessException(code=400, message="检测到非只读或受限 SQL 关键字，已拒绝执行")
    if _SENSITIVE_COLUMNS.search(cleaned):
        raise BusinessException(code=400, message="禁止查询用户密码等敏感字段")

    # 校验所有 FROM / JOIN 引用的表都在白名单内
    cte_names = {
        m.group(1).lower()
        for m in re.finditer(r"(?:WITH|,)\s+([a-zA-Z_][a-zA-Z0-9_]*)\s+AS\s*\(", cleaned, re.I)
    }
    referenced = [
        m.group(1).strip('`"[]').lower()
        for m in re.finditer(
            r"\b(?:FROM|JOIN)\s+([`\"\[\]a-zA-Z0-9_\.]+)", cleaned, re.I
        )
    ]
    if not referenced:
        raise BusinessException(code=400, message="SQL 查询必须指定允许访问的业务表")
    for raw_tbl in referenced:
        if raw_tbl.startswith("("):
            continue
        tbl = raw_tbl.split(".")[-1]
        if tbl in cte_names:
            continue
        if tbl not in ALLOWED_SQL_TABLES:
            raise BusinessException(
                code=403,
                message=f"表「{tbl}」不在管理员只读分析白名单内（允许：{', '.join(sorted(ALLOWED_SQL_TABLES))}）",
            )
        if tbl == "users" and re.search(r"SELECT\s+(?:DISTINCT\s+)?(?:[a-zA-Z0-9_]+\.)?\*", cleaned, re.I):
            raise BusinessException(
                code=400,
                message="查询 users 表时请显式指定非敏感列（如 id, username, name, role），禁止 SELECT *",
            )

    safe_max = max(1, min(int(max_rows), 50))
    limit_match = re.search(r"\bLIMIT\s+(\d+)\b", cleaned, re.I)
    if limit_match:
        if int(limit_match.group(1)) > safe_max:
            cleaned = re.sub(r"\bLIMIT\s+\d+\b", f"LIMIT {safe_max}", cleaned, flags=re.I)
    else:
        cleaned = f"{cleaned} LIMIT {safe_max}"
    return cleaned


def execute_admin_readonly_sql(
    db: Session,
    sql: str,
    *,
    purpose: str = "",
    max_rows: int = 50,
) -> dict:
    """执行受控只读 SQL 统计查询，返回脱敏结果集及自动生成的图表规格（如适用）。"""
    safe_sql = _validate_readonly_sql(sql, max_rows=max_rows)
    try:
        result = db.execute(text(safe_sql))
        columns = list(result.keys())
        raw_rows = result.fetchmany(max_rows)
    except Exception as exc:
        raise BusinessException(code=400, message=f"只读 SQL 执行失败：{exc}")

    rows: list[dict] = []
    for row in raw_rows:
        item = {}
        for col, val in zip(columns, row):
            if col.lower() == "password":
                continue
            if isinstance(val, (datetime, date)):
                item[col] = val.isoformat()
            else:
                item[col] = val
        rows.append(item)

    charts: list[dict] = []
    # 若结果恰好为两列（标签 + 数值）且 2~15 行，自动生成可视化柱状图规格
    if len(columns) == 2 and 2 <= len(rows) <= 15:
        c0, c1 = columns[0], columns[1]
        if all(isinstance(r.get(c1), (int, float)) for r in rows):
            charts.append(
                {
                    "type": "bar",
                    "title": (purpose or "").strip() or f"{c0} 统计分布",
                    "unit": "",
                    "items": [
                        {"label": str(r.get(c0)), "value": round(float(r[c1]), 2)}
                        for r in rows
                    ],
                }
            )

    return {
        "purpose": purpose,
        "sql": safe_sql,
        "columns": [c for c in columns if c.lower() != "password"],
        "row_count": len(rows),
        "rows": rows,
        "charts": charts,
    }
