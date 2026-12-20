"""智能预约规划服务：基于约束求解与区间求补的确定性槽位/资源推荐引擎。

设计原则（Neuro-Symbolic / Tool-Offloaded Planning）：
- 大模型负责理解自然语言意图并提取结构化约束（资源类型、日期、时长、人数、时间窗口、期望起点）；
- 本模块负责在数据库上执行零幻觉的精确区间求补、冲突隔离检查、容量过滤与多目标可解释排序；
- 每条推荐结果严格满足与 `validate_reservation_rules` 一致的硬约束。
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Literal
from uuid import uuid4

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.common.exception import BusinessException
from app.models.equipment import Equipment
from app.models.lab import Lab
from app.models.reservation import Reservation
from app.utils.time_utils import now_china


def _to_minutes(t: time) -> int:
    return t.hour * 60 + t.minute


def _from_minutes(total_minutes: int) -> str:
    h, m = divmod(total_minutes, 60)
    return f"{h:02d}:{m:02d}"


def _parse_hhmm(value: str, field_name: str) -> int:
    try:
        parsed = datetime.strptime(value.strip(), "%H:%M").time()
    except ValueError:
        raise BusinessException(
            code=400, message=f"{field_name}格式错误，请使用 HH:mm"
        )
    return _to_minutes(parsed)


def _ceil_to_step(minutes: int, step: int = 30) -> int:
    remainder = minutes % step
    if remainder == 0:
        return minutes
    return minutes + (step - remainder)


def _merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda x: (x[0], x[1]))
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def _subtract_intervals(
    window_start: int,
    window_end: int,
    booked: list[tuple[int, int]],
) -> list[tuple[int, int]]:
    """在 [window_start, window_end] 中扣减所有占用区间，返回精确连续空闲区间列表。"""
    if window_end <= window_start:
        return []

    clipped = []
    for b_start, b_end in booked:
        s = max(b_start, window_start)
        e = min(b_end, window_end)
        if e > s:
            clipped.append((s, e))

    merged = _merge_intervals(clipped)
    free: list[tuple[int, int]] = []
    cursor = window_start
    for b_start, b_end in merged:
        if b_start > cursor:
            free.append((cursor, b_start))
        cursor = max(cursor, b_end)
    if cursor < window_end:
        free.append((cursor, window_end))
    return free


def _extract_candidate_slots(
    free_windows: list[tuple[int, int]],
    duration_minutes: int,
    preferred_start: int | None,
    max_per_resource: int = 2,
) -> list[tuple[int, int, tuple[int, int], int]]:
    """从空闲区间中提取具体起止时段，返回 (start_min, end_min, free_window, shift_min)。"""
    raw_slots: list[tuple[int, int, tuple[int, int], int]] = []

    for fw_start, fw_end in free_windows:
        if fw_end - fw_start < duration_minutes:
            continue

        if preferred_start is not None:
            pref_end = preferred_start + duration_minutes
            if fw_start <= preferred_start and pref_end <= fw_end:
                # 精确命中期望时段
                raw_slots.append((preferred_start, pref_end, (fw_start, fw_end), 0))
            elif preferred_start < fw_start:
                # 期望时段在该空闲窗之前：取紧贴空闲左端（首尾相接顺延）
                s = fw_start
                raw_slots.append(
                    (s, s + duration_minutes, (fw_start, fw_end), abs(s - preferred_start))
                )
            else:
                # 期望时段在该空闲窗之后：取紧贴空闲右端（提前至刚好不冲突）
                s = fw_end - duration_minutes
                raw_slots.append(
                    (s, s + duration_minutes, (fw_start, fw_end), abs(s - preferred_start))
                )
        else:
            # 未指定具体起点：优先取空闲窗起始点（尽量吸附半点）
            aligned = _ceil_to_step(fw_start, 30)
            s = aligned if aligned + duration_minutes <= fw_end else fw_start
            raw_slots.append((s, s + duration_minutes, (fw_start, fw_end), 0))

    raw_slots.sort(key=lambda item: (item[3], item[0]))
    return raw_slots[:max_per_resource]


def _query_open_labs(
    db: Session,
    lab_keyword: str,
    min_capacity: int | None,
) -> list[Lab]:
    base_query = db.query(Lab).filter(Lab.status == 1)
    if min_capacity is not None:
        base_query = base_query.filter(Lab.capacity >= min_capacity)

    kw = lab_keyword.strip()

    def _run(term: str) -> list[Lab]:
        q = base_query
        if term:
            q = q.filter(
                or_(Lab.name.ilike(f"%{term}%"), Lab.location.ilike(f"%{term}%"))
            )
        return q.order_by(Lab.id.asc()).all()

    labs = _run(kw)
    if not labs and kw:
        for suffix in ("实验室", "实训室", "机房"):
            if kw.endswith(suffix) and len(kw) > len(suffix):
                labs = _run(kw[: -len(suffix)].strip())
                break
    return labs


def _day_slots(
    db: Session,
    *,
    resource_type: Literal["lab", "equipment", "bundle"],
    reservation_date: str,
    duration_minutes: int = 120,
    lab_keyword: str = "",
    equipment_keyword: str = "",
    min_capacity: int | None = None,
    earliest_start: str | None = None,
    latest_end: str | None = None,
    preferred_start_time: str | None = None,
    limit: int | None = 5,
    shared_dates: list[str] | None = None,
    original: dict | None = None,
    preferred_location: str = "",
    exclude_reservation_id: int | None = None,
) -> dict:
    """规划满足多重约束的最佳可用预约方案，按偏移最小/不拥挤/容量贴合度排序。"""
    # 1. 基础参数校验
    try:
        target_day = datetime.strptime(reservation_date.strip(), "%Y-%m-%d").date()
    except ValueError:
        raise BusinessException(code=400, message="日期格式错误，请使用 YYYY-MM-DD")

    now_dt = now_china()
    if target_day < now_dt.date():
        raise BusinessException(code=400, message="预约日期不能早于今天")

    if duration_minutes < 30 or duration_minutes > 480:
        raise BusinessException(
            code=400, message="单次规划时长需在 30 分钟到 480 分钟（8 小时）之间"
        )

    if min_capacity is not None and min_capacity < 1:
        raise BusinessException(code=400, message="最小容纳人数必须大于等于 1")

    safe_limit = None if limit is None else max(1, min(int(limit), 8))

    earliest_min = (
        _parse_hhmm(earliest_start, "最早开始时间")
        if earliest_start and earliest_start.strip()
        else None
    )
    latest_min = (
        _parse_hhmm(latest_end, "最晚结束时间")
        if latest_end and latest_end.strip()
        else None
    )
    if earliest_min is not None and latest_min is not None and latest_min <= earliest_min:
        raise BusinessException(code=400, message="最晚结束时间必须晚于最早开始时间")

    preferred_min = (
        _parse_hhmm(preferred_start_time, "期望开始时间")
        if preferred_start_time and preferred_start_time.strip()
        else None
    )

    if original:
        preferred_min = _parse_hhmm(original["start_time"], "原方案起点")
    norm_date = target_day.strftime("%Y-%m-%d")
    # 同一资源每天同一时段可用，等价于从窗口中扣除这些日期的占用并集。
    dates = shared_dates or [norm_date]

    # 若是当天，任何推荐开始时间必须严格晚于当前北京时间：
    # 优先推荐 15 分钟整刻度；若用户指定了分钟级窗口或整刻度下无解，则自动回退到分钟级精确可行解
    today_exact_start: int | None = None
    today_aligned_start: int | None = None
    if target_day == now_dt.date():
        next_minute_dt = now_dt + timedelta(minutes=1)
        if next_minute_dt.date() > target_day:
            return {
                "resource_type": resource_type,
                "date": norm_date,
                "duration_minutes": duration_minutes,
                "total_candidates": 0,
                "recommendations": [],
                "message": "今天已无可预约的剩余时段，建议改查明天或之后日期。",
            }
        today_exact_start = _to_minutes(next_minute_dt.time())
        today_aligned_start = _ceil_to_step(today_exact_start, 15)

    # 2. 批量查询候选资源（零 N+1）
    labs = _query_open_labs(db, lab_keyword, min_capacity)
    if not labs:
        return {
            "resource_type": resource_type,
            "date": norm_date,
            "duration_minutes": duration_minutes,
            "total_candidates": 0,
            "recommendations": [],
            "message": "未找到满足条件的开放实验室（请检查实验室名称、开放状态或人数要求）。",
        }

    lab_map = {lab.id: lab for lab in labs}
    lab_ids = list(lab_map.keys())

    # 3. 按模式准备资源列表与占用映射（严格隔离实验室预约与设备预约；设备按 equipment_id 维度归集，不受调动影响）
    resources: list[tuple[Lab, Equipment | None]] = []
    booked_map: dict[tuple[str, int], list[tuple[int, int]]] = {}

    if resource_type in ("lab", "bundle"):
        resources = [(lab, None) for lab in labs]
        res_query = (
            db.query(Reservation)
            .filter(
                Reservation.lab_id.in_(lab_ids),
                Reservation.equipment_id.is_(None),
                Reservation.date.in_(dates),
                Reservation.status.in_([0, 1]),
            )
        )
        if exclude_reservation_id is not None:
            res_query = res_query.filter(Reservation.id != exclude_reservation_id)
        res_rows = res_query.all()
        for r in res_rows:
            try:
                s_min = _parse_hhmm(r.start_time, "占用开始时间")
                e_min = _parse_hhmm(r.end_time, "占用结束时间")
            except BusinessException:
                continue
            booked_map.setdefault(("lab", r.lab_id), []).append((s_min, e_min))
    if resource_type in ("equipment", "bundle"):
        eq_query = db.query(Equipment).filter(
            Equipment.lab_id.in_(lab_ids),
            Equipment.status == 1,
            Equipment.quantity >= 1,
        )
        eq_kw = equipment_keyword.strip()
        if eq_kw:
            eq_query = eq_query.filter(Equipment.name.ilike(f"%{eq_kw}%"))
        equipments = eq_query.order_by(Equipment.lab_id.asc(), Equipment.id.asc()).all()
        if not equipments:
            return {
                "resource_type": resource_type,
                "date": norm_date,
                "duration_minutes": duration_minutes,
                "total_candidates": 0,
                "recommendations": [],
                "message": "未找到状态正常且可预约的匹配设备（可能正在维修或名称不匹配）。",
            }
        resources = [(lab_map[eq.lab_id], eq) for eq in equipments]
        eq_ids = [eq.id for eq in equipments]
        res_query = (
            db.query(Reservation)
            .filter(
                Reservation.equipment_id.in_(eq_ids),
                Reservation.date.in_(dates),
                Reservation.status.in_([0, 1]),
            )
        )
        if exclude_reservation_id is not None:
            res_query = res_query.filter(Reservation.id != exclude_reservation_id)
        res_rows = res_query.all()
        for r in res_rows:
            try:
                s_min = _parse_hhmm(r.start_time, "占用开始时间")
                e_min = _parse_hhmm(r.end_time, "占用结束时间")
            except BusinessException:
                continue
            booked_map.setdefault(("equipment", r.equipment_id), []).append((s_min, e_min))

    # 4. 对每个候选资源执行精确区间求补与候选时段提取
    scored_candidates: list[tuple[tuple, dict]] = []
    # 当只指定了单一资源且有期望时间时，允许同资源最多返回 2 个备选（如前后各一个）；多资源时每资源取最优 1 个保证多样性
    max_per_res = 2 if len(resources) <= 2 else 1

    for lab, eq in resources:
        try:
            open_min = _parse_hhmm(lab.open_time or "08:00", "开放时间")
            close_min = _parse_hhmm(lab.close_time or "22:00", "关闭时间")
        except BusinessException:
            continue

        base_win_start = open_min
        win_end = close_min
        if earliest_min is not None:
            base_win_start = max(base_win_start, earliest_min)
        if latest_min is not None:
            win_end = min(win_end, latest_min)

        key = ("equipment", eq.id) if eq is not None else ("lab", lab.id)
        booked = booked_map.get(key, [])
        if resource_type == "bundle":
            booked = booked + booked_map.get(("lab", lab.id), [])

        # 当天优先按 15 分钟对齐刻度查找；若用户期望在对齐刻度之前或对齐后无可用方案，则自动回退至分钟级精确可行时段
        candidate_starts: list[int] = []
        if today_exact_start is not None and today_aligned_start is not None:
            if preferred_min is not None and preferred_min < today_aligned_start:
                candidate_starts.append(max(base_win_start, today_exact_start))
            else:
                aligned_start = max(base_win_start, today_aligned_start)
                exact_start = max(base_win_start, today_exact_start)
                candidate_starts.append(aligned_start)
                if exact_start < aligned_start:
                    candidate_starts.append(exact_start)
        else:
            candidate_starts.append(base_win_start)

        slots: list[tuple[int, int, tuple[int, int], int]] = []
        for try_start in candidate_starts:
            if win_end - try_start < duration_minutes:
                continue
            free_windows = _subtract_intervals(try_start, win_end, booked)
            if not free_windows:
                continue
            slots = _extract_candidate_slots(
                free_windows=free_windows,
                duration_minutes=duration_minutes,
                preferred_start=preferred_min,
                max_per_resource=max_per_res,
            )
            if slots:
                break

        if not slots:
            continue

        booking_count = len(booked)
        cap_waste = (lab.capacity - min_capacity) if min_capacity is not None else 0

        for start_min, end_min, fw, shift_min in slots:
            exact_match = preferred_min is not None and shift_min == 0
            reasons: list[str] = []
            if preferred_min is not None:
                if exact_match:
                    reasons.append("精确命中期望时段")
                elif start_min > preferred_min:
                    reasons.append(f"较期望时间顺延 {shift_min} 分钟")
                else:
                    reasons.append(f"较期望时间提前 {shift_min} 分钟")
            if min_capacity is not None:
                reasons.append(f"容纳 {lab.capacity} 人（满足 ≥{min_capacity} 人需求）")
            location_hit = preferred_location.casefold() in (lab.location or "").casefold()
            if preferred_location:
                reasons.append("符合期望位置" if location_hit else "位置与偏好不同")
            if resource_type == "bundle":
                reasons.append("整间实验室和设备同时可用")
            span = "这些日期" if shared_dates else "当天"
            reasons.append(f"{span}已有 {booking_count} 条占用，本时段空闲" if booking_count else f"{span}暂无其他占用")

            # 多目标排序键：偏移最小 -> 容量最贴合（指定人数时）-> 当天更不拥挤 -> 开始更早 -> ID 稳定
            changed = bool(original and (
                original["lab_id"] != lab.id or original.get("equipment_id") != (eq.id if eq else None)
                or original["start_time"] != _from_minutes(start_min)))
            sort_key = (
                int(changed), shift_min,
                int(not location_hit),
                cap_waste if min_capacity is not None else 0,
                booking_count,
                start_min,
                lab.id,
                eq.id if eq is not None else 0,
            )

            item = {
                "lab_id": lab.id,
                "lab_name": lab.name.strip(),
                "location": lab.location,
                "capacity": lab.capacity,
                "open_time": lab.open_time,
                "close_time": lab.close_time,
                "equipment_id": eq.id if eq is not None else None,
                "equipment_name": eq.name if eq is not None else None,
                "equipment_spec": eq.spec if eq is not None else None,
                "date": norm_date,
                "start_time": _from_minutes(start_min),
                "end_time": _from_minutes(end_min),
                "free_window": f"{_from_minutes(fw[0])}-{_from_minutes(fw[1])}",
                "exact_match": exact_match,
                "time_shift_minutes": shift_min,
                "score": sort_key,
                "min_capacity": min_capacity,
                "match_reason": "；".join(reasons),
            }
            scored_candidates.append((sort_key, item))

    scored_candidates.sort(key=lambda pair: pair[0])
    top_items = []
    for idx, (_, item) in enumerate(scored_candidates[:safe_limit], start=1):
        if limit is not None:
            item.pop("score")
        item["rank"] = idx
        top_items.append(item)

    if not top_items:
        return {
            "resource_type": resource_type,
            "date": norm_date,
            "duration_minutes": duration_minutes,
            "total_candidates": 0,
            "recommendations": [],
            "message": "所选日期和时间窗口内暂无满足连续时长的空闲方案，建议调整时间范围、缩短时长或更换日期。",
        }

    return {
        "resource_type": resource_type,
        "date": norm_date,
        "duration_minutes": duration_minutes,
        "total_candidates": len(scored_candidates),
        "recommendations": top_items,
        "message": f"共找到 {len(scored_candidates)} 个可用方案，已按匹配度精选前 {len(top_items)} 个。",
    }


MAX_PLAN_DAYS = 7


def _group_score(items):
    # 恢复时先最小化变化的场次数，再比较整组时间偏差、位置、容量、拥挤度和开始时间。
    totals = tuple(sum(i["score"][k] for i in items) for k in range(6))
    return totals + (tuple((i["date"], i["lab_id"], i["equipment_id"] or 0,
                            i["start_time"]) for i in items),)


def _combine_days(daily, same_resource, limit):
    """固定资源按主键求交集。允许换场时保留最好的 k 个前缀，不展开完整笛卡尔积。"""
    if same_resource:
        by_day = []
        for options in daily:
            best = {}
            for item in options:
                best.setdefault((item["lab_id"], item["equipment_id"]), item)
            by_day.append(best)
        keys = set.intersection(*(set(mapping) for mapping in by_day))
        return [[mapping[key] for mapping in by_day] for key in keys]
    groups = [[]]
    for options in daily:
        groups = sorted((g + [item] for g in groups for item in options[:limit]),
                        key=_group_score)[:limit]
    return groups


def plan_reservation_slots(
    db: Session, *, resource_type: Literal["lab", "equipment", "bundle"],
    reservation_date: str | None = None, reservation_dates: list[str] | None = None,
    date_mode: Literal["any", "all"] = "any", same_resource: bool = True,
    same_time: bool = False, day_starts: dict[str, str] | None = None, duration_minutes: int = 120, lab_keyword: str = "",
    equipment_keyword: str = "", min_capacity: int | None = None,
    earliest_start: str | None = None, latest_end: str | None = None,
    preferred_start_time: str | None = None, preferred_location: str = "", limit: int = 5,
    reference: dict[str, dict] | None = None,
    exclude_reservation_id: int | None = None,
) -> dict:
    """统一规划入口。any 表示不同日期的独立备选，all 表示一组必须全部满足的场次。"""
    if resource_type not in ("lab", "equipment", "bundle") or date_mode not in ("any", "all"):
        raise BusinessException(code=400, message="请明确预约资源类型和日期选择方式。")
    if reservation_dates is not None and reservation_date:
        raise BusinessException(code=400, message="单日和多日参数不能同时传入。")
    raw = reservation_dates if reservation_dates is not None else [reservation_date]
    if not raw or len(raw) > MAX_PLAN_DAYS or not all(isinstance(d, str) and d.strip() for d in raw):
        raise BusinessException(code=400, message=f"请提供 1 至 {MAX_PLAN_DAYS} 个预约日期。")
    try:
        dates = sorted({datetime.strptime(d.strip(), "%Y-%m-%d").date().isoformat() for d in raw})
    except ValueError:
        raise BusinessException(code=400, message="日期格式错误，请使用 YYYY-MM-DD")
    if len(dates) != len(raw):
        raise BusinessException(code=400, message="日期重复，请每个日期只提供一次。")
    if resource_type == "bundle" and not equipment_keyword.strip():
        raise BusinessException(code=400, message="请明确需要同时预约的设备名称。")
    if resource_type == "lab" and equipment_keyword.strip():
        raise BusinessException(code=400, message="预约整间实验室和设备请使用 bundle，只约设备请使用 equipment。")
    if len(dates) > 1 and same_time and (date_mode != "all" or not same_resource):
        raise BusinessException(code=400, message="跨日固定同一时段需选择每天都约且使用同一资源。")
    limit = max(1, min(int(limit), 8))
    opts = dict(resource_type=resource_type, duration_minutes=duration_minutes,
                lab_keyword=lab_keyword, equipment_keyword=equipment_keyword,
                earliest_start=earliest_start, latest_end=latest_end, min_capacity=min_capacity,
                preferred_start_time=preferred_start_time, preferred_location=preferred_location.strip(),
                exclude_reservation_id=exclude_reservation_id)
    starts = day_starts or {}
    if not starts.keys() <= set(dates):
        raise BusinessException(code=400, message="分日指定时间的日期不在原计划中。")
    if same_time and len(set(starts.values())) > 1:
        raise BusinessException(code=400, message="每天同一时段与分日指定的起点冲突，请确认是否允许不同时间。")

    def day_options(day):
        options = dict(opts, original=(reference or {}).get(day))
        start = next(iter(starts.values()), None) if same_time else starts.get(day)
        if start is None:
            return options
        t = _parse_hhmm(start, "指定开始时间")
        end = t + duration_minutes
        if ((earliest_start and t < _parse_hhmm(earliest_start, "最早开始时间"))
                or (latest_end and end > _parse_hhmm(latest_end, "最晚结束时间"))
                or end >= 1440):
            raise BusinessException(code=400, message=f"{day} 指定时间超出原时间窗口，请先核实要修改的条件。")
        return dict(options, earliest_start=_from_minutes(t), latest_end=_from_minutes(end))

    if len(dates) == 1:
        return _day_slots(db, reservation_date=dates[0], limit=limit, **day_options(dates[0]))

    # 不能先截取单日 Top K，否则排名较低但所有日期都可用的资源会被漏掉。
    days = [_day_slots(db, reservation_date=d, limit=None, **day_options(d)) for d in dates]
    daily = [day["recommendations"] for day in days]
    availability = [dict(date=day["date"], count=day["total_candidates"],
                         reason="" if day["total_candidates"] else day["message"]) for day in days]
    empty = [d["date"] for d in availability if not d["count"]]
    reason = ""
    if date_mode == "any":
        groups = [[item] for options in daily for item in options]
    elif empty:
        groups = []
    elif same_time:
        shared = _day_slots(db, reservation_date=dates[0], shared_dates=dates, limit=None, **day_options(dates[0]))
        groups = [[dict(item, date=d) for d in dates] for item in shared["recommendations"]]
        reason = "各天单独有空，但同一资源没有共同的连续时段。可允许每天使用不同时间或扩大时间窗。"
    else:
        groups = _combine_days(daily, same_resource, limit)
        reason = "各天单独有空，但没有同一资源同时满足全部日期。可允许更换资源或调整日期。"

    groups.sort(key=_group_score)
    selected = groups[:limit]
    if date_mode == "any" and limit >= len(dates) - len(empty):
        # 名额足够时每个有解日期至少展示一个候选，随后按同一评分补齐、排序。
        selected = [[options[0]] for options in daily if options]
        for group in groups:
            if len(selected) >= limit:
                break
            if group not in selected:
                selected.append(group)
        selected.sort(key=_group_score)

    cards = []
    for rank, group in enumerate(selected, 1):
        first = dict(group[0], rank=rank)
        first.pop("score")
        if len(group) > 1:
            first["sessions"] = [{k: row[k] for k in (
                "date", "start_time", "end_time", "lab_id", "lab_name", "equipment_id",
                "equipment_name", "location", "capacity")} for row in group]
            reasons = [f"{len(group)} 天全部可用", "同一资源" if same_resource else "允许更换资源"]
            if same_time:
                reasons.append("每天同一时段")
            if preferred_start_time:
                reasons.append(f"累计偏离期望时间 {_group_score(group)[1]} 分钟")
            if preferred_location.strip():
                reasons.append(f"{len(group)-_group_score(group)[2]} 天符合位置偏好")
            if resource_type == "bundle":
                reasons.append("整间实验室与设备同时预约")
            first["match_reason"] = "；".join(reasons)
        cards.append(first)
    message = f"按匹配度推荐 {len(cards)} 个方案。" if cards else reason
    if empty:
        message += "、".join(empty) + " 无满足条件的时段。"
        if date_mode == "all":
            message += "未生成部分预约，请调整日期或条件。"
    return dict(resource_type=resource_type, date=dates[0], dates=dates, date_mode=date_mode,
                duration_minutes=duration_minutes, availability=availability,
                total_candidates=len(groups), recommendations=cards, message=message)


def build_slot_plan(
    db, query, *, lock_window=True, replan=False, reference=None, exclude_reservation_id=None
):
    """对话、MCP 与确认失败后的重排共用同一候选格式。"""
    plan = plan_reservation_slots(
        db, **query, reference=reference, exclude_reservation_id=exclude_reservation_id
    )
    resource_type = query["resource_type"]
    duration_minutes = plan["duration_minutes"]
    earliest_start = query.get("earliest_start")
    latest_end = query.get("latest_end")
    # 精简返回给大模型的字段，减少上下文 Token 消耗（完整明细仍由 plan_reservation_slots 服务保留）
    compact_recs = []
    batch_id = uuid4().hex[:16]
    for item in plan["recommendations"]:
        entry = {
            "rank": item["rank"],
            "candidate_id": f"{batch_id}-{item['rank']}",
            "duration_minutes": duration_minutes,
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
        if "sessions" in item:
            entry["sessions"] = item["sessions"]
        if resource_type == "bundle":
            entry["bundle"] = True
        if item["equipment_id"] is not None:
            entry["equipment_id"] = item["equipment_id"]
            entry["equipment_name"] = item["equipment_name"]
        if item.get("min_capacity") is not None:
            entry["min_capacity"] = item["min_capacity"]
        pinned = (earliest_start == item["start_time"] and latest_end == item["end_time"])
        if lock_window or not pinned:
            if earliest_start:
                entry["earliest_start"] = earliest_start.strip()
            if latest_end:
                entry["latest_end"] = latest_end.strip()
        compact_recs.append(entry)

    return {
        "planning": {
            "revision": batch_id, "replan": replan,
            "query": {k: v for k, v in query.items() if v is not None},
            "availability": plan.get("availability", []), "message": plan["message"],
        },
        "resource_type": plan["resource_type"],
        "date": plan["date"],
        "duration_minutes": plan["duration_minutes"],
        "total_candidates": plan["total_candidates"],
        "recommendations": compact_recs,
        "message": plan["message"],
    }
