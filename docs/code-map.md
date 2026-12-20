# 第一次读 LabSpace，先跟着一笔预约走

**这是给学生和管理员用的实验室预约系统。** 学生可以自己填表，也可以让聊天助手帮忙找房间、填草稿。学生提交申请，管理员审核。想知道预约到底有没有通过，去看「我的预约」里的状态。

先用浏览器打开 [数据流回放](./data-flow.html)，跟着房间编号 6 从一个工具走到另一个工具。只想看预约操作顺序，可以打开 [预约流程演示](./start-here.html)。两页都能离线使用，无需安装依赖。

## 一、先搞懂三个按钮

假设你要开一次 35 人的组会。你在聊天页说「后天下午两点到六点之间，找间能坐 35 人的实验室，用两小时」。

| 你做什么 | 系统做什么 | 你手里有什么 |
|---|---|---|
| 点「发送」 | 助手把条件交给查空位的程序，程序查数据库、算时间 | 几个可选方案 |
| 点「选择方案」 | 后端复核选项，填好一张申请表 | 一份可修改的草稿，时段还没被占用 |
| 点「确认提交」 | 后端重新检查，成功后保存申请 | 一条有编号的待审核预约，时段已计入占用 |

**为什么已经有方案，还要检查两次？** 假设你在看卡片时，另一位同学先提交了同一间实验室、同一时段的申请。你看到的推荐已经过时，程序得在提交时再查一次。项目把待审核和已通过的预约都算作有效占用。

有两个容易混淆的动作。放弃草稿只会丢掉这张待提交的表。取消预约是在改一条已经有预约编号的记录。

**试着合上文档回答**：我点了方案 1，后来说「往后推半小时」，随后关闭了网页。我产生了几条正式预约？

<details>
<summary>看答案</summary>

0 条。即使页面已经保存聊天记录和修改后的草稿，仍需要你点「确认提交」并通过后端校验。提交后是「待审核」，管理员通过后才是「已通过」。
</details>

## 二、第一次读代码，只找四个地方

在 VS Code 或 Antigravity 里打开项目根目录。按 **Ctrl+P** 输入下列文件名，打开后按 **Ctrl+F** 搜索函数名。函数就是一段有名字、可以被调用的代码。遇到不懂的语法可以先跳过，先找它接收什么、最后交出去什么。

### 1. 你写的那句话去了哪里？

打开 [AiChatView.vue](../frontend/src/views/AiChatView.vue)，搜 `sendMessage`。

找 `const payload = { message: content }`。可以把它读作「把输入框里的文字装进一个叫 message 的字段」。继续看到 `/api/ai/chat/stream` 就停下。这是网页要把消息送到的地址。

网页上能看到的聊天框、按钮和卡片属于**前端**，本项目用 Vue 编写。接收请求、查询数据和执行规则的程序属于**后端**，主要用 Python 编写。

### 2. 后端收到消息，怎样回复？

打开 [ai_chat.py](../backend/app/api/ai_chat.py)，搜 `chat_stream`。

看 `target_graph.astream_events`。这行开始接收助手工作时产生的事件。网页不必等整段回答写完，每收到一小段文字就能显示出来。这种从服务器持续往网页推送事件的方式叫 **SSE**。

| 在代码里看到 | 网页上发生什么 |
|---|---|
| `tool_start` | 显示正在查询或处理的进度 |
| `token` | 在回答末尾追加一小段文字 |
| `done` | 本轮回答结束，展示返回的推荐或草稿 |

想看两边怎样接上，回到第一个文件，搜 `handleStreamEvent`。这里的 `done` 只表示聊天回复结束。

### 3. 到底是谁算出哪间房有空？

打开 [reservation_planner.py](../backend/app/services/reservation_planner.py)，搜 `plan_reservation_slots`。大模型把日常用语转换成程序能处理的条件。这个函数负责实际计算。

