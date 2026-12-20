"""Stage 5: Proactive Agent, durable background tasks, event hooks, dedup & retry tests."""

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
    BusinessException,
)
from app.api import (
    ai_proactive,
    equipment as equipment_api,
    lab as lab_api,
    reservation as reservation_api,
)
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

TASKS_TOOL = "manage_proactive_tasks"
NOTIF_TOOL = "get_my_notifications"
CANCEL_TOOL = "prepare_cancel_reservation"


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
        )
        db.add(r)
        db.commit()
        return r.id


class PhaseFive(IsolatedAgent):
    def setUp(self):
        super().setUp()
        self.fixed_now = datetime(2026, 12, 16, 12, 0)
        self._patch_clock(self.fixed_now)
        with SessionLocal() as db:
            db.query(Reservation).delete()
            db.query(UserNotification).delete()
            db.query(AgentWatchTask).delete()
            db.query(ProactiveEventLog).delete()
            db.commit()

    def _patch_clock(self, dt: datetime):
        for mod in (
            reservation_service,
            reservation_planner,
            reservation_lifecycle,
            proactive_service,
            reservation_api,
        ):
            self.enterContext(patch.object(mod, "now_china", return_value=dt))

    async def test_slot_watch_waitlist_triggered_by_cancellation(self):
        # 把 DAY 下午的 RTX4090 (equipment_id=11, lab_id=4) 全占满
        holder_res = _add_res(
            user_id=2, lab_id=4, equipment_id=11, date=DAY, start_time="14:00", end_time="18:00", status=1
        )
        await self.ask(
            "这周五下午的4090已经约满了，你帮我盯着，如果有人取消预约就通知我",
            [(TASKS_TOOL, dict(
                action="create",
                task_type="slot_watch",
                resource_type="equipment",
                equipment_keyword="4090",
                reservation_date=DAY,
                earliest_start="14:00",
                latest_end="18:00",
                duration_minutes=120,
            ))],
            "已为你创建后台监控任务",
        )
        t_msg = next(m for m in reversed(self.state["messages"]) if m.name == TASKS_TOOL)
        task_id = json.loads(t_msg.content)["task"]["id"]

        # 初始全满，巡检不发通知
        with SessionLocal() as db:
            stats = proactive_service.process_due_tasks(db, now_dt=self.fixed_now)
            self.assertEqual(stats["triggered"], 0)
            self.assertEqual(db.query(UserNotification).count(), 0)

        # 用户 2 取消预约 -> 事件钩子实时唤醒候补任务并通知用户 1，绝不自动替用户 1 下单
        with SessionLocal() as db:
            user2 = db.get(User, 2)
            reservation_api.cancel_reservation(holder_res, current_user=user2, db=db)

        with SessionLocal() as db:
            notifs = db.query(UserNotification).filter_by(user_id=1).all()
            self.assertEqual(len(notifs), 1)
            self.assertEqual(notifs[0].event_type, "slot_available")
            self.assertIn("尚未自动下单", notifs[0].content)
            self.assertEqual(db.get(AgentWatchTask, task_id).status, "completed")
            # 未替用户 1 自动新增任何预约
            self.assertEqual(db.query(Reservation).filter_by(user_id=1).count(), 0)

    async def test_multi_week_capacity_slot_watch_scans_14_days(self):
        # 在第 10 天放一个 40 人大实验室并确保其余 9 天被占满
        with SessionLocal() as db:
            db.add(Lab(id=10, name="大报告厅", location="东楼E101", capacity=45, open_time="14:00", close_time="16:00", status=1))
            for d_offset in range(0, 9):
                day_str = (self.fixed_now.date() + timedelta(days=d_offset)).isoformat()
                db.add(Reservation(user_id=2, lab_id=10, date=day_str, start_time="14:00", end_time="16:00", status=1))
            db.commit()

        await self.ask(
            "接下来两周，只要有能容纳45人的实验室在下午空出来，就通知我",
            [(TASKS_TOOL, dict(
                action="create",
                task_type="slot_watch",
                resource_type="lab",
                days=14,
                earliest_start="14:00",
                latest_end="16:00",
                duration_minutes=120,
            ))],
            "已开启两周空闲监控",
        )
        t_msg = next(m for m in reversed(self.state["messages"]) if m.name == TASKS_TOOL)
        task_info = json.loads(t_msg.content)["task"]
        # 自动从问题文本补齐了 45 人容量约束
        self.assertEqual(task_info["conditions"]["min_capacity"], 45)

        with SessionLocal() as db:
            stats = proactive_service.process_due_tasks(db, now_dt=self.fixed_now)
            self.assertEqual(stats["triggered"], 1)
            notif = db.query(UserNotification).filter_by(user_id=1).first()
            self.assertIn("大报告厅", notif.content)
            target_day = (self.fixed_now.date() + timedelta(days=9)).isoformat()
            self.assertIn(target_day, notif.content)

    async def test_start_reminder_triggers_30_minutes_before(self):
        res_id = _add_res(user_id=1, lab_id=1, date=DAY, start_time="14:00", end_time="15:30", status=1)
        await self.ask(
            "预约开始前30分钟提醒我",
            [(TASKS_TOOL, dict(
                action="create",
                task_type="start_reminder",
                reservation_id=res_id,
                remind_before_minutes=30,
            ))],
            "已设置开始前提醒",
        )
        t_msg = next(m for m in reversed(self.state["messages"]) if m.name == TASKS_TOOL)
        task_id = json.loads(t_msg.content)["task"]["id"]

        # 还没到提醒窗口（13:00，距离开始 60 分钟）-> 不触发
        with SessionLocal() as db:
            stats_early = proactive_service.process_due_tasks(db, now_dt=datetime(2026, 12, 19, 13, 0))
            self.assertEqual(stats_early["triggered"], 0)
            self.assertEqual(db.query(UserNotification).count(), 0)

        # 到达提醒窗口（13:35，距离开始 25 分钟）-> 触发提醒并自动完成
        with SessionLocal() as db:
            stats_due = proactive_service.process_due_tasks(db, now_dt=datetime(2026, 12, 19, 13, 35))
            self.assertEqual(stats_due["triggered"], 1)
            notif = db.query(UserNotification).filter_by(user_id=1).first()
            self.assertEqual(notif.event_type, "start_reminder")
            self.assertIn(f"#{res_id}", notif.content)
            self.assertEqual(db.get(AgentWatchTask, task_id).status, "completed")

    async def test_review_watch_triggered_on_approve_and_reject(self):
        res_ok = _add_res(user_id=1, lab_id=1, date=DAY, start_time="14:00", end_time="15:30", status=0)
        res_rej = _add_res(user_id=1, lab_id=2, date=NEXT, start_time="14:00", end_time="16:00", status=0)

        # 用户 1 监控自己的预约审核进展
        await self.ask(
            "帮我持续关注我的预约审核情况，一旦审核通过就告诉我",
            [(TASKS_TOOL, dict(action="create", task_type="review_watch", reservation_id=res_ok))],
            "已开启审核监控",
        )
        # 同时再给 res_rej 建一个审核监控，并让用户 2 候补 NEXT 下午的研讨室 2
        with SessionLocal() as db:
            proactive_service.create_watch_task(db, 1, task_type="review_watch", reservation_id=res_rej)
            # 先把 NEXT 研讨室 2 14:00-16:00 仅被 res_rej 占满，用户 2 盯着它
            proactive_service.create_watch_task(
                db, 2, task_type="slot_watch", resource_type="lab", lab_keyword="研讨室2",
                reservation_date=NEXT, earliest_start="14:00", latest_end="16:00", duration_minutes=120,
            )

        with SessionLocal() as db:
            admin = db.get(User, 2)
            reservation_api.review_reservation(
                res_ok, ReservationReviewRequest(status=1), current_user=admin, db=db
            )
            reservation_api.review_reservation(
                res_rej,
                ReservationReviewRequest(status=2, review_remark="设备盘点暂停"),
                current_user=admin,
                db=db,
            )

        with SessionLocal() as db:
            u1_notifs = db.query(UserNotification).filter_by(user_id=1).order_by(UserNotification.id.asc()).all()
            self.assertEqual(len(u1_notifs), 2)
            self.assertIn("已通过", u1_notifs[0].content)
            self.assertIn("已拒绝", u1_notifs[1].content)
            self.assertIn("设备盘点暂停", u1_notifs[1].content)
            # res_rej 被拒绝释放了时段，用户 2 的候补任务也被实时唤醒！
            u2_notifs = db.query(UserNotification).filter_by(user_id=2, event_type="slot_available").all()
            self.assertEqual(len(u2_notifs), 1)

    async def test_equipment_maintenance_proactive_fault_notification(self):
        res_id = _add_res(user_id=1, lab_id=1, equipment_id=8, date=DAY, start_time="14:00", end_time="15:30", status=1)
        with SessionLocal() as db:
            admin = db.get(User, 2)
            equipment_api.update_equipment(
                8, EquipmentUpdateRequest(status=0), current_user=admin, db=db
            )
            # 重复触发同类事件必须去重，不重复发通知
            proactive_service.dispatch_business_event(
                db, "equipment_disrupted", {"equipment_id": 8, "lab_id": 1, "status": 0}
            )

        with SessionLocal() as db:
            notifs = db.query(UserNotification).filter_by(user_id=1, event_type="equipment_disruption").all()
            self.assertEqual(len(notifs), 1)
            self.assertIn(f"#{res_id}", notifs[0].content)
            self.assertIn("未自动取消", notifs[0].content)
            self.assertEqual(db.get(Reservation, res_id).status, 1)

    async def test_lab_closed_and_hours_changed_proactive_notification(self):
        res_id = _add_res(user_id=1, lab_id=2, date=DAY, start_time="14:00", end_time="15:30", status=1)
        with SessionLocal() as db:
            admin = db.get(User, 2)
            lab_api.update_lab(2, LabUpdateRequest(status=0), current_user=admin, db=db)

        with SessionLocal() as db:
            notifs = db.query(UserNotification).filter_by(user_id=1, event_type="equipment_disruption").all()
            self.assertEqual(len(notifs), 1)
            self.assertIn("关闭", notifs[0].content)
            self.assertIn(f"#{res_id}", notifs[0].content)

    async def test_disruption_watch_task_includes_alternatives_payload(self):
        with SessionLocal() as db:
            db.add(Equipment(id=30, lab_id=2, name="分析仪2", quantity=1, status=1))
            db.commit()
        res_id = _add_res(user_id=1, lab_id=1, equipment_id=8, date=DAY, start_time="14:00", end_time="15:30", status=1)
        with SessionLocal() as db:
            task = proactive_service.create_watch_task(db, 1, task_type="disruption_watch", reservation_id=res_id)
            db.get(Equipment, 8).status = 0
            db.commit()
            proactive_service.process_due_tasks(db, now_dt=self.fixed_now)
            notif = db.query(UserNotification).filter_by(user_id=1, task_id=task["id"]).first()
            self.assertIsNotNone(notif)
            payload = json.loads(notif.payload_json)
            self.assertEqual(len(payload["alternatives"]), 1)
            self.assertEqual(payload["alternatives"][0]["equipment_id"], 30)

    async def test_notification_deduplication_and_unsubscribe(self):
        with SessionLocal() as db:
            task = proactive_service.create_watch_task(
                db, 1, task_type="slot_watch", resource_type="lab", lab_keyword="研讨室1",
                reservation_date=DAY, earliest_start="14:00", latest_end="16:00",
                duration_minutes=90, notify_once=False,
            )
            # 连续收到两次同一槽位释放事件 -> 去重后只通知 1 次
            proactive_service.dispatch_business_event(db, "reservation_released", {"date": DAY})
            proactive_service.dispatch_business_event(db, "reservation_released", {"date": DAY})
            self.assertEqual(db.query(UserNotification).filter_by(user_id=1).count(), 1)

            # 退订/取消任务后再有新日期或新释放事件 -> 不再通知
            proactive_service.update_watch_task_status(db, 1, task["id"], action="cancel")
            db.query(UserNotification).delete()
            db.commit()
            proactive_service.dispatch_business_event(db, "reservation_released", {"date": DAY})
            self.assertEqual(db.query(UserNotification).filter_by(user_id=1).count(), 0)

    async def test_task_pause_resume_cancel_and_permission_isolation(self):
        with SessionLocal() as db:
            task = proactive_service.create_watch_task(
                db, 1, task_type="slot_watch", resource_type="lab", lab_keyword="研讨室1",
                reservation_date=DAY, earliest_start="14:00", latest_end="16:00", duration_minutes=90,
            )
            tid = task["id"]
            # 用户 2 越权操作用户 1 的任务 -> 404 拒绝
            with self.assertRaises(BusinessException):
                proactive_service.update_watch_task_status(db, 2, tid, action="pause")

            # 暂停后即使巡检或收到事件也不触发
            proactive_service.update_watch_task_status(db, 1, tid, action="pause")
            self.assertEqual(proactive_service.process_due_tasks(db, now_dt=self.fixed_now)["triggered"], 0)
            self.assertEqual(db.query(UserNotification).count(), 0)

            # 恢复后立即检查并触发
            proactive_service.update_watch_task_status(db, 1, tid, action="resume")
            self.assertEqual(proactive_service.process_due_tasks(db, now_dt=self.fixed_now)["triggered"], 1)

    async def test_durable_task_survives_simulated_restart(self):
        # 会话 1 创建任务并关闭会话，模拟服务重启后重新打开连接并运行后台调度器
        with SessionLocal() as db1:
            t = proactive_service.create_watch_task(
                db1, 1, task_type="slot_watch", resource_type="lab", lab_keyword="研讨室2",
                reservation_date=NEXT, earliest_start="14:00", latest_end="16:00", duration_minutes=90,
            )
            tid = t["id"]

        with SessionLocal() as db2:
            stats = proactive_service.process_due_tasks(db2, now_dt=self.fixed_now + timedelta(minutes=10))
            self.assertEqual(stats["checked"], 1)
            self.assertEqual(stats["triggered"], 1)
            self.assertEqual(db2.get(AgentWatchTask, tid).status, "completed")

    async def test_task_expiration_auto_marks_expired(self):
        with SessionLocal() as db:
            t = proactive_service.create_watch_task(
                db, 1, task_type="slot_watch", resource_type="lab", lab_keyword="研讨室1",
                reservation_date=DAY, earliest_start="14:00", latest_end="16:00", duration_minutes=90,
            )
            tid = t["id"]
            # 推进时钟到目标日期之后
            future = datetime(2026, 12, 22, 10, 0)
            stats = proactive_service.process_due_tasks(db, now_dt=future)
            self.assertEqual(stats["triggered"], 0)
            self.assertEqual(db.get(AgentWatchTask, tid).status, "expired")

    async def test_failure_retry_exponential_backoff_and_dead_letter(self):
        with SessionLocal() as db:
            t = proactive_service.create_watch_task(
                db, 1, task_type="slot_watch", resource_type="lab", lab_keyword="研讨室1",
                reservation_date=DAY, earliest_start="14:00", latest_end="16:00", duration_minutes=90,
            )
            tid = t["id"]

        with patch.object(proactive_service, "_evaluate_task_core", side_effect=RuntimeError("DB timeout")):
            # 第 1 次失败：退避 30 秒，仍保持 active
            with SessionLocal() as db:
                proactive_service.process_due_tasks(db, now_dt=self.fixed_now)
                row = db.get(AgentWatchTask, tid)
                self.assertEqual(row.status, "active")
                self.assertEqual(row.retry_count, 1)
                self.assertEqual(row.next_run_at, self.fixed_now + timedelta(seconds=30))

            # 第 2 次失败：退避 60 秒
            t2 = self.fixed_now + timedelta(seconds=31)
            with SessionLocal() as db:
                proactive_service.process_due_tasks(db, now_dt=t2)
                row = db.get(AgentWatchTask, tid)
                self.assertEqual(row.status, "active")
                self.assertEqual(row.retry_count, 2)
                self.assertEqual(row.next_run_at, t2 + timedelta(seconds=60))

            # 第 3 次失败达到 max_retries=3 -> 置为 failed 并通知用户
            t3 = t2 + timedelta(seconds=61)
            with SessionLocal() as db:
                proactive_service.process_due_tasks(db, now_dt=t3)
                row = db.get(AgentWatchTask, tid)
                self.assertEqual(row.status, "failed")
                self.assertEqual(row.retry_count, 3)
                self.assertIn("DB timeout", row.last_error)
                alert = db.query(UserNotification).filter_by(user_id=1, event_type="task_failed").first()
                self.assertIsNotNone(alert)

    async def test_readonly_question_cannot_secretly_create_watch_task(self):
        await self.ask(
            "这周五下午的4090还有空位吗？",
            [(TASKS_TOOL, dict(
                action="create",
                task_type="slot_watch",
                resource_type="equipment",
                equipment_keyword="4090",
                reservation_date=DAY,
            ))],
            "已查询",
        )
        t_msg = next(m for m in reversed(self.state["messages"]) if m.name == TASKS_TOOL)
        self.assertIn("未检测到明确的后台监控或提醒委托", t_msg.content)
        with SessionLocal() as db:
            self.assertEqual(db.query(AgentWatchTask).count(), 0)

    async def test_notifications_chat_tool_and_rest_api(self):
        with SessionLocal() as db:
            n1, _ = proactive_service.emit_notification(
                db, user_id=1, event_type="slot_available", title="空位1", content="内容1", dedup_key="k1"
            )
            proactive_service.emit_notification(
                db, user_id=1, event_type="review_result", title="审核2", content="内容2", dedup_key="k2"
            )
            proactive_service.emit_notification(
                db, user_id=2, event_type="review_result", title="他人通知", content="不可见", dedup_key="k3"
            )
            db.commit()
            n1_id = n1.id

        # 对话工具查询通知，严格隔离用户 2 的通知
        await self.ask("看看我有哪些提醒", [(NOTIF_TOOL, dict(action="list"))], "你有2条提醒")
        t_msg = next(m for m in reversed(self.state["messages"]) if m.name == NOTIF_TOOL)
        payload = json.loads(t_msg.content)
        self.assertEqual(payload["unreadCount"], 2)
        self.assertEqual(len(payload["list"]), 2)

        # REST 接口单条已读 + 全部已读 + 跨用户隔离
        with SessionLocal() as db:
            u1 = db.get(User, 1)
            u2 = db.get(User, 2)
            with self.assertRaises(BusinessException):
                ai_proactive.read_single_notification(n1_id, current_user=u2, db=db)
            ai_proactive.read_single_notification(n1_id, current_user=u1, db=db)
            after_one = ai_proactive.get_my_proactive_notifications(unread_only=False, limit=20, current_user=u1, db=db).data
            self.assertEqual(after_one["unreadCount"], 1)
            ai_proactive.read_all_notifications(current_user=u1, db=db)
            after_all = ai_proactive.get_my_proactive_notifications(unread_only=True, limit=20, current_user=u1, db=db).data
            self.assertEqual(after_all["unreadCount"], 0)
            self.assertEqual(after_all["total"], 0)

    async def test_ai_draft_cancel_triggers_waitlist_event(self):
        # 用户 1 占满 DAY 14:00-16:00 研讨室 1，用户 2 创建候补任务
        r1 = _add_res(user_id=1, lab_id=1, date=DAY, start_time="14:00", end_time="16:00", status=1)
        with SessionLocal() as db:
            proactive_service.create_watch_task(
                db, 2, task_type="slot_watch", resource_type="lab", lab_keyword="研讨室1",
                reservation_date=DAY, earliest_start="14:00", latest_end="16:00", duration_minutes=120,
            )

        # 用户 1 通过 AI 取消草稿确认取消 -> 实时唤醒用户 2 的候补任务！
        draft = await self.ask("取消我的预约", [(CANCEL_TOOL, dict(reservation_id=r1))], "请确认取消")
        await self.confirm(draft)
        with SessionLocal() as db:
            notifs = db.query(UserNotification).filter_by(user_id=2, event_type="slot_available").all()
            self.assertEqual(len(notifs), 1)

    async def test_hook_failure_never_breaks_primary_business_commit(self):
        r1 = _add_res(user_id=1, lab_id=1, date=DAY, start_time="14:00", end_time="15:30", status=1)
        with patch.object(proactive_service, "dispatch_business_event", side_effect=RuntimeError("boom")):
            with SessionLocal() as db:
                u1 = db.get(User, 1)
                resp = reservation_api.cancel_reservation(r1, current_user=u1, db=db)
                self.assertEqual(resp.code, 200)
                self.assertEqual(db.get(Reservation, r1).status, 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
