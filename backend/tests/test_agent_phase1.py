"""Run standalone in an isolated process. All model decisions are scripted."""
import json
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eval/v5"))
import capture
from candidates import fixture, LAB, SLOTS, PLAN, BOOK, EDIT, MEM, EQUIP, DEVICE

SessionLocal = capture.initialize()
from app.api import ai_chat, ai_drafts, ai_meta, reservation
from app.schemas.reservation import ReservationCreateRequest
from app.ai import agent
from app.database import Base
from app.models.user import User
from app.models.lab import Lab
from app.models.ai_session import AiSession
from app.models.reservation import Reservation
from app.schemas.ai import ChatRequest, SelectRecommendationRequest
from app.services import reservation_planner, reservation_service
from app.services.ai_memory_service import update_user_memory, get_user_memory
from app.common.exception import BusinessException
from langgraph.checkpoint.memory import MemorySaver
from langchain_core.messages import AIMessage, AIMessageChunk
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

DAY = "2026-12-19"
NEXT = "2026-12-20"


def plan(day, capacity=34):
    return PLAN, dict(resource_type="lab", reservation_date=day, earliest_start="14:00",
                      latest_end="16:00", duration_minutes=90, min_capacity=capacity)


def direct(room, **options):
    return [(LAB, dict(keyword=f"研讨室{room}")),
            (SLOTS, dict(lab_id=room, reservation_date=DAY)),
            (BOOK, dict(lab_id=room, reservation_date=DAY, start_time="14:00",
                        end_time="16:00", **options))]


class IsolatedAgent(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", poolclass=StaticPool,
                                    connect_args={"check_same_thread": False})
        self.addCleanup(self.engine.dispose)
        self.addCleanup(SessionLocal.configure, bind=SessionLocal.kw["bind"])
        SessionLocal.configure(bind=self.engine)
        Base.metadata.create_all(self.engine)
        data = fixture(DAY)
        data["labs"].append(dict(id=4, name="人工智能计算实验室", location="西楼B104",
                                 capacity=22, open_time="08:00", close_time="20:00", status=1))
        data["equipment"].append(dict(id=11, lab_id=4, name="测试·RTX4090", quantity=1, status=1))
        with SessionLocal() as db:
            capture.seed(db, data)
            self.user = db.get(User, 1)
            db.expunge(self.user)
        self.graph = agent.build_agent_graph(checkpointer=MemorySaver())
        self.enterContext(patch.object(agent, "_persistent_graph", self.graph))
        for module in (reservation_service, reservation_planner):
            self.enterContext(patch.object(module, "now_china", return_value=datetime(2026, 12, 16, 12)))
        self.sid = None

    async def ask(self, text, actions=(), answer="测试响应"):
        with patch.object(agent, "get_base_chat_model", return_value=capture.Script([*actions, answer])):
            r = (await ai_chat.chat(ChatRequest(message=text, session_id=self.sid), self.user)).data
        self.sid = r["sessionId"]
        with SessionLocal() as db:
            cfg = {"configurable": {"thread_id": db.get(AiSession, self.sid).thread_id}}
        self.state = (await self.graph.aget_state(cfg)).values
        return r

    async def click(self, response, rank=1):
        with SessionLocal() as db:
            return (await ai_drafts.select_recommendation(
                response["messageId"], SelectRecommendationRequest(rank=rank), db, self.user)).data

    async def confirm(self, response):
        with SessionLocal() as db:
            return (await ai_drafts.confirm_draft(response["messageId"], db, self.user)).data


