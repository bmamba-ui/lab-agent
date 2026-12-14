"""第一阶段加固专项边界测试：逐项验证 6 大业务一致性与可观测性修复。

覆盖：
[1] P1-1 推荐人数约束 min_capacity 全生命周期复核（容量被改小后 select-recommendation 与 confirm-draft 均 400 拦截）
[2] P1-2 + P2-2 长期记忆事务解耦（记忆写入抛 IntegrityError 绝不回滚预约）+ 手动偏好不被一次性预约覆盖
[3] P1-4 历史重复 pending 草稿迁移清理 + confirm_draft 二次校验拦截旧草稿
[4] P2-3a /chat 返回空内容 502 时 Trace 准确记录 status='error'（不再误记 ok）
[5] P2-3b 护栏提前拦截时 Trace 工具明细完整对账（2 条 ToolMessage 全部保留，零漏记）
"""

import asyncio
import json
import sys
import uuid
from datetime import timedelta
from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy.exc import IntegrityError

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ai import agent as agent_mod
from app.api.ai import (
    chat as chat_endpoint,
    close_checkpointer,
    confirm_draft,
    init_checkpointer,
    select_recommendation,
)
from app.common.exception import BusinessException
from app.database import SessionLocal, engine
from app.models.ai_memory import AiUserMemory
from app.models.ai_session import AiMessage, AiSession, ensure_ai_schema_columns
from app.models.ai_trace import AiTrace
from app.models.lab import Lab
from app.models.reservation import Reservation
from app.models.user import User
from app.schemas.ai import ChatMessage, ChatRequest, SelectRecommendationRequest
from app.services import ai_memory_service as mem_mod
from app.services.ai_memory_service import (
    get_user_memory,
    learn_from_confirmed_reservation_isolated,
    update_user_memory,
)
from app.services.ai_observability import TraceCollector
from app.services.reservation_planner import plan_reservation_slots
from app.utils.time_utils import now_china


