from sqlalchemy.orm import sessionmaker, DeclarativeBase, Mapped, mapped_column
from sqlalchemy import create_engine, DateTime
from app.config import settings
from app.utils.time_utils import now_china
from datetime import datetime

#engine 是 SQLAlchemy 与数据库通信的核心接口
engine = create_engine(settings.DATABASE_URL)

#创建会话工厂
SessionLocal = sessionmaker(bind=engine,autoflush=False)

"""
这是一个生成器函数（使用了 yield），专门用于 Web 框架（如 FastAPI）的依赖注入（Dependency Injection）。它的作用是：每次有请求进来时，开启一个数据库会话；请求处理完毕后（无论成功还是报错），finally 块都会确保 db.close() 被执行，将连接归还给连接池。这防止了连接泄漏导致数据库崩溃。
"""
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

#定义公共基类
class Base(DeclarativeBase):
    id:Mapped[int] = mapped_column(primary_key=True,autoincrement=True,comment="主键ID",sort_order=-1)
    create_time:Mapped[datetime] = mapped_column(DateTime,default=now_china,comment="创建时间",sort_order=1)
    update_time:Mapped[datetime] = mapped_column(DateTime,default=now_china,onupdate=now_china,comment="更新时间",sort_order=2)