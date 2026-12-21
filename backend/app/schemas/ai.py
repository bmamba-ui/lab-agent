from typing import Literal
from pydantic import BaseModel, Field


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4000)


class ChatRequest(BaseModel):
    # 新版持久化模式：传 session_id + 本轮单条 message（推荐）
    session_id: int | None = None
    message: str | None = Field(default=None, max_length=4000)
    # 多模态附件 ID 列表（通过 POST /api/ai/attachments/upload 上传取得，单轮最多 5 个）
    attachment_ids: list[int] = Field(default_factory=list, max_length=5)
    # 兼容旧版前端：未升级前端前仍允许传 messages 列表
    messages: list[ChatMessage] | None = Field(
        default=None, min_length=1, max_length=20
    )


class CreateSessionRequest(BaseModel):
    title: str = Field(default="新对话", min_length=1, max_length=100)


class RenameSessionRequest(BaseModel):
    title: str = Field(min_length=1, max_length=100)


class SelectRecommendationRequest(BaseModel):
    rank: int = Field(ge=1)
    candidate_id: str | None = Field(default=None, max_length=64)
    remark: str = Field(default="", max_length=500)


class UpdateUserMemoryRequest(BaseModel):
    enabled: bool | None = None
    auto_learn: bool | None = None
    preferred_lab: str | None = Field(default=None, max_length=100)
    preferred_equipment: str | None = Field(default=None, max_length=100)
    preferred_period: str | None = Field(default=None, max_length=32)
    usual_duration: int | None = Field(default=None, ge=30, le=480)
    default_remark: str | None = Field(default=None, max_length=200)
    custom_notes: str | None = Field(default=None, max_length=300)
