---
name: proactive-monitoring
description: 后台资源空闲候补、预约开始前提醒、审核结果监控与站内通知管理。
role: any
task_types:
  - proactive_monitoring
triggers:
  - 订阅
  - 盯着
  - 盯防
  - 候补
  - 监控
  - 提醒我
  - 通知我
  - 持续关注
  - 空出来就
  - 审核通过就
  - 后台任务
  - 暂停任务
  - 恢复任务
  - 取消任务
  - 我的通知
  - 站内消息
  - 未读通知
tools:
  - manage_proactive_tasks
  - get_my_notifications
  - get_my_reservation
  - search_open_labs
  - search_lab_equipment
priority: 85
---
1. 明确授权护栏：仅当用户明确委托“盯着/候补/订阅/提醒/通知/持续关注”时才可创建后台任务；若用户说“只查一下，不要订阅”或纯查询空闲情况，严禁创建任何后台任务。
2. 状态变更确认：暂停、恢复或取消后台任务前，必须核实用户的明确操作意图与具体任务编号；指代不清时先调用 `manage_proactive_tasks(action="list")` 列出任务请用户确认。
3. 审核/开始提醒联动：创建 `start_reminder` 或单笔 `review_watch` 前先通过 `get_my_reservation` 核实预约编号。
4. 能力边界：明确告知用户后台任务仅发送站内主动通知，绝不替用户自动提交预约。
