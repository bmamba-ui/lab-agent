"""Stage 9: Admin analytics consistency, AST Text-to-SQL hardening & coordination closed-loop tests.

Covers:
1. Operations report & scheduling advice time-window consistency and shared statistical snapshot (no duplicate queries).
2. sqlglot AST semantic validation: subqueries, UNION, CTEs, system schemas, DoS/fingerprint functions, users wildcard guard.
3. Sanitized analytics views (v_analytics_users, v_analytics_reservations) & dedicated read-only datasource routing.
4. Full AdminSqlAuditLog recording (success / blocked / error) + admin audit REST API.
5. Admin reservation review_remark visibility, coordination search/filtering, and Outbox-backed coordination_handled notification loop.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, text

from test_agent_phase1 import (
    DAY,
    IsolatedAgent,
    Lab,
    Reservation,
    SessionLocal,
    User,
    BusinessException,
    agent,
    ai_chat,
    capture,
)
from app.api import ai_admin, reservation as reservation_api
from app.schemas.ai import ChatRequest
from app.config import settings
from app.models.admin_audit import AdminSqlAuditLog
from app.models.ai_session import ensure_ai_schema_columns
from app.models.equipment import Equipment
from app.models.proactive_task import (
    AgentWatchTask,
    ProactiveEventLog,
    UserNotification,
)
from app.models.reservation import CoordinationRequest
from app.schemas.reservation import (
    CoordinationCreateRequest,
    CoordinationHandleRequest,
    ReservationReviewRequest,
)
from app.services import (
    admin_analytics,
    proactive_service,
    reservation_lifecycle,
    reservation_planner,
    reservation_service,
)

ANALYTICS = "admin_business_analytics"
SQL_TOOL = "admin_readonly_sql_query"


def _add_res(
    *,
    user_id=1,
    lab_id=1,
    equipment_id=None,
    date=DAY,
    start_time="08:00",
    end_time="18:00",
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


class PhaseNine(IsolatedAgent):
    def setUp(self):
        super().setUp()
        self.fixed_now = datetime(2026, 12, 16, 12, 0, 0)
        for mod in (
            reservation_service,
            reservation_planner,
            reservation_lifecycle,
            proactive_service,
            admin_analytics,
            reservation_api,
        ):
            self.enterContext(patch.object(mod, "now_china", return_value=self.fixed_now))

        # 确保隔离 SQLite 上创建了审计表与脱敏分析视图
        isolated_bind = SessionLocal.kw["bind"]
        AdminSqlAuditLog.__table__.create(bind=isolated_bind, checkfirst=True)
        ensure_ai_schema_columns(isolated_bind)

        with SessionLocal() as db:
            db.query(Reservation).delete()
            db.query(CoordinationRequest).delete()
            db.query(UserNotification).delete()
            db.query(AgentWatchTask).delete()
            db.query(ProactiveEventLog).delete()
            db.query(AdminSqlAuditLog).delete()
            u2 = db.get(User, 2)
            u2.role = "admin"
            db.commit()
            u2 = db.get(User, 2)
            db.expunge(u2)
            self.admin = u2
            u1 = db.get(User, 1)
            db.expunge(u1)
            self.student = u1

        self.admin_sid = None

    async def ask_admin(self, text_msg: str, calls: list[tuple[str, dict]], reply: str):
        with patch.object(agent, "get_base_chat_model", return_value=capture.Script([*calls, reply])):
            r = (await ai_chat.chat(ChatRequest(message=text_msg, session_id=self.admin_sid), self.admin)).data
        self.admin_sid = r["sessionId"]
        return r

    # ------------------------------------------------------------------
    # 1. 管理端报表时间窗一致性 & 统计快照共享（问题八）
    # ------------------------------------------------------------------

    async def test_operations_report_and_scheduling_advice_share_exact_historical_date_window(self):
        # 复现问题八：
        # 12月10日：研讨室1 占满 10h (83.33%)，研讨室2 0%
        # 12月16日（当天）：研讨室1 0%，研讨室2 占满 10h (83.33%)
        _add_res(user_id=1, lab_id=1, date="2026-12-10", start_time="08:00", end_time="18:00", status=1)
        _add_res(user_id=1, lab_id=2, date="2026-12-16", start_time="08:00", end_time="18:00", status=1)

        with SessionLocal() as db:
            report = admin_analytics.generate_operations_report(
                db, date_from="2026-12-10", date_to="2026-12-10"
            )

        self.assertEqual(report["overview"]["date_from"], "2026-12-10")
        self.assertEqual(report["overview"]["date_to"], "2026-12-10")
        self.assertEqual(report["highest_utilized_labs"][0]["lab_name"], "研讨室1")
        self.assertGreaterEqual(report["highest_utilized_labs"][0]["utilization_rate"], 80.0)

        advice_by_cat = {a["category"]: a["suggestion"] for a in report["advice"]}
        # 调度建议必须与 12月10日 的统计数据完全一致：热门=研讨室1，低利用=包含研讨室2，绝不自相矛盾！
        self.assertIn("热门资源扩容", advice_by_cat)
        self.assertIn("研讨室1", advice_by_cat["热门资源扩容"])
        self.assertNotIn("研讨室2", advice_by_cat["热门资源扩容"])
        self.assertIn("闲置资源盘活", advice_by_cat)
        self.assertIn("研讨室2", advice_by_cat["闲置资源盘活"])
        self.assertNotIn("研讨室1", advice_by_cat["闲置资源盘活"])

    async def test_operations_report_reuses_stats_without_duplicate_queries_and_utilization_api_matches(self):
        _add_res(user_id=1, lab_id=1, date="2026-12-10", start_time="08:00", end_time="18:00", status=1)
        _add_res(user_id=1, lab_id=2, date="2026-12-16", start_time="08:00", end_time="18:00", status=1)

        orig_lab_util = admin_analytics.analyze_lab_utilization
        call_count = {"n": 0}

        def spy_lab_util(*args, **kwargs):
            call_count["n"] += 1
            return orig_lab_util(*args, **kwargs)

        with patch.object(admin_analytics, "analyze_lab_utilization", side_effect=spy_lab_util):
            with SessionLocal() as db:
                admin_analytics.generate_operations_report(
                    db, date_from="2026-12-10", date_to="2026-12-10"
                )
        # 报告与调度建议共享同一份统计快照，不再重复计算实验室利用率
        self.assertEqual(call_count["n"], 1)

        # REST 综合接口 /utilization 同样保持时间窗一致
        with SessionLocal() as db:
            resp = ai_admin.get_admin_utilization_analysis(
                days=30,
                date_from="2026-12-10",
                date_to="2026-12-10",
                lab_keyword="",
                current_user=self.admin,
                db=db,
            )
            advice_map = {a["category"]: a["suggestion"] for a in resp.data["advice"]}
            self.assertIn("研讨室1", advice_map["热门资源扩容"])
            self.assertNotIn("研讨室2", advice_map["热门资源扩容"])

    # ------------------------------------------------------------------
    # 2. Text-to-SQL AST 语义校验、脱敏视图、独立只读池与全量审计（问题九）
    # ------------------------------------------------------------------

    async def test_sql_ast_blocks_subquery_union_and_cte_non_allowlist_tables(self):
        bad_queries = [
            "SELECT id FROM lab UNION SELECT id FROM ai_messages",
            "SELECT id FROM lab WHERE id IN (SELECT id FROM ai_traces)",
            "WITH x AS (SELECT id FROM ai_sessions) SELECT id FROM x",
            "SELECT id FROM lab WHERE EXISTS (SELECT 1 FROM ai_user_memory)",
        ]
        with SessionLocal() as db:
            for q in bad_queries:
                with self.assertRaises(BusinessException, msg=f"Should block: {q}"):
                    admin_analytics.execute_admin_readonly_sql(db, q, operator_user_id=2)

    async def test_sql_ast_blocks_schema_prefixed_system_tables(self):
        bad_queries = [
            "SELECT table_name FROM information_schema.tables",
            "SELECT host FROM mysql.user",
            "SELECT name FROM main.sqlite_master",
        ]
        with SessionLocal() as db:
            for q in bad_queries:
                with self.assertRaises(BusinessException, msg=f"Should block: {q}"):
                    admin_analytics.execute_admin_readonly_sql(db, q, operator_user_id=2)

    async def test_sql_ast_blocks_dangerous_and_dos_functions(self):
        bad_queries = [
            "SELECT SLEEP(5) FROM lab",
            "SELECT BENCHMARK(1000000, 1) FROM lab",
            "SELECT LOAD_FILE('/etc/passwd') FROM lab",
            "SELECT VERSION() FROM lab",
            "SELECT SQLITE_VERSION() FROM lab",
            "SELECT RANDOMBLOB(1000000) FROM lab",
            "SELECT CURRENT_USER() FROM lab",
        ]
        with SessionLocal() as db:
            for q in bad_queries:
                with self.assertRaises(BusinessException, msg=f"Should block: {q}"):
                    admin_analytics.execute_admin_readonly_sql(db, q, operator_user_id=2)

    async def test_sql_ast_blocks_users_wildcard_and_sensitive_columns_but_allows_count_star(self):
        with SessionLocal() as db:
            for bad in (
                "SELECT * FROM users",
                "SELECT u.* FROM users u",
                "SELECT * FROM (SELECT id, username FROM users) t",
                "SELECT id, password FROM users",
                "SELECT id FROM users WHERE password = 'abc'",
            ):
                with self.assertRaises(BusinessException, msg=f"Should block: {bad}"):
                    admin_analytics.execute_admin_readonly_sql(db, bad, operator_user_id=2)

            # COUNT(*) 聚合不暴露敏感列，应合法通过
            ok = admin_analytics.execute_admin_readonly_sql(
                db, "SELECT role, COUNT(*) AS cnt FROM users GROUP BY role", operator_user_id=2
            )
            self.assertGreaterEqual(ok["row_count"], 1)

    async def test_sql_ast_supports_valid_cte_join_and_clamps_limit(self):
        _add_res(user_id=1, lab_id=1, date=DAY, start_time="10:00", end_time="12:00", status=1)
        sql = (
            "WITH valid_res AS (SELECT lab_id FROM reservations WHERE status = 1) "
            "SELECT l.name AS lab_name, COUNT(*) AS cnt "
            "FROM valid_res r JOIN lab l ON r.lab_id = l.id "
            "GROUP BY l.name LIMIT 999"
        )
        with SessionLocal() as db:
            res = admin_analytics.execute_admin_readonly_sql(db, sql, purpose="CTE统计", operator_user_id=2)
            self.assertEqual(res["row_count"], 1)
            self.assertEqual(res["rows"][0]["lab_name"], "研讨室1")
            self.assertIn("LIMIT 50", res["sql"])

    async def test_sanitized_analytics_views_exclude_password_and_work_with_readonly_sql(self):
        _add_res(user_id=1, lab_id=1, date=DAY, start_time="10:00", end_time="12:00", status=1)
        with SessionLocal() as db:
            u_res = admin_analytics.execute_admin_readonly_sql(
                db, "SELECT * FROM v_analytics_users ORDER BY id ASC", purpose="查看脱敏用户视图", operator_user_id=2
            )
            self.assertGreaterEqual(u_res["row_count"], 2)
            self.assertNotIn("password", u_res["columns"])
            self.assertIn("username", u_res["columns"])

            r_res = admin_analytics.execute_admin_readonly_sql(
                db,
                "SELECT lab_name, COUNT(*) AS cnt FROM v_analytics_reservations GROUP BY lab_name",
                purpose="脱敏预约视图统计",
                operator_user_id=2,
            )
            self.assertEqual(r_res["row_count"], 1)
            self.assertEqual(r_res["rows"][0]["lab_name"], "研讨室1")

    async def test_sql_audit_log_records_success_blocked_and_error_queries(self):
        with SessionLocal() as db:
            # 1. 成功查询
            admin_analytics.execute_admin_readonly_sql(
                db, "SELECT id, name FROM lab", purpose="查询实验室", operator_user_id=2
            )
            # 2. 被 AST 拦截
            with self.assertRaises(BusinessException):
                admin_analytics.execute_admin_readonly_sql(
                    db, "DELETE FROM reservations", purpose="恶意删库", operator_user_id=2
                )
            # 3. 合法表但语法执行出错（不存在的列）
            with self.assertRaises(BusinessException):
                admin_analytics.execute_admin_readonly_sql(
                    db, "SELECT nonexistent_col FROM lab", purpose="误写列名", operator_user_id=2
                )

            logs = admin_analytics.list_sql_audit_logs(db, limit=10)
            self.assertEqual(logs["total"], 3)
            statuses = [item["status"] for item in logs["list"]]
            self.assertEqual(statuses, ["error", "blocked", "success"])
            self.assertTrue(all(item["userId"] == 2 for item in logs["list"]))

    async def test_sql_audit_rest_endpoint_and_agent_tool_records_operator_id(self):
        await self.ask_admin(
            "查一下实验室总数",
            [(SQL_TOOL, dict(sql="SELECT COUNT(*) AS cnt FROM lab", purpose="实验室总数"))],
            "统计完成",
        )
        with SessionLocal() as db:
            resp = ai_admin.get_admin_sql_audit_logs(
                status="success", user_id=2, limit=20, current_user=self.admin, db=db
            )
            self.assertEqual(resp.data["total"], 1)
            self.assertEqual(resp.data["list"][0]["purpose"], "实验室总数")
            self.assertEqual(resp.data["list"][0]["userId"], 2)

    async def test_dedicated_readonly_database_url_routes_sql_to_isolated_engine(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            ro_db_path = Path(tmpdir) / "readonly_analytics.db"
            ro_url = f"sqlite:///{ro_db_path.as_posix()}"
            ro_eng = create_engine(ro_url, future=True)
            with ro_eng.begin() as conn:
                conn.execute(text("CREATE TABLE lab (id INTEGER PRIMARY KEY, name TEXT)"))
                conn.execute(text("INSERT INTO lab (id, name) VALUES (99, '独立只读副本实验室')"))
            ro_eng.dispose()

            admin_analytics._readonly_engine_cache = None
            try:
                with patch.object(settings, "ANALYTICS_READONLY_DATABASE_URL", ro_url):
                    with SessionLocal() as db:
                        res = admin_analytics.execute_admin_readonly_sql(
                            db, "SELECT id, name FROM lab", purpose="独立只读库查询", operator_user_id=2
                        )
                        self.assertEqual(res["datasource"], "readonly_pool")
                        self.assertEqual(res["rows"][0]["name"], "独立只读副本实验室")
            finally:
                if admin_analytics._readonly_engine_cache is not None:
                    admin_analytics._readonly_engine_cache[1].dispose()
                    admin_analytics._readonly_engine_cache = None

    async def test_sqlite_timeout_guard_interrupts_runaway_query_and_audits_error(self):
        # 构造递归 CTE 制造重计算查询，验证 SQLite progress handler 在超时后中断并记入 error 审计
        heavy_sql = (
            "WITH RECURSIVE cnt(x) AS ("
            "SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 5000000"
            ") SELECT COUNT(*) AS total_cnt FROM cnt JOIN lab l ON l.id = 1"
        )
        with patch.object(settings, "ANALYTICS_SQL_TIMEOUT_SECONDS", 0.05):
            with SessionLocal() as db:
                with self.assertRaises(BusinessException) as ctx:
                    admin_analytics.execute_admin_readonly_sql(
                        db, heavy_sql, purpose="超时测试", operator_user_id=2
                    )
                self.assertIn("只读 SQL 执行失败", ctx.exception.message)
                logs = admin_analytics.list_sql_audit_logs(db, status="error", limit=5)
                self.assertEqual(logs["total"], 1)

    # ------------------------------------------------------------------
    # 3. 管理端审核意见、协调申请检索与处理闭环通知（问题十）
    # ------------------------------------------------------------------

    async def test_admin_reservation_list_returns_review_remark_and_reviewed_at(self):
        res_id = _add_res(user_id=1, lab_id=1, date=DAY, start_time="14:00", end_time="16:00", status=0)
        with SessionLocal() as db:
            reservation_api.review_reservation(
                res_id,
                ReservationReviewRequest(status=2, review_remark="该时段实验室安排设备检修"),
                current_user=self.admin,
                db=db,
            )
            listing = reservation_api.get_reservation_list(
                current_user=self.admin, db=db, page=1, page_size=10, keywords=None, status=2
            ).data
            self.assertEqual(listing["total"], 1)
            row = listing["list"][0]
            self.assertEqual(row["review_remark"], "该时段实验室安排设备检修")
            self.assertIsNotNone(row["reviewed_at"])

    async def test_coordination_list_supports_keyword_and_status_filtering(self):
        with SessionLocal() as db:
            reservation_api.create_coordination_request(
                CoordinationCreateRequest(
                    request_type="equipment_swap",
                    title="RTX4090 故障换机",
                    reason="CUDA_ERROR_700 过热停机",
                    desired_change="申请协调备用 4090",
                ),
                current_user=self.student,
                db=db,
            )
            reservation_api.create_coordination_request(
                CoordinationCreateRequest(
                    request_type="special_permission",
                    title="周末延长使用申请",
                    reason="毕业论文连续训练需5小时",
                ),
                current_user=self.student,
                db=db,
            )

            matched = reservation_api.get_coordination_list(
                current_user=self.admin, db=db, page=1, page_size=10, status=0, keywords="4090"
            ).data
            self.assertEqual(matched["total"], 1)
            self.assertEqual(matched["list"][0]["title"], "RTX4090 故障换机")

    async def test_coordination_handle_writes_outbox_and_notifies_applicant_with_reply(self):
        res_id = _add_res(user_id=1, lab_id=1, equipment_id=8, date=DAY, start_time="14:00", end_time="16:00", status=1)
        with SessionLocal() as db:
            created = reservation_api.create_coordination_request(
                CoordinationCreateRequest(
                    reservation_id=res_id,
                    request_type="equipment_swap",
                    title="分析仪故障换机协调",
                    reason="原设备报修中",
                    desired_change="协调同楼栋备用分析仪",
                ),
                current_user=self.student,
                db=db,
            ).data
            req_id = created["id"]

        with SessionLocal() as db:
            reservation_api.handle_coordination_request(
                req_id,
                CoordinationHandleRequest(status=1, admin_reply="已协调至研讨室2备用分析仪，请准时到场"),
                current_user=self.admin,
                db=db,
            )

        with SessionLocal() as db:
            ev = db.query(ProactiveEventLog).filter_by(event_type="coordination_handled").first()
            self.assertIsNotNone(ev)
            self.assertEqual(ev.status, "processed")
            notifs = db.query(UserNotification).filter_by(user_id=1, event_type="coordination_result").all()
            self.assertEqual(len(notifs), 1)
            self.assertIn("已同意", notifs[0].title)
            self.assertIn("研讨室2备用分析仪", notifs[0].content)
            self.assertIn(f"#{res_id}", notifs[0].content)

    async def test_coordination_handle_outbox_survives_immediate_dispatch_crash_and_recovers(self):
        with SessionLocal() as db:
            created = reservation_api.create_coordination_request(
                CoordinationCreateRequest(
                    request_type="special_permission",
                    title="GPU 5小时连续训练申请",
                    reason="论文终稿实验",
                ),
                current_user=self.student,
                db=db,
            ).data
            req_id = created["id"]

        with patch.object(reservation_api, "process_outbox_event_isolated", side_effect=lambda eid: None):
            with SessionLocal() as db:
                reservation_api.handle_coordination_request(
                    req_id,
                    CoordinationHandleRequest(status=2, admin_reply="本周算力紧张，建议拆分为两次3小时预约"),
                    current_user=self.admin,
                    db=db,
                )

        # 即时消费崩溃后 Outbox 仍留存 pending；后台调度器补发后用户精准收到拒绝说明
        with SessionLocal() as db:
            ev = db.query(ProactiveEventLog).filter_by(event_type="coordination_handled").first()
            self.assertEqual(ev.status, "pending")
            self.assertEqual(db.query(UserNotification).count(), 0)

            stats = proactive_service.process_due_tasks(db, now_dt=self.fixed_now)
            self.assertEqual(stats["eventsProcessed"], 1)
            notifs = db.query(UserNotification).filter_by(user_id=1, event_type="coordination_result").all()
            self.assertEqual(len(notifs), 1)
            self.assertIn("已拒绝", notifs[0].content)
            self.assertIn("拆分为两次3小时预约", notifs[0].content)


if __name__ == "__main__":
    unittest.main(verbosity=2)
