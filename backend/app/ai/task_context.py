"""第十阶段：统一 Agent 任务状态机与强类型上下文模型（TaskContext）。

目标：
1. 将分散在 active_task / active_draft / constraints / recommendations / reschedule_from / recovery
   中的状态收敛为强类型 Pydantic 模型 TaskContext，消除多轮改期、冲突恢复和草稿修改时的隐式字段丢失。
2. 与历史 ChatState 字段保持 100% 双向兼容（零破坏性升级），支持从持久化 Checkpointer 平滑读写。
"""

from __future__ import annotations

from typing import Any, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field

from app.utils.time_utils import now_china

TaskType = Literal[
    "idle",
    "reservation_planning",
    "reservation_booking",
    "reservation_reschedule",
    "reservation_cancellation",
    "reservation_recovery",
    "resource_coordination",
    "proactive_monitoring",
    "admin_analytics",
]

TaskStage = Literal[
    "idle",
    "recommendations_ready",
    "no_match",
    "draft_pending",
    "conflict_detected",
    "recovered",
    "completed",
    "cancelled",
]

DraftKind = Literal["none", "reservation", "cancellation", "coordination"]

_VALID_TASK_TYPES: set[str] = {
    "idle",
    "reservation_planning",
    "reservation_booking",
    "reservation_reschedule",
    "reservation_cancellation",
    "reservation_recovery",
    "resource_coordination",
    "proactive_monitoring",
    "admin_analytics",
}

_VALID_STAGES: set[str] = {
    "idle",
    "recommendations_ready",
    "no_match",
    "draft_pending",
    "conflict_detected",
    "recovered",
    "completed",
    "cancelled",
}


class ReservationRef(BaseModel):
    """原预约引用：跨轮改期、重排与冲突恢复过程中始终继承。"""

    model_config = ConfigDict(extra="allow")

    reservation_id: int
    cancel_original: bool = True
    lab_id: int | None = None
    lab_name: str = ""
    equipment_id: int | None = None
    equipment_name: str | None = None
    date: str = ""
    start_time: str = ""
    end_time: str = ""
    remark: str | None = None


class PlanningConstraints(BaseModel):
    """强类型预约规划约束（允许扩展字段兼容多日组合与分日起点）。"""

    model_config = ConfigDict(extra="allow")

    resource_type: str | None = None
    reservation_date: str | None = None
    reservation_dates: list[str] | None = None
    date_mode: str | None = None
    duration_minutes: int | None = None
    min_capacity: int | None = None
    lab_keyword: str | None = None
    equipment_keyword: str | None = None
    preferred_location: str | None = None
    earliest_start: str | None = None
    latest_end: str | None = None
    same_resource: bool | None = None
    same_time: bool | None = None
    day_starts: dict[str, str] | None = None


class RecoveryContext(BaseModel):
    """冲突恢复上下文：保留失败原因、受阻日期与关联草稿编号。"""

    model_config = ConfigDict(extra="allow")

    status: str = ""
    cause: str = ""
    draftMessageId: int | None = None
    reason_code: str | None = None
    failed_dates: list[str] = Field(default_factory=list)
    kept_dates: list[str] = Field(default_factory=list)


class TaskContext(BaseModel):
    """统一的会话级 Agent 任务上下文。"""

    model_config = ConfigDict(extra="ignore")

    task_id: str = Field(default_factory=lambda: f"task_{uuid.uuid4().hex[:10]}")
    task_type: TaskType = "idle"
    stage: TaskStage = "idle"
    constraints: PlanningConstraints | None = None
    source_reservation: ReservationRef | None = None
    recovery: RecoveryContext | None = None
    confirmation_required: bool = False
    active_draft_type: DraftKind = "none"
    candidate_count: int = 0
    multiple_batches: bool = False
    remark: str | None = None
    draft_message_id: int | None = None
    active_skills: list[str] = Field(default_factory=list)
    selected_tools: list[str] = Field(default_factory=list)
    updated_at: str | None = None


def _coerce_task_type(value: Any) -> TaskType:
    if isinstance(value, str) and value in _VALID_TASK_TYPES:
        return value  # type: ignore[return-value]
    return "idle"


