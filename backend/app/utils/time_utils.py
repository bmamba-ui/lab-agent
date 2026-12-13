from datetime import datetime, timedelta, timezone

CHINA_TZ = timezone(timedelta(hours=8))


def now_china() -> datetime:
    """返回不带 tzinfo 的当前北京时间（东八区），避免部署至 UTC 服务器产生 8 小时偏差。"""
    return datetime.now(CHINA_TZ).replace(tzinfo=None)


def today_china_str() -> str:
    """返回当前北京时间日期字符串（YYYY-MM-DD）。"""
    return now_china().date().isoformat()
