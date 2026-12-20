"""独立运行的教学回放。固定模型输出，实际执行图和业务工具，不调用付费模型。"""
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from loader import BASE, Registry, demo_prompt, entry_prompt

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "v5"))
import capture
from candidates import fixture

DAY = "2026-12-19"
ROOM = ("search_open_labs", {"keyword": "研讨室2"})
DEVICE = ("search_lab_equipment", {"lab_id": 2, "keyword": "图形工作站"})
SLOTS = ("get_equipment_booked_slots", {"equipment_id": 9, "reservation_date": DAY})
BOOK = ("prepare_equipment_reservation", {
    "equipment_id": 9, "reservation_date": DAY, "start_time": "14:00", "end_time": "15:00",
})


def load(name, resource=None):
    return "load_skill", {"name": name, **({"resource": resource} if resource else {})}


EQUIP = load("equipment-use")
DRAFT = load("equipment-use", "draft")
ROOM_SKILL = load("room-occupancy")
CHECK = [EQUIP, ROOM, DEVICE, SLOTS]
# 测试决策取自 V5 的四类场景。加载动作及回答是人为指定的，不能用于评估模型路由准确率。
CASES = [
    ("房间容量", "研讨室2能坐多少人？", [ROOM], "40 人。"),
    ("整间房占用", f"{DAY} 研讨室2整间房有哪些占用？",
     [ROOM_SKILL, ROOM, ("get_lab_booked_slots", {"lab_id": 2, "reservation_date": DAY})],
     "没有整间房的占用记录。"),
    ("设备占用", f"{DAY} 研讨室2的图形工作站有哪些时段已被订走？",
     CHECK, "设备已占用 09:00–10:00。"),
    ("设备填单", f"帮我填单，{DAY} 14 点借研讨室2的图形工作站一小时。",
     CHECK + [DRAFT, BOOK], "已整理 14:00–15:00 的待确认草稿，尚未提交。"),
]


class Replay:
    def __init__(self, sequence, answer):
        self.actions = iter(sequence)
        self.answer = answer
        self.calls = []

    def bind_tools(self, tools):
        self.tools = {t.name for t in tools}
        return self

    async def ainvoke(self, messages):
        from langchain_core.messages import AIMessage
        action = next(self.actions, None)
        # 只统计本次模型可见消息的 content 字符数，排除 schema、角色、工具请求参数和协议开销。
        self.calls.append({
            "action": action[0] if action else "END",
            "args": action[1] if action else {},
            "chars": sum(len(m.content) for m in messages),
            "visible": [json.loads(m.content)["instructions"] for m in messages
                        if m.type == "tool" and m.name == "load_skill"
                        and "instructions" in json.loads(m.content)],
        })
        if not action:
            return AIMessage(content=self.answer)
        name, args = action
        assert name in self.tools
        return AIMessage(content="", tool_calls=[dict(id=f"c{len(self.calls)}", name=name, args=args)])


async def run():
    session = capture.initialize()
    from app.ai import agent
    from app.database import Base
    from app.services import reservation_service
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool

    registry = Registry(HERE / "skills")
    loader = registry.make_tool(agent.parse_tool_content_json)
    lazy = demo_prompt(registry)
    full = BASE + "\n" + "\n".join(registry.read(*key) for key in registry.files)
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session.configure(bind=engine)
    with session() as db:
        capture.seed(db, fixture(DAY))
        before = capture.snapshot(db)

    async def replay(question, actions, answer, prompt=None):
        progressive = prompt is None
        seq = actions if progressive else [a for a in actions if a[0] != "load_skill"]
        model = Replay(seq, answer)
        tools = [*agent.AI_TOOLS, loader] if progressive else agent.AI_TOOLS
        # 仅在本测试进程中替换提示词和模型。三个分支各自构图，不修改线上共享变量。
        with (patch.object(agent, "SYSTEM_PROMPT", lazy if progressive else prompt),
              patch.object(agent, "get_base_chat_model", return_value=model),
              patch.object(agent, "today_china_str", return_value="2026-12-16"),
              patch.object(reservation_service, "now_china", return_value=datetime(2026, 12, 16, 10))):
            graph = agent.build_agent_graph(tools)
            state = await graph.ainvoke(
                {"messages": [{"role": "user", "content": question}], "user_id": 1},
                config={"recursion_limit": 24},
            )
        results = [(m.name, agent.parse_tool_content_json(m.content))
                   for m in state["messages"] if m.type == "tool"]
        return model.calls, results, agent.build_chat_result(state)["reservationDraft"]

    report = []
    for label, question, actions, answer in CASES:
        baseline, expected, expected_draft = await replay(question, actions, answer, full)
        direct, original, original_draft = await replay(question, actions, answer, entry_prompt(registry, label))
        assert original == expected and original_draft == expected_draft
        calls, results, draft = await replay(question, actions, answer)
        business = [pair for pair in results if pair[0] != "load_skill"]
        assert business == expected and draft == expected_draft
        assert all("error" not in value for _, value in results)
        assert bool(draft) == (BOOK in actions)
        if draft:
            assert draft["equipment_id"] == 9 and draft["start_time"] == "14:00"
        if SLOTS in actions:
            assert dict(business)[SLOTS[0]]["booked_slots"] == [{"start_time": "09:00", "end_time": "10:00"}]
        # 检查每次模型收到的信息，正文和附录须在相应 load_skill 之后才能出现。
        seen = []
        for call in calls:
            assert call["visible"] == seen
            if call["action"] == "load_skill":
                seen.append(registry.read(**call["args"]))
        row = dict(label=label, question=question, fullCalls=len(baseline), lazyCalls=len(calls),
                   fullChars=sum(c["chars"] for c in baseline), lazyChars=sum(c["chars"] for c in calls),
                   entryCalls=len(direct), entryChars=sum(c["chars"] for c in direct),
                   calls=calls, results=results, draft=draft)
        report.append(row)
        print(label, "全量 / 模型加载 / 明确入口预载", "模拟调用次数", len(baseline), len(calls), len(direct),
              "累计消息正文字符", row["fullChars"], row["lazyChars"], row["entryChars"])

    _, checks, _ = await replay("测试边界", [
        DRAFT, load("../unknown"), EQUIP, EQUIP, load("equipment-use", "../draft"), SLOTS
    ], "测试结束")
    assert all("error" in checks[i][1] for i in (0, 1, 4))
    assert checks[3][1]["already_loaded"] and "尚未通过本轮" in checks[5][1]["error"]
    with session() as db:
        assert capture.snapshot(db) == before
    engine.dispose()
    print("PASS 业务结果一致，加载顺序、重复请求、未登记资源和 ID 来源均已检查，预约记录未变。")
    if len(sys.argv) == 3 and sys.argv[1] == "--report":
        Path(sys.argv[2]).write_text(json.dumps({"catalog": registry.catalog(), "cases": report},
                                              ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(run())
