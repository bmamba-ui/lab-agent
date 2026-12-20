"""Stage 6: Admin intelligent decision, analytics, what-if simulation, safe SQL & RBAC tests."""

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
    agent,
    ai_chat,
)
from app.api import ai_admin
from app.models.ai_session import AiMessage, AiSession, ensure_ai_schema_columns
from app.models.equipment import Equipment
from app.models.reservation import CoordinationRequest
from app.schemas.ai import ChatRequest
from app.services import (
    admin_analytics,
    reservation_lifecycle,
    reservation_planner,
    reservation_service,
)
from app.services.ai_session_service import _serialize_message
import capture

ANALYTICS = "admin_business_analytics"
SQL_TOOL = "admin_readonly_sql_query"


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


class PhaseSix(IsolatedAgent):
    def setUp(self):
        super().setUp()
        self.fixed_now = datetime(2026, 12, 16, 12, 0)
        for mod in (
            reservation_service,
            reservation_planner,
            reservation_lifecycle,
            admin_analytics,
        ):
            self.enterContext(patch.object(mod, "now_china", return_value=self.fixed_now))
        with SessionLocal() as db:
            db.query(Reservation).delete()
            db.query(CoordinationRequest).delete()
            # 将用户 2 显式置为管理员角色，并补充用户 3 作为高频取消测试学生
            admin_row = db.get(User, 2)
            admin_row.role = "admin"
            if db.get(User, 3) is None:
                db.add(User(id=3, username="student_cancel", password="secret_hash_value", name="高频取消生", role="student"))
            db.commit()
            self.admin = db.get(User, 2)
            db.expunge(self.admin)
        self.admin_sid = None

    async def ask_admin(self, text_msg, actions=(), answer="分析完成"):
        with patch.object(agent, "get_base_chat_model", return_value=capture.Script([*actions, answer])):
            r = (await ai_chat.chat(ChatRequest(message=text_msg, session_id=self.admin_sid), self.admin)).data
        self.admin_sid = r["sessionId"]
        with SessionLocal() as db:
            cfg = {"configurable": {"thread_id": db.get(AiSession, self.admin_sid).thread_id}}
        self.admin_state = (await self.graph.aget_state(cfg)).values
        return r

    async def test_rbac_student_cannot_see_or_call_admin_tools(self):
        bound_sets: list[set[str]] = []

        class _InspectModel(capture.Script):
            def bind_tools(self, tools):
                bound_sets.append({t.name for t in tools})
                return self

        # 学生发问时，强制脚本试图调用管理端工具 -> 绑定集里根本不含管理端工具，且 ToolNode 层直接拦下！
        with patch.object(
            agent,
            "get_base_chat_model",
            return_value=_InspectModel([(ANALYTICS, dict(focus="lab_utilization")), "无权访问"]),
        ):
            r = (await ai_chat.chat(ChatRequest(message="查所有实验室利用率"), self.user)).data
        # build_agent_graph 会分别为学生与管理员缓存 bind_tools：第 1 次学生绑定 17 工具，第 2 次管理员绑定 19 工具
        self.assertEqual(len(bound_sets[0]), 17)
        self.assertNotIn(ANALYTICS, bound_sets[0])
        self.assertNotIn(SQL_TOOL, bound_sets[0])
        with SessionLocal() as db:
            cfg = {"configurable": {"thread_id": db.get(AiSession, r["sessionId"]).thread_id}}
            st = (await self.graph.aget_state(cfg)).values
        tool_msg = next(m for m in reversed(st["messages"]) if m.name == ANALYTICS)
        self.assertEqual(tool_msg.status, "error")
        self.assertIn("权限不足", tool_msg.content)

    async def test_rbac_admin_receives_admin_tools_and_appendix(self):
        seen_prompts: list[str] = []

        class _CapturePrompt(capture.Script):
            async def ainvoke(self, msgs):
                seen_prompts.append(msgs[0].content)
                return await super().ainvoke(msgs)

        with patch.object(agent, "get_base_chat_model", return_value=_CapturePrompt(["好的"])):
            await ai_chat.chat(ChatRequest(message="你好"), self.admin)
        self.assertIn("管理端智能决策与业务分析", seen_prompts[-1])

        seen_prompts.clear()
        with patch.object(agent, "get_base_chat_model", return_value=_CapturePrompt(["好的"])):
            await ai_chat.chat(ChatRequest(message="你好"), self.user)
        self.assertNotIn("管理端智能决策与业务分析", seen_prompts[-1])

    async def test_lab_utilization_and_lowest_three_labs(self):
        # 过去 30 天内给研讨室 1 大量预约，其余 3 个实验室较少/无预约
        for offset in range(1, 11):
            d = (self.fixed_now.date() - timedelta(days=offset)).isoformat()
            _add_res(user_id=1, lab_id=1, date=d, start_time="10:00", end_time="14:00", status=1)
        _add_res(user_id=1, lab_id=2, date=(self.fixed_now.date() - timedelta(days=2)).isoformat(), start_time="14:00", end_time="16:00", status=1)

        reply = await self.ask_admin(
            "帮我分析一下过去30天各实验室的利用率，找出利用率最低的三个实验室",
            [(ANALYTICS, dict(focus="lab_utilization", days=30))],
            "已完成过去30天实验室利用率分析",
        )
        t_msg = next(m for m in reversed(self.admin_state["messages"]) if m.name == ANALYTICS)
        data = json.loads(t_msg.content)
        self.assertEqual(data["highest_utilized"][0]["lab_id"], 1)
        self.assertEqual(len(data["lowest_utilized"]), 3)
        self.assertNotIn(1, [x["lab_id"] for x in data["lowest_utilized"]])
        # 图表返回并持久化到 AiMessage
        self.assertEqual(len(reply["charts"]), 1)
        with SessionLocal() as db:
            saved = _serialize_message(db.get(AiMessage, reply["messageId"]))
            self.assertEqual(len(saved["charts"]), 1)
            self.assertEqual(saved["charts"][0]["unit"], "%")

    async def test_equipment_utilization_idle_and_maintenance(self):
        d = (self.fixed_now.date() - timedelta(days=1)).isoformat()
        _add_res(user_id=1, lab_id=4, equipment_id=11, date=d, start_time="10:00", end_time="14:00", status=1)
        with SessionLocal() as db:
            db.get(Equipment, 8).status = 0
            db.commit()
        await self.ask_admin(
            "看看各设备的利用率和维修情况",
            [(ANALYTICS, dict(focus="equipment_utilization", days=30))],
            "已分析设备利用率",
        )
        t_msg = next(m for m in reversed(self.admin_state["messages"]) if m.name == ANALYTICS)
        data = json.loads(t_msg.content)
        self.assertEqual(data["most_used"][0]["equipment_id"], 11)
        self.assertEqual(data["most_used"][0]["booked_hours"], 4.0)
        self.assertEqual(data["maintenance_count"], 1)
        self.assertEqual(data["maintenance_equipment"][0]["equipment_id"], 8)

    async def test_peak_hours_and_weekday_distribution(self):
        for offset in (1, 2, 3):
            d = (self.fixed_now.date() - timedelta(days=offset)).isoformat()
            _add_res(user_id=1, lab_id=1, date=d, start_time="14:00", end_time="16:00", status=1)
        _add_res(user_id=1, lab_id=2, date=(self.fixed_now.date() - timedelta(days=1)).isoformat(), start_time="09:00", end_time="10:00", status=1)

        reply = await self.ask_admin(
            "分析一下热门预约时段",
            [(ANALYTICS, dict(focus="peak_hours", days=30))],
            "高峰在下午14:00-16:00",
        )
        t_msg = next(m for m in reversed(self.admin_state["messages"]) if m.name == ANALYTICS)
        data = json.loads(t_msg.content)
        peak_h = [h["hour"] for h in data["peak_hours"][:2]]
        self.assertIn("14:00", peak_h)
        self.assertIn("15:00", peak_h)
        self.assertEqual(len(reply["charts"]), 1)

    async def test_anomaly_detection_high_cancel_and_long_duration_and_repeated(self):
        d1 = (self.fixed_now.date() - timedelta(days=3)).isoformat()
        d2 = (self.fixed_now.date() - timedelta(days=2)).isoformat()
        # 学生 3：4 笔里取消 3 笔（取消率 75%）
        _add_res(user_id=3, lab_id=1, date=d1, start_time="09:00", end_time="10:00", status=3)
        _add_res(user_id=3, lab_id=1, date=d1, start_time="10:00", end_time="11:00", status=3)
        _add_res(user_id=3, lab_id=2, date=d2, start_time="14:00", end_time="15:00", status=3)
        _add_res(user_id=3, lab_id=2, date=d2, start_time="15:00", end_time="16:00", status=1)
        # 学生 1：一笔 6 小时异常长时预约
        _add_res(user_id=1, lab_id=4, equipment_id=11, date=d2, start_time="09:00", end_time="15:00", status=1)

        await self.ask_admin(
            "最近哪些学生存在高频预约后取消的情况？",
            [(ANALYTICS, dict(focus="anomalies", days=30))],
            "已检出高频取消学生",
        )
        t_msg = next(m for m in reversed(self.admin_state["messages"]) if m.name == ANALYTICS)
        data = json.loads(t_msg.content)
        self.assertEqual(data["high_cancel_users"][0]["user_id"], 3)
        self.assertEqual(data["high_cancel_users"][0]["cancelled_count"], 3)
        self.assertEqual(data["summary"]["long_duration_count"], 1)
        self.assertGreaterEqual(data["summary"]["repeated_pattern_count"], 1)

    async def test_pending_review_queue_risk_scoring(self):
        # 高风险待审核：RTX4090 5 小时无说明 + 即将开始
        r_high = _add_res(
            user_id=1, lab_id=4, equipment_id=11, date="2026-12-17", start_time="09:00", end_time="14:00", remark="", status=0
        )
        # 普通待审核
        r_norm = _add_res(
            user_id=1, lab_id=2, date=NEXT, start_time="14:00", end_time="15:30", remark="例会", status=0
        )
        await self.ask_admin(
            "汇总待审核预约，标出有风险的申请",
            [(ANALYTICS, dict(focus="review_queue"))],
            "已整理待审核风险清单",
        )
        t_msg = next(m for m in reversed(self.admin_state["messages"]) if m.name == ANALYTICS)
        data = json.loads(t_msg.content)
        self.assertEqual(data["total_pending"], 2)
        self.assertEqual(data["items"][0]["id"], r_high)
        self.assertEqual(data["items"][0]["priority"], "high")
        flag_codes = {f["code"] for f in data["items"][0]["risk_flags"]}
        self.assertTrue({"long_duration", "gpu_missing_justification", "urgent_start"} <= flag_codes)
        # 严格只读：预约状态未改变
        with SessionLocal() as db:
            self.assertEqual(db.get(Reservation, r_high).status, 0)
            self.assertEqual(db.get(Reservation, r_norm).status, 0)

    async def test_impact_simulation_lab_closure_with_alternatives(self):
        # 研讨室 1（capacity 36）在 DAY 有一笔已通过预约，研讨室 2（capacity 40）空闲可替代
        r_aff = _add_res(user_id=1, lab_id=1, date=DAY, start_time="14:00", end_time="15:30", status=1)
        await self.ask_admin(
            "如果19号研讨室1临时关闭，会影响哪些预约？有没有可替代的实验室？",
            [(ANALYTICS, dict(focus="impact_simulation", lab_keyword="研讨室1", target_date=DAY))],
            "已评估关闭影响与替代实验室",
        )
        t_msg = next(m for m in reversed(self.admin_state["messages"]) if m.name == ANALYTICS)
        data = json.loads(t_msg.content)
        self.assertEqual(data["affected_count"], 1)
        aff = data["affected_reservations"][0]
        self.assertEqual(aff["reservation_id"], r_aff)
        self.assertTrue(aff["alternatives"])
        # 替代实验室绝不能包含被模拟关闭的研讨室 1 本身
        self.assertTrue(all(a["lab_id"] != 1 for a in aff["alternatives"]))
        self.assertEqual(aff["alternatives"][0]["lab_id"], 2)
        # 模拟不修改数据库
        with SessionLocal() as db:
            self.assertEqual(db.get(Lab, 1).status, 1)

    async def test_impact_simulation_equipment_maintenance_with_alternatives(self):
        with SessionLocal() as db:
            db.add(Equipment(id=40, lab_id=2, name="分析仪2", quantity=1, status=1))
            db.commit()
        r_aff = _add_res(user_id=1, lab_id=1, equipment_id=8, date=DAY, start_time="14:00", end_time="15:30", status=1)
        await self.ask_admin(
            "如果分析仪下周维修会影响哪些预约？",
            [(ANALYTICS, dict(focus="impact_simulation", lab_keyword="研讨室1", equipment_keyword="分析仪"))],
            "已模拟维修影响",
        )
        t_msg = next(m for m in reversed(self.admin_state["messages"]) if m.name == ANALYTICS)
        data = json.loads(t_msg.content)
        self.assertEqual(data["affected_count"], 1)
        self.assertEqual(data["affected_reservations"][0]["reservation_id"], r_aff)
        self.assertEqual(data["affected_reservations"][0]["alternatives"][0]["equipment_id"], 40)

    async def test_scheduling_advice_generation(self):
        with SessionLocal() as db:
            db.get(Equipment, 8).status = 0
            db.add(CoordinationRequest(user_id=1, request_type="equipment_swap", title="换机", reason="维修", status=0))
            db.commit()
        await self.ask_admin(
            "给出当前实验室资源调度优化建议",
            [(ANALYTICS, dict(focus="scheduling_advice", days=30))],
            "已给出建议",
        )
        t_msg = next(m for m in reversed(self.admin_state["messages"]) if m.name == ANALYTICS)
        categories = {a["category"] for a in json.loads(t_msg.content)["advice"]}
        self.assertIn("设备维保跟进", categories)
        self.assertIn("审批与协调待办", categories)

    async def test_operations_report_weekly_and_monthly_with_charts(self):
        d = (self.fixed_now.date() - timedelta(days=1)).isoformat()
        _add_res(user_id=1, lab_id=1, date=d, start_time="14:00", end_time="16:00", status=1)
        _add_res(user_id=1, lab_id=4, equipment_id=11, date=d, start_time="10:00", end_time="12:00", status=0)
        reply = await self.ask_admin(
            "帮我生成本月实验室运行情况分析报告，并给出资源优化建议",
            [(ANALYTICS, dict(focus="report", days=30, period_label="月报"))],
            "已生成月报",
        )
        t_msg = next(m for m in reversed(self.admin_state["messages"]) if m.name == ANALYTICS)
        data = json.loads(t_msg.content)
        self.assertIn("月报", data["markdown_report"])
        self.assertEqual(data["overview"]["total_reservations"], 2)
        self.assertGreaterEqual(len(reply["charts"]), 2)

    async def test_readonly_sql_valid_aggregation_and_auto_chart(self):
        _add_res(user_id=1, lab_id=1, date=DAY, start_time="10:00", end_time="12:00", status=1)
        _add_res(user_id=1, lab_id=2, date=NEXT, start_time="10:00", end_time="12:00", status=1)
        _add_res(user_id=3, lab_id=1, date=DAY, start_time="14:00", end_time="16:00", status=1)

        sql = (
            "SELECT l.name AS lab_name, COUNT(r.id) AS total_cnt "
            "FROM reservations r JOIN lab l ON r.lab_id = l.id "
            "GROUP BY l.name ORDER BY total_cnt DESC"
        )
        reply = await self.ask_admin(
            "用SQL统计每个实验室的预约次数",
            [(SQL_TOOL, dict(sql=sql, purpose="各实验室预约次数"))],
            "统计结果如下",
        )
        t_msg = next(m for m in reversed(self.admin_state["messages"]) if m.name == SQL_TOOL)
        data = json.loads(t_msg.content)
        self.assertEqual(data["row_count"], 2)
        self.assertEqual(data["rows"][0]["lab_name"], "研讨室1")
        self.assertEqual(data["rows"][0]["total_cnt"], 2)
        # 双列（标签+数值）自动生成可视化图表
        self.assertEqual(len(reply["charts"]), 1)
        self.assertEqual(reply["charts"][0]["title"], "各实验室预约次数")

    async def test_readonly_sql_blocks_writes_multistatement_comments_and_non_allowlist(self):
        bad_queries = [
            "DELETE FROM reservations",
            "UPDATE reservations SET status = 1",
            "DROP TABLE reservations",
            "SELECT id FROM lab; DELETE FROM reservations",
            "SELECT id FROM lab -- comment",
            "SELECT * FROM ai_messages",
            "SELECT name FROM sqlite_master",
            "PRAGMA table_info(users)",
        ]
        with SessionLocal() as db:
            for q in bad_queries:
                with self.assertRaises(BusinessException, msg=f"Should reject SQL: {q}"):
                    admin_analytics.execute_admin_readonly_sql(db, q)

    async def test_readonly_sql_blocks_password_and_select_star_on_users(self):
        with SessionLocal() as db:
            with self.assertRaises(BusinessException):
                admin_analytics.execute_admin_readonly_sql(db, "SELECT id, password FROM users")
            with self.assertRaises(BusinessException):
                admin_analytics.execute_admin_readonly_sql(db, "SELECT * FROM users")
            # 显式查询安全字段允许通过
            ok = admin_analytics.execute_admin_readonly_sql(
                db, "SELECT id, username, name, role FROM users ORDER BY id ASC"
            )
            self.assertGreaterEqual(ok["row_count"], 2)
            self.assertNotIn("password", ok["columns"])

    async def test_readonly_sql_enforces_limit_cap(self):
        with SessionLocal() as db:
            res1 = admin_analytics.execute_admin_readonly_sql(db, "SELECT id, name FROM lab")
            self.assertIn("LIMIT 50", res1["sql"])
            res2 = admin_analytics.execute_admin_readonly_sql(db, "SELECT id, name FROM lab LIMIT 500")
            self.assertIn("LIMIT 50", res2["sql"])

    async def test_admin_rest_api_endpoints_and_schema_migration(self):
        _add_res(user_id=1, lab_id=1, date=DAY, start_time="14:00", end_time="15:30", status=0)
        with SessionLocal() as db:
            admin = db.get(User, 2)
            rep = ai_admin.get_admin_operations_report(days=30, date_from=None, date_to=None, period_label="月报", current_user=admin, db=db)
            self.assertEqual(rep.code, 200)
            self.assertIn("markdown_report", rep.data)

            rq = ai_admin.get_admin_review_queue_analysis(limit=20, current_user=admin, db=db)
            self.assertEqual(rq.data["total_pending"], 1)

            util = ai_admin.get_admin_utilization_analysis(days=30, date_from=None, date_to=None, lab_keyword="", current_user=admin, db=db)
            self.assertIn("labUtilization", util.data)

            sim = ai_admin.get_admin_impact_simulation(lab_keyword="研讨室1", equipment_keyword="", target_date=DAY, days=14, current_user=admin, db=db)
            self.assertEqual(sim.data["affected_count"], 1)

        # 验证旧库幂等补列包含 charts_json
        e = create_engine("sqlite://")
        with e.begin() as conn:
            conn.execute(text("CREATE TABLE ai_messages (id INTEGER PRIMARY KEY, session_id INTEGER, draft_status VARCHAR(20))"))
        ensure_ai_schema_columns(e)
        ensure_ai_schema_columns(e)
        self.assertIn("charts_json", {c["name"] for c in inspect(e).get_columns("ai_messages")})


if __name__ == "__main__":
    unittest.main(verbosity=2)
