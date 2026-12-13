from sqlalchemy import ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.models.lab import Lab


class Equipment(Base):
    __tablename__ = "equipments"
    __table_args__ = (
        UniqueConstraint("lab_id", "name", name="uq_equipment_lab_name"),
        {"comment": "实验室设备表"},
    )

    lab_id: Mapped[int] = mapped_column(
        ForeignKey("lab.id", ondelete="RESTRICT"), nullable=False, comment="所属实验室"
    )
    name: Mapped[str] = mapped_column(String(50), nullable=False, comment="设备名称")
    description: Mapped[str | None] = mapped_column(String(500), comment="说明")
    img: Mapped[str | None] = mapped_column(String(200), comment="图片地址")
    spec: Mapped[str | None] = mapped_column(String(100), comment="型号规格")
    quantity: Mapped[int] = mapped_column(Integer, default=1, comment="数量")
    status: Mapped[int] = mapped_column(Integer, default=1, comment="状态：0-维修，1-正常")

    lab: Mapped[Lab] = relationship()

    @property
    def lab_name(self) -> str:
        return self.lab.name
