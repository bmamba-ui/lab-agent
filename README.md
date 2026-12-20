# 智研 LabSpace — 基于 LangGraph 的实验室预约与智能管理 Agent 平台

[![LabSpace CI](https://github.com/bmamba-ui/lab-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/bmamba-ui/lab-agent/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.168-009688?logo=fastapi&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-Agent-1C3C3C)
![Vue 3](https://img.shields.io/badge/Vue-3.5-4FC08D?logo=vue.js&logoColor=white)
![Milvus](https://img.shields.io/badge/Milvus-Vector_DB-00A1EA)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16_Checkpointer-4169E1?logo=postgresql&logoColor=white)
![MySQL](https://img.shields.io/badge/MySQL-9.7_Business_DB-4479A1?logo=mysql&logoColor=white)

面向高校实验室资源管理与预约场景的全栈 AI Agent 平台。系统覆盖实验室/设备管理、预约审批与数据看板等完整业务闭环，并围绕 **生产级可控 Agent 工程化落地** 进行了系统性构建：涵盖 **Agentic RAG 三段式检索漏斗**、**Neuro-Symbolic 智能预约规划与交互式推荐卡片**、**显式多轮任务状态管理**、**用户级跨会话长期记忆**、**轻量级全链路可观测性监控**、**确定性 ID 溯源护栏与 FastMCP 解耦**、**PostgreSQL + MySQL 双库持久化与 Transactional Outbox 幂等补偿**，以及 **InnoDB 行级悲观锁防超订**与 **9 维度 41 题自动化评测体系**。

---

## 一、核心工程亮点

1. **Agentic RAG + 三段式检索漏斗**
   - 内置 10 份真实实验室管理规范与大型仪器操作手册（按 Markdown 章节结构化切片为 39 个语义块，注入 `【文档｜章节】` 上下文前缀）。
   - 采用 **Milvus 稠密向量 + 中英 2-gram BM25 + RRF 融合 + Cross-Encoder（`bge-reranker-base`）精排**。检索专项评测覆盖 10 份文档的 39 个章节，单独统计库内无答案与无关提问的空结果率。
   - 重构为 Agent 按需调用的检索工具 `search_lab_policies`，支持自主改写 Query 与章节级溯源，端到端冗余 RAG 率由 `100%` 降至 `0%`。

2. **Neuro-Symbolic 智能预约规划 + 结构化推荐卡片**
   - 针对“跨室找可用 RTX4090”“按人数找空闲实验室”“时段冲突找最近备选”等开放式约束场景，采用 **LLM 提取约束 + 确定性区间求补引擎**（[reservation_planner.py](backend/app/services/reservation_planner.py)），单次批量查询零 N+1，支持当天分钟级回退与多目标可解释排序（时间偏移最小 → 容量最贴合 → 当天更不拥挤），与正式预约共用单一事实来源校验服务。
   - 前端将规划方案渲染为可一键点击的**结构化推荐卡片**，用户点击「选择此方案」后经 `POST /api/ai/messages/{id}/select-recommendation` 实时复核可用性并 **0 LLM 开销**直接生成权威待确认草稿卡片。

3. **显式多轮任务状态管理（Working Memory）**
   - 在 LangGraph `ChatState` 中维护显式任务状态（`active_task`、`active_draft`、`recommendations`、`constraints`），编排图扩展为 `START → chat → tools → sync_task_state → chat`，由零 LLM 开销的确定性后置节点自动同步状态至 PostgreSQL Checkpointer。
   - 提供 `update_active_reservation_draft` 工具，支持从推荐方案直选（`recommendation_rank`）、确定性时间平移（如“往后推半小时”→ `shift_minutes=30`）与备注增量修改；**前端点击推荐卡片与聊天打字修改共享同一份状态**，旧待确认草稿自动标记 `superseded` 防止误确认。

4. **用户级跨会话长期记忆（Long-Term Memory）**
   - 新增按 `user_id` 强隔离的 `ai_user_memories` 偏好画像表，支持在 AI 助手「偏好记忆」抽屉或对话内 `manage_user_memory` 工具随时查看、修改、启停与一键清空；用户确认提交预约时自动沉淀常用实验室、设备、时段与时长。
   - 每轮按当前账号读取偏好。询问本人偏好时可直接使用已加载的结果，空记录会标明尚未设置，关闭记忆时不注入偏好。读取失败或用户要求复核时再调用 `get`。预约前仍需实时核验资源与冲突。

5. **轻量级 Agent 全链路可观测性**
   - 内置 `ai_traces` 链路表与零侵入 `TraceCollector`（采集异常静默降级不阻塞对话），自动记录每次请求的 `trace_id`、TTFT、总耗时、LLM 调用次数、Token、工具耗时与报错、确定性护栏命中、RAG 检索质量及草稿产出。
   - 提供管理员专用聚合接口（`GET /api/ai/observability/summary` & `/traces`）与工作台可视化面板，实时监控 P50/P95 延迟、草稿确认率/放弃率/迭代数与 Outbox 同步积压。

6. **确定性护栏、MCP 解耦、双库 Outbox 与高并发一致性**
   - LangGraph `ToolNode` `awrap_tool_call` 实现**确定性 ID 溯源护栏**；5 个公共只读/规划工具抽离为标准 **FastMCP Server**（共 12 个唯一工具）；视图级上下文裁剪使 6 轮压测单次输入 Token 降 **36.1%**。
   - 预约提交采用 **InnoDB 资源粒度行级悲观锁 + 当前读冲突校验**（设备按 `equipment_id` 判冲突并拦截带未来预约的跨室调动）与 `Idempotency-Key` 幂等防重；草稿确认走统一会话锁 + 单向状态机 + **Transactional Outbox**（固定消息 ID `outbox_{id}` + `state_patch_json` 原子清状态 + 60s 后台补偿 + 去重上下文兜底）。

---

## 二、系统架构全景

```mermaid
flowchart LR
    U["Vue 3 前端\n多会话栏 / SSE / 推荐卡片 / 偏好抽屉 / 监控面板"] -->|"JWT + 单句消息 / 卡片动作"| API["FastAPI 后端"]

    subgraph Agent["LangGraph Agent 引擎 (backend/app/ai)"]
        Chat["chat 节点\n上下文裁剪 + 工作记忆 + 长期偏好"]
        Tools["ToolNode\n异步确定性ID护栏 awrap_tool_call"]
        Sync["sync_task_state\n确定性任务状态同步节点"]
        Chat --> Tools --> Sync --> Chat
    end

    API -->|"会话鉴权 + 统一会话锁 + TraceCollector"| Agent
    Agent <-->|"Checkpointer + Working Memory"| PG[("PostgreSQL 16\nAsyncPostgresSaver")]
    Tools -->|"5个公共只读/规划工具\nFastMCP stdio 协议"| MCP["FastMCP Server\nmcp_server.py"]
    Tools -->|"search_lab_policies\nDense+BM25+RRF+Rerank"| MV[("Milvus 向量库\n10份手册 / 39章节块")]
    MCP --> DB[("MySQL 9.7\n业务 / 会话 / Outbox / Traces / Memory")]
    Tools -->|"7个鉴权/草稿/记忆/检索工具"| DB
    API -->|"权威状态机 + 行锁 + 自动学偏好 + Trace落库"| DB
    DB -.->|"固定ID outbox_{id} + state_patch_json\n会话前 + 60s后台 + 去重兜底"| PG
```

---

## 三、产品效果演示

### 1. 跨实验室智能规划 + 结构化交互推荐卡片（一键选方案零 LLM 开销）
![结构化智能推荐卡片](docs/images/smart-recommendation-cards.jpg)

### 2. 多重约束求解（容量最贴合排序 + 自动绕开已占时段）
![容量约束与冲突绕开规划](docs/images/capacity-conflict-planning.png)

### 3. 时段冲突拦截 + 最近首尾相接备选推荐
![冲突拦截与备选推荐](docs/images/conflict-alternative-slots.png)

---

## 四、核心功能一览

| 模块 | 主要能力 |
|---|---|
| **AI 智能助手** | 多会话创建/重命名/删除（双库同步清理）、SSE 流式输出与停止生成、按需规章手册问答与章节溯源、多跳实验室/设备/占用查询、约束求解式智能预约规划、交互式推荐卡片一键选方案、**多轮连续改时间/改备注工作记忆**、**跨会话长期偏好抽屉与对话管理**、预约/取消待确认卡片人机闭环 |
| **学生端业务** | 工作台概览、开放实验室与设备检索、日历时段预约、我的预约列表查询与取消、个人资料与头像上传 |
| **管理员端业务** | 实验室 CRUD 与开放状态管理、设备管理与跨室调动安全校验、预约审核（通过/拒绝）与过期自动扫描、统计看板、**AI Agent 运行可观测性面板（P50/P95 延迟、Token、草稿转化率、Outbox 积压与近期 Trace 追踪）** |

---

## 五、量化评测与自动化验证

### 1. 端到端 Agent 演进评测（9 维度 / 41 题，规则断言 + LLM-as-a-Judge）

覆盖 9 个维度：`rag_qa`(12)、`boundary_chat`(3)、`tool_query`(5)、`business_rules`(5)、`action_draft`(4)、`clarification`(3)、`multi_turn`(3)、`security`(3)、`planning`(3)。所有测试日期均支持动态占位符自动适配。

| 指标 | v0 基线（30题） | v1 性能优化（30题） | v2 Agentic RAG（38题） | **v3 智能规划+推荐卡片（41题）** |
|---|---:|---:|---:|---:|
| 综合通过率（规则 + Judge） | 30/30 (599字假库) | 30/30 | 37/38 (97.4%)* | **41/41 (100.0%)** |
| 确定性规则通过率 | 100.0% | 100.0% | 97.4% | **41/41 (100.0%)** |
| LLM-as-a-Judge 三项均分 | — | — | — | **5.00 / 5.00 / 5.00** |
| 按需 RAG 触发率 | 强制全查 | 强制全查 | 12/12 (100.0%) | **12/12 (100.0%)** |
| 冗余 RAG 检索率 | 26/26 (100.0%) | 26/26 (100.0%) | 0/26 (0.0%) | **0/29 (0.0%)** |
| 单次 RAG 检索平均耗时 | — | — | — | **120.1 ms** |
| 41 题总 Token（精简前后对比） | — | — | — | `415,617` → **`382,741 (-7.9%)`** |
| 模型冷启动 / 预热耗时 | 33.5 s | 0.46 s | 3.35 s | **~2.6～4.0 s**（含 1.1GB 精排模型） |

> *注：`v2` 首次 37/38 是因 `CTX-01` 跨午夜日期硬编码导致；改为动态未来日期占位符后，`v3-opt-cards` 达成 41/41 (100.0%) 全通过。详细报告见 [`backend/eval/results/`](backend/eval/results/)。

### 2. RAG 检索专项评测（118 题）

[题库](backend/eval/rag_cases.json)保留 16 道历史题，并给每个章节增加直接提问和口语改写各 1 题，共 94 道有答案题。另有 12 道业务相关但缺少依据的问题和 12 道无关问题。对内容重复的预约冲突规则，允许两个等价章节。

[本地逐题报告](backend/eval/results/rag_local.md)使用本地 BGE 模型和内存余弦检索。按线上参数两路各召回 10 条，融合后精排 5 条，模型仅应用一次 Sigmoid，以 0.05 过滤，最多返回 3 条。精排 Hit@1 为 89/94，Hit@3 为 92/94，MRR@3 为 0.9628。两类负例分别有 8/12 和 11/12 返回空结果。复现部署环境请使用 Milvus 模式。

Hit 和 MRR 只计算有答案题。负例有返回时仍需核对最终回答是否有依据。`run_eval.py` 另行检查检索工具执行、参考章节、关键事实及无依据的处罚数字。

#### 历史对照（原 16 题及 1 道食堂问题，修正精排分数前）

| 检索阶段 | Hit@1 | Hit@3 | MRR | 无关噪音过滤 |
|---|---:|---:|---:|---|
| Stage 1：纯向量检索（Dense） | 14/16 (87.5%) | 16/16 (100%) | 0.9375 | 返回 3 条噪音 ❌ |
| Stage 2：混合检索（Dense + BM25 + RRF） | 15/16 (93.8%) | 16/16 (100%) | 0.9688 | 返回 0 条 ✅ |
| Stage 3：混合检索 + Cross-Encoder Rerank | **16/16 (100.0%)** | **16/16 (100%)** | **1.0000** | 返回 0 条 ✅ |

### 3. 工程可靠性与性能专项回归

| 验证脚本 | 核心验证项 | 实测结果 |
|---|---|---|
| [`test_planner.py`](backend/eval/test_planner.py) | 跨室选设备 / 容量贴合排序 / 冲突绕开 / 冲突隔离 / 单一校验一致性 / ID 护栏 / 当天分钟级回退 | **7/7 PASS（0 跳过）** |
| [`test_task_state.py`](backend/eval/test_task_state.py) | 规划落盘 PG / 卡片选方案同步 / 推迟 30m / 过期草稿 `superseded` 拦截 / 改备注 / Outbox 清状态 / 文本直选 | **7/7 PASS** |
| [`test_consistency_fixes.py`](backend/eval/test_consistency_fixes.py) | 设备跨室调动防重 / 会话锁 409 防并发覆盖 / MCP 12 工具唯一性 / JWT UTC 24h / Outbox 去重 / 推荐卡片闭环 | **6/6 PASS** |
| [`test_draft_outbox.py`](backend/eval/test_draft_outbox.py) | 重复确认幂等 / 单向状态机 / 取消重放 / PG 写后断电去重 / PG 故障兜底 / 恢复自动补偿 | **6/6 PASS** |
| [`test_observability.py`](backend/eval/test_observability.py) | 流式 Trace + RAG + 护栏落库 / `/chat` 返回 `traceId` / 中止与异常记录 / P50/P95/漏斗聚合查询 | **4/4 PASS** |
| [`test_long_term_memory.py`](backend/eval/test_long_term_memory.py) | 偏好 CRUD 与跨用户隔离 / 启停零注入 / 确认预约自动学习 / 对话内 `manage_user_memory` | **4/4 PASS** |
| [`test_concurrency.py`](backend/eval/test_concurrency.py) | 5 线程同毫秒抢约同一台设备同一时段（InnoDB 行锁 + 当前读） | **精确 1 成功 4 拦截** |
| [`test_mcp.py`](backend/eval/test_mcp.py) | 标准 MCP stdio 协议跨进程工具发现与调用 | **5 工具全发现 PASS** |
| [`bench_context.py`](backend/eval/bench_context.py) | 6 轮长对话上下文视图级裁剪 | **第 6 轮单次输入 Token -36.1%** |

---

## 六、项目目录结构

```text
lab-agent/
├── backend/
│   ├── app/
│   │   ├── ai/
│   │   │   ├── agent.py                # 统一建图工厂、上下文裁剪、ID 护栏、MCP 与 PG Checkpointer
│   │   │   └── prompts.py              # System Prompt 与工具中文展示标签
│   │   ├── api/
│   │   │   ├── ai.py                   # AI 路由聚合入口（Facade，向后兼容重导出）
│   │   │   ├── ai_chat.py              # 普通对话与 SSE 流式对话（含 Trace 埋点）
│   │   │   ├── ai_sessions.py          # 多会话 CRUD 与双库同步删除
│   │   │   ├── ai_drafts.py            # 权威草稿确认/放弃状态机与推荐卡片一键选定
│   │   │   ├── ai_meta.py              # 管理员可观测性监控与跨会话长期记忆接口
│   │   │   ├── reservation.py          # 正式预约接口（InnoDB 行锁 + Idempotency-Key + 过期扫描）
│   │   │   ├── equipment.py            # 设备管理（含行锁与未来预约调动保护）
│   │   │   ├── lab.py / auth.py / user.py / dashboard.py / files.py
│   │   ├── services/
│   │   │   ├── ai_session_service.py   # 会话互斥锁、消息序列化与 Transactional Outbox 补偿引擎
│   │   │   ├── reservation_service.py  # 单一事实来源预约规则校验与公共冲突查询
│   │   │   ├── reservation_planner.py  # 确定性约束求解与区间求补智能规划引擎
│   │   │   ├── ai_observability.py     # 全链路 TraceCollector 采集与指标聚合服务
│   │   │   └── ai_memory_service.py    # 用户级跨会话长期记忆 CRUD 与独立事务自动沉淀
│   │   ├── models/                     # SQLAlchemy ORM（含 AiSession / AiMessage / AiCheckpointOutbox / AiTrace / AiUserMemory）
│   │   ├── schemas/                    # Pydantic 请求与响应模型
│   │   ├── utils/                      # JWT（UTC）、密码哈希、统一北京时间工具
│   │   ├── ai_tools.py                 # 12 个 Agent 工具定义（含增量改草稿与偏好管理）
│   │   ├── kb.py                       # 章节切片、BM25+Dense+RRF+Rerank 检索漏斗与离线预热
│   │   ├── mcp_server.py               # FastMCP 公共只读/规划工具服务
│   │   └── main.py                     # FastAPI 应用入口与 lifespan 后台任务编排
│   ├── data/kb/                        # 10 份真实实验室管理规范与仪器操作手册（Markdown）
│   ├── tests/run_ci_tests.py           # 独立 SQLite + MemorySaver 隔离 CI 回归套件
│   ├── eval/                           # 41 题评测集、评测框架、消融实验与集成回归脚本
│   ├── Dockerfile                      # 后端容器构建文件
│   ├── .env.example                    # 本地开发环境变量模板
│   ├── requirements.txt                # 精确锁定的 Python 依赖清单
│   └── run.py                          # Windows 兼容 Uvicorn 启动脚本（SelectorEventLoop）
├── .github/workflows/ci.yml            # GitHub Actions 自动化 CI（后端编译/测试 + 前端构建）
├── docker-compose.yml                  # 全栈一键部署（MySQL + PG16 + Milvus + 后端 + 前端 Nginx）
├── .env.docker.example                 # 全栈 Docker 部署环境变量模板
├── deploy/milvus/docker-compose.yaml   # 单独启动 Milvus 编排（本地开发用）
└── frontend/                           # Vue 3 + Vite + Element Plus 前端工程
    ├── Dockerfile / nginx.conf         # 前端多阶段构建与 SSE 反向代理配置
    └── src/views/AiChatView.vue        # 多会话聊天、SSE、推荐卡片、偏好抽屉与确认卡片
```

---

## 七、快速启动

### 方式 A：Docker Compose 全栈一键部署（推荐体验 / 服务器部署）
```bash
# 1. 复制并填写环境变量（至少填入 LLM_API_KEY 与强随机 JWT_SECRET_KEY）
cp .env.docker.example .env.docker

# 2. 一键构建并启动 MySQL + PostgreSQL 16 + Milvus + 后端 + 前端（Nginx SSE 代理）
docker compose --env-file .env.docker up -d --build

# 3. 首次初始化 10 份知识库向量索引
docker compose exec backend python -c "from app.kb import rebuild_all_kb; print(rebuild_all_kb())"
```
启动后浏览器访问 `http://localhost:8080` 即可使用（前端 Nginx 已对 `/api/ai/chat/stream` 关闭缓冲以支持 SSE 逐字输出）。

### 方式 B：本地开发启动

#### 环境依赖
- Python `3.11+`（推荐 `3.13`）
- Node.js `22+`
- MySQL `8.0+` / `9.x`（业务库）
- PostgreSQL `16+`（LangGraph Checkpointer 库）
- Docker Desktop（运行 Milvus 向量数据库）

### 1. 启动基础服务
1. 在 MySQL 中创建数据库 `lab_agent`，在 PostgreSQL 中创建数据库 `lab_agent_checkpoints`。
2. 启动 Milvus Standalone：
   ```powershell
   docker compose -f deploy/milvus/docker-compose.yaml up -d
   ```

### 2. 配置后端环境与知识库
```powershell
# 1. 创建虚拟环境并安装依赖
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r backend/requirements.txt

# 2. 复制并填写环境变量（数据库连接串、JWT 密钥、DeepSeek API Key 等）
Copy-Item backend\.env.example backend\.env

# 3. 首次导入 10 份 Markdown 知识库至 Milvus（首次会自动下载 BGE 向量与精排模型并缓存）
.venv\Scripts\python.exe -c "import sys; sys.path.insert(0, 'backend'); from app.kb import rebuild_all_kb; print(rebuild_all_kb())"
```

### 3. 启动后端与前端
- **终端 1（后端，默认 `http://127.0.0.1:8000`）**：
  ```powershell
  .venv\Scripts\python.exe backend/run.py
  ```
- **终端 2（前端，默认 `http://localhost:5173`）**：
  ```powershell
  cd frontend
  npm install
  npm run dev
  ```

---

## 八、运行测试与评测

```powershell
# 0. 全隔离 CI 回归测试（独立临时 SQLite + MemorySaver，零外部依赖，与 GitHub Actions 一致）
.venv\Scripts\python.exe backend/tests/run_ci_tests.py

# 1. 本地真实 MySQL/PG 专项集成回归（无需外网 LLM）
.venv\Scripts\python.exe backend/eval/test_stage1_hardening.py
.venv\Scripts\python.exe backend/eval/test_planner.py
.venv\Scripts\python.exe backend/eval/test_task_state.py
.venv\Scripts\python.exe backend/eval/test_consistency_fixes.py
.venv\Scripts\python.exe backend/eval/test_draft_outbox.py
.venv\Scripts\python.exe backend/eval/test_observability.py
.venv\Scripts\python.exe backend/eval/test_long_term_memory.py
.venv\Scripts\python.exe backend/eval/test_concurrency.py
.venv\Scripts\python.exe backend/eval/test_mcp.py

# 2. RAG 专项评测，任选其一。--output 同时保存逐题 Markdown 与 JSON
# Milvus 需已导入当前知识库
.venv\Scripts\python.exe backend/eval/rag_eval.py --backend milvus --output backend/eval/results/rag_milvus
# 内存余弦模式不连接 Milvus，两种模式都使用 BGE 向量模型和重排模型
.venv\Scripts\python.exe backend/eval/rag_eval.py --backend local --output backend/eval/results/rag_local

# 3. 全量 41 题端到端评测（需启动 Milvus 与 DeepSeek API）
.venv\Scripts\python.exe backend/eval/run_eval.py --tag my-run --concurrency 3
```

---

## 九、已知边界与后续规划

- **多进程分布式会话锁**：当前会话互斥锁基于进程内 `asyncio.Lock`，单实例运行安全；多副本容器部署时需替换为 Redis 分布式锁。
- **动态工具路由**：随着工具扩展至 12 个，后续可按用户意图做轻量动态工具子集路由（保留低置信度全量回退）以进一步压低单次推理 Token。
- **全栈容器化与 CI/CD**：扩展 Docker Compose 覆盖前后端与双关系型数据库编排，并接入独立测试库与 GitHub Actions 自动化回归。
