from sqlalchemy import ForeignKey, String, Text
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
    draft_status: Mapped[str | None] = mapped_column(
        String(20),
        nullable=True,
        comment="草稿状态：pending / confirmed / cancelled（无草稿时为 None）",
    )

    session: Mapped[AiSession] = relationship()
