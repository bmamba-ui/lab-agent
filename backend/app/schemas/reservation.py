from pydantic import BaseModel
from typing import Literal


class ReservationCreateRequest(BaseModel):
    lab_id: int
    equipment_id: int | None = None
    date: str
    start_time: str
    end_time: str
    remark: str | None = None


class ReservationReviewRequest(BaseModel):
    # 管理员只能提交“通过”或“拒绝”，不能任意设置预约状态。
    status: Literal[1, 2]
