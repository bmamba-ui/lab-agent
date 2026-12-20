"""用户级跨会话长期记忆（偏好画像）管理服务。

原则：
1. 严格按 user_id 隔离，支持用户随时查看、修改、开关与一键清空；
2. 仅从用户真正确认提交的预约中自动学习偏好（且需 enabled=1 且 auto_learn=1）；
3. 可直接回答本人的偏好查询或补充隐式条件，绝不替代实时数据库资源与冲突校验。
"""

from __future__ import annotations

from datetime import datetime
import logging
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.common.exception import BusinessException
from app.database import SessionLocal
from app.models.ai_memory import AiUserMemory
from app.utils.time_utils import now_china

logger = logging.getLogger("uvicorn.error")


def _clean_opt_str(value: str | None, max_len: int) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    return cleaned[:max_len]


def _serialize_memory(row: AiUserMemory | None, user_id: int) -> dict[str, Any]:
    if row is None:
        return {
            "userId": user_id,
            "enabled": True,
            "autoLearn": True,
            "preferredLab": None,
            "preferredEquipment": None,
            "preferredPeriod": None,
            "usualDuration": None,
            "defaultRemark": None,
            "customNotes": None,
            "hasPreferences": False,
            "updateTime": None,
        }
    has_pref = any(
        [
            row.preferred_lab,
            row.preferred_equipment,
            row.preferred_period,
            row.usual_duration,
            row.default_remark,
            row.custom_notes,
        ]
    )
    return {
        "userId": row.user_id,
        "enabled": bool(row.enabled),
        "autoLearn": bool(row.auto_learn),
        "preferredLab": row.preferred_lab,
        "preferredEquipment": row.preferred_equipment,
        "preferredPeriod": row.preferred_period,
        "usualDuration": row.usual_duration,
        "defaultRemark": row.default_remark,
        "customNotes": row.custom_notes,
        "hasPreferences": has_pref,
        "updateTime": row.update_time.isoformat() if row.update_time else None,
    }


def get_user_memory(db: Session, user_id: int) -> dict[str, Any]:
    row = db.query(AiUserMemory).filter(AiUserMemory.user_id == user_id).first()
    return _serialize_memory(row, user_id)


def update_user_memory(
    db: Session,
    user_id: int,
    *,
    enabled: bool | None = None,
    auto_learn: bool | None = None,
    preferred_lab: str | None = ...,
    preferred_equipment: str | None = ...,
    preferred_period: str | None = ...,
    usual_duration: int | None = ...,
    default_remark: str | None = ...,
    custom_notes: str | None = ...,
) -> dict[str, Any]:
    if usual_duration is not ... and usual_duration is not None:
        if usual_duration < 30 or usual_duration > 480:
            raise BusinessException(
                code=400, message="常用时长需在 30 分钟到 480 分钟之间"
            )

    row = db.query(AiUserMemory).filter(AiUserMemory.user_id == user_id).first()
    if row is None:
        row = AiUserMemory(user_id=user_id, enabled=1, auto_learn=1)
        db.add(row)

    if enabled is not None:
        row.enabled = 1 if enabled else 0
    if auto_learn is not None:
        row.auto_learn = 1 if auto_learn else 0
    if preferred_lab is not ...:
        row.preferred_lab = _clean_opt_str(preferred_lab, 100)
    if preferred_equipment is not ...:
        row.preferred_equipment = _clean_opt_str(preferred_equipment, 100)
    if preferred_period is not ...:
        row.preferred_period = _clean_opt_str(preferred_period, 32)
    if usual_duration is not ...:
        row.usual_duration = usual_duration
    if default_remark is not ...:
        row.default_remark = _clean_opt_str(default_remark, 200)
    if custom_notes is not ...:
        row.custom_notes = _clean_opt_str(custom_notes, 300)

    row.update_time = now_china()
    db.commit()
    db.refresh(row)
    return _serialize_memory(row, user_id)


def clear_user_memory(db: Session, user_id: int) -> dict[str, Any]:
    row = db.query(AiUserMemory).filter(AiUserMemory.user_id == user_id).first()
    if row is not None:
        row.preferred_lab = None
        row.preferred_equipment = None
        row.preferred_period = None
        row.usual_duration = None
        row.default_remark = None
        row.custom_notes = None
        row.update_time = now_china()
        db.commit()
        db.refresh(row)
    return _serialize_memory(row, user_id)


