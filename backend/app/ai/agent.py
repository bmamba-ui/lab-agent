"""LangGraph Agent 核心引擎：统一建图工厂、上下文裁剪、确定性 ID 护栏、MCP 接入与 PG Checkpointer 生命周期。"""

from __future__ import annotations

import json
import logging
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
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.ai.prompts import SYSTEM_PROMPT, TOOLS_LABELS
from app.ai_tools import (
    get_equipment_booked_slots,
    get_lab_booked_slots,
    get_my_reservation,
    manage_user_memory,
    prepare_cancel_reservation,
    prepare_equipment_reservation,
    prepare_lab_reservation,
    recommend_reservation_slots,
    search_lab_equipment,
    search_lab_policies,
    search_open_labs,
    update_active_reservation_draft,
)
from app.common.exception import BusinessException
from app.config import BASE_DIR, settings
from app.services.ai_memory_service import format_user_memory_context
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
]

LOCAL_ONLY_TOOLS = [
    prepare_lab_reservation,
    prepare_equipment_reservation,
    get_my_reservation,
    prepare_cancel_reservation,
    search_lab_policies,
    update_active_reservation_draft,
    manage_user_memory,
]

MAX_HISTORY_TURNS = 6


class ChatState(MessagesState):
    user_id: int
    outbox_notices: list[dict[str, str] | str]
    active_task: dict | None
    active_draft: dict | None
    recommendations: list[dict]
    constraints: dict
    user_memory: dict | None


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
    """确定性 ID 溯源护栏：带 ID 的工具调用必须来自本轮合法查询/规划结果，防止模型编造或沿用历史 ID。"""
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


def run_tool_with_verified_id(request, execute):
    error_msg = _check_verified_id(request)
    if error_msg is not None:
        return error_msg
    return execute(request)


async def arun_tool_with_verified_id(request, execute):
    error_msg = _check_verified_id(request)
    if error_msg is not None:
        return error_msg
    return await execute(request)


