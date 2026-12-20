"""Isolated multi-date scheduling, linked resource and atomic booking regressions."""
import unittest
from sqlalchemy import event
from test_agent_phase1 import (IsolatedAgent, SessionLocal, DAY, NEXT, PLAN, EDIT,
                               BusinessException, Reservation, ai_drafts)
from app.models.ai_session import AiCheckpointOutbox, AiMessage
from app.models.reservation import ReservationIdempotency
from app.services.ai_session_service import _serialize_message
from app.services.reservation_planner import plan_reservation_slots
from app import mcp_server

THIRD = "2026-12-21"


def multi(**kwargs):
    return PLAN, dict(dict(resource_type="lab", reservation_dates=[DAY, NEXT],
                           duration_minutes=90, earliest_start="14:00", latest_end="16:00",
                           min_capacity=34, date_mode="all"), **kwargs)


def book(day, lab=1, eq=None, start="14:00", end="16:00", status=0):
    with SessionLocal() as db:
        db.add(Reservation(user_id=2, date=day, lab_id=lab, equipment_id=eq,
                           start_time=start, end_time=end, status=status))
        db.commit()


def solve(**kwargs):
    with SessionLocal() as db:
        return plan_reservation_slots(db, **multi(**kwargs)[1])


class PhaseTwo(IsolatedAgent):
    def test_cross_day_intersection_before_limit(self):
        book(NEXT)
        r = solve(limit=1)
        self.assertEqual(len(r["recommendations"]), 1)
        self.assertEqual([i["lab_id"] for i in r["recommendations"][0]["sessions"]], [2, 2])

    def test_missing_day_no_partial(self):
        book(NEXT)
        book(NEXT, 2)
        r = solve(reservation_dates=[DAY, NEXT, THIRD])
        self.assertFalse(r["recommendations"])
        self.assertEqual([x["count"] for x in r["availability"]], [2, 0, 2])
        self.assertIn(NEXT, r["message"])
        self.assertEqual(len(solve(date_mode="any")["recommendations"]), 2)

    def test_allow_room_change(self):
        book(DAY)
        book(NEXT, 2)
        self.assertIn("同一资源", solve()["message"])
        r = solve(same_resource=False)
        self.assertEqual([i["lab_id"] for i in r["recommendations"][0]["sessions"]], [2, 1])

    def test_same_time_uses_union_of_occupancy(self):
        book(DAY, end="14:30")
        book(NEXT, start="16:00", end="17:00")
        sessions = solve(lab_keyword="研讨室1", same_time=True, latest_end="17:00")["recommendations"][0]["sessions"]
        self.assertEqual([i["start_time"] for i in sessions], ["14:30", "14:30"])
        book(NEXT, start="15:30", end="16:00")
        self.assertFalse(solve(lab_keyword="研讨室1", same_time=True, latest_end="17:00")["recommendations"])
        self.assertTrue(solve(lab_keyword="研讨室1", latest_end="17:00")["recommendations"])

    def test_intersect_lab_and_equipment_free_windows(self):
        book(DAY, end="14:30")
        book(DAY, eq=8, start="16:00", end="17:00")
        r = solve(resource_type="bundle", equipment_keyword="分析仪", latest_end="17:00")
        self.assertEqual(r["recommendations"][0]["start_time"], "14:30")
        book(DAY, eq=8, start="15:30", end="16:00")
        self.assertFalse(solve(resource_type="bundle", equipment_keyword="分析仪", latest_end="17:00")["recommendations"])
        self.assertTrue(solve(resource_type="equipment", equipment_keyword="分析仪")["recommendations"])
        self.assertTrue(solve(lab_keyword="研讨室1", latest_end="17:00")["recommendations"])

    def test_invalid_requests(self):
        for bad in [dict(reservation_dates=[]), dict(reservation_dates=[NEXT, NEXT]),
                    dict(reservation_dates=["bad"]), dict(reservation_date=DAY),
                    dict(reservation_dates=[DAY]*8), dict(resource_type="bundle"),
                    dict(same_time=True, same_resource=False)]:
            with self.subTest(bad=bad), self.assertRaises(BusinessException):
                solve(**bad)

    async def test_compare_and_rank(self):
        r = await self.ask("两天任选，B102优先", [multi(date_mode="any", preferred_location="B102", limit=2)])
        cards = r["recommendations"]
        self.assertEqual([(i["date"], i["lab_id"]) for i in cards], [(DAY, 2), (NEXT, 2)])
        self.assertFalse(any("sessions" in c for c in cards))
        self.assertEqual(len(r["planning"]["availability"]), 2)
        self.assertEqual(cards, self.state["recommendations"])
        bad = await self.ask("选19日的", [(EDIT, dict(candidate_id=cards[1]["candidate_id"]))])
        self.assertIsNone(bad["reservationDraft"])
        a = await self.click(r, 2)
        self.assertNotIn("items", a["reservationDraft"])
        self.assertEqual((await self.confirm(a))["reservation"]["date"], NEXT)

    async def test_bundle_submit_and_replay(self):
        r = await self.ask("两天都要房间和分析仪", [multi(resource_type="bundle", equipment_keyword="分析仪")])
        a = await self.click(r)
        self.assertEqual(len(a["reservationDraft"]["items"]), 4)
        with SessionLocal() as db:
            self.assertEqual(db.query(Reservation).count(), 3)
        data = await self.confirm(a)
        self.assertFalse(data["idempotent"])
        self.assertTrue(data["checkpointSynced"])
        rows = data["reservations"]
        self.assertEqual([(i["date"], i["equipmentId"]) for i in rows],
                         [(DAY, None), (DAY, 8), (NEXT, None), (NEXT, 8)])
        replay = await self.confirm(a)
        self.assertTrue(replay["idempotent"])
        self.assertEqual(replay["reservations"], rows)
        self.assertEqual(replay["receipt"], data["receipt"])
        for row in rows:
            self.assertIn(f"#{row['id']} ", data["receipt"])
        with SessionLocal() as db:
            self.assertEqual(db.query(Reservation).count(), 7)
            self.assertEqual(db.query(ReservationIdempotency).count(), 4)
            self.assertEqual(db.query(AiCheckpointOutbox).count(), 1)
        await self.ask("继续", [(PLAN, dict(replan=True, min_capacity=35))])
        self.assertFalse(self.state.get("recommendations"))

    async def test_failed_group_preserves_pending(self):
        r = await self.ask("两天都要", [multi(resource_type="bundle", equipment_keyword="分析仪")])
        a = await self.click(r)
        book(NEXT, eq=8)
        with self.assertRaisesRegex(BusinessException, NEXT):
            await self.confirm(a)
        with SessionLocal() as db:
            self.assertEqual(db.query(Reservation).count(), 4)
            self.assertEqual(db.query(ReservationIdempotency).count(), 0)
            self.assertEqual(db.query(AiCheckpointOutbox).count(), 0)
            self.assertEqual(db.get(AiMessage, a["messageId"]).draft_status, "pending")

    async def test_edit_group_then_dismiss(self):
        r = await self.ask("都约", [multi()])
        card = r["recommendations"][0]
        a = await self.ask("选第一组", [(EDIT, dict(candidate_id=card["candidate_id"]))])
        self.assertEqual(len(a["reservationDraft"]["items"]), 2)
        bad = await self.ask("晚1小时", [(EDIT, dict(shift_minutes=60))])
        self.assertIsNone(bad["reservationDraft"])
        b = await self.ask("都晚半小时", [(EDIT, dict(shift_minutes=30, remark="组会"))])
        self.assertTrue(all(i["start_time"] == "14:30" and i["remark"] == "组会"
                            for i in b["reservationDraft"]["items"]))
        with SessionLocal() as db:
            await ai_drafts.dismiss_draft(b["messageId"], db, self.user)
        with self.assertRaises(BusinessException):
            await self.confirm(b)

    async def test_partial_replan_and_recovery_from_empty(self):
        r = await self.ask("两天都要", [multi(preferred_start_time="14:15")])
        await self.ask("顺便问一下规则")
        b = await self.ask("改成50人", [(PLAN, dict(replan=True, min_capacity=50))])
        self.assertEqual(b["recommendations"], [])
        with self.assertRaises(BusinessException):
            await self.click(r)
        c = await self.ask("改成38人", [(PLAN, dict(replan=True, min_capacity=38))])
        self.assertNotEqual(c["planning"]["revision"], r["planning"]["revision"])
        self.assertEqual(c["planning"]["query"], {**r["planning"]["query"], "min_capacity": 38})
        self.assertEqual([i["lab_id"] for i in c["recommendations"]], [2])
        self.assertEqual(c["recommendations"][0]["start_time"], "14:15")
        with SessionLocal() as db:
            saved = _serialize_message(db.get(AiMessage, c["messageId"]))
            self.assertEqual(saved["planning"], c["planning"])
            self.assertEqual(saved["recommendations"], c["recommendations"])

    async def test_replan_after_selection_invalidates_old_draft(self):
        r = await self.ask("两天都约", [multi()])
        a = await self.click(r)
        new = await self.ask("只把第二天换到21日", [(PLAN, dict(replan=True, reservation_dates=[DAY, THIRD]))])
        self.assertEqual([i["date"] for i in new["recommendations"][0]["sessions"]], [DAY, THIRD])
        with self.assertRaises(BusinessException):
            await self.confirm(a)
        self.assertIsNone(self.state.get("active_draft"))

    async def test_only_second_day_changes(self):
        r = await self.ask("每天房间和分析仪都要", [multi(resource_type="bundle", equipment_keyword="分析仪")])
        a = await self.click(r)
        bad = await self.ask("第二天推迟1小时", [(EDIT, dict(edit_date=NEXT, shift_minutes=60))])
        self.assertIsNone(bad["reservationDraft"])
        self.assertEqual(self.state["active_draft"]["items"], a["reservationDraft"]["items"])
        changed = await self.ask("只把第二天改成14:30", [(EDIT, dict(edit_date=NEXT, start_time="14:30"))])
        items = changed["reservationDraft"]["items"]
        self.assertEqual(items[:2], a["reservationDraft"]["items"][:2])
        self.assertEqual([i["start_time"] for i in items[2:]], ["14:30", "14:30"])
        with self.assertRaises(BusinessException):
            await self.confirm(a)
        self.assertEqual(len((await self.confirm(changed))["reservations"]), 4)

    async def test_specific_day_before_selection(self):
        await self.ask("两天都要", [multi(day_starts={DAY: "14:10"})])
        r = await self.ask("第二天14:15", [(PLAN, dict(replan=True, day_starts={NEXT: "14:15"}))])
        self.assertEqual([s["start_time"] for s in r["recommendations"][0]["sessions"]], ["14:10", "14:15"])
        with self.assertRaises(BusinessException):
            solve(day_starts={NEXT: "15:00"})
        with self.assertRaises(BusinessException):
            solve(day_starts={THIRD: "14:00"})

    async def test_must_keep_common_start(self):
        r = await self.ask("两天同一时间", [multi(same_time=True)])
        a = await self.click(r)
        b = await self.ask("只改第二天", [(EDIT, dict(edit_date=NEXT, start_time="14:30"))])
        self.assertIsNone(b["reservationDraft"])
        self.assertEqual(self.state["active_draft"]["items"], a["reservationDraft"]["items"])

    async def test_sql_failure_rolls_back_prior_inserts(self):
        r = await self.ask("两天都要", [multi()])
        a = await self.click(r)
        def fail_second(mapper, connection, row):
            if row.date == NEXT:
                raise RuntimeError("injected write failure")
        event.listen(Reservation, "before_insert", fail_second)
        try:
            with self.assertRaisesRegex(RuntimeError, "injected"):
                await self.confirm(a)
        finally:
            event.remove(Reservation, "before_insert", fail_second)
        with SessionLocal() as db:
            self.assertEqual(db.query(Reservation).count(), 3)
            self.assertEqual(db.query(ReservationIdempotency).count(), 0)
            self.assertEqual(db.get(AiMessage, a["messageId"]).draft_status, "pending")
        self.assertEqual(len((await self.confirm(a))["reservations"]), 2)

    async def test_weekly_gpu_includes_this_group(self):
        with SessionLocal() as db:
            for day in (14, 15, 16):
                db.add(Reservation(user_id=1, lab_id=4, equipment_id=11, date=f"2026-12-{day}",
                                   start_time="10:00", end_time="14:00", status=1))
            db.commit()
        r = await self.ask("两天都用3小时4090", [multi(resource_type="equipment", equipment_keyword="4090",
                          duration_minutes=180, min_capacity=1, latest_end="18:00")])
        a = await self.click(r)
        self.assertIn(NEXT, a["reservationDraft"]["policy_notice"])
        with self.assertRaisesRegex(BusinessException, "16 小时"):
            await self.confirm(a)

    async def test_single_day_bundle_mcp(self):
        query = dict(resource_type="bundle", equipment_keyword="分析仪",
                     reservation_date=DAY, earliest_start="14:00", duration_minutes=60)
        tools = await mcp_server.mcp.list_tools()
        schema = next(t.inputSchema for t in tools if t.name == PLAN)
        self.assertIn("day_starts", schema["properties"])
        result = mcp_server.recommend_reservation_slots(**query)
        self.assertTrue(result["recommendations"][0]["bundle"])
        r = await self.ask("要房间和分析仪", [(PLAN, query)])
        a = await self.click(r)
        self.assertEqual(len((await self.confirm(a))["reservations"]), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
