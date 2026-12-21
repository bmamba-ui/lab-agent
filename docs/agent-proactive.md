# 第五 & 第八阶段 · 主动式 Agent、后台任务与 Transactional Outbox 可靠性

## 运行模式演进

```text
业务状态变更（取消预约 / 审核通过或拒绝 / 设备维修 / 实验室关闭）
        ↓  同一个数据库事务（Transactional Outbox）
┌───────────────────────────┐
│ 更新业务表 + 写入事件表     │
│ (proactive_event_logs)    │
└─────────────┬─────────────┘
              ↓  原子提交（回滚则无脏事件，崩溃则留存 pending）
    低延迟即时消费（独立会话隔离）
         ↙          ↘
     处理成功      处理失败（Savepoint 回滚半成品副作用）
        ↓              ↓
    processed     failed + 指数退避（30s→60s→120s→240s）
                       ↓  后台调度器自动补偿重试
                   超限转 dead_letter 待人工排查
```

## 核心能力与安全边界

| 能力 | 实现机制 |
|---|---|
| 资源空闲订阅 & 候补（差集去重 + 冷却期） | `slot_watch` 支持单日或长达 30 天多日窗口；持久化上次可用资源指纹集合 `known_slots` 与通知冷却表 `notified_slots`（默认 30 分钟冷却），仅对新增释放资源差集补发通知，既不漏报新空位也不因频繁抢退刷屏 |
| 预约开始前提醒 | `start_reminder` 按预约开始前 N 分钟精准对齐提醒窗口，若届时仍待审核同步发出风险提醒 |
| 审核结果精准通知 | `review_watch` 监听单笔或全部预约；审核事件通过 `reservation_id` 直达匹配任务即时通知，同时以 `baseline_max_id` + `since` 时间窗作为定时扫描兜底，彻底消除两次轮询间隙漏发且不重复打扰历史记录 |
| 设备故障/实验室关闭预警 | 管理员修改设备为维修或关闭实验室/缩减开放时间时在同事务写入 Outbox 事件并实时推送受影响预约预警；`disruption_watch` 同时附带实时可用替代方案 |
| Transactional Outbox & 退避补偿 | 业务写库与 `proactive_event_logs` 处于同一事务；消费阶段使用 Savepoint 隔离，失败自动按指数退避重试（`retry_count`/`max_retries`/`next_retry_at`），达到上限转 `dead_letter` |
| 长任务持久化与重启续跑 | 所有任务状态、条件 JSON、`next_run_at`、`expires_at`、Outbox 事件日志均持久化落库 |
| 暂停 / 恢复 / 取消 & 权限隔离 | 对话工具 `manage_proactive_tasks` + REST `/api/ai/tasks/{id}/(pause|resume|cancel|run-now)` 严格校验 `user_id` 与操作授权 |
| 消息幂等去重 | `user_notifications.dedup_key` 数据库唯一约束 + Nested Savepoint 防重复事件刷屏 |
| 任务失败重试与故障隔离 | 任务本身与 Outbox 事件均具备指数退避重试与故障隔离，绝不影响主业务提交 |

## 隔离回归

```text
python backend/tests/test_agent_phase8.py
python backend/tests/test_agent_phase5.py
python backend/tests/test_agent_phase4.py
python backend/tests/test_agent_phase3.py
python backend/tests/test_agent_phase2.py
python backend/tests/test_agent_phase1.py
python backend/tests/run_ci_tests.py
npm --prefix frontend run test:smoke
npm --prefix frontend run build
```
