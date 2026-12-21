"""第九阶段 · 管理端受控只读 SQL 审计日志表模型。"""

from __future__ import annotations

from sqlalchemy import Float, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class AdminSqlAuditLog(Base):
    __tablename__ = "admin_sql_audit_logs"
    __table_args__ = {"comment": "管理端只读 SQL 统计查询审计日志表"}

    user_id: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        index=True,
        comment="执行查询的管理员用户ID（非登录/内部调用时可为空）",
    )
    purpose: Mapped[str] = mapped_column(
        String(200),
        nullable=False,
        default="",
        comment="查询目的说明",
    )
    raw_sql: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="原始输入 SQL 语句",
    )
    normalized_sql: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="经 AST 校验与 LIMIT 改写后的最终执行 SQL",
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        index=True,
        comment="审计状态：success / blocked / error",
    )
    row_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="返回行数",
    )
    duration_ms: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        default=0.0,
        comment="执行耗时（毫秒）",
    )
    datasource: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="app_session_ro",
        comment="执行数据源：readonly_pool / app_session_ro",
    )
    error_message: Mapped[str | None] = mapped_column(
        String(500),
        nullable=True,
        comment="拦截或执行失败原因",
    )
