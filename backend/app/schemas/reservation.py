from pydantic import BaseModel, Field
from typing import Literal


class ReservationCreateRequest(BaseModel):
    lab_id: int
    equipment_id: int | None = None
    date: str
    start_time: str
    end_time: str
    remark: str | None = None
    min_capacity: int | None = Field(default=None, ge=1)


class ReservationReviewRequest(BaseModel):
    # 管理员只能提交“通过”或“拒绝”，不能任意设置预约状态。
    status: Literal[1, 2]
    review_remark: str | None = Field(default=None, max_length=500)


class CoordinationCreateRequest(BaseModel):
    request_type: Literal[
        "equipment_swap", "time_coordination", "special_permission", "other"
    ]
    reservation_id: int | None = Field(default=None, ge=1)
    title: str | None = Field(default=None, max_length=100)
    reason: str = Field(..., min_length=2, max_length=500)
    desired_change: str | None = Field(default=None, max_length=300)


class CoordinationHandleRequest(BaseModel):
    status: Literal[1, 2]
    admin_reply: str | None = Field(default=None, max_length=500)