| 人说的话 | 程序收到的条件 |
|---|---|
| 至少能坐 35 人 | `min_capacity = 35` |
| 连用两小时 | `duration_minutes = 120` |
| 下午两点到六点之间 | `earliest_start = "14:00"`、`latest_end = "18:00"` |

拿纸算一遍。甲室只能坐 30 人，先排除。乙室能坐 36 人，14:00 到 16:00 已被占用，剩下 16:00 到 18:00 刚好够用。丙室能坐 40 人，但只剩一小时，也排除。最后乙室是可行方案。搜 `_subtract_intervals` 就能找到程序怎样减去已占用时段。

### 4. 哪一行让申请真正生效？

打开 [ai_drafts.py](../backend/app/api/ai_drafts.py)，先搜 `select_recommendation`，再搜 `confirm_draft`。文件里确认函数写在前面，实际使用顺序是先选择、再确认。

在 `confirm_draft` 的新建预约分支里依次找这四处：

1. `validate_reservation_rules(` 检查房间、时间和冲突等条件。
2. `reservation = Reservation(` 准备一条预约记录。
3. `status=0` 把新申请标成待审核。
4. 在 `AiCheckpointOutbox(` 之后找到 `db.commit()`，把这次预约及相关记录一起提交给数据库。

想知道审核结果怎么改变，去 [reservation.py](../backend/app/api/reservation.py) 搜 `review_reservation`。状态编号可以在 [预约表定义](../backend/app/models/reservation.py) 查到：0 待审核，1 已通过，2 已拒绝，3 已取消。

## 三、Agent 比普通表单多做了什么？

直接填表时，你已经选定房间、日期、起止时间，网页可以直接把字段发给后端。走聊天时，你可能只说了「35 人、下午、两小时」。**助手要判断哪些条件已经给了、还需要问什么、该调用哪个函数。**

大模型负责读懂话和提出下一步操作。工具就是项目允许它调用的函数。把模型、工具和这段对话的上下文组织到一起，就构成了这里的 Agent。

打开 [agent.py](../backend/app/ai/agent.py)，搜 `g_builder.add_node`，先认出三个名字。LangGraph 是安排这几步执行顺序的库。

```text
收到一句话 → chat（模型判断下一步）
                ├─ 能回答了 → 本轮结束，交给网页显示
                └─ 还要查数据 → tools（执行指定函数）
                                    ↓
                               sync_task_state（记下结果）
                                    ↓
                               回到 chat，带着结果继续判断
```

例如「往后推半小时」省略了房间和原来的时间。程序把当前草稿 `active_draft` 提供给模型。它可选择修改工具，让工具将时间推后 30 分钟并重新校验。点击推荐卡片则由网页直接请求后端，省去这一轮模型判断。

**按问题找工具。** 下面这些函数都在 [ai_tools.py](../backend/app/ai_tools.py) 里，先挑你感兴趣的一行看。

| 你想弄懂的行为 | 搜索这些名字 |
|---|---|
| 查实验室和设备 | `search_open_labs`、`search_lab_equipment` |
| 查某天已被占用的时间 | `get_lab_booked_slots`、`get_equipment_booked_slots` |
| 推荐方案、用文字选方案或改草稿 | `recommend_reservation_slots`、`update_active_reservation_draft` |
| 已经知道具体地点和时间，直接准备草稿 | `prepare_lab_reservation`、`prepare_equipment_reservation` |
| 查看我的预约、准备取消草稿 | `get_my_reservation`、`prepare_cancel_reservation` |
| 查制度、管理个人偏好 | `search_lab_policies`、`manage_user_memory` |

## 四、为什么要存这么多份数据？

