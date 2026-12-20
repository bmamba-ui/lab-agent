"""第一优先级专项回归测试：多轮任务状态管理（显式 Working Memory + 卡片/对话统一状态 + 草稿增量修改 + 过期草稿拦截）。

全动态未来日期 + 真实 MySQL + 真实 PostgreSQL 16 Checkpointer + 确定性脚本化模型（零外网开销），精确清理测试数据。

验证全链路：
[1] 规划轮：recommend_reservation_slots -> sync_task_state 自动落盘 recommendations / constraints / active_task 至 PG
[2] 点卡片选方案 2：select_recommendation -> MySQL 生成 pending 草稿并同步 PG active_draft
[3] 连续文字修改 1（时间推迟 30 分钟）：模型上下文含当前草稿摘要 -> update_active_reservation_draft(shift_minutes=30) -> 旧草稿自动 superseded
[4] 过期草稿防御：确认已被替代的旧草稿必须 400 拦截
[5] 连续文字修改 2（加备注）：update_active_reservation_draft(remark='毕业设计模型训练') -> 保留 13:30-15:30 并更新备注
[6] 最终确认 + Outbox 状态补丁：confirm_draft 落盘真实预约（13:30-15:30 + 备注），并原子清空 PG active_draft、置 task.stage='completed'
[7] 文本直选推荐方案：update_active_reservation_draft(recommendation_rank=2) 直接从 ChatState.recommendations 生成草稿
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
from app.ai.agent import build_chat_result
from app.api.ai import (
    _save_assistant_message,
    close_checkpointer,
    confirm_draft,
    init_checkpointer,
    select_recommendation,
)
from app.common.exception import BusinessException
from app.database import SessionLocal
from app.models.ai_session import AiMessage, AiSession
from app.models.reservation import Reservation
from app.models.user import User
from app.schemas.ai import SelectRecommendationRequest
from app.utils.time_utils import now_china


async def main():
    future_day = (now_china().date() + timedelta(days=9)).strftime("%Y-%m-%d")
    thread_id = f"test_task_state_{uuid.uuid4().hex[:8]}"
    created_session_id: int | None = None
    created_res_id: int | None = None

    scripted_responses: list[AIMessage] = []
    captured_sys_prompts: list[str] = []

    class _ScriptedBoundModel:
        async def ainvoke(self, messages):
            captured_sys_prompts.append(messages[0].content)
            return scripted_responses.pop(0)

    class _ScriptedBaseModel:
        def bind_tools(self, tools):
            return _ScriptedBoundModel()

    orig_get_model = agent_mod.get_base_chat_model
    agent_mod.get_base_chat_model = lambda: _ScriptedBaseModel()

    p_graph = await init_checkpointer(use_mcp=False)
    try:
        with SessionLocal() as db:
            sess = AiSession(user_id=1, thread_id=thread_id, title="多轮任务状态测试")
            db.add(sess)
            db.commit()
            created_session_id = sess.id

        cfg = {"configurable": {"thread_id": thread_id}, "recursion_limit": 24}

        # ------------------------------------------------------------
        # [1] 规划轮：推荐后天下午 2 小时 RTX4090
        # ------------------------------------------------------------
        scripted_responses.extend(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "call_plan_1",
                            "name": "recommend_reservation_slots",
                            "args": {
                                "resource_type": "equipment",
                                "reservation_date": future_day,
                                "duration_minutes": 120,
                                "equipment_keyword": "RTX4090",
                                "earliest_start": "13:00",
                                "latest_end": "18:00",
                                "limit": 4,
                            },
                        }
                    ],
                ),
                AIMessage(content="为你找到 4 个可用 RTX4090 方案，请选择。"),
            ]
        )
        r1 = await p_graph.ainvoke(
            {"messages": [{"role": "user", "content": "帮我找下午两小时的 RTX4090"}], "user_id": 1},
            config=cfg,
        )
        res1 = build_chat_result(r1)
        rec_msg_id = _save_assistant_message(created_session_id, res1)

        st1 = await p_graph.aget_state(cfg)
        recs = st1.values.get("recommendations") or []
        assert len(recs) >= 3, f"recommendations 未写入 PG 状态: {recs}"
        assert st1.values.get("active_task", {}).get("stage") == "recommendations_ready"
        assert st1.values.get("constraints", {}).get("equipment_keyword") == "RTX4090"
        print(
            f"[1] 规划轮状态落盘 PG: recommendations={len(recs)}条, "
            f"stage={st1.values['active_task']['stage']}, constraints已保存=True"
        )

        # ------------------------------------------------------------
        # [2] 前端点击第 2 张推荐卡片 -> 同步写入 PG active_draft
        # ------------------------------------------------------------
        with SessionLocal() as db:
            sel = (
                await select_recommendation(
                    rec_msg_id,
                    SelectRecommendationRequest(rank=2, remark=""),
                    db,
                    db.get(User, 1),
                )
            ).data
        draft1_msg_id = sel["messageId"]
        assert sel["checkpointSynced"] is True
        st2 = await p_graph.aget_state(cfg)
        active2 = st2.values.get("active_draft")
        assert active2 is not None
        assert active2["equipment_id"] == recs[1]["equipment_id"]
        assert active2["start_time"] == "13:00" and active2["end_time"] == "15:00"
        print(
            f"[2] 卡片选方案 2 同步 PG: lab={active2['lab_name']}, "
            f"eq={active2['equipment_name']}, {active2['start_time']}-{active2['end_time']}"
        )

        # ------------------------------------------------------------
        # [3] 文字指令“时间再往后推半小时” -> shift_minutes=30
        # ------------------------------------------------------------
        captured_sys_prompts.clear()
        scripted_responses.extend(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "call_shift_1",
                            "name": "update_active_reservation_draft",
                            "args": {"shift_minutes": 30},
                        }
                    ],
                ),
                AIMessage(content="已将时段顺延半小时至 13:30-15:30，请核对确认。"),
            ]
        )
        r3 = await p_graph.ainvoke(
            {"messages": [{"role": "user", "content": "时间再往后推半小时"}], "user_id": 1},
            config=cfg,
        )
        res3 = build_chat_result(r3)
        draft2_msg_id = _save_assistant_message(created_session_id, res3)

        assert "当前待确认预约草稿" in captured_sys_prompts[0], "工作记忆未注入 SystemPrompt"
        assert res3["reservationDraft"]["start_time"] == "13:30"
        assert res3["reservationDraft"]["end_time"] == "15:30"
        st3 = await p_graph.aget_state(cfg)
        assert st3.values["active_draft"]["start_time"] == "13:30"
        print(
            f"[3] 连续修改1(推迟30分钟): 工作记忆注入=True, 新时段="
            f"{res3['reservationDraft']['start_time']}-{res3['reservationDraft']['end_time']}"
        )

        # ------------------------------------------------------------
        # [4] 过期草稿防御：尝试确认 draft1_msg_id 必须 400 拦截
        # ------------------------------------------------------------
        with SessionLocal() as db:
            old_msg = db.get(AiMessage, draft1_msg_id)
            assert old_msg.draft_status == "superseded"
            blocked_old = False
            try:
                await confirm_draft(draft1_msg_id, db, db.get(User, 1))
            except BusinessException as err:
                blocked_old = err.code == 400 and "替代" in err.message
        assert blocked_old, "已被替代的旧草稿必须拦截确认"
        print("[4] 过期草稿防御: 旧草稿状态=superseded, 重复确认400拦截=True")

        # ------------------------------------------------------------
        # [5] 文字指令“备注加上毕业设计模型训练” -> 保留 13:30-15:30 并更新备注
        # ------------------------------------------------------------
        scripted_responses.extend(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "call_remark_1",
                            "name": "update_active_reservation_draft",
                            "args": {"remark": "毕业设计模型训练"},
                        }
                    ],
                ),
                AIMessage(content="已更新备注为“毕业设计模型训练”，请核对确认。"),
            ]
        )
        r5 = await p_graph.ainvoke(
            {"messages": [{"role": "user", "content": "备注加上毕业设计模型训练"}], "user_id": 1},
            config=cfg,
        )
        res5 = build_chat_result(r5)
        draft3_msg_id = _save_assistant_message(created_session_id, res5)
        assert res5["reservationDraft"]["start_time"] == "13:30"
        assert res5["reservationDraft"]["end_time"] == "15:30"
        assert res5["reservationDraft"]["remark"] == "毕业设计模型训练"
        print(
            f"[5] 连续修改2(补充备注): 时段保持 13:30-15:30, remark={res5['reservationDraft']['remark']}"
        )

        # ------------------------------------------------------------
        # [6] 点击确认提交 -> MySQL 建单 + Outbox 原子清空 PG active_draft
        # ------------------------------------------------------------
        with SessionLocal() as db:
            confirmed = (await confirm_draft(draft3_msg_id, db, db.get(User, 1))).data
            created_res_id = confirmed["reservation"]["id"]
            real_res = db.get(Reservation, created_res_id)
            assert real_res is not None
            assert real_res.start_time == "13:30" and real_res.end_time == "15:30"
            assert real_res.remark == "毕业设计模型训练"

        st6 = await p_graph.aget_state(cfg)
        assert st6.values.get("active_draft") is None, "确认后应清空 PG active_draft"
        assert st6.values.get("active_task", {}).get("stage") == "completed"
        print(
            f"[6] 最终确认 + Outbox 状态补丁: 预约#{created_res_id}(13:30-15:30, 备注已落库), "
            f"PG active_draft=None, stage=completed"
        )

        # ------------------------------------------------------------
        # [7] 旧推荐随确认结束。重新规划后可用文本选择新方案 1
        # ------------------------------------------------------------
        assert not st6.values.get("recommendations")
        first_call = next(m.tool_calls[0] for m in r1["messages"]
                          if isinstance(m, AIMessage) and m.tool_calls)
        scripted_responses.extend([
            AIMessage(content="", tool_calls=[{**first_call, "id": "call_plan_again"}]),
            AIMessage(content="已重新规划。"),
        ])
        fresh = await p_graph.ainvoke(
            {"messages": [{"role": "user", "content": "重新找下午两小时的 RTX4090"}], "user_id": 1},
            config=cfg,
        )
        recs = fresh["recommendations"]
        assert recs
        scripted_responses.extend(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "call_pick_text",
                            "name": "update_active_reservation_draft",
                            "args": {"recommendation_rank": 1, "remark": "文本直选方案1"},
                        }
                    ],
                ),
                AIMessage(content="已为你选定方案 1，请核对确认。"),
            ]
        )
        r7 = await p_graph.ainvoke(
            {"messages": [{"role": "user", "content": "再帮我选第一个方案"}], "user_id": 1},
            config=cfg,
        )
        res7 = build_chat_result(r7)
        assert res7["reservationDraft"]["equipment_id"] == recs[0]["equipment_id"]
        assert res7["reservationDraft"]["remark"] == "文本直选方案1"
        print(
            f"[7] 文本直选推荐方案: recommendation_rank=1 -> lab={res7['reservationDraft']['lab_name']}, "
            f"eq={res7['reservationDraft']['equipment_name']}"
        )

        print("\n====== 全部 7 项多轮任务状态管理全链路验证 PASS！======")
    finally:
        agent_mod.get_base_chat_model = orig_get_model
        with SessionLocal() as db:
            if created_res_id is not None:
                db.query(Reservation).filter(Reservation.id == created_res_id).delete(
                    synchronize_session=False
                )
            if created_session_id is not None:
                s = db.get(AiSession, created_session_id)
                if s is not None:
                    db.delete(s)
            db.commit()
        pg_pool = agent_mod.get_pg_pool()
        if pg_pool is not None:
            saver = AsyncPostgresSaver(pg_pool)
            await saver.adelete_thread(thread_id)
        await close_checkpointer()


if __name__ == "__main__":
    asyncio.run(main())
