"""Phase 7: real tool graph, isolated DB, scripted model decisions."""
import json
import unittest
from datetime import datetime
from unittest.mock import patch

from test_agent_phase1 import (
    BusinessException, DAY, NEXT, EDIT, PLAN, IsolatedAgent, Reservation, SessionLocal,
)
from test_agent_phase5 import CANCEL_TOOL, TASKS_TOOL, _add_res
from app.api import reservation as reservation_api
from app.models.equipment import Equipment
from app.models.proactive_task import AgentWatchTask
from app.services import proactive_service, reservation_lifecycle as lifecycle, reservation_service

MOVE = "prepare_reschedule_reservation"


class PhaseSeven(IsolatedAgent):
    def setUp(self):
        super().setUp()
        for mod in (reservation_api, proactive_service, lifecycle):
            self.enterContext(patch.object(mod, "now_china", return_value=datetime(2026, 12, 16, 12)))
        with SessionLocal() as db:
            db.query(Reservation).delete()
            db.commit()

    async def move(self, rid, **kwargs):
        return await self.ask("帮我改期", [(MOVE, dict(reservation_id=rid, target_date=NEXT, **kwargs))])

    async def replan(self, **kwargs):
        return await self.ask("继续调整改期条件", [(PLAN, dict(replan=True, **kwargs))])

    def tool_result(self, name):
        return json.loads(next(m.content for m in reversed(self.state["messages"]) if m.name == name))

    async def test_repeat_replan_click_confirm(self):
        rid = _add_res()
        await self.move(rid, earliest_start="09:00", latest_end="14:00", remark="新备注")
        await self.ask("谢谢")
        plan = await self.replan(earliest_start="10:00")
        draft = await self.click(plan)
        self.assertEqual(draft["reservationDraft"]["remark"], "新备注")
        result = await self.confirm(draft)
        with SessionLocal() as db:
            self.assertEqual(db.get(Reservation, rid).status, 3)
            self.assertEqual(db.get(Reservation, result["reservation"]["id"]).rescheduled_from_id, rid)
        fresh = await self.ask("另找空教室", [(PLAN, dict(resource_type="lab", reservation_date=DAY))])
        self.assertNotIn("reschedule_from", fresh["recommendations"][0])

    async def test_empty_plan_then_draft_replan_keep_original(self):
        rid = _add_res()
        first = await self.move(rid, min_capacity=1000, cancel_original=False)
        self.assertFalse(first["recommendations"])
        await self.click(await self.replan(min_capacity=20))
        again = await self.replan(earliest_start="10:00")
        draft = await self.ask("选第一个", [(EDIT, dict(recommendation_rank=1))])
        self.assertFalse(again["recommendations"][0]["reschedule_from"]["cancel_original"])
        res = await self.confirm(draft)
        with SessionLocal() as db:
            self.assertEqual(db.get(Reservation, rid).status, 1)
            self.assertEqual(db.get(Reservation, res["reservation"]["id"]).rescheduled_from_id, rid)

    async def test_replan_excludes_only_original(self):
        rid = _add_res()
        await self.move(rid, earliest_start="09:00")
        plan = await self.replan(reservation_date=DAY, earliest_start="13:00", latest_end="15:00")
        self.assertEqual(plan["recommendations"][0]["lab_id"], 1)
        self.assertEqual(plan["recommendations"][0]["reschedule_from"]["reservation_id"], rid)

    async def test_direct_draft_replan_supersedes_old_card(self):
        rid = _add_res()
        first = await self.move(rid, start_time="12:00")
        reply = await self.replan(earliest_start="15:00")
        card = reply["recommendations"][0]
        self.assertEqual(card["reschedule_from"]["reservation_id"], rid)
        self.assertEqual(card["duration_minutes"], 120)
        self.assertGreaterEqual(card["start_time"], "15:00")
        with self.assertRaises(BusinessException):
            await self.confirm(first)

    async def test_reschedule_cannot_become_group(self):
        rid = _add_res()
        await self.move(rid)
        reply = await self.replan(reservation_dates=[DAY, NEXT], date_mode="all")
        self.assertFalse(reply["recommendations"])
        self.assertIn("error", self.tool_result(PLAN))

    async def test_stale_source_cannot_turn_into_new_order(self):
        rid = _add_res()
        await self.move(rid)
        with SessionLocal() as db:
            db.get(Reservation, rid).status = 3
            db.commit()
        self.assertFalse((await self.replan(earliest_start="09:00"))["recommendations"])
        self.assertIn("error", self.tool_result(PLAN))

    async def test_past_booking_is_read_only(self):
        rid = _add_res(date="2026-12-16", start_time="10:00", end_time="12:00")
        self.assertIsNone((await self.move(rid, start_time="15:00"))["reservationDraft"])
        r = await self.ask("取消这条预约", [(CANCEL_TOOL, dict(reservation_id=rid))])
        self.assertIsNone(r["cancellationDraft"])
        with SessionLocal() as db:
            detail = lifecycle.analyze_reservation_detail(db, 1, reservation_id=rid)
            self.assertFalse(detail["can_cancel"] or detail["can_reschedule"])
            rows = reservation_api.get_my_reservation(
                current_user=self.user, db=db, page=1, page_size=10, status=None, reservation_id=None,
                date_from=None, date_to=None, keyword=None,
            ).data["list"]
            self.assertFalse(rows[0]["can_cancel"])
            with self.assertRaises(BusinessException):
                reservation_api.cancel_reservation(rid, current_user=self.user, db=db)
            self.assertEqual(db.get(Reservation, rid).status, 1)

    async def test_expired_before_confirmation(self):
        rid = _add_res()
        for action in ("move", "cancel"):
            reply = (await self.move(rid, start_time="12:00") if action == "move" else
                     await self.ask("取消预约", [(CANCEL_TOOL, dict(reservation_id=rid))]))
            with patch.object(reservation_service, "now_china", return_value=datetime(2026, 12, 19, 16)):
                with self.assertRaisesRegex(BusinessException, "已结束"):
                    await self.confirm(reply)
            with SessionLocal() as db:
                self.assertEqual(db.query(Reservation).count(), 1)
                self.assertEqual(db.get(Reservation, rid).status, 1)

    async def test_recover_direct_conflict_and_replan(self):
        rid = _add_res()
        _add_res(user_id=2, date=NEXT)
        reply = await self.move(rid, start_time="14:00")
        self.assertTrue(reply["recommendations"])
        self.assertNotEqual(reply["recommendations"][0]["lab_id"], 1)
        changed = await self.replan(earliest_start="13:00")
        self.assertEqual(changed["recommendations"][0]["reschedule_from"]["reservation_id"], rid)

    async def test_end_only_requests_clarification(self):
        rid = _add_res()
        with SessionLocal() as db:
            result = lifecycle.prepare_reschedule_plan_or_draft(db, 1, reservation_id=rid, end_time="15:30")
            self.assertIn("开始时间", result["error"])

    async def test_direct_device_conflict_recovery_keeps_equipment(self):
        rid = _add_res(equipment_id=8)
        with SessionLocal() as db:
            device = db.get(Equipment, 8)
            device.quantity = 1
            db.add(Equipment(id=22, name=device.name, lab_id=2, status=1, quantity=1))
            db.commit()
        _add_res(user_id=2, date=NEXT, equipment_id=8)
        reply = await self.move(rid, start_time="14:00")
        self.assertEqual(reply["recommendations"][0]["equipment_id"], 22)
        confirmed = await self.confirm(await self.click(reply))
        with SessionLocal() as db:
            new = db.get(Reservation, confirmed["reservation"]["id"])
            self.assertEqual((new.equipment_id, new.rescheduled_from_id), (22, rid))
            self.assertEqual(db.get(Reservation, rid).status, 3)

    async def test_equipment_cannot_silently_become_room(self):
        rid = _add_res(equipment_id=8)
        with SessionLocal() as db:
            for args in (dict(new_lab_id=2, start_time="10:30"), dict(lab_keyword="研讨室2")):
                result = lifecycle.prepare_reschedule_plan_or_draft(db, 1, reservation_id=rid, **args)
                self.assertNotIn("reservationDraft", result)
                self.assertFalse(result.get("recommendations"))
            db.add(Equipment(id=22, name=db.get(Equipment, 8).name, lab_id=2, status=1, quantity=1))
            db.commit()
            result = lifecycle.prepare_reschedule_plan_or_draft(db, 1, reservation_id=rid, new_lab_id=2)
            self.assertEqual(result["recommendations"][0]["equipment_id"], 22)
            fixed = lifecycle.prepare_reschedule_plan_or_draft(
                db, 1, reservation_id=rid, new_lab_id=2, start_time="10:30", end_time="12:00"
            )
            card = fixed["recommendations"][0]
            self.assertEqual((card["equipment_id"], card["start_time"], card["end_time"]), (22, "10:30", "12:00"))

    async def test_explicit_subscription_does_not_authorize_next_turn(self):
        create = (TASKS_TOOL, dict(action="create", task_type="slot_watch", reservation_date=DAY))
        await self.ask("帮我订阅周六的空闲教室", [create])
        self.assertIn("task", self.tool_result(TASKS_TOOL))
        await self.ask("只想看看订阅列表", [create])
        self.assertIn("error", self.tool_result(TASKS_TOOL))
        with SessionLocal() as db:
            self.assertEqual(db.query(AgentWatchTask).count(), 1)

    async def test_no_unauthorized_creation(self):
        for question in ("告诉我周六有没有空教室，只查一下，不要订阅", "告诉我周六的空教室",
                         "怎么订阅空闲提醒？", "查看我已订阅的任务", "取消订阅任务 #1"):
            await self.ask(question, [(TASKS_TOOL, dict(action="create", task_type="slot_watch", reservation_date=DAY))])
            self.assertIn("error", self.tool_result(TASKS_TOOL))
        with SessionLocal() as db:
            self.assertEqual(db.query(AgentWatchTask).count(), 0)

    async def test_rejected_task_write_cannot_claim_success(self):
        result = await self.ask("只查一下空教室，不要订阅", [
            (TASKS_TOOL, dict(action="create", task_type="slot_watch", reservation_date=DAY))
        ], "已为你创建后台任务。")
        self.assertIn("未创建后台任务", result["content"])

    async def test_task_action_and_target_must_both_match(self):
        with SessionLocal() as db:
            tid = proactive_service.create_watch_task(db, 1, task_type="review_watch")["id"]
        for question, action, expected in [
            ("看一下我有哪些任务", "cancel", "active"),
            (f"取消预约 #{tid}", "cancel", "active"),
            (f"不要取消任务 #{tid}", "cancel", "active"),
            (f"暂停任务 #{tid + 1}", "pause", "active"),
            (f"暂停任务 #{tid}", "cancel", "active"),
            (f"请暂停任务 #{tid}", "pause", "paused"),
            ("恢复任务", "resume", "paused"),
            (f"恢复任务 #{tid}", "resume", "active"),
            (f"取消任务 #{tid}", "cancel", "cancelled"),
        ]:
            await self.ask(question, [(TASKS_TOOL, dict(action=action, task_id=tid))])
            with SessionLocal() as db:
                self.assertEqual(db.get(AgentWatchTask, tid).status, expected, question)


if __name__ == "__main__":
    unittest.main(verbosity=2)