| 想回答的问题 | 正常部署时去哪里找 | 代码入口 |
|---|---|---|
| 我有没有提交？审核通过了吗？ | MySQL 的 `reservations` 表保存正式预约 | [预约记录](../backend/app/models/reservation.py) |
| 重新打开网页，聊天和草稿怎么还在？ | MySQL 的 `ai_sessions`、`ai_messages` 保存会话、消息和卡片状态 | [会话记录](../backend/app/models/ai_session.py) |
| 同一次聊天里“第二个”指哪个方案？ | PostgreSQL 保存助手每一步的状态快照，称为 Checkpoint。下一轮还会从 MySQL 核对当前待确认草稿 | [会话状态](../backend/app/services/ai_session_service.py) |
| 换个会话，为什么还知道我的常用设备？ | 启用长期偏好后，按用户存到 MySQL 的 `ai_user_memories` | [偏好服务](../backend/app/services/ai_memory_service.py) |
| 实验室的规章怎么查？ | 原文在 [手册目录](../backend/data/kb/)，Milvus 帮忙找意思相近的段落，再结合关键词匹配和重新排序 | [知识库检索](../backend/app/kb.py) |

“预约要遵守什么规定”适合先查手册再回答，这种做法叫 **RAG**。“现在还有没有空位”得查实时预约记录。手册写着下午开放，也可能所有房间都已经被订满。

## 五、以后遇到这些词，再回来查

| 看到的词 | 在这个项目里解决什么问题 |
|---|---|
| API / FastAPI | 网页和后端按约定交换数据。API 是这套约定下的调用入口，FastAPI 是用来编写这些入口的 Python 框架。见 [后端入口](../backend/app/main.py) |
| JWT | 登录后网页带着一份签名凭证发请求，后端验证后确定当前用户身份。见 [身份校验](../backend/app/dependencies/auth.py) |
| SQLAlchemy | 让 Python 代码用对象和查询操作数据库。看到 `db.query` 就是准备查询，`db.add` 把对象加入当前数据库会话 |
| MCP | 让程序按统一方式发现、调用工具。这里可以选择从 [MCP 服务](../backend/app/mcp_server.py) 加载 5 个查询和规划工具，也可以用本地函数 |
| 事务 / 行锁 | 事务让一组相关修改一起成功或回滚。行锁让同一资源上需要加锁的提交按顺序处理。见 [预约规则](../backend/app/services/reservation_service.py) |
| 幂等 | 同一张草稿重复确认，返回第一次的预约结果，避免创建两条申请 |
| Outbox | 写预约时一起记下「需要同步给助手的回执」。如果更新对话记忆暂时失败，后台能按这条记录重试。见 [同步服务](../backend/app/services/ai_session_service.py) |
| Trace | 一次对话请求的运行记录，能查耗时、调用的工具和错误。见 [监控服务](../backend/app/services/ai_observability.py) |
| Docker Compose / CI | 前者把多个服务按 [配置](../docker-compose.yml) 启动，后者按 [工作流](../.github/workflows/ci.yml) 自动运行构建和测试。初学可以稍后再看 |

## 六、想动手时，用自带的隔离练习

现有 Windows 开发环境里，在项目根目录的 PowerShell 运行：

```powershell
.venv\Scripts\python.exe -B -X utf8 backend/tests/run_ci_tests.py
```

[这个脚本](../backend/tests/run_ci_tests.py) 用临时数据库、模拟模型和内存中的对话状态。它自己建练习用的房间和用户，无需启动项目或调用付费模型。先看输出中的 `[CI-3]`。脚本会故意模拟一次偏好写入失败，因此可能出现一段 `IntegrityError` 日志。核对结尾四组检查是否都显示 PASS。

回到脚本，搜 `capacity = 10`。先猜 35 人的草稿还能不能提交，再看下面的 `assert cap_blocked`。这里的 `assert` 表示程序要求这个判断必须成立。接着看恢复到 36 人、连续确认两次时，为什么两个预约编号相同。

这个练习验证的是推荐卡片路径。它用预先写好的模型回复来检查后端逻辑，不能衡量真实模型能否每次都听懂用户。其他 `backend/eval/` 脚本有些会连接配置中的数据库、改动数据或调用外部模型，入门练习用上面这一条就够了。
