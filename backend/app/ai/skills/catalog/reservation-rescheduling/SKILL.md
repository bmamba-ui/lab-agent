---
name: reservation-rescheduling
description: 已有预约的安全改期、跨实验室资源更换、原单约束继承与防重复预约。
role: any
task_types:
  - reservation_reschedule
triggers:
  - 改期
  - 改时间
  - 改到
  - 换到
  - 挪到
  - 调到
  - 变更预约
  - 换实验室
  - 换一间
  - 换设备
  - 换台
  - 保留原预约
tools:
  - get_my_reservation
  - prepare_reschedule_reservation
  - recommend_reservation_slots
  - update_active_reservation_draft
  - search_open_labs
  - search_lab_equipment
priority: 90
---
1. 定位原单：必须先通过 `get_my_reservation` 或当前工作记忆确认真实 `reservation_id`，严禁猜测编号；已结束、已取消或已拒绝的历史预约禁止改期。
2. 状态继承：进入改期流程后，继续微调时间/日期/人数必须调用 `recommend_reservation_slots(replan=true)` 或 `update_active_reservation_draft`，确保 `source_reservation`（原单编号、取消策略与原备注）全程继承，绝不能退化成普通新增预约。
3. 设备换房：将设备预约更换至其他实验室时，必须核验目标实验室是否存在同类可用设备，不可静默退化为仅预约整间实验室。
4. 原子确认：默认在用户确认卡片后同一事务提交新单并取消原单；若用户要求保留原单，显式传 `cancel_original=False`。