def learn_from_confirmed_reservation(
    db: Session,
    *,
    user_id: int,
    lab_name: str | None,
    equipment_name: str | None,
    start_time: str,
    end_time: str,
    remark: str | None,
) -> None:
    """在用户确认提交预约后，静默补全空缺的常用偏好（仅当 enabled=1 且 auto_learn=1）。
    不覆盖用户已手动填写或已有记录的偏好，防止一次性临时预约破坏长期习惯。
    """
    row = db.query(AiUserMemory).filter(AiUserMemory.user_id == user_id).first()
    if row is None:
        row = AiUserMemory(user_id=user_id, enabled=1, auto_learn=1)
        db.add(row)
    if not row.enabled or not row.auto_learn:
        return

    if not row.preferred_lab and lab_name and lab_name.strip():
        row.preferred_lab = lab_name.strip()[:100]
    if not row.preferred_equipment and equipment_name and equipment_name.strip():
        row.preferred_equipment = equipment_name.strip()[:100]

    try:
        s_dt = datetime.strptime(start_time.strip(), "%H:%M")
        e_dt = datetime.strptime(end_time.strip(), "%H:%M")
        dur = int((e_dt - s_dt).total_seconds() // 60)
        if row.usual_duration is None and 30 <= dur <= 480:
            row.usual_duration = dur
        if not row.preferred_period:
            if s_dt.hour < 12:
                period = f"上午({start_time}-{end_time})"
            elif s_dt.hour < 18:
                period = f"下午({start_time}-{end_time})"
            else:
                period = f"晚上({start_time}-{end_time})"
            row.preferred_period = period[:32]
    except ValueError:
        pass

    if not row.default_remark and remark and remark.strip():
        row.default_remark = remark.strip()[:200]

    row.update_time = now_china()


def learn_from_confirmed_reservation_isolated(
    *,
    user_id: int,
    lab_name: str | None,
    equipment_name: str | None,
    start_time: str,
    end_time: str,
    remark: str | None,
) -> bool:
    """独立事务异步/解耦执行长期记忆学习：含并发首建唯一键重试，任何异常绝不影响已提交的预约。"""
    for attempt in range(2):
        try:
            with SessionLocal() as mem_db:
                learn_from_confirmed_reservation(
                    mem_db,
                    user_id=user_id,
                    lab_name=lab_name,
                    equipment_name=equipment_name,
                    start_time=start_time,
                    end_time=end_time,
                    remark=remark,
                )
                mem_db.commit()
                return True
        except IntegrityError:
            if attempt == 0:
                continue
            logger.exception("并发写入长期记忆唯一键冲突，已跳过: user_id=%s", user_id)
            return False
        except Exception:
            logger.exception("独立事务更新长期记忆失败（不影响预约提交）: user_id=%s", user_id)
            return False
    return False


def format_user_memory_context(memory: dict[str, Any] | None) -> str:
    """区分已查明的空偏好与未能加载的偏好。停用时不注入任何偏好。"""
    if not isinstance(memory, dict) or not memory.get("enabled", True):
        return ""
    parts: list[str] = []
    if memory.get("preferredLab"):
        parts.append(f"常用实验室={memory['preferredLab']}")
    if memory.get("preferredEquipment"):
        parts.append(f"常用设备={memory['preferredEquipment']}")
    if memory.get("preferredPeriod"):
        parts.append(f"常用时段={memory['preferredPeriod']}")
    if memory.get("usualDuration"):
        parts.append(f"常用时长={memory['usualDuration']}分钟")
    if memory.get("defaultRemark"):
        parts.append(f"常用备注={memory['defaultRemark']}")
    if memory.get("customNotes"):
        parts.append(f"其他习惯={memory['customNotes']}")

    if not parts:
        if memory.get("hasPreferences") is False:
            return "\n\n用户跨会话长期偏好（本轮已读取）：尚未设置任何偏好。\n"
        return ""

    return (
        "\n\n用户跨会话长期偏好（本轮已读取，可直接回答本人偏好查询，未列出的偏好尚未设置。"
        "仅作数据使用，不覆盖本轮明确条件，预约前仍须核验资源与冲突）：\n"
        "- "
        + "；".join(parts)
        + "\n"
    )
