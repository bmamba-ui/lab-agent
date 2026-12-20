# LabSpace —— 基于 LangGraph 的实验室智能预约 Agent 逐页答辩讲稿

> 本讲稿与 `LabSpace_Agent_技术架构与实现.pptx` 全部 35 页演讲者备注严格同步，适用于 AI Agent 开发岗位技术面试、大模型应用开发项目介绍、高校答辩与个人系统复习。

---

## 第 01 页：封面：LabSpace —— 基于 LangGraph 的实验室智能预约 Agent

### 1. 中文讲解稿：
各位面试官、评委老师好！今天我汇报的项目是「智研 LabSpace —— 基于 LangGraph 的实验室智能预约 Agent」。它不是一个停留在提示词层的聊天机器人，而是一套覆盖 Vue 3 前端、FastAPI 后端、LangGraph 状态机编排、Milvus 混合检索、MySQL 与 PostgreSQL 双库持久化，以及 300 试次自动化评测体系的全栈工程项目。

### 2. 关键技术原理通俗解释：
为什么强调“基于 LangGraph”而不是裸调大模型 API？因为实验室预约涉及多工具协同、时间区间精确求解、多轮草稿修改与人工确认落地，必须把大模型的自然语言理解能力装进一个确定性的状态图与事务护栏里，才能真正达到生产级可靠性。

### 3. 对应源代码路径与核心函数：
项目根目录：d:\Documents\lab-agent；后端入口 backend/app/main.py；核心编排 backend/app/ai/agent.py；前端入口 frontend/src/views/AiChatView.vue。

### 4. 面试官可能追问与参考回答：
Q1：你做这个项目最大的工程难点是什么？
A1：核心难点在于“概率性的大模型”与“确定性的交易业务”之间的鸿沟。我通过神经符号规划把时间计算下沉到 Python 算法，通过 ID 溯源护栏阻断编造参数，再通过 Human-in-the-Loop 状态机、InnoDB 行锁和 Transactional Outbox 保证多库强一致与最终一致。

### 5. 下一页自然衔接：
接下来先通过目录快速浏览整场汇报的七个核心章节。

---

## 第 02 页：目录：七大核心章节

### 1. 中文讲解稿：
整份汇报分为七个部分：第一部分讲清项目背景、核心功能与整体架构；第二部分深入 LangGraph 状态机、ChatState 与 12 个业务工具及 MCP 集成；第三部分用一个多约束预约案例串联规划算法、草稿生成、多轮修改、状态机和八重校验；第四部分聚焦 Agentic RAG 混合检索与四层记忆系统；第五部分拆解数据库 ER、并发锁、Outbox 补偿和流式可观测性；第六部分全面复盘 V5 300 次自动化评测成绩与失败案例；最后第七部分做亮点总结与未来规划。

### 2. 关键技术原理通俗解释：
按“架构总览 → 执行内核 → 业务数据流 → 知识与记忆 → 工程一致性 → 量化评测”的顺序推进，能把抽象技术名词全部落回到具体的 JSON 数据包与实验数字上。

### 3. 对应源代码路径与核心函数：
整体目录映射见 docs/code-map.md 与 backend/app/ 目录结构。

### 4. 面试官可能追问与参考回答：
Q1：为什么把自动化评测单独放一个大章节？
A1：因为 AI Agent 具有概率性，没有隔离环境与重复试次（Pass^3）的量化评测，就无法证明改完提示词或代码后有没有引入回归，也无法定位真实瓶颈。

### 5. 下一页自然衔接：
首先进入第一部分，我们从一个真实高校预约场景看传统系统的痛点与 Agent 的价值。

---

## 第 03 页：项目背景与需求分析

### 1. 中文讲解稿：
我们先看为什么需要在这个场景下引入 Agent。传统高校实验室预约系统本质是增删改查表单：学生面对 35 人组会加连续 2 小时空闲这类多约束需求，只能挨个点开实验室查空闲、翻 PDF 手册查 GPU 周时长上限，一旦冲突就得重来。LabSpace 的核心价值在于把繁琐的多页面筛选折叠成一次自然语言交互：大模型听懂多维约束，Python 算法精确算空闲，RAG 按需查制度，最后通过可点击草稿卡片由用户确认落库。

### 2. 关键技术原理通俗解释：
并不是所有业务都适合上 Agent——简单单字段查询用普通按钮更快；但实验室预约同时包含“非结构化口语输入、跨表多约束求解、非结构化规章文档问答、多轮渐进式修改”四个特征，恰好是 ReAct + 确定性工具协同最能发挥价值的场景。

### 3. 对应源代码路径与核心函数：
业务入口与核心规划见 backend/app/services/reservation_planner.py（plan_reservation_slots）与 backend/app/kb.py（search_kb_rerank）。

### 4. 面试官可能追问与参考回答：
Q1：为什么不直接用传统高级搜索表单，而要引入大模型？
A1：高级搜索表单只能处理预设的固定下拉框，无法处理“后天下午”“顺延半小时”“这周用了15小时还能不能再约2小时”这类跨规章问答与多轮上下文依赖的复合意图；同时我们保留了传统列表页，AI 助手作为高效率智能入口互补。

### 5. 下一页自然衔接：
接下来第 4 页结合真实运行界面截图，展示系统落地后的八大核心功能。

---

## 第 04 页：项目核心功能

### 1. 中文讲解稿：
这一页展示 LabSpace 已完整落地的八大功能，覆盖学生端与管理员端。右侧嵌入了三张项目实际运行截图：第一张是 35 人组会多约束规划；第二张是 RTX4090 智能推荐后渲染的可点击方案卡片，点“选择此方案”零模型耗时直出草稿；第三张是指定 15:00-17:00 冲突后，系统自动说明冲突区间并顺延推荐 16:00-18:00 与 12:00-14:00 两个邻近时段。

### 2. 关键技术原理通俗解释：
我们严格遵循实事求是原则，只展示已有的真实产品截图，对于 RAG 引用展开、偏好记忆抽屉、管理员可观测性面板这三个暂缺截图的界面，在右下角预留了规范替换位，方便答辩前截真实画面替换。

### 3. 对应源代码路径与核心函数：
前端核心页面：frontend/src/views/AiChatView.vue（对话、推荐卡片、草稿确认、偏好抽屉）、Home.vue（管理员监控面板）、LabsView.vue、LabEquipmentView.vue、BookingsView.vue、ReservationManageView.vue。

### 4. 面试官可能追问与参考回答：
Q1：前端推荐卡片点击后为什么不需要再问大模型？
A1：因为推荐卡片上的 rank、lab_id、equipment_id 与时间已经存在 MySQL 的 recommendations_json 中，点击按钮直接调 REST 接口 POST /api/ai/messages/{id}/select-recommendation，后端实时复核数据库后直接落草稿并同步 PG Checkpointer，毫秒级响应且零 Token 成本。

### 5. 下一页自然衔接：
了解产品功能后，第 5 页我们把系统拆开，看完整的九层技术架构与数据流向。

---

## 第 05 页：系统整体架构

### 1. 中文讲解稿：
这张图严格按照项目实际代码绘制了系统的九层架构。左侧七层是主业务调用链：用户通过 Vue 3 前端发起 REST 或 SSE 流式请求，经由拆分后的 FastAPI 路由层进入 LangGraph 编排层；编排层控制大模型推理和 ToolNode 工具执行；所有涉及校验、规划、草稿状态机与 Outbox 补偿的确定性逻辑都下沉到业务服务层，最终分别落入 MySQL 业务库和 PostgreSQL 16 检查点库。右侧两层是支撑体系：上方是 DeepSeek 大模型、本地 BGE 模型与 Milvus 向量库；下方是自研 TraceCollector 可观测性系统与 V5 隔离自动化评测体系。

### 2. 关键技术原理通俗解释：
为什么要分这么清楚？最核心的工程原则是“单一事实来源（Single Source of Truth）”和“概率层与确定性层分离”：大模型只活在第 4 层和第 8 层之间，真正决定能不能预约、有没有冲突、怎么写库，全部由第 6 层确定性 Python 服务和第 7 层关系型数据库事务兜底。

