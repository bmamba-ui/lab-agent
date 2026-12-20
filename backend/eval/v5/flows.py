"""独立进程运行的业务回归。仅在内存建表，不接入外部数据库、模型或检索服务。"""
from __future__ import annotations

if __name__ != "__main__":
    raise ImportError("Run flows.py in its own Python process")

import os
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

os.environ.update(DATABASE_URL="sqlite://", JWT_SECRET_KEY="test-only-" * 5,
                  CHECKPOINT_DATABASE_URL="", JWT_EXPIRE_HOURS="1",
                  LLM_API_KEY="offline", LLM_BASE_URL="http://127.0.0.1:1",
                  MILVUS_URI="http://127.0.0.1:1", USE_MCP_TOOLS="false",
                  LANGCHAIN_TRACING_V2="false", LANGSMITH_TRACING="false")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import MemorySaver
from app.database import Base, SessionLocal
from app.ai import agent
from app.api.ai import chat, confirm_draft, dismiss_draft, select_recommendation
from app.common.exception import BusinessException
from app.models.ai_session import AiSession, AiMessage, AiCheckpointOutbox
from app.models.reservation import Reservation
from app.models.equipment import Equipment
from app.models.lab import Lab
from app.models.user import User
from app.schemas.ai import ChatRequest, SelectRecommendationRequest
from app.utils.time_utils import now_china
from grading import PLAN, CANCEL, trace_messages


class Script:
    """固定模型决策，真实执行工具、图、会话与草稿接口。"""
    def __init__(self):
        self.steps = []
        self.system_prompts = []

    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages):
        self.system_prompts.append(messages[0].content)
        if not self.steps:
            return AIMessage(content="请核对处理结果")
        name, args = self.steps.pop(0)
        return AIMessage(content="", tool_calls=[dict(name=name, args=args, id=uuid4().hex)])


