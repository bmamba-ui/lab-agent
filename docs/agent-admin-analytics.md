# 第六阶段 · 管理端智能决策与业务分析

## 架构与权限边界

第六阶段在保留学生端全流程能力的基础上，引入**三层 RBAC 隔离**的管理端只读决策分析体系：

1. **按角色动态工具装配（[agent.py](../backend/app/ai/agent.py)）**：普通学生会话只绑定标准 17 个用户工具，模型上下文中完全不可见管理端工具与管理端提示词；管理员会话自动追加 `admin_business_analytics` 与 `admin_readonly_sql_query`（共 19 个工具）。
2. **图执行层门禁**：`ToolNode` 包装器拦截非管理员角色对管理端工具的任何调用。
3. **工具层数据库核验**：每次管理端工具调用均回查 `users.role == "admin"`，且所有工具严格只读，不直接审批、拒绝或取消预约。

## 核心能力

| 能力 | 实现入口 | 说明 |
|---|---|---|
| 智能审核辅助 | `admin_business_analytics(focus="review_queue")` | 汇总待审核申请，按资源异常、超长时段、GPU 缺说明、高频取消申请人、本人重叠和 24h 内紧急开始进行风险评分与排序 |
| 实验室利用率分析 | `admin_business_analytics(focus="lab_utilization")` | 按日合并有效占用时段并结合开放时长计算利用率（0–100%），输出利用率最低/最高的 3 个实验室及柱状图 |
| 设备利用率分析 | `admin_business_analytics(focus="equipment_utilization")` | 统计设备预约次数、累计时长、利用率，输出热门、空闲与维修设备清单 |
| 热门时段分析 | `admin_business_analytics(focus="peak_hours")` | 统计小时段与星期分布，定位高峰时段与分布图表 |
| 异常预约检测 | `admin_business_analytics(focus="anomalies")` | 识别高频预约后取消学生、超过 4 小时异常长时占用及同日重复预约模式 |
| 设备维护/关闭影响模拟 | `admin_business_analytics(focus="impact_simulation")` | What-if 只读模拟某实验室临时关闭或某设备进入维修将影响的未结束预约，并实时给出可替代实验室/同类设备 |
| 资源调度建议与自动报告 | `focus="scheduling_advice"` / `"report"` | 自动生成周报/月报 Markdown 报告、核心 KPI、多张可视化图表与可落地优化建议 |
| 受控只读 Text-to-SQL | `admin_readonly_sql_query` | 仅允许单条 `SELECT/WITH`，严格业务表白名单、禁止 `password` 与 `users` 表 `SELECT *`、自动限制 `LIMIT 50`，双列统计自动生成图表 |
| 前端对话内图表可视化 | [AiChatView.vue](../frontend/src/views/AiChatView.vue) | 通过 `AiMessage.charts_json` 持久化并在气泡内渲染结构化柱状图 |

## 隔离回归

```text
python backend/tests/test_agent_phase6.py
python backend/tests/test_agent_phase5.py
python backend/tests/test_agent_phase4.py
python backend/tests/test_agent_phase3.py
python backend/tests/test_agent_phase2.py
python backend/tests/test_agent_phase1.py
python backend/tests/run_ci_tests.py
npm --prefix frontend run test:smoke
npm --prefix frontend run build
```
