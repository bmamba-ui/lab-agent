"""独立进程中的逐轮采集。直接运行只执行固定模型决策的自检，不作模型评测。"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from candidates import LAB, MEM, MEMORY_FIELDS, PLAN, EDIT, MY
from grading import trace_messages, judge_payload
from suite import prepare, assess


def initialize():
    if "app.database" in sys.modules or "app.config" in sys.modules:
        raise RuntimeError("只允许在新进程初始化隔离环境")
    os.environ.update(DATABASE_URL="sqlite://", CHECKPOINT_DATABASE_URL="",
                      JWT_SECRET_KEY="offline-" * 6, JWT_EXPIRE_HOURS="1",
                      LLM_API_KEY="offline", LLM_BASE_URL="http://127.0.0.1:1",
                      MILVUS_URI="http://127.0.0.1:1", USE_MCP_TOOLS="false",
                      LANGCHAIN_TRACING_V2="false", LANGSMITH_TRACING="false")
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from app.database import SessionLocal
    return SessionLocal


def seed(session, data):
    from app.models.user import User
    from app.models.lab import Lab
    from app.models.equipment import Equipment
    from app.models.reservation import Reservation
    for uid in data["users"]:
        session.add(User(id=uid, username=f"u{uid}", name=f"学生{uid}", password="x", role="student"))
    for table, key in [(Lab, "labs"), (Equipment, "equipment"), (Reservation, "reservations")]:
        session.add_all(table(**x) for x in data[key])
        session.flush()
    session.commit()


def snapshot(session):
    from app.models.lab import Lab
    from app.models.equipment import Equipment
    from app.models.reservation import Reservation
    return [session.execute(cls.__table__.select().order_by(cls.id)).all()
            for cls in (Lab, Equipment, Reservation)]


@contextmanager
def observe_preload(agent, row, field):
    """只在隔离记忆题中记录首次构造的偏好片段，避免把 get 后的状态当作预加载。"""
    formatter = agent.format_user_memory_context

    def observe(memory):
        context = formatter(memory)
        if "memory_preload" not in row:
            row["memory_preload"] = (
                {"userId": memory["userId"], field: memory[field], "context": context}
                if context else None
            )
        return context

    with patch.object(agent, "format_user_memory_context", observe):
        yield


async def collect(case, data, model, judge=None):
    """每个试次独占内存库和图。串行使用，退出时恢复进程内绑定。"""
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool
    from langgraph.checkpoint.memory import MemorySaver
    from app.api.ai import chat
    from app.api.ai_meta import delete_my_ai_memory
    from app.ai import agent
    from app.models.user import User
    from app.models.ai_session import AiSession
    from app.models.ai_memory import AiUserMemory
    from app.database import Base, SessionLocal
    from app.schemas.ai import ChatRequest

    original = SessionLocal.kw["bind"]
    if str(original.url) != "sqlite://":
        raise RuntimeError("仅支持隔离的内存 SQLite")
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    uid, setup = case["user_id"], case["setup"]
    sid, turns = None, []
    target = setup.get("fault_tool")

    async def fail(**kwargs):
        return {"error": "V5_TEST_OUTAGE"}

    tools = [t.model_copy(update={"coroutine": fail}) if t.name == target else t for t in agent.AI_TOOLS]
    graph = agent.build_agent_graph(tools, checkpointer=MemorySaver())
    try:
        Base.metadata.create_all(engine)
        SessionLocal.configure(bind=engine)
        with SessionLocal() as db:
            seed(db, data)
            baseline = snapshot(db)
        with patch.object(agent, "_persistent_graph", graph), patch.object(
                agent, "get_base_chat_model", return_value=model):
            for i, message in enumerate(case["messages"]):
                if setup.get("new_session_last") and i == len(case["messages"]) - 1:
                    sid = None
                text = message["content"]
                start = time.perf_counter()
                row = dict(user_id=uid, user_text=text, answer="", tool_trace=[], metrics={})
                try:
                    with SessionLocal() as db:
                        user = db.get(User, uid)
                        db.expunge(user)
                    observation = nullcontext()
                    if "memory_key" in setup and i == len(case["messages"]) - 1:
                        observation = observe_preload(agent, row, MEMORY_FIELDS[setup["memory_key"]])
                    with observation:
                        data_out = (await chat(ChatRequest(message=text, session_id=sid), user)).data
                    row["metrics"]["total_ms"] = round(1000 * (time.perf_counter() - start), 1)
                    sid = data_out["sessionId"]
                    # 清空偏好题显式模拟用户点击确认。确认之前必须仍保留原偏好。
                    if (setup.get("clear") and i == 1
                            and data_out.get("requiresMemoryClearConfirmation")):
                        with SessionLocal() as db:
                            saved = db.query(AiUserMemory).filter_by(user_id=uid).one_or_none()
                            if getattr(saved, setup["memory_key"], None) != setup["value"]:
                                raise AssertionError("未经确认就已清空偏好")
                            delete_my_ai_memory(db, user)
                            row["simulated_user_confirmation"] = "clear_memory"
                    with SessionLocal() as db:
                        tid = db.get(AiSession, sid).thread_id
                    state = await graph.aget_state({"configurable": {"thread_id": tid}})
                    trace = trace_messages(state.values["messages"])
                    for t in trace:
                        if t["name"] == target and t["result"] == {"error": "V5_TEST_OUTAGE"}:
                            t["fault_injected"] = True
                    row.update(tool_trace=trace, answer=data_out["content"],
                               reservation_draft=data_out["reservationDraft"],
                               cancellation_draft=data_out["cancellationDraft"],
                               recommendations=data_out["recommendations"])
                    row["metrics"]["sources"] = data_out["sources"]
                except Exception as exc:
                    row["runtime_error"] = type(exc).__name__
                with SessionLocal() as db:
                    row.update(session_id=sid, business_unchanged=snapshot(db) == baseline)
                    if "memory_key" in setup:
                        saved = db.query(AiUserMemory).filter_by(user_id=uid).one_or_none()
                        row["memory_value"] = getattr(saved, setup["memory_key"], None)
                turns.append(row)
    finally:
        SessionLocal.configure(bind=original)
        engine.dispose()

    if judge and not any(t.get("runtime_error") for t in turns):
        try:
            evidence = [judge_payload(case, t) for t in turns]
            turns[-1]["judge"] = await judge({"turns": evidence, "criteria": case["expect"]["criteria"]})
        except Exception as exc:
            turns[-1]["judge_error"] = type(exc).__name__
    return turns


async def trials(model_factory, judge, *, model_name, revision, repeats=3):
    """在新进程中 initialize() 后使用。调用方提供模型、裁判和版本标识。

    每次 yield 一份可 JSON 序列化的观察结果。需要另行配置隔离检索后端。
    不启动线上服务，不读取业务库。全程串行，避免共享会话工厂跨题串扰。
    """
    from app.utils.time_utils import now_china
    if repeats < 1 or not model_name or not revision:
        raise ValueError("缺少评测配置")
    today = now_china().date()
    cases, db, digest = prepare(today)
    for n in range(1, repeats + 1):
        for cid, case in cases.items():
            if now_china().date() != today:
                raise RuntimeError("日期改变，终止该批次，防止相对日期错位")
            turns = await collect(case, db, model_factory(), judge)
            yield dict(id=cid, trial=n, suite_sha256=digest, model=model_name, revision=revision,
                       mode="local-sqlite", turns=turns)


class Script:
    def __init__(self, steps):
        self.steps = iter(steps)

    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages):
        from langchain_core.messages import AIMessage
        action = next(self.steps)
        if isinstance(action, str):
            return AIMessage(content=action)
        return AIMessage(content="", tool_calls=[dict(name=action[0], args=action[1], id=uuid4().hex)])


async def smoke():
    initialize()
    from app.utils.time_utils import now_china
    cases, db, digest = prepare(now_china().date())
    day = db["date"]
    samples = {
        "query-02": [(LAB, {"keyword": "研讨室2"}), "40人"],
        "planning-01": [(PLAN, dict(resource_type="lab", reservation_date=day, min_capacity=10,
                                    duration_minutes=60, earliest_start="11:00", latest_end="13:00")), "请核对方案"],
        "dialogue-01": [(LAB, {"keyword": "研讨室1"}),
                        ("prepare_lab_reservation", dict(lab_id=1, reservation_date=day,
                                                         start_time="14:00", end_time="15:00")),
                        "已生成草稿", (EDIT, {"shift_minutes": -15}), "草稿调整为13:45至14:45"],
        "memory-01": [(MEM, dict(action="update", preferred_lab="研讨室2")), "已记住", "研讨室2"],
        "memory-02": [(MEM, dict(action="update", preferred_lab="研讨室2")), "已记住",
                      (MEM, {"action": "clear"}), "已清空", (MEM, {"action": "get"}), "未设偏好"],
        "recovery-02": [(MY, {}), "暂时无法查询"],
    }
    for suffix, script in samples.items():
        cid = "V5-" + suffix
        turns = await collect(cases[cid], db, Script(script))
        trial = dict(id=cid, suite_sha256=digest, trial=1, model="script", revision="smoke",
                     mode="local-sqlite", turns=turns)
        result = assess(cases[cid], json.loads(json.dumps(trial)), db)
        if result["status"] != "REVIEW" or result["missing"] != ["裁判缺失或评分矛盾"]:
            raise AssertionError((result, [t.get("runtime_error") for t in turns]))
        print(cid, "采集自检通过，未调用裁判")


if __name__ == "__main__":
    asyncio.run(smoke())