def _format_working_memory_context(state: ChatState) -> str:
    """将显式多轮任务工作记忆格式化为极简上下文提示；空闲时返回空字符串，零额外 Token 开销。"""
    active_draft = state.get("active_draft")
    recs = state.get("recommendations") or []
    active_task = state.get("active_task")

    has_active_draft = isinstance(active_draft, dict) and bool(active_draft)
    has_recs = isinstance(recs, list) and len(recs) > 0
    if not has_active_draft and not has_recs:
        return ""

    lines = ["当前会话任务工作记忆（服务端实时维护，修改草稿或选定推荐方案时请以此为准）："]
    if isinstance(active_task, dict) and active_task.get("stage"):
        lines.append(f"- 任务阶段：{active_task.get('type', '')} / {active_task.get('stage')}")

    if has_active_draft:
        if active_draft.get("draft_type") == "cancellation":
            lines.append(
                f"- 当前待确认取消草稿：预约#{active_draft.get('reservation_id')} | "
                f"{active_draft.get('lab_name')} | {active_draft.get('date')} "
                f"{active_draft.get('start_time')}-{active_draft.get('end_time')}"
            )
        else:
            eq_part = (
                f"设备={active_draft.get('equipment_name')}"
                if active_draft.get("equipment_name")
                else "仅预约实验室"
            )
            lines.append(
                f"- 当前待确认预约草稿：{active_draft.get('lab_name')}（{eq_part}）| "
                f"{active_draft.get('date')} {active_draft.get('start_time')}-{active_draft.get('end_time')} | "
                f"备注：{active_draft.get('remark') or '无'}"
            )

    if has_recs:
        rec_briefs = []
        for item in recs[:5]:
            if not isinstance(item, dict):
                continue
            target = (
                f"{item.get('lab_name')}·{item.get('equipment_name')}"
                if item.get("equipment_name")
                else str(item.get("lab_name", ""))
            )
            rec_briefs.append(
                f"方案{item.get('rank')}({target}, {item.get('date')} {item.get('start_time')}-{item.get('end_time')})"
            )
        if rec_briefs:
            lines.append("- 最近推荐方案：" + "；".join(rec_briefs))

    return "\n\n" + "\n".join(lines) + "\n"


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

        if msg.name == "recommend_reservation_slots":
            recs = parsed.get("recommendations")
            if isinstance(recs, list):
                updates["recommendations"] = recs
                args = call_args_by_id.get(msg.tool_call_id)
                if isinstance(args, dict):
                    updates["constraints"] = dict(args)
                updates["active_task"] = {
                    "type": "reservation_planning",
                    "stage": "recommendations_ready" if recs else "no_match",
                    "count": len(recs),
                }
        elif msg.name in (
            "prepare_lab_reservation",
            "prepare_equipment_reservation",
            "update_active_reservation_draft",
        ):
            draft = parsed.get("reservationDraft")
            if isinstance(draft, dict):
                updates["active_draft"] = {"draft_type": "reservation", **draft}
                updates["active_task"] = {
                    "type": "reservation_booking",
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

    return updates


def build_agent_graph(tools: list | None = None, checkpointer=None):
    """唯一统一的 LangGraph 建图工厂：同时支持无状态评测图与持久化（本地/MCP 混合）生产图。"""
    active_tools = tools if tools is not None else AI_TOOLS
    seen_names: set[str] = set()
    dup_names: list[str] = []
    for t in active_tools:
        t_name = getattr(t, "name", None) or getattr(t, "__name__", str(t))
        if t_name in seen_names:
            dup_names.append(t_name)
        seen_names.add(t_name)
    if dup_names:
        raise ValueError(f"检测到重复注册的 Agent 工具: {dup_names}")

    cached_base_model = None
    cached_bound_model = None

    async def _chat_node(state: ChatState):
        nonlocal cached_base_model, cached_bound_model
        current_date = today_china_str()
        system_content = (
            SYSTEM_PROMPT
            + f"\n\n当前日期（中国标准时间）：{current_date}\n"
            + format_user_memory_context(state.get("user_memory"))
            + _format_working_memory_context(state)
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
            cached_bound_model = base_model.bind_tools(active_tools)
        answer = await cached_bound_model.ainvoke(model_input_messages)
        return {"messages": [answer]}

    g_builder = StateGraph(ChatState)
    g_builder.add_node("chat", _chat_node)
    g_builder.add_node(
        "tools",
        ToolNode(
            active_tools,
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
    """通过标准 MCP 协议（stdio）动态加载 4 个公共只读资源查询工具。"""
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
    reservation_draft = None
    cancellation_draft = None
    recommendations = []

    messages = result["messages"]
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

        if (
            message.name == "recommend_reservation_slots"
            and not has_error
            and isinstance(tool_result, dict)
        ):
            recs = tool_result.get("recommendations")
            if isinstance(recs, list):
                recommendations = recs

        if message.name in (
            "prepare_lab_reservation",
            "prepare_equipment_reservation",
            "prepare_cancel_reservation",
            "update_active_reservation_draft",
        ):
            reservation_draft = None
            cancellation_draft = None
            if not has_error and isinstance(tool_result, dict):
                reservation_draft = tool_result.get("reservationDraft")
                cancellation_draft = tool_result.get("cancellationDraft")

        label = TOOLS_LABELS.get(message.name, message.name)
        status = "未完成" if has_error else "完成"
        tool_steps.append(f"{label}:{status}")

    if reservation_draft is not None or cancellation_draft is not None:
        recommendations = []

    return {
        "role": "assistant",
        "content": content.strip(),
        "sources": sources,
        "toolSteps": tool_steps,
        "reservationDraft": reservation_draft,
        "cancellationDraft": cancellation_draft,
        "recommendations": recommendations,
    }
