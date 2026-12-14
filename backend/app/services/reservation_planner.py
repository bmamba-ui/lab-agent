"""智能预约规划服务：基于约束求解与区间求补的确定性槽位/资源推荐引擎。

设计原则（Neuro-Symbolic / Tool-Offloaded Planning）：
- 大模型负责理解自然语言意图并提取结构化约束（资源类型、日期、时长、人数、时间窗口、期望起点）；
- 本模块负责在数据库上执行零幻觉的精确区间求补、冲突隔离检查、容量过滤与多目标可解释排序；
- 每条推荐结果严格满足与 `validate_reservation_rules` 一致的硬约束。
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Literal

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


def plan_reservation_slots(
    db: Session,
    *,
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

    safe_limit = max(1, min(int(limit), 8))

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

    norm_date = target_day.strftime("%Y-%m-%d")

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

    if resource_type == "lab":
        resources = [(lab, None) for lab in labs]
        res_rows = (
            db.query(Reservation)
            .filter(
                Reservation.lab_id.in_(lab_ids),
                Reservation.equipment_id.is_(None),
                Reservation.date == norm_date,
                Reservation.status.in_([0, 1]),
            )
            .all()
        )
        for r in res_rows:
            try:
                s_min = _parse_hhmm(r.start_time, "占用开始时间")
                e_min = _parse_hhmm(r.end_time, "占用结束时间")
            except BusinessException:
                continue
            booked_map.setdefault(("lab", r.lab_id), []).append((s_min, e_min))
    else:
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
        res_rows = (
            db.query(Reservation)
            .filter(
                Reservation.equipment_id.in_(eq_ids),
                Reservation.date == norm_date,
                Reservation.status.in_([0, 1]),
            )
            .all()
        )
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
            if booking_count == 0:
                reasons.append("当天暂无其他占用")
            else:
                reasons.append(f"当天已有 {booking_count} 条占用，本时段空闲")

            # 多目标排序键：偏移最小 -> 容量最贴合（指定人数时）-> 当天更不拥挤 -> 开始更早 -> ID 稳定
            sort_key = (
                shift_min,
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
                "min_capacity": min_capacity,
                "match_reason": "；".join(reasons),
            }
            scored_candidates.append((sort_key, item))

    scored_candidates.sort(key=lambda pair: pair[0])
    top_items = []
    for idx, (_, item) in enumerate(scored_candidates[:safe_limit], start=1):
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
