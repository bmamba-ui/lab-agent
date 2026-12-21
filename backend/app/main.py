from app.models.user import User
from app.models.lab import Lab
from app.models.equipment import Equipment
from app.models.reservation import (
    CoordinationRequest,
    Reservation,
    ReservationIdempotency,
)
from app.models.ai_session import (
    AiSession,
    AiMessage,
    AiCheckpointOutbox,
    ensure_ai_schema_columns,
)
from app.models.ai_trace import AiTrace
from app.models.ai_memory import AiUserMemory
from app.models.ai_attachment import AiAttachment
from app.models.admin_audit import AdminSqlAuditLog
from app.models.proactive_task import (
    AgentWatchTask,
    ProactiveEventLog,
    UserNotification,
)
from app.services.proactive_service import run_proactive_scheduler_loop
from app.database import Base, engine
from app.api.auth import router as auth_router
from app.api.user import router as user_router
from app.api.files import router as files_router
from app.api.ai import (
    router as ai_router,
    init_checkpointer,
    close_checkpointer,
    run_outbox_sync_loop,
)
from app.api.reservation import (
    router as reservation_router,
    run_expire_scan,
)
from app.api.lab import router as lab_router
from app.api.equipment import router as equipment_router
from app.api.dashboard import router as dashboard_router
from fastapi import FastAPI
from app.common.exception import (
    BusinessException,
    business_exception_handler,
    http_exception_handler,
    validation_exception_handler,
    global_exception_handler,
)
from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from starlette.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from app.config import UPLOAD_DIR
import asyncio
from contextlib import asynccontextmanager, suppress

from app.kb import warmup_kb

Base.metadata.create_all(bind=engine)  # 自动帮我们创建数据库表
ensure_ai_schema_columns(engine)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 1. 打开 PostgreSQL 连接池并初始化 LangGraph Checkpointer
    await init_checkpointer()
    # 2. 预热知识库模型与 Milvus
    try:
        await asyncio.to_thread(warmup_kb)
    except Exception as exc:
        print(f"[WARN] 知识库预热失败: {exc}")
    # 3. 开启过期待审核预约扫描任务、Outbox 补偿任务与主动式 Agent 后台调度器
    task = asyncio.create_task(run_expire_scan())
    outbox_task = asyncio.create_task(run_outbox_sync_loop())
    proactive_task = asyncio.create_task(run_proactive_scheduler_loop())
    try:
        yield
    finally:
        # 后端关闭：通知后台任务停止
        task.cancel()
        outbox_task.cancel()
        proactive_task.cancel()

        # 等待任务退出，正常处理它被取消时产生的异常
        with suppress(asyncio.CancelledError):
            await task
        with suppress(asyncio.CancelledError):
            await outbox_task
        with suppress(asyncio.CancelledError):
            await proactive_task
        await close_checkpointer()


app = FastAPI(lifespan=lifespan)

# "/uploads":网址以这个路径开头
# StaticFiles(directory=UPLOAD_DIR)：从上传目录里找文件并返回。
# name="uploads"：给这项配置起个内部名字
app.mount("/uploads", StaticFiles(directory=UPLOAD_DIR), name="uploads")


origins = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:5174",
    "http://127.0.0.1:5174",
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,  ## 允许的前端源，不要直接写 ["*"]
    allow_credentials=True,  # ✅ 关键：允许前端携带 Authorization token
    allow_methods=["*"],  # 允许所有请求方法 GET POST PUT DELETE OPTIONS
    allow_headers=["*"],  # 允许所有请求头（包含Authorization）
)

app.include_router(auth_router)
app.include_router(user_router)
app.include_router(files_router)
app.include_router(lab_router)
app.include_router(equipment_router)
app.include_router(reservation_router)
app.include_router(dashboard_router)
app.include_router(ai_router)


app.add_exception_handler(BusinessException, business_exception_handler)
app.add_exception_handler(HTTPException, http_exception_handler)
app.add_exception_handler(RequestValidationError, validation_exception_handler)
app.add_exception_handler(Exception, global_exception_handler)
