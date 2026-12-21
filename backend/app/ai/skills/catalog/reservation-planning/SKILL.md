---
name: reservation-planning
description: 多约束智能规划、多日期联合/备选预约、软硬条件分离与增量重排。
role: any
task_types:
  - reservation_planning
  - reservation_booking
triggers:
  - 规划
  - 推荐
  - 找一间
  - 找实验室
  - 空闲实验室
  - 容纳
  - 连续
  - 优先
  - 同一间
  - 同一个实验室
  - 排期
  - 改成
  - 换成
  - 顺延
  - 提前
  - 往后推
  - 选第
  - 方案
tools:
  - recommend_reservation_slots
  - update_active_reservation_draft
  - search_open_labs
  - search_lab_equipment
  - get_lab_booked_slots
  - get_equipment_booked_slots
  - prepare_lab_reservation
  - prepare_equipment_reservation
priority: 80
---
1. 需求拆解：优先区分硬条件（日期、时长 `duration_minutes`、人数 `min_capacity`、时间窗 `earliest_start`/`latest_end`、设备 `equipment_keyword`）与软偏好（楼栋 `preferred_location`）。
2. 软偏好保护：用户说“优先某楼（例如/比如某实验室）”时只填 `preferred_location`，禁止把举例房间写成硬性 `lab_keyword`，确保人数变更或满员时能自动平滑推荐同楼栋其他实验室。
3. 增量修改：在已有规划结果上“只改人数/换日期/其他不变”时，优先调用 `recommend_reservation_slots(replan=true)` 只传变动字段；已选定草稿后平移时间或改备注则调用 `update_active_reservation_draft`。
4. 确认护栏：规划结果与草稿均不代表已提交，必须由用户点击卡片确认。