async def main():
    future_day = (now_china().date() + timedelta(days=13)).strftime("%Y-%m-%d")
    thread_ids: list[str] = []
    created_session_ids: list[int] = []
    created_res_ids: list[int] = []
    created_trace_ids: list[str] = []
    orig_lab7_cap: int | None = None
    orig_mem_snapshot = None

    with SessionLocal() as db:
        lab7 = db.get(Lab, 7)
        if lab7 is not None:
            orig_lab7_cap = lab7.capacity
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
        # ------------------------------------------------------------
        # [1] P1-1：min_capacity 全生命周期复核
        # ------------------------------------------------------------
        tid1 = f"test_s1_cap_{uuid.uuid4().hex[:8]}"
        thread_ids.append(tid1)
        with SessionLocal() as db:
            plan = plan_reservation_slots(
                db,
                resource_type="lab",
                reservation_date=future_day,
                duration_minutes=120,
                lab_keyword="电子技术实验室",
                min_capacity=35,
                earliest_start="14:00",
                latest_end="18:00",
                limit=2,
            )
            rec = plan["recommendations"][0]
            assert rec["lab_id"] == 7 and rec["min_capacity"] == 35

            s1 = AiSession(user_id=1, thread_id=tid1, title="容量约束测试")
            db.add(s1)
            db.flush()
            created_session_ids.append(s1.id)
            rec_msg = AiMessage(
                session_id=s1.id,
                role="assistant",
                content="推荐电子技术实验室",
                recommendations_json=json.dumps([rec], ensure_ascii=False),
            )
            db.add(rec_msg)
            db.commit()
            rec_msg_id = rec_msg.id

        # 正常先点选生成草稿（此时容量 36 >= 35）
        with SessionLocal() as db:
            sel = (
                await select_recommendation(
                    rec_msg_id,
                    SelectRecommendationRequest(rank=1, remark="35人组会"),
                    db,
                    db.get(User, 1),
                )
            ).data
            assert sel["reservationDraft"]["min_capacity"] == 35
            cap_draft_id = sel["messageId"]

        # 管理员把 Lab 7 容量调小为 12 人 -> 选方案 & 确认草稿都必须 400 拦截！
        with SessionLocal() as db:
            db.get(Lab, 7).capacity = 12
            db.commit()

        with SessionLocal() as db:
            u1 = db.get(User, 1)
            sel_blocked = conf_blocked = False
            try:
                await select_recommendation(
                    rec_msg_id,
                    SelectRecommendationRequest(rank=1, remark="35人组会"),
                    db,
                    u1,
                )
            except BusinessException as err:
                sel_blocked = err.code == 400 and "35 人" in err.message
            try:
                await confirm_draft(cap_draft_id, db, u1)
            except BusinessException as err:
                conf_blocked = err.code == 400 and "35 人" in err.message
            assert sel_blocked and conf_blocked, f"容量缩减后未拦截: sel={sel_blocked}, conf={conf_blocked}"

        # 恢复 Lab 7 容量
        with SessionLocal() as db:
            db.get(Lab, 7).capacity = orig_lab7_cap
            db.commit()
        print("[1] P1-1 min_capacity 全生命周期拦截: 容量36->12后 select=400拦截, confirm=400拦截")

        # ------------------------------------------------------------
        # [2] P1-2 + P2-2：长期记忆写入异常不拖垮预约 + 不覆盖手动偏好
        # ------------------------------------------------------------
        tid2 = f"test_s1_mem_{uuid.uuid4().hex[:8]}"
        thread_ids.append(tid2)
        with SessionLocal() as db:
            update_user_memory(
                db,
                1,
                enabled=True,
                auto_learn=True,
                preferred_lab="人工智能计算实验室",
                preferred_equipment="RTX4090",
                preferred_period="下午(14:00-16:00)",
                usual_duration=90,
                default_remark="毕业设计",
            )
            s2 = AiSession(user_id=1, thread_id=tid2, title="记忆解耦测试")
            db.add(s2)
            db.flush()
            created_session_ids.append(s2.id)
            m2 = AiMessage(
                session_id=s2.id,
                role="assistant",
                content="临时示波器草稿",
                reservation_draft_json=json.dumps(
                    {
                        "lab_id": 6,
                        "lab_name": "物联网实验室",
                        "equipment_id": 19,
                        "equipment_name": "测试·示波器",
                        "date": future_day,
                        "start_time": "10:00",
                        "end_time": "11:00",
                        "remark": "临时测波形",
                    },
                    ensure_ascii=False,
                ),
                draft_status="pending",
            )
            db.add(m2)
            db.commit()
            m2_id = m2.id

        # 故意注入 IntegrityError 到 learn_from_confirmed_reservation
        orig_learn = mem_mod.learn_from_confirmed_reservation

        def broken_learn(*args, **kwargs):
            raise IntegrityError("mock", {}, Exception("duplicate user_id"))

        mem_mod.learn_from_confirmed_reservation = broken_learn
        try:
            with SessionLocal() as db:
                res2 = (await confirm_draft(m2_id, db, db.get(User, 1))).data
            created_res_ids.append(res2["reservation"]["id"])
            assert res2["draftStatus"] == "confirmed"
            assert res2["reservation"]["id"] > 0
        finally:
            mem_mod.learn_from_confirmed_reservation = orig_learn

        # 恢复正常后执行一次临时预约学习 -> 手动设置的 RTX4090 / 90m / 毕业设计 不得被覆盖！
        learn_from_confirmed_reservation_isolated(
            user_id=1,
            lab_name="物联网实验室",
            equipment_name="测试·示波器",
            start_time="10:00",
            end_time="11:00",
            remark="临时测波形",
        )
        with SessionLocal() as db:
            after_mem = get_user_memory(db, 1)
            assert after_mem["preferredEquipment"] == "RTX4090"
            assert after_mem["usualDuration"] == 90
            assert after_mem["defaultRemark"] == "毕业设计"
        print("[2] P1-2 + P2-2 记忆事务解耦与偏好保护: IntegrityError时预约仍成功, 手动偏好未被临时预约覆盖")

        # ------------------------------------------------------------
        # [3] P1-4：历史重复 pending 草稿迁移清理 + confirm_draft 二次拦截
        # ------------------------------------------------------------
        tid3 = f"test_s1_dup_{uuid.uuid4().hex[:8]}"
        thread_ids.append(tid3)
        draft_json_sample = json.dumps(
            {
                "lab_id": 1,
                "lab_name": "自动化实验室",
                "equipment_id": None,
                "date": future_day,
                "start_time": "10:00",
                "end_time": "11:00",
                "remark": "dup test",
            },
            ensure_ascii=False,
        )
        with SessionLocal() as db:
            s3 = AiSession(user_id=1, thread_id=tid3, title="重复pending测试")
            db.add(s3)
            db.flush()
            created_session_ids.append(s3.id)
            old_p = AiMessage(
                session_id=s3.id,
                role="assistant",
                content="旧草稿",
                reservation_draft_json=draft_json_sample,
                draft_status="pending",
            )
            new_p = AiMessage(
                session_id=s3.id,
                role="assistant",
                content="新草稿",
                reservation_draft_json=draft_json_sample,
                draft_status="pending",
            )
            db.add_all([old_p, new_p])
            db.commit()
            old_p_id, new_p_id = old_p.id, new_p.id

        # 3a. confirm_draft 直接拦截旧 pending
        with SessionLocal() as db:
            dup_blocked = False
            try:
                await confirm_draft(old_p_id, db, db.get(User, 1))
            except BusinessException as err:
                dup_blocked = err.code == 400 and "替代" in err.message
            assert dup_blocked

        # 3b. 启动迁移自动清理历史重复 pending
        with SessionLocal() as db:
            db.get(AiMessage, old_p_id).draft_status = "pending"
            db.commit()
        ensure_ai_schema_columns(engine)
        with SessionLocal() as db:
            assert db.get(AiMessage, old_p_id).draft_status == "superseded"
            assert db.get(AiMessage, new_p_id).draft_status == "pending"
        print("[3] P1-4 重复 pending 治理: confirm_draft二次拦截=True, 启动迁移清理=True")

        # ------------------------------------------------------------
        # [4] P2-3a：/chat 返回空回答 502 时 Trace 准确记录 status='error'
        # ------------------------------------------------------------
        class _EmptyBound:
            async def ainvoke(self, msgs):
                return AIMessage(content="   ")

        class _EmptyBase:
            def bind_tools(self, tools):
                return _EmptyBound()

        orig_get_model = agent_mod.get_base_chat_model
        agent_mod.get_base_chat_model = lambda: _EmptyBase()
        try:
            got_502 = False
            with SessionLocal() as db:
                try:
                    await chat_endpoint(
                        ChatRequest(messages=[ChatMessage(role="user", content="测试502埋点")]),
                        current_user=db.get(User, 1),
                    )
                except BusinessException as err:
                    got_502 = err.code == 502
            assert got_502
        finally:
            agent_mod.get_base_chat_model = orig_get_model

        with SessionLocal() as db:
            tr502 = (
                db.query(AiTrace)
                .filter(AiTrace.user_query_preview == "测试502埋点")
                .order_by(AiTrace.id.desc())
                .first()
            )
            assert tr502 is not None
            created_trace_ids.append(tr502.trace_id)
            assert tr502.status == "error" and tr502.error_message
        print(f"[4] P2-3a 502 Trace 准确记录: status={tr502.status}, error={tr502.error_message}")

        # ------------------------------------------------------------
        # [5] P2-3b：护栏提前拦截时 Trace 工具明细完整对账（2 条不漏记）
        # ------------------------------------------------------------
        col = TraceCollector(user_id=1, endpoint="chat_stream", user_query="护栏对账测试")
        # 模拟流式事件只触发了第 2 个真正执行的工具，第 1 个被护栏拦截未触发 on_tool_end
        col.on_event(
            {
                "event": "on_tool_start",
                "name": "search_open_labs",
                "run_id": "r1",
                "data": {"input": {"keyword": "电子技术"}},
            }
        )
        col.on_event({"event": "on_tool_end", "name": "search_open_labs", "run_id": "r1", "data": {}})
        col.finalize_from_state(
            {
                "messages": [
                    HumanMessage(content="查电子技术实验室设备"),
                    ToolMessage(
                        content=json.dumps(
                            {"error": "lab_id 尚未通过本轮查询核实，未执行此查询。"},
                            ensure_ascii=False,
                        ),
                        name="search_lab_equipment",
                        tool_call_id="tc_bad",
                        status="error",
                    ),
                    ToolMessage(
                        content=json.dumps({"total": 1, "labs": [{"id": 7}]}, ensure_ascii=False),
                        name="search_open_labs",
                        tool_call_id="tc_ok",
                    ),
                    AIMessage(content="ok"),
                ]
            }
        )
        assert len(col.tool_events) == 2, f"护栏拦截工具被漏记: {col.tool_events}"
        assert col.guardrail_hits == 1
        assert col.tool_events[0]["guardrail_blocked"] is True
        assert col.tool_events[1]["name"] == "search_open_labs" and col.tool_events[1]["has_error"] is False
        print("[5] P2-3b 护栏工具轨迹对账: 2 条 ToolMessage 全部保留(护栏拦截+正常查询)")

        print("\n====== 全部 5 项第一阶段加固边界验证 PASS！======")
    finally:
        with SessionLocal() as db:
            if orig_lab7_cap is not None:
                l7 = db.get(Lab, 7)
                if l7 is not None:
                    l7.capacity = orig_lab7_cap
            if created_res_ids:
                db.query(Reservation).filter(Reservation.id.in_(created_res_ids)).delete(
                    synchronize_session=False
                )
            if created_trace_ids:
                db.query(AiTrace).filter(AiTrace.trace_id.in_(created_trace_ids)).delete(
                    synchronize_session=False
                )
            for sid in created_session_ids:
                s = db.get(AiSession, sid)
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
            for tid in thread_ids:
                await saver.adelete_thread(tid)
        await close_checkpointer()


if __name__ == "__main__":
    asyncio.run(main())
