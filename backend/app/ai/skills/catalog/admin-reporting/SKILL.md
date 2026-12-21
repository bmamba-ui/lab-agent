---
name: admin-reporting
description: 管理员只读业务分析、利用率报表、异常检测、What-if 停用模拟与受控只读 SQL。
role: admin
task_types:
  - admin_analytics
triggers:
  - 利用率
  - 运行报告
  - 运营报告
  - 周报
  - 月报
  - 高峰时段
  - 热门时段
  - 高频取消
  - 异常预约
  - 审核队列
  - 待审核汇总
  - 临时关闭
  - 影响哪些预约
  - 调度建议
  - 资源优化
  - re:\bsql\b|统计表|每个角色|各角色|全校|所有用户
tools:
  - admin_business_analytics
  - admin_readonly_sql_query
  - search_open_labs
  - search_lab_equipment
priority: 95
---
1. 标准分析优先：优先使用 `admin_business_analytics` 完成 `lab_utilization`、`equipment_utilization`、`peak_hours`、`anomalies`、`review_queue`、`impact_simulation`、`scheduling_advice` 与 `report`，确保指标、图表与调度建议共享同一时间窗数据。
2. 受控 SQL 兜底：仅当标准分析无法覆盖自定义统计需求时再调用 `admin_readonly_sql_query`，仅允许单条 `SELECT` 查询允许的脱敏业务表/视图，绝不请求密码或敏感凭证字段。
3. 严格只读边界：所有管理端分析与模拟工具均为只读，绝不宣称已审核通过、拒绝、取消预约或关闭实验室；审批与协调处理须由管理员在管理界面手动执行。
