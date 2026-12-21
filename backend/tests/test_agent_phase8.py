"""Stage 8: Background task & Transactional Outbox reliability tests.

Covers:
1. Event-driven precision + polling fallback for catch-all review_watch (zero omission).
2. True Transactional Outbox atomicity across reservation/lab/equipment/ai_drafts mutations.
3. Failed event exponential backoff retry, savepoint rollback isolation, and dead_letter terminal state.
4. Continuous slot_watch set-difference deduplication, cooldown flapping protection, and >3-lab visibility.
5. Idempotent schema migration for legacy proactive_event_logs tables.
"""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from sqlalchemy import create_engine, inspect, text

from test_agent_phase1 import (
    DAY,
    NEXT,
    IsolatedAgent,
    Lab,
    Reservation,
    SessionLocal,
    User,
    BusinessException,
)
from app.api import (
    ai_drafts,
    equipment as equipment_api,
    lab as lab_api,
    reservation as reservation_api,
)
from app.models.ai_session import AiMessage, AiSession, ensure_ai_schema_columns
from app.models.equipment import Equipment
from app.models.proactive_task import (
    AgentWatchTask,
    ProactiveEventLog,
    UserNotification,
)
from app.schemas.equipment import EquipmentUpdateRequest
from app.schemas.lab import LabUpdateRequest
from app.schemas.reservation import ReservationReviewRequest
from app.services import (
    proactive_service,
    reservation_lifecycle,
    reservation_planner,
    reservation_service,
)


def _add_res(
    *,
    user_id=1,
    lab_id=1,
    equipment_id=None,
    date=DAY,
    start_time="14:00",
    end_time="16:00",
    remark="实验",
    status=1,
    reviewed_at=None,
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
            reviewed_at=reviewed_at,
        )
        db.add(r)
        db.commit()
        return r.id


