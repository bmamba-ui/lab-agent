from app.database import Base
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy import ForeignKey, String, Integer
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
