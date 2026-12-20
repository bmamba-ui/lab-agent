"""完全隔离的 CI 自动化回归测试套件（独立临时 SQLite + LangGraph MemorySaver，零外部数据库/API 依赖）。

可在 GitHub Actions 或本地任意环境直接运行，绝不接触开发/生产数据库：
    python backend/tests/run_ci_tests.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

# 必须在导入 app.* 前注入独立临时测试数据库与安全默认配置
_TMP_DIR = tempfile.TemporaryDirectory(prefix="labspace_ci_")
_SQLITE_PATH = Path(_TMP_DIR.name) / "ci_test.db"
os.environ["DATABASE_URL"] = f"sqlite:///{_SQLITE_PATH.as_posix()}"
os.environ["CHECKPOINT_DATABASE_URL"] = "postgresql://ci:ci@127.0.0.1:5432/unused"
os.environ["JWT_SECRET_KEY"] = "ci-test-secret-key-at-least-32-bytes-long"
os.environ["JWT_EXPIRE_HOURS"] = "24"
os.environ["LLM_API_KEY"] = "sk-ci-dummy-key"
os.environ["USE_MCP_TOOLS"] = "false"

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import MemorySaver
from sqlalchemy.exc import IntegrityError

from app.ai import agent as agent_mod
from app.ai.agent import AI_TOOLS, LOCAL_ONLY_TOOLS, build_agent_graph, build_chat_result
from app.ai_tools import get_equipment_booked_slots, search_open_labs
from app.api.ai import (
    _get_session_lock,
    _save_assistant_message,
    chat as chat_endpoint,
    confirm_draft,
    dismiss_draft,
    select_recommendation,
    sync_pending_outbox_for_session,
)
from app.api.equipment import update_equipment
from app.common.exception import BusinessException
from app.config import settings
from app.database import Base, SessionLocal, engine
from app.models.ai_memory import AiUserMemory
from app.models.ai_session import (
    AiCheckpointOutbox,
    AiMessage,
    AiSession,
    ensure_ai_schema_columns,
)
from app.models.ai_trace import AiTrace
from app.models.equipment import Equipment
from app.models.lab import Lab
from app.models.reservation import Reservation, ReservationIdempotency
from app.models.user import User
from app.schemas.ai import ChatMessage, ChatRequest, SelectRecommendationRequest
from app.schemas.equipment import EquipmentUpdateRequest
from app.services import ai_memory_service as mem_mod
from app.services.ai_memory_service import (
    get_user_memory,
    learn_from_confirmed_reservation_isolated,
    update_user_memory,
)
from app.services.ai_observability import (
    TraceCollector,
    get_observability_summary,
    list_recent_traces,
)
from app.services.reservation_planner import plan_reservation_slots
from app.services.reservation_service import validate_reservation_rules
from app.utils.jwt import create_access_token, decode_access_token
from app.utils.time_utils import now_china


def check_rag() -> None:
    from torch.nn import Sigmoid
    from eval import rag_eval
    from eval.run_eval import evaluate_rules
    from app import kb

    docs = kb.get_bm25_index()["docs"]
    cases = rag_eval.load_cases(docs)
    assert sum(group == "legacy" for group, _, _ in cases) == 16
    assert sum(bool(targets) for _, _, targets in cases) >= 94
    assert sum(not targets for _, _, targets in cases) >= 24

    # 这些值模拟 predict 已经激活后的分数。重复 Sigmoid 会使低分错误通过。
    with patch.object(kb, "search_kb_hybrid", return_value=docs[:5]) as hybrid, \
         patch.object(kb, "get_reranker_model") as model:
        predict = model.return_value.predict
        predict.return_value = [0.04999, 0.05, 0.91, float("nan"), 0.0]
        hits = kb.search_kb_rerank("时间")
        hybrid.assert_called_once_with("时间", limit=kb.RAG_CANDIDATE_K)
        assert isinstance(predict.call_args.kwargs["activation_fn"], Sigmoid)
        assert [h["score"] for h in hits] == [0.91, 0.05]
        predict.return_value = [0.0001] * 5
        assert kb.search_kb_rerank("噪声") == []
        predict.return_value = [0.9] * 5
        assert len(kb.search_kb_rerank("时间")) == 3
        hybrid.return_value = []
        assert kb.search_kb_rerank("无候选") == []
        assert predict.call_count == 3

    dataset = json.loads((BACKEND_DIR / "eval/dataset.json").read_text(encoding="utf-8"))
    questions = {case["id"]: case for case in dataset}
    trace = [{"name": "search_lab_policies", "has_error": False}]
    gpu = questions["RAG-05"]
    source = ["GPU算力设备使用规范.md · 适用范围与预约限制"]
    correct = "单次 4 小时，每周 16 小时。"
    assert evaluate_rules(gpu, correct, trace, None, None, source)["rule_pass"]
    assert not evaluate_rules(gpu, correct, trace, None, None, [])["rule_pass"]
    assert not evaluate_rules(gpu, "单次16小时，每周4小时", trace, None, None, source)["rule_pass"]
    assert not evaluate_rules(questions["RAG-04"], "没有说明，但扣5分", trace, None, None)["rule_pass"]
    print("[CI-RAG] 题库覆盖、精排阈值、来源与答案校验 PASS")


def seed_isolated_db() -> None:
    Base.metadata.create_all(bind=engine)
    ensure_ai_schema_columns(engine)
    with SessionLocal() as db:
        u1 = User(id=1, username="student1", password="x", name="测试学生", role="student")
        u2 = User(id=2, username="admin1", password="x", name="管理员", role="admin")
        db.add_all([u1, u2])
        db.flush()

        labs = [
            Lab(id=1, name="自动化实验室", location="A101", capacity=99, open_time="08:00", close_time="20:00", status=1),
            Lab(id=2, name="电子技术实验室", location="B202", capacity=36, open_time="08:30", close_time="18:30", status=1),
            Lab(id=3, name="人工智能计算实验室", location="A303", capacity=16, open_time="09:00", close_time="21:00", status=1),
            Lab(id=4, name="已关闭实验室", location="C404", capacity=50, open_time="08:00", close_time="18:00", status=0),
        ]
        db.add_all(labs)
        db.flush()

        eqs = [
            Equipment(id=1, lab_id=1, name="测试·开发主机", spec="i7", quantity=10, status=1),
            Equipment(id=2, lab_id=2, name="测试·示波器", spec="100MHz", quantity=5, status=1),
            Equipment(id=3, lab_id=3, name="测试·RTX4090", spec="24GB", quantity=4, status=1),
            Equipment(id=4, lab_id=1, name="测试·PLC控制器", spec="S7", quantity=2, status=0),
        ]
        db.add_all(eqs)
        db.commit()


async def run_all() -> None:
    check_rag()
    seed_isolated_db()
    future_day = (now_china().date() + timedelta(days=5)).strftime("%Y-%m-%d")

    # [1] JWT UTC 精确 24 小时 + 工具唯一性校验
    token = create_access_token(1)
    payload = decode_access_token(token)
    ttl = payload["exp"] - datetime.now(timezone.utc).timestamp()
    assert abs(ttl - settings.JWT_EXPIRE_HOURS * 3600) <= 5
    assert len({t.name for t in AI_TOOLS}) == len(AI_TOOLS) == 17
    dup_raised = False
    try:
        build_agent_graph(tools=[search_open_labs, search_open_labs])
    except ValueError:
        dup_raised = True
    assert dup_raised
    print("[CI-1] JWT UTC TTL + 17 工具唯一性校验 PASS")

    # [2] 规划算法 + 冲突隔离 + 跨室设备调动防重 + validate_reservation_rules 一致性
    with SessionLocal() as db:
        db.add(
            Reservation(
                user_id=1,
                lab_id=1,
                equipment_id=None,
                date=future_day,
                start_time="14:00",
                end_time="16:00",
                remark="lab_only_booking",
                status=1,
            )
        )
        db.add(
            Reservation(
                user_id=1,
                lab_id=2,
                equipment_id=2,
                date=future_day,
                start_time="10:00",
                end_time="11:00",
                remark="eq_booking",
                status=1,
            )
        )
        db.commit()

        # 2a. 容量排序：35人需求优先选36人实验室，排除关闭的50人实验室
        p_cap = plan_reservation_slots(
            db,
            resource_type="lab",
            reservation_date=future_day,
            duration_minutes=120,
            min_capacity=35,
            earliest_start="14:00",
            latest_end="18:00",
        )
        recs = p_cap["recommendations"]
        assert recs[0]["lab_id"] == 2 and recs[0]["min_capacity"] == 35
        assert all(r["lab_id"] != 4 for r in recs)

        # 2b. 冲突隔离：Lab 1 14:00-16:00 仅实验室占用时，其下设备 14:00-16:00 精确命中
        p_iso = plan_reservation_slots(
            db,
            resource_type="equipment",
            reservation_date=future_day,
            duration_minutes=120,
            lab_keyword="自动化",
            equipment_keyword="开发主机",
            preferred_start_time="14:00",
        )
        assert p_iso["recommendations"][0]["exact_match"] is True

        # 2c. 管理员调动有未来预约的设备 -> 拦截；即使强改 DB lab_id，冲突查询仍按 equipment_id 拦截
        transfer_blocked = False
        try:
            update_equipment(2, EquipmentUpdateRequest(lab_id=1), current_user=db.get(User, 2), db=db)
        except BusinessException as err:
            transfer_blocked = err.code == 400
        assert transfer_blocked

        db.get(Equipment, 2).lab_id = 1
        db.commit()
        cross_blocked = False
        try:
            validate_reservation_rules(
                db,
                lab_id=1,
                equipment_id=2,
                reservation_date=future_day,
                start_time_str="10:00",
                end_time_str="11:00",
            )
        except BusinessException:
            cross_blocked = True
        assert cross_blocked
        assert any(s["start_time"] == "10:00" for s in get_equipment_booked_slots.func(2, future_day)["booked_slots"])
        db.get(Equipment, 2).lab_id = 2
        db.commit()
    print("[CI-2] 智能规划 + 冲突隔离 + 跨室调动防重 PASS")

    # [3] 多轮任务状态 + MemorySaver + min_capacity 拦截 + Outbox 幂等 + 记忆解耦
    scripted: list[AIMessage] = []

    class _ScriptedBound:
        async def ainvoke(self, msgs):
            return scripted.pop(0)

    class _ScriptedBase:
        def bind_tools(self, tools):
            return _ScriptedBound()

    orig_model = agent_mod.get_base_chat_model
    orig_pgraph = agent_mod._persistent_graph
    agent_mod.get_base_chat_model = lambda: _ScriptedBase()
    mem_saver = MemorySaver()
    p_graph = build_agent_graph(checkpointer=mem_saver)
    agent_mod._persistent_graph = p_graph

    try:
        with SessionLocal() as db:
            sess = AiSession(user_id=1, thread_id="ci_thread_1", title="CI会话")
            db.add(sess)
            db.commit()
            sid = sess.id

        cfg = {"configurable": {"thread_id": "ci_thread_1"}, "recursion_limit": 24}
        scripted.extend(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "c1",
                            "name": "recommend_reservation_slots",
                            "args": {
                                "resource_type": "lab",
                                "reservation_date": future_day,
                                "duration_minutes": 120,
                                "min_capacity": 35,
                                "earliest_start": "14:00",
                                "latest_end": "18:00",
                            },
                        }
                    ],
                ),
                AIMessage(content="推荐方案已生成"),
            ]
        )
        r1 = await p_graph.ainvoke(
            {"messages": [{"role": "user", "content": "35人组会找空实验室"}], "user_id": 1},
            config=cfg,
        )
        rec_msg_id = _save_assistant_message(sid, build_chat_result(r1))

        with SessionLocal() as db:
            sel = (
                await select_recommendation(
                    rec_msg_id,
                    SelectRecommendationRequest(rank=1, remark="初版"),
                    db,
                    db.get(User, 1),
                )
            ).data
            d1_id = sel["messageId"]
            assert sel["reservationDraft"]["min_capacity"] == 35

        # 改时间 +30m -> 旧草稿自动 superseded
        scripted.extend(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {"id": "c2", "name": "update_active_reservation_draft", "args": {"shift_minutes": 30, "remark": "CI终版"}}
                    ],
                ),
                AIMessage(content="已顺延半小时"),
            ]
        )
        r2 = await p_graph.ainvoke(
            {"messages": [{"role": "user", "content": "往后推半小时"}], "user_id": 1},
            config=cfg,
        )
        d2_id = _save_assistant_message(sid, build_chat_result(r2))

        with SessionLocal() as db:
            # 确认旧草稿必须 400
            old_blocked = False
            try:
                await confirm_draft(d1_id, db, db.get(User, 1))
            except BusinessException as err:
                old_blocked = err.code == 400
            assert old_blocked

            # 容量缩减 -> confirm_draft 拦截
            db.get(Lab, 2).capacity = 10
            db.commit()
            cap_blocked = False
            try:
                await confirm_draft(d2_id, db, db.get(User, 1))
            except BusinessException as err:
                cap_blocked = err.code == 400 and "35 人" in err.message
            assert cap_blocked
            db.get(Lab, 2).capacity = 36
            db.commit()

        # 注入记忆写入 IntegrityError，确认预约仍必须成功 + 重复确认幂等 + Outbox 状态清空
        orig_learn = mem_mod.learn_from_confirmed_reservation
        mem_mod.learn_from_confirmed_reservation = lambda *a, **k: (_ for _ in ()).throw(
            IntegrityError("mock", {}, Exception("dup"))
        )
        try:
            with SessionLocal() as db:
                c_res1 = (await confirm_draft(d2_id, db, db.get(User, 1))).data
                c_res2 = (await confirm_draft(d2_id, db, db.get(User, 1))).data
            assert c_res1["reservation"]["id"] == c_res2["reservation"]["id"]
            assert c_res2["idempotent"] is True
        finally:
            mem_mod.learn_from_confirmed_reservation = orig_learn

        st_done = await p_graph.aget_state(cfg)
        assert st_done.values.get("active_draft") is None
        assert st_done.values.get("active_task", {}).get("stage") == "completed"
        print("[CI-3] 多轮状态 + min_capacity + 过期草稿 + Outbox幂等 + 记忆故障隔离 PASS")

        # [4] 长期记忆保护手动偏好 + 可观测性 502 错误与护栏对账
        with SessionLocal() as db:
            update_user_memory(db, 1, preferred_equipment="RTX4090", usual_duration=120)
        learn_from_confirmed_reservation_isolated(
            user_id=1,
            lab_name="电子技术实验室",
            equipment_name="测试·示波器",
            start_time="10:00",
            end_time="11:00",
            remark="临时",
        )
        with SessionLocal() as db:
            m1 = get_user_memory(db, 1)
            assert m1["preferredEquipment"] == "RTX4090" and m1["usualDuration"] == 120

        scripted.append(AIMessage(content=""))
        got_502 = False
        with SessionLocal() as db:
            try:
                await chat_endpoint(
                    ChatRequest(messages=[ChatMessage(role="user", content="空回答测试")]),
                    current_user=db.get(User, 1),
                )
            except BusinessException as err:
                got_502 = err.code == 502
        assert got_502

        col = TraceCollector(user_id=1, endpoint="chat_stream", user_query="护栏测试")
        col.finalize_from_state(
            {
                "messages": [
                    HumanMessage(content="查设备"),
                    ToolMessage(
                        content=json.dumps({"error": "lab_id 尚未通过本轮查询核实"}, ensure_ascii=False),
                        name="search_lab_equipment",
                        tool_call_id="t1",
                        status="error",
                    ),
                    ToolMessage(
                        content=json.dumps({"total": 1, "labs": [{"id": 1}]}, ensure_ascii=False),
                        name="search_open_labs",
                        tool_call_id="t2",
                    ),
                    AIMessage(content="ok"),
                ]
            }
        )
        col.save()
        with SessionLocal() as db:
            summary = get_observability_summary(db, days=7)
            assert summary["requests"]["error"] >= 1
            assert summary["tools"]["guardrailHits"] >= 1
            assert len(list_recent_traces(db, limit=5)) >= 2
        print("[CI-4] 长期记忆手动偏好保护 + 可观测性 502 & 护栏对账 PASS")
    finally:
        agent_mod.get_base_chat_model = orig_model
        agent_mod._persistent_graph = orig_pgraph

    print("\n====== CI 全隔离自动化测试套件全部 PASS！======")


if __name__ == "__main__":
    try:
        asyncio.run(run_all())
    finally:
        engine.dispose()
        _TMP_DIR.cleanup()