class PhaseEight(IsolatedAgent):
    def setUp(self):
        super().setUp()
        self.fixed_now = datetime(2026, 12, 16, 12, 0, 0)
        self._clock_patches: list = []
        self._set_clock(self.fixed_now)
        with SessionLocal() as db:
            db.query(Reservation).delete()
            db.query(UserNotification).delete()
            db.query(AgentWatchTask).delete()
            db.query(ProactiveEventLog).delete()
            db.commit()

    def _set_clock(self, dt: datetime):
        for p in self._clock_patches:
            p.stop()
        self._clock_patches.clear()
        for mod in (
            reservation_service,
            reservation_planner,
            reservation_lifecycle,
            proactive_service,
            reservation_api,
            ai_drafts,
        ):
            p = patch.object(mod, "now_china", return_value=dt)
            p.start()
            self._clock_patches.append(p)
        self.addCleanup(self._stop_clocks)

    def _stop_clocks(self):
        for p in self._clock_patches:
            p.stop()
        self._clock_patches.clear()

    # ------------------------------------------------------------------
    # 1. 审核通知精准事件驱动 + 定时扫描兜底（问题五）
    # ------------------------------------------------------------------

    async def test_review_watch_all_catches_new_reservation_reviewed_between_polls_via_event(self):
        # 12:00:00 创建“监控全部预约审核”的任务并完成首次巡检（此时无待审核预约）
        with SessionLocal() as db:
            task = proactive_service.create_watch_task(
                db, 1, task_type="review_watch", reservation_id=None
            )
            stats0 = proactive_service.process_due_tasks(db, now_dt=self.fixed_now)
            self.assertEqual(stats0["triggered"], 0)

        # 12:00:05 用户提交新预约
        self._set_clock(self.fixed_now + timedelta(seconds=5))
        new_res_id = _add_res(user_id=1, lab_id=1, date=DAY, start_time="14:00", end_time="16:00", status=0)

        # 12:00:15 管理员审核通过（在两次轮询间隙完成）
        self._set_clock(self.fixed_now + timedelta(seconds=15))
        with SessionLocal() as db:
            admin = db.get(User, 2)
            reservation_api.review_reservation(
                new_res_id, ReservationReviewRequest(status=1, review_remark="同意使用"), current_user=admin, db=db
            )

        # 立刻收到 1 条审核通过通知，事件状态为 processed
        with SessionLocal() as db:
            notifs = db.query(UserNotification).filter_by(user_id=1, event_type="review_result").all()
            self.assertEqual(len(notifs), 1)
            self.assertIn(f"#{new_res_id}", notifs[0].content)
            self.assertIn("已通过", notifs[0].content)
            self.assertIn("同意使用", notifs[0].content)
            self.assertEqual(notifs[0].task_id, task["id"])
            ev = db.query(ProactiveEventLog).filter_by(event_type="reservation_reviewed").first()
            self.assertIsNotNone(ev)
            self.assertEqual(ev.status, "processed")

        # 12:00:30 下一次定时巡检不重复发通知
        with SessionLocal() as db:
            stats_next = proactive_service.process_due_tasks(db, now_dt=self.fixed_now + timedelta(seconds=30))
            self.assertEqual(stats_next["triggered"], 0)
            self.assertEqual(db.query(UserNotification).filter_by(user_id=1).count(), 1)

    async def test_review_watch_all_polling_fallback_catches_missed_event_without_spamming_old_records(self):
        # 监控创建之前已有一条历史审核通过的预约 #old
        old_res_id = _add_res(
            user_id=1, lab_id=1, date=DAY, start_time="09:00", end_time="10:00",
            status=1, reviewed_at=self.fixed_now - timedelta(hours=1),
        )
        with SessionLocal() as db:
            proactive_service.create_watch_task(db, 1, task_type="review_watch", reservation_id=None)

        # 新建预约并直接改库模拟极端情况下事件缺失，仅靠定时巡检兜底
        new_res_id = _add_res(user_id=1, lab_id=2, date=DAY, start_time="14:00", end_time="16:00", status=0)
        with SessionLocal() as db:
            r = db.get(Reservation, new_res_id)
            r.status = 1
            r.reviewed_at = self.fixed_now + timedelta(seconds=10)
            db.commit()

        with SessionLocal() as db:
            stats = proactive_service.process_due_tasks(db, now_dt=self.fixed_now + timedelta(seconds=30))
            self.assertEqual(stats["triggered"], 1)
            notifs = db.query(UserNotification).filter_by(user_id=1, event_type="review_result").all()
            self.assertEqual(len(notifs), 1)
            self.assertIn(f"#{new_res_id}", notifs[0].content)
            self.assertNotIn(f"#{old_res_id}", notifs[0].content)

    async def test_review_watch_out_of_order_reviews_notify_all_without_omission(self):
        with SessionLocal() as db:
            proactive_service.create_watch_task(db, 1, task_type="review_watch", reservation_id=None)

        res_a = _add_res(user_id=1, lab_id=1, date=DAY, start_time="10:00", end_time="11:00", status=0)
        res_b = _add_res(user_id=1, lab_id=2, date=DAY, start_time="14:00", end_time="15:00", status=0)

        # 乱序：先审核后提交的 res_b，再审核先提交的 res_a
        with SessionLocal() as db:
            admin = db.get(User, 2)
            reservation_api.review_reservation(res_b, ReservationReviewRequest(status=1), current_user=admin, db=db)
            reservation_api.review_reservation(
                res_a, ReservationReviewRequest(status=2, review_remark="时段调整"), current_user=admin, db=db
            )

        with SessionLocal() as db:
            notifs = db.query(UserNotification).filter_by(user_id=1, event_type="review_result").all()
            self.assertEqual(len(notifs), 2)
            joined = "\n".join(n.content for n in notifs)
            self.assertIn(f"#{res_a}", joined)
            self.assertIn(f"#{res_b}", joined)

    async def test_review_watch_reject_notifies_owner_and_wakes_waitlist_in_single_outbox_event(self):
        with SessionLocal() as db:
            proactive_service.create_watch_task(db, 1, task_type="review_watch", reservation_id=None)

        # 用户 1 在创建监控后新建预约占满研讨室 2，用户 2 候补该时段
        res_id = _add_res(user_id=1, lab_id=2, date=NEXT, start_time="14:00", end_time="16:00", status=0)
        with SessionLocal() as db:
            proactive_service.create_watch_task(
                db, 2, task_type="slot_watch", resource_type="lab", lab_keyword="研讨室2",
                reservation_date=NEXT, earliest_start="14:00", latest_end="16:00", duration_minutes=120,
            )

        with SessionLocal() as db:
            admin = db.get(User, 2)
            reservation_api.review_reservation(
                res_id, ReservationReviewRequest(status=2, review_remark="临时维护"), current_user=admin, db=db
            )

        with SessionLocal() as db:
            u1_notifs = db.query(UserNotification).filter_by(user_id=1, event_type="review_result").all()
            u2_notifs = db.query(UserNotification).filter_by(user_id=2, event_type="slot_available").all()
            self.assertEqual(len(u1_notifs), 1)
            self.assertIn("已拒绝", u1_notifs[0].content)
            self.assertEqual(len(u2_notifs), 1)
            self.assertIn("研讨室2", u2_notifs[0].content)

    # ------------------------------------------------------------------
    # 2. Transactional Outbox 原子性 + 失败指数退避重试 + 死信（问题六）
    # ------------------------------------------------------------------

    async def test_transactional_outbox_atomic_commit_survives_immediate_dispatch_crash(self):
        # 模拟业务提交成功后、即时事件消费前进程崩溃（process_outbox_event_isolated 未执行）
        holder_res = _add_res(user_id=2, lab_id=1, date=DAY, start_time="14:00", end_time="16:00", status=1)
        with SessionLocal() as db:
            proactive_service.create_watch_task(
                db, 1, task_type="slot_watch", resource_type="lab", lab_keyword="研讨室1",
                reservation_date=DAY, earliest_start="14:00", latest_end="16:00", duration_minutes=120,
            )

        with patch.object(reservation_api, "process_outbox_event_isolated", side_effect=lambda eid: None):
            with SessionLocal() as db:
                user2 = db.get(User, 2)
                reservation_api.cancel_reservation(holder_res, current_user=user2, db=db)

        # Outbox 事件已与取消操作在同一个事务中原子落库为 pending
        with SessionLocal() as db:
            ev = db.query(ProactiveEventLog).filter_by(event_type="reservation_released").first()
            self.assertIsNotNone(ev)
            self.assertEqual(ev.status, "pending")
            self.assertEqual(db.query(UserNotification).count(), 0)

        # 模拟服务重启后后台调度器扫描并完成补发
        with SessionLocal() as db:
            stats = proactive_service.process_due_tasks(db, now_dt=self.fixed_now + timedelta(seconds=10))
            self.assertEqual(stats["eventsProcessed"], 1)
            self.assertEqual(db.query(ProactiveEventLog).first().status, "processed")
            self.assertEqual(db.query(UserNotification).filter_by(user_id=1, event_type="slot_available").count(), 1)

    async def test_transactional_outbox_rollback_leaves_no_ghost_event(self):
        # 制造设备更新唯一键/重名冲突触发回滚，确认不会遗留脏 Outbox 事件
        with SessionLocal() as db:
            db.add(Equipment(id=40, lab_id=1, name="重名测试仪", quantity=1, status=1))
            db.add(Equipment(id=41, lab_id=1, name="原名测试仪", quantity=1, status=1))
            db.commit()

        # 强制 commit 阶段抛错验证回滚原子性
        with SessionLocal() as db:
            admin = db.get(User, 2)
            with self.assertRaises(BusinessException):
                equipment_api.update_equipment(
                    41,
                    EquipmentUpdateRequest(name="重名测试仪", status=0),
                    current_user=admin,
                    db=db,
                )

        with SessionLocal() as db:
            self.assertEqual(db.query(ProactiveEventLog).count(), 0)
            self.assertEqual(db.get(Equipment, 41).status, 1)

    async def test_ai_draft_cancel_writes_outbox_in_same_transaction(self):
        # 用户 1 通过 AI 草稿取消预约，即时消费被模拟中断 -> Outbox 仍留存并由调度器补发给用户 2
        res_id = _add_res(user_id=1, lab_id=1, date=DAY, start_time="14:00", end_time="16:00", status=1)
        with SessionLocal() as db:
            proactive_service.create_watch_task(
                db, 2, task_type="slot_watch", resource_type="lab", lab_keyword="研讨室1",
                reservation_date=DAY, earliest_start="14:00", latest_end="16:00", duration_minutes=120,
            )
            sess = AiSession(user_id=1, title="取消测试", thread_id="p8_cancel_outbox")
            db.add(sess)
            db.flush()
            msg = AiMessage(
                session_id=sess.id,
                role="assistant",
                content="请确认取消",
                draft_status="pending",
                cancellation_draft_json=json.dumps(
                    {
                        "reservation_id": res_id,
                        "lab_name": "研讨室1",
                        "date": DAY,
                        "start_time": "14:00",
                        "end_time": "16:00",
                    },
                    ensure_ascii=False,
                ),
            )
            db.add(msg)
            db.commit()
            msg_id = msg.id

        with (
            patch.object(ai_drafts, "process_outbox_event_isolated", side_effect=lambda eid: None),
            patch.object(ai_drafts, "sync_pending_outbox_for_session", return_value={"synced": 1, "pending": 0}),
        ):
            with SessionLocal() as db:
                u1 = db.get(User, 1)
                await ai_drafts.confirm_draft(msg_id, db=db, current_user=u1)

        with SessionLocal() as db:
            ev = db.query(ProactiveEventLog).filter_by(event_type="reservation_released").first()
            self.assertIsNotNone(ev)
            self.assertEqual(ev.status, "pending")
            stats = proactive_service.process_due_tasks(db, now_dt=self.fixed_now + timedelta(seconds=5))
            self.assertEqual(stats["eventsProcessed"], 1)
            self.assertEqual(db.query(UserNotification).filter_by(user_id=2, event_type="slot_available").count(), 1)

    async def test_failed_event_exponential_backoff_and_auto_compensation_recovery(self):
        # 复现问题六：首次消费失败进入 failed + next_retry_at，退避期内不提前重试，到期后自动补偿成功
        res_id = _add_res(user_id=1, lab_id=1, date=DAY, start_time="14:00", end_time="16:00", status=0)
        with SessionLocal() as db:
            proactive_service.create_watch_task(db, 1, task_type="review_watch", reservation_id=res_id)

        with patch.object(proactive_service, "_handle_domain_event", side_effect=RuntimeError("transient outage")):
            with SessionLocal() as db:
                admin = db.get(User, 2)
                reservation_api.review_reservation(res_id, ReservationReviewRequest(status=1), current_user=admin, db=db)

        # 业务主提交成功，但事件标记 failed 且记录了重试次数与 30s 后重试时间
        with SessionLocal() as db:
            self.assertEqual(db.get(Reservation, res_id).status, 1)
            ev = db.query(ProactiveEventLog).first()
            self.assertEqual(ev.status, "failed")
            self.assertEqual(ev.retry_count, 1)
            self.assertEqual(ev.next_retry_at, self.fixed_now + timedelta(seconds=30))
            self.assertIn("transient outage", ev.error_message)
            self.assertEqual(db.query(UserNotification).count(), 0)

        # 10 秒后尚在退避期内 -> 不提前重试
        with SessionLocal() as db:
            early = proactive_service.process_due_tasks(db, now_dt=self.fixed_now + timedelta(seconds=10))
            self.assertEqual(early["eventsProcessed"], 0)
            self.assertEqual(db.query(ProactiveEventLog).first().status, "failed")

        # 31 秒后故障恢复 -> 自动补偿消费成功并补发通知
        with SessionLocal() as db:
            recovered = proactive_service.process_due_tasks(db, now_dt=self.fixed_now + timedelta(seconds=31))
            self.assertEqual(recovered["eventsProcessed"], 1)
            self.assertEqual(recovered["eventsRetried"], 1)
            ev = db.query(ProactiveEventLog).first()
            self.assertEqual(ev.status, "processed")
            self.assertIsNone(ev.error_message)
            self.assertIsNone(ev.next_retry_at)
            self.assertEqual(db.query(UserNotification).filter_by(user_id=1, event_type="review_result").count(), 1)

    async def test_failed_event_reaches_max_retries_and_transitions_to_dead_letter(self):
        with SessionLocal() as db:
            ev = proactive_service.enqueue_domain_event(
                db, "reservation_released", {"date": DAY}, max_retries=3
            )
            db.commit()
            ev_id = ev.id

        with patch.object(proactive_service, "_handle_domain_event", side_effect=RuntimeError("permanent bug")):
            # 第 1 次失败：30s 退避
            with SessionLocal() as db:
                s1 = proactive_service.process_due_tasks(db, now_dt=self.fixed_now)
                self.assertEqual(s1["eventsFailed"], 1)
                row = db.get(ProactiveEventLog, ev_id)
                self.assertEqual(row.status, "failed")
                self.assertEqual(row.retry_count, 1)
                self.assertEqual(row.next_retry_at, self.fixed_now + timedelta(seconds=30))

            # 第 2 次失败：60s 退避
            t2 = self.fixed_now + timedelta(seconds=31)
            with SessionLocal() as db:
                s2 = proactive_service.process_due_tasks(db, now_dt=t2)
                self.assertEqual(s2["eventsFailed"], 1)
                row = db.get(ProactiveEventLog, ev_id)
                self.assertEqual(row.status, "failed")
                self.assertEqual(row.retry_count, 2)
                self.assertEqual(row.next_retry_at, t2 + timedelta(seconds=60))

            # 第 3 次达到 max_retries=3 -> 转入 dead_letter，不再自动重试
            t3 = t2 + timedelta(seconds=61)
            with SessionLocal() as db:
                s3 = proactive_service.process_due_tasks(db, now_dt=t3)
                self.assertEqual(s3["eventsDeadLetter"], 1)
                row = db.get(ProactiveEventLog, ev_id)
                self.assertEqual(row.status, "dead_letter")
                self.assertEqual(row.retry_count, 3)
                self.assertIsNone(row.next_retry_at)

            # 后续调度不再消费死信事件
            t4 = t3 + timedelta(hours=2)
            with SessionLocal() as db:
                s4 = proactive_service.process_due_tasks(db, now_dt=t4)
                self.assertEqual(s4["eventsProcessed"], 0)
                self.assertEqual(s4["eventsFailed"], 0)
                self.assertEqual(s4["eventsDeadLetter"], 0)
                self.assertEqual(db.get(ProactiveEventLog, ev_id).retry_count, 3)

    async def test_failed_event_savepoint_rolls_back_partial_writes_before_retry(self):
        # 模拟事件消费写了一条通知后中途崩溃：savepoint 回滚该半成品写入，重试成功后再精准落库
        orig_handler = proactive_service._handle_domain_event
        calls = {"n": 0}

        def flaky_handler(db, event_type, payload, now_dt):
            calls["n"] += 1
            if calls["n"] == 1:
                proactive_service.emit_notification(
                    db,
                    user_id=1,
                    event_type="equipment_disruption",
                    title="半成品通知",
                    content="不应保留",
                    dedup_key="partial-boom",
                )
                raise RuntimeError("mid-flight crash")
            return orig_handler(db, event_type, payload, now_dt)

        res_id = _add_res(user_id=1, lab_id=2, date=DAY, start_time="14:00", end_time="16:00", status=1)
        with patch.object(proactive_service, "_handle_domain_event", side_effect=flaky_handler):
            with SessionLocal() as db:
                admin = db.get(User, 2)
                lab_api.update_lab(2, LabUpdateRequest(status=0), current_user=admin, db=db)

            # 失败后：半成品通知已被 savepoint 回滚，事件处于 failed 等待重试
            with SessionLocal() as db:
                self.assertEqual(db.query(UserNotification).count(), 0)
                self.assertEqual(db.query(ProactiveEventLog).first().status, "failed")

            # 31 秒后补偿重试成功，精准发出 1 条真实关闭预警
            with SessionLocal() as db:
                stats = proactive_service.process_due_tasks(db, now_dt=self.fixed_now + timedelta(seconds=31))
                self.assertEqual(stats["eventsProcessed"], 1)
                notifs = db.query(UserNotification).filter_by(user_id=1).all()
                self.assertEqual(len(notifs), 1)
                self.assertIn(f"#{res_id}", notifs[0].content)
                self.assertNotIn("半成品", notifs[0].title)

    async def test_outbox_event_idempotent_reprocessing_never_duplicates_notifications(self):
        holder = _add_res(user_id=2, lab_id=1, date=DAY, start_time="14:00", end_time="16:00", status=1)
        with SessionLocal() as db:
            proactive_service.create_watch_task(
                db, 1, task_type="slot_watch", resource_type="lab", lab_keyword="研讨室1",
                reservation_date=DAY, earliest_start="14:00", latest_end="16:00", duration_minutes=120,
            )
            user2 = db.get(User, 2)
            reservation_api.cancel_reservation(holder, current_user=user2, db=db)
            ev_id = db.query(ProactiveEventLog).first().id

        # 对已处理事件重复调用 process_outbox_event 必须安全跳过，不重复通知
        with SessionLocal() as db:
            dup = proactive_service.process_outbox_event(db, ev_id, now_dt=self.fixed_now + timedelta(seconds=5))
            self.assertTrue(dup.get("skipped"))
            self.assertEqual(db.query(UserNotification).filter_by(user_id=1).count(), 1)

    # ------------------------------------------------------------------
    # 3. 持续候补可用资源集合差集去重 + 冷却期控制（问题七）
    # ------------------------------------------------------------------

    async def test_continuous_slot_watch_notifies_newly_released_second_lab(self):
        # 复现问题七：研讨室1(34人)空闲、研讨室2(36人)满员 -> 首次通知研讨室1 -> 随后研讨室2取消 -> 必须补发研讨室2！
        lab2_holder = _add_res(user_id=2, lab_id=2, date=DAY, start_time="14:00", end_time="18:00", status=1)
        # 确保只有研讨室1、2满足 >=34 人（其他实验室容量较小或占满）
        with SessionLocal() as db:
            for lab in db.query(Lab).all():
                if lab.id not in (1, 2) and lab.capacity >= 34:
                    db.add(Reservation(user_id=2, lab_id=lab.id, date=DAY, start_time="14:00", end_time="18:00", status=1))
            db.commit()
            task = proactive_service.create_watch_task(
                db, 1, task_type="slot_watch", resource_type="lab",
                min_capacity=34, reservation_date=DAY,
                earliest_start="14:00", latest_end="18:00",
                duration_minutes=120, notify_once=False,
            )
            tid = task["id"]

        # 第一次检查：仅研讨室1空闲 -> 通知研讨室1
        with SessionLocal() as db:
            s1 = proactive_service.process_due_tasks(db, now_dt=self.fixed_now)
            self.assertEqual(s1["triggered"], 1)
            n1 = db.query(UserNotification).filter_by(user_id=1).all()
            self.assertEqual(len(n1), 1)
            self.assertIn("研讨室1", n1[0].content)
            self.assertNotIn("研讨室2", n1[0].content)

        # 研讨室2的预约被取消 -> 实时事件唤醒并检测到差集新增「研讨室2」-> 补发第 2 条通知
        self._set_clock(self.fixed_now + timedelta(minutes=5))
        with SessionLocal() as db:
            user2 = db.get(User, 2)
            reservation_api.cancel_reservation(lab2_holder, current_user=user2, db=db)

        with SessionLocal() as db:
            notifs = db.query(UserNotification).filter_by(user_id=1).order_by(UserNotification.id.asc()).all()
            self.assertEqual(len(notifs), 2)
            self.assertIn("新增", notifs[1].title)
            self.assertIn("研讨室2", notifs[1].content)
            self.assertEqual(db.get(AgentWatchTask, tid).status, "active")

    async def test_continuous_slot_watch_no_duplicate_when_available_set_unchanged(self):
        with SessionLocal() as db:
            proactive_service.create_watch_task(
                db, 1, task_type="slot_watch", resource_type="lab",
                min_capacity=34, reservation_date=DAY,
                earliest_start="14:00", latest_end="18:00",
                duration_minutes=120, notify_once=False,
            )
            s1 = proactive_service.process_due_tasks(db, now_dt=self.fixed_now)
            self.assertEqual(s1["triggered"], 1)

            # 后续多轮巡检及重复释放事件，可用资源集合无变化 -> 不重复通知
            s2 = proactive_service.process_due_tasks(db, now_dt=self.fixed_now + timedelta(minutes=10))
            self.assertEqual(s2["triggered"], 0)
            proactive_service.dispatch_business_event(
                db, "reservation_released", {"date": DAY}, now_dt=self.fixed_now + timedelta(minutes=15)
            )
            self.assertEqual(db.query(UserNotification).filter_by(user_id=1).count(), 1)

    async def test_continuous_slot_watch_cooldown_suppresses_flapping_then_renotifies_after_cooldown(self):
        # 冷却期设为 30 分钟（1800s）
        with SessionLocal() as db:
            proactive_service.create_watch_task(
                db, 1, task_type="slot_watch", resource_type="lab", lab_keyword="研讨室2",
                reservation_date=DAY, earliest_start="14:00", latest_end="16:00",
                duration_minutes=120, notify_once=False, cooldown_seconds=1800,
            )

        # 12:00 首次发现研讨室2空闲 -> 通知 #1
        with SessionLocal() as db:
            self.assertEqual(proactive_service.process_due_tasks(db, now_dt=self.fixed_now)["triggered"], 1)

        # 12:05 被抢占，巡检刷新 known_slots 为空
        b1 = _add_res(user_id=2, lab_id=2, date=DAY, start_time="14:00", end_time="16:00", status=1)
        with SessionLocal() as db:
            self.assertEqual(
                proactive_service.process_due_tasks(db, now_dt=self.fixed_now + timedelta(minutes=5))["triggered"], 0
            )

        # 12:10 又被取消（距离 12:00 仅 10 分钟 < 30 分钟冷却期）-> 抑制抖动，不刷屏
        self._set_clock(self.fixed_now + timedelta(minutes=10))
        with SessionLocal() as db:
            user2 = db.get(User, 2)
            reservation_api.cancel_reservation(b1, current_user=user2, db=db)
        with SessionLocal() as db:
            self.assertEqual(db.query(UserNotification).filter_by(user_id=1).count(), 1)

        # 12:20 再次被占满，巡检刷新 known_slots 为空
        b2 = _add_res(user_id=2, lab_id=2, date=DAY, start_time="14:00", end_time="16:00", status=1)
        with SessionLocal() as db:
            proactive_service.process_due_tasks(db, now_dt=self.fixed_now + timedelta(minutes=20))

        # 12:40 再次释放（已超过 30 分钟冷却期）-> 正常补发通知 #2
        self._set_clock(self.fixed_now + timedelta(minutes=40))
        with SessionLocal() as db:
            user2 = db.get(User, 2)
            reservation_api.cancel_reservation(b2, current_user=user2, db=db)
        with SessionLocal() as db:
            self.assertEqual(db.query(UserNotification).filter_by(user_id=1).count(), 2)

    async def test_continuous_slot_watch_not_blinded_when_more_than_three_labs_already_free(self):
        # 构造 5 间满足容量的实验室：前 4 间初始空闲，第 5 间初始占满后释放 -> 必须也能感知第 5 间
        with SessionLocal() as db:
            for lid in (20, 21, 22, 23, 24):
                db.add(
                    Lab(
                        id=lid,
                        name=f"大型阶梯室{lid}",
                        location=f"北楼N{lid}",
                        capacity=60,
                        open_time="08:00",
                        close_time="20:00",
                        status=1,
                    )
                )
            db.commit()
        fifth_holder = _add_res(user_id=2, lab_id=24, date=DAY, start_time="14:00", end_time="18:00", status=1)

        with SessionLocal() as db:
            proactive_service.create_watch_task(
                db, 1, task_type="slot_watch", resource_type="lab",
                min_capacity=60, reservation_date=DAY,
                earliest_start="14:00", latest_end="18:00",
                duration_minutes=120, notify_once=False,
            )
            s1 = proactive_service.process_due_tasks(db, now_dt=self.fixed_now)
            self.assertEqual(s1["triggered"], 1)

        # 第 5 间阶梯室释放 -> 不会被前 3/4 间已有空闲教室遮蔽，精准通知
        self._set_clock(self.fixed_now + timedelta(minutes=5))
        with SessionLocal() as db:
            user2 = db.get(User, 2)
            reservation_api.cancel_reservation(fifth_holder, current_user=user2, db=db)

        with SessionLocal() as db:
            notifs = db.query(UserNotification).filter_by(user_id=1).order_by(UserNotification.id.asc()).all()
            self.assertEqual(len(notifs), 2)
            self.assertIn("大型阶梯室24", notifs[1].content)

    # ------------------------------------------------------------------
    # 4. 增量表结构幂等迁移校验
    # ------------------------------------------------------------------

    async def test_ensure_ai_schema_columns_migrates_legacy_proactive_event_logs_table(self):
        legacy_engine = create_engine("sqlite:///:memory:", future=True)
        with legacy_engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE proactive_event_logs ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "event_type VARCHAR(40) NOT NULL, "
                    "payload_json TEXT NOT NULL, "
                    "status VARCHAR(20) NOT NULL DEFAULT 'pending', "
                    "processed_at DATETIME NULL, "
                    "error_message VARCHAR(500) NULL)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO proactive_event_logs (event_type, payload_json, status) "
                    "VALUES ('reservation_released', '{}', 'failed')"
                )
            )

        # 连续执行两次迁移保证幂等
        ensure_ai_schema_columns(legacy_engine)
        ensure_ai_schema_columns(legacy_engine)

        cols = {c["name"] for c in inspect(legacy_engine).get_columns("proactive_event_logs")}
        self.assertTrue({"retry_count", "max_retries", "next_retry_at"}.issubset(cols))
        with legacy_engine.connect() as conn:
            row = conn.execute(
                text("SELECT retry_count, max_retries, next_retry_at FROM proactive_event_logs")
            ).first()
            self.assertEqual(row[0], 0)
            self.assertEqual(row[1], 5)
            self.assertIsNone(row[2])
        legacy_engine.dispose()


if __name__ == "__main__":
    unittest.main(verbosity=2)