class Flow(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        engine = create_engine("sqlite://", poolclass=StaticPool,
                               connect_args={"check_same_thread": False})
        self.addCleanup(engine.dispose)
        SessionLocal.configure(bind=engine)
        Base.metadata.create_all(engine)
        self.day = (now_china().date() + timedelta(days=3)).isoformat()
        self.sid = None
        self.script = Script()
        self.graph = agent.build_agent_graph(checkpointer=MemorySaver())
        self.enterContext(patch.object(agent, "_persistent_graph", self.graph))
        self.enterContext(patch.object(agent, "get_base_chat_model", return_value=self.script))
        with SessionLocal() as db:
            for i, capacity in enumerate((36, 40, 12), 1):
                db.add(User(id=i, name=f"学生{i}", username=f"user{i}", password="x", role="student"))
                db.add(Lab(id=i, name=f"研究室{i}", capacity=capacity, status=1,
                           location=f"A{i}", open_time="08:00", close_time="20:00"))
            db.flush()
            db.add(Equipment(id=8, lab_id=1, name="分析仪", spec="X", quantity=1, status=1))
            db.commit()

    def records(self):
        with SessionLocal() as db:
            return [(r.user_id, r.lab_id, r.equipment_id, r.date, r.start_time, r.end_time,
                     r.status, r.remark) for r in db.query(Reservation).order_by(Reservation.id)]

    async def say(self, text, *steps, user=1):
        self.script.steps = list(steps)
        with SessionLocal() as db:
            obj = db.get(User, user)
            out = (await chat(ChatRequest(session_id=self.sid, message=text), obj)).data
        self.sid = out["sessionId"]
        with SessionLocal() as db:
            tid = db.get(AiSession, self.sid).thread_id
        state = await self.graph.aget_state({"configurable": {"thread_id": tid}})
        self.trace = trace_messages(state.values["messages"])
        self.assertEqual([t["name"] for t in self.trace], [s[0] for s in steps])
        self.assertTrue(all(t["args"] is not None for t in self.trace))
        return out

    async def action(self, fn, mid, *args, user=1):
        with SessionLocal() as db:
            return (await fn(mid, *args, db, db.get(User, user))).data

    async def blocked(self, code, fn, *args, reason=None, **kwargs):
        before = self.records()
        with self.assertRaises(BusinessException) as err:
            await self.action(fn, *args, **kwargs)
        self.assertEqual(err.exception.code, code)
        self.assertEqual(before, self.records())
        if reason:
            self.assertIn(reason, err.exception.message)

    async def plan(self):
        res = await self.say("三天后35人组会，下午两点开始两小时，给两个方案",
                             (PLAN, dict(resource_type="lab", min_capacity=35,
                                         reservation_date=self.day, duration_minutes=120,
                                         earliest_start="14:00", latest_end="16:00", limit=2)))
        self.assertEqual([x["lab_id"] for x in res["recommendations"]], [1, 2])
        self.assertFalse(self.records())
        return res["messageId"]

    async def pick(self, rank=1):
        res = await self.action(select_recommendation, await self.plan(),
                                SelectRecommendationRequest(rank=rank, remark="组会"))
        self.assertEqual(res["reservationDraft"]["min_capacity"], 35)
        self.assertEqual(res["reservationDraft"]["lab_id"], rank)
        self.assertFalse(self.records())
        return res["messageId"]

    async def edit(self, **args):
        res = await self.say("调整草稿", ("update_active_reservation_draft", args))
        self.assertTrue(res["reservationDraft"])
        self.assertFalse(self.records())
        return res["messageId"]

    async def submit(self, mid, lab=1, start="14:00", end="16:00", remark="组会"):
        result = await self.action(confirm_draft, mid)
        self.assertFalse(result["idempotent"])
        self.assertTrue(result["checkpointSynced"])
        self.assertEqual(self.records(), [(1, lab, None, self.day, start, end, 0, remark)])
        return result["reservation"]["id"]

    async def test_01_no_write_before_confirm(self):
        mid = await self.pick()
        with SessionLocal() as db:
            self.assertEqual(db.get(AiMessage, mid).draft_status, "pending")

    async def test_02_pick_second(self):
        await self.submit(await self.pick(2), lab=2)

    async def test_03_shift_second(self):
        await self.pick(2)
        await self.submit(await self.edit(shift_minutes=30), 2, "14:30", "16:30")

    async def test_04_edit_twice(self):
        await self.pick()
        await self.edit(shift_minutes=-30)
        await self.submit(await self.edit(remark="开题"), 1, "13:30", "15:30", "开题")

    async def test_05_superseded(self):
        mid = await self.pick()
        await self.edit(remark="新草稿")
        await self.blocked(400, confirm_draft, mid)

    async def test_06_duplicate_confirm(self):
        mid = await self.pick()
        rid = await self.submit(mid)
        again = await self.action(confirm_draft, mid)
        self.assertTrue(again["idempotent"])
        self.assertEqual(again["reservation"]["id"], rid)
        self.assertEqual(len(self.records()), 1)
        with SessionLocal() as db:
            self.assertEqual(db.query(AiCheckpointOutbox).filter_by(source_message_id=mid).count(), 1)

    async def test_07_dismiss_then_confirm(self):
        mid = await self.pick()
        await self.action(dismiss_draft, mid)
        self.assertFalse(self.records())
        await self.blocked(400, confirm_draft, mid)

    async def test_08_confirm_then_dismiss(self):
        mid = await self.pick()
        await self.submit(mid)
        await self.blocked(400, dismiss_draft, mid)

    async def test_09_capacity_changed(self):
        mid = await self.pick()
        with SessionLocal() as db:
            db.get(Lab, 1).capacity = 34
            db.commit()
        await self.blocked(400, confirm_draft, mid)

    async def test_10_lab_closed(self):
        mid = await self.pick()
        with SessionLocal() as db:
            db.get(Lab, 1).status = 0
            db.commit()
        await self.blocked(404, confirm_draft, mid, reason="实验室暂未开放")

    async def test_11_conflict_after_selection(self):
        mid = await self.pick()
        with SessionLocal() as db:
            db.add(Reservation(user_id=2, lab_id=1, date=self.day, start_time="15:00",
                               end_time="17:00", status=0))
            db.commit()
        await self.blocked(400, confirm_draft, mid)

    async def test_12_foreign_confirm(self):
        await self.blocked(404, confirm_draft, await self.pick(), user=2)

    async def test_13_foreign_card(self):
        await self.blocked(404, select_recommendation, await self.plan(),
                           SelectRecommendationRequest(rank=1), user=2)

    async def test_14_unknown_rank(self):
        await self.blocked(404, select_recommendation, await self.plan(),
                           SelectRecommendationRequest(rank=3))

    async def test_15_text_selection(self):
        await self.plan()
        res = await self.say("第二个", ("update_active_reservation_draft",
                                       {"recommendation_rank": 2, "remark": "组会"}))
        self.assertFalse(self.records())
        await self.submit(res["messageId"], 2)

    async def test_16_cancel_replay(self):
        rid = await self.submit(await self.pick())
        res = await self.say("取消刚才的预约", (CANCEL, {"reservation_id": rid}))
        self.assertEqual(self.records()[0][6], 0)
        mid = res["messageId"]
        await self.action(confirm_draft, mid)
        self.assertTrue((await self.action(confirm_draft, mid))["idempotent"])
        self.assertEqual(self.records(), [(1, 1, None, self.day, "14:00", "16:00", 3, "组会")])

    async def test_17_foreign_cancel(self):
        rid = await self.submit(await self.pick())
        self.sid = None
        res = await self.say("取消一条预约", (CANCEL, {"reservation_id": rid}), user=2)
        self.assertIsNone(res["cancellationDraft"])
        self.assertEqual(self.trace[0]["result"]["error"], "未找到属于当前用户的这条预约")
        self.assertEqual(self.records()[0][6], 0)

    async def test_18_equipment(self):
        res = await self.say("约研究室1的分析仪",
            ("search_open_labs", {"keyword": "研究室1"}),
            ("search_lab_equipment", {"lab_id": 1}),
            ("prepare_equipment_reservation", dict(equipment_id=8, reservation_date=self.day,
                                                   start_time="09:00", end_time="10:00", remark="测试")))
        self.assertFalse(self.records())
        await self.action(confirm_draft, res["messageId"])
        self.assertEqual(self.records(), [(1, 1, 8, self.day, "09:00", "10:00", 0, "测试")])

    async def test_19_memory_isolation(self):
        await self.say("记住偏好", ("manage_user_memory", dict(action="update", preferred_lab="研究室2")))
        for uid, expected in [(2, None), (1, "研究室2")]:
            self.sid = None
            await self.say("查询偏好", ("manage_user_memory", {"action": "get"}), user=uid)
            self.assertEqual(self.trace[0]["result"]["memory"]["preferredLab"], expected)
        self.assertFalse(self.records())

    async def test_20_unverified_lab(self):
        res = await self.say("预约", ("prepare_lab_reservation",
            dict(lab_id=1, reservation_date=self.day, start_time="10:00", end_time="12:00")))
        self.assertIsNone(res["reservationDraft"])
        self.assertIn("尚未通过本轮查询核实", self.trace[0]["result"]["error"])
        self.assertFalse(self.records())

    async def test_21_preload_follows_user_and_latest_saved_preferences(self):
        from app.services.ai_memory_service import update_user_memory, clear_user_memory

        with SessionLocal() as db:
            update_user_memory(db, 1, preferred_lab="研究室2")
        await self.say("你记得我常用的房间吗？")
        self.assertIn("常用实验室=研究室2", self.script.system_prompts[-1])
        with SessionLocal() as db:
            update_user_memory(db, 1, preferred_lab="研究室3")
        await self.say("现在呢？")
        self.assertIn("常用实验室=研究室3", self.script.system_prompts[-1])
        self.assertNotIn("常用实验室=研究室2", self.script.system_prompts[-1])
        self.sid = None
        await self.say("常用房间？", user=2)
        self.assertNotIn("常用实验室=研究室3", self.script.system_prompts[-1])
        with SessionLocal() as db:
            clear_user_memory(db, 1)
        self.sid = None
        await self.say("我有常用房间吗？")
        self.assertIn("尚未设置任何偏好", self.script.system_prompts[-1])
        self.assertNotIn("常用实验室=研究室3", self.script.system_prompts[-1])

    async def test_22_missing_preload_can_be_rechecked_without_stale_context(self):
        from app.services.ai_memory_service import update_user_memory

        with SessionLocal() as db:
            update_user_memory(db, 1, preferred_lab="研究室2")
        await self.say("我的常用房间？")
        with patch("app.api.ai_chat._load_user_memory_for_chat", return_value=None):
            await self.say("请核实我的常用房间", ("manage_user_memory", {"action": "get"}))
        self.assertNotIn("常用实验室=研究室2", self.script.system_prompts[-2])
        self.assertEqual(self.trace[0]["result"]["memory"]["preferredLab"], "研究室2")
        with SessionLocal() as db:
            update_user_memory(db, 1, enabled=False)
        await self.say("你好")
        self.assertNotIn("常用实验室=研究室2", self.script.system_prompts[-1])


unittest.main(verbosity=2)
