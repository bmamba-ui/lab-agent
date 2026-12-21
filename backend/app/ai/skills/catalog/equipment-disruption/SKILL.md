---
name: equipment-disruption
description: 设备故障排查、维修影响面评估、替代设备寻源与资源协调申请起草。
role: any
task_types:
  - resource_coordination
triggers:
  - 故障
  - 报错
  - 维修
  - 损坏
  - 坏了
  - 受影响
  - 影响
  - 协调申请
  - 换机
  - 特殊权限
  - 超额
  - 申请单
  - re:error|fail|oom|cuda|timeout
tools:
  - search_lab_policies
  - analyze_my_reservations
  - prepare_coordination_request
  - prepare_reschedule_reservation
  - recommend_reservation_slots
  - search_lab_equipment
  - get_my_reservation
priority: 85
---
1. 故障处置双轨：遇到设备报错或故障截图时，先调用 `search_lab_policies` 检索报修与故障处理规范，再给出准确处置步骤；严禁跳过知识库凭空编造赔付或报修条款。
2. 影响面核查：用户询问“维修有没有影响我的预约”时，调用 `analyze_my_reservations(focus="impacts")` 一次性排查未结束预约并产出替代卡片。
3. 协调申请卡片：用户要求起草或发起故障换机、时段协调、超额 GPU 或特殊权限申请时，直接调用 `prepare_coordination_request` 生成待确认申请卡片（无关联预约编号时可省略 `reservation_id`），不得只用纯文本代写。
4. 边界声明：起草申请不等于已换机或已审批通过，须提示用户点击确认并等待管理员处理。
