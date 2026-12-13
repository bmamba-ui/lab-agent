from pydantic import BaseModel, Field, ConfigDict
from typing import Literal


class LabCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=50)
    location: str | None = Field(default=None, max_length=100)
    capacity: int = Field(gt=0)
    open_time: str
    close_time: str
    description: str | None = Field(default=None, max_length=500)
    img: str | None = Field(default=None, max_length=200)
    status: Literal[0, 1] = 1


class LabResponse(BaseModel):
    id: int
    name: str
    location: str | None = None
    capacity: int
    open_time: str | None = None
    close_time: str | None = None
    description: str | None = None
    img: str | None = None
    status: int
    # 配置：允许读取对象属性  ->  使用的时候就能LabResponse.model_validate(lab)  ->  lab是数据库对象
    model_config = ConfigDict(from_attributes=True)


class LabUpdateRequest(BaseModel):
    name: str | None = Field(
        default=None,
        min_length=1,
        max_length=50,
    )
    location: str | None = Field(default=None, max_length=100)
    capacity: int | None = Field(default=None, gt=0)
    open_time: str | None = None
    close_time: str | None = None
    description: str | None = Field(default=None, max_length=500)
    img: str | None = Field(default=None, max_length=200)
    status: Literal[0, 1] | None = None
