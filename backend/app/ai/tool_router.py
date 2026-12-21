"""第十阶段：意图 + 任务状态 + RBAC 驱动的动态工具路由器（Dynamic Tool Router）。

核心设计：
1. 角色隔离优先（RBAC）：非管理员永远先剥离 ADMIN_TOOLS，绝不依赖路由规则本身做权限边界。
2. 意图与统一任务状态联合路由：结合本轮用户输入、TaskContext（任务类型/阶段/原预约/恢复状态）
   以及已激活 Skills 推荐工具，为聚焦型请求把 17/19 个全量工具精准裁剪到 3~9 个候选工具。
3. 安全兜底（Safety Escape Hatch）：
   - 遇到短上下文追问、寒暄、模糊泛问或无匹配学生意图时，自动回退全量角色允许工具集；
   - 同一轮已有工具报错时，自动放宽回全量角色允许工具集，保障自主恢复不丢工具；
   - 支持通过 settings.ENABLE_DYNAMIC_TOOL_ROUTING 一键切换以做评测消融对比。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any

from app.ai.skills.registry import LoadedSkill
from app.ai.task_context import TaskContext


@dataclass(frozen=True)
class ToolRoutingDecision:
    mode: str  # "routed" | "fallback_full" | "disabled_full"
    intents: list[str]
    selected_tool_names: list[str]
    total_role_tools: int
    active_skills: list[str] = field(default_factory=list)
    reason: str = ""

    @property
    def saved_tool_count(self) -> int:
        return max(0, self.total_role_tools - len(self.selected_tool_names))

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "intents": list(self.intents),
            "selected_tool_names": list(self.selected_tool_names),
            "selected_count": len(self.selected_tool_names),
            "total_role_tools": self.total_role_tools,
            "saved_tool_count": self.saved_tool_count,
            "active_skills": list(self.active_skills),
            "reason": self.reason,
        }


INTENT_TOOLS: dict[str, tuple[str, ...]] = {
    "admin_analytics": (
        "admin_business_analytics",
        "admin_readonly_sql_query",
        "search_open_labs",
        "search_lab_equipment",
        "get_lab_booked_slots",
    ),
    "proactive": (
        "manage_proactive_tasks",
        "get_my_notifications",
        "get_my_reservation",
        "search_open_labs",
        "search_lab_equipment",
        "recommend_reservation_slots",
    ),
    "reschedule": (
        "get_my_reservation",
        "prepare_reschedule_reservation",
        "recommend_reservation_slots",
        "update_active_reservation_draft",
        "search_open_labs",
        "search_lab_equipment",
        "get_lab_booked_slots",
        "get_equipment_booked_slots",
        "analyze_my_reservations",
    ),
    "cancel": (
        "get_my_reservation",
        "prepare_cancel_reservation",
        "analyze_my_reservations",
    ),
    "coordination_disruption": (
        "prepare_coordination_request",
        "analyze_my_reservations",
        "search_lab_policies",
        "get_my_reservation",
        "prepare_reschedule_reservation",
        "recommend_reservation_slots",
        "search_lab_equipment",
        "search_open_labs",
    ),
    "policy_kb": (
        "search_lab_policies",
    ),
    "memory": (
        "manage_user_memory",
    ),
    "my_reservations": (
        "get_my_reservation",
        "analyze_my_reservations",
        "get_my_notifications",
        "prepare_reschedule_reservation",
        "prepare_cancel_reservation",
    ),
    "planning_booking": (
        "search_open_labs",
        "search_lab_equipment",
        "get_lab_booked_slots",
        "get_equipment_booked_slots",
        "recommend_reservation_slots",
        "prepare_lab_reservation",
        "prepare_equipment_reservation",
        "update_active_reservation_draft",
    ),
}

_INTENT_PATTERNS: dict[str, re.Pattern[str]] = {
    "admin_analytics": re.compile(
        r"利用率|运行报告|运营报告|周报|月报|高峰时段|热门时段|高频取消|异常预约|审核队列|待审核汇总|"
        r"临时关闭|影响哪些预约|调度建议|资源优化|资源配置|\bsql\b|各角色|每个角色|多少用户|全校|所有用户",
        re.IGNORECASE,
    ),
    "proactive": re.compile(
        r"订阅|盯着|盯防|候补|监控|提醒我|通知我|持续关注|空出来就|审核通过就|有结果就|后台任务|"
        r"暂停任务|恢复任务|取消任务|我的任务|有哪些任务|我的通知|站内消息|未读通知|提醒记录",
        re.IGNORECASE,
    ),
    "reschedule": re.compile(
        r"改期|改时间|改到|换到|挪到|调到|变更预约|换实验室|换一间|换设备|换台|保留原预约|原预约.*改",
        re.IGNORECASE,
    ),
    "cancel": re.compile(
        r"取消预约|取消我的|取消#|退订|撤回预约|不要这个预约|撤销预约",
        re.IGNORECASE,
    ),
    "coordination_disruption": re.compile(
        r"协调申请|故障换机|换机|特殊权限|超额|申请单|故障|报错|维修|损坏|坏了|受影响|报修|"
        r"\b(?:error|fail|oom|cuda|timeout)\b",
        re.IGNORECASE,
    ),
    "policy_kb": re.compile(
        r"规定|规则|规范|流程|手册|准入|安全|门禁|扣分|违约|罚则|赔偿|审核时效|多久审核|"
        r"最多.*小时|每周.*小时|单次.*小时|额度|上限|限制|怎么预约|怎么取消|注意事项|FAQ|制度|办法",
        re.IGNORECASE,
    ),
    "memory": re.compile(
        r"偏好|记住我|记住我的|习惯|长期记忆|清空记忆|清除记忆|清空偏好|清除偏好|老时间|老地方|上次那个|平时常用|默认.*实验室",
        re.IGNORECASE,
    ),
    "my_reservations": re.compile(
        r"我的预约|预约记录|查一下预约|查预约|下周.*预约|下个月.*预约|本月.*预约|个人日程|日程安排|"
        r"审核进度|为什么还没审核|还没审核|审核状态|冲突分析|时间重叠|预约历史|使用习惯|历史使用|协调进度|申请进展",
        re.IGNORECASE,
    ),
    "planning_booking": re.compile(
        r"预约|预订|订一间|约一间|约一台|找.*实验室|找.*教室|空闲|空教室|空实验室|空位|推荐|规划|"
        r"容纳|(?:\d+|几|多少)\s*人|占用|开放时间|实验室列表|开放实验室|有哪些实验室|什么设备|哪些设备|设备列表|"
        r"顺延|提前|往后推|选第|方案\s*\d|草稿|备注|改成|排期|4090|示波器|分析仪|开发主机|机械臂|PLC",
        re.IGNORECASE,
    ),
}

_PROACTIVE_NEGATION = re.compile(
    r"(?:不要|别|不用|无需|不必)\s*(?:订阅|盯着|盯防|监控|候补|提醒|通知|创建任务)"
)

_ACTIVE_BOOKING_SIGNAL = re.compile(
    r"帮我|我想|我要|给我|查一下|查询|找|推荐|规划|空闲|空教室|空实验室|空位|占用|列表|有哪些|有什么|"
    r"今天|明天|后天|大后天|周[一二三四五六日天]|星期[一二三四五六日天]|下周|本周|\d{4}-\d{2}-\d{2}|\d{1,2}月\d{1,2}[日号]|\d{1,2}号|"
    r"\d{1,2}[:：]\d{2}|\d{1,2}点|上午|下午|晚上|顺延|提前|往后推|选第|方案\s*\d|草稿|备注|容纳|\d+\s*人"
)


def _detect_intents(
    query: str,
    task_context: TaskContext | None,
    *,
    is_admin: bool,
    has_attachments: bool,
) -> list[str]:
    intents: list[str] = []
    text = (query or "").strip()

    for name, pattern in _INTENT_PATTERNS.items():
        if name == "admin_analytics" and not is_admin:
            continue
        if pattern.search(text):
            if name == "proactive" and _PROACTIVE_NEGATION.search(text) and not re.search(
                r"任务|通知|消息", text
            ):
                continue
            intents.append(name)

    # 纯规则咨询（如“GPU最多能预约几小时”“怎么预约/怎么取消”）若无具体查询/预约动作信号，剔除误触发的规划/取消桶
    if "policy_kb" in intents and not _ACTIVE_BOOKING_SIGNAL.search(text):
        if "planning_booking" in intents:
            intents.remove("planning_booking")
        if "cancel" in intents and not re.search(r"取消#|取消我的|帮我取消|我要取消|退订", text):
            intents.remove("cancel")

    # 结合统一 TaskContext 中的进行中任务阶段继承必须工具
    if task_context is not None and task_context.stage not in ("idle", "completed", "cancelled"):
        tt = task_context.task_type
        if tt == "reservation_reschedule" or task_context.source_reservation is not None:
            if "reschedule" not in intents:
                intents.append("reschedule")
        elif tt == "reservation_cancellation":
            if "cancel" not in intents:
                intents.append("cancel")
        elif tt == "resource_coordination":
            if "coordination_disruption" not in intents:
                intents.append("coordination_disruption")
        elif tt == "reservation_recovery" or task_context.recovery is not None:
            if "planning_booking" not in intents:
                intents.append("planning_booking")
            if task_context.source_reservation is not None and "reschedule" not in intents:
                intents.append("reschedule")
        elif tt in ("reservation_planning", "reservation_booking"):
            if "planning_booking" not in intents:
                intents.append("planning_booking")

    if has_attachments and not intents:
        # 上传附件但未显式说明类型时，默认覆盖规划与故障处理工具集
        intents.extend(["planning_booking", "coordination_disruption"])

    return intents


def select_tools_for_turn(
    *,
    user_query: str,
    task_context: TaskContext | dict[str, Any] | None,
    user_role: str,
    all_tools: list[Any],
    admin_tool_names: set[str],
    selected_skills: list[LoadedSkill] | None = None,
    has_attachments: bool = False,
    had_tool_error_this_turn: bool = False,
    current_turn_tools: set[str] | None = None,
    enabled: bool = True,
) -> tuple[list[Any], ToolRoutingDecision]:
    """根据用户角色、本轮意图与统一任务上下文选择候选工具子集。"""
    is_admin = user_role == "admin"
    role_tools = [t for t in all_tools if is_admin or t.name not in admin_tool_names]
    role_tool_map = {t.name: t for t in role_tools}
    skill_names = [s.metadata.name for s in (selected_skills or [])]

    if not enabled:
        return role_tools, ToolRoutingDecision(
            mode="disabled_full",
            intents=[],
            selected_tool_names=[t.name for t in role_tools],
            total_role_tools=len(role_tools),
            active_skills=skill_names,
            reason="dynamic_routing_disabled",
        )

    if had_tool_error_this_turn:
        return role_tools, ToolRoutingDecision(
            mode="fallback_full",
            intents=[],
            selected_tool_names=[t.name for t in role_tools],
            total_role_tools=len(role_tools),
            active_skills=skill_names,
            reason="tool_error_recovery_widen",
        )

    ctx: TaskContext | None = None
    if isinstance(task_context, TaskContext):
        ctx = task_context
    elif isinstance(task_context, dict) and task_context:
        try:
            ctx = TaskContext.model_validate(task_context)
        except Exception:
            ctx = None

    intents = _detect_intents(
        user_query,
        ctx,
        is_admin=is_admin,
        has_attachments=has_attachments,
    )

    # 无明确意图（如寒暄、短上下文回复、或学生询问无权访问的管理端统计）或跨领域过广时，安全回退全量角色工具
    if not intents or len(intents) >= 4:
        return role_tools, ToolRoutingDecision(
            mode="fallback_full",
            intents=intents,
            selected_tool_names=[t.name for t in role_tools],
            total_role_tools=len(role_tools),
            active_skills=skill_names,
            reason="no_narrow_intent" if not intents else "multi_domain_widen",
        )

    chosen_names: set[str] = set()
    for intent in intents:
        chosen_names.update(INTENT_TOOLS.get(intent, ()))

    # 合并本轮激活 Skills 声明的工具（已受 role_tool_map RBAC 约束）
    for skill in selected_skills or []:
        chosen_names.update(skill.metadata.tools)

    # 保留本轮已调用过的工具，防止多步 ReAct 循环中途丢失上下文工具
    if current_turn_tools:
        chosen_names.update(current_turn_tools)

    # 记忆偏好与预约/规划搭配时自动补齐核心查询工具
    if "memory" in intents and re.search(r"老时间|老地方|上次|预约|约|找", user_query or ""):
        chosen_names.update(INTENT_TOOLS["planning_booking"])

    # 按原始注册顺序保序输出，确保缓存 key 稳定
    selected = [t for t in role_tools if t.name in chosen_names]
    if not selected or len(selected) == len(role_tools):
        return role_tools, ToolRoutingDecision(
            mode="fallback_full",
            intents=intents,
            selected_tool_names=[t.name for t in role_tools],
            total_role_tools=len(role_tools),
            active_skills=skill_names,
            reason="full_coverage",
        )

    return selected, ToolRoutingDecision(
        mode="routed",
        intents=intents,
        selected_tool_names=[t.name for t in selected],
        total_role_tools=len(role_tools),
        active_skills=skill_names,
        reason="intent_and_state_routed",
    )
