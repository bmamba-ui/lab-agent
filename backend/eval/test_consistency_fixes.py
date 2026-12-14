"""第一批一致性修复专项回归验证（全动态未来日期 + 精确清理，不污染业务库）。

验证覆盖：
[1] P0-1 设备跨实验室调动拦截 + 统一按 equipment_id 判冲突（validate / booked_slots / planner 三处一致）
[2] P0-2 会话锁统一保护（对话持锁期间 confirm_draft / dismiss_draft / delete_ai_session 全部 409 拦截，释放后正常执行）
[3] P1-1 MCP + 本地工具合并严格去重（10 个唯一工具）+ build_agent_graph 重复注册断言
[4] P1-2 JWT 过期时间显式 UTC 校验（严格等于配置小时数，无 +8h 偏差）
[5] P1-3 Outbox 临时上下文兜底按 outbox_id 去重（历史已有不重复注入，缺失时正常注入）
"""

import asyncio
import json
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ai import agent as agent_mod
from app.ai.agent import (
    LOCAL_ONLY_TOOLS,
    build_agent_graph,
    build_chat_result,
    load_mcp_tools,
)
from app.ai_tools import get_equipment_booked_slots, search_open_labs
from app.api.ai import (
    _get_session_lock,
    close_checkpointer,
    confirm_draft,
    delete_ai_session,
    dismiss_draft,
    init_checkpointer,
    select_recommendation,
)
from app.api.equipment import update_equipment
from app.common.exception import BusinessException
from app.config import settings
from app.database import SessionLocal
from app.models.ai_session import AiMessage, AiSession
from app.models.equipment import Equipment
from app.models.reservation import Reservation
from app.models.user import User
from app.schemas.ai import SelectRecommendationRequest
from app.schemas.equipment import EquipmentUpdateRequest
from app.services.reservation_planner import plan_reservation_slots
from app.services.reservation_service import validate_reservation_rules
from app.utils.jwt import create_access_token, decode_access_token
from app.utils.time_utils import now_china


