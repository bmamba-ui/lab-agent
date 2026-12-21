from sqlalchemy import ForeignKey, Integer, String, Text, inspect, text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.database import Base
from app.models.user import User


class AiSession(Base):
    __tablename__ = "ai_sessions"
    __table_args__ = {"comment": "AI对话会话表"}

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id"),
        nullable=False,
        index=True,
        comment="所属用户ID（用于会话归属与权限隔离）",
    )
    thread_id: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        unique=True,
        comment="对应 PostgreSQL LangGraph Checkpointer 的 thread_id",
    )
    title: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        default="新对话",
        comment="会话标题",
    )


class AiMessage(Base):
    __tablename__ = "ai_messages"
    __table_args__ = {"comment": "AI对话消息展示表"}

    session_id: Mapped[int] = mapped_column(
        ForeignKey("ai_sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="所属会话ID",
    )
    role: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        comment="消息角色：user 或 assistant",
    )
    content: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="消息正文",
    )
    sources_json: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="章节级参考来源 JSON",
    )
    tool_steps_json: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="工具执行步骤 JSON",
    )
    reservation_draft_json: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="待确认预约草稿 JSON",
    )
    cancellation_draft_json: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="待确认取消草稿 JSON",
    )
    coordination_draft_json: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="待确认资源协调/特殊权限申请草稿 JSON",
    )
    charts_json: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="结构化数据分析图表 JSON",
    )
    attachments_json: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="用户消息附带的多模态附件展示元数据 JSON",
    )
    recommendations_json: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="智能规划结构化推荐方案 JSON",
    )
    draft_status: Mapped[str | None] = mapped_column(
        String(20),
        nullable=True,
        comment="草稿状态：pending / confirmed / cancelled / superseded（无草稿时为 None）",
    )

    session: Mapped[AiSession] = relationship()


class AiCheckpointOutbox(Base):
    __tablename__ = "ai_checkpoint_outbox"
    __table_args__ = {"comment": "Agent 记忆同步事务发件箱表（Transactional Outbox）"}

    session_id: Mapped[int] = mapped_column(
        ForeignKey("ai_sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="所属会话ID",
    )
    source_message_id: Mapped[int] = mapped_column(
        ForeignKey("ai_messages.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        comment="对应的草稿消息ID（唯一约束保证每张草稿卡片只生成一次权威回执与同步记录）",
    )
    thread_id: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        index=True,
        comment="PostgreSQL LangGraph Checkpointer thread_id",
    )
    reservation_id: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="关联的真实预约ID（用于幂等返回最新真实业务状态）",
    )
    receipt_message_id: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="MySQL ai_messages 中对应的权威回执气泡ID",
    )
    content: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="后端权威生成的业务回执文本",
    )
    state_patch_json: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="同步回写 LangGraph ChatState 的任务状态补丁 JSON",
    )
    synced: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        index=True,
        comment="0-待同步至Checkpointer，1-已同步",
    )


def ensure_ai_schema_columns(bind_engine) -> None:
    """幂等补齐增量列并清理旧版遗留的同会话重复 pending 草稿（兼容 MySQL 与 SQLite）。"""
    inspector = inspect(bind_engine)
    if inspector.has_table("ai_messages"):
        cols = {col["name"] for col in inspector.get_columns("ai_messages")}
        if "recommendations_json" not in cols:
            with bind_engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE ai_messages ADD COLUMN recommendations_json TEXT NULL")
                )
        if "coordination_draft_json" not in cols:
            with bind_engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE ai_messages ADD COLUMN coordination_draft_json TEXT NULL")
                )
        if "charts_json" not in cols:
            with bind_engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE ai_messages ADD COLUMN charts_json TEXT NULL")
                )
        if "attachments_json" not in cols:
            with bind_engine.begin() as conn:
                conn.execute(
                    text("ALTER TABLE ai_messages ADD COLUMN attachments_json TEXT NULL")
                )
        # 清理历史遗留的同会话多条 pending 草稿：每个会话只保留最新一条 pending，其余置为 superseded
        with bind_engine.begin() as conn:
            dup_sessions = conn.execute(
                text(
                    "SELECT session_id, MAX(id) AS latest_id "
                    "FROM ai_messages "
                    "WHERE draft_status = 'pending' "
                    "GROUP BY session_id "
                    "HAVING COUNT(*) > 1"
                )
            ).fetchall()
            for session_id, latest_id in dup_sessions:
                conn.execute(
                    text(
                        "UPDATE ai_messages "
                        "SET draft_status = 'superseded' "
                        "WHERE session_id = :sid AND draft_status = 'pending' AND id < :lid"
                    ),
                    {"sid": session_id, "lid": latest_id},
                )
    if inspector.has_table("ai_checkpoint_outbox"):
        ob_cols = {col["name"] for col in inspector.get_columns("ai_checkpoint_outbox")}
        if "state_patch_json" not in ob_cols:
            with bind_engine.begin() as conn:
                conn.execute(
                    text(
                        "ALTER TABLE ai_checkpoint_outbox ADD COLUMN state_patch_json TEXT NULL"
                    )
                )
    if inspector.has_table("reservations"):
        res_cols = {col["name"] for col in inspector.get_columns("reservations")}
        with bind_engine.begin() as conn:
            if "review_remark" not in res_cols:
                conn.execute(
                    text("ALTER TABLE reservations ADD COLUMN review_remark VARCHAR(500) NULL")
                )
            if "reviewed_at" not in res_cols:
                conn.execute(
                    text("ALTER TABLE reservations ADD COLUMN reviewed_at DATETIME NULL")
                )
            if "rescheduled_from_id" not in res_cols:
                conn.execute(
                    text("ALTER TABLE reservations ADD COLUMN rescheduled_from_id INTEGER NULL")
                )
