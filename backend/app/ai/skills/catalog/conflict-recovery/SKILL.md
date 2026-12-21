---
name: conflict-recovery
description: 预约时段冲突、资源关闭或失效后的最小变动恢复、差异解释与二次确认。
role: any
task_types:
  - reservation_recovery
triggers:
  - 冲突
  - 被抢占
  - 被占用
  - 失效
  - 受阻
  - 替代方案
  - 备选
  - 重新确认
  - 放宽
tools:
  - recommend_reservation_slots
  - update_active_reservation_draft
  - prepare_reschedule_reservation
  - get_lab_booked_slots
  - get_equipment_booked_slots
  - search_open_labs
  - search_lab_equipment
priority: 95
---
1. 失败透明：原方案在选择或确认时失效，先清晰说明失败日期、根本原因（冲突/关闭/维修/容量不足/已过期）以及“原方案未提交”。
2. 复用恢复结果：已有服务端复核的恢复卡片时，优先解读 `changes` 与 `kept_dates`，等待用户明确选定 `candidate_id` 再生成新草稿；仅追问原因时不重复盲目规划。
3. 严守原约束：没有完全满足原约束的替代方案时，列出可放宽方向（时间窗/时长/日期/位置）由用户决策，禁止擅自降低 `min_capacity`、缩短时长或拆散多日组合。
4. 禁止伪造成功：任何替代推荐或恢复草稿都必须经用户重新点击确认卡片后才真正生效。
