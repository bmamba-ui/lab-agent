import jwt
from datetime import datetime, timedelta, timezone
from app.config import settings


def create_access_token(user_id: int):
    """创建 JWT Token（显式使用 UTC 时间，确保过期时长严格等于 JWT_EXPIRE_HOURS）"""
    expire = datetime.now(timezone.utc) + timedelta(hours=settings.JWT_EXPIRE_HOURS)
    payload = {"user_id": user_id, "exp": expire}
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)

def decode_access_token(token:str) -> dict:
    "解析jwt token"
    return jwt.decode(
        token,settings.JWT_SECRET_KEY,algorithms=[settings.JWT_ALGORITHM]
    )