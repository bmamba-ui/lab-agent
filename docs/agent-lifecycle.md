# 第四阶段 · 预约全生命周期管理

## 覆盖范围

在原有「预约前查询/规划/提交 + 冲突恢复」的基础上，第四阶段补齐预约提交后的全生命周期能力，所有工具严格执行当前登录用户权限隔离，所有变更动作均走草稿确认与幂等事务：

| 能力 | 实现入口 | 核心机制 |
|---|---|---|
| 精准预约查询 | `get_my_reservation` & `/api/reservation/my` | 支持按编号、状态、实验室/设备关键词、日期范围筛选与统一排序，同时返回实验室/设备实时状态和异常标记 |
| 审核进度追踪与详情分析 | `analyze_my_reservations(focus="detail")` | 解释待审核等待时长、审核老师工作日时段、GPU 特殊申请提示、管理员拒绝说明（`review_remark`）及关联协调单 |
| 个人日程管理 | `analyze_my_reservations(focus="schedule")` | 按时间顺序汇总未来一周/一个月/指定区间预约，统计总时长并自动标注时间冲突与资源异常 |
| 预约冲突分析 | `analyze_my_reservations(focus="conflicts")` | 识别本人多笔有效预约的时间重叠，自动区分「同室整间+设备配套组合」与「真实跨场地/跨资源冲突」 |
| 设备维修与异常影响分析 | `analyze_my_reservations(focus="impacts")` | 扫描未结束有效预约是否受设备维修、数量不足、调动、实验室关闭或开放时间变更影响，并自动计算带 `reschedule_from` 的最小变动替代方案 |
| 预约改期与资源变更 | `prepare_reschedule_reservation` + `confirm-draft` | 绝不提前取消旧单；校验冲突和 GPU 周额度时自动排除原单自身占用；确认时单事务原子提交新申请（写入 `rescheduled_from_id`）并取消旧单，冲突时原单完好无损并触发 Phase 3 恢复流 |
| 资源协调与特殊权限申请 | `prepare_coordination_request` + `/api/reservation/coordination*` | 生成 `coordinationDraft` 确认卡片，用户确认后幂等写入 `coordination_requests` 表并交由管理员处理；输出护栏拦截“已换机/已批准”虚假话术 |
| 预约历史分析 | `analyze_my_reservations(focus="history")` | 统计指定周期内的状态分布、通过率/取消率、累计时长、常用实验室/设备与偏好时段 |
| 跨轮指代消解 | [agent.py](../backend/app/ai/agent.py) `recent_reservations` | 确定性同步最近查询/分析过的本人预约摘要到工作记忆，支持跨轮“把刚才那条改到周五”精准定位 |

## 隔离回归

```text
python backend/tests/test_agent_phase4.py
python backend/tests/test_agent_phase1.py
python backend/tests/test_agent_phase2.py
python backend/tests/test_agent_phase3.py
python backend/tests/run_ci_tests.py
python backend/eval/v5/flows.py
npm --prefix frontend run test:smoke
npm --prefix frontend run build
```