class PhaseOne(IsolatedAgent):
    async def test_manual_form_uses_same_capacity_rule(self):
        with SessionLocal() as db:
            req = ReservationCreateRequest(lab_id=3, date=DAY, start_time="14:00",
                                           end_time="16:00", min_capacity=34)
            before = db.query(Reservation).count()
            with self.assertRaisesRegex(BusinessException, "34"):
                reservation.create_reservation(req, None, self.user, db)
            self.assertEqual(before, db.query(Reservation).count())

    async def test_capacity_from_remark(self):
        r = await self.ask("帮我订研讨室3", direct(3, remark="34人"))
        self.assertIsNone(r["reservationDraft"])

    async def test_capacity_from_user_even_if_model_omits_it(self):
        r = await self.ask("我们34个人订研讨室3", direct(3))
        self.assertIsNone(r["reservationDraft"])

    async def test_capacity_recheck(self):
        r = await self.ask("订研讨室1", direct(1, min_capacity=34))
        self.assertEqual(r["reservationDraft"]["min_capacity"], 34)
        with SessionLocal() as db:
            db.get(Lab, 1).capacity = 20
            db.commit()
        with self.assertRaisesRegex(BusinessException, "34"):
            await self.confirm(r)

    async def test_two_days(self):
        r = await self.ask("比较两天", [plan(DAY), plan(NEXT)])
        cards = r["recommendations"]
        self.assertEqual([c["date"] for c in cards], [DAY, DAY, NEXT, NEXT])
        self.assertEqual(cards, self.state["recommendations"])
        self.assertEqual([x["rank"] for x in cards], [1, 2, 3, 4])
        a = await self.ask("选19日第一个", [(EDIT, dict(recommendation_rank=1))])
        self.assertIsNone(a["reservationDraft"])
        wrong = await self.ask("选19日第一个", [(EDIT, dict(candidate_id=cards[2]["candidate_id"]))])
        self.assertIsNone(wrong["reservationDraft"])
        b = await self.ask("选20日第一个", [(EDIT, dict(candidate_id=cards[2]["candidate_id"]))])
        self.assertEqual(b["reservationDraft"]["date"], NEXT)

    async def test_planner_omitted_count_and_no_match(self):
        r = await self.ask("34人，查19日", [plan(DAY, None), plan(DAY, None)])
        cards = r["recommendations"]
        self.assertEqual(len(cards), 2)
        self.assertTrue(all(c["min_capacity"] == 34 and c["capacity"] >= 34 for c in cards))
        with SessionLocal() as db, self.assertRaisesRegex(BusinessException, "标识"):
            await ai_drafts.select_recommendation(
                r["messageId"], SelectRecommendationRequest(rank=1, candidate_id=cards[1]["candidate_id"]),
                db, self.user)
        empty = await self.ask("重新找1000人教室", [plan(NEXT, 1000)])
        self.assertTrue(empty["recommendationsUpdated"])
        self.assertEqual(empty["recommendations"], [])
        with self.assertRaises(BusinessException):
            await self.click(r)
        self.assertIsNone((await self.ask("选第一个", [(EDIT, dict(recommendation_rank=1))]))["reservationDraft"])

    async def test_old_selection(self):
        r = await self.ask("先查19号", [plan(DAY)])
        await self.ask("只看20日", [plan(NEXT)])
        with self.assertRaises(BusinessException):
            await self.click(r)

    async def test_constraints_after_click(self):
        r = await self.ask("34人开会，最晚16点结束", [plan(DAY)])
        a = await self.click(r)
        b = await self.ask("改为15点开始，16点前结束，时长不变", [(EDIT, dict(shift_minutes=60))])
        self.assertIsNone(b["reservationDraft"])
        self.assertEqual(self.state["active_draft"]["start_time"], "14:00")
        err = next(m for m in reversed(self.state["messages"]) if m.type == "tool")
        self.assertIn("14:30", err.content)
        self.assertIn("60", err.content)
        short = await self.ask("改开始时间", [(EDIT, dict(start_time="14:30"))])
        self.assertIsNone(short["reservationDraft"])
        c = await self.ask("那就推迟半小时", [(EDIT, dict(shift_minutes=30))])
        self.assertEqual(c["reservationDraft"]["end_time"], "16:00")
        await self.confirm(c)
        await self.ask("谢谢")
        self.assertFalse(self.state["recommendations"])
        with self.assertRaises(BusinessException):
            await self.click(r)

    async def test_query_cannot_overwrite_preferences(self):
        await self.ask("请记住我常用研讨室2", [(MEM, dict(action="update", preferred_lab="研讨室2"))])
        for query in ["我默认用哪个教室", "我保存的偏好是什么", "不要修改我的偏好"]:
            await self.ask(query, [(MEM, dict(action="update", preferred_lab="研讨室1"))])
        with SessionLocal() as db:
            self.assertEqual(get_user_memory(db, 1)["preferredLab"], "研讨室2")

    async def test_direct_refill_preserves_hard_conditions(self):
        await self.ask("订研讨室1，最晚16点结束", direct(1, latest_end="16:00"))
        calls = direct(1)
        calls[-1][1].update(start_time="15:00", end_time="17:00")
        r = await self.ask("推迟一小时", calls)
        self.assertIsNone(r["reservationDraft"])
        self.assertEqual(self.state["active_draft"]["end_time"], "16:00")

    async def test_clear_needs_confirmation(self):
        with SessionLocal() as db:
            update_user_memory(db, 1, preferred_lab="研讨室2")
        r = await self.ask("查看偏好", [(MEM, dict(action="clear"))], "偏好已清空")
        self.assertFalse(r["requiresMemoryClearConfirmation"])
        r = await self.ask("清空我的偏好", [(MEM, dict(action="clear"))], "偏好已清空")
        self.assertTrue(r["requiresMemoryClearConfirmation"])
        with SessionLocal() as db:
            self.assertEqual(get_user_memory(db, 1)["preferredLab"], "研讨室2")
            self.assertNotIn("已清空", r["content"])
            ai_meta.delete_my_ai_memory(db, self.user)
            self.assertIsNone(get_user_memory(db, 1)["preferredLab"])

    async def test_policy_answer_intact(self):
        text = "系统不支持修改已提交预约的日期。核对后点击确认才算提交成功。超时会自动置为“已取消”。"
        self.assertEqual((await self.ask("如何改期", answer=text))["content"], text)

    async def test_false_receipt(self):
        for claim in ("已提交预约，正在等待审核。", "已为你取消预约。", "预约成功！", "已为您预约了教室。", "已取消。"):
            r = await self.ask("处理一下", answer=claim)
            self.assertNotIn(claim, r["content"])
            self.assertNotIn(claim, self.state["messages"][-1].content)

    async def test_stream_false_receipt(self):
        class Stream:
            async def astream_events(self, *args, **kwargs):
                for part in ["已提", "交预约。"]:
                    yield dict(event="on_chat_model_stream", data=dict(chunk=AIMessageChunk(content=part)))
                yield dict(event="on_chain_end", data=dict(output=dict(messages=[
                    AIMessage(content="已提交预约。")])))
        with patch.object(ai_chat, "get_persistent_graph", return_value=Stream()):
            stream = await ai_chat.chat_stream(ChatRequest(message="预约"), self.user)
            events = [json.loads(event.removeprefix("data:")) async for event in stream.body_iterator]
        self.assertEqual(events[-1]["type"], "done")
        self.assertNotIn("已提交预约", "".join(e.get("content", "") for e in events))

    async def test_weekly_quota_rechecked_at_confirmation(self):
        calls = [(LAB, dict(keyword="人工智能计算实验室")), (EQUIP, dict(lab_id=4)),
                 (DEVICE, dict(equipment_id=11, reservation_date=DAY, start_time="10:00", end_time="12:00"))]
        r = await self.ask("申请2小时4090", calls)
        self.assertNotIn("policy_notice", r["reservationDraft"])
        with SessionLocal() as db:
            for day, user, status, hours in [(14, 1, 0, 4), (15, 1, 1, 4), (16, 1, 1, 4),
                                             (17, 1, 1, 3), (18, 2, 1, 3), (18, 1, 3, 3),
                                             (13, 1, 0, 4)]:
                db.add(Reservation(lab_id=4, equipment_id=11, user_id=user, date=f"2026-12-{day}",
                                   start_time="10:00", end_time=f"{10+hours}:00", status=status))
            db.commit()
        with self.assertRaisesRegex(BusinessException, "900 分钟"):
            await self.confirm(r)
        r = await self.ask("只用1小时", [(EDIT, dict(end_time="11:00"))])
        self.assertNotIn("policy_notice", r["reservationDraft"])
        self.assertEqual((await self.confirm(r))["reservation"]["status"], 0)

    async def test_gpu(self):
        calls = [(LAB, dict(keyword="人工智能计算实验室")), (EQUIP, dict(lab_id=4)),
                 (DEVICE, dict(equipment_id=11, reservation_date=DAY, start_time="10:00", end_time="15:00"))]
        r = await self.ask("申请5小时4090", calls)
        self.assertIn("课题", r["reservationDraft"]["policy_notice"])
        with self.assertRaisesRegex(BusinessException, "课题"):
            await self.confirm(r)
        r = await self.ask("补充课题名称", [(EDIT, dict(remark="课题名称：缺陷检测"))])
        self.assertEqual((await self.confirm(r))["reservation"]["status"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
