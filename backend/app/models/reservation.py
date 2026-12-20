from datetime import datetime

from app.database import Base
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy import DateTime, ForeignKey, String, Integer
from app.models.user import User
from app.models.lab import Lab
from app.models.equipment import Equipment


class Reservation(Base):
    __tablename__ = "reservations"
    __table_args__ = {"comment": "预约信息表"}

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id"), nullable=False, comment="预约人"
    )
    lab_id: Mapped[int] = mapped_column(
        ForeignKey("lab.id"), nullable=False, comment="预约的实验室"
    )
    equipment_id: Mapped[int | None] = mapped_column(
        ForeignKey("equipments.id"),
        nullable=True,
        comment="预约的设备，为空表示只预约实验室",
    )
    date: Mapped[str] = mapped_column(String(10), nullable=False, comment="预约日期")
    start_time: Mapped[str] = mapped_column(
        String(5),
        nullable=False,
        comment="开始时间",
    )

    end_time: Mapped[str] = mapped_column(
        String(5),
        nullable=False,
        comment="结束时间",
    )

    remark: Mapped[str | None] = mapped_column(
        String(500),
        comment="备注",
    )
    status: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
        comment="0-待审核，1-已通过，2-已拒绝，3-已取消",
    )
    review_remark: Mapped[str | None] = mapped_column(
        String(500),
        nullable=True,
        comment="管理员审核说明或拒绝原因",
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime,
        nullable=True,
        comment="审核处理时间",
    )
    rescheduled_from_id: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        index=True,
        comment="改期或更换资源的原预约ID",
    )
    user: Mapped[User] = relationship()
    lab: Mapped[Lab] = relationship()
    equipment: Mapped[Equipment | None] = relationship()


class ReservationIdempotency(Base):
    __tablename__ = "reservation_idempotency"
    __table_args__ = {"comment": "预约提交幂等记录表"}

    idempotency_key: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        unique=True,
        comment="客户端传入的唯一幂等键",
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id"),
        nullable=False,
        comment="提交人ID",
    )
    reservation_id: Mapped[int] = mapped_column(
        ForeignKey("reservations.id", ondelete="CASCADE"),
        nullable=False,
        comment="对应的预约ID",
    )


class CoordinationRequest(Base):
    __tablename__ = "coordination_requests"
    __table_args__ = {"comment": "资源协调与特殊使用权限申请表"}

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id"),
        nullable=False,
        index=True,
        comment="申请人ID",
    )
    reservation_id: Mapped[int | None] = mapped_column(
        ForeignKey("reservations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="关联预约ID（可选）",
    )
    request_type: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        comment="申请类型：equipment_swap/time_coordination/special_permission/other",
    )
    title: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        comment="申请主题",
    )
    reason: Mapped[str] = mapped_column(
        String(500),
        nullable=False,
        comment="申请原因与详细说明",
    )
    desired_change: Mapped[str | None] = mapped_column(
        String(300),
        nullable=True,
        comment="期望协调方案或特殊权限内容",
    )
    status: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
        comment="0-待管理员处理，1-已同意协调，2-已拒绝，3-已撤回",
    )
    admin_reply: Mapped[str | None] = mapped_column(
        String(500),
        nullable=True,
        comment="管理员处理回复",
    )
    idempotency_key: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        unique=True,
        comment="提交幂等键",
    )

    user: Mapped[User] = relationship()
    reservation: Mapped[Reservation | None] = relationship()
