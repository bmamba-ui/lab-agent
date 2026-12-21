"""AI 助手路由聚合入口（Facade）：聚合 4 个子路由并保持对外符号 100% 向后兼容。"""

from __future__ import annotations

from fastapi import APIRouter

from app.ai import agent as agent_mod
from app.ai.agent import (
    ADMIN_TOOLS,
    AI_TOOLS,
    LOCAL_ONLY_TOOLS,
    build_agent_graph,
    build_chat_result,
    build_pruned_messages,
    close_checkpointer,
    get_persistent_graph,
    graph,
    init_checkpointer,
)
from app.ai.prompts import SYSTEM_PROMPT, TOOLS_LABELS
from app.api.ai_admin import (
    get_admin_impact_simulation,
    get_admin_operations_report,
    get_admin_review_queue_analysis,
    get_admin_utilization_analysis,
    router as admin_analytics_router,
)
from app.api.ai_attachments import (
    delete_ai_attachment,
    router as attachments_router,
    upload_ai_attachment,
)
from app.api.ai_chat import (
    _prepare_chat_execution,
    chat,
    chat_stream,
    encode_sse,
    router as chat_router,
)
from app.api.ai_drafts import (
    confirm_draft,
    dismiss_draft,
    router as drafts_router,
    select_recommendation,
)
from app.api.ai_meta import (
    ai_observability_summary,
    ai_observability_traces,
    delete_my_ai_memory,
    get_my_ai_memory,
    router as meta_router,
    update_my_ai_memory,
)
from app.api.ai_proactive import (
    cancel_proactive_task,
    get_my_proactive_notifications,
    get_my_proactive_tasks,
    pause_proactive_task,
    read_all_notifications,
    read_single_notification,
    resume_proactive_task,
    router as proactive_router,
    run_proactive_task_now,
)
from app.api.ai_sessions import (
    create_ai_session,
    delete_ai_session,
    get_ai_session_messages,
    list_ai_sessions,
    rename_ai_session,
    router as sessions_router,
)
from app.services.ai_session_service import (
    RESERVATION_STATUS_NAMES,
    _build_confirmed_response_from_outbox,
    _format_reservation_receipt,
    _get_session_lock,
    _get_user_session_or_404,
    _hydrate_pending_draft_from_db,
    _load_user_memory_for_chat,
    _parse_json_field,
    _resolve_message_session_id_or_404,
    _save_assistant_message,
    _serialize_message,
    _serialize_session,
    _supersede_pending_drafts,
    run_outbox_sync_loop,
    sync_pending_outbox_for_session,
)

router = APIRouter(prefix="/api/ai", tags=["AI助手"])
router.include_router(chat_router)
router.include_router(sessions_router)
router.include_router(drafts_router)
router.include_router(meta_router)
router.include_router(proactive_router)
router.include_router(admin_analytics_router)
router.include_router(attachments_router)


def __getattr__(name: str):
    """保持对外部测试脚本访问 ai_mod._pg_pool / _persistent_graph 的向后兼容。"""
    if name in ("_pg_pool", "_persistent_graph"):
        return getattr(agent_mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "ADMIN_TOOLS",
    "AI_TOOLS",
    "LOCAL_ONLY_TOOLS",
    "RESERVATION_STATUS_NAMES",
    "SYSTEM_PROMPT",
    "TOOLS_LABELS",
    "ai_observability_summary",
    "ai_observability_traces",
    "build_agent_graph",
    "build_chat_result",
    "build_pruned_messages",
    "cancel_proactive_task",
    "chat",
    "chat_stream",
    "close_checkpointer",
    "confirm_draft",
    "create_ai_session",
    "delete_ai_attachment",
    "delete_ai_session",
    "delete_my_ai_memory",
    "dismiss_draft",
    "encode_sse",
    "get_admin_impact_simulation",
    "get_admin_operations_report",
    "get_admin_review_queue_analysis",
    "get_admin_utilization_analysis",
    "get_ai_session_messages",
    "get_my_ai_memory",
    "get_my_proactive_notifications",
    "get_my_proactive_tasks",
    "get_persistent_graph",
    "graph",
    "init_checkpointer",
    "list_ai_sessions",
    "pause_proactive_task",
    "read_all_notifications",
    "read_single_notification",
    "rename_ai_session",
    "resume_proactive_task",
    "router",
    "run_outbox_sync_loop",
    "run_proactive_task_now",
    "select_recommendation",
    "sync_pending_outbox_for_session",
    "update_my_ai_memory",
    "upload_ai_attachment",
]
