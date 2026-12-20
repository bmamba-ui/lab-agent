# 第二阶段 · 跨日期与组合预约

## 从一句话到四笔申请

以下日期使用隔离测试的固定时钟。实际使用时请选择未来的日期。

> 19 日和 20 日都要同一间能坐 34 人的实验室，还要同时预约里面的分析仪。每次 90 分钟，下午两点到四点之间，优先西楼。

模型通过 `recommend_reservation_slots` 提取约束。单日仍可传 `reservation_date`，多日传 `reservation_dates`，两者互斥。

```json
{
  "resource_type": "bundle",
  "equipment_keyword": "分析仪",
  "reservation_dates": ["2026-12-19", "2026-12-20"],
  "date_mode": "all",
  "same_resource": true,
  "min_capacity": 34,
  "duration_minutes": 90,
  "earliest_start": "14:00",
  "latest_end": "16:00",
  "preferred_location": "西楼"
}
```

1. [规划服务](../backend/app/services/reservation_planner.py) 分日查开放的实验室和可用设备。整间和设备的占用分别查询，扣除两类占用的并集。只约设备仍按设备自身的占用计算。
2. 每天都要同一资源时，先按实验室和设备 ID 求交集，再排序和截取。要求相同起点时，扣除所有日期的占用并集。某一天无解时，返回逐日可用情况，不创建部分预约。
3. 方案先满足人数、时长和开放窗口。排序依次比较累计时间偏差、未命中位置偏好的天数、剩余容量、已有占用和开始时间。任选一天时，只要展示名额足够，就会给每个有解日期至少保留一个候选。
4. [Agent](../backend/app/ai/agent.py) 将本次条件保存在工作记忆中。工具结果的 `planning` 含版本、查询条件和逐日可用情况，`recommendations` 中每张多日卡片的 `sessions` 包含每天的资源和时段。展示序号可变，选择应使用本版的 `candidate_id`。
5. 选择卡片后，[预约服务](../backend/app/services/reservation_service.py) 将两天的组合拆成四条 `reservationDraft.items`，分别对应整间和设备。此时业务表中没有新增预约。
6. 用户确认整组后，[确认接口](../backend/app/api/ai_drafts.py) 锁定草稿与资源，重新检查每条明细和 GPU 周额度，在同一事务内写入预约、幂等记录和回执。任一项失败，整组不提交。重复点击返回同一组编号。返回的 `reservations` 是完整明细，`reservation` 为兼容原单笔接口保留第一笔。

## 如何表达局部修改

| 用户要求 | 工具与参数 | 行为 |
|---|---|---|
| 两天任选一天 | 规划工具传 `date_mode="any"` | 每个候选只覆盖一天 |
| 每天都要，允许换房 | 规划工具传 `date_mode="all", same_resource=false` | 允许每天使用不同资源，按整组评分 |
| 同一实验室每天同一时段 | 规划工具传 `same_resource=true, same_time=true` | 搜索所有日期的共同空闲窗口 |
| 只改为 38 人 | 规划工具传 `replan=true, min_capacity=38` | 保留其余条件，实时重算并替换旧卡片 |
| 选定前指定第二天的时间 | 规划工具传 `replan=true, day_starts={"2026-12-20":"14:30"}` | 合并分日起点，仍须符合原始时间窗 |
| 选定后只改第二天 | `update_active_reservation_draft(edit_date="2026-12-20", start_time="14:30")` | 同时调整当天整间和设备，其他明细不变，整组复核后生成新草稿 |
| 全组推迟半小时 | `update_active_reservation_draft(shift_minutes=30)` | 任一时段越界或冲突，保留原草稿 |

显式重排成功执行后，即使新条件无解，也会停用旧候选和旧草稿。可继续修改条件。缺少唯一可恢复的原规划时，Agent 应先澄清。会话条件由图的工具调用层合并，独立使用 MCP 规划函数时需提供完整条件。

## 当前边界

- 每次最多 7 个不同日期、8 张候选卡片，每日一场、统一时长。组合包含一间实验室和一台同室设备。跨日固定同一时段目前要求固定资源。
- 批量提交使用一个数据库事务，审核和后续取消仍按预约编号逐笔进行。组合提交不自动学习其中某个房间或设备为用户偏好。
- 沿用会话消息的 JSON 字段。新版可读取旧版推荐数组。部署时应同步更新后端、MCP 服务和前端，确保用户能看到整组明细。
- 这是预约领域的任务拆解。真实模型提取条件的准确率、真实数据库并发锁行为需要单独评测。

## 隔离回归

在项目根目录使用已安装后端依赖的 Python 环境运行下列命令。专项测试使用脚本化模型、SQLite 内存数据库和 MemorySaver。

```text
python backend/tests/test_agent_phase2.py
python backend/tests/test_agent_phase1.py
python backend/eval/v5/flows.py
python backend/tests/run_ci_tests.py
npm --prefix frontend run test:smoke
npm --prefix frontend run build
```

