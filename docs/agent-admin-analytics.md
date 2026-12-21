# 第六 & 第九阶段 · 管理端智能决策、业务分析与安全加固

## 架构与权限边界

第六 & 第九阶段在保留学生端全流程能力的基础上，构建了**三层 RBAC 隔离 + AST 只读 SQL 治理 + 审核协调闭环**的管理端智能决策体系：

1. **按角色动态工具装配（[agent.py](../backend/app/ai/agent.py)）**：普通学生会话只绑定标准 17 个用户工具，模型上下文中完全不可见管理端工具与管理端提示词；管理员会话自动追加 `admin_business_analytics` 与 `admin_readonly_sql_query`（共 19 个工具）。
2. **图执行层门禁**：`ToolNode` 包装器拦截非管理员角色对管理端工具的任何调用。
3. **工具层数据库核验**：每次管理端工具调用均回查 `users.role == "admin"`，且所有工具严格只读，不直接审批、拒绝或取消预约。

## 核心能力与第九阶段安全加固

| 能力 | 实现入口 | 说明 |
|---|---|---|
| 智能审核辅助 | `admin_business_analytics(focus="review_queue")` | 汇总待审核申请，按资源异常、超长时段、GPU 缺说明、高频取消申请人、本人重叠和 24h 内紧急开始进行风险评分与排序 |
| 实验室 & 设备利用率、高峰与异常分析 | `lab_utilization` / `equipment_utilization` / `peak_hours` / `anomalies` | 按日合并有效占用时段并结合开放时长计算利用率（0–100%），输出最低/最高实验室、设备清单、高峰时段与异常用户 |
| 设备维护/关闭影响模拟 | `admin_business_analytics(focus="impact_simulation")` | What-if 只读模拟某实验室临时关闭或某设备进入维修将影响的未结束预约，并实时给出可替代实验室/同类设备 |
| 报表与调度建议时间窗强一致 | `focus="scheduling_advice"` / `"report"` & `/api/ai/admin/analytics/utilization` | 支持显式 `date_from`/`date_to` 并共享同一份统计快照，确保报告 KPI、图表、异常与调度建议 100% 同口径且消除重复查库 |
| AST 语义级受控 Text-to-SQL | `admin_readonly_sql_query` & `/api/ai/admin/analytics/sql-audit` | 基于 `sqlglot` AST 解析：单条 `SELECT/UNION`、全树表白名单（含脱敏视图 `v_analytics_users` / `v_analytics_reservations`）、禁跨库/系统 Schema、禁 `password` 与危险函数（`SLEEP`/`LOAD_FILE`/`VERSION` 等）、AST 级 `LIMIT 50` 钳制、支持独立只读库连接串 `ANALYTICS_READONLY_DATABASE_URL` + 超时中断 + `admin_sql_audit_logs` 全量审计 |
| 审核意见 & 资源协调管理闭环 | [ReservationManageView.vue](../frontend/src/views/ReservationManageView.vue) & [reservation.py](../backend/app/api/reservation.py) | 管理端支持「预约审核（填写并展示 `review_remark`）」与「资源协调申请（状态/关键词筛选 + 同意/拒绝回复弹窗）」双 Tab；协调处理同事务写入 `coordination_handled` Outbox 事件并主动发送站内通知给申请人 |
| 前端对话内图表可视化 | [AiChatView.vue](../frontend/src/views/AiChatView.vue) | 通过 `AiMessage.charts_json` 持久化并在气泡内渲染结构化柱状图 |

## 隔离回归

```text
python backend/tests/test_agent_phase9.py
python backend/tests/test_agent_phase8.py
python backend/tests/test_agent_phase6.py
python backend/tests/run_ci_tests.py
npm --prefix frontend run test:smoke
npm --prefix frontend run build
```