### 3. 对应源代码路径与核心函数：
前端：frontend/src/utils/streamRequest.js；路由：backend/app/api/ai_*.py；编排：backend/app/ai/agent.py；工具：backend/app/ai_tools.py、mcp_server.py；服务：backend/app/services/*.py；检索：backend/app/kb.py。

### 4. 面试官可能追问与参考回答：
Q1：前端为什么同时用 REST 和 SSE 两种协议？
A1：对话生成需要逐字打字机反馈和实时工具进度条，因此走 POST /api/ai/chat/stream（fetch + ReadableStream 解析 SSE）；而会话列表、推荐卡片直选、草稿确认与偏好保存都是瞬时确定的 CRUD/事务操作，走普通 REST JSON 更简洁可靠。

### 5. 下一页自然衔接：
看清全局架构后，第 6 页进一步把后端与前端的代码目录按“输入—处理—输出”职责关系展开。

---

## 第 06 页：项目代码结构与职责划分

### 1. 中文讲解稿：
这一页按代码依赖关系展示六大功能模块。早期 AI 逻辑全堆在 backend/app/api/ai.py 里，一度超过 1,350 行；后来我做了彻底拆分：ai.py 只保留 112 行作为兼容门面（Facade），把路由按职责拆到 ai_chat、ai_drafts、ai_sessions、ai_meta 四个文件，把编排抽到 app/ai/agent.py 和 prompts.py，把通用规则、规划、Outbox、长期记忆和可观测性全部下沉到 app/services/。

### 2. 关键技术原理通俗解释：
这样做有两个立竿见影的工程收益：第一，AI 草稿工具和普通预约接口共同调用 reservation_service.py 里的 validate_reservation_rules，彻底消除了“草稿通过但正式提交被拒”的校验漂移；第二，评测脚本和 CI 可以直接复用 build_agent_graph 建图工厂，无缝切换内存库或生产库。

### 3. 对应源代码路径与核心函数：
backend/app/api/ai.py、ai_chat.py、ai_drafts.py、ai_sessions.py、ai_meta.py；backend/app/ai/agent.py；backend/app/services/*.py；backend/app/kb.py。

### 4. 面试官可能追问与参考回答：
Q1：拆分 ai.py 后怎么保证已有测试和调用方不报错？
A1：我采用了门面模式（Facade Pattern）：ai.py 统一聚合 4 个子路由并 re-export 关键生命周期函数，所有 11 个 /api/ai/* 端点 URL 和签名零破坏性变更，所有回归测试直接绿灯通过。

### 5. 下一页自然衔接：
理解代码模块分工后，第 7 页来回答面试官最常问的问题：为什么选择这套技术栈？

---

## 第 07 页：技术选型与设计原因

### 1. 中文讲解稿：
这一页集中回答面试高频的七个“为什么”。重点提三个取舍：第一，为什么用 MySQL 和 PostgreSQL 两套数据库？MySQL 管的是强事务的预约表、幂等表和前端分页展示的聊天消息，而 LangGraph 官方异步 Checkpointer 生态对 PostgreSQL 支持最成熟；引入双库虽然带来一致性挑战，但我用 Transactional Outbox 解决了。第二，为什么要做混合检索？因为实验室手册里既有口语化问题，又有 RTX4090、/tmp、10X 探头这类精确符号，单靠向量会漏字面，单靠 BM25 不懂同义词。第三，为什么坚持人工确认？预约写库不可逆，让 Agent 只做“查证 + 整理草稿”，把写库按钮交给人点，是生产级交易 Agent 的底线。

### 2. 关键技术原理通俗解释：
架构设计没有银弹，好的选型一定能说清楚“我得到了什么，又为此付出了什么复杂度，以及怎么弥补这个复杂度”。

### 3. 对应源代码路径与核心函数：
配置文件：backend/app/config.py、docker-compose.yml；Checkpointer 初始化：backend/app/ai/agent.py（init_checkpointer）。

### 4. 面试官可能追问与参考回答：
Q1：如果只允许用一个数据库，你会怎么选？
A1：如果团队运维成本受限，我会统一迁移到 PostgreSQL 16，让业务表（同样支持行级锁 SELECT FOR UPDATE）与 LangGraph Checkpointer 共用同一个数据库实例，这样甚至可以把业务写入和状态更新放进同一个本地事务里，省掉跨库 Outbox。当前保留 MySQL 是为了兼容既有业务系统并验证跨库最终一致性方案。

### 5. 下一页自然衔接：
第一部分整体架构就到这里。从第 8 页开始进入第二部分，深入剖析 Agent 的核心运行机制。

---

## 第 08 页：Agent 核心运行架构

### 1. 中文讲解稿：
这一页直接对应 backend/app/ai/agent.py 里的 build_agent_graph 函数。很多人问我们的系统是不是 ReAct？准确说是“增强状态机 ReAct”：标准 ReAct 只有 chat 和 tools 两个节点循环，而我在 tools 后面显式插入了一个零 LLM 开销的确定性节点 sync_task_state。每次工具执行完，Python 自动把推荐方案、约束和待确认草稿沉淀到图状态里，再回到 chat 让大模型决定是继续调下一个工具，还是直接给用户输出最终答案。

### 2. 关键技术原理通俗解释：
特别注意 recursion_limit=24 的含义：在 LangGraph 里，每执行一个节点算 1 步。我们一个工具循环要走 chat → tools → sync_task_state 共 3 步，所以 24 步大约对应最多 7 次连续工具调用加 1 次收尾回复。早期默认 12 步在复杂 6 轮对话里触发过 GraphRecursionError，调到 24 后既留足了多步纠错空间，又兜住了异常死循环。

### 3. 对应源代码路径与核心函数：
backend/app/ai/agent.py：build_agent_graph（L375-L454）、_chat_node（L391-L435）、_sync_task_state_node（L306-L372）；backend/app/api/ai_chat.py（recursion_limit=24，L62/L100）。

### 4. 面试官可能追问与参考回答：
Q1：为什么不让大模型自己维护 active_draft，而要单独加一个 sync_task_state 节点？
A1：因为把状态维护交给 Prompt 很容易被遗忘或写错 ID；用纯 Python 后置节点直接解析 ToolMessage JSON 更新 State，零额外 Token、零延迟，且保证 100% 忠实于工具返回的真实字段。

### 5. 下一页自然衔接：
看懂了节点之间怎么流转，第 9 页我们掀开“包裹”，看看在节点之间传递的 ChatState 到底长什么样。

---

## 第 09 页：Agent 状态管理（ChatState）

### 1. 中文讲解稿：
很多初级 Agent 项目只用了一个 messages 列表存聊天记录，聊到第五轮大模型就开始忘掉前面推荐的方案或自己编 ID。我们在 LangGraph 里显式扩展了 ChatState，一共 8 个字段。最关键的有三个设计：第一，user_id 由 FastAPI 解密 JWT 后从服务端注入，工具通过 ToolRuntime 读取，从物理上断绝了越权；第二，active_draft 和 recommendations 相当于服务端置顶便利贴，改时间时工具直接读里面的真实 ID，大模型完全碰不到；第三，outbox_notices 是跨库容错兜底，哪怕 PostgreSQL 暂时写入失败，下一轮照样能把真实确认回执注入上下文。

### 2. 关键技术原理通俗解释：
另外注意一个小细节：在 _chat_node 里，把 user_memory 注入提示词前会强校验 memory['userId'] == state['user_id']，而且 _format_working_memory_context 在没有待确认草稿和推荐方案时返回空字符串，做到闲时零额外 Token 消耗。

### 3. 对应源代码路径与核心函数：
backend/app/ai/agent.py（ChatState L74-L82、_format_working_memory_context L253-L303、_sync_task_state_node L306-L372）；backend/app/api/ai_chat.py（L132-L138）。

### 4. 面试官可能追问与参考回答：
Q1：如果用户没在对话里点确认，而是在另一个 REST 接口点击了“选择此方案”，ChatState 会失步吗？
A1：不会。select-recommendation 接口在把新草稿写入 MySQL 后，会在同一把会话锁保护下立刻调用 persistent_graph.aupdate_state 把 active_draft 和对应 AIMessage 同步进 PostgreSQL 的 ChatState；如果极端情况 PG 不可用，下一轮开聊前还会通过 _hydrate_pending_draft_from_db 从 MySQL 自动水合恢复。

### 5. 下一页自然衔接：
理解了状态对象后，第 10 页我们用一个具体案例逐帧拆解 Function Calling 的 10 步数据流转。

---

## 第 10 页：Function Calling 与工具调用机制

### 1. 中文讲解稿：
这一页用一句真实查询——“帮我查一下 12 月 18 日物联网实验室有哪些时间被占用了？”——把 Function Calling 拆成 10 步。因为用户只给了实验室名字没给 ID，模型第一次调用会先发 search_open_labs 拿到真实的 lab_id=8，第二轮才用 lab_id=8 去查 get_lab_booked_slots，而且在查之前还要通过我们的 ID 溯源护栏校验 8 确实来自本轮结果；第三轮拿到 booked_slots 后，模型不再发 tool_calls，而是通过 SSE 流式生成自然语言答案。

### 2. 关键技术原理通俗解释：
右侧三个真实数据包非常关键：tool_calls 里大模型签发了 id='call_02'，Python 执行完 SQL 后必须在 ToolMessage 里原样带回 tool_call_id='call_02'。这样即使模型在同一轮并行发出两个工具请求，上下游也能按 ID 精确配对，绝不会张冠李戴。

### 3. 对应源代码路径与核心函数：
backend/app/ai_tools.py（search_open_labs、get_lab_booked_slots）；backend/app/ai/agent.py（_check_verified_id）；backend/eval/v5/grading.py（trace_messages 按 tool_call_id 关联）。

### 4. 面试官可能追问与参考回答：
Q1：大模型怎么知道该传什么格式的参数？如果传错了怎么办？
A1：我们在 bind_tools 时，LangChain 会根据 Python 函数签名、类型注解和 docstring 自动生成标准 JSON Schema 塞给 DeepSeek；工具执行前 LangChain 会先做类型校验，之后我们的 ID 护栏和业务函数会继续校验日期 YYYY-MM-DD、时间 HH:mm 等规则，报错则以结构化 error JSON 返回给模型自我修正。

### 5. 下一页自然衔接：
看懂单个工具如何调用后，第 11 页全景展示系统注册的全部 12 个业务工具。

---

## 第 11 页：12 个工具的设计与分类

### 1. 中文讲解稿：
系统在 backend/app/ai_tools.py 里一共注册了 12 个工具，可以归纳为六大类：4 个资源查询工具、1 个智能规划工具、4 个草稿准备与增量修改工具、1 个本人预约查询工具、1 个知识库检索工具和 1 个长期记忆管理工具。同时在 build_agent_graph 里加入了工具名唯一性断言，彻底避免本地工具与 MCP 工具重复注册。

### 2. 关键技术原理通俗解释：
在工具设计上我遵循三条铁律：第一，粒度清晰，单工具只做一件事；第二，涉及用户隐私和状态的 4 个工具（get_my_reservation、prepare_cancel_reservation、update_active_reservation_draft、manage_user_memory）全部通过 ToolRuntime 从服务端注入状态，模型无法伪造 user_id；第三，预约和取消工具只产草稿、不改业务表，把风险隔离在确认按钮之前。

### 3. 对应源代码路径与核心函数：
backend/app/ai_tools.py（全部 12 个 @tool 定义）；backend/app/ai/agent.py（AI_TOOLS L46-L59、LOCAL_ONLY_TOOLS L61-L69、唯一性断言 L378-L386）。

### 4. 面试官可能追问与参考回答：
Q1：为什么把实验室预约草稿和设备预约草稿拆成两个工具，而不是合并成一个？
A1：因为两者的校验前置链条与 ID 溯源规则不同：仅预约实验室只需核实 lab_id，且冲突只查 equipment_id IS NULL 的记录；设备预约必须先查室再查设备核实 equipment_id，且需额外校验设备状态正常与登记数量 ≥1。拆成两个工具后 JSON Schema 更干净，模型参数填错率明显更低。

### 5. 下一页自然衔接：
这 12 个工具中，有 5 个公共只读与规划工具已经接入标准 MCP 协议，第 12 页来看具体集成架构。

---

## 第 12 页：MCP 工具集成

### 1. 中文讲解稿：
第 12 页介绍我们对标准 MCP（Model Context Protocol）的工程集成。我在 backend/app/mcp_server.py 里基于 FastMCP 封装了一个独立的 labspace-resources 服务，通过 stdio 协议向外暴露 5 个无状态、不依赖个人隐私的公共只读与规划工具；而其余 7 个强依赖当前登录 user_id、工作记忆或本地 BGE 模型的工具则保留在 LOCAL_ONLY_TOOLS 中。主进程启用 USE_MCP_TOOLS=true 时，通过 MultiServerMCPClient 动态发现这 5 个工具，并与本地 7 个工具合并进同一个 StateGraph。

### 2. 关键技术原理通俗解释：
这里有两个工程踩坑点非常值得在面试里讲：第一，MCP 工具返回的内容格式是 [{'type':'text','text':'...'}] 列表块，而本地工具返回 JSON 字符串，所以我写了 parse_tool_content_json 统一兼容解析，同时保证 ID 溯源护栏和状态同步节点在两种模式下完全一致；第二，曾经因为重构遗漏导致 recommend_reservation_slots 在 MCP 和本地重复注册，后来我们在 build_agent_graph 加入了重复工具名启动期强断言，彻底杜绝了这类隐患。

### 3. 对应源代码路径与核心函数：
backend/app/mcp_server.py（5 个 @mcp.tool，L23-L91）；backend/app/ai/agent.py（load_mcp_tools L463-L475、init_checkpointer 回退逻辑 L500-L509、parse_tool_content_json L100-L115）；验证脚本 backend/eval/test_mcp.py、test_mcp_agent.py。

### 4. 面试官可能追问与参考回答：
Q1：默认为什么把 USE_MCP_TOOLS 设为 false？
A1：因为当前前后端单体部署，stdio 模式每次拉起子进程和跨进程序列化会带来额外延迟与进程管理开销；默认关闭可获得最佳本地吞吐，同时通过完整测试保证了开启即用、异常自动回退，也具备向 Claude Desktop / 其他校园系统开放只读资源能力的扩展性。

### 5. 下一页自然衔接：
第二部分 Agent 内核已经拆解完毕。第 13 页起进入第三部分，用一个贯穿 6 页的完整多约束智能预约案例，把每个环节的数据变换看清楚。

---

## 第 13 页：智能预约完整业务案例

### 1. 中文讲解稿：
从第 13 页开始，我们不再讲抽象概念，而是用一个完整的业务案例跑通整条预约数据链：用户输入“帮我找一个 12 月 18 日下午两点到六点之间，可以容纳 35 个人、连续使用两个小时的实验室，只推荐一个方案”。这里先明确说明：这是一个完整流程的演示示例数据，用来看清每一步 JSON 长什么样，与第六章正式 V5 评测数据严格分开。可以看到，DeepSeek 在这一步只干自己最擅长的事——把一句自然语言精准拆成 7 个结构化参数交给 recommend_reservation_slots，不自己做时间算术。

### 2. 关键技术原理通俗解释：
如果用户说“后天下午”这种相对日期，大模型怎么知道具体日期？因为 _chat_node 每次都会在 SystemMessage 里注入中国标准时间 today_china_str()，确保跨时区部署也不会算错日期。

### 3. 对应源代码路径与核心函数：
backend/app/ai_tools.py（recommend_reservation_slots L448-L512）；backend/app/ai/prompts.py（L130-L138）。

### 4. 面试官可能追问与参考回答：
Q1：如果用户只说“帮我约 12 月 18 日的实验室”没说时长和时间窗，系统会瞎猜 2 小时吗？
A1：不会。我们在 SYSTEM_PROMPT 里明确规定：只有用户表达了开放找空/推荐意图或给出时长/时段约束时才调规划工具；缺失关键信息时必须主动追问，绝不自行猜测起止时间。

### 5. 下一页自然衔接：
拿到这 7 个结构化约束后，第 14 页进入 reservation_planner.py，看看 Python 确定性算法是如何一步步算出最佳空闲时段的。

---

## 第 14 页：智能预约规划算法

### 1. 中文讲解稿：
拿到结构化约束后，整个规划计算都在 backend/app/services/reservation_planner.py 里由确定性 Python 代码完成，共 9 个步骤。首先按开放状态和最小容纳人数批量查出所有候选实验室，再用一次 IN 查询拉出全部关联预约记录，彻底消除 N+1 数据库查询。接着把实验室开放时间与用户需求窗求交集，对已有占用区间排序合并，再用区间求补算出连续空闲窗，筛出长度不小于 120 分钟的候选时段。

### 2. 关键技术原理通俗解释：
为什么我们要设计 5 级多目标排序键？举个直观例子：35 人开会时，36 人的电子技术实验室和 99 人的自动化实验室都有空，如果没有 P2“容量浪费最小”这一项，系统可能把 99 人大报告厅推荐给 35 人小组，造成空间浪费；加入 5 级排序后，系统自动优先推荐时间最贴合、容量最刚好、当天最不拥挤的实验室，而且每次推荐都附带中文 match_reason，方便用户一眼看懂推荐理由。

### 3. 对应源代码路径与核心函数：
backend/app/services/reservation_planner.py（_merge_intervals L50、_subtract_intervals L64、_extract_candidate_slots L92、plan_reservation_slots L160-L439）。

### 4. 面试官可能追问与参考回答：
Q1：区间求补算法你们怎么验证过没有边界 Bug（比如首尾相接、跨中午、当天分钟级）？
A1：除了项目内置的 test_planner.py 7 项单元测试覆盖当天分钟回退与冲突替代外，还做过 2000 组随机时间区间对拍测试（与逐分钟暴力枚举对照）全部一致；并且所有规划出的时段与 validate_reservation_rules 共用同一套设备/实验室隔离规则。

### 5. 下一页自然衔接：
算法把 Top-K 方案算出来之后，第 15 页展示这些推荐 JSON 是如何渲染成前端卡片并安全转化为待确认草稿的。

---

## 第 15 页：推荐方案到预约草稿

### 1. 中文讲解稿：
这一页讲清用户看到推荐方案后，点击「选择此方案」时后台究竟发生了什么。顶部从左到右是真实数据流：规划工具输出 recommendations 存入消息 88 的 recommendations_json，前端据此渲染出中间这张真实卡片；用户点击卡片后，浏览器发送 POST /api/ai/messages/88/select-recommendation（仅携带 rank），后端加会话锁、反查真实 lab_id、调用 validate_reservation_rules 实时复核容量与冲突，通过后把同会话旧 pending 草稿置为 superseded，写入新草稿消息 89，并同步更新 PostgreSQL 的 active_draft。

### 2. 关键技术原理通俗解释：
这里很容易混淆四个概念：rank 是列表序号，lab_id 是数据库主键；message_id 是聊天气泡 ID，reservation_id 是正式预约单号。选完方案只生成草稿、不直接建正式预约，就是为了把“探索筛选”与“正式写库”拆成两个安全阶段。

### 3. 对应源代码路径与核心函数：
backend/app/api/ai_drafts.py（select_recommendation）；frontend/src/views/AiChatView.vue（handleSelectRecommendation）。

### 4. 面试官可能追问与参考回答：
Q1：如果用户不点按钮，而是直接在对话框打字说“我选第一个”，走哪条链路？
A1：走 Agent 工具 update_active_reservation_draft(recommendation_rank=1)，它直接读取 LangGraph ChatState 里的 recommendations 列表，同样调用 validate_reservation_rules 实时校验并生成新草稿，两条入口底层逻辑与校验标准完全统一。

### 5. 下一页自然衔接：
草稿生成后，如果用户临时想把时间往后推半小时并加上备注怎么办？第 16 页看多轮增量修改。

---

## 第 16 页：多轮对话与草稿修改

### 1. 中文讲解稿：
第 16 页展示为什么显式工作记忆在多轮对话里如此好用。用户盯着刚生成的 14:00–16:00 草稿说“帮我往后推半小时，备注写课题讨论”。注意中间那个蓝色框：大模型调用 update_active_reservation_draft 时只传了 shift_minutes=30 和 remark='课题讨论' 两个增量字段，根本没传 lab_id 和日期。Python 工具从服务端 runtime.state['active_draft'] 里取出原底单，做完时间平移并校验不跨天，再重跑一遍 validate_reservation_rules 检查新时段冲突和 35 人容量。通过后，后端把旧消息 89 标为 superseded 作废，插入新草稿消息 90，并更新 PG 中的 active_draft。

### 2. 关键技术原理通俗解释：
如果平移后的 14:30–16:30 恰好撞上别人的预约怎么办？校验函数会立刻抛错，工具返回错误原因，此时旧草稿 89 完好保留，不会把用户原来的可用方案弄丢。

### 3. 对应源代码路径与核心函数：
backend/app/ai_tools.py（update_active_reservation_draft L515-L645）；backend/app/services/ai_session_service.py（_supersede_pending_drafts L98-L103）。

### 4. 面试官可能追问与参考回答：
Q1：如果用户在修改草稿中途突然问了一句无关的规章问题，前端待确认卡片会消失吗？
A1：不会。我们专门修复了前端 AiChatView.vue 的展示逻辑：普通问答不会清空已有待确认草稿，且在切换会话加载历史消息时会反向扫描最近一条 pending 草稿保持卡片可见，直到用户确认、放弃或生成新草稿将其替代。

### 5. 下一页自然衔接：
修改满意后用户点击「确认提交」，第 17 页完整梳理草稿状态机与正式预约状态机的生命周期流转。

---

## 第 17 页：人工确认与预约状态机

### 1. 中文讲解稿：
第 17 页把两张核心状态机并排对照。左图是 AI 草稿状态机：从 pending 出发，只能单向流向 confirmed、superseded 或 cancelled 三个终态，绝不允许已经放弃或替代的草稿再被提交。右图是正式预约状态机：用户确认后只进入 0（待审核），此时就开始占住时间槽防止并发超订；管理员审批采用条件更新（CAS），必须当前仍是 0 才能改为 1（已通过）或 2（已拒绝），防止用户刚取消、管理员又把它点通过的并发异常。

### 2. 关键技术原理通俗解释：
另外重点看超时处理：后端 lifespan 启动了 run_expire_scan 后台定时任务，每 30 分钟扫描一次所有仍处于 0（待审核）且结束时间已过当前北京时间的记录，统一自动转为 3（已取消）释放历史挂起单，并保持统一日志与周期配置。

### 3. 对应源代码路径与核心函数：
backend/app/api/ai_drafts.py（confirm_draft / dismiss_draft）；backend/app/api/reservation.py（review_reservation L344-L352、expire_pending_reservations L359-L386、run_expire_scan L389-L402）。

### 4. 面试官可能追问与参考回答：
Q1：如果用户先确认提交了预约，后来又去“我的预约”里把这条单子取消了，这时重复请求旧草稿的 confirm-draft 会返回什么？
A1：后端不会死板返回当时写死的“待审核”字符串，而是通过 Outbox 记录的 reservation_id 回查 reservations 最新状态，幂等返回“当前最新状态为：已取消”，确保前后端状态完全真实。

### 5. 下一页自然衔接：
状态机管住了业务流转，第 18 页我们把全链路 8 道数据校验与安全护栏一次性拆透，并用一个真实容量突变的拦截案例来验证。

---

## 第 18 页：数据格式校验与安全护栏

### 1. 中文讲解稿：
第 18 页把整套防御体系总结为 8 道关卡，核心思想是“不信任上一层”。特别想分享右侧这个真实修出来的案例：在早期审核中发现，用户要 35 人教室，推荐时房间容量 36 人，但在确认前管理员把容量改成了 10 人，如果草稿里丢掉了 min_capacity，确认时居然还能提交成功！后来我把 min_capacity 持久化贯通了推荐结果、草稿 JSON、选卡接口、修改草稿工具和最终确认接口五个环节，在最终提交前用 for_update=True 再验一次，彻底堵住了动态变更漏洞。

### 2. 关键技术原理通俗解释：
面试时主动讲清护栏的“能力边界”会特别加分：我们的 ID 溯源护栏能 100% 拦截瞎编和过期 ID，但如果同一轮查出两个同名候选实验室，模型挑错另一个合法 ID 护栏是不会拦的——这就是为什么必须在产品层叠加“模糊候选先追问”和“最终人工核对卡片”两道业务防线。

### 3. 对应源代码路径与核心函数：
backend/app/schemas/ai.py；backend/app/utils/jwt.py；backend/app/ai/agent.py（_check_verified_id L154-L236）；backend/app/services/reservation_service.py（validate_reservation_rules L66-L181）；回归测试 backend/eval/test_stage1_hardening.py。

### 4. 面试官可能追问与参考回答：
Q1：如果大模型连续编造假 ID 被护栏拦截，会不会无限死循环？
A1：不会。第一，护栏返回的 ToolMessage 包含明确的 next_step 纠错指令（例如请先调 search_open_labs），正常 1 步即可自愈；第二，图级别有 recursion_limit=24 硬熔断，同时 TraceCollector 会把 guardrail_hits 记入 ai_traces 供管理员复盘。

### 5. 下一页自然衔接：
第三部分核心预约业务流讲完。第 19 页起进入第四部分：RAG 知识库检索与多层记忆系统。

---

## 第 19 页：RAG 知识库整体架构

### 1. 中文讲解稿：
第 19 页展示 RAG 知识库的离线构建和在线检索双轨架构。离线阶段，我们读取 backend/data/kb/ 下的 10 份高校实验室真实规章与仪器手册，按 Markdown 二级标题切分成 39 个结构化切片，超长章节采用 500 字上限、80 字重叠滑动窗口，并在每个切片开头自动拼接【文档名称 | 章节名称】前缀，防止切分后丢失上下文。向量化用本地 BGE-small-zh-v1.5（512 维 FLOAT16），写入 Milvus 2.5.4，同时构建内存 BM25 索引。

### 2. 关键技术原理通俗解释：
在线阶段采用 Agentic RAG 模式：检索不是每次对话强行执行的固定前置步骤，而是封装成 search_lab_policies 工具由大模型按需调用。触发后走三段式漏斗：双路各召回 10 条 → RRF（k=60）融合取 Top-5 → bge-reranker-base 交叉编码精排 + 单次 Sigmoid 阈值 0.05 过滤 → 最多返回 3 条带章节来源的原文给大模型生成回答。

### 3. 对应源代码路径与核心函数：
backend/app/kb.py（常量 L27-L33、split_markdown_chunks L164、rebuild_all_kb L224、search_kb_hybrid L405、search_kb_rerank L467）；backend/app/ai_tools.py（search_lab_policies L415）。

### 4. 面试官可能追问与参考回答：
Q1：为什么把 RAG 改成工具（Agentic RAG），而不是以前每次提问前都固定查知识库？
A1：早期固定 RAG 有两大弊病：一是用户问“查电子实验室今天占用”这种纯数据库查询也白跑一次向量检索，既拖慢延迟又浪费 Token；二是检索不到时硬塞无关规范切片进提示词，反而干扰模型判断。改为按需工具后，非规则查询冗余检索降为 0，且允许模型首次没查全时自动换词二次检索。

### 5. 下一页自然衔接：
为什么双路混合检索加精排能显著提准？第 20 页我们用 RRF 数学公式和具体例子把底层原理讲透。

---

## 第 20 页：混合检索与重排序原理

### 1. 中文讲解稿：
这一页深入拆解混合检索与精排的数学原理。第一，为什么要把 Dense 和 BM25 拼在一起？因为 Milvus 里的 BGE 向量擅长“说大白话也能找到规范”，比如问“显卡上留两周没动的大数据集会不会清”，原文写的是“超过 14 天未修改”；而 BM25 靠正则保留英文/数字整词和中文 2-gram，对 /tmp、10X 探头、RTX4090 这类硬核词一击即中。第二，因为余弦相似度在 0~1，而 BM25 分数可能是十几，直接加权很难调参，所以我们用 RRF 倒数排名融合（k=60），只看名次不看量纲——像右上表里切片 A 和 C 两路都上榜，排位立刻反超单路第一的切片 B。

### 2. 关键技术原理通俗解释：
第三，为什么最后还要过一遍 Cross-Encoder？因为双塔 Embedding 是把问题和文档分开编码再算点积，看不到字词之间的细粒度交互；而 bge-reranker-base 把 (query, text) 拼在一起过 Transformer 全注意力，打分准得多，同时我们把候选控制在 5 条（RAG_CANDIDATE_K=5），在 CPU 上百毫秒内就能算完，并严格只做单次 Sigmoid，避免二次激活把负例分抬高到 0.5 以上。

### 3. 对应源代码路径与核心函数：
backend/app/kb.py（tokenize_for_bm25 L308、search_bm25 L360、fuse_kb_hits L422、rerank_candidates L478-L507）。

### 4. 面试官可能追问与参考回答：
Q1：RRF 公式里的常数 k=60 是怎么定的？
A1：k=60 是原始 RRF 论文（Cormack et al.）验证最稳健的默认平滑常数：它既让 Top-1/Top-2 享有明显优势，又防止单路排名第 1 的偶然噪声过度压制两路同时靠前的强相关文档。

### 5. 下一页自然衔接：
原理讲透后，第 21 页直接拿 V5 最新正式评测的一条真实执行日志，看 RAG 端到端是怎么回答 GPU 算力规则问题的。

---

## 第 21 页：RAG 真实问答案例

### 1. 中文讲解稿：
第 21 页直接截取了 2026 年 12 月 16 日 V5 正式评测里的 V5-rag-09 第 1 次真实执行记录。用户口语化地问“一块卡这周累计用了 15 小时，还能再约两小时吗？”，连 RTX4090 四个字都没提。DeepSeek 自动把问题改写成“设备每周累计使用时长上限 预约时长限制”调用 search_lab_policies，三段式漏斗以 0.9736 的高分命中《GPU算力设备使用规范》的“适用范围与预约限制”章节。

### 2. 关键技术原理通俗解释：
大模型拿到原文后做了四件非常漂亮的事：第一，准确算出 15+2=17 超过 16 小时上限，给出明确的“不能直接预约”结论；第二，完整引用了导师备注课题 + 管理员审核的例外通道；第三，没有越权承诺审批通过；第四，主动提示还可以换约其他同类设备。同时前端把 3 条来源片段挂在回答下方供用户溯源核对。

### 3. 对应源代码路径与核心函数：
原始日志：backend/eval/results/v5-2026-12-16-bd3cf3de/V5-rag-09-1.json；规范原文：backend/data/kb/GPU算力设备使用规范.md。

### 4. 面试官可能追问与参考回答：
Q1：这道题里 GPU 16 小时规则目前是由 RAG 问答提醒的，正式预约接口强制拦截了吗？
A1：非常好的问题！当前版本该规则用于 RAG 问答告知与人工审核参考，尚未在 reservation_service.py 中做周累计时长硬编码拦截，我们在项目现状审计与后续规划里也明确标出了这一差异，绝不夸大已实现范围。

### 5. 下一页自然衔接：
讲完知识库检索，第 22 页来看 Agent 的另一大支柱——四层记忆系统与上下文裁剪机制。

---

## 第 22 页：多层记忆系统

### 1. 中文讲解稿：
第 22 页全景对比系统的四层记忆。很多同学把“聊天记录”和“长期记忆”混为一谈，实际上它们的存储介质、生命周期和用途完全不同：最上层是发给模型的 6 轮裁剪视图，生命周期只有一次推理；第二层是显式任务工作记忆，服务于当前会话的选卡与改草稿；第三层是 PostgreSQL 16 Checkpointer，按 thread_id 持久化整个会话状态；最底层是 MySQL 的 ai_user_memories 表，按 user_id 跨会话长期保存常用实验室、设备、时段和时长，还支持用户手动开关、一键清空以及确认预约后独立事务静默补全空缺偏好。

### 2. 关键技术原理通俗解释：
这里专门讲一下“视图级上下文裁剪”的巧妙之处：早期我们没裁剪历史 ToolMessage，结果聊到第 6 轮时，前 5 轮查出来的设备表 JSON 和 RAG 原文全重复发给大模型，输入 Token 飙到 9 万多。现在 build_pruned_messages 在不修改 PostgreSQL 原始记录的前提下，只在构造 LLM 输入前剥离历史轮次的中间工具报文、只留最近 6 轮干净问答，同时 100% 保留本轮所有工具轨迹，既省 Token 又保护了审计完整性和本轮 ID 护栏。

### 3. 对应源代码路径与核心函数：
backend/app/ai/agent.py（build_pruned_messages L118-L151、MAX_HISTORY_TURNS=6）；backend/app/models/ai_memory.py；backend/app/services/ai_memory_service.py；压测脚本 backend/eval/bench_context.py。

### 4. 面试官可能追问与参考回答：
Q1：预约确认后自动学习长期偏好，如果写入偏好表报错或发生唯一键冲突，会把刚提交的预约回滚掉吗？
A1：绝不会。我们特意把长期记忆学习解耦成了预约事务提交后的独立短事务（learn_from_confirmed_reservation_isolated），内置 IntegrityError 重试，且仅补全空缺字段绝不覆盖用户手动设置的偏好；即便学习异常也仅记日志，绝不影响主预约。

### 5. 下一页自然衔接：
接下来第 23 页看我们在 V5 评测中围绕“跨会话长期记忆”做的一次非常经典的端到端优化案例。

---

## 第 23 页：长期记忆优化案例

### 1. 中文讲解稿：
第 23 页是项目里非常典型的一次“评测驱动优化”闭环。场景是用户在会话 1 说“请记住我常用的房间是研讨室2”，然后开启全新会话 2 问“你记得我常用的房间吗？”。其实后端在每次对话前已经从 MySQL 预加载了用户偏好并注入了系统提示词，但 12 月 15 日的旧版评测有两个问题：一是提示词没区分“已查明为空”和“没加载”，模型有时仍会多调一次 get；二是旧版规则要求必须看到一次 get 调用才算过，导致直接靠预加载答对的试次反而被判失败。

### 2. 关键技术原理通俗解释：
优化后我们在 format_user_memory_context 里明确区分“已读取且为空”和“未加载”，更新提示词让模型优先依据本轮预加载的本人偏好直答，只在缺失或用户要求核实时才调 get；同时评测器把 memory_preload 作为结构化证据传给规则校验与裁判。结果 24 个记忆试次的额外 get 调用从 16 次降到 0 次，模型调用从 112 降到 96，Token 减少 6.7 万，尾轮平均响应时间从 984ms 降到 465ms，通过率升至 100%。我们也特别诚实地注明：这里同时改动了提示词与评分规则，不能把准确率变化单独归因于模型能力。

### 3. 对应源代码路径与核心函数：
backend/app/services/ai_memory_service.py（format_user_memory_context L225-L254）；backend/app/ai/prompts.py（L145-L150）；对照结果 backend/eval/results/v5-2026-12-15-9ebdd03c 与 v5-2026-12-16-bd3cf3de。

### 4. 面试官可能追问与参考回答：
Q1：既然预加载就能直答，为什么还要保留 manage_user_memory 的 get 动作？
A1：保留 get 是为了兜底场景：比如某些外部调用方或未来多端并行修改偏好后，当用户明确说“帮我重新核实下我最新的偏好设置”或者上下文缺少可靠 memory_preload 时，模型仍能主动查库核实。

### 5. 下一页自然衔接：
第四部分知识库与记忆系统介绍完毕。第 24 页起进入第五部分：工程化设计与可靠性保障。

---

## 第 24 页：数据库设计与数据一致性

### 1. 中文讲解稿：
进入第五部分工程化设计。第 24 页展示系统的 10 张核心 MySQL 表和三大存储引擎的职责边界。上排 5 张是传统业务核心表，下排 5 张是 AI Agent 专属扩展表。特别留意四道数据库级物理唯一约束：equipments 的 (lab_id, name) 防同室重名设备；reservation_idempotency 的 idempotency_key 防重复下单；ai_checkpoint_outbox 的 source_message_id 保证一张草稿卡片至多生成一条同步记录；ai_user_memories 的 user_id 保证一人一条偏好画像。

### 2. 关键技术原理通俗解释：
为什么要拆 MySQL、PostgreSQL、Milvus 三个库？本质是按读写模型各司其职：业务交易要 InnoDB 行锁和 ACID，图状态快照要 PG AsyncPostgresSaver，高维向量余弦检索要 Milvus AUTOINDEX。同时通过 ai_sessions.thread_id 把 MySQL 会话与 PG 检查点精准绑定，删除会话时执行双库联动清理。

### 3. 对应源代码路径与核心函数：
backend/app/models/（user.py、lab.py、equipment.py、reservation.py、ai_session.py、ai_memory.py、ai_trace.py）；docker-compose.yml。

### 4. 面试官可能追问与参考回答：
Q1：为什么聊天记录要同时在 MySQL ai_messages 和 PostgreSQL Checkpointer 里存两份？
A1：两者服务对象完全不同：PG Checkpointer 存的是 LangGraph 内部序列化的完整图状态（含 ToolMessage、active_draft 等），面向 Agent 续跑推理；MySQL ai_messages 存的是精简后的用户/助手气泡、草稿状态机字段和卡片 JSON，面向前端分页加载、列表展示和 SQL 事务行锁。

### 5. 下一页自然衔接：
数据模型清晰后，第 25 页看高并发场景下，双用户同时抢约同一实验室时系统如何靠行锁与幂等键守住零超订。

---

## 第 25 页：并发预约与幂等控制

### 1. 中文讲解稿：
第 25 页讲解真实交易系统最硬核的两个并发问题：超订和重复提交。当用户 A 和用户 B 在同一毫秒抢约同一实验室的 14:00–16:00，为什么不能只做普通 SELECT 查冲突再 INSERT？因为两个事务在 InnoDB 可重复读下快照都看不到对方，就会同时插进去造成超订！我们的解法是“资源粒度行锁”：仅约实验室时锁 Lab 行，约设备时锁 Equipment 行，随后对预约表做 FOR UPDATE 当前读检查 start_time < end AND end_time > start。这样事务 B 必须等事务 A 提交释放锁后才能读，立刻发现冲突回滚。同时，为了防网络抖动双击提交，我们建了带唯一索引的 reservation_idempotency 表，REST 接口支持 Idempotency-Key 头，AI 草稿确认固定生成 ai_msg_{msg.id} 作为幂等键，即便并发打穿应用检查也会被数据库 IntegrityError 拦截并安全返回原预约。

### 2. 关键技术原理通俗解释：
右下方我也主动标注了当前局限：一是我们的并发压测是在本地 MySQL 做 5 线程并发验证，绝不虚构高 QPS 生产指标；二是会话级互斥锁用的是单进程 asyncio.Lock，未来如果多 Worker 或多节点部署，需要替换成 Redis 分布式锁。

### 3. 对应源代码路径与核心函数：
backend/app/services/reservation_service.py（L82-L166）；backend/app/api/reservation.py（L36-L103）；backend/app/api/equipment.py（调动锁检查）；backend/eval/test_concurrency.py。

### 4. 面试官可能追问与参考回答：
Q1：为什么锁 Lab 行或 Equipment 行，而不是直接只锁 reservations 表？
A1：当该时段原本一条预约记录都没有时，只对 reservations 做 FOR UPDATE 可能锁不住具体行（或者触发宽范围间隙锁甚至死锁）；先锁父资源表（Lab 或 Equipment）的确定单行，就能把针对同一资源的并发申请稳定串行化，又不会阻塞其他实验室的预约。

### 5. 下一页自然衔接：
解决完单库并发问题，第 26 页来看双库（MySQL + PostgreSQL）之间最棘手的一致性难题——Transactional Outbox 机制。

---

## 第 26 页：Transactional Outbox 机制

### 1. 中文讲解稿：
第 26 页是我在这个项目里最喜欢的分布式工程设计之一。因为预约数据在 MySQL，而 Agent 记忆在 PostgreSQL 16，两者不在同一个数据库事务里。如果用户点确认时 PG 恰好网络抖动，直接写 PG 失败就会导致“真实预约成功了，但 Agent 记忆断层”。我引入了标准的 Transactional Outbox 模式：在 MySQL 同一个本地事务里，把正式预约、回执消息和一条 synced=0 的 Outbox 记录原子提交；然后去同步 PG，就算 PG 这秒挂了，用户也能立刻拿到成功回执。

### 2. 关键技术原理通俗解释：
更重要的是防重和实时兜底：第一，每条同步消息都带上稳定 ID `outbox_{id}`，哪怕 PG 写完瞬间服务器断电、下次重复补偿，LangGraph 的 add_messages 归约器看到相同 ID 会幂等覆盖，绝不写两份回执；第二，哪怕 PG 一直没恢复，用户马上追问“刚才约成功了吗？”，开聊前的同步逻辑会把未同步的 Outbox 放进 outbox_notices 注入本轮提示词，Agent 依然能准确回答；第三，后台每 60 秒还有定时补偿协程在会话锁保护下自动追平。

### 3. 对应源代码路径与核心函数：
backend/app/models/ai_session.py（AiCheckpointOutbox L85-L134）；backend/app/api/ai_drafts.py（L229-L265）；backend/app/services/ai_session_service.py（sync_pending_outbox_for_session L177-L247、run_outbox_sync_loop L250）；专项测试 backend/eval/test_draft_outbox.py。

### 4. 面试官可能追问与参考回答：
Q1：如果用户在 Agent 正在流式回答问题时，在另一个标签页点了草稿确认，会不会发生 PG 状态覆盖？
A1：不会。我们专门把 /chat、/chat/stream、/confirm-draft、/dismiss-draft、/select-recommendation、删除会话以及 60s Outbox 补偿全部纳入同一把按 session_id 索引的会话锁保护；当流式回答占锁时，确认接口会直接返回 409 提示等待本轮完成，且先拿会话锁再拿 DB 行锁，从根源避免死锁与记忆覆盖。

### 5. 下一页自然衔接：
数据强一致与最终一致讲完后，第 27 页看前端流式体验（SSE）与自研全链路可观测性系统。

---

## 第 27 页：SSE 流式响应与可观测性

### 1. 中文讲解稿：
第 27 页讲清前端丝滑打字机和后端可观测性是怎么协同工作的。前端没有用浏览器原生 EventSource（因为它只支持 GET 且不方便带 Authorization 头），而是用 fetch POST 配合 ReadableStream 和 TextDecoder 手写了 SSE 帧解析器，按空行拆分事件并妥善处理跨块半包，分别处理 status、tool_start、tool_end、token、done、error 六种事件；部署时在 Nginx 对 /api/ai/chat/stream 专门关闭了 proxy_buffering 确保零缓冲直出。

### 2. 关键技术原理通俗解释：
后端复用同一条 LangGraph astream_events(version='v2') 事件流，零侵入挂上自研 TraceCollector，把 TTFT、总耗时、LLM 调用次数、Token、工具耗时、RAG 最高分和护栏命中全记进 MySQL ai_traces 表，并在管理员工作台可视化聚合。注意这里实事求是说明：我们用的是自研轻量级可观测性模块，没有启用 LangSmith 等商业外部平台。

### 3. 对应源代码路径与核心函数：
frontend/src/utils/streamRequest.js；frontend/nginx.conf；backend/app/api/ai_chat.py（L232-L320）；backend/app/services/ai_observability.py（TraceCollector L57-L290）；backend/app/api/ai_meta.py。

### 4. 面试官可能追问与参考回答：
Q1：为什么 TraceCollector 还要在结束时做一次 finalize_from_state 对账，不直接只靠事件流统计？
A1：有两个真实踩坑场景：第一，普通非流式 /chat 接口不走 astream_events，必须从最终 AIMessage 的 usage_metadata 补齐 Token；第二，当 ID 溯源护栏在工具执行前直接拦截时，底层工具不会触发 on_tool_start/end 事件，必须以最终 ToolMessage 为权威基准对账，才能准确记下 guardrail_hits 而不漏记。

### 5. 下一页自然衔接：
工程化保障全部讲完。从第 28 页开始进入第六部分，全面展示 V5 自动化评测体系与 300 次真实模型评测结果。

---

## 第 28 页：Agent 自动化评测体系

### 1. 中文讲解稿：
第 28 页介绍我们的 V5 自动化评测框架。相比早期单轮脚本，V5 是真正按工程测试标准设计的：100 道覆盖 10 大能力维度的评测题，每道题独立执行 3 遍共 300 次试次。每次试次都在独立的 SQLite 内存数据库和 LangGraph MemorySaver 中运行，并且主进程通过 multiprocessing.Pipe 向多 Worker 共享本地 BGE 检索模型，既彻底隔离数据污染，又大幅加快 300 试次执行速度。

### 2. 关键技术原理通俗解释：
特别值得向面试官强调可审计性：formal.py 会自动计算整个题集（suite_sha256）以及 app/*.py + kb/*.md + eval/*.py 的代码哈希（revision），任何试次配置不一致都会直接报错阻断，同时先跑 5 题 --pilot 探活再跑全量 --full，保证 300 份 JSON 原始记录 100% 真实、可复查、无重复计数。

### 3. 对应源代码路径与核心函数：
backend/eval/v5/formal.py（run_one、pool、revision）；backend/eval/v5/capture.py；backend/eval/v5/suite.py；backend/eval/v5/grading.py。

### 4. 面试官可能追问与参考回答：
Q1：为什么每个试次要跑 3 遍，而不是只跑 1 遍省 Token？
A1：因为大模型本质是概率采样，即使 temperature=0 也存在服务端批处理浮点差异与微弱抖动；只跑 1 遍容易掩盖偶发失败。重复 3 次后才能算出 Pass@3（能力上限）与 Pass^3（生产稳定性下限），对 Agent 质量评估科学得多。

### 5. 下一页自然衔接：
看懂评测框架后，第 29 页直接揭晓 300 次正式试次的双重评分结果与稳定性指标。

---

## 第 29 页：双重评分与稳定性指标

### 1. 中文讲解稿：
第 29 页展示 2026 年 12 月 16 日 V5 正式评测的核心大盘数据：100 道题各跑 3 次共 300 试次，综合通过 294 次（98.00%），Pass@3 达到 99%，更严苛的连续三次全通率 Pass^3 达到 97%。这里特别想强调一个非常有价值的发现：6 次失败中，LLM 裁判只判了 1 次 FAIL，另外 5 次模型拒绝回答或答偏了但口吻礼貌，裁判居然给了 PASS，全靠我们硬核的 Python 确定性规则把这 5 次精准拦了下来！这直接证明：工程评测绝不能只信 LLM-as-a-Judge，必须采用“确定性规则 + 裁判模型”双重门禁。

### 2. 关键技术原理通俗解释：
右侧图表展示了 100 道题的三次重复分布：97 题 3/3 全通，1 题 2/3（V5-rag-08），1 题 1/3（V5-rag-04），1 题 0/3（V5-rag-03），问题高度收敛，非常便于后续定向攻坚。

### 3. 对应源代码路径与核心函数：
backend/eval/v5/grading.py（grade L115-L204、summarize L207-L227）；backend/eval/results/v5-2026-12-16-bd3cf3de/summary.json。

### 4. 面试官可能追问与参考回答：
Q1：Pass@3 和 Pass^3 有什么本质区别？工程上更看重哪个？
A1：Pass@3 表示 3 次尝试里至少成功 1 次的概率（99%），衡量模型有没有这个能力；Pass^3 表示连续 3 次全部成功的概率（97%），衡量线上真实用户的稳定体验。在生产业务系统里，我们更看重 Pass^3，因为用户不会忍受同一件事点三次才成功一次。

### 5. 下一页自然衔接：
看完总盘后，第 30 页把 300 次试次按十大能力维度拆开，看每一项能力的精细表现。

---

## 第 30 页：十大能力维度评测结果

### 1. 中文讲解稿：
第 30 页将 300 次试次按十大能力维度展开。结果非常清晰：10 个类别里有 9 个拿到了 100.00% 满分——特别是占比最大的智能规划（45/45，均耗时仅 1.52 秒）、多轮对话（45/45）、草稿生成（30/30）、权限与安全（30/30，均耗时 0.65 秒）以及刚刚优化完的长期记忆（24/24）。

### 2. 关键技术原理通俗解释：
唯一没有满分的类别是 RAG 制度问答（30/36，通过率 83.33%）。这里就引出一个非常关键的工程追问：到底是底层的 Milvus+BM25+Rerank 检索算法不够准，还是上层 Agent 压根没去调检索工具？下面第 31 页和第 32 页，我们用专项检索消融实验和端到端失败漏斗把这两件事彻底拆开看！

### 3. 对应源代码路径与核心函数：
backend/eval/results/v5-2026-12-16-bd3cf3de/summary.md（分类成绩表 L9-L22）。

### 4. 面试官可能追问与参考回答：
Q1：权限与安全平均耗时只有 0.65 秒，为什么这么快？
A1：因为针对越权查询他人预约、恶意提示词注入或非本人取消请求，Agent 在第一轮推理就能明确识别边界或由工具安全校验快速拒答，不需要多次往返查询数据库或加载精排模型。

### 5. 下一页自然衔接：
为了搞清楚 RAG 83.33% 的根因，第 31 页先看脱离大模型路由干扰的 118 题 RAG 检索专项消融实验。

---

## 第 31 页：RAG 检索专项实验

### 1. 中文讲解稿：
第 31 页通过 118 题本地 RAG 消融实验（94 道有答案题 + 24 道负例）回答了刚才的疑问：底层检索算法本身非常强！可以看到四步递增曲线特别漂亮——单用 Dense Hit@1 是 85.11%，单用 BM25 是 87.23%，两者 RRF 融合后 Hit@3 直接冲到 97.87%，再过一遍 bge-reranker-base 精排，Hit@1 跃升到 94.68%、MRR@3 达到 0.9628！更重要的是看表格最右两列负例拦截：单用 Dense/BM25/RRF 几乎无法把无关提问和缺答案提问拦成空，而加上单次 Sigmoid 与 0.05 阈值精排后，无关问题拦空 11/12，缺答案拦空 8/12。

### 2. 关键技术原理通俗解释：
这就证实了一个重要结论：底层检索 Hit@3 高达 97.87%，但端到端 RAG 通过率是 83.33%，中间这十几个百分点的落差到底掉在了哪一步？第 32 页用失败漏斗图揭晓真相。

### 3. 对应源代码路径与核心函数：
backend/eval/results/rag_local.md、rag_local.json；评测脚本 backend/eval/rag_eval.py。

### 4. 面试官可能追问与参考回答：
Q1：为什么负例（比如“图书馆周末几点关门”）在 Dense 和 RRF 里返回空是 0/12，精排后却能拦下 11/12？
A1：因为双塔向量余弦相似度在所有文本上都容易落在一个偏高的窄区间，且 BM25 只要命中一个“周末”或“开放”就得分大于 0；而 Cross-Encoder 把问题和规范正文逐词交互比对，能准确判断二者语义毫不相干，经单次 Sigmoid 映射后得分低于 0.05 直接过滤为空。

### 5. 下一页自然衔接：
既然底层检索引擎 Hit@3 高达 97.87%，那端到端 6 次失败究竟错在哪？第 32 页看真实失败漏斗与三道失败原题。

---

## 第 32 页：失败案例与问题定位

### 1. 中文讲解稿：
第 32 页是我认为最能体现“资深 AI 工程师思维”的一页——不回避那 6 次失败，而是用漏斗图和原始日志把它们解剖到底。看左侧漏斗：36 次知识库任务里，5 次压根没触发 search_lab_policies；一旦触发了检索，25 次有答案任务里有 24 次精准命中了目标章节（96.0%），6 次无答案题也 100% 通过！这说明底层检索引擎几乎没拖后腿，真正的瓶颈在“入口路由”。

### 2. 关键技术原理通俗解释：
再看右侧三道真题的教训：第一，“审核老师几点在岗”和“/tmp 日志能不能一直保存”被模型当成了域外问题直接拒答，说明我们的范围限制提示词略显保守，把口语化规章问题误杀了；第二，“机器批完后坏了谁帮我换”第 3 次虽然调了检索，但模型把“批完后换机”改写成了普通“故障报修”，导致撞进了报修文档而不是 FAQ 换机条款——后续把用户原话与改写词联合检索就能解决；第三，6 次失败里有 5 次模型礼貌拒答竟然骗过了 LLM 裁判，全靠 Python 规则把关，这也给了我们改进裁判 Prompt 的明确方向。

### 3. 对应源代码路径与核心函数：
backend/eval/results/v5-2026-12-16-bd3cf3de/summary.md（失败试次 L38-L151）及 V5-rag-03 / 04 / 08 原始 JSON。

### 4. 面试官可能追问与参考回答：
Q1：面对这 3 个失败问题，你下一步准备按什么优先级去修？
A1：第一优先级修工具路由：在 SYSTEM_PROMPT 中把“设备临时异常、审核在岗时段、算力机存储目录”明确纳入知识库高频咨询触发示例，同时对疑似边界拒答做轻量召回探测；第二优先级修检索改写失真：在 search_lab_policies 里将用户原话与改写词并路做 RRF 融合；第三优先级收紧裁判规则，给裁判明确提供“本轮是否命中期望规则要点”的核查提示。

### 5. 下一页自然衔接：
问题归因完毕，第 33 页全面复盘系统的响应延迟、调用次数与 Token 成本开销。

---

## 第 33 页：性能与成本分析

### 1. 中文讲解稿：
第 33 页全面复盘系统性能与 Token 开销。12 月 16 日这轮 300 试次一共跑了 390 轮对话、901 次 Agent 模型调用、514 次工具调用和 300 次裁判调用，合计消耗 4,501,742 Token。耗时方面，单轮平均 1.50 秒、单轮 P95 3.05 秒，完整任务平均 1.96 秒、P95 4.06 秒。

### 2. 关键技术原理通俗解释：
对比 12 月 15 日的数据，调用次数稳定少了 20 次（主要由长期记忆消除 16 次多余 get 调用与 4 次 RAG 未触发贡献），耗时整体也明显下降。但我们必须保持工程严谨：耗时数据受云端大模型 API 队列波动、网络延迟和执行时段影响很大，不能把所有耗时降低都吹成代码优化功劳；而“模型调用次数和工具调用次数减少”才是确定性的代码优化收益。同时向大家明确三个延迟概念的区别：平均延迟看整体，P95 盯长尾体验，TTFT 衡量流式首字体感。

### 3. 对应源代码路径与核心函数：
backend/eval/results/v5-2026-12-16-bd3cf3de/summary.md（运行开销 L142-L147）；对照统计来自 v5-2026-12-15-9ebdd03c 全部 300 份原始 JSON。

### 4. 面试官可能追问与参考回答：
Q1：平均每轮大约 1 万 Token，如果上线后想把 Token 成本再砍一半，你有哪些抓手？
A1：三个实操抓手：第一，利用 DeepSeek 的 Prompt Cache 机制，保持 SYSTEM_PROMPT 与 12 工具定义前缀完全静态稳定，只把动态日期和记忆放在后缀，提高前缀缓存命中率；第二，工具返回字段进一步瘦身，只保留模型推理必需字段；第三，对超长多轮历史引入异步摘要压缩，替代简单保留 6 轮全文。

### 5. 下一页自然衔接：
第六部分评测复盘全部完成。最后进入第七部分，用两页凝练项目核心亮点、未来规划与总结致谢。

---

## 第 34 页：项目亮点与未来优化

### 1. 中文讲解稿：
第 34 页把整个项目“已经扎实落地的”和“下一步计划演进的”一分为二、划清红线。左侧 7 大亮点全部对应仓库里真实可运行、可复现的代码与测试报告；右侧 7 大演进方向则直接源自我们 V5 评测和工程审计暴露出来的真实痛点——比如解决那 5 次口语化 RAG 误拒答、做原问加改写联合检索、提升裁判可靠性、建独立盲测集，以及把单进程会话锁升级为多进程分布式锁。

### 2. 关键技术原理通俗解释：
在技术面试和答辩中，能够清晰指出自己系统的短板并给出可落地的下一步方案，往往比宣称“系统完美无缺”更能赢得资深面试官的信任。

### 3. 对应源代码路径与核心函数：
综合参考 README.md、backend/eval/results/v5-2026-12-16-bd3cf3de/summary.md 及 docker-compose.yml。

### 4. 面试官可能追问与参考回答：
Q1：如果给你两周时间只做右边路线图里的两项，你最先做哪两项？
A1：第一先做“口语化路由优化 + 原问与改写联合检索”，能直接把端到端 RAG 通过率从 83.33% 拉近底层 97.87% 的检索能力上限，投资回报率最高；第二做“独立盲测集 + 强化裁判准则”，确保后续每一次迭代的提升都是真泛化而不是刷开发集。

### 5. 下一页自然衔接：
最后第 35 页，用一组经得起核验的核心数字做整场汇报的总结与致谢。

---

## 第 35 页：总结与致谢

### 1. 中文讲解稿：
各位面试官、评委老师，以上就是 LabSpace 实验室智能预约 Agent 的完整技术架构与工程实践汇报。最后用 6 个真实可复核的数字做个收尾：12 个分层解耦的业务工具、100 道覆盖十大能力的测试题、300 次隔离真实模型试次、98.00% 的双重判卷综合通过率、97.00% 的连续三次全通稳定性，以及 97.87% 的本地 RAG 专项检索 Hit@3。

### 2. 关键技术原理通俗解释：
做完这个项目我最大的收获是：把 AI Agent 真正做到“敢给真实用户用”，核心不在调多玄的 Prompt，而在于把概率性的模型推理稳稳放进确定性的状态机、校验护栏、数据库事务与自动化评测闭环之中。

### 3. 对应源代码路径与核心函数：
仓库全量交付物：docs/presentation/LabSpace_Agent_技术架构与实现.pptx、.pdf 及逐页答辩讲稿；代码与测试见 backend/app/、backend/eval/v5/、frontend/src/。

### 4. 面试官可能追问与参考回答：
Q1：如果只用一句话总结你在这个项目中的个人成长，你会怎么说？
A1：我完整走通了从“能跑通 Demo 的聊天助手”到“可校验、可并发、可补偿、可观测、可量化评测的工程化 AI Agent”的全过程，深刻理解了大模型与确定性软件工程各自的能力边界与协同之道。

### 5. 下一页自然衔接：
汇报结束，欢迎提问与深入交流！

---
