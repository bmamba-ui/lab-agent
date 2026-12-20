# 第五阶段 · 主动式 Agent 与后台任务

## 运行模式演进

```text
用户委托长周期任务（空闲监控 / 候补 / 开始前提醒 / 审核追踪 / 故障预警）
        ↓
创建持久化任务（agent_watch_tasks，带有效期、周期与重试策略）
        ↓
双驱动触发：
  ├─ 事件驱动：取消预约 / 审核通过或拒绝 / 设备改维修 / 实验室关闭实时派发事件
  └─ 定时调度：FastAPI 生命周期后台调度器周期巡检到期任务与补偿事件
        ↓
实时复核资源与业务状态 → 按 dedup_key 唯一索引幂等去重写入站内通知（user_notifications）
        ↓
前端「监控与提醒」抽屉与对话工具展示提醒（默认绝不替用户自动下单）
```

## 核心能力与安全边界

| 能力 | 实现机制 |
|---|---|
| 资源空闲订阅 & 候补 | `slot_watch` 支持单日或长达 30 天多日窗口、人数、时长、时段与设备/实验室关键词；取消/拒绝预约时实时唤醒检查 |
| 预约开始前提醒 | `start_reminder` 按预约开始前 N 分钟精准对齐提醒窗口，若届时仍待审核同步发出风险提醒 |
| 审核结果通知 | `review_watch` 监听单笔或全部待审核预约，管理员审核后立即通知结果与审核意见 |
| 设备故障/实验室关闭预警 | 管理员修改设备为维修或关闭实验室/缩减开放时间时实时推送受影响预约预警；`disruption_watch` 同时附带实时可用替代方案 |
| 长任务持久化与重启续跑 | 所有任务状态、条件 JSON、`next_run_at`、`expires_at`、事件日志均持久化落库 |
| 暂停 / 恢复 / 取消 & 权限隔离 | 对话工具 `manage_proactive_tasks` + REST `/api/ai/tasks/{id}/(pause|resume|cancel|run-now)` 严格校验 `user_id` |
| 消息幂等去重 | `user_notifications.dedup_key` 数据库唯一约束 + Nested Savepoint 防重复事件刷屏 |
| 失败重试与故障隔离 | 指数退避重试（30s → 60s → 120s），超上限标记 `failed` 并通知；事件钩子独立会话隔离，绝不影响主业务提交 |

## 隔离回归

```text
python backend/tests/test_agent_phase5.py
python backend/tests/test_agent_phase4.py
python backend/tests/test_agent_phase3.py
python backend/tests/test_agent_phase2.py
python backend/tests/test_agent_phase1.py
python backend/tests/run_ci_tests.py
npm --prefix frontend run test:smoke
npm --prefix frontend run build
```
