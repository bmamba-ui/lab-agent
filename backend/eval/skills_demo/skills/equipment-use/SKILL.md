---
name: equipment-use
description: 查询指定实验室内某台设备的占用时段、判断设备能否借用，或为指定设备准备预约草稿。整间房的占用另查。
---

# 查询与借用设备

1. 用 search_open_labs 按名称或位置核实实验室，再用返回的 lab_id 调 search_lab_equipment。多个候选先请用户选择。
2. 查占用需要日期。用本轮查到的 equipment_id 和日期调用 get_equipment_booked_slots。整间房的占用记录不能代替设备记录。
3. 区分设备状态、开放时间和已占用时段。登记数量不表示实时可借数量。只问占用时，报告查询结果就结束。
4. 用户明确要填单时，遵循[填单规则](references/draft.md)。若尚未提供，用 load_skill(name="equipment-use", resource="draft") 读取。仅询问能否借用时不要生成草稿。
