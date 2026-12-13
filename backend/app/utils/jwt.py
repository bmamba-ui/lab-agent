import jwt
from datetime import datetime,timedelta
from app.config import settings

def create_access_token(user_id:int):
    """创建JWT Token"""
    expire = datetime.now() + timedelta(hours=settings.JWT_EXPIRE_HOURS)     #timedelta 专门用来计算“现在时间往后推几个小时”
    payload = {"user_id":user_id,"exp":expire}    #payload是JWT的载荷，在通行证上印刷用户id以及过期时间
    return jwt.encode(payload,settings.JWT_SECRET_KEY,algorithm=settings.JWT_ALGORITHM)

def decode_access_token(token:str) -> dict:
    "解析jwt token"
    return jwt.decode(
        token,settings.JWT_SECRET_KEY,algorithms=[settings.JWT_ALGORITHM]
    )