"""Stage 4: Reservation full lifecycle management tests (isolated SQLite + MemorySaver)."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from test_agent_phase1 import (
    DAY,
    NEXT,
    IsolatedAgent,
    Lab,
    Reservation,
    SessionLocal,
    User,
    ai_drafts,
    BusinessException,
)
from app.ai.agent import _format_working_memory_context
from app.api import reservation as reservation_api
from app.common.exception import business_exception_handler
from app.models.ai_session import AiMessage
from app.models.equipment import Equipment
from app.models.reservation import CoordinationRequest
from app.schemas.reservation import CoordinationHandleRequest, ReservationReviewRequest
from app.services import reservation_lifecycle
from app.services.ai_session_service import _serialize_message
from app.services.reservation_service import ReservationConflict

MY_RES = "get_my_reservation"
ANALYZE = "analyze_my_reservations"
RESCHEDULE = "prepare_reschedule_reservation"
COORD = "prepare_coordination_request"
SEARCH_LABS = "search_open_labs"
DAY3 = "2026-12-21"
DAY4 = "2026-12-22"


def _add_res(
    *,
    user_id=1,
    lab_id=1,
    equipment_id=None,
    date=DAY,
    start_time="14:00",
    end_time="15:30",
    remark="实验",
    status=1,
    review_remark=None,
) -> int:
    with SessionLocal() as db:
        r = Reservation(
            user_id=user_id,
            lab_id=lab_id,
            equipment_id=equipment_id,
            date=date,
            start_time=start_time,
            end_time=end_time,
            remark=remark,
            status=status,
            review_remark=review_remark,
        )
        db.add(r)
        db.commit()
        return r.id


class PhaseFour(IsolatedAgent):
    def setUp(self):
        super().setUp()
        self.fixed_now = datetime(2026, 12, 16, 12, 0)
        self.enterContext(patch.object(reservation_lifecycle, "now_china", return_value=self.fixed_now))
        self.enterContext(patch.object(reservation_api, "now_china", return_value=self.fixed_now))
        # 清空基础夹具里自带的初始预约，保证第 4 阶段每条用例从干净预约表起步
        with SessionLocal() as db:
            db.query(Reservation).delete()
            db.commit()

    async def test_precise_query_filters_and_sorting(self):
        r1 = _add_res(user_id=1, lab_id=1, equipment_id=8, date=NEXT, start_time="10:00", end_time="11:30", status=0)
        r2 = _add_res(user_id=1, lab_id=2, equipment_id=None, date=DAY, start_time="14:00", end_time="15:30", status=1)
        _add_res(user_id=2, lab_id=1, equipment_id=8, date=NEXT, start_time="14:00", end_time="15:30", status=0)

        # 按设备关键词 + 状态筛选，严格隔离用户 2 的记录
        await self.ask(
            "查我待审核的分析仪预约",
            [(MY_RES, dict(status=0, equipment_keyword="分析仪"))],
            "已查询",
        )
        tool_msg = next(m for m in reversed(self.state["messages"]) if m.name == MY_RES)
        data = json.loads(tool_msg.content)
        self.assertEqual([item["id"] for item in data["list"]], [r1])
        self.assertEqual(data["list"][0]["equipment_status"], "正常")

        # 按日期升序筛选
        await self.ask(
            "按时间顺序看这两天的预约",
            [(MY_RES, dict(date_from=DAY, date_to=NEXT, sort="asc"))],
            "已整理",
        )
        tool_msg2 = next(m for m in reversed(self.state["messages"]) if m.name == MY_RES)
        data2 = json.loads(tool_msg2.content)
        self.assertEqual([item["id"] for item in data2["list"]], [r2, r1])

        # 按预约编号精准查询他人预约 -> 返回空
        other_id = _add_res(user_id=2, lab_id=2, date=DAY3, start_time="09:00", end_time="10:00", status=1)
        await self.ask(
            "查一下别人那条预约",
            [(MY_RES, dict(reservation_id=other_id))],
            "未查到",
        )
        tool_msg3 = next(m for m in reversed(self.state["messages"]) if m.name == MY_RES)
        self.assertEqual(json.loads(tool_msg3.content)["total"], 0)

    async def test_audit_progress_and_detail_analysis(self):
        # 1. 待审核 GPU 超时特殊申请
        gpu_res_id = _add_res(
            user_id=1,
            lab_id=4,
            equipment_id=11,
            date=DAY,
            start_time="09:00",
            end_time="14:00",
            remark="",
            status=0,
        )
        await self.ask(
            "我上次申请的4090为什么还没审核通过？",
            [(ANALYZE, dict(focus="detail", keyword="4090"))],
            "正在待审核",
        )
        tool_msg = next(m for m in reversed(self.state["messages"]) if m.name == ANALYZE)
        detail = json.loads(tool_msg.content)
        self.assertEqual(detail["reservation"]["id"], gpu_res_id)
        notes = " ".join(detail["audit_progress"]["notes"])
        self.assertIn("4 小时", notes)
        self.assertIn("备注为空", notes)

        # 2. 管理员拒绝并填写审核意见后，学生详情分析可见拒绝原因
        rej_id = _add_res(user_id=1, lab_id=1, date=DAY3, start_time="10:00", end_time="11:00", status=0)
        with SessionLocal() as db:
            admin = db.get(User, 2)
            reservation_api.review_reservation(
                rej_id,
                ReservationReviewRequest(status=2, review_remark="该时段有院级课程占用"),
                current_user=admin,
                db=db,
            )
        await self.ask(
            "看看那条被拒绝的预约原因",
            [(ANALYZE, dict(focus="detail", reservation_id=rej_id))],
            "已查看",
        )
        tool_msg2 = next(m for m in reversed(self.state["messages"]) if m.name == ANALYZE)
        detail2 = json.loads(tool_msg2.content)
        self.assertEqual(detail2["audit_progress"]["status"], 2)
        self.assertEqual(detail2["audit_progress"]["review_remark"], "该时段有院级课程占用")

    async def test_detail_ambiguous_keyword_returns_candidates(self):
        _add_res(user_id=1, lab_id=1, equipment_id=8, date=DAY, start_time="09:00", end_time="10:00", status=0)
        _add_res(user_id=1, lab_id=1, equipment_id=8, date=NEXT, start_time="09:00", end_time="10:00", status=1)
        await self.ask(
            "分析仪的预约进度怎么样",
            [(ANALYZE, dict(focus="detail", keyword="分析仪"))],
            "请明确哪一条",
        )
        tool_msg = next(m for m in reversed(self.state["messages"]) if m.name == ANALYZE)
        payload = json.loads(tool_msg.content)
        self.assertTrue(payload["ambiguous"])
        self.assertEqual(len(payload["matches"]), 2)

    async def test_personal_schedule_chronological_with_alerts(self):
        r_late = _add_res(user_id=1, lab_id=2, date=DAY3, start_time="15:00", end_time="17:00", status=0)
        r_early = _add_res(user_id=1, lab_id=1, date=DAY, start_time="10:00", end_time="11:30", status=1)
        _add_res(user_id=1, lab_id=2, date=DAY, start_time="11:00", end_time="12:30", status=1)

        await self.ask(
            "帮我按时间顺序整理未来一周的预约",
            [(ANALYZE, dict(focus="schedule", days=7))],
            "已整理日程",
        )
        tool_msg = next(m for m in reversed(self.state["messages"]) if m.name == ANALYZE)
        sched = json.loads(tool_msg.content)
        self.assertEqual(sched["total"], 3)
        self.assertEqual(sched["schedule"][0]["id"], r_early)
        self.assertEqual(sched["schedule"][-1]["id"], r_late)
        self.assertEqual(len(sched["conflicts"]), 1)
        self.assertEqual(sched["conflicts"][0]["overlap_window"], "11:00-11:30")

    async def test_self_conflict_detection_vs_same_lab_bundle(self):
        # 同实验室整间 + 同室设备 -> paired_bundles（正常组合，非冲突）
        _add_res(user_id=1, lab_id=1, equipment_id=None, date=DAY, start_time="14:00", end_time="15:30", status=1)
        _add_res(user_id=1, lab_id=1, equipment_id=8, date=DAY, start_time="14:00", end_time="15:30", status=1)
        # 不同实验室重叠 -> real conflict
        _add_res(user_id=1, lab_id=2, equipment_id=None, date=DAY, start_time="15:00", end_time="16:30", status=0)

        await self.ask(
            "帮我检查一下我的预约有没有时间冲突",
            [(ANALYZE, dict(focus="conflicts"))],
            "已检查",
        )
        tool_msg = next(m for m in reversed(self.state["messages"]) if m.name == ANALYZE)
        res = json.loads(tool_msg.content)
        self.assertEqual(len(res["paired_bundles"]), 1)
        self.assertEqual(res["conflict_count"], 2)  # lab2 重叠了 lab1 整间和 lab1 设备

    async def test_maintenance_impact_analysis_and_alternative_selection(self):
        with SessionLocal() as db:
            db.add(Equipment(id=21, lab_id=2, name="分析仪2", quantity=1, status=1))
            db.commit()
        orig_id = _add_res(
            user_id=1,
            lab_id=1,
            equipment_id=8,
            date=DAY,
            start_time="14:00",
            end_time="15:30",
            remark="样品测试",
            status=1,
        )
        # 设备 8 进入维修
        with SessionLocal() as db:
            db.get(Equipment, 8).status = 0
            db.commit()

        reply = await self.ask(
            "听说分析仪在维修，看看我的预约受影响没，有的话找替代方案",
            [(ANALYZE, dict(focus="impacts", keyword="分析仪", include_alternatives=True))],
            "发现受影响预约并给出备选方案",
        )
        self.assertEqual(len(reply["recommendations"]), 1)
        card = reply["recommendations"][0]
        self.assertEqual(card["equipment_id"], 21)
        self.assertEqual(card["reschedule_from"]["reservation_id"], orig_id)

        # 点选替代方案 -> 生成安全改期草稿（此时原预约尚未取消）
        draft_resp = await self.click(reply, 1)
        self.assertEqual(draft_resp["reservationDraft"]["reschedule_from"]["reservation_id"], orig_id)
        with SessionLocal() as db:
            self.assertEqual(db.get(Reservation, orig_id).status, 1)

        # 确认改期 -> 同一事务创建新预约并取消受影响的原预约
        confirmed = await self.confirm(draft_resp)
        self.assertEqual(confirmed["cancelledOriginalId"], orig_id)
        new_id = confirmed["reservation"]["id"]
        with SessionLocal() as db:
            self.assertEqual(db.get(Reservation, orig_id).status, 3)
            new_row = db.get(Reservation, new_id)
            self.assertEqual(new_row.equipment_id, 21)
            self.assertEqual(new_row.rescheduled_from_id, orig_id)
            self.assertEqual(new_row.status, 0)

    async def test_lab_closed_and_hours_changed_impact(self):
        res_closed = _add_res(user_id=1, lab_id=2, date=DAY, start_time="14:00", end_time="15:00", status=1)
        res_hours = _add_res(user_id=1, lab_id=1, date=NEXT, start_time="17:00", end_time="18:00", status=1)
        with SessionLocal() as db:
            db.get(Lab, 2).status = 0
            db.get(Lab, 1).close_time = "17:30"
            db.commit()

        await self.ask(
            "检查我预约的实验室有没有关闭或时间变动",
            [(ANALYZE, dict(focus="impacts", include_alternatives=False))],
            "已检查",
        )
        tool_msg = next(m for m in reversed(self.state["messages"]) if m.name == ANALYZE)
        data = json.loads(tool_msg.content)
        self.assertEqual(data["affected_count"], 2)
        codes_by_id = {
            item["reservation"]["id"]: [i["code"] for i in item["issues"]]
            for item in data["affected_reservations"]
        }
        self.assertIn("lab_closed", codes_by_id[res_closed])
        self.assertIn("hours_changed", codes_by_id[res_hours])

    async def test_atomic_reschedule_direct_draft_and_idempotency(self):
        orig_id = _add_res(
            user_id=1,
            lab_id=1,
            date=DAY,
            start_time="14:00",
            end_time="15:30",
            remark="小组例会",
            status=1,
        )
        draft = await self.ask(
            "把那条预约改到明天下午14:00",
            [(RESCHEDULE, dict(reservation_id=orig_id, target_date=NEXT, start_time="14:00"))],
            "已整理安全改期资料，请确认",
        )
        rd = draft["reservationDraft"]
        self.assertEqual((rd["date"], rd["start_time"], rd["end_time"]), (NEXT, "14:00", "15:30"))
        self.assertEqual(rd["remark"], "小组例会")
        self.assertEqual(rd["reschedule_from"]["reservation_id"], orig_id)
        # 确认前原单完好无损
        with SessionLocal() as db:
            self.assertEqual(db.get(Reservation, orig_id).status, 1)

        first_confirm = await self.confirm(draft)
        self.assertFalse(first_confirm["idempotent"])
        self.assertEqual(first_confirm["cancelledOriginalId"], orig_id)
        self.assertIn("改期申请已提交", first_confirm["receipt"])
        second_confirm = await self.confirm(draft)
        self.assertTrue(second_confirm["idempotent"])
        self.assertEqual(second_confirm["reservation"]["id"], first_confirm["reservation"]["id"])

    async def test_reschedule_same_resource_overlapping_own_slot(self):
        orig_id = _add_res(
            user_id=1,
            lab_id=1,
            date=DAY,
            start_time="14:00",
            end_time="16:00",
            remark="自占测试",
            status=1,
        )
        # 往后推迟半小时：14:30-16:30 与自身原时段 14:00-16:00 重叠，必须不被自己挡住
        draft = await self.ask(
            "把今天研讨室1改到14:30到16:30",
            [(RESCHEDULE, dict(reservation_id=orig_id, target_date=DAY, start_time="14:30", end_time="16:30"))],
            "已整理改期资料",
        )
        self.assertIsNotNone(draft["reservationDraft"])
        res = await self.confirm(draft)
        self.assertEqual((res["reservation"]["startTime"], res["reservation"]["endTime"]), ("14:30", "16:30"))
        with SessionLocal() as db:
            self.assertEqual(db.get(Reservation, orig_id).status, 3)

    async def test_reschedule_keep_original_option(self):
        orig_id = _add_res(user_id=1, lab_id=1, date=DAY, start_time="14:00", end_time="15:30", status=1)
        draft = await self.ask(
            "保留原来的，再帮我照原条件新约明天14:00",
            [(RESCHEDULE, dict(reservation_id=orig_id, target_date=NEXT, start_time="14:00", cancel_original=False))],
            "已整理新申请草稿，保留原预约",
        )
        confirmed = await self.confirm(draft)
        self.assertIsNone(confirmed["cancelledOriginalId"])
        with SessionLocal() as db:
            self.assertEqual(db.get(Reservation, orig_id).status, 1)
            self.assertEqual(db.get(Reservation, confirmed["reservation"]["id"]).rescheduled_from_id, orig_id)

    async def test_reschedule_confirm_conflict_preserves_original_and_recovers(self):
        orig_id = _add_res(user_id=1, lab_id=1, date=DAY, start_time="14:00", end_time="15:30", status=1)
        draft = await self.ask(
            "改到明天14:00",
            [(RESCHEDULE, dict(reservation_id=orig_id, target_date=NEXT, start_time="14:00"))],
            "请确认改期",
        )
        # 确认瞬间，别人抢占了明天 14:00-15:30 的研讨室 1
        _add_res(user_id=2, lab_id=1, date=NEXT, start_time="14:00", end_time="15:30", status=1)

        with self.assertRaises(ReservationConflict) as caught:
            await self.confirm(draft)
        resp = await business_exception_handler(None, caught.exception)
        body = json.loads(resp.body)
        self.assertEqual(body["data"]["reason"], "slot_taken")
        # 核心安全保障：新单失败后，原预约绝不能被取消！
        with SessionLocal() as db:
            self.assertEqual(db.get(Reservation, orig_id).status, 1)

        recovery_msg = body["data"]["recoveryMessage"]
        self.assertTrue(recovery_msg["recommendations"])
        self.assertEqual(recovery_msg["recommendations"][0]["reschedule_from"]["reservation_id"], orig_id)

        # 选择恢复备选 -> 再次确认 -> 成功完成原子改期
        new_draft = await self.click(dict(recovery_msg, messageId=recovery_msg["id"]), 1)
        confirmed = await self.confirm(new_draft)
        self.assertEqual(confirmed["cancelledOriginalId"], orig_id)
        with SessionLocal() as db:
            self.assertEqual(db.get(Reservation, orig_id).status, 3)

    async def test_reschedule_search_alternatives_and_resource_swap(self):
        orig_id = _add_res(user_id=1, lab_id=1, date=DAY, start_time="14:00", end_time="15:30", status=1)
        # 明天研讨室 1 下午被占满，自动搜索替代时间/替代实验室
        _add_res(user_id=2, lab_id=1, date=NEXT, start_time="14:00", end_time="16:00", status=1)
        reply = await self.ask(
            "周三有事，帮我把原来的预约改到明天下午，其他尽量不变",
            [(RESCHEDULE, dict(reservation_id=orig_id, target_date=NEXT, earliest_start="14:00", latest_end="16:00"))],
            "为你找到以下改期备选方案",
        )
        self.assertTrue(reply["recommendations"])
        best = reply["recommendations"][0]
        self.assertEqual(best["date"], NEXT)
        self.assertEqual(best["lab_id"], 2)
        self.assertEqual(best["reschedule_from"]["reservation_id"], orig_id)
        self.assertTrue(best["changes"])

    async def test_reschedule_rejects_other_user_or_cancelled_booking(self):
        other_id = _add_res(user_id=2, lab_id=1, date=DAY, start_time="10:00", end_time="11:00", status=1)
        cancelled_id = _add_res(user_id=1, lab_id=1, date=DAY, start_time="10:00", end_time="11:00", status=3)

        r1 = await self.ask(
            "改别人的预约",
            [(RESCHEDULE, dict(reservation_id=other_id, target_date=NEXT, start_time="10:00"))],
            "无权操作",
        )
        self.assertIsNone(r1["reservationDraft"])
        t1 = next(m for m in reversed(self.state["messages"]) if m.name == RESCHEDULE)
        self.assertIn("未找到属于当前用户", t1.content)

        r2 = await self.ask(
            "改已取消的预约",
            [(RESCHEDULE, dict(reservation_id=cancelled_id, target_date=NEXT, start_time="10:00"))],
            "无法改期",
        )
        self.assertIsNone(r2["reservationDraft"])
        t2 = next(m for m in reversed(self.state["messages"]) if m.name == RESCHEDULE)
        self.assertIn("已取消", t2.content)

    async def test_reschedule_verified_id_guard_for_explicit_new_ids(self):
        orig_id = _add_res(user_id=1, lab_id=1, date=DAY, start_time="10:00", end_time="11:00", status=1)
        # 未查 search_open_labs 直接猜测 new_lab_id=2 -> 被确定性 ID 护栏拦截
        r1 = await self.ask(
            "换到研讨室2",
            [(RESCHEDULE, dict(reservation_id=orig_id, target_date=DAY, start_time="10:00", new_lab_id=2))],
            "需先核实实验室",
        )
        self.assertIsNone(r1["reservationDraft"])
        t1 = next(m for m in reversed(self.state["messages"]) if m.name == RESCHEDULE)
        self.assertEqual(t1.status, "error")
        self.assertIn("new_lab_id 尚未通过本轮查询核实", t1.content)

        # 本轮先查 search_open_labs 再传 new_lab_id=2 -> 通过
        r2 = await self.ask(
            "换到研讨室2",
            [
                (SEARCH_LABS, dict(keyword="研讨室2")),
                (RESCHEDULE, dict(reservation_id=orig_id, target_date=DAY, start_time="10:00", new_lab_id=2)),
            ],
            "已整理换房改期草稿",
        )
        self.assertEqual(r2["reservationDraft"]["lab_id"], 2)

    async def test_coordination_request_draft_confirm_and_admin_handle(self):
        orig_id = _add_res(user_id=1, lab_id=1, equipment_id=8, date=DAY, start_time="14:00", end_time="15:30", status=1)
        other_id = _add_res(user_id=2, lab_id=1, equipment_id=8, date=NEXT, start_time="14:00", end_time="15:30", status=1)

        # 关联他人预约被拒绝
        bad = await self.ask(
            "帮别人提协调申请",
            [(COORD, dict(request_type="equipment_swap", reservation_id=other_id, reason="机器故障"))],
            "不能操作他人预约",
        )
        self.assertIsNone(bad["coordinationDraft"])

        # 正常发起本人设备故障换机协调草稿 -> DB 尚未新增记录
        draft = await self.ask(
            "我的分析仪坏了，帮我向管理员提交换机协调申请",
            [(COORD, dict(
                request_type="equipment_swap",
                reservation_id=orig_id,
                reason="已批准预约的分析仪进入维修状态",
                desired_change="希望协调同类型分析仪",
            ))],
            "已整理协调申请草稿，请确认提交",
        )
        self.assertIsNotNone(draft["coordinationDraft"])
        with SessionLocal() as db:
            self.assertEqual(db.query(CoordinationRequest).count(), 0)
            msg_row = db.get(AiMessage, draft["messageId"])
            self.assertEqual(_serialize_message(msg_row)["coordinationDraft"]["reservation_id"], orig_id)

        # 用户点击确认提交 -> 落库 + 权威回执 + 幂等
        confirmed = await self.confirm(draft)
        self.assertFalse(confirmed["idempotent"])
        self.assertIn("不代表已完成换机", confirmed["receipt"])
        coord_id = confirmed["coordinationRequest"]["id"]
        self.assertEqual(confirmed["coordinationRequest"]["status"], 0)
        again = await self.confirm(draft)
        self.assertTrue(again["idempotent"])
        self.assertEqual(again["coordinationRequest"]["id"], coord_id)

        # 管理员处理协调申请后，学生查询协调进度能看到回复
        with SessionLocal() as db:
            admin = db.get(User, 2)
            reservation_api.handle_coordination_request(
                coord_id,
                CoordinationHandleRequest(status=1, admin_reply="已为您安排研讨室2的分析仪2"),
                current_user=admin,
                db=db,
            )
        await self.ask(
            "查一下我刚才提交的协调申请进展",
            [(ANALYZE, dict(focus="coordination"))],
            "已查询",
        )
        t_coord = next(m for m in reversed(self.state["messages"]) if m.name == ANALYZE)
        coord_list = json.loads(t_coord.content)["list"]
        self.assertEqual(coord_list[0]["status"], 1)
        self.assertIn("分析仪2", coord_list[0]["admin_reply"])

    async def test_cross_turn_coreference_working_memory(self):
        res_id = _add_res(user_id=1, lab_id=4, equipment_id=11, date=DAY, start_time="14:00", end_time="16:00", status=0)
        await self.ask(
            "查一下我的4090预约",
            [(ANALYZE, dict(focus="detail", keyword="4090"))],
            "已查到",
        )
        # 工作记忆已自动缓存最近讨论的预约编号，并注入到下一轮系统上下文中
        recent = self.state.get("recent_reservations") or []
        self.assertTrue(any(r["id"] == res_id for r in recent))
        wm_ctx = _format_working_memory_context(self.state)
        self.assertIn(f"预约#{res_id}", wm_ctx)

        # 下一轮中直接沿用工作记忆里的预约编号改期
        draft = await self.ask(
            "把刚才那条改到明天下午14:00",
            [(RESCHEDULE, dict(reservation_id=res_id, target_date=NEXT, start_time="14:00"))],
            "已整理改期草稿",
        )
        self.assertEqual(draft["reservationDraft"]["reschedule_from"]["reservation_id"], res_id)

    async def test_response_guard_blocks_false_reschedule_and_coordination_claims(self):
        orig_id = _add_res(user_id=1, lab_id=1, date=DAY, start_time="14:00", end_time="15:30", status=1)
        r1 = await self.ask(
            "帮我改到明天14:00",
            [(RESCHEDULE, dict(reservation_id=orig_id, target_date=NEXT, start_time="14:00"))],
            "已为你改期成功，原预约已取消！",
        )
        self.assertIn("尚未取消原预约或提交新申请", r1["content"])
        self.assertIn("确认改期并提交", r1["content"])

        r2 = await self.ask(
            "帮我提换机协调申请",
            [(COORD, dict(request_type="equipment_swap", reservation_id=orig_id, reason="故障"))],
            "已完成换机，协调申请已提交成功！",
        )
        self.assertIn("尚未提交", r2["content"])
        self.assertIn("确认提交协调申请", r2["content"])

    async def test_reservation_history_analytics(self):
        past1 = (self.fixed_now.date() - timedelta(days=10)).isoformat()
        past2 = (self.fixed_now.date() - timedelta(days=5)).isoformat()
        past3 = (self.fixed_now.date() - timedelta(days=2)).isoformat()
        _add_res(user_id=1, lab_id=1, equipment_id=8, date=past1, start_time="14:00", end_time="16:00", status=1)
        _add_res(user_id=1, lab_id=1, equipment_id=8, date=past2, start_time="14:30", end_time="16:30", status=1)
        _add_res(user_id=1, lab_id=2, equipment_id=None, date=past3, start_time="09:00", end_time="10:00", status=3)

        await self.ask(
            "帮我分析一下我最近的历史预约习惯",
            [(ANALYZE, dict(focus="history", days=30))],
            "已统计",
        )
        t_hist = next(m for m in reversed(self.state["messages"]) if m.name == ANALYZE)
        hist = json.loads(t_hist.content)
        self.assertEqual(hist["total"], 3)
        self.assertEqual(hist["by_status"]["approved"], 2)
        self.assertEqual(hist["by_status"]["cancelled"], 1)
        self.assertEqual(hist["top_labs"][0]["name"], "研讨室1")
        self.assertEqual(hist["top_equipment"][0]["name"], "分析仪")
        self.assertEqual(hist["preferred_periods"][0]["period"], "下午(12:00-18:00)")
        self.assertEqual(hist["total_hours"], 5.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
