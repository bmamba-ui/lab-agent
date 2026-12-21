"""第五阶段 · 主动式 Agent 持久化任务、站内通知与领域事件表模型。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.models.user import User


class AgentWatchTask(Base):
    __tablename__ = "agent_watch_tasks"
    __table_args__ = {"comment": "主动式 Agent 长周期后台监控/提醒/候补任务表"}

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id"),
        nullable=False,
        index=True,
        comment="所属用户ID",
    )
    session_id: Mapped[int | None] = mapped_column(
        ForeignKey("ai_sessions.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="创建该任务的会话ID（可选）",
    )
    task_type: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        index=True,
        comment="任务类型：slot_watch/start_reminder/review_watch/disruption_watch",
    )
    title: Mapped[str] = mapped_column(
        String(120),
        nullable=False,
        comment="任务简要标题",
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="active",
        index=True,
        comment="状态：active/paused/completed/cancelled/expired/failed",
    )
    conditions_json: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="结构化触发条件与监控参数 JSON",
    )
    check_interval_seconds: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=300,
        comment="定时检查周期（秒）",
    )
    next_run_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        index=True,
        comment="下次计划执行时间",
    )
    last_run_at: Mapped[datetime | None] = mapped_column(
        DateTime,
        nullable=True,
        comment="最近一次执行时间",
    )
    last_triggered_at: Mapped[datetime | None] = mapped_column(
        DateTime,
        nullable=True,
        comment="最近一次命中并通知时间",
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        index=True,
        comment="任务过期时间（超过后自动置为 expired）",
    )
    retry_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="连续失败重试次数",
    )
    max_retries: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=3,
        comment="最大重试次数",
    )
    last_error: Mapped[str | None] = mapped_column(
        String(500),
        nullable=True,
        comment="最近一次执行异常说明",
    )
    trigger_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="已成功触发通知次数",
    )
    notify_once: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        comment="命中一次后是否自动完成任务",
    )

    user: Mapped[User] = relationship()


class UserNotification(Base):
    __tablename__ = "user_notifications"
    __table_args__ = {"comment": "主动式 Agent 站内通知表（带唯一去重键）"}

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id"),
        nullable=False,
        index=True,
        comment="接收用户ID",
    )
    task_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_watch_tasks.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="来源后台任务ID（系统主动告警时可为空）",
    )
    event_type: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        index=True,
        comment="通知类型：slot_available/start_reminder/review_result/equipment_disruption/task_failed",
    )
    title: Mapped[str] = mapped_column(
        String(120),
        nullable=False,
        comment="通知标题",
    )
    content: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="通知正文",
    )
    payload_json: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="结构化扩展负载 JSON（如可用时段或受影响预约信息）",
    )
    dedup_key: Mapped[str] = mapped_column(
        String(160),
        nullable=False,
        unique=True,
        comment="幂等去重键（数据库唯一约束，防止重复通知）",
    )
    is_read: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        index=True,
        comment="0-未读，1-已读",
    )
    read_at: Mapped[datetime | None] = mapped_column(
        DateTime,
        nullable=True,
        comment="已读时间",
    )

    user: Mapped[User] = relationship()


class ProactiveEventLog(Base):
    __tablename__ = "proactive_event_logs"
    __table_args__ = {"comment": "领域事件事务发件箱日志表（Transactional Outbox + 指数退避重试）"}

    event_type: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        index=True,
        comment="事件类型：reservation_released/reservation_reviewed/equipment_disrupted/lab_disrupted",
    )
    payload_json: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="事件负载 JSON",
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="pending",
        index=True,
        comment="处理状态：pending/processed/failed/dead_letter",
    )
    retry_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="已失败重试次数",
    )
    max_retries: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=5,
        comment="最大重试次数（达到后转入 dead_letter 待人工排查）",
    )
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime,
        nullable=True,
        index=True,
        comment="下次可重试时间（用于指数退避补偿调度）",
    )
    processed_at: Mapped[datetime | None] = mapped_column(
        DateTime,
        nullable=True,
        comment="处理完成时间",
    )
    error_message: Mapped[str | None] = mapped_column(
        String(500),
        nullable=True,
        comment="处理失败原因",
    )
