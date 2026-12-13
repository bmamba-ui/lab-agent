from fastapi import APIRouter, Depends
from app.schemas.auth import LoginRequest, LoginResponse, RegisterRequest
from sqlalchemy.orm import Session
from app.database import get_db
from app.models.user import User
from app.schemas.user import UserResponse
from app.utils.password import verify_password, hash_password
from app.utils.jwt import create_access_token
from app.common.response import Response
from app.common.exception import BusinessException

router = APIRouter(prefix="/api/auth", tags=["权限验证"])


@router.post("/login")
def login(data: LoginRequest, db: Session = Depends(get_db)):
    user = (
        db.query(User).filter(User.username == data.username).first()
    )  # user:数据库对象，是User类

    if not user or not verify_password(data.password, user.password):
        raise BusinessException(message="账号或密码错误")
    if user.status != 1:
        raise BusinessException(message="账号已被禁用")
    token = create_access_token(user.id)
    return Response.success(
        message="请求成功",
        data=LoginResponse(token=token, user=UserResponse.model_validate(user)),
    )


@router.post("/register")
def register(data: RegisterRequest, db: Session = Depends(get_db)):
    username = data.username.strip()
    if not username:
        raise BusinessException(message="账号不能为空")
    if len(data.password) < 6:
        raise BusinessException(message="密码至少需要6位")
    exists = db.query(User).filter(User.username == username).first()
    if exists:
        raise BusinessException(message="账号已存在")
    user = User(
        username=username,
        password=hash_password(data.password),
        name=data.name or username,
        email=data.email or None,
        role="student",
        status=1,
    )
    db.add(user)
    db.commit()
    return Response.success(message="注册成功")