async def main():
    future_day = (now_china().date() + timedelta(days=12)).strftime("%Y-%m-%d")
    created_res_id = None
    created_session_id = None
    created_thread_id = None
    orig_eq_lab_id = None

    await init_checkpointer(use_mcp=False)
    try:
        # ------------------------------------------------------------
        # [1] P0-1：设备跨实验室调动拦截 + 统一按 equipment_id 判冲突
        # ------------------------------------------------------------
        with SessionLocal() as db:
            eq = db.get(Equipment, 19)
            assert eq is not None
            orig_eq_lab_id = eq.lab_id
            # Lab 1（自动化实验室）下没有同名“测试·示波器”，避免触发 uq_equipment_lab_name 唯一约束
            target_lab_id = 1 if orig_eq_lab_id != 1 else 2
            admin_user = db.query(User).filter(User.role == "admin").first() or db.get(User, 1)

            res = Reservation(
                user_id=1,
                lab_id=orig_eq_lab_id,
                equipment_id=19,
                date=future_day,
                start_time="10:00",
                end_time="11:00",
                remark="P0-1跨室冲突测试",
                status=1,
            )
            db.add(res)
            db.commit()
            created_res_id = res.id

            # 1a. 管理员试图将有未来有效预约的设备调到另一实验室 -> 必须 400 拦截
            blocked_transfer = False
            try:
                update_equipment(
                    19,
                    EquipmentUpdateRequest(lab_id=target_lab_id),
                    current_user=admin_user,
                    db=db,
                )
            except BusinessException as err:
                blocked_transfer = err.code == 400 and "调动" in err.message
            assert blocked_transfer, "存在未来预约时应拦截设备跨实验室调动"

            # 1b. 即使绕过接口直接修改 DB 的 lab_id，三处冲突查询仍必须按 equipment_id 拦截！
            eq.lab_id = target_lab_id
            db.commit()

            blocked_validate = False
            try:
                validate_reservation_rules(
                    db,
                    lab_id=target_lab_id,
                    equipment_id=19,
                    reservation_date=future_day,
                    start_time_str="10:00",
                    end_time_str="11:00",
                    for_update=False,
                )
            except BusinessException as err:
                blocked_validate = "已被预约" in err.message
            assert blocked_validate, "validate_reservation_rules 未按 equipment_id 拦住跨室预约"

            slots_res = get_equipment_booked_slots.func(19, future_day)
            assert any(
                s["start_time"] == "10:00" and s["end_time"] == "11:00"
                for s in slots_res.get("booked_slots", [])
            ), f"get_equipment_booked_slots 遗漏了调动前预约: {slots_res}"

            plan_res = plan_reservation_slots(
                db,
                resource_type="equipment",
                reservation_date=future_day,
                duration_minutes=60,
                equipment_keyword="示波器",
                preferred_start_time="10:00",
                limit=5,
            )
            for rec in plan_res["recommendations"]:
                if rec["equipment_id"] == 19:
                    assert not (rec["start_time"] < "11:00" and rec["end_time"] > "10:00"), (
                        f"plan_reservation_slots 推荐了调动前的冲突时段: {rec}"
                    )

            print(
                "[1] P0-1 设备跨室调动防重: 调动拦截=True, validate拦截=True, "
                "booked_slots可见=True, planner绕开=True"
            )

        # ------------------------------------------------------------
        # [2] P0-2：会话锁统一保护（对话期间 confirm/dismiss/delete 均 409）
        # ------------------------------------------------------------
        created_thread_id = f"test_lock_{uuid.uuid4().hex[:8]}"
        with SessionLocal() as db:
            sess = AiSession(user_id=1, thread_id=created_thread_id, title="会话锁并发测试")
            db.add(sess)
            db.flush()
            created_session_id = sess.id
            msg = AiMessage(
                session_id=created_session_id,
                role="assistant",
                content="待确认草稿",
                reservation_draft_json=json.dumps(
                    {
                        "lab_id": 1,
                        "lab_name": "自动化实验室",
                        "equipment_id": None,
                        "date": future_day,
                        "start_time": "10:00",
                        "end_time": "11:00",
                        "remark": "lock test",
                    },
                    ensure_ascii=False,
                ),
                draft_status="pending",
            )
            db.add(msg)
            db.commit()
            msg_id = msg.id

        lock = _get_session_lock(created_session_id)
        async with lock:
            with SessionLocal() as db:
                user1 = db.get(User, 1)
                c409 = d409 = del409 = False
                try:
                    await confirm_draft(msg_id, db, user1)
                except BusinessException as err:
                    c409 = err.code == 409
                try:
                    await dismiss_draft(msg_id, db, user1)
                except BusinessException as err:
                    d409 = err.code == 409
                try:
                    await delete_ai_session(created_session_id, db, user1)
                except BusinessException as err:
                    del409 = err.code == 409
                assert c409 and d409 and del409, f"会话锁拦截失败: {c409}, {d409}, {del409}"

        # 锁释放后，dismiss_draft 应正常成功并同步 Checkpoint
        with SessionLocal() as db:
            res_dismiss = (await dismiss_draft(msg_id, db, db.get(User, 1))).data
        assert res_dismiss["draftStatus"] == "cancelled"
        assert res_dismiss["checkpointSynced"] is True
        print("[2] P0-2 会话锁统一保护: confirm/dismiss/delete 持锁均 409 拦截，释放后正常同步")

        # ------------------------------------------------------------
        # [3] P1-1：MCP + 本地工具唯一性校验 & 建图重复断言
        # ------------------------------------------------------------
        mcp_tools = await load_mcp_tools()
        combined = mcp_tools + LOCAL_ONLY_TOOLS
        names = [t.name for t in combined]
        assert len(names) == 12 and len(set(names)) == 12, f"工具重复或数量不符: {names}"
        dup_caught = False
        try:
            build_agent_graph(tools=[search_open_labs, search_open_labs])
        except ValueError:
            dup_caught = True
        assert dup_caught, "build_agent_graph 应拒绝重复工具注册"
        print(f"[3] P1-1 MCP 工具唯一性: MCP({len(mcp_tools)}) + Local({len(LOCAL_ONLY_TOOLS)}) = 12 唯一, 重复断言=True")

        # ------------------------------------------------------------
        # [4] P1-2：JWT 过期时间 UTC 精确性校验
        # ------------------------------------------------------------
        now_utc = datetime.now(timezone.utc)
        token = create_access_token(1)
        payload = decode_access_token(token)
        ttl_seconds = payload["exp"] - now_utc.timestamp()
        expected_seconds = settings.JWT_EXPIRE_HOURS * 3600
        assert abs(ttl_seconds - expected_seconds) <= 5, (
            f"JWT TTL 偏差过大: actual={ttl_seconds}s, expected={expected_seconds}s"
        )
        print(f"[4] P1-2 JWT 有效期校验: 配置={settings.JWT_EXPIRE_HOURS}h, 实测={ttl_seconds/3600:.4f}h")

        # ------------------------------------------------------------
        # [5] P1-3：Outbox 临时上下文兜底按 outbox_id 去重
        # ------------------------------------------------------------
        captured_prompts = []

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
                    "messages": [
                        AIMessage(id="outbox_77", content="回执77内容"),
                        HumanMessage(content="我刚才预约成功了吗"),
                    ],
                    "user_id": 1,
                    "outbox_notices": [
                        {"id": "outbox_77", "content": "回执77内容"},
                        {"id": "outbox_78", "content": "回执78内容"},
                    ],
                }
            )
        finally:
            agent_mod.get_base_chat_model = orig_get_model

        sys_prompt_used = captured_prompts[0]
        assert "回执77内容" not in sys_prompt_used, "历史已存在的 outbox_77 不应重复注入 SystemPrompt"
        assert "回执78内容" in sys_prompt_used, "历史缺失的 outbox_78 应注入 SystemPrompt 兜底"
        print("[5] P1-3 Outbox 上下文按 ID 去重: 已存在(outbox_77)跳过=True, 缺失(outbox_78)注入=True")

        # ------------------------------------------------------------
        # [6] 结构化推荐卡片闭环：提取 + 实时复核 + 一键生成待确认草稿 + 冲突拦截
        # ------------------------------------------------------------
        rec_item = {
            "rank": 1,
            "lab_id": 1,
            "lab_name": "自动化实验室",
            "location": "泓理楼4-5183",
            "capacity": 99,
            "open_time": "08:00",
            "close_time": "20:00",
            "date": future_day,
            "start_time": "15:00",
            "end_time": "17:00",
            "match_reason": "当天暂无其他占用",
        }
        parsed_rec_res = build_chat_result(
            {
                "messages": [
                    HumanMessage(content="推荐个空实验室"),
                    ToolMessage(
                        content=json.dumps({"recommendations": [rec_item]}, ensure_ascii=False),
                        name="recommend_reservation_slots",
                        tool_call_id="tc_rec_1",
                    ),
                    AIMessage(content="为你推荐自动化实验室 15:00-17:00。"),
                ]
            }
        )
        assert len(parsed_rec_res["recommendations"]) == 1

        with SessionLocal() as db:
            rec_msg = AiMessage(
                session_id=created_session_id,
                role="assistant",
                content="为你推荐方案 1。",
                recommendations_json=json.dumps([rec_item], ensure_ascii=False),
            )
            db.add(rec_msg)
            db.commit()
            rec_msg_id = rec_msg.id

        # 6a. 持会话锁时点击选择方案 -> 必须 409 拦截
        async with _get_session_lock(created_session_id):
            with SessionLocal() as db:
                sel409 = False
                try:
                    await select_recommendation(
                        rec_msg_id,
                        SelectRecommendationRequest(rank=1, remark="卡片一键选择"),
                        db,
                        db.get(User, 1),
                    )
                except BusinessException as err:
                    sel409 = err.code == 409
                assert sel409, "会话持锁期间应拦截 select-recommendation"

        # 6b. 释锁后选择方案 -> 实时校验通过并生成权威待确认草稿消息
        with SessionLocal() as db:
            sel_res = (
                await select_recommendation(
                    rec_msg_id,
                    SelectRecommendationRequest(rank=1, remark="卡片一键选择"),
                    db,
                    db.get(User, 1),
                )
            ).data
        assert sel_res["reservationDraft"]["lab_id"] == 1
        assert sel_res["reservationDraft"]["start_time"] == "15:00"
        assert sel_res["message"]["draftStatus"] == "pending"
        print(
            f"[6] 结构化推荐卡片闭环: 提取=1条, 持锁409拦截=True, "
            f"一键生成待确认草稿 messageId={sel_res['messageId']}"
        )

        print("\n====== 全部 6 项一致性与结构化推荐卡片回归验证 PASS！======")
    finally:
        with SessionLocal() as db:
            if orig_eq_lab_id is not None:
                eq = db.get(Equipment, 19)
                if eq is not None and eq.lab_id != orig_eq_lab_id:
                    eq.lab_id = orig_eq_lab_id
            if created_res_id is not None:
                db.query(Reservation).filter(Reservation.id == created_res_id).delete(
                    synchronize_session=False
                )
            if created_session_id is not None:
                sess = db.get(AiSession, created_session_id)
                if sess is not None:
                    db.delete(sess)
            db.commit()

        pg_pool = agent_mod.get_pg_pool()
        if pg_pool is not None and created_thread_id:
            saver = AsyncPostgresSaver(pg_pool)
            await saver.adelete_thread(created_thread_id)
        await close_checkpointer()


if __name__ == "__main__":
    asyncio.run(main())
