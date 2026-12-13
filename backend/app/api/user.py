import re
from app.database import get_db
from app.dependencies.auth import get_current_user, get_current_admin
from fastapi import APIRouter, Depends
from app.models.user import User
from app.schemas.user import (
    UserResponse,
    UserUpdateRequest,
    PasswordUpdateRequest,
    UserCreateRequest,
    AdminuserupdateRequest,
)
from sqlalchemy.orm import Session
from app.common.exception import BusinessException
from app.common.response import Response
from app.utils.password import verify_password, hash_password
from fastapi import Query

# `or_(条件1, 条件2, 条件3...)` → 多个条件**满足任意一个就匹配**；**SQLAlchemy 的查询表达式**
from sqlalchemy import or_

router = APIRouter(prefix="/api/user", tags=["用户信息"])


@router.get("/info")
def get_user_info(current_user: User = Depends(get_current_user)):
    return {
        "code": 200,
        "message": "请求成功",
        "data": UserResponse.model_validate(current_user),
    }


@router.put("/update")
def update_user_info(
    data: UserUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    changes = data.model_dump(
        exclude_none=True
    )  # 把data先转换为字典，然后内部值为None的字段不放进字典
    if "name" in changes:
        name = changes["name"].strip()
        if not name or len(name) > 50:
            raise BusinessException(code=400, message="姓名需为1~50个字符")
        changes["name"] = name
    for field, value in changes.items():
        setattr(current_user, field, value)
    db.commit()
    db.refresh(current_user)
    return Response.success(
        message="保存成功", data=UserResponse.model_validate(current_user)
    )


@router.put("/password")
def update_password(
    data: PasswordUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if len(data.old_password.encode("utf-8")) > 72 or not verify_password(
        data.old_password, current_user.password
    ):
        raise BusinessException(code=400, message="原密码错误")
    if len(data.new_password) < 6:
        raise BusinessException(code=400, message="新密码至少需要6个字符")
    if len(data.new_password.encode("utf-8")) > 72:
        raise BusinessException(code=400, message="新密码不能超过72字节")

    if data.old_password == data.new_password:
        raise BusinessException(code=400, message="新密码不能与原密码相同")
    current_user.password = hash_password(data.new_password)
    db.commit()
    return Response.success(message="密码修改成功")


@router.get("/list")
# Depends(get_current_admin):FastAPI 的特殊标记，意思是“处理这个接口之前，先执行 get_current_user，把它的返回值交给这个参数
# User:代表的是数据库的映射，SQLAlchemy 根据这个User类知道：应该查询 users 表，以及表里有哪些字段
# Query 在这里负责检查参数：页码至少为 1，每页条数只能是 1～100。不传时默认第 1 页、每页 10 条。
def get_user_list(
    current_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
    # 只要接口是 GET 请求，URL 上 `?key=value` 这种参数，**直接在函数定义里写同名参数，FastAPI 自动帮你解析、赋值**。
    keywords: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(
        10, ge=1, le=100
    ),  # 每页条数只能是 1～100。不传时默认第 1 页、每页 10 条
):
    query = db.query(User)
    keywords = (keywords or "").strip()
    if keywords:
        # query.filter：给数据库筛选加上条件
        query = query.filter(
            or_(
                User.username.ilike(f"%{keywords}%"), User.name.ilike(f"%{keywords}%")
            )  # `f"%{keywords}%"就是"%张%"，用来匹配包含“张”的内容。or_()` 表示两个条件满足任意一个即可。
        )
    skip_count = (page - 1) * page_size
    users = (
        # .offset(skip_count)：跳过多少条
        # .limit(page_size)：最多取多少条
        query.order_by(User.id.asc())
        .offset(skip_count)
        .limit(page_size)
        .all()
    )  # 按 ID 从小到大排列,取前 10 个用户
    return Response.success(
        data={
            "list": [UserResponse.model_validate(user) for user in users],
            "total": query.count(),
        }
    )


@router.post("")
def create_user(
    data: UserCreateRequest,
    current_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    username = data.username.strip()
    name = data.name.strip()
    if not username or len(username) > 50:
        raise BusinessException(code=400, message="账号需为1～50个字符")
    if not name or len(name) > 50:
        raise BusinessException(code=400, message="姓名需为1～50个字符")
    if len(data.password) < 6:
        raise BusinessException(code=400, message="密码至少需要6个字符")
    if len(data.password.encode("utf-8")) > 72:
        raise BusinessException(code=400, message="密码不能超过72字节")
    existing_user = db.query(User).filter(User.username == username).first()
    if existing_user:
        raise BusinessException(code=400, message="账号已存在")
    user = User(
        username=username,
        name=name,
        password=hash_password(data.password),
        role="student",
        status=1,
    )
    db.add(user)  # 将新对象加入数据库会话
    db.commit()  # 正式保存到数据库
    db.refresh(user)  # 读回保存后的信息，例如自动生成的 ID
    return Response.success(
        message="新增用户成功", data=UserResponse.model_validate(user)
    )


@router.put("/{user_id}")
def admin_update_user(
    user_id: int,
    data: AdminuserupdateRequest,
    current_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.id == user_id).first()
    if user is None:
        raise BusinessException(code=404, message="用户不存在")
    changes = data.model_dump(exclude_none=True)
    for field in ("name", "email", "phone"):
        if field in changes:
            changes[field] = changes[field].strip()
    if "name" in changes:
        if not changes["name"] or len(changes["name"]) > 50:
            raise BusinessException(code=400, message="姓名需为1～50个字符")
    email = changes.get("email")
    if email:
        if len(email) > 50 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            raise BusinessException(code=400, message="邮箱格式错误或超过50个字符")

    phone = changes.get("phone")
    if phone and not re.fullmatch(r"1[3-9]\d{9}", phone):
        raise BusinessException(code=400, message="手机号格式错误")
    for field, value in changes.items():
        setattr(user, field, value)
    db.commit()
    db.refresh(user)
    return Response.success(
        message="修改用户信息成功", data=UserResponse.model_validate(user)
    )


@router.delete("/{user_id}")
def delete_user(
    user_id: int,
    current_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    if user_id == current_user.id:
        raise BusinessException(code=400, message="不能删除当前登录账号")
    user = db.query(User).filter(User.id == user_id).first()
    if user is None:
        raise BusinessException(code=404, message="用户不存在")
    db.delete(user)
    db.commit()
    return Response.success(message="删除用户成功")