def _coerce_stage(value: Any) -> TaskStage:
    if isinstance(value, str) and value in _VALID_STAGES:
        return value  # type: ignore[return-value]
    # 兼容恢复模块的 status 命名（如 alternatives_ready / no_alternative）
    if value == "alternatives_ready":
        return "recovered"
    if value == "no_alternative":
        return "conflict_detected"
    return "idle"


def _parse_reservation_ref(raw: Any, fallback_remark: str | None = None) -> ReservationRef | None:
    if isinstance(raw, ReservationRef):
        return raw
    if isinstance(raw, dict) and type(raw.get("reservation_id")) is int:
        payload = dict(raw)
        if fallback_remark and not payload.get("remark"):
            payload["remark"] = fallback_remark
        return ReservationRef.model_validate(payload)
    return None


def _parse_constraints(raw: Any) -> PlanningConstraints | None:
    if isinstance(raw, PlanningConstraints):
        return raw
    if isinstance(raw, dict) and raw:
        return PlanningConstraints.model_validate(raw)
    return None


def _parse_recovery(raw: Any) -> RecoveryContext | None:
    if isinstance(raw, RecoveryContext):
        return raw
    if isinstance(raw, dict) and raw:
        return RecoveryContext.model_validate(raw)
    return None


def build_task_context_from_state(state: dict[str, Any] | None) -> TaskContext:
    """从 ChatState 安全合成/归一化统一 TaskContext（兼容新旧状态字段）。"""
    state = state or {}
    existing_raw = state.get("task_context")
    base_ctx: TaskContext | None = None
    if isinstance(existing_raw, TaskContext):
        base_ctx = existing_raw
    elif isinstance(existing_raw, dict) and existing_raw:
        try:
            base_ctx = TaskContext.model_validate(existing_raw)
        except Exception:
            base_ctx = None

    active_task = state.get("active_task") if isinstance(state.get("active_task"), dict) else {}
    active_draft = state.get("active_draft") if isinstance(state.get("active_draft"), dict) else {}
    constraints_raw = state.get("constraints") if isinstance(state.get("constraints"), dict) else {}
    recs = state.get("recommendations") if isinstance(state.get("recommendations"), list) else []

    raw_type = active_task.get("type") or (base_ctx.task_type if base_ctx else "idle")
    raw_stage = active_task.get("stage") or (base_ctx.stage if base_ctx else "idle")

    draft_kind: DraftKind = "none"
    if active_draft:
        dk = active_draft.get("draft_type")
        if dk in ("reservation", "cancellation", "coordination"):
            draft_kind = dk
        else:
            draft_kind = "reservation"
        if raw_stage in ("idle", "completed", "cancelled"):
            raw_stage = "draft_pending"
        if raw_type == "idle":
            if draft_kind == "cancellation":
                raw_type = "reservation_cancellation"
            elif draft_kind == "coordination":
                raw_type = "resource_coordination"
            elif active_draft.get("reschedule_from"):
                raw_type = "reservation_reschedule"
            else:
                raw_type = "reservation_booking"

    remark = (
        active_task.get("remark")
        or active_draft.get("remark")
        or (base_ctx.remark if base_ctx else None)
    )
    source_res = (
        _parse_reservation_ref(active_draft.get("reschedule_from"), fallback_remark=remark)
        or _parse_reservation_ref(active_task.get("reschedule_from"), fallback_remark=remark)
        or (base_ctx.source_reservation if base_ctx and raw_stage not in ("idle", "completed", "cancelled") else None)
    )
    if source_res is not None and raw_type in ("reservation_planning", "reservation_booking"):
        raw_type = "reservation_reschedule"

    effective_constraints = _parse_constraints(
        constraints_raw or active_draft.get("plan_query")
    ) or (base_ctx.constraints if base_ctx and raw_stage not in ("idle", "completed", "cancelled") else None)

    recovery_ctx = _parse_recovery(active_task.get("recovery")) or (
        base_ctx.recovery if base_ctx and raw_type == "reservation_recovery" else None
    )

    stage = _coerce_stage(raw_stage)
    task_type = _coerce_task_type(raw_type)
    confirmation_required = draft_kind != "none" or stage == "draft_pending"

    draft_msg_id = (
        active_task.get("draft_message_id")
        or (recovery_ctx.draftMessageId if recovery_ctx else None)
        or (base_ctx.draft_message_id if base_ctx else None)
    )

    task_id = (
        base_ctx.task_id
        if base_ctx and base_ctx.stage not in ("idle", "completed", "cancelled")
        else f"task_{uuid.uuid4().hex[:10]}"
    )

    return TaskContext(
        task_id=task_id,
        task_type=task_type,
        stage=stage,
        constraints=effective_constraints,
        source_reservation=source_res,
        recovery=recovery_ctx,
        confirmation_required=confirmation_required,
        active_draft_type=draft_kind,
        candidate_count=len(recs) if recs else int(active_task.get("count") or 0),
        multiple_batches=bool(active_task.get("multiple_batches", False)),
        remark=remark,
        draft_message_id=draft_msg_id,
        active_skills=list(base_ctx.active_skills) if base_ctx else [],
        selected_tools=list(base_ctx.selected_tools) if base_ctx else [],
        updated_at=now_china().isoformat(timespec="seconds"),
    )


