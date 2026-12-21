"""LangGraph Agent 核心引擎：统一建图工厂、上下文裁剪、确定性 ID 护栏、MCP 接入与 PG Checkpointer 生命周期。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
from functools import lru_cache

from langchain.chat_models import init_chat_model
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_mcp_adapters.client import MultiServerMCPClient
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import MessagesState, START, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition
from pydantic import ValidationError
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.ai.response_guard import safe_reply
from app.ai.prompts import ADMIN_PROMPT_APPENDIX, SYSTEM_PROMPT, TOOLS_LABELS
from app.ai.skills import get_skill_registry
from app.ai.task_context import (
    build_task_context_from_state,
    format_task_context_header,
    sync_task_context_after_tools,
)
from app.ai.tool_router import select_tools_for_turn
from app.ai_tools import (
    admin_business_analytics,
    admin_readonly_sql_query,
    analyze_my_reservations,
    get_equipment_booked_slots,
    get_lab_booked_slots,
    get_my_notifications,
    get_my_reservation,
    manage_proactive_tasks,
    manage_user_memory,
    prepare_cancel_reservation,
    prepare_coordination_request,
    prepare_equipment_reservation,
    prepare_lab_reservation,
    prepare_reschedule_reservation,
    recommend_reservation_slots,
    search_lab_equipment,
    search_lab_policies,
    search_open_labs,
    update_active_reservation_draft,
)
from app.common.exception import BusinessException
from app.config import BASE_DIR, settings
from app.database import SessionLocal
from app.services.ai_memory_service import format_user_memory_context
from app.services.reservation_lifecycle import direct_reschedule_query, replan_reschedule
from app.services.reservation_service import explicit_headcount
from app.utils.time_utils import today_china_str

logger = logging.getLogger("uvicorn.error")

AI_TOOLS = [
    search_open_labs,
    search_lab_equipment,
    get_lab_booked_slots,
    get_equipment_booked_slots,
    prepare_lab_reservation,
    prepare_equipment_reservation,
    get_my_reservation,
    prepare_cancel_reservation,
    search_lab_policies,
    recommend_reservation_slots,
    update_active_reservation_draft,
    manage_user_memory,
    analyze_my_reservations,
    prepare_reschedule_reservation,
    prepare_coordination_request,
    manage_proactive_tasks,
    get_my_notifications,
]

LOCAL_ONLY_TOOLS = [
    prepare_lab_reservation,
    prepare_equipment_reservation,
    get_my_reservation,
    prepare_cancel_reservation,
    search_lab_policies,
    update_active_reservation_draft,
    manage_user_memory,
    analyze_my_reservations,
    prepare_reschedule_reservation,
    prepare_coordination_request,
    manage_proactive_tasks,
    get_my_notifications,
]

ADMIN_TOOLS = [
    admin_business_analytics,
    admin_readonly_sql_query,
]
ADMIN_TOOL_NAMES = {t.name for t in ADMIN_TOOLS}

MAX_HISTORY_TURNS = 6


class ChatState(MessagesState):
    user_id: int
    user_role: str
    outbox_notices: list[dict[str, str] | str]
    active_task: dict | None
    active_draft: dict | None
    recommendations: list[dict]
    constraints: dict
    user_memory: dict | None
    recent_reservations: list[dict]
    attachment_context: str
    task_context: dict | None
    routing_decision: dict | None


@lru_cache(maxsize=1)
def get_base_chat_model():
    """缓存不绑定工具的基础 DeepSeek 模型实例，供不同工具集复用。"""
    return init_chat_model(
        model=settings.LLM_MODEL,
        model_provider="deepseek",
        api_key=settings.LLM_API_KEY,
        base_url=settings.LLM_BASE_URL,
        timeout=30,
        reasoning_effort="none",
        max_tokens=1024,
        temperature=0,
        streaming=True,
    )


def parse_tool_content_json(content):
    """兼容解析本地工具 JSON 字符串，以及 MCP 工具 [{'type': 'text', 'text': '...'}] 内容块。"""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "".join(
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    else:
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def build_pruned_messages(
    messages: list, max_history_turns: int = MAX_HISTORY_TURNS
) -> list:
    """发给大模型前的上下文瘦身视图（不修改 PostgreSQL 原始存档）：
    1. 历史轮次：成对剥离中间工具调用与冗长 ToolMessage，只保留最近 N 轮干净问答；
    2. 本轮（最后一条用户消息及之后）：100% 完整保留。
    """
    last_human_idx = -1
    for idx, msg in enumerate(messages):
        if isinstance(msg, HumanMessage) or getattr(msg, "type", None) == "human":
            last_human_idx = idx

    if last_human_idx <= 0:
        return list(messages)

    history_raw = messages[:last_human_idx]
    current_turn = messages[last_human_idx:]

    clean_history = []
    for msg in history_raw:
        mtype = getattr(msg, "type", None)
        if isinstance(msg, HumanMessage) or mtype == "human":
            clean_history.append(msg)
        elif isinstance(msg, AIMessage) or mtype == "ai":
            if not getattr(msg, "tool_calls", None) and str(msg.content).strip():
                clean_history.append(msg)

    max_history_msgs = max_history_turns * 2
    if len(clean_history) > max_history_msgs:
        clean_history = clean_history[-max_history_msgs:]
        while clean_history and getattr(clean_history[0], "type", None) != "human":
            clean_history.pop(0)

    return clean_history + list(current_turn)


def _check_verified_id(request):
    """确定性 ID 溯源护栏 + 管理端 RBAC 工具门禁。"""
    call = request.tool_call
    if call["name"] in ADMIN_TOOL_NAMES and request.state.get("user_role") != "admin":
        return ToolMessage(
            content=json.dumps(
                {"error": "权限不足：该管理端分析工具仅限管理员使用。"},
                ensure_ascii=False,
            ),
            name=call["name"],
            tool_call_id=call["id"],
            status="error",
        )
    lookup_rules = {
        "search_lab_equipment": (
            "lab_id",
            [
                ("search_open_labs", "labs", "id"),
                ("recommend_reservation_slots", "recommendations", "lab_id"),
            ],
        ),
        "get_lab_booked_slots": (
            "lab_id",
            [
                ("search_open_labs", "labs", "id"),
                ("recommend_reservation_slots", "recommendations", "lab_id"),
            ],
        ),
        "get_equipment_booked_slots": (
            "equipment_id",
            [
                ("search_lab_equipment", "equipment", "id"),
                ("recommend_reservation_slots", "recommendations", "equipment_id"),
            ],
        ),
        "prepare_lab_reservation": (
            "lab_id",
            [
                ("search_open_labs", "labs", "id"),
                ("recommend_reservation_slots", "recommendations", "lab_id"),
            ],
        ),
        "prepare_equipment_reservation": (
            "equipment_id",
            [
                ("search_lab_equipment", "equipment", "id"),
                ("recommend_reservation_slots", "recommendations", "equipment_id"),
            ],
        ),
    }
    call = request.tool_call
    if call["name"] == "prepare_reschedule_reservation":
        # 仅当显式传入 new_lab_id 或 new_equipment_id 时执行本轮 ID 溯源核实
        optional_checks = [
            ("new_lab_id", [("search_open_labs", "labs", "id"), ("recommend_reservation_slots", "recommendations", "lab_id")], "search_open_labs"),
            ("new_equipment_id", [("search_lab_equipment", "equipment", "id"), ("recommend_reservation_slots", "recommendations", "equipment_id")], "search_lab_equipment"),
        ]
        for id_field, sources, primary_lookup in optional_checks:
            if call["args"].get(id_field) is None:
                continue
            source_map = {tn: (lf, ik) for tn, lf, ik in sources}
            verified_ids = set()
            for message in reversed(request.state["messages"]):
                if message.type == "human":
                    break
                if not isinstance(message, ToolMessage) or message.name not in source_map or message.status == "error":
                    continue
                result = parse_tool_content_json(message.content)
                if not isinstance(result, dict) or "error" in result:
                    continue
                lf, ik = source_map[message.name]
                for item in result.get(lf, []):
                    if isinstance(item, dict) and type(item.get(ik)) is int:
                        verified_ids.add(item[ik])
            req_id = call["args"].get(id_field)
            if type(req_id) is not int or req_id not in verified_ids:
                return ToolMessage(
                    content=json.dumps(
                        {
                            "error": f"{id_field} 尚未通过本轮查询核实，未执行此操作。",
                            "next_step": f"请先调用 {primary_lookup} 取得真实ID后再重试，或改用关键词让改期工具自动搜索替代方案。",
                        },
                        ensure_ascii=False,
                    ),
                    name=call["name"],
                    tool_call_id=call["id"],
                    status="error",
                )
        return None
    rule = lookup_rules.get(call["name"])
    if rule is None:
        return None

    id_field, sources = rule
    source_map = {tool_name: (list_field, item_key) for tool_name, list_field, item_key in sources}
    primary_lookup_tool = sources[0][0]

    verified_ids = set()
    for message in reversed(request.state["messages"]):
        if message.type == "human":
            break
        if not isinstance(message, ToolMessage):
            continue
        if message.name not in source_map or message.status == "error":
            continue
        result = parse_tool_content_json(message.content)
        if not isinstance(result, dict) or "error" in result:
            continue
        list_field, item_key = source_map[message.name]
        for item in result.get(list_field, []):
            if not isinstance(item, dict):
                continue
            val = item.get(item_key)
            if type(val) is int:
                verified_ids.add(val)

    requested_id = call["args"].get(id_field)
    if type(requested_id) is not int or requested_id not in verified_ids:
        return ToolMessage(
            content=json.dumps(
                {
                    "error": f"{id_field} 尚未通过本轮查询核实，未执行此查询。",
                    "next_step": f"请根据用户对话中的名称调用 {primary_lookup_tool}，"
                    f"从查询结果取得真实 {id_field} 后再重试，不要猜测ID。",
                },
                ensure_ascii=False,
            ),
            name=call["name"],
            tool_call_id=call["id"],
            status="error",
        )
    return None


def _plan_request(request):
    """在本地和 MCP 工具分流之前补齐明确人数，区分时间边界和由起点推算的单个时段。"""
    call = request.tool_call
    if call["name"] != "recommend_reservation_slots":
        return request
    question = next((str(m.content) for m in reversed(request.state["messages"])
                     if m.type == "human"), "")
    args = dict(call["args"])
    if args.get("replan") is True:
        draft = request.state.get("active_draft") or {}
        previous = request.state.get("constraints")
        if not previous and not request.state.get("recommendations"):
            previous = draft.get("plan_query")
            if not previous and draft.get("reschedule_from"):
                previous = direct_reschedule_query(draft)
        if not previous:
            return ToolMessage(
                name=call["name"], tool_call_id=call["id"], status="error",
                content=json.dumps({"error": "找不到唯一的原规划，请明确日期和资源重新规划。"}, ensure_ascii=False))
        previous = dict(previous)
        starts = dict(previous.pop("day_starts", {}) or {})
        if "reservation_date" in args or "reservation_dates" in args:
            previous.pop("reservation_date", None)
            previous.pop("reservation_dates", None)
            dates = args.get("reservation_dates") or [args.get("reservation_date")]
            if isinstance(dates, list):
                starts = {d: t for d, t in starts.items() if d in dates}
        if starts and ("day_starts" not in args or isinstance(args["day_starts"], dict) and args["day_starts"]):
            args["day_starts"] = {**starts, **args.get("day_starts", {})}
        args = {**previous, **args}
    count = explicit_headcount(question)
    if count and (args.get("min_capacity") is None or
                  (type(args["min_capacity"]) is int and args["min_capacity"] < count)):
        args["min_capacity"] = count
    # “两点开始两小时”只指定本次起点，可以平移。“最晚四点结束”则需保留。
    args["lock_window"] = not (
        re.search(r"(?:点|时|半|[:：]\d{2})\s*开始", question)
        and not re.search(r"最晚|最迟|最早|之前|以前|前结束|之后|以后|不早|不晚|必须|只能|不得|截止|不能|严格|限定|至|到", question)
    )
    return request.override(tool_call={**call, "args": args})


def _reschedule_context(request):
    call = request.tool_call
    if call["name"] != "recommend_reservation_slots" or call["args"].get("replan") is not True:
        return None
    state = request.state
    context = state.get("active_task") if state.get("constraints") else state.get("active_draft")
    if (context or {}).get("reschedule_from"):
        return context
    task_ctx = build_task_context_from_state(state)
    if task_ctx.source_reservation is not None:
        return {
            "reschedule_from": task_ctx.source_reservation.model_dump(mode="json"),
            "remark": task_ctx.remark or task_ctx.source_reservation.remark,
        }
    return None


def _local_reschedule(request, context):
    """带原单的重排在本地核验所有权，不向通用 MCP 接口开放预约排除参数。"""
    call = request.tool_call
    try:
        query = recommend_reservation_slots.args_schema.model_validate(call["args"]).model_dump()
        query.pop("replan")
        lock_window = query.pop("lock_window")
        with SessionLocal() as db:
            result = replan_reschedule(db, request.state.get("user_id"), context["reschedule_from"],
                                       context.get("remark"), query, lock_window=lock_window)
    except ValidationError:
        result = {"error": "改期规划参数格式错误，请核对日期、时间和资源条件。"}
    except BusinessException as err:
        result = {"error": err.message}
    return ToolMessage(name=call["name"], tool_call_id=call["id"],
                       content=json.dumps(result, ensure_ascii=False))


def run_tool_with_verified_id(request, execute):
    error_msg = _check_verified_id(request)
    if error_msg is not None:
        return error_msg
    planned = _plan_request(request)
    if isinstance(planned, ToolMessage):
        return planned
    context = _reschedule_context(planned)
    return _local_reschedule(planned, context) if context else execute(planned)


async def arun_tool_with_verified_id(request, execute):
    error_msg = _check_verified_id(request)
    if error_msg is not None:
        return error_msg
    planned = _plan_request(request)
    if isinstance(planned, ToolMessage):
        return planned
    context = _reschedule_context(planned)
    if context:
        return await asyncio.to_thread(_local_reschedule, planned, context)
    return await execute(planned)


def _format_working_memory_context(state: ChatState) -> str:
    """将显式多轮任务工作记忆格式化为极简上下文提示；空闲时返回空字符串，零额外 Token 开销。"""
    active_draft = state.get("active_draft")
    recs = state.get("recommendations") or []
    active_task = state.get("active_task")
    recent_res = state.get("recent_reservations") or []
    task_ctx = build_task_context_from_state(state)

    has_active_draft = isinstance(active_draft, dict) and bool(active_draft)
    has_recs = isinstance(recs, list) and len(recs) > 0
    has_recent = isinstance(recent_res, list) and len(recent_res) > 0
    query = state.get("constraints") or (active_draft or {}).get("plan_query")
    if not has_active_draft and not has_recs and not query and not has_recent and task_ctx.stage == "idle":
        return ""

    lines = ["当前会话任务工作记忆（服务端实时维护，修改草稿、指代已有预约或选定推荐方案时请以此为准）："]
    ctx_header = format_task_context_header(task_ctx)
    if ctx_header:
        lines.append(ctx_header)
    if isinstance(active_task, dict) and active_task.get("stage"):
        lines.append(f"- 任务阶段：{active_task.get('type', '')} / {active_task.get('stage')}")
        source = active_task.get("reschedule_from")
        if source and state.get("constraints"):
            action = "取消" if source.get("cancel_original", True) else "保留"
            lines.append(f"- 正在为预约 #{source['reservation_id']} 搜索改期方案，确认后{action}原单。调整条件请用 replan=true。")

    if (active_task or {}).get("recovery"):
        failure = active_task["recovery"]
        lines.append(f"- 原方案受阻，未提交：{failure['cause']}。请解释变动并等待用户重新选择。")
    if query:
        lines.append(f"- 可增量重排的条件：{json.dumps(query, ensure_ascii=False)}")
    if has_recent:
        res_briefs = [
            f"预约#{r['id']}({r.get('lab_name', '')}"
            + (f"·{r['equipment_name']}" if r.get("equipment_name") else "")
            + f", {r.get('date', '')} {r.get('start_time', '')}-{r.get('end_time', '')}, {r.get('status_name', '')})"
            for r in recent_res[:6]
            if isinstance(r, dict) and r.get("id")
        ]
        if res_briefs:
            lines.append("- 最近查询/讨论过的本人预约（跨轮指代时可直接对应编号）：" + "；".join(res_briefs))
    if has_active_draft:
        if active_draft.get("items"):
            lines.append("- 待确认整组（不可拆单）：" + "；".join(
                f"{i['date']} {i['start_time']}-{i['end_time']} {i['lab_name']} {i.get('equipment_name', '整间')}"
                for i in active_draft["items"]))
        elif active_draft.get("draft_type") == "cancellation":
            lines.append(
                f"- 当前待确认取消草稿：预约#{active_draft.get('reservation_id')} | "
                f"{active_draft.get('lab_name')} | {active_draft.get('date')} "
                f"{active_draft.get('start_time')}-{active_draft.get('end_time')}"
            )
        elif active_draft.get("draft_type") == "coordination":
            lines.append(
                f"- 当前待确认资源协调申请草稿：{active_draft.get('request_type_name', active_draft.get('request_type'))} | "
                f"关联预约：#{active_draft.get('reservation_id') or '无'} | 原因：{active_draft.get('reason', '')}"
            )
        else:
            eq_part = (
                f"设备={active_draft.get('equipment_name')}"
                if active_draft.get("equipment_name")
                else "仅预约实验室"
            )
            reschedule_prefix = ""
            if isinstance(active_draft.get("reschedule_from"), dict):
                rf = active_draft["reschedule_from"]
                reschedule_prefix = (
                    f"【安全改期：原预约#{rf.get('reservation_id')} "
                    f"{rf.get('date')} {rf.get('start_time')}-{rf.get('end_time')} → 新方案】"
                )
            lines.append(
                f"- 当前待确认预约草稿：{reschedule_prefix}{active_draft.get('lab_name')}（{eq_part}）| "
                f"{active_draft.get('date')} {active_draft.get('start_time')}-{active_draft.get('end_time')} | "
                f"备注：{active_draft.get('remark') or '无'}"
            )

        limits = {key: active_draft.get(key) for key in
                  ("min_capacity", "duration_minutes", "earliest_start", "latest_end")
                  if active_draft.get(key) is not None}
        if limits:
            lines.append(f"- 草稿硬性条件：{limits}")
    if has_recs:
        rec_briefs = []
        for item in recs:
            if not isinstance(item, dict):
                continue
            target = (
                f"{item.get('lab_name')}·{item.get('equipment_name')}"
                if item.get("equipment_name")
                else str(item.get("lab_name", ""))
            )
            if item.get("sessions"):
                target = " / ".join(f"{s['date']} {s['start_time']}-{s['end_time']} {s['lab_name']} {s.get('equipment_name') or ''}"
                                    for s in item["sessions"])
            if item.get("bundle"):
                target = "整间和设备同时预约 " + target
            if item.get("changes"):
                target += " 变化：" + "；".join(
                    d["date"] + " " + "、".join(d["details"]) for d in item["changes"])
            rec_briefs.append(
                f"方案{item.get('rank')} candidate_id={item.get('candidate_id', '')} ({target}, {item.get('date')} {item.get('start_time')}-{item.get('end_time')})"
            )
        if rec_briefs:
            lines.append("- 最近推荐方案：" + "；".join(rec_briefs))

    return "\n\n" + "\n".join(lines) + "\n"


def _turn_plans(messages: list) -> list[dict]:
    """按本轮工具消息顺序聚合，兼容同批并发、分步调用和 MCP。"""
    batches = []
    for msg in reversed(messages):
        if msg.type == "human":
            break
        if not isinstance(msg, ToolMessage) or msg.name not in (
                "recommend_reservation_slots",
                "update_active_reservation_draft",
                "prepare_reschedule_reservation",
                "analyze_my_reservations",
        ):
            continue
        result = parse_tool_content_json(msg.content)
        if (msg.status != "error" and isinstance(result, dict) and "error" not in result
                and isinstance(result.get("recommendations"), list)):
            batches.append(result)
            planning = result.get("planning") or {}
            if planning.get("replan") or planning.get("recovery"):
                break
    return batches[::-1]


def _merge_candidates(batches: list[dict]) -> list[dict]:
    cards = []
    seen = set()
    for batch in batches:
        for item in batch["recommendations"]:
            key = tuple(item.get(k) for k in ("date", "lab_id", "equipment_id", "start_time",
                                               "end_time", "min_capacity", "earliest_start",
                                               "latest_end", "duration_minutes"))
            key += (item.get("bundle"), json.dumps(item.get("sessions"), sort_keys=True))
            source = item.get("reschedule_from") or {}
            key += (source.get("reservation_id"), source.get("cancel_original"))
            if key not in seen:
                seen.add(key)
                card = {**item, "rank": len(cards) + 1}
                if len(batches) > 1 and batch.get("planning"):
                    card["plan_query"] = batch["planning"]["query"]
                cards.append(card)
    return cards


def _extract_recent_reservations(parsed: dict) -> list[dict]:
    raw_items: list[dict] = []
    if isinstance(parsed.get("reservation"), dict):
        raw_items.append(parsed["reservation"])
    for key in ("list", "schedule", "matches"):
        if isinstance(parsed.get(key), list):
            raw_items.extend(r for r in parsed[key] if isinstance(r, dict) and r.get("id"))
    if isinstance(parsed.get("affected_reservations"), list):
        for item in parsed["affected_reservations"]:
            if isinstance(item, dict) and isinstance(item.get("reservation"), dict):
                raw_items.append(item["reservation"])
    compact: list[dict] = []
    seen_ids: set[int] = set()
    for r in raw_items:
        rid = r.get("id")
        if type(rid) is not int or rid in seen_ids or "date" not in r:
            continue
        seen_ids.add(rid)
        compact.append({
            "id": rid,
            "lab_name": r.get("lab_name", ""),
            "equipment_name": r.get("equipment_name"),
            "date": r.get("date", ""),
            "start_time": r.get("start_time", ""),
            "end_time": r.get("end_time", ""),
            "status": r.get("status"),
            "status_name": r.get("status_name", ""),
        })
    return compact[:8]


def _sync_task_state_node(state: ChatState) -> dict:
    """确定性后置状态同步节点（零 LLM 开销）：在每次工具执行后自动维护显式任务状态。"""
    messages = state.get("messages") or []
    recent_tool_msgs: list[ToolMessage] = []
    call_args_by_id: dict[str, dict] = {}

    for msg in reversed(messages):
        if isinstance(msg, ToolMessage):
            recent_tool_msgs.append(msg)
        elif isinstance(msg, AIMessage) and getattr(msg, "tool_calls", None):
            for tc in msg.tool_calls:
                tc_id = tc.get("id")
                if tc_id:
                    call_args_by_id[tc_id] = tc.get("args") or {}
            break
        else:
            break

    if not recent_tool_msgs:
        return {}

    updates: dict = {}
    for msg in reversed(recent_tool_msgs):
        if msg.status == "error":
            continue
        parsed = parse_tool_content_json(msg.content)
        if not isinstance(parsed, dict) or "error" in parsed:
            continue

        if msg.name in ("get_my_reservation", "analyze_my_reservations"):
            recent = _extract_recent_reservations(parsed)
            if recent:
                updates["recent_reservations"] = recent

        if msg.name in {
            "recommend_reservation_slots",
            "update_active_reservation_draft",
            "prepare_reschedule_reservation",
            "analyze_my_reservations",
        } and isinstance(parsed.get("recommendations"), list):
            if "recommendations" not in updates:
                batches = _turn_plans(messages)
                recs = _merge_candidates(batches)
                updates["recommendations"] = recs
                planning = batches[0].get("planning", {}) if len(batches) == 1 else {}
                updates["constraints"] = (planning.get("query", dict(call_args_by_id.get(msg.tool_call_id, {})))
                                          if len(batches) == 1 else {})
                if planning.get("replan"):
                    updates["active_draft"] = None
                updates["active_task"] = {
                    "type": "reservation_reschedule" if planning.get("reschedule_from") else "reservation_planning",
                    "stage": "recommendations_ready" if recs else "no_match",
                    "multiple_batches": len(batches) > 1,
                    "count": len(recs),
                }
                if planning.get("reschedule_from"):
                    updates["active_task"].update(reschedule_from=planning["reschedule_from"],
                                                  remark=planning.get("remark"))
                if planning.get("recovery"):
                    failure = planning["recovery"]
                    updates["active_task"].update(type="reservation_recovery", stage=failure["status"],
                                                  recovery=failure, draft_message_id=failure["draftMessageId"])
        elif msg.name in (
            "prepare_lab_reservation",
            "prepare_equipment_reservation",
            "prepare_reschedule_reservation",
            "update_active_reservation_draft",
        ):
            draft = parsed.get("reservationDraft")
            if isinstance(draft, dict):
                updates["active_draft"] = {"draft_type": "reservation", **draft}
                updates["active_task"] = {
                    "type": "reservation_reschedule" if draft.get("reschedule_from") else "reservation_booking",
                    "stage": "draft_pending",
                }
        elif msg.name == "prepare_coordination_request":
            draft = parsed.get("coordinationDraft")
            if isinstance(draft, dict):
                updates["active_draft"] = {"draft_type": "coordination", **draft}
                updates["active_task"] = {
                    "type": "resource_coordination",
                    "stage": "draft_pending",
                }
        elif msg.name == "manage_user_memory":
            mem = parsed.get("memory")
            if isinstance(mem, dict):
                updates["user_memory"] = mem
        elif msg.name == "prepare_cancel_reservation":
            draft = parsed.get("cancellationDraft")
            if isinstance(draft, dict):
                updates["active_draft"] = {"draft_type": "cancellation", **draft}
                updates["active_task"] = {
                    "type": "reservation_cancellation",
                    "stage": "draft_pending",
                }

    if updates.get("active_draft"):
        updates.update(recommendations=[], constraints={})
    updates["task_context"] = sync_task_context_after_tools(
        state,
        updates,
        tool_names=[m.name for m in recent_tool_msgs if m.name],
    )
    return updates


def build_agent_graph(tools: list | None = None, checkpointer=None):
    """唯一统一的 LangGraph 建图工厂：支持按角色动态绑定工具（RBAC），同时支持无状态评测图与持久化生产图。"""
    active_tools = list(tools) if tools is not None else list(AI_TOOLS)
    seen_names: set[str] = set()
    dup_names: list[str] = []
    for t in active_tools:
        t_name = getattr(t, "name", None) or getattr(t, "__name__", str(t))
        if t_name in seen_names:
            dup_names.append(t_name)
        seen_names.add(t_name)
    if dup_names:
        raise ValueError(f"检测到重复注册的 Agent 工具: {dup_names}")

    # 管理员额外绑定只读分析与受控 SQL 工具；普通学生上下文中完全不可见
    extra_admin = [t for t in ADMIN_TOOLS if t.name not in seen_names]
    admin_active_tools = active_tools + extra_admin
    node_tools = admin_active_tools

    cached_base_model = None
    bound_cache: dict[tuple[str, ...], object] = {}
    last_stateful_key: tuple[str, ...] | None = None

    def _current_turn_signals(messages: list) -> tuple[str, bool, set[str]]:
        last_user = ""
        had_error = False
        called_names: set[str] = set()
        for msg in reversed(messages):
            if isinstance(msg, HumanMessage) or getattr(msg, "type", None) == "human":
                last_user = str(getattr(msg, "content", "") or "")
                break
            if isinstance(msg, ToolMessage):
                if msg.name:
                    called_names.add(msg.name)
                if msg.status == "error":
                    had_error = True
                else:
                    parsed = parse_tool_content_json(msg.content)
                    if isinstance(parsed, dict) and "error" in parsed:
                        had_error = True
        return last_user, had_error, called_names

    async def _chat_node(state: ChatState):
        nonlocal cached_base_model, bound_cache, last_stateful_key
        current_date = today_china_str()
        user_role = state.get("user_role") or "student"
        is_admin = user_role == "admin"
        memory = state.get("user_memory")
        if (not isinstance(memory, dict) or type(memory.get("userId")) is not int
                or memory["userId"] != state.get("user_id")):
            memory = None

        last_user_query, had_tool_error, current_turn_tools = _current_turn_signals(state["messages"])
        task_ctx = build_task_context_from_state(state)
        has_attachments = bool((state.get("attachment_context") or "").strip())

        selected_skills = []
        skill_prompt = ""
        if settings.ENABLE_PROGRESSIVE_SKILLS:
            registry = get_skill_registry()
            selected_skills = registry.select_skills(
                user_query=last_user_query,
                task_context=task_ctx,
                user_role=user_role,
                has_attachments=has_attachments,
                max_skills=2,
            )
            skill_prompt = registry.render_skill_context(selected_skills)

        selected_tools, routing = select_tools_for_turn(
            user_query=last_user_query,
            task_context=task_ctx,
            user_role=user_role,
            all_tools=admin_active_tools,
            admin_tool_names=ADMIN_TOOL_NAMES,
            selected_skills=selected_skills,
            has_attachments=has_attachments,
            had_tool_error_this_turn=had_tool_error,
            current_turn_tools=current_turn_tools,
            enabled=settings.ENABLE_DYNAMIC_TOOL_ROUTING,
        )
        task_ctx.active_skills = [s.metadata.name for s in selected_skills]
        task_ctx.selected_tools = [t.name for t in selected_tools]

        system_content = (
            SYSTEM_PROMPT
            + (ADMIN_PROMPT_APPENDIX if is_admin else "")
            + f"\n\n当前日期（中国标准时间）：{current_date}\n"
            + format_user_memory_context(memory)
            + _format_working_memory_context(state)
            + skill_prompt
            + (state.get("attachment_context") or "")
        )
        notices = state.get("outbox_notices") or []
        if notices:
            existing_ids = {
                getattr(m, "id", None)
                for m in state["messages"]
                if getattr(m, "id", None)
            }
            deduped_texts: list[str] = []
            for item in notices:
                if isinstance(item, dict):
                    oid = item.get("id")
                    if oid and oid in existing_ids:
                        continue
                    text = str(item.get("content", "")).strip()
                    if text:
                        deduped_texts.append(text)
                elif isinstance(item, str) and item.strip():
                    deduped_texts.append(item.strip())
            if deduped_texts:
                system_content += (
                    "\n\n以下为后端已确认执行的最新真实业务结果（若尚未写入历史记录，请以本条为准）：\n"
                    + "\n---\n".join(deduped_texts)
                    + "\n"
                )
        model_input_messages = [SystemMessage(content=system_content)]
        model_input_messages.extend(build_pruned_messages(state["messages"]))
        base_model = get_base_chat_model()
        if base_model is not cached_base_model:
            cached_base_model = base_model
            bound_cache = {}
            last_stateful_key = None

        tool_key = tuple(t.name for t in selected_tools)
        cached_bound = bound_cache.get(tool_key)
        if cached_bound is None or (cached_bound is base_model and last_stateful_key != tool_key):
            cached_bound = base_model.bind_tools(selected_tools)
            bound_cache[tool_key] = cached_bound
            if cached_bound is base_model:
                last_stateful_key = tool_key

        answer = await cached_bound.ainvoke(model_input_messages)
        if not answer.tool_calls and isinstance(answer.content, str) and answer.content.strip():
            guarded = safe_reply(answer.content, state["messages"], parse_tool_content_json)
            if guarded != answer.content:
                answer = answer.model_copy(update={"content": guarded})
        return {
            "messages": [answer],
            "task_context": task_ctx.model_dump(mode="json"),
            "routing_decision": routing.to_dict(),
        }

    g_builder = StateGraph(ChatState)
    g_builder.add_node("chat", _chat_node)
    g_builder.add_node(
        "tools",
        ToolNode(
            node_tools,
            handle_tool_errors="数据查询暂时不可用，请稍后重试。",
            wrap_tool_call=run_tool_with_verified_id,
            awrap_tool_call=arun_tool_with_verified_id,
        ),
    )
    g_builder.add_node("sync_task_state", _sync_task_state_node)
    g_builder.add_edge(START, "chat")
    g_builder.add_conditional_edges("chat", tools_condition)
    g_builder.add_edge("tools", "sync_task_state")
    g_builder.add_edge("sync_task_state", "chat")
    return g_builder.compile(checkpointer=checkpointer)


# 无状态默认图（用于单轮评测与旧版兼容请求）
graph = build_agent_graph()

_pg_pool: AsyncConnectionPool | None = None
_persistent_graph = None


async def load_mcp_tools() -> list:
    """通过标准 MCP 协议（stdio）动态加载 5 个公共只读资源查询工具。"""
    mcp_script = BASE_DIR / "app" / "mcp_server.py"
    client = MultiServerMCPClient(
        {
            "labspace_resources": {
                "transport": "stdio",
                "command": sys.executable,
                "args": [str(mcp_script)],
            }
        }
    )
    return await client.get_tools()


async def init_checkpointer(use_mcp: bool | None = None):
    """打开 PostgreSQL 连接池，自动建表并编译带持久化记忆（可选 MCP 工具）的图。"""
    global _pg_pool, _persistent_graph
    if _persistent_graph is not None:
        return _persistent_graph
    if not settings.CHECKPOINT_DATABASE_URL.strip():
        raise RuntimeError("未配置 CHECKPOINT_DATABASE_URL")

    _pg_pool = AsyncConnectionPool(
        conninfo=settings.CHECKPOINT_DATABASE_URL,
        max_size=10,
        open=False,
        kwargs={
            "autocommit": True,
            "prepare_threshold": 0,
            "row_factory": dict_row,
        },
    )
    await _pg_pool.open()
    saver = AsyncPostgresSaver(_pg_pool)
    await saver.setup()

    enable_mcp = settings.USE_MCP_TOOLS if use_mcp is None else use_mcp
    tools = AI_TOOLS
    if enable_mcp:
        try:
            mcp_tools = await load_mcp_tools()
            tools = mcp_tools + LOCAL_ONLY_TOOLS
            logger.info("已通过 MCP 协议动态加载 %d 个只读工具", len(mcp_tools))
        except Exception:
            logger.exception("MCP 工具加载失败，已自动降级回本地工具")

    _persistent_graph = build_agent_graph(tools, checkpointer=saver)
    return _persistent_graph


async def close_checkpointer():
    """关闭 PostgreSQL 异步连接池。"""
    global _pg_pool, _persistent_graph
    if _pg_pool is not None:
        await _pg_pool.close()
        _pg_pool = None
        _persistent_graph = None


def get_persistent_graph():
    """获取带持久化记忆的图；未初始化时抛出明确异常。"""
    if _persistent_graph is None:
        raise RuntimeError("Checkpointer 尚未初始化，请先调用 init_checkpointer()")
    return _persistent_graph


def get_pg_pool() -> AsyncConnectionPool | None:
    return _pg_pool


def build_chat_result(result: dict) -> dict:
    """从图最终状态提取本轮（最后一条人类消息之后）的回答、章节来源、工具步骤与草稿。"""
    answer = result["messages"][-1]
    content = answer.content
    if not isinstance(content, str) or not content.strip():
        raise BusinessException(code=502, message="AI未返回有效回答")

    sources = []
    tool_steps = []
    charts = []
    reservation_draft = None
    cancellation_draft = None
    coordination_draft = None
    messages = result["messages"]
    batches = _turn_plans(messages)
    recommendations = _merge_candidates(batches)
    clear_requested = False
    last_human_idx = -1
    for idx, m in enumerate(messages):
        if getattr(m, "type", None) == "human":
            last_human_idx = idx

    for message in messages[last_human_idx + 1 :]:
        if not isinstance(message, ToolMessage):
            continue
        has_error = message.status == "error"
        tool_result = parse_tool_content_json(message.content)
        if isinstance(tool_result, dict) and "error" in tool_result:
            has_error = True

        if (
            message.name == "search_lab_policies"
            and not has_error
            and isinstance(tool_result, dict)
        ):
            for item in tool_result.get("items", []):
                src = item.get("source", "")
                sec = item.get("section", "")
                label_src = f"{src} · {sec}" if sec else src
                if label_src and label_src not in sources:
                    sources.append(label_src)

        if (message.name == "manage_user_memory" and not has_error
                and isinstance(tool_result, dict) and tool_result.get("requiresMemoryClearConfirmation")):
            clear_requested = True

        if (
            message.name in ADMIN_TOOL_NAMES
            and not has_error
            and isinstance(tool_result, dict)
            and isinstance(tool_result.get("charts"), list)
        ):
            for ch in tool_result["charts"]:
                if isinstance(ch, dict) and ch.get("items"):
                    charts.append(ch)

        if message.name in (
            "prepare_lab_reservation",
            "prepare_equipment_reservation",
            "prepare_cancel_reservation",
            "prepare_reschedule_reservation",
            "prepare_coordination_request",
            "update_active_reservation_draft",
        ):
            if not has_error and isinstance(tool_result, dict):
                has_new_draft = any(
                    tool_result.get(k) is not None
                    for k in ("reservationDraft", "cancellationDraft", "coordinationDraft")
                )
                if has_new_draft or not isinstance(tool_result.get("recommendations"), list):
                    reservation_draft = tool_result.get("reservationDraft")
                    cancellation_draft = tool_result.get("cancellationDraft")
                    coordination_draft = tool_result.get("coordinationDraft")
            else:
                reservation_draft = None
                cancellation_draft = None
                coordination_draft = None

        label = TOOLS_LABELS.get(message.name, message.name)
        status = "未完成" if has_error else "完成"
        tool_steps.append(f"{label}:{status}")

    if reservation_draft is not None or cancellation_draft is not None or coordination_draft is not None:
        recommendations = []

    return {
        "role": "assistant",
        "content": safe_reply(content, messages, parse_tool_content_json).strip(),
        "requiresMemoryClearConfirmation": clear_requested,
        "recommendationsUpdated": bool(batches),
        "planning": (
            batches[0].get("planning")
            if len(batches) == 1 and not (reservation_draft or cancellation_draft or coordination_draft)
            else None
        ),
        "sources": sources,
        "toolSteps": tool_steps,
        "reservationDraft": reservation_draft,
        "cancellationDraft": cancellation_draft,
        "coordinationDraft": coordination_draft,
        "recommendations": recommendations,
        "charts": charts[:4],
    }
