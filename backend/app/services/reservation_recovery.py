"""预约失效后的只读重排。仅使用服务端保存的草稿、候选和条件。"""
from datetime import datetime
from uuid import uuid4

from app.common.exception import BusinessException
from app.services import reservation_planner
from app.services.reservation_service import reservation_constraints, validated_draft


def _slots(data):
    """组合草稿中整间和设备各一行，规划时合并为每天一个场次。"""
    slots = {}
    for item in data.get("items") or data.get("sessions") or [data]:
        if item["date"] not in slots or item.get("equipment_id"):
            slots[item["date"]] = item
    return slots


def _query(data, slots):
    query = dict(data.get("plan_query") or {})
    query.update(reservation_constraints(data))
    first = next(iter(slots.values()))
    if not query.get("duration_minutes"):
        start, end = [datetime.strptime(first[key], "%H:%M") for key in ("start_time", "end_time")]
        query["duration_minutes"] = int((end - start).total_seconds() // 60)
    if not query.get("resource_type"):
        bundled = data.get("bundle") or len(data.get("items", [])) > len(slots)
        query["resource_type"] = ("bundle" if bundled else
                                  "equipment" if first.get("equipment_id") else "lab")
    if first.get("equipment_id") and not query.get("equipment_keyword"):
        query["equipment_keyword"] = first.get("equipment_name") or ""
        if not query["equipment_keyword"]:
            raise BusinessException("缺少设备名称，请补充设备要求。", 400)
    if not data.get("plan_query") and not (query.get("earliest_start") or query.get("latest_end")):
        # 直接填单没有另行授权的搜索范围时，保持用户填写的起止时间。
        query.setdefault("earliest_start", first["start_time"])
        query.setdefault("latest_end", first["end_time"])
    query.setdefault("preferred_start_time", first["start_time"])
    if len(slots) > 1:
        query.pop("reservation_date", None)
        query.update(reservation_dates=list(slots), date_mode="all")
    elif not query.get("reservation_dates") or first["date"] not in query["reservation_dates"]:
        query.pop("reservation_dates", None)
        query["reservation_date"] = first["date"]
    if query.get("reservation_dates") and query.get("date_mode") == "any":
        today = reservation_planner.now_china().date().isoformat()
        query["reservation_dates"] = [d for d in query["reservation_dates"] if d >= today]
        if query.get("day_starts"):
            query["day_starts"] = {d: t for d, t in query["day_starts"].items() if d >= today}
    # 搜索后还需按原场次变化量排序，避免原 limit=1 丢掉更接近的方案。
    return query


def _differences(original, candidate):
    changes, kept = [], []
    for day, new in _slots(candidate).items():
        old = original.get(day) or next(iter(original.values()))
        labels = []
        if old["date"] != day:
            labels.append(f"日期 {old['date']} → {day}")
        if old["lab_id"] != new["lab_id"]:
            labels.append(f"{old['lab_name']} → {new['lab_name']}")
        if old.get("equipment_id") != new.get("equipment_id"):
            labels.append(f"{old.get('equipment_name')} #{old.get('equipment_id')} → "
                          f"{new.get('equipment_name')} #{new.get('equipment_id')}")
        if (old["start_time"], old["end_time"]) != (new["start_time"], new["end_time"]):
            labels.append(f"{old['start_time']}–{old['end_time']} → {new['start_time']}–{new['end_time']}")
        if labels:
            changes.append({"date": day, "details": labels})
        else:
            kept.append(day)
    return changes, kept


def recover_plan(db, data, conflict, *, source_id=None, draft_id=None, user_id=None):
    """只返回重新校验过的完整备选，不能自动生成草稿或提交。"""
    slots = _slots(data)
    recovery = dict(conflict.data, taskId=data.get("recovery_task_id") or source_id or uuid4().hex,
                    sourceMessageId=source_id, draftMessageId=draft_id, cause=conflict.message)
    query = {}
    reschedule_from = data.get("reschedule_from")
    exclude_id = (
        reschedule_from["reservation_id"]
        if isinstance(reschedule_from, dict)
        and reschedule_from.get("cancel_original", True)
        and type(reschedule_from.get("reservation_id")) is int
        else None
    )
    try:
        query = _query(data, slots)
        result = reservation_planner.build_slot_plan(
            db, {**query, "limit": 8}, reference=slots, exclude_reservation_id=exclude_id
        )
    except BusinessException as err:
        result = {"recommendations": [], "message": err.message,
                  "planning": {"revision": uuid4().hex[:16], "availability": []}}
    cards = []
    for card in result["recommendations"]:
        changes, kept = _differences(slots, card)
        if not changes:
            continue
        card.update(changes=changes, kept_dates=kept, remark=data.get("remark", ""),
                    recovery_task_id=recovery["taskId"])
        if isinstance(reschedule_from, dict):
            card["reschedule_from"] = dict(reschedule_from)
        try:
            checked = validated_draft(
                db, card, user_id, exclude_reservation_id=exclude_id
            )
        except BusinessException:
            continue
        if checked.get("policy_notice"):
            card["policy_notice"] = checked["policy_notice"]
        cards.append(card)
    cards.sort(key=lambda c: (-len(c["kept_dates"]), c["date"] not in slots,
                              sum(len(d["details"]) for d in c["changes"])))
    cards = cards[:max(1, min(3, query.get("limit", 3)))]
    for rank, card in enumerate(cards, 1):
        card["rank"] = rank
    recovery["status"] = "alternatives_ready" if cards else "needs_input"
    if cards:
        guidance = f"已找到 {len(cards)} 个备选，请核对变化并重新选择。选定后仍需确认提交。"
    else:
        hint = result["message"] if not result["recommendations"] else ""
        guidance = f"原条件下暂无可用替代方案。{hint}请说明可调整的日期、时间窗口或资源要求。"
    text = f"{conflict.message.rstrip('。')}。{guidance}"
    if "整组未提交" not in conflict.message:
        text = f"{conflict.message.rstrip('。')}。未提交任何申请。{guidance}"
    result["planning"].update(query=query, recovery=recovery, replan=False, message=text)
    if isinstance(reschedule_from, dict):
        result["planning"].update(reschedule_from=reschedule_from, remark=data.get("remark", ""))
    return {"message": text, "planning": result["planning"], "recommendations": cards}

