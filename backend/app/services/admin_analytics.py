"""第六阶段 · 管理端智能决策、业务分析、What-if 影响模拟、自动报告与受控只读 SQL 服务。

安全与准确性原则：
- 严格只读：所有管理端分析工具绝不直接修改、审批或取消任何预约；
- 统一业务口径：有效占用统计与预约规则服务一致（status in (0, 1)，整间与设备分维度统计）；
- 受控 Text-to-SQL：强制单条 SELECT、表白名单、敏感列拦截、自动 LIMIT 上限。
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
import logging
import re
import time

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError as SqlglotParseError
from sqlalchemy import and_, create_engine, inspect as sa_inspect, or_, text
from sqlalchemy.orm import Session, joinedload, sessionmaker

from app.common.exception import BusinessException
from app.config import settings
from app.models.admin_audit import AdminSqlAuditLog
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

logger = logging.getLogger("uvicorn.error")

ALLOWED_SQL_TABLES = {
    "lab",
    "equipments",
    "reservations",
    "coordination_requests",
    "agent_watch_tasks",
    "users",
    "v_analytics_users",
    "v_analytics_reservations",
}

SENSITIVE_SQL_COLUMNS = {
    "password",
    "password_hash",
    "passwd",
    "secret",
    "jwt_secret",
    "api_key",
    "token",
}

FORBIDDEN_SQL_FUNCTIONS = {
    "SLEEP",
    "PG_SLEEP",
    "BENCHMARK",
    "LOAD_FILE",
    "LOAD_EXTENSION",
    "GET_LOCK",
    "RELEASE_LOCK",
    "IS_FREE_LOCK",
    "EXTRACTVALUE",
    "UPDATEXML",
    "USER",
    "CURRENT_USER",
    "SYSTEM_USER",
    "SESSION_USER",
    "VERSION",
    "DATABASE",
    "SCHEMA",
    "SQLITE_VERSION",
    "RANDOMBLOB",
    "ZEROBLOB",
}

_FORBIDDEN_SQL_KEYWORDS = re.compile(
    r"\b("
    r"INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|TRUNCATE|ATTACH|DETACH|"
    r"PRAGMA|GRANT|REVOKE|EXEC|EXECUTE|CALL|INTO|OUTFILE|DUMPFILE|LOAD_FILE|"
    r"SLEEP|BENCHMARK|HANDLER|LOCK|UNLOCK|SET|SHOW|USE|DESCRIBE|EXPLAIN"
    r")\b",
    re.I,
)

_SENSITIVE_COLUMNS = re.compile(r"\b(password|password_hash|passwd|secret|api_key)\b", re.I)

_readonly_engine_cache: tuple[str, object] | None = None


def _get_readonly_analytics_engine():
    """若配置了独立的 ANALYTICS_READONLY_DATABASE_URL，则按 URL 缓存独立只读连接池。"""
    global _readonly_engine_cache
    url = (settings.ANALYTICS_READONLY_DATABASE_URL or "").strip()
    if not url:
        return None
    if _readonly_engine_cache is not None and _readonly_engine_cache[0] == url:
        return _readonly_engine_cache[1]
    connect_args: dict = {}
    if url.startswith("mysql"):
        timeout_sec = max(1, int(round(settings.ANALYTICS_SQL_TIMEOUT_SECONDS or 3.0)))
        connect_args["read_timeout"] = timeout_sec
    eng = create_engine(url, pool_pre_ping=True, connect_args=connect_args)
    _readonly_engine_cache = (url, eng)
    return eng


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


def generate_scheduling_advice(
    db: Session,
    *,
    days: int = 30,
    date_from: str | None = None,
    date_to: str | None = None,
    lab_stat: dict | None = None,
    eq_stat: dict | None = None,
    peak_stat: dict | None = None,
    anom_stat: dict | None = None,
    review_stat: dict | None = None,
    pending_coords: int | None = None,
) -> dict:
    """结合利用率、高峰时段、维修设备和异常情况输出可落地的资源调度建议。

    支持显式 date_from/date_to 时间窗，并可复用报告/综合接口已计算好的统计结果，确保数据完全一致且避免重复查库。
    """
    d_from, d_to, span = _date_window(days, date_from, date_to)
    window_desc = f"{d_from} 至 {d_to}" if (date_from or date_to) else f"近 {span} 天"

    lab_stat = lab_stat or analyze_lab_utilization(db, days=span, date_from=d_from, date_to=d_to)
    eq_stat = eq_stat or analyze_equipment_utilization(db, days=span, date_from=d_from, date_to=d_to)
    peak_stat = peak_stat or analyze_peak_hours(db, days=span, date_from=d_from, date_to=d_to)
    anom_stat = anom_stat or detect_reservation_anomalies(db, days=span, date_from=d_from, date_to=d_to)
    review_stat = review_stat or analyze_pending_review_queue(db, limit=10)
    if pending_coords is None:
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
                "suggestion": f"{window_desc}利用率偏低的开放实验室包括 {names}，建议合并开放时段、开放给跨院系预约或调整设备配置以提升使用率。",
            }
        )
    hot_labs = [l for l in lab_stat["highest_utilized"] if l["utilization_rate"] >= 60.0]
    if hot_labs:
        names = "、".join(f"{l['lab_name']}({l['utilization_rate']}%)" for l in hot_labs)
        advice.append(
            {
                "category": "热门资源扩容",
                "priority": "high",
                "suggestion": f"{window_desc}热门实验室 {names} 利用率较高，建议延长晚间/周末开放时间或引导分流至同位置低负载实验室。",
            }
        )
    if peak_stat["peak_hours"]:
        top_h = "、".join(h["hour"] for h in peak_stat["peak_hours"][:2])
        advice.append(
            {
                "category": "高峰错峰引导",
                "priority": "medium",
                "suggestion": f"{window_desc}预约高峰集中在 {top_h}，建议在高峰时段对热门 GPU/仪器设置更严格的连续时长审核，并鼓励错峰预约上午/晚间时段。",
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
                "suggestion": f"{window_desc}检测到 {anom_stat['summary']['high_cancel_user_count']} 名高频预约后取消用户，建议设置提前取消提醒或引入取消频次预警规则。",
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
                "suggestion": f"{window_desc}实验室与设备负载整体均衡，无明显拥堵或异常积压，保持当前调度策略即可。",
            }
        )

    return {
        "focus": "scheduling_advice",
        "window_days": span,
        "range": {"date_from": d_from, "date_to": d_to, "days": span},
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

    lab_stat = analyze_lab_utilization(db, days=span, date_from=d_from, date_to=d_to)
    eq_stat = analyze_equipment_utilization(db, days=span, date_from=d_from, date_to=d_to)
    peak_stat = analyze_peak_hours(db, days=span, date_from=d_from, date_to=d_to)
    anom_stat = detect_reservation_anomalies(db, days=span, date_from=d_from, date_to=d_to)
    review_stat = analyze_pending_review_queue(db, limit=10)
    pending_coords = (
        db.query(CoordinationRequest).filter(CoordinationRequest.status == 0).count()
    )
    # 共享同一时间窗与同一份统计快照，确保报告数字、图表与调度建议 100% 一致
    advice_stat = generate_scheduling_advice(
        db,
        days=span,
        date_from=d_from,
        date_to=d_to,
        lab_stat=lab_stat,
        eq_stat=eq_stat,
        peak_stat=peak_stat,
        anom_stat=anom_stat,
        review_stat=review_stat,
        pending_coords=pending_coords,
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


_FORBIDDEN_AST_TYPES = tuple(
    t
    for t in (
        getattr(exp, "Insert", None),
        getattr(exp, "Update", None),
        getattr(exp, "Delete", None),
        getattr(exp, "Drop", None),
        getattr(exp, "Alter", None),
        getattr(exp, "Create", None),
        getattr(exp, "Merge", None),
        getattr(exp, "Command", None),
        getattr(exp, "Pragma", None),
        getattr(exp, "Set", None),
        getattr(exp, "Grant", None),
        getattr(exp, "Revoke", None),
        getattr(exp, "Transaction", None),
        getattr(exp, "Commit", None),
        getattr(exp, "Rollback", None),
        getattr(exp, "Into", None),
        getattr(exp, "Lock", None),
        getattr(exp, "LoadData", None),
        getattr(exp, "Attach", None),
        getattr(exp, "Detach", None),
        getattr(exp, "Describe", None),
        getattr(exp, "Show", None),
        getattr(exp, "Use", None),
        getattr(exp, "Explain", None),
    )
    if t is not None
)


def _validate_readonly_sql(sql: str, *, max_rows: int = 50) -> str:
    """基于 sqlglot AST 语义解析的管理员只读 SQL 强校验：
    1. 严格单条 SELECT / UNION 查询，拒绝注释、多语句与任意 DML/DDL/管理命令节点；
    2. 遍历整棵 AST（含 CTE、子查询、JOIN、UNION）校验所有引用表在白名单内，禁止跨库/系统 schema 限定；
    3. 拦截敏感字段（password 等）与危险/探针/耗时函数（SLEEP/BENCHMARK/LOAD_FILE/VERSION 等）；
    4. 引用 users 表时禁止非 COUNT(*) 的 SELECT * / u.*；
    5. 在 AST 层强制注入或钳制 LIMIT <= safe_max。
    """
    cleaned = (sql or "").strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].strip()
    if not cleaned:
        raise BusinessException(code=400, message="SQL 查询语句不能为空")
    if ";" in cleaned:
        raise BusinessException(code=400, message="仅允许执行单条只读 SELECT 查询，禁止多语句")
    if "--" in cleaned or "/*" in cleaned or "*/" in cleaned:
        raise BusinessException(code=400, message="只读 SQL 查询不允许包含注释符")

    try:
        parsed_list = [node for node in sqlglot.parse(cleaned, read="mysql") if node is not None]
    except SqlglotParseError as exc:
        raise BusinessException(code=400, message=f"SQL 语法解析失败，已拒绝执行：{exc}")

    if len(parsed_list) != 1:
        raise BusinessException(code=400, message="仅允许执行单条只读 SELECT 查询，禁止多语句")

    ast = parsed_list[0]
    if not isinstance(ast, (exp.Select, exp.Union)):
        raise BusinessException(code=400, message="仅允许执行只读 SELECT / WITH 查询")

    # 收集 CTE 名称，避免将合法 CTE 别名误判为未授权物理表
    cte_names: set[str] = set()
    for cte in ast.find_all(exp.CTE):
        alias_name = (cte.alias_or_name or "").strip().lower()
        if alias_name:
            cte_names.add(alias_name)

    # 遍历整棵 AST 节点进行结构化语义审查
    referenced_tables: set[str] = set()
    for node in ast.walk():
        if _FORBIDDEN_AST_TYPES and isinstance(node, _FORBIDDEN_AST_TYPES):
            raise BusinessException(code=400, message="检测到非只读或受限 SQL 语法节点，已拒绝执行")

        if isinstance(node, exp.Table):
            if (node.db or "").strip() or (node.catalog or "").strip():
                raise BusinessException(
                    code=403,
                    message="只读统计查询禁止指定数据库/系统 Schema 前缀（如 information_schema / mysql）",
                )
            tbl = (node.name or "").strip().lower()
            if not tbl:
                continue
            if tbl in cte_names:
                continue
            if tbl not in ALLOWED_SQL_TABLES:
                raise BusinessException(
                    code=403,
                    message=f"表「{tbl}」不在管理员只读分析白名单内（允许：{', '.join(sorted(ALLOWED_SQL_TABLES))}）",
                )
            referenced_tables.add(tbl)

        elif isinstance(node, exp.Column):
            col_name = (node.name or "").strip().lower()
            if col_name in SENSITIVE_SQL_COLUMNS:
                raise BusinessException(code=400, message="禁止查询用户密码等敏感字段")

        elif isinstance(node, exp.Identifier):
            ident = (node.name or "").strip().lower()
            if ident in SENSITIVE_SQL_COLUMNS:
                raise BusinessException(code=400, message="禁止查询用户密码等敏感字段")

        elif isinstance(node, exp.Anonymous):
            fn = (node.name or "").strip().upper()
            if fn in FORBIDDEN_SQL_FUNCTIONS:
                raise BusinessException(code=400, message=f"只读统计查询禁止调用受限函数：{fn}")

        elif isinstance(node, exp.Func):
            fn = (node.sql_name() or "").strip().upper()
            if fn in FORBIDDEN_SQL_FUNCTIONS:
                raise BusinessException(code=400, message=f"只读统计查询禁止调用受限函数：{fn}")

    if not referenced_tables:
        raise BusinessException(code=400, message="SQL 查询必须指定允许访问的业务表或分析视图")

    # 若引用了原始 users 表，则禁止任何非 COUNT(*) 的通配符展开（SELECT * / u.*）
    if "users" in referenced_tables:
        for star in ast.find_all(exp.Star):
            if not isinstance(star.parent, exp.Count):
                raise BusinessException(
                    code=400,
                    message="查询 users 表时请显式指定非敏感列（或改查脱敏视图 v_analytics_users），禁止 SELECT *",
                )

    # 双保险：兜底检查正则关键字，防止方言特有写法漏网
    if _FORBIDDEN_SQL_KEYWORDS.search(cleaned):
        raise BusinessException(code=400, message="检测到非只读或受限 SQL 关键字，已拒绝执行")

    safe_max = max(1, min(int(max_rows), 50))
    existing_limit = ast.args.get("limit")
    need_rewrite_limit = True
    if existing_limit is not None and isinstance(existing_limit.expression, exp.Literal):
        try:
            if existing_limit.expression.is_int and 1 <= int(existing_limit.expression.this) <= safe_max:
                need_rewrite_limit = False
        except (TypeError, ValueError):
            need_rewrite_limit = True

    if need_rewrite_limit:
        ast = ast.limit(safe_max)

    return ast.sql()


def _record_sql_audit(
    bind,
    *,
    user_id: int | None,
    purpose: str,
    raw_sql: str,
    normalized_sql: str | None,
    status: str,
    row_count: int = 0,
    duration_ms: float = 0.0,
    datasource: str = "app_session_ro",
    error_message: str | None = None,
) -> None:
    """在独立会话中持久化管理端 SQL 审计记录（即使查询被拦截或报错也会留痕）。"""
    if bind is None:
        return
    try:
        if not sa_inspect(bind).has_table("admin_sql_audit_logs"):
            return
        AuditSession = sessionmaker(bind=bind, autocommit=False, autoflush=False)
        with AuditSession() as audit_db:
            audit_db.add(
                AdminSqlAuditLog(
                    user_id=user_id,
                    purpose=(purpose or "").strip()[:200],
                    raw_sql=raw_sql or "",
                    normalized_sql=normalized_sql,
                    status=status,
                    row_count=int(row_count),
                    duration_ms=round(float(duration_ms), 2),
                    datasource=datasource,
                    error_message=(error_message or "")[:500] or None,
                )
            )
            audit_db.commit()
    except Exception:
        logger.exception("写入管理端 SQL 审计日志失败（已忽略，不影响主流程）")


def list_sql_audit_logs(
    db: Session,
    *,
    status: str | None = None,
    user_id: int | None = None,
    limit: int = 50,
) -> dict:
    """查询管理端受控 SQL 审计日志（仅限管理员访问）。"""
    q = db.query(AdminSqlAuditLog)
    if status:
        q = q.filter(AdminSqlAuditLog.status == status.strip())
    if user_id is not None:
        q = q.filter(AdminSqlAuditLog.user_id == int(user_id))
    total = q.count()
    rows = (
        q.order_by(AdminSqlAuditLog.id.desc())
        .limit(max(1, min(int(limit), 100)))
        .all()
    )
    return {
        "total": total,
        "list": [
            {
                "id": r.id,
                "userId": r.user_id,
                "purpose": r.purpose,
                "rawSql": r.raw_sql,
                "normalizedSql": r.normalized_sql,
                "status": r.status,
                "rowCount": r.row_count,
                "durationMs": r.duration_ms,
                "datasource": r.datasource,
                "errorMessage": r.error_message,
                "createTime": r.create_time.isoformat(timespec="seconds") if r.create_time else None,
            }
            for r in rows
        ],
    }


def _execute_sql_with_timeout(
    db: Session, safe_sql: str, *, safe_max: int, timeout_seconds: float
) -> tuple[list[str], list, str]:
    """在只读保护与超时约束下执行已通过 AST 校验的 SQL，并在服务端强制限制返回行数。"""
    ro_engine = _get_readonly_analytics_engine()
    if ro_engine is not None:
        datasource = "readonly_pool"
        with ro_engine.connect() as conn:
            result = conn.execute(text(safe_sql))
            columns = list(result.keys())
            raw_rows = result.fetchmany(safe_max)
            return columns, raw_rows, datasource

    datasource = "app_session_ro"
    dialect = db.bind.dialect.name if db.bind is not None else ""
    if dialect == "sqlite":
        # SQLite：在连接层安装进度回调实现硬超时保护，避免大笛卡尔积拖死服务
        raw_conn = db.connection().connection
        dbapi_conn = getattr(raw_conn, "driver_connection", raw_conn)
        deadline = time.monotonic() + max(0.2, float(timeout_seconds))

        def _timeout_guard():
            return 1 if time.monotonic() > deadline else 0

        if hasattr(dbapi_conn, "set_progress_handler"):
            dbapi_conn.set_progress_handler(_timeout_guard, 1000)
        try:
            result = db.execute(text(safe_sql))
            columns = list(result.keys())
            raw_rows = result.fetchmany(safe_max)
            return columns, raw_rows, datasource
        finally:
            if hasattr(dbapi_conn, "set_progress_handler"):
                dbapi_conn.set_progress_handler(None, 0)

    if dialect == "mysql":
        ms = max(500, int(round(float(timeout_seconds) * 1000)))
        sql_to_run = re.sub(r"^\s*SELECT\b", f"SELECT /*+ MAX_EXECUTION_TIME({ms}) */", safe_sql, count=1, flags=re.I)
        result = db.execute(text(sql_to_run))
        columns = list(result.keys())
        raw_rows = result.fetchmany(safe_max)
        return columns, raw_rows, datasource

    result = db.execute(text(safe_sql))
    columns = list(result.keys())
    raw_rows = result.fetchmany(safe_max)
    return columns, raw_rows, datasource


def execute_admin_readonly_sql(
    db: Session,
    sql: str,
    *,
    purpose: str = "",
    max_rows: int = 50,
    operator_user_id: int | None = None,
) -> dict:
    """执行受控只读 SQL 统计查询：AST 校验 + 只读超时执行 + 脱敏行数截断 + 全量审计留痕。"""
    t0 = time.monotonic()
    safe_max = max(1, min(int(max_rows), 50))
    timeout_sec = max(0.5, float(settings.ANALYTICS_SQL_TIMEOUT_SECONDS or 3.0))
    datasource = "readonly_pool" if (settings.ANALYTICS_READONLY_DATABASE_URL or "").strip() else "app_session_ro"
    audit_bind = db.get_bind()

    try:
        safe_sql = _validate_readonly_sql(sql, max_rows=safe_max)
    except BusinessException as err:
        _record_sql_audit(
            audit_bind,
            user_id=operator_user_id,
            purpose=purpose,
            raw_sql=sql,
            normalized_sql=None,
            status="blocked",
            row_count=0,
            duration_ms=(time.monotonic() - t0) * 1000.0,
            datasource=datasource,
            error_message=err.message,
        )
        raise

    try:
        columns, raw_rows, datasource = _execute_sql_with_timeout(
            db, safe_sql, safe_max=safe_max, timeout_seconds=timeout_sec
        )
    except Exception as exc:
        err_msg = f"只读 SQL 执行失败：{exc}"
        _record_sql_audit(
            audit_bind,
            user_id=operator_user_id,
            purpose=purpose,
            raw_sql=sql,
            normalized_sql=safe_sql,
            status="error",
            row_count=0,
            duration_ms=(time.monotonic() - t0) * 1000.0,
            datasource=datasource,
            error_message=err_msg,
        )
        raise BusinessException(code=400, message=err_msg)

    rows: list[dict] = []
    for row in raw_rows:
        item = {}
        for col, val in zip(columns, row):
            if col.lower() in SENSITIVE_SQL_COLUMNS:
                continue
            if isinstance(val, (datetime, date)):
                item[col] = val.isoformat()
            else:
                item[col] = val
        rows.append(item)

    safe_columns = [c for c in columns if c.lower() not in SENSITIVE_SQL_COLUMNS]
    charts: list[dict] = []
    # 若结果恰好为两列（标签 + 数值）且 2~15 行，自动生成可视化柱状图规格
    if len(safe_columns) == 2 and 2 <= len(rows) <= 15:
        c0, c1 = safe_columns[0], safe_columns[1]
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

    duration_ms = round((time.monotonic() - t0) * 1000.0, 2)
    _record_sql_audit(
        audit_bind,
        user_id=operator_user_id,
        purpose=purpose,
        raw_sql=sql,
        normalized_sql=safe_sql,
        status="success",
        row_count=len(rows),
        duration_ms=duration_ms,
        datasource=datasource,
    )

    return {
        "purpose": purpose,
        "sql": safe_sql,
        "columns": safe_columns,
        "row_count": len(rows),
        "duration_ms": duration_ms,
        "datasource": datasource,
        "rows": rows,
        "charts": charts,
    }
