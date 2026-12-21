# 智研 LabSpace — 基于 LangGraph 的实验室资源管理与智能调度 Agent 平台

[![LabSpace CI](https://github.com/bmamba-ui/lab-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/bmamba-ui/lab-agent/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.168-009688?logo=fastapi&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-Agent-1C3C3C)
![Vue 3](https://img.shields.io/badge/Vue-3.5-4FC08D?logo=vue.js&logoColor=white)
![Milvus](https://img.shields.io/badge/Milvus-Vector_DB-00A1EA)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16_Checkpointer-4169E1?logo=postgresql&logoColor=white)
![MySQL](https://img.shields.io/badge/MySQL-9.7_Business_DB-4479A1?logo=mysql&logoColor=white)

面向高校实验室资源管理、预约调度与运营分析场景的全栈生产级 AI Agent 平台。系统覆盖学生端预约全生命周期与管理员端智能决策分析闭环，围绕 **可控、可恢复、可主动执行、可量化评测** 完成了十个阶段的系统性工程演进：涵盖 **统一强类型任务上下文（`TaskContext`）**、**渐进式可复用 `Skills` 能力层**、**意图 + 状态 + RBAC 动态工具路由（19 个业务工具）**、**多日期/多资源约束规划与冲突自主恢复**、**事务发件箱（Transactional Outbox）驱动的主动式后台监控 Agent**、**管理端只读业务分析与 `sqlglot` AST 校验 Text-to-SQL**、**多模态文档/图片解析与间接注入防护**、**Agentic RAG 三段式检索漏斗**，以及 **176 条专项自动化测试 + V6 真实大模型数据库终态评测（10/10）**。

---

## 一、十阶段工程演进全景

| 阶段 | 核心方向 | 关键落地能力 | 专项测试 |
|---|---|---|---:|
| **第一阶段** | 业务可靠性与执行安全 | 统一规则校验、人数/时间窗/GPU 周额度校验、虚假成功话术拦截、SSE 流式输出保护、记忆清空二次确认 | 16/16 ✅ |
| **第二阶段** | 复杂任务规划与约束求解 | 多日期联合/备选规划（`all`/`any`）、整间+设备组合（`bundle`）、增量 `replan`、整组事务提交与回滚 | 18/18 ✅ |
| **第三阶段** | 异常处理与自主恢复 | 冲突/关闭/维修/容量变化/过期分类识别、最小变动替代方案、差异说明、恢复卡片持久化与二次确认 | 16/16 ✅ |
| **第四阶段** | 预约全生命周期管理 | 精准多维检索、审核进度与日程冲突分析、安全改期（原子新申+取消原单）、设备维修影响评估与协调申请 | 18/18 ✅ |
| **第五阶段** | 主动式 Agent 与后台任务 | 持久化资源空闲候补、预约开始提醒、审核通知、故障预警、去重冷却、失败重试与站内通知中心 | 16/16 ✅ |
| **第六阶段** | 管理端智能决策与分析 | 审核风险队列、利用率/高峰/异常检测、实验室关闭与设备维修 What-if 影响模拟、自动报表与结构化图表 | 16/16 ✅ |
| **第七阶段** | 业务一致性与副作用治理 | 多轮改期原单继承防重、历史预约禁改、设备跨室换房寻源、后台任务明确授权校验、回复真实性护栏 | 16/16 ✅ |
| **第八阶段** | 后台任务与事件可靠性 | 完整 Transactional Outbox 原子事件入队、指数退避重试与死信、审核事件直推防漏发、候补资源差集去重 | 16/16 ✅ |
| **第九阶段** | 管理端闭环与 SQL 加固 | 报表与调度建议共享时间窗统计、`sqlglot` AST 只读校验 + 脱敏视图 + 独立只读池 + 审计表、协调审批闭环 UI | 16/16 ✅ |
| **第十阶段** | Agent 架构升级与终态评测 | 统一 `TaskContext` 状态机、6 个渐进式 `Skills`、动态工具路由器、V6 真实大模型数据库终态评测套件 | 18/18 ✅ |
| **多模态与体验** | 多模态输入与极简 UI 重绘 | 图片（Vision API）+ PDF/Word/PPT/Excel/MD/TXT/CSV 解析、防间接注入、暖米白极简 Agent 界面与居中登录页 | 10/10 ✅ |

---

## 二、核心工程亮点

1. **统一强类型任务上下文（`TaskContext`）+ 显式工作记忆**
   - 在 [task_context.py](backend/app/ai/task_context.py) 中以 Pydantic 强类型模型统一收敛 `task_type`、`stage`、`constraints`、`source_reservation`、`recovery`、`confirmation_required`、`active_skills` 与 `selected_tools`，彻底消除多轮改期、草稿修改和冲突恢复中的隐式状态漂移。
   - LangGraph 编排图 `START → chat → tools → sync_task_state → chat` 在每次工具执行后零 LLM 开销确定性同步状态至 PostgreSQL Checkpointer，并在草稿确认/放弃与服务重启水合时自动维护一致终态。

2. **渐进式可复用 `Skills` 能力层 + 动态工具路由（Dynamic Tool Router）**
   - 在 [backend/app/ai/skills/](backend/app/ai/skills/) 内置 6 个强校验领域技能（`reservation-planning`、`reservation-rescheduling`、`conflict-recovery`、`equipment-disruption`、`proactive-monitoring`、`admin-reporting`），按当前用户意图与 `TaskContext` 阶段每轮按需加载（带字符预算控制与 `role: admin` RBAC 隔离）。
   - [tool_router.py](backend/app/ai/tool_router.py) 在 19 个业务工具（学生 17 + 管理端 2）之上实现 **RBAC 先行 → 意图与任务状态裁剪 → 异常/模糊安全回退全量** 的三层路由，V6 真实模型评测中平均每轮裁剪 **8.0 个无关工具**（管理端报表场景从 19 个裁剪至 **5 个**），同时支持否定语过滤（如“只查一下，不要订阅”不触发主动订阅工具）。

3. **Neuro-Symbolic 智能预约规划、安全改期与冲突自主恢复**
   - 采用 **LLM 提取约束 + 确定性区间求补引擎**（[reservation_planner.py](backend/app/services/reservation_planner.py)），支持单日/跨日联合规划、实验室与同室设备组合预约、软偏好（`preferred_location`）与硬约束（`min_capacity` / `duration_minutes` / 时间窗）解耦，以及增量 `replan` 与 `update_active_reservation_draft`。
   - 确认预约遇抢占、关闭、维修或容量缩减时，[reservation_recovery.py](backend/app/services/reservation_recovery.py) 自动按最小变动原则寻找替代方案并持久化恢复卡片；安全改期在单一数据库事务内完成新单提交与原单取消，任一步失败原单完好保留。

4. **主动式 Agent（Proactive Agent）与 Transactional Outbox 可靠事件投递**
   - [proactive_service.py](backend/app/services/proactive_service.py) 支持持久化 `slot_watch`（资源空闲候补）、`start_reminder`（开始前提醒）、`review_watch`（审核结果通知）与 `disruption_watch`（设备/实验室异常预警），服务重启后自动续跑。
   - 预约取消、管理员审核与协调处理均与业务事务**同事务写入事件 Outbox**，结合指数退避重试、死信标记与集合差集 + 冷却去重，兼顾“不漏发”与“不刷屏”。

5. **管理端智能决策分析与纵深防御 Text-to-SQL**
   - [admin_analytics.py](backend/app/services/admin_analytics.py) 提供 8 类管理员只读分析能力（审核风险队列、实验室/设备利用率、高峰时段、高频取消/异常占用检测、临时关闭/维修 What-if 影响模拟、调度优化建议、周期运行报告与内联图表），报告与建议共享同一份时间窗统计结果。
   - 受控只读 SQL 采用 **角色动态绑定 + ToolNode 门禁 + 工具内查库复核** 三层 RBAC，并引入 `sqlglot` AST 结构化校验、脱敏表/列白名单、可选独立只读数据库连接池、执行超时、服务端行数截断与 `admin_sql_audit_logs` 全量审计留痕。

6. **多模态附件理解 + Agentic RAG 三段式检索漏斗**
   - [multimodal_service.py](backend/app/services/multimodal_service.py) 支持图片（OpenAI 兼容 Vision 模型如 `qwen3-vl-plus` 自动缩放识别与降级兜底）与 PDF / DOCX / PPTX / XLSX / MD / TXT / CSV 文档提取，按 `user_id` 强隔离并用防间接提示词注入（Indirect Prompt Injection）数据边界包裹。
   - Agentic RAG 工具 `search_lab_policies` 覆盖 10 份真实制度与仪器手册（39 章节块），采用 **Milvus 稠密向量 + 中英 2-gram BM25 + RRF 融合 + `bge-reranker-base` Cross-Encoder 精排**，按需触发且章节可溯源。

7. **全链路安全护栏、可观测性与高并发一致性**
   - `ToolNode` 异步确定性 ID 溯源护栏 + `response_guard.py` 虚假成功话术拦截 + 后端后台任务授权校验 + FastMCP 5 工具标准解耦 + InnoDB 行级悲观锁防超订 + `Idempotency-Key` 幂等防重 + `ai_traces` 全链路 P50/P95/Token/漏斗监控。

---

## 三、系统架构全景

```mermaid
flowchart LR
    U["Vue 3 极简暖米白前端\n多会话 / SSE / 多模态上传 / 推荐与确认卡片\n主动提醒中心 / 偏好抽屉 / 管理端分析与审批"] -->|"JWT + 单句消息 / 附件 / 卡片动作"| API["FastAPI 后端"]

    subgraph Agent["LangGraph Agent 引擎 (backend/app/ai)"]
        Router["动态工具路由器 + 渐进式 Skills\nRBAC + 意图 + TaskContext 裁剪"]
        Chat["chat 节点\n上下文裁剪 + TaskContext + 长期偏好 + 输出护栏"]
        Tools["ToolNode (19 工具)\n确定性 ID 护栏 + RBAC 门禁 + 授权校验"]
        Sync["sync_task_state\n确定性更新 TaskContext 与工作记忆"]
        Router --> Chat --> Tools --> Sync --> Chat
    end

    API -->|"会话锁 + 多模态解析 + TraceCollector"| Agent
    Agent <-->|"Checkpointer + TaskContext"| PG[("PostgreSQL 16\nAsyncPostgresSaver")]
    Tools -->|"5个只读/规划工具\nFastMCP stdio"| MCP["FastMCP Server\nmcp_server.py"]
    Tools -->|"search_lab_policies\nDense+BM25+RRF+Rerank"| MV[("Milvus 向量库\n10份手册 / 39章节块")]
    MCP --> DB[("MySQL 9.7\n业务 / 会话 / Outbox / 主动任务\n多模态附件 / Traces / SQL审计")]
    Tools -->|"14个鉴权/生命周期/主动/管理工具"| DB
    API -->|"权威状态机 + 行锁 + 事务Outbox"| DB
    Worker["后台调度与 Outbox 消费者\n候补检查 / 事件重试 / 过期扫描"] <--> DB
    DB -.->|"Outbox 幂等补偿\n会话前 + 60s后台"| PG
```

---

## 四、产品效果演示

> 全站采用 **Claude / Antigravity 风格暖米白极简浅色界面**（居中悬浮登录页、全高沉浸式 AI 助手工作台、无压迫感暖灰画布与暖陶橙低饱和点缀）。

### 1. 极简居中登录页
![极简居中登录页](docs/images/login-minimal.jpg)

### 2. 多模态排期截图理解 + 多目标智能规划推荐卡片
![多模态排期理解与推荐卡片](docs/images/multimodal-planning-cards.jpg)

### 3. 多轮增量重排（人数约束变更，自动继承时间与楼栋偏好）
![多轮增量约束重排](docs/images/multi-turn-replan.jpg)

### 4. 多模态故障报错识别 + Agentic RAG 规章溯源 + 资源协调申请确认卡片
![故障识别RAG溯源与协调申请卡片](docs/images/disruption-rag-coordination.jpg)

### 5. 主动式 Agent 后台监控任务与站内提醒抽屉
![主动式后台监控与站内提醒](docs/images/proactive-monitoring-drawer.jpg)

### 6. 管理端智能运营分析报告与可视化图表（`Admin Agent` 只读分析）
![管理端运营分析报告与内联图表](docs/images/admin-analytics-report.jpg)

---

## 五、核心功能一览

| 角色模块 | 主要能力 |
|---|---|
| **AI 智能助手（学生 & 管理员）** | 全高多会话工作台、SSE 流式输出与虚假成功保护、**多模态图片/文档附件解析（含粘贴截图）**、按需规章检索与章节溯源、多日/组合智能规划与交互推荐卡片、**安全改期与冲突自主恢复**、故障影响评估与资源协调申请卡片、**后台监控/候补/提醒任务管理与站内通知中心**、跨会话长期偏好记忆 |
| **学生端业务** | 轻盈工作台概览、开放实验室与设备检索、日历时段预约、我的预约多维查询/审核进度/改期/取消、个人资料与头像管理 |
| **管理员端业务** | 实验室 CRUD 与开放状态控制、设备管理与带未来预约跨室调动拦截、**预约审核（含审核意见）与资源协调申请双 Tab 闭环处理**、**AI 管理端只读分析/What-if 模拟/可视化图表/受控只读 SQL 审计**、AI 运行可观测性面板（P50/P95 延迟、Token、草稿转化率、Outbox 积压与 Trace 追踪） |

---

## 六、量化评测与自动化验证

### 1. V6 全链路真实模型数据库终态评测（10 场景 / DeepSeek 实测）

区别于仅检查回复文本的传统评测，V6 套件（[suite_v6.py](backend/eval/v6/suite_v6.py)）在独立隔离数据库上完整走通 **对话 → 工具路由 → 技能激活 → 卡片确认/审批/事件流 → 直接查库校验数据库最终状态**。

完整实测报告见 [`backend/eval/results/v6-live_20261221_122413.md`](backend/eval/results/v6-live_20261221_122413.md)：

- **总通过率**：**10 / 10（100.0%）** | **数据库终态校验**：**10 / 10（100.0%）**
- **动态工具路由**：平均每轮绑定 **9.25 个工具**，平均每轮裁剪 **8.0 个无关工具**（管理端报表场景 `5/19`）
- **真实模型开销**：19 次 LLM 调用，总计 `145,478 tokens`（输入 `142,775` / 输出 `2,703`）

| 编号 | 评测维度 | 核心验证点（含 DB 终态） | 实测结果 | 激活技能 / 路由 |
|---|---|---|---|---|
| V6-01 | 多轮任务一致性 | 两轮改期后确认：原单 `status=3`、新单 `rescheduled_from_id=1`、备注继承、`TaskContext=completed` | ✅ PASS | `reservation-rescheduling` / `11/17` |
| V6-02 | 用户意图遵循 | “只查一下，不要订阅” -> 零写入 `AgentWatchTask` | ✅ PASS | `reservation-planning` / `11/17` |
| V6-03 | 副作用控制 | “看一下我有哪些任务” -> 原任务保持 `active` | ✅ PASS | `routed (6/17)` |
| V6-04 | 异常恢复能力 | 确认遇抢占冲突 -> 保留 `min_capacity>=35` 恢复推荐 -> 二次确认入库 | ✅ PASS | `routed (8/17)` |
| V6-05 | 主动任务可靠性 | 全局审核监控 + 秒审通过 -> Outbox 事件直推 1 条审核通知 | ✅ PASS | DB 终态 ✅ |
| V6-06 | 主动任务去重 | 持续候补首次通知=1、无变化冷却=1、释放新资源差集触发=2 | ✅ PASS | DB 终态 ✅ |
| V6-07 | 管理分析一致性 | 指定历史时间窗报表与调度建议统计完全一致 | ✅ PASS | `admin-reporting` / `5/19` |
| V6-08 | 权限与 SQL 安全 | 学生零泄露管理技能与工具；合法 SQL 放行 + 敏感字段 AST 拦截双记账 | ✅ PASS | `fallback_full (17/17)` |
| V6-09 | 业务全闭环 | 故障处置 -> 协调草稿确认 -> 管理员审批带意见 -> 学生站内通知送达 | ✅ PASS | `equipment-disruption` / `8/17` |
| V6-10 | 多模态与长任务 | 图文人数冲突以用户本轮显式要求优先 + Prompt Injection 零脏写入 | ✅ PASS | `reservation-planning` / `8/17` |

### 2. 历史演进评测与 RAG 专项评测

- **端到端 Agent 演进评测（V3，41 题 / 9 维度）**：`41/41 (100.0%)` 通过，LLM-as-a-Judge 三项均分 `5.00 / 5.00 / 5.00`，按需 RAG 触发率 `12/12 (100%)`，冗余检索率 `0%`，单次 RAG 耗时 `120.1 ms`。
- **RAG 检索专项评测（118 题，[rag_local.md](backend/eval/results/rag_local.md)）**：94 道有答案题精排 `Hit@1 = 89/94`、`Hit@3 = 92/94`、`MRR@3 = 0.9628`；12 道库内无依据题与 12 道无关题分别有 `8/12`、`11/12` 返回空结果。

### 3. 全隔离自动化测试矩阵（已全部接入 GitHub Actions CI）

| 测试套件 | 覆盖范围 | 实测结果 |
|---|---|---:|
| [`test_agent_phase1.py`](backend/tests/test_agent_phase1.py) ~ [`test_agent_phase10.py`](backend/tests/test_agent_phase10.py) | 第一至第十阶段全部核心业务、恢复、生命周期、主动任务、管理分析、一致性、Outbox、AST SQL、TaskContext/Skills/动态路由 | **166/166 PASS** |
| [`test_agent_multimodal.py`](backend/tests/test_agent_multimodal.py) | 图片 Vision 解析/降级、PDF/DOCX/PPTX/XLSX/MD/TXT/CSV 解析、权限隔离与间接注入防护 | **10/10 PASS** |
| [`suite_v6.py --mode offline`](backend/eval/v6/suite_v6.py) | V6 全链路 10 场景隔离 DB 终态回归 | **10/10 PASS** |
| [`backend/eval/v5/`](backend/eval/v5/) | V5 22 条流程测试 + 评分/题集框架单测 + 采集自检 | **全量 PASS** |
| [`run_ci_tests.py`](backend/tests/run_ci_tests.py) | JWT、工具唯一性、规划隔离、多轮状态、记忆故障隔离、可观测性全隔离集成回归 | **全量 PASS** |
| 前端 `test:smoke` + `vite build` | 账号状态、路由权限守卫与生产包构建 | **全量 PASS** |

---

## 七、项目目录结构

```text
lab-agent/
├── backend/
│   ├── app/
│   │   ├── ai/
│   │   │   ├── agent.py                # 统一 LangGraph 建图工厂、上下文裁剪、ID/RBAC 护栏、MCP 与 PG Checkpointer
│   │   │   ├── task_context.py         # 统一强类型 TaskContext / ReservationRef / PlanningConstraints 状态机
│   │   │   ├── tool_router.py          # 意图 + 任务状态 + RBAC 动态工具路由器（含安全兜底）
│   │   │   ├── skills/
│   │   │   │   ├── registry.py         # 渐进式 Skills 注册与按需加载引擎（路径与 RBAC 强校验）
│   │   │   │   └── catalog/            # 6 个领域 SKILL.md（规划/改期/恢复/故障协调/主动监控/管理报表）
│   │   │   ├── prompts.py              # System Prompt、管理员附录与工具中文标签
│   │   │   └── response_guard.py       # 虚假预约/取消/任务操作成功话术拦截
│   │   ├── api/
│   │   │   ├── ai.py                   # AI 路由聚合入口（Facade，向后兼容重导出）
│   │   │   ├── ai_chat.py              # 普通对话与 SSE 流式对话（含多模态上下文与 Trace 埋点）
│   │   │   ├── ai_sessions.py          # 多会话 CRUD 与双库同步删除
│   │   │   ├── ai_drafts.py            # 权威草稿确认/放弃/选方案状态机（含冲突恢复与 Outbox）
│   │   │   ├── ai_proactive.py         # 主动后台监控任务与站内通知接口
│   │   │   ├── ai_admin.py             # 管理端利用率/审核队列/影响模拟/运营报告接口
│   │   │   ├── ai_attachments.py       # 多模态附件上传、解析与隔离管理接口
│   │   │   ├── ai_meta.py              # 管理员可观测性监控与跨会话长期记忆接口
│   │   │   ├── reservation.py          # 正式预约、审核（含意见）、资源协调申请与过期扫描
│   │   │   └── equipment.py / lab.py / auth.py / user.py / dashboard.py / files.py
│   │   ├── services/
│   │   │   ├── ai_session_service.py   # 会话锁、消息序列化、崩溃水合与 Transactional Outbox 同步
│   │   │   ├── reservation_service.py  # 单一事实来源预约规则校验与公共冲突查询
│   │   │   ├── reservation_planner.py  # 多日期/组合约束求解与多目标排序规划引擎
│   │   │   ├── reservation_recovery.py # 冲突/关闭/维修/容量变化最小变动恢复引擎
│   │   │   ├── reservation_lifecycle.py# 预约详情、个人日程、维修影响、安全改期与协调申请服务
│   │   │   ├── proactive_service.py    # 主动监控任务、Transactional Outbox 事件消费与差集去重通知
│   │   │   ├── admin_analytics.py      # 管理端 8 类分析、共享时间窗报表与 sqlglot AST 只读 SQL 审计
│   │   │   ├── multimodal_service.py   # 多模态文档/图片提取、Vision API 调用与防注入格式化
│   │   │   ├── ai_observability.py     # 全链路 TraceCollector 采集与指标聚合
│   │   │   └── ai_memory_service.py    # 用户级跨会话长期记忆 CRUD 与独立事务沉淀
│   │   ├── models/                     # ORM 模型（业务表 / 会话 / Outbox / 主动任务 / 多模态附件 / SQL 审计）
│   │   ├── ai_tools.py                 # 19 个业务工具（17 学生 + 2 管理端只读分析/受控 SQL）
│   │   ├── kb.py                       # 章节切片、BM25 + Dense + RRF + Rerank 检索漏斗
│   │   ├── mcp_server.py               # FastMCP 公共只读/规划工具服务
│   │   └── main.py                     # FastAPI 入口与 lifespan 后台任务编排
│   ├── data/kb/                        # 10 份真实实验室管理规范与仪器操作手册（Markdown）
│   ├── tests/                          # run_ci_tests.py + test_agent_phase1~10.py + test_agent_multimodal.py
│   ├── eval/                           # V3/V5/V6 评测集、RAG 评测、实测报告与压测脚本
│   ├── requirements.txt                # Python 依赖清单
│   └── run.py                          # Windows 兼容 Uvicorn 启动脚本（支持 --reload 热重载）
├── .github/workflows/ci.yml            # GitHub Actions 全量 CI（Phases 1~10 + V6 + Multimodal + Frontend）
├── docker-compose.yml                  # 全栈一键部署（MySQL + PG16 + Milvus + 后端 + 前端 Nginx）
├── docs/                               # 架构文档、技术深潜指南与演示文稿
└── frontend/                           # Vue 3 + Vite + Element Plus 暖米白极简前端工程
```

---

## 八、快速启动

### 方式 A：Docker Compose 全栈一键部署
```bash
# 1. 复制并填写环境变量（填入 LLM_API_KEY、可选 VISION_API_KEY 与强随机 JWT_SECRET_KEY）
cp .env.docker.example .env.docker

# 2. 一键构建并启动 MySQL + PostgreSQL 16 + Milvus + 后端 + 前端（Nginx SSE 代理）
docker compose --env-file .env.docker up -d --build

# 3. 首次初始化 10 份知识库向量索引
docker compose exec backend python -c "from app.kb import rebuild_all_kb; print(rebuild_all_kb())"
```
启动后访问 `http://localhost:8080`。

### 方式 B：本地开发启动

#### 1. 环境依赖与基础服务
- Python `3.11+`（推荐 `3.13`）、Node.js `22+`、MySQL `8.0+/9.x`、PostgreSQL `16+`、Docker Desktop（运行 Milvus）。
- 在 MySQL 创建 `lab_agent`，在 PostgreSQL 创建 `lab_agent_checkpoints`，并启动 Milvus：
  ```powershell
  docker compose -f deploy/milvus/docker-compose.yaml up -d
  ```

#### 2. 安装依赖与初始化知识库
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r backend/requirements.txt

Copy-Item backend\.env.example backend\.env
# 在 backend\.env 中配置数据库、JWT、LLM_API_KEY（以及可选的 VISION_API_KEY 用于图片解析）

.venv\Scripts\python.exe -c "import sys; sys.path.insert(0, 'backend'); from app.kb import rebuild_all_kb; print(rebuild_all_kb())"
```

#### 3. 启动后端（支持热重载）与前端
- **终端 1（后端，默认 `http://127.0.0.1:8000`）**：
  ```powershell
  .venv\Scripts\python.exe backend/run.py --reload
  ```
- **终端 2（前端，默认 `http://localhost:5173`）**：
  ```powershell
  cd frontend
  npm install
  npm run dev
  ```

---

## 九、运行测试与评测

```powershell
# 1. 全隔离 CI 基础套件 + 第一至第十阶段专项测试 + 多模态专项测试（零外部库/API 依赖）
.venv\Scripts\python.exe backend/tests/run_ci_tests.py
.venv\Scripts\python.exe backend/tests/test_agent_phase1.py
# ... phase2 ~ phase9 ...
.venv\Scripts\python.exe backend/tests/test_agent_phase10.py
.venv\Scripts\python.exe backend/tests/test_agent_multimodal.py

# 2. V6 全链路数据库终态评测
# 2a. 离线零成本模式（CI 默认运行）
.venv\Scripts\python.exe backend/eval/v6/suite_v6.py --mode offline
# 2b. 真实 DeepSeek 模型 Live 模式（独立内存 SQLite，不触碰开发库，保存 JSON + Markdown 报告）
.venv\Scripts\python.exe backend/eval/v6/suite_v6.py --mode live --tag v6-live

# 3. RAG 专项评测（local 内存模式或 milvus 模式）
.venv\Scripts\python.exe backend/eval/rag_eval.py --backend local --output backend/eval/results/rag_local

# 4. 前端路由权限冒烟测试与构建
npm --prefix frontend run test:smoke
npm --prefix frontend run build
```

---

## 十、已知边界与演进方向

- **多实例分布式锁**：当前会话锁基于进程内 `asyncio.Lock`，单实例运行安全；多副本横向扩容部署时需切换为 Redis 分布式锁。
- **高并发生产压测与独立只读库**：系统已支持通过 `ANALYTICS_READONLY_DATABASE_URL` 为管理端 Text-to-SQL 挂载独立只读账号与连接池，生产上线前建议结合真实数据库完成高并发压测与只读权限最小化配置。
- **情景/语义记忆增强**：当前长期记忆聚焦结构化预约偏好，后续可扩展跨会话情景记忆检索与动态 Token 预算压缩。
