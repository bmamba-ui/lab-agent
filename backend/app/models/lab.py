from app.database import Base
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy import String, Integer


# SQLAlchemy 2.0 风格的 ORM 数据库模型字段定义
class Lab(Base):
    __tablename__ = "lab"
    __table_args__ = {"comment": "实验室信息表"}

    # Mapped[str] -> 标记这是一个和数据库表映射的字段
    # mapped_column() -> SQLAlchemy 2.0 用来定义列属性的函数
    # comment="实验室名称" -> 给数据库列加说明文字，建表后会写进数据库的表结构里
    name: Mapped[str] = mapped_column(
        String(50), comment="实验室名称", unique=True, nullable=False
    )
    location: Mapped[str | None] = mapped_column(
        String(100),
        comment="位置",
    )
    # Integer:整数类型
    capacity: Mapped[int] = mapped_column(
        Integer,
        default=1,
        comment="容纳人数",
    )
    open_time: Mapped[str | None] = mapped_column(
        String(20),
        comment="开放开始时间",
    )
    close_time: Mapped[str | None] = mapped_column(
        String(20),
        comment="开放结束时间",
    )

    description: Mapped[str | None] = mapped_column(
        String(500),
        comment="简介",
    )

    img: Mapped[str | None] = mapped_column(
        String(200),
        comment="封面图",
    )

    status: Mapped[int] = mapped_column(
        Integer,
        default=1,
        comment="状态：0-关闭，1-开放",
    )
