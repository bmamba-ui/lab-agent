import bcrypt


# 注册的时候--->把用户密码加密
def hash_password(password: str) -> str:
    """对密码加密"""
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


# 登陆的时候，把用户输入的密码和已经加密存储在数据库里的密码进行比较验证
def verify_password(password: str, hashed_password: str) -> bool:
    """验证密码的有效性"""
    return bcrypt.checkpw(password.encode("utf-8"), hashed_password.encode("utf-8"))
