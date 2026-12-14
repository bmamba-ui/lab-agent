import sys
from pathlib import Path

# Path(__file__):获取当前文件的路径；.resolve():转换为绝对路径；.parent：获取上一级目录
# D:/Documents/lab-agent/backend
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
from mcp.server.fastmcp import FastMCP
from typing import Literal
from app.ai_tools import (
    get_equipment_booked_slots as _get_equipment_booked_slots,
    get_lab_booked_slots as _get_lab_booked_slots,
    recommend_reservation_slots as _recommend_reservation_slots,
    search_lab_equipment as _search_lab_equipment,
    search_open_labs as _search_open_labs,
)

# 创建一个服务对象
mcp = FastMCP("labspace-resources")


@mcp.tool()
def search_open_labs(keyword: str = "") -> dict:
    """查询状态为开放的实验室，可按名称或位置搜索。
    返回名称、位置、容纳人数和开放时间，最多返回20条。
    开放状态不代表某个预约时段一定空闲。
    """
    # 直接通过 .func 复用你 ai_tools.py 里已经打磨好的查询函数，零重复代码
    return _search_open_labs.func(keyword=keyword)


@mcp.tool()
def search_lab_equipment(lab_id: int, keyword: str = "") -> dict:
    """查询某个开放实验室的设备，可按设备名称搜索，最多返回20条。
    lab_id 应使用 search_open_labs 返回的真实实验室ID，不要猜测。
    quantity 是设备登记数量，不是某个预约时段的剩余数量。
    """
    return _search_lab_equipment.func(lab_id=lab_id, keyword=keyword)


@mcp.tool()
def get_lab_booked_slots(lab_id: int, reservation_date: str) -> dict:
    """查询开放实验室在指定日期已经被占用的时段。
    日期格式为 YYYY-MM-DD，lab_id 使用实验室查询工具返回的真实ID。
    仅查询实验室预约，不包含设备预约。
    """
    return _get_lab_booked_slots.func(lab_id=lab_id, reservation_date=reservation_date)


@mcp.tool()
def get_equipment_booked_slots(equipment_id: int, reservation_date: str) -> dict:
    """查询某台设备在指定日期已经被占用的时段。
    equipment_id 使用 search_lab_equipment 返回的真实设备ID。
    日期格式为 YYYY-MM-DD。
    """
    return _get_equipment_booked_slots.func(
        equipment_id=equipment_id, reservation_date=reservation_date
    )


@mcp.tool()
def recommend_reservation_slots(
    resource_type: Literal["lab", "equipment"],
    reservation_date: str,
    duration_minutes: int = 120,
    lab_keyword: str = "",
    equipment_keyword: str = "",
    min_capacity: int | None = None,
    earliest_start: str | None = None,
    latest_end: str | None = None,
    preferred_start_time: str | None = None,
    limit: int = 5,
) -> dict:
    """智能预约规划工具：按约束条件精确求解可用实验室/设备与空闲时段，返回按匹配度排序的推荐方案。"""
    return _recommend_reservation_slots.func(
        resource_type=resource_type,
        reservation_date=reservation_date,
        duration_minutes=duration_minutes,
        lab_keyword=lab_keyword,
        equipment_keyword=equipment_keyword,
        min_capacity=min_capacity,
        earliest_start=earliest_start,
        latest_end=latest_end,
        preferred_start_time=preferred_start_time,
        limit=limit,
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")
