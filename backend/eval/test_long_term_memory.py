"""第三优先级专项回归测试：用户级跨会话长期记忆（CRUD 隔离、启停开关、上下文注入、确认自动学习与对话内工具管理）。

零外网 LLM 开销，测试结束后精确清理测试数据，不污染业务表。
"""

import asyncio
import json
import sys
import uuid
from datetime import timedelta
from pathlib import Path

from langchain_core.messages import AIMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ai import agent as agent_mod
from app.ai.agent import build_agent_graph
from app.api.ai import (
    close_checkpointer,
    confirm_draft,
    delete_my_ai_memory,
    get_my_ai_memory,
    init_checkpointer,
    update_my_ai_memory,
)
from app.database import Base, SessionLocal, engine
from app.models.ai_memory import AiUserMemory
from app.models.ai_session import AiMessage, AiSession
from app.models.reservation import Reservation
from app.models.user import User
from app.schemas.ai import UpdateUserMemoryRequest
from app.services.ai_memory_service import format_user_memory_context
from app.utils.time_utils import now_china


async def main():
    Base.metadata.create_all(bind=engine)
    future_day = (now_china().date() + timedelta(days=11)).strftime("%Y-%m-%d")
    thread_id = f"test_ltm_{uuid.uuid4().hex[:8]}"
    created_session_id: int | None = None
    created_res_id: int | None = None

    # 备份 user 1 原有偏好记录（若存在）以便测试后恢复
    orig_mem_snapshot = None
    with SessionLocal() as db:
        row = db.query(AiUserMemory).filter(AiUserMemory.user_id == 1).first()
        if row is not None:
            orig_mem_snapshot = {
                "enabled": row.enabled,
                "auto_learn": row.auto_learn,
                "preferred_lab": row.preferred_lab,
                "preferred_equipment": row.preferred_equipment,
                "preferred_period": row.preferred_period,
                "usual_duration": row.usual_duration,
                "default_remark": row.default_remark,
                "custom_notes": row.custom_notes,
            }

    await init_checkpointer(use_mcp=False)
    try:
        # [1] CRUD + 用户隔离验证
        with SessionLocal() as db:
            u1 = db.get(User, 1)
            u4 = db.query(User).filter(User.id != 1).first()
            assert u1 is not None and u4 is not None

            saved = update_my_ai_memory(
                UpdateUserMemoryRequest(
                    enabled=True,
                    auto_learn=True,
                    preferred_lab="人工智能计算实验室",
                    preferred_equipment="RTX4090",
                    preferred_period="下午(14:00-16:00)",
                    usual_duration=120,
                    default_remark="毕业设计模型训练",
                ),
                db=db,
                current_user=u1,
            ).data
            assert saved["preferredEquipment"] == "RTX4090"
            assert saved["usualDuration"] == 120

            u4_mem = get_my_ai_memory(db=db, current_user=u4).data
            assert u4_mem["userId"] == u4.id
            assert u4_mem["preferredEquipment"] != "RTX4090" or not u4_mem["hasPreferences"]
        print("[1] 长期记忆 CRUD 与用户隔离: user1 保存成功, user4 隔离=True")

        # [2] 启停开关与 SystemPrompt 上下文注入验证
        captured_prompts: list[str] = []

        class _FakeBound:
            async def ainvoke(self, msgs):
                captured_prompts.append(msgs[0].content)
                return AIMessage(content="ok")

        class _FakeBase:
            def bind_tools(self, tools):
                return _FakeBound()

        orig_get_model = agent_mod.get_base_chat_model
        agent_mod.get_base_chat_model = lambda: _FakeBase()
        try:
            g = build_agent_graph(tools=[])
            await g.ainvoke(
                {
                    "messages": [{"role": "user", "content": "明天还是老时间约上次那个设备"}],
                    "user_id": 1,
                    "user_memory": saved,
                }
            )
            disabled_mem = dict(saved, enabled=False)
            await g.ainvoke(
                {
                    "messages": [{"role": "user", "content": "你好"}],
                    "user_id": 1,
                    "user_memory": disabled_mem,
                }
            )
        finally:
            agent_mod.get_base_chat_model = orig_get_model

        assert "常用设备=RTX4090" in captured_prompts[0]
        assert "用户跨会话长期偏好" not in captured_prompts[1]
        assert format_user_memory_context(disabled_mem) == ""
        print("[2] 启停开关与上下文注入: enabled=True 注入=True, enabled=False 零注入=True")

        # [3] 确认预约后自动沉淀偏好（auto_learn=True）
        with SessionLocal() as db:
            u1 = db.get(User, 1)
            delete_my_ai_memory(db=db, current_user=u1)
            sess = AiSession(user_id=1, thread_id=thread_id, title="长期记忆自动学习测试")
            db.add(sess)
            db.flush()
            created_session_id = sess.id
            draft_msg = AiMessage(
                session_id=created_session_id,
                role="assistant",
                content="待确认草稿",
                reservation_draft_json=json.dumps(
                    {
                        "lab_id": 6,
                        "lab_name": "物联网实验室",
                        "equipment_id": 19,
                        "equipment_name": "测试·示波器",
                        "date": future_day,
                        "start_time": "14:00",
                        "end_time": "16:30",
                        "remark": "电路波形采集",
                    },
                    ensure_ascii=False,
                ),
                draft_status="pending",
            )
            db.add(draft_msg)
            db.commit()
            draft_msg_id = draft_msg.id

        with SessionLocal() as db:
            conf = (await confirm_draft(draft_msg_id, db, db.get(User, 1))).data
            created_res_id = conf["reservation"]["id"]
            learned = get_my_ai_memory(db=db, current_user=db.get(User, 1)).data

        assert learned["preferredLab"] == "物联网实验室"
        assert learned["preferredEquipment"] == "测试·示波器"
        assert learned["usualDuration"] == 150
        assert learned["defaultRemark"] == "电路波形采集"
        print(
            f"[3] 确认预约自动学习: lab={learned['preferredLab']}, "
            f"eq={learned['preferredEquipment']}, dur={learned['usualDuration']}m"
        )

        # [4] 对话内 manage_user_memory 工具更新 + 清空 + sync_task_state 刷新状态
        scripted = [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_mem_upd",
                        "name": "manage_user_memory",
                        "args": {
                            "action": "update",
                            "preferred_equipment": "工业机械臂",
                            "usual_duration": 90,
                        },
                    }
                ],
            ),
            AIMessage(content="已记住你偏好工业机械臂、90 分钟。"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_mem_clr",
                        "name": "manage_user_memory",
                        "args": {"action": "clear"},
                    }
                ],
            ),
            AIMessage(content="已清空你的全部预约偏好。"),
        ]

        class _ScriptedBound:
            async def ainvoke(self, msgs):
                return scripted.pop(0)

        class _ScriptedBase:
            def bind_tools(self, tools):
                return _ScriptedBound()

        agent_mod.get_base_chat_model = lambda: _ScriptedBase()
        try:
            g2 = build_agent_graph()
            res_u = await g2.ainvoke(
                {"messages": [{"role": "user", "content": "记住我常用工业机械臂 90 分钟"}], "user_id": 1}
            )
            assert res_u["user_memory"]["preferredEquipment"] == "工业机械臂"
            assert res_u["user_memory"]["usualDuration"] == 90

            res_c = await g2.ainvoke(
                {"messages": [{"role": "user", "content": "清空我的偏好记忆"}], "user_id": 1}
            )
            assert agent_mod.build_chat_result(res_c)["requiresMemoryClearConfirmation"]
            with SessionLocal() as db:
                u1 = db.get(User, 1)
                assert get_my_ai_memory(db, u1).data["preferredEquipment"] == "工业机械臂"
                assert delete_my_ai_memory(db, u1).data["hasPreferences"] is False
        finally:
            agent_mod.get_base_chat_model = orig_get_model
        print("[4] 对话内工具 manage_user_memory: update / 请求清空 / 独立确认全部 PASS")

        print("\n====== 全部 4 项跨会话长期记忆专项测试 PASS！======")
    finally:
        with SessionLocal() as db:
            if created_res_id is not None:
                db.query(Reservation).filter(Reservation.id == created_res_id).delete(
                    synchronize_session=False
                )
            if created_session_id is not None:
                s = db.get(AiSession, created_session_id)
                if s is not None:
                    db.delete(s)
            row = db.query(AiUserMemory).filter(AiUserMemory.user_id == 1).first()
            if orig_mem_snapshot is None:
                if row is not None:
                    db.delete(row)
            else:
                if row is None:
                    row = AiUserMemory(user_id=1)
                    db.add(row)
                for k, v in orig_mem_snapshot.items():
                    setattr(row, k, v)
            db.commit()

        pg_pool = agent_mod.get_pg_pool()
        if pg_pool is not None:
            saver = AsyncPostgresSaver(pg_pool)
            await saver.adelete_thread(thread_id)
        await close_checkpointer()


if __name__ == "__main__":
    asyncio.run(main())
