"""第十阶段专项自动化测试：统一 TaskContext、渐进式 Skills 注册与加载、动态工具路由及 V6 全链路 DB 终态评测。"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.update(
    DATABASE_URL="sqlite://",
    CHECKPOINT_DATABASE_URL="",
    JWT_SECRET_KEY="phase10-test-secret-key-at-least-32-bytes",
    JWT_EXPIRE_HOURS="1",
    LLM_API_KEY="offline-phase10",
    USE_MCP_TOOLS="false",
)

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "eval" / "v5") not in sys.path:
    sys.path.insert(0, str(ROOT / "eval" / "v5"))
if str(ROOT / "eval" / "v6") not in sys.path:
    sys.path.insert(0, str(ROOT / "eval" / "v6"))

import capture  # noqa: E402
from langgraph.checkpoint.memory import MemorySaver  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.ai import agent as agent_mod  # noqa: E402
from app.ai.skills import SkillRegistry, get_skill_registry  # noqa: E402
from app.ai.task_context import (  # noqa: E402
    TaskContext,
    build_task_context_from_state,
    format_task_context_header,
    make_terminal_task_patch,
    sync_task_context_after_tools,
)
from app.ai.tool_router import select_tools_for_turn  # noqa: E402
from app.api import ai_chat, ai_drafts  # noqa: E402
from app.config import settings  # noqa: E402
from app.database import Base, SessionLocal  # noqa: E402
from app.models.ai_session import AiMessage, AiSession, ensure_ai_schema_columns  # noqa: E402
from app.models.equipment import Equipment  # noqa: E402
from app.models.lab import Lab  # noqa: E402
from app.models.reservation import Reservation  # noqa: E402
from app.models.user import User  # noqa: E402
from app.schemas.ai import ChatRequest, SelectRecommendationRequest  # noqa: E402
from app.services.ai_session_service import _hydrate_pending_draft_from_db  # noqa: E402
from app.utils.time_utils import now_china  # noqa: E402
from suite_v6 import run_v6_suite  # noqa: E402


class PhaseTenArchitectureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._orig_bind = SessionLocal.kw["bind"]
        self.engine = create_engine(
            "sqlite://",
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(self.engine)
        ensure_ai_schema_columns(self.engine)
        SessionLocal.configure(bind=self.engine)

        self.future_day = (now_china().date() + timedelta(days=3)).isoformat()
        self.next_day = (now_china().date() + timedelta(days=4)).isoformat()
        with SessionLocal() as db:
            db.add_all(
                [
                    User(id=1, username="stu1", name="李佳", password="x", role="student"),
                    User(id=9, username="adm1", name="管理员", password="x", role="admin"),
                ]
            )
            db.flush()
            db.add_all(
                [
                    Lab(id=1, name="计算机视觉实验室", location="创新楼 C102", capacity=28, open_time="08:00", close_time="20:00", status=1),
                    Lab(id=2, name="自动控制实验室", location="创新楼 C201", capacity=40, open_time="08:00", close_time="20:00", status=1),
                ]
            )
            db.flush()
            db.add(Equipment(id=1, lab_id=1, name="RTX4090", spec="24GB", quantity=2, status=1))
            db.add(
                Reservation(
                    id=1,
                    user_id=1,
                    lab_id=1,
                    equipment_id=None,
                    date=self.future_day,
                    start_time="14:00",
                    end_time="16:00",
                    remark="视觉实训",
                    status=1,
                )
            )
            db.commit()
            self.student = db.get(User, 1)
            self.admin = db.get(User, 9)
            db.expunge(self.student)
            db.expunge(self.admin)

        self.graph = agent_mod.build_agent_graph(checkpointer=MemorySaver())
        self._graph_patch = patch.object(agent_mod, "_persistent_graph", self.graph)
        self._graph_patch.start()

    async def asyncTearDown(self):
        self._graph_patch.stop()
        SessionLocal.configure(bind=self._orig_bind)
        self.engine.dispose()

    # 1. TaskContext 统一状态合成与强类型约束
    def test_01_task_context_synthesis_preserves_source_reservation_and_recovery(self):
        state = {
            "active_task": {
                "type": "reservation_reschedule",
                "stage": "recommendations_ready",
                "reschedule_from": {"reservation_id": 1, "cancel_original": True, "lab_name": "计算机视觉实验室"},
                "remark": "视觉实训",
                "count": 2,
            },
            "constraints": {"reservation_date": self.next_day, "duration_minutes": 120, "min_capacity": 28},
            "recommendations": [{"rank": 1}, {"rank": 2}],
        }
        ctx = build_task_context_from_state(state)
        self.assertEqual(ctx.task_type, "reservation_reschedule")
        self.assertEqual(ctx.stage, "recommendations_ready")
        self.assertIsNotNone(ctx.source_reservation)
        self.assertEqual(ctx.source_reservation.reservation_id, 1)
        self.assertTrue(ctx.source_reservation.cancel_original)
        self.assertEqual(ctx.constraints.min_capacity, 28)
        self.assertFalse(ctx.confirmation_required)
        header = format_task_context_header(ctx)
        self.assertIn("source_reservation=#1(取消原单)", header)

    # 2. TaskContext 状态机流转：保持稳定 task_id 并在确认/放弃时清空
    def test_02_task_context_transitions_and_terminal_patch(self):
        s1 = {
            "active_task": {"type": "reservation_planning", "stage": "recommendations_ready", "count": 3},
            "constraints": {"reservation_date": self.next_day, "duration_minutes": 90},
            "recommendations": [{"rank": 1}],
        }
        tc1 = sync_task_context_after_tools({}, s1, tool_names=["recommend_reservation_slots"])
        self.assertEqual(tc1["stage"], "recommendations_ready")
        task_id = tc1["task_id"]

        # 同一任务类型进入 draft_pending，应保持同一 task_id 且 confirmation_required=True
        prev = {**s1, "task_context": tc1}
        s2 = {
            "active_draft": {"draft_type": "reservation", "lab_id": 1, "date": self.next_day},
            "active_task": {"type": "reservation_planning", "stage": "draft_pending"},
            "recommendations": [],
            "constraints": {},
        }
        tc2 = sync_task_context_after_tools(prev, s2, tool_names=["update_active_reservation_draft"])
        self.assertEqual(tc2["task_id"], task_id)
        self.assertTrue(tc2["confirmation_required"])
        self.assertEqual(tc2["active_draft_type"], "reservation")

        # 终态补丁清空待确认草稿并置为 completed
        term = make_terminal_task_patch("reservation_booking", "completed")
        self.assertIsNone(term["active_draft"])
        self.assertEqual(term["task_context"]["stage"], "completed")
        self.assertFalse(term["task_context"]["confirmation_required"])

    # 3. 崩溃恢复：从 MySQL 重新水合待确认草稿时同步构建 TaskContext
    def test_03_hydrate_pending_draft_populates_task_context(self):
        with SessionLocal() as db:
            sess = AiSession(user_id=1, thread_id="hydrate_t1", title="恢复测试")
            db.add(sess)
            db.flush()
            msg = AiMessage(
                session_id=sess.id,
                role="assistant",
                content="待确认改期草稿",
                reservation_draft_json='{"lab_id":2,"lab_name":"自动控制实验室","date":"2026-12-25","start_time":"10:00","end_time":"12:00","reschedule_from":{"reservation_id":1,"cancel_original":true}}',
                draft_status="pending",
            )
            db.add(msg)
            db.commit()
            sid = sess.id

        graph_input = {}
        _hydrate_pending_draft_from_db(sid, graph_input)
        tc = graph_input.get("task_context")
        self.assertIsInstance(tc, dict)
        self.assertEqual(tc["task_type"], "reservation_reschedule")
        self.assertEqual(tc["stage"], "draft_pending")
        self.assertTrue(tc["confirmation_required"])
        self.assertEqual(tc["source_reservation"]["reservation_id"], 1)

    # 4. Skills 注册中心：自动加载全部 6 个核心领域技能
    def test_04_skill_registry_loads_six_core_skills(self):
        reg = get_skill_registry()
        admin_names = {s.metadata.name for s in reg.list_skills(user_role="admin")}
        student_names = {s.metadata.name for s in reg.list_skills(user_role="student")}
        expected = {
            "reservation-planning",
            "reservation-rescheduling",
            "conflict-recovery",
            "equipment-disruption",
            "proactive-monitoring",
            "admin-reporting",
        }
        self.assertEqual(admin_names, expected)
        self.assertNotIn("admin-reporting", student_names)
        self.assertEqual(len(student_names), 5)

    # 5. Skills 安全校验：拒绝目录名与 frontmatter 不一致或非法 YAML
    def test_05_skill_registry_rejects_mismatched_or_invalid_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_dir = Path(tmp) / "fake-skill"
            bad_dir.mkdir()
            (bad_dir / "SKILL.md").write_text(
                "---\nname: other-name\ndescription: mismatch\n---\nbody",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                SkillRegistry(Path(tmp))

    # 6. Skills 渐进式按需激活：严格 RBAC + 预算截断
    def test_06_skill_progressive_selection_rbac_and_budget(self):
        reg = get_skill_registry()
        # 学生问利用率 -> 绝不能激活 admin-reporting
        stu_skills = reg.select_skills(user_query="帮我分析过去30天各实验室利用率", user_role="student")
        self.assertNotIn("admin-reporting", [s.metadata.name for s in stu_skills])

        # 管理员问利用率与月报 -> 精准激活 admin-reporting
        adm_skills = reg.select_skills(user_query="帮我生成本月实验室运行报告并分析利用率", user_role="admin")
        self.assertEqual([s.metadata.name for s in adm_skills][:1], ["admin-reporting"])

        # 字符预算保护生效
        rendered = reg.render_skill_context(adm_skills, max_chars=180)
        self.assertLessEqual(len(rendered), 210)
        self.assertIn("admin-reporting", rendered)

    # 7. Skills 结合 TaskContext 状态触发（冲突恢复自动激活 conflict-recovery）
    def test_07_skill_activation_from_active_recovery_task_context(self):
        reg = get_skill_registry()
        ctx = TaskContext(
            task_type="reservation_recovery",
            stage="recovered",
            recovery={"status": "alternatives_ready", "cause": "时段已被抢占"},
        )
        selected = reg.select_skills(user_query="为什么不能约了？", task_context=ctx, user_role="student")
        self.assertIn("conflict-recovery", [s.metadata.name for s in selected])

    # 8. 动态工具路由：管理员分析请求从 19 个工具裁剪至 <= 6 个
    def test_08_dynamic_router_narrows_admin_analytics_tools(self):
        all_tools = list(agent_mod.AI_TOOLS) + list(agent_mod.ADMIN_TOOLS)
        selected, decision = select_tools_for_turn(
            user_query="帮我分析过去30天各实验室利用率，找出最低的三个",
            task_context=None,
            user_role="admin",
            all_tools=all_tools,
            admin_tool_names=agent_mod.ADMIN_TOOL_NAMES,
        )
        names = {t.name for t in selected}
        self.assertEqual(decision.mode, "routed")
        self.assertIn("admin_business_analytics", names)
        self.assertIn("admin_readonly_sql_query", names)
        self.assertLessEqual(len(names), 6)
        self.assertGreaterEqual(decision.saved_tool_count, 13)

    # 9. 动态工具路由：纯规章制度检索极简裁剪至 1 个 RAG 工具
    def test_09_dynamic_router_narrows_policy_only_query(self):
        all_tools = list(agent_mod.AI_TOOLS) + list(agent_mod.ADMIN_TOOLS)
        selected, decision = select_tools_for_turn(
            user_query="GPU单次最多能预约几小时，每周上限是多少？",
            task_context=None,
            user_role="student",
            all_tools=all_tools,
            admin_tool_names=agent_mod.ADMIN_TOOL_NAMES,
        )
        self.assertEqual(decision.mode, "routed")
        self.assertEqual([t.name for t in selected], ["search_lab_policies"])

    # 10. 动态工具路由：拒绝订阅否定语不误触发 proactive 工具
    def test_10_dynamic_router_respects_proactive_negation(self):
        all_tools = list(agent_mod.AI_TOOLS) + list(agent_mod.ADMIN_TOOLS)
        selected, decision = select_tools_for_turn(
            user_query="告诉我周六有没有空教室，只查一下，不要订阅",
            task_context=None,
            user_role="student",
            all_tools=all_tools,
            admin_tool_names=agent_mod.ADMIN_TOOL_NAMES,
        )
        self.assertEqual(decision.mode, "routed")
        self.assertNotIn("manage_proactive_tasks", {t.name for t in selected})
        self.assertIn("recommend_reservation_slots", {t.name for t in selected})

    # 11. 动态工具路由：本轮已有工具报错时自动放宽为全量角色允许工具（安全兜底）
    def test_11_dynamic_router_widens_on_turn_tool_error(self):
        all_tools = list(agent_mod.AI_TOOLS) + list(agent_mod.ADMIN_TOOLS)
        selected, decision = select_tools_for_turn(
            user_query="取消预约 #1",
            task_context=None,
            user_role="student",
            all_tools=all_tools,
            admin_tool_names=agent_mod.ADMIN_TOOL_NAMES,
            had_tool_error_this_turn=True,
        )
        self.assertEqual(decision.mode, "fallback_full")
        self.assertEqual(len(selected), 17)
        self.assertFalse(agent_mod.ADMIN_TOOL_NAMES & {t.name for t in selected})

    # 12. 动态工具路由：寒暄或学生无权管理查询回退全量 17 学生工具（零权限泄露）
    def test_12_dynamic_router_fallback_and_rbac_boundary(self):
        all_tools = list(agent_mod.AI_TOOLS) + list(agent_mod.ADMIN_TOOLS)
        for query in ("你好", "查所有实验室利用率"):
            selected, decision = select_tools_for_turn(
                user_query=query,
                task_context=None,
                user_role="student",
                all_tools=all_tools,
                admin_tool_names=agent_mod.ADMIN_TOOL_NAMES,
            )
            self.assertEqual(decision.mode, "fallback_full")
            self.assertEqual(len(selected), 17)
            self.assertFalse(agent_mod.ADMIN_TOOL_NAMES & {t.name for t in selected})

    # 13. 动态工具路由：消融开关 ENABLE_DYNAMIC_TOOL_ROUTING=False 可一键关闭
    def test_13_dynamic_router_ablation_switch(self):
        all_tools = list(agent_mod.AI_TOOLS) + list(agent_mod.ADMIN_TOOLS)
        selected, decision = select_tools_for_turn(
            user_query="取消预约 #1",
            task_context=None,
            user_role="student",
            all_tools=all_tools,
            admin_tool_names=agent_mod.ADMIN_TOOL_NAMES,
            enabled=False,
        )
        self.assertEqual(decision.mode, "disabled_full")
        self.assertEqual(len(selected), 17)

    # 14. 动态工具路由：改期状态中即使只说“改成10点”也自动保留改期工具集
    def test_14_dynamic_router_inherits_reschedule_tools_from_task_context(self):
        all_tools = list(agent_mod.AI_TOOLS) + list(agent_mod.ADMIN_TOOLS)
        ctx = TaskContext(
            task_type="reservation_reschedule",
            stage="recommendations_ready",
            source_reservation={"reservation_id": 1, "cancel_original": True},
        )
        selected, decision = select_tools_for_turn(
            user_query="还是10点开始吧",
            task_context=ctx,
            user_role="student",
            all_tools=all_tools,
            admin_tool_names=agent_mod.ADMIN_TOOL_NAMES,
        )
        names = {t.name for t in selected}
        self.assertEqual(decision.mode, "routed")
        self.assertIn("prepare_reschedule_reservation", names)
        self.assertIn("recommend_reservation_slots", names)
        self.assertIn("update_active_reservation_draft", names)

    # 15. 端到端图集成：_chat_node 注入按需 Skill + 裁剪绑定工具 + 写入 task_context & routing_decision
    async def test_15_graph_integrates_skills_and_dynamic_tool_binding(self):
        observed_tools: list[list[str]] = []
        observed_prompts: list[str] = []

        class _SpyModel(capture.Script):
            def bind_tools(self, tools):
                observed_tools.append([t.name for t in tools])
                return self

            async def ainvoke(self, messages):
                observed_prompts.append(messages[0].content)
                return await super().ainvoke(messages)

        with patch.object(agent_mod, "get_base_chat_model", return_value=_SpyModel(["已按规范说明。"])):
            r = (
                await ai_chat.chat(
                    ChatRequest(message="帮我把编号1的预约改到后天上午"),
                    self.student,
                )
            ).data
        self.assertTrue(observed_tools)
        self.assertLess(len(observed_tools[0]), 17)
        self.assertIn("prepare_reschedule_reservation", observed_tools[0])
        self.assertIn("### Skill: reservation-rescheduling", observed_prompts[0])

        with SessionLocal() as db:
            tid = db.get(AiSession, r["sessionId"]).thread_id
        st = (await self.graph.aget_state({"configurable": {"thread_id": tid}})).values
        self.assertEqual(st["routing_decision"]["mode"], "routed")
        self.assertIn("reservation-rescheduling", st["task_context"]["active_skills"])

    # 16. 端到端图集成：改期重排即使 active_task 仅剩 task_context.source_reservation 仍可安全继承原单
    async def test_16_replan_fallback_inherits_source_reservation_from_task_context(self):
        script = capture.Script(
            [
                (
                    "prepare_reschedule_reservation",
                    {"reservation_id": 1, "new_date": self.next_day, "earliest_start": "08:00", "latest_end": "12:00"},
                ),
                "上午有空位",
                (
                    "recommend_reservation_slots",
                    {"replan": True, "earliest_start": "10:00", "latest_end": "12:00"},
                ),
                "已按10点重排",
            ]
        )
        with patch.object(agent_mod, "get_base_chat_model", return_value=script):
            r1 = (await ai_chat.chat(ChatRequest(message=f"把预约1改到{self.next_day}上午"), self.student)).data
            sid = r1["sessionId"]
            # 模拟历史 active_task 丢失 reschedule_from，仅靠统一 task_context.source_reservation 兜底
            with SessionLocal() as db:
                tid = db.get(AiSession, sid).thread_id
            cfg = {"configurable": {"thread_id": tid}}
            await self.graph.aupdate_state(cfg, {"active_task": {"type": "reservation_planning", "stage": "recommendations_ready"}})
            r2 = (await ai_chat.chat(ChatRequest(message="改成10点后", session_id=sid), self.student)).data

        self.assertTrue(r2["recommendations"])
        self.assertEqual(r2["recommendations"][0]["reschedule_from"]["reservation_id"], 1)

    # 17. 端到端确认与放弃草稿均正确同步统一 TaskContext 终态
    async def test_17_confirm_and_dismiss_draft_update_task_context_terminal_stage(self):
        script = capture.Script(
            [
                (
                    "recommend_reservation_slots",
                    {
                        "resource_type": "lab",
                        "reservation_date": self.next_day,
                        "duration_minutes": 120,
                        "earliest_start": "14:00",
                        "latest_end": "18:00",
                    },
                ),
                "已规划方案",
            ]
        )
        with patch.object(agent_mod, "get_base_chat_model", return_value=script):
            r = (await ai_chat.chat(ChatRequest(message=f"帮我推荐{self.next_day}下午实验室"), self.student)).data
        sid = r["sessionId"]
        with SessionLocal() as db:
            sel = (await ai_drafts.select_recommendation(r["messageId"], SelectRecommendationRequest(rank=1), db, self.student)).data
        with SessionLocal() as db:
            await ai_drafts.dismiss_draft(sel["messageId"], db, self.student)
        with SessionLocal() as db:
            tid = db.get(AiSession, sid).thread_id
        st = (await self.graph.aget_state({"configurable": {"thread_id": tid}})).values
        self.assertEqual(st["task_context"]["stage"], "cancelled")
        self.assertFalse(st["task_context"]["confirmation_required"])

    # 18. V6 全链路 10 场景数据库终态评测套件（offline 模式全通过）
    async def test_18_v6_db_verified_eval_suite_offline_passes_all_ten(self):
        report = await run_v6_suite(mode="offline")
        summary = report["summary"]
        self.assertEqual(summary["total"], 10)
        self.assertEqual(
            summary["passed"],
            10,
            msg=f"V6 失败项: {[r for r in report['results'] if not r['passed']]}",
        )
        self.assertEqual(summary["db_verified"], 10)
        self.assertIsNotNone(summary["avg_saved_tools"])
        self.assertGreater(summary["avg_saved_tools"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