def sync_task_context_after_tools(
    prev_state: dict[str, Any],
    updates: dict[str, Any],
    *,
    tool_names: list[str] | None = None,
) -> dict[str, Any]:
    """根据本轮工具执行结果计算新的强类型 TaskContext，并保留跨轮不变量。"""
    merged = dict(prev_state)
    merged.update(updates)
    prev_ctx = build_task_context_from_state(prev_state)
    next_ctx = build_task_context_from_state(merged)

    # 非预约规划类工具（例如主动监控或管理端分析）若没有覆盖已有预约草稿，记录轻量任务上下文
    executed = set(tool_names or [])
    if not updates.get("active_draft") and not updates.get("recommendations") and not updates.get("active_task"):
        if "manage_proactive_tasks" in executed and prev_ctx.stage in ("idle", "completed", "cancelled"):
            next_ctx.task_type = "proactive_monitoring"
            next_ctx.stage = "completed"
        elif executed & {"admin_business_analytics", "admin_readonly_sql_query"} and prev_ctx.stage in (
            "idle",
            "completed",
            "cancelled",
        ):
            next_ctx.task_type = "admin_analytics"
            next_ctx.stage = "completed"

    # 若新阶段仍处于同一进行中任务，保持稳定的 task_id
    if (
        prev_ctx.stage not in ("idle", "completed", "cancelled")
        and next_ctx.stage not in ("idle", "completed", "cancelled")
        and prev_ctx.task_type == next_ctx.task_type
    ):
        next_ctx.task_id = prev_ctx.task_id

    return next_ctx.model_dump(mode="json")


def make_terminal_task_patch(
    task_type: str,
    stage: Literal["completed", "cancelled"],
) -> dict[str, Any]:
    """草稿确认完成或主动放弃时，同时更新 active_task 与统一 task_context 的终态补丁。"""
    coerced_type = _coerce_task_type(task_type)
    ctx = TaskContext(
        task_type=coerced_type,
        stage=stage,
        confirmation_required=False,
        active_draft_type="none",
        updated_at=now_china().isoformat(timespec="seconds"),
    )
    return {
        "active_draft": None,
        "recommendations": [],
        "constraints": {},
        "active_task": {"type": coerced_type, "stage": stage},
        "task_context": ctx.model_dump(mode="json"),
    }


def format_task_context_header(ctx: TaskContext) -> str:
    """将统一 TaskContext 格式化为极简、确定性的状态摘要行，供模型决策参考。"""
    if ctx.stage == "idle" and ctx.task_type == "idle":
        return ""
    parts = [f"task_type={ctx.task_type}", f"stage={ctx.stage}"]
    if ctx.confirmation_required:
        parts.append(f"confirmation_required=true({ctx.active_draft_type})")
    if ctx.source_reservation is not None:
        action = "取消原单" if ctx.source_reservation.cancel_original else "保留原单"
        parts.append(f"source_reservation=#{ctx.source_reservation.reservation_id}({action})")
    if ctx.recovery is not None and ctx.recovery.cause:
        parts.append(f"recovery={ctx.recovery.status or 'active'}")
    if ctx.candidate_count:
        parts.append(f"candidates={ctx.candidate_count}")
    return "- 统一任务上下文（TaskContext）：" + " | ".join(parts)
