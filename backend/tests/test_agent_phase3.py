"""Conflict detection, fresh alternatives, explicit re-confirmation and lifecycle."""
import json
from datetime import datetime
import unittest
from unittest.mock import patch

from test_agent_phase1 import (IsolatedAgent, DAY, NEXT, PLAN, EDIT, SessionLocal, BusinessException,
                               Reservation, Lab, User, ai_drafts, direct, plan)
from test_agent_phase2 import book, multi
from app.common.exception import business_exception_handler
from app.models.equipment import Equipment
from app.models.ai_session import AiCheckpointOutbox, AiMessage
from app.services.ai_session_service import _serialize_message
from app.services import reservation_planner, reservation_service
from app.services.reservation_service import ReservationConflict


def message(response):
    return dict(response, messageId=response["id"])


def count():
    with SessionLocal() as db:
        return db.query(Reservation).count(), db.query(AiCheckpointOutbox).count()


class PhaseThree(IsolatedAgent):
    async def failure(self, action, expected):
        before = count()
        with self.assertRaises(ReservationConflict) as caught:
            await action
        response = await business_exception_handler(None, caught.exception)
        body = json.loads(response.body)
        self.assertEqual(body["code"], caught.exception.code)
        self.assertEqual(body["data"]["reason"], expected)
        self.assertEqual(count(), before)
        reply = body["data"]["recoveryMessage"]
        self.assertFalse(reply["reservationDraft"])
        with SessionLocal() as db:
            self.assertEqual(_serialize_message(db.get(AiMessage, reply["id"])), reply)
        return message(reply)

    async def test_reselect_confirm_and_idempotency(self):
        orig = await self.ask("预约研讨室1", direct(1, min_capacity=34, remark="答辩"))
        book(DAY)
        alt = await self.failure(self.confirm(orig), "slot_taken")
        self.assertEqual(alt["planning"]["recovery"]["taskId"], orig["messageId"])
        self.assertEqual([c["lab_id"] for c in alt["recommendations"]], [2])
        self.assertIn("研讨室1", alt["recommendations"][0]["changes"][0]["details"][0])
        again = await self.failure(self.confirm(orig), "slot_taken")
        self.assertEqual(alt["id"], again["id"])
        new = await self.click(alt)
        self.assertEqual(new["reservationDraft"]["remark"], "答辩")
        self.assertEqual(count(), (4, 0))
        with self.assertRaises(BusinessException):
            await self.confirm(orig)
        self.assertEqual((await self.confirm(new))["reservation"]["labId"], 2)
        self.assertTrue((await self.confirm(new))["idempotent"])
        self.assertEqual(count(), (5, 1))

    async def test_maintenance_bundle_and_text_selection(self):
        with SessionLocal() as db:
            db.add(Equipment(id=20, lab_id=2, name="分析仪2", quantity=1, status=1))
            db.commit()
        r = await self.ask("两天都约", [multi(resource_type="bundle", equipment_keyword="分析仪")])
        draft = await self.click(r)
        with SessionLocal() as db:
            db.get(Equipment, 8).status = 0
            db.commit()
        alt = await self.failure(self.confirm(draft), "equipment_maintenance")
        card = alt["recommendations"][0]
        self.assertTrue(card["bundle"])
        self.assertEqual([s["equipment_id"] for s in card["sessions"]], [20, 20])
        await self.ask("为什么要换")
        self.assertEqual(self.state["active_task"]["type"], "reservation_recovery")
        self.assertEqual(self.state["recommendations"], alt["recommendations"])
        new = await self.ask("选第一个替代方案", [(EDIT, dict(candidate_id=card["candidate_id"]))])
        self.assertEqual(len(new["reservationDraft"]["items"]), 4)
        self.assertEqual(count(), (3, 0))
        self.assertEqual(len((await self.confirm(new))["reservations"]), 4)

    async def test_preserve_unaffected_date_and_hard_limits(self):
        r = await self.ask("两天都要，允许换房", [multi(same_resource=False)])
        a = await self.click(r, 2)
        first, second = a["reservationDraft"]["items"]
        book(NEXT, lab=second["lab_id"])
        alt = await self.failure(self.confirm(a), "slot_taken")
        self.assertEqual(alt["planning"]["recovery"]["date"], NEXT)
        best = alt["recommendations"][0]
        self.assertEqual(best["kept_dates"], [DAY])
        self.assertEqual(best["changes"][0]["date"], NEXT)
        self.assertEqual(best["sessions"][0]["lab_id"], first["lab_id"])
        for card in alt["recommendations"]:
            self.assertEqual((card["min_capacity"], card["duration_minutes"], card["latest_end"]), (34, 90, "16:00"))
            self.assertEqual(len(card["sessions"]), 2)

    async def test_same_resource_nearest_time(self):
        r = await self.ask("同一间房", [multi(lab_keyword="研讨室1")])
        a = await self.click(r)
        book(NEXT, end="14:20")
        alt = await self.failure(self.confirm(a), "slot_taken")
        sessions = alt["recommendations"][0]["sessions"]
        self.assertEqual([s["start_time"] for s in sessions], ["14:00", "14:20"])
        self.assertEqual([s["lab_id"] for s in sessions], [1, 1])

    async def test_no_match_then_explicit_relaxation(self):
        r = await self.ask("同一间房", [multi(lab_keyword="研讨室1")])
        a = await self.click(r)
        book(NEXT)
        alt = await self.failure(self.confirm(a), "slot_taken")
        self.assertEqual(alt["planning"]["recovery"]["status"], "needs_input")
        self.assertFalse(alt["recommendations"])
        self.assertIn("未提交", alt["content"])
        b = await self.ask("可以改其他房间", [(PLAN, dict(replan=True, lab_keyword=""))])
        self.assertEqual([i["lab_id"] for i in b["recommendations"]], [2])
        self.assertEqual(b["planning"]["query"]["reservation_dates"], [DAY, NEXT])
        self.assertEqual(count(), (4, 0))

    async def test_click_conflict_then_stale(self):
        r = await self.ask("给我推荐", [plan(DAY)])
        book(DAY)
        alt = await self.failure(self.click(r), "slot_taken")
        with self.assertRaises(BusinessException) as stale:
            await self.click(r)
        self.assertEqual(stale.exception.code, 409)
        book(DAY, 2)
        again = await self.failure(self.click(alt), "slot_taken")
        self.assertFalse(again["recommendations"])
        self.assertEqual(again["planning"]["recovery"]["taskId"], r["messageId"])
        with self.assertRaises(BusinessException):
            await self.click(alt)

    async def test_text_selection_conflict(self):
        r = await self.ask("推荐一下", [plan(DAY)])
        book(DAY)
        out = await self.ask("第一个", [(EDIT, dict(recommendation_rank=1))])
        self.assertIsNone(out["reservationDraft"])
        self.assertEqual(out["planning"]["recovery"]["reason"], "slot_taken")
        self.assertEqual(out["planning"]["recovery"]["sourceMessageId"], r["messageId"])
        self.assertEqual(out["recommendations"][0]["lab_id"], 2)
        self.assertEqual(out["recommendations"], self.state["recommendations"])

    async def test_retry_original_closes_recovery(self):
        a = await self.click(await self.ask("推荐", [plan(DAY)]))
        with SessionLocal() as db:
            db.get(Lab, 1).status = 0
            db.commit()
        alt = await self.failure(self.confirm(a), "lab_closed")
        with SessionLocal() as db:
            db.get(Lab, 1).status = 1
            db.commit()
        self.assertEqual((await self.confirm(a))["reservation"]["labId"], 1)
        with self.assertRaises(BusinessException):
            await self.click(alt)
        await self.ask("谢谢")
        self.assertFalse(self.state.get("recommendations"))

    async def test_dismiss_original_closes_recovery(self):
        a = await self.click(await self.ask("推荐", [plan(DAY)]))
        with SessionLocal() as db:
            db.get(Lab, 1).capacity = 20
            db.commit()
        alt = await self.failure(self.confirm(a), "capacity_changed")
        with SessionLocal() as db:
            await ai_drafts.dismiss_draft(a["messageId"], db, self.user)
        with self.assertRaises(BusinessException):
            await self.click(alt)
        self.assertEqual(count()[0], 3)

    async def test_unauthorized_never_replans(self):
        a = await self.click(await self.ask("推荐", [plan(DAY)]))
        book(DAY)
        with SessionLocal() as db, patch.object(ai_drafts, "recover_plan") as solver:
            with self.assertRaises(BusinessException) as denied:
                await ai_drafts.confirm_draft(a["messageId"], db, db.get(User, 2))
            self.assertEqual(denied.exception.code, 404)
            self.assertIsNone(denied.exception.data)
            solver.assert_not_called()

    async def test_expired_day_can_use_original_any_dates_only(self):
        r = await self.ask("两天任选", [multi(date_mode="any", day_starts={DAY: "14:00", NEXT: "14:15"})])
        rank = next(i["rank"] for i in r["recommendations"] if i["date"] == DAY)
        a = await self.click(r, rank)
        now = datetime(2026, 12, 20, 10)
        with patch.object(reservation_planner, "now_china", return_value=now), \
                patch.object(reservation_service, "now_china", return_value=now):
            alt = await self.failure(self.confirm(a), "start_elapsed")
        self.assertEqual(alt["planning"]["query"]["reservation_dates"], [NEXT])
        self.assertTrue(alt["recommendations"])
        for card in alt["recommendations"]:
            self.assertEqual((card["date"], card["start_time"]), (NEXT, "14:15"))
            self.assertTrue(any("日期" in s for s in card["changes"][0]["details"]))

    async def test_fixed_start_and_room_never_relaxed(self):
        r = await self.ask("同一间房固定时间", [multi(lab_keyword="研讨室1", day_starts={NEXT: "14:00"})])
        a = await self.click(r)
        book(NEXT, end="14:15")
        alt = await self.failure(self.confirm(a), "slot_taken")
        self.assertFalse(alt["recommendations"])
        self.assertEqual(alt["planning"]["query"]["day_starts"], {NEXT: "14:00"})

    async def test_changed_hours_and_same_time(self):
        r = await self.ask("每天同一时间", [multi(same_time=True, lab_keyword="研讨室1")])
        a = await self.click(r)
        with SessionLocal() as db:
            db.get(Lab, 1).open_time = "14:15"
            db.commit()
        alt = await self.failure(self.confirm(a), "hours_changed")
        self.assertEqual([s["start_time"] for s in alt["recommendations"][0]["sessions"]], ["14:15", "14:15"])

    async def test_legacy_batches_keep_per_card_selection_conditions(self):
        r = await self.ask("分别找两天", [
            (PLAN, dict(plan(day)[1], lab_keyword="研讨室1")) for day in (DAY, NEXT)])
        a = await self.click(r, 2)
        self.assertEqual(a["reservationDraft"]["plan_query"]["reservation_date"], NEXT)
        book(NEXT)
        alt = await self.failure(self.confirm(a), "slot_taken")
        self.assertFalse(alt["recommendations"])
        self.assertEqual(alt["planning"]["query"]["lab_keyword"], "研讨室1")

    async def test_gpu_missing_explanation_is_not_recoverable(self):
        q = dict(resource_type="equipment", reservation_date=DAY, equipment_keyword="4090",
                 earliest_start="09:00", duration_minutes=300)
        a = await self.click(await self.ask("用5小时4090", [(PLAN, q)]))
        with patch.object(ai_drafts, "recover_plan") as solver, self.assertRaisesRegex(BusinessException, "课题"):
            await self.confirm(a)
        solver.assert_not_called()
        self.assertEqual(count(), (3, 0))

    async def test_failed_solver_does_not_mask_original_error(self):
        a = await self.click(await self.ask("推荐", [plan(DAY)]))
        book(DAY)
        with patch.object(ai_drafts, "recover_plan", side_effect=RuntimeError("injected")), \
                self.assertLogs("uvicorn.error", level="ERROR"), self.assertRaises(ReservationConflict) as err:
            await self.confirm(a)
        self.assertEqual(err.exception.data["reason"], "slot_taken")
        self.assertNotIn("recoveryMessage", err.exception.data)
        self.assertEqual(count(), (4, 0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
