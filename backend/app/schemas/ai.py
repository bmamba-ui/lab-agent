from typing import Literal
from pydantic import BaseModel, Field


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4000)


class ChatRequest(BaseModel):
    # 新版持久化模式：传 session_id + 本轮单条 message（推荐）
    session_id: int | None = None
    message: str | None = Field(default=None, min_length=1, max_length=4000)
    # 兼容旧版前端：未升级前端前仍允许传 messages 列表
    messages: list[ChatMessage] | None = Field(
        default=None, min_length=1, max_length=20
    )


class CreateSessionRequest(BaseModel):
    title: str = Field(default="新对话", min_length=1, max_length=100)


class RenameSessionRequest(BaseModel):
    title: str = Field(min_length=1, max_length=100)


class UpdateDraftStatusRequest(BaseModel):
    status: Literal["confirmed", "cancelled"]
    receipt_content: str | None = Field(default=None, max_length=2000)
