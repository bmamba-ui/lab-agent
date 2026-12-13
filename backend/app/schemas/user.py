from pydantic import BaseModel, ConfigDict
from typing import Literal


class UserResponse(BaseModel):
    id: int
    username: str
    name: str
    role: str
    phone: str | None = None
    email: str | None = None
    avatar: str | None = None
    status: int

    model_config = ConfigDict(from_attributes=True)


class UserUpdateRequest(BaseModel):
    name: str | None = None
    email: str | None = None
    phone: str | None = None
    avatar: str | None = None


class PasswordUpdateRequest(BaseModel):
    old_password: str
    new_password: str


class UserCreateRequest(BaseModel):
    username: str
    name: str
    password: str


class AdminuserupdateRequest(BaseModel):
    name: str | None = None
    email: str | None = None
    phone: str | None = None
    role: Literal["student", "admin"] | None = None
    status: Literal[0, 1] | None = None
