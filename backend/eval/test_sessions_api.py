import asyncio
import sys
from pathlib import Path

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from app.api.ai import (
    chat,
    close_checkpointer,
    delete_ai_session,
    get_ai_session_messages,
    init_checkpointer,
    list_ai_sessions,
)
from app.common.exception import BusinessException
from app.database import SessionLocal
from app.models.user import User
from app.schemas.ai import ChatRequest


async def main():
    await init_checkpointer()
    session_id = None
    try:
        with SessionLocal() as db:
            user1 = db.get(User, 1)
            user4 = db.get(User, 4)

        # 1. 第 1 轮：不传 session_id，只传单句 message -> 自动建会话并起标题
        r1 = await chat(
            ChatRequest(message="机器人实验室平时几点开放？"),
            current_user=user1,
        )
        d1 = r1.data
        session_id = d1["sessionId"]
        print(
            f"[1] 自动建会话成功: sessionId={session_id}, title={d1['sessionTitle']!r}"
        )
        print(f"    第1轮回答: {d1['content'][:80]}")

        # 2. 第 2 轮：只传 session_id + 单句指代（不传历史）-> 从 PG 读档恢复记忆
        r2 = await chat(
            ChatRequest(
                session_id=session_id,
                message="好的，那帮我仅预约这个实验室，后天上午10点到12点。",
            ),
            current_user=user1,
        )
        d2 = r2.data
        print(
            f"[2] 第2轮记忆恢复成功: messageId={d2['messageId']}, draft={d2['reservationDraft']}"
        )
        assert d2["reservationDraft"] is not None, "第2轮应生成机器人实验室预约草稿"
        assert d2["reservationDraft"]["lab_id"] == 10, "应从记忆认出机器人实验室(id=10)"

        # 3. 查 MySQL 会话列表与消息气泡还原
        with SessionLocal() as db:
            sessions = list_ai_sessions(db=db, current_user=user1).data
            assert any(
                s["id"] == session_id for s in sessions
            ), "会话列表中应包含新会话"
            detail = get_ai_session_messages(
                session_id=session_id, db=db, current_user=user1
            ).data
            msgs = detail["messages"]
            print(
                f"[3] MySQL 还原气泡数: {len(msgs)} 条（最后一条 draftStatus={msgs[-1]['draftStatus']}）"
            )
            assert len(msgs) == 4, f"应有4条气泡(2轮user+assistant)，实际 {len(msgs)}"

            # 4. 越权防御：用户 4 尝试读取用户 1 的会话，必须被拦掉
            blocked = False
            try:
                get_ai_session_messages(
                    session_id=session_id, db=db, current_user=user4
                )
            except BusinessException as err:
                blocked = err.code == 404
            print(
                f"[4] 越权访问拦截（user4 -> user1 会话）: {'PASS (404拦截)' if blocked else 'FAIL'}"
            )
            assert blocked, "必须拦截其他用户访问！"

        # 5. 删除测试会话（双库同步清理）
        with SessionLocal() as db:
            await delete_ai_session(session_id=session_id, db=db, current_user=user1)
        print("[5] 删除会话 + 双库清理完成")
        print("\n====== 全部 5 项后端会话持久化验收 PASS！======")
    finally:
        await close_checkpointer()


if __name__ == "__main__":
    asyncio.run(main())
