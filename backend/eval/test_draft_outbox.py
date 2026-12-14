"""P0 专项回归测试：权威草稿确认幂等、单向状态机、真实业务状态回执、Outbox 故障补偿恢复。"""

import asyncio
import json
import sys
import uuid
from datetime import timedelta
from pathlib import Path

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from app.api import ai as ai_mod
from app.api.ai import (
    close_checkpointer,
    confirm_draft,
    dismiss_draft,
    init_checkpointer,
    sync_pending_outbox_for_session,
)
from app.common.exception import BusinessException
from app.database import Base, SessionLocal, engine
from app.models.ai_session import AiCheckpointOutbox, AiMessage, AiSession
from app.models.reservation import Reservation
from app.models.user import User
from app.utils.time_utils import now_china


async def main():
    Base.metadata.create_all(bind=engine)
    graph = await init_checkpointer(use_mcp=False)

    created_session_ids: list[int] = []
    created_thread_ids: list[str] = []
    created_reservation_ids: list[int] = []
    test_day = (now_china().date() + timedelta(days=15)).strftime("%Y-%m-%d")

    try:
        # ------------------------------------------------------------
        # 场景 1~4：同一草稿重复确认幂等 + 单向状态机 + 已取消预约真实状态
        # ------------------------------------------------------------
        tid1 = f"test_outbox_1_{uuid.uuid4().hex[:8]}"
        created_thread_ids.append(tid1)

        with SessionLocal() as db:
            user1 = db.get(User, 1)
            session1 = AiSession(user_id=1, thread_id=tid1, title="Outbox测试1")
            db.add(session1)
            db.flush()
            sid1 = session1.id
            created_session_ids.append(sid1)

            draft_payload = {
                "lab_id": 6,
                "lab_name": "物联网实验室",
                "equipment_id": 19,
                "equipment_name": "测试·示波器",
                "date": test_day,
                "start_time": "10:00",
                "end_time": "12:00",
                "remark": "Outbox幂等验证",
            }
            draft_msg = AiMessage(
                session_id=sid1,
                role="assistant",
                content="已整理预约草稿，请确认。",
                reservation_draft_json=json.dumps(draft_payload, ensure_ascii=False),
                draft_status="pending",
            )
            plain_msg = AiMessage(
                session_id=sid1,
                role="assistant",
                content="这是一条普通文本消息，没有草稿。",
                draft_status=None,
            )
            db.add_all([draft_msg, plain_msg])
            db.commit()
            draft_msg_id = draft_msg.id
            plain_msg_id = plain_msg.id

        # 1.1 连续确认两次同一草稿
        with SessionLocal() as db:
            u1 = db.get(User, 1)
            res_first = (await confirm_draft(draft_msg_id, db, u1)).data
        with SessionLocal() as db:
            u1 = db.get(User, 1)
            res_second = (await confirm_draft(draft_msg_id, db, u1)).data

        res_id = res_first["reservation"]["id"]
        created_reservation_ids.append(res_id)

        assert res_first["idempotent"] is False
        assert res_second["idempotent"] is True
        assert res_second["reservation"]["id"] == res_id
        assert res_first["checkpointSynced"] is True

        with SessionLocal() as db:
            res_cnt = db.query(Reservation).filter(Reservation.id == res_id).count()
            outbox_cnt = (
                db.query(AiCheckpointOutbox)
                .filter(AiCheckpointOutbox.source_message_id == draft_msg_id)
                .count()
            )
            # 原本 2 条消息 + 精确 1 条回执 = 3 条
            msg_cnt = db.query(AiMessage).filter(AiMessage.session_id == sid1).count()
        state1 = await graph.aget_state({"configurable": {"thread_id": tid1}})
        pg_msgs1 = state1.values.get("messages", [])

        print(
            f"[1] 重复确认幂等: 预约数={res_cnt}, 回执总消息数={msg_cnt}(应为3), "
            f"Outbox数={outbox_cnt}, PG记忆条数={len(pg_msgs1)}"
        )
        assert res_cnt == 1 and outbox_cnt == 1 and msg_cnt == 3 and len(pg_msgs1) == 1

        # 1.2 单向状态机：已 confirmed 禁止改为 cancelled；无草稿普通消息禁止确认
        blocked_reverse = False
        with SessionLocal() as db:
            try:
                await dismiss_draft(draft_msg_id, db, db.get(User, 1))
            except BusinessException as err:
                blocked_reverse = err.code == 400
        blocked_plain = False
        with SessionLocal() as db:
            try:
                await confirm_draft(plain_msg_id, db, db.get(User, 1))
            except BusinessException as err:
                blocked_plain = err.code == 400
        print(
            f"[2] 状态机防御: 已确认禁逆转={blocked_reverse}, 无草稿禁确认={blocked_plain}"
        )
        assert blocked_reverse and blocked_plain

        # 1.3 权威真实状态一致性：预约被取消后重放确认，必须反映真实状态 3（已取消）
        with SessionLocal() as db:
            r_obj = db.get(Reservation, res_id)
            r_obj.status = 3
            db.commit()
        with SessionLocal() as db:
            replay = (await confirm_draft(draft_msg_id, db, db.get(User, 1))).data
        print(
            f"[3] 已取消预约幂等重放: status={replay['reservation']['status']} "
            f"({replay['reservation']['statusName']}), receipt首行={replay['receipt'].splitlines()[0]}"
        )
        assert replay["reservation"]["status"] == 3
        assert "已取消" in replay["receipt"]

        # 1.4 模拟极端故障：PG 已写入成功，但 MySQL 尚未更新 synced=1 即崩溃 -> 重试补偿必须按固定 ID 去重不重复！
        with SessionLocal() as db:
            ob1 = (
                db.query(AiCheckpointOutbox)
                .filter(AiCheckpointOutbox.source_message_id == draft_msg_id)
                .first()
            )
            ob1_id = ob1.id
            ob1.synced = 0
            db.commit()
        retry_res = await sync_pending_outbox_for_session(sid1)
        state1_after = await graph.aget_state({"configurable": {"thread_id": tid1}})
        pg_msgs1_after = state1_after.values.get("messages", [])
        print(
            f"[4] 模拟 PG 写入后 MySQL 断电重试: retry={retry_res}, "
            f"PG 记忆条数={len(pg_msgs1_after)}(应严格为1), msg_id={pg_msgs1_after[0].id}"
        )
        assert len(pg_msgs1_after) == 1
        assert pg_msgs1_after[0].id == f"outbox_{ob1_id}"

        # ------------------------------------------------------------
        # 场景 5：模拟 Checkpointer 同步失败 -> Outbox 保持 synced=0 -> 下轮补偿恢复
        # ------------------------------------------------------------
        tid2 = f"test_outbox_2_{uuid.uuid4().hex[:8]}"
        created_thread_ids.append(tid2)

        with SessionLocal() as db:
            session2 = AiSession(user_id=1, thread_id=tid2, title="Outbox补偿测试")
            db.add(session2)
            db.flush()
            sid2 = session2.id
            created_session_ids.append(sid2)

            draft_msg2 = AiMessage(
                session_id=sid2,
                role="assistant",
                content="已整理预约草稿2，请确认。",
                reservation_draft_json=json.dumps(
                    {
                        "lab_id": 6,
                        "lab_name": "物联网实验室",
                        "equipment_id": 19,
                        "equipment_name": "测试·示波器",
                        "date": test_day,
                        "start_time": "14:00",
                        "end_time": "16:00",
                        "remark": "Outbox故障补偿验证",
                    },
                    ensure_ascii=False,
                ),
                draft_status="pending",
            )
            db.add(draft_msg2)
            db.commit()
            draft_msg2_id = draft_msg2.id

        # 故意注入 Checkpointer 瞬时故障
        orig_aupdate = graph.aupdate_state

        async def broken_aupdate(*args, **kwargs):
            raise RuntimeError("模拟 PostgreSQL Checkpointer 瞬时故障")

        graph.aupdate_state = broken_aupdate
        try:
            with SessionLocal() as db:
                res_fail_sync = (
                    await confirm_draft(draft_msg2_id, db, db.get(User, 1))
                ).data
            created_reservation_ids.append(res_fail_sync["reservation"]["id"])
            assert res_fail_sync["checkpointSynced"] is False
            with SessionLocal() as db:
                ob = (
                    db.query(AiCheckpointOutbox)
                    .filter(AiCheckpointOutbox.source_message_id == draft_msg2_id)
                    .first()
                )
                assert ob is not None and ob.synced == 0
            # 持续故障时调用补偿，必须返回 pending_contents 供本轮上下文兜底注入
            still_fail = await sync_pending_outbox_for_session(sid2)
            assert still_fail["pending"] == 1 and len(still_fail["pending_contents"]) == 1
            print(
                f"[5] 模拟 PG 持续故障: checkpointSynced=False, Outbox synced=0, "
                f"上下文兜底回执条数={len(still_fail['pending_contents'])}"
            )
        finally:
            # 恢复 Checkpointer
            graph.aupdate_state = orig_aupdate

        # 模拟下一轮对话前自动补偿同步
        comp = await sync_pending_outbox_for_session(sid2)
        state2 = await graph.aget_state({"configurable": {"thread_id": tid2}})
        pg_msgs2 = [m.content for m in state2.values.get("messages", [])]
        with SessionLocal() as db:
            ob_after = (
                db.query(AiCheckpointOutbox)
                .filter(AiCheckpointOutbox.source_message_id == draft_msg2_id)
                .first()
            )
            assert ob_after.synced == 1
        print(
            f"[6] PG 恢复后自动补偿: comp={comp}, PG 记忆已补回条数={len(pg_msgs2)}, "
            f"首行={pg_msgs2[0].splitlines()[0]}"
        )
        assert comp["synced"] == 1 and comp["pending"] == 0 and len(pg_msgs2) == 1

        print("\n====== 全部 6 项 P0/P1 Outbox 幂等消费与故障补偿回归测试 PASS！======")
    finally:
        # 精确清理测试数据
        with SessionLocal() as db:
            if created_reservation_ids:
                db.query(Reservation).filter(
                    Reservation.id.in_(created_reservation_ids)
                ).delete(synchronize_session=False)
            if created_session_ids:
                db.query(AiSession).filter(
                    AiSession.id.in_(created_session_ids)
                ).delete(synchronize_session=False)
            db.commit()
        if ai_mod._pg_pool is not None:
            saver = AsyncPostgresSaver(ai_mod._pg_pool)
            for tid in created_thread_ids:
                await saver.adelete_thread(tid)
        await close_checkpointer()


if __name__ == "__main__":
    asyncio.run(main())
