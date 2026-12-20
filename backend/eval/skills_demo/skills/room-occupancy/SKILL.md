---
name: room-occupancy
description: 查询整间实验室在指定日期的占用记录。用户同时比较房间和设备时，仅负责整间房部分。
---

# 整间房占用

使用 search_open_labs 核实实验室。缺少日期时追问，有多个候选时请用户选择。
用本轮查到的 lab_id 和 reservation_date 调用 get_lab_booked_slots。
结果只包含整间房的有效占用。空列表表示没有相应占用，仍需检查开放时间。不要据此判断室内设备是否可用。
