from sqlalchemy import ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.user import User


class AiUserMemory(Base):
    __tablename__ = "ai_user_memories"
    __table_args__ = {"comment": "AI 助手用户级跨会话长期记忆（预约偏好画像）"}

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
        comment="所属用户 ID（一人一条偏好记录）",
    )
    enabled: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        comment="1-启用长期记忆，0-暂停使用",
    )
    auto_learn: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        comment="1-允许从已确认预约自动沉淀偏好，0-仅手动维护",
    )
    preferred_lab: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
        comment="常用实验室名称",
    )
    preferred_equipment: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
        comment="常用设备名称或关键词（如 RTX4090）",
    )
    preferred_period: Mapped[str | None] = mapped_column(
        String(32),
        nullable=True,
        comment="常用时段（如 上午 / 下午 / 晚上 / 14:00-16:00）",
    )
    usual_duration: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="常用单次时长（分钟，30~480）",
    )
    default_remark: Mapped[str | None] = mapped_column(
        String(200),
        nullable=True,
        comment="常用预约备注",
    )
    custom_notes: Mapped[str | None] = mapped_column(
        String(300),
        nullable=True,
        comment="其他个人偏好说明",
    )
