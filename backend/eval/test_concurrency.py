import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from app.api.reservation import create_reservation
from app.common.exception import BusinessException
from app.database import SessionLocal
from app.models.reservation import Reservation
from app.models.user import User
from app.schemas.reservation import ReservationCreateRequest
from app.utils.time_utils import now_china

TEST_DATE = (now_china().date() + timedelta(days=14)).strftime("%Y-%m-%d")
CONCURRENCY = 5
barrier = Barrier(CONCURRENCY)


def try_book(worker_idx: int):
    with SessionLocal() as db:
        user = db.get(User, 1)
        req = ReservationCreateRequest(
            lab_id=6,
            equipment_id=19,
            date=TEST_DATE,
            start_time="10:00",
            end_time="12:00",
            remark=f"并发压测-{worker_idx}",
        )
        # 所有 5 个线程在这里齐步起跑，同一毫秒发起抢约
        barrier.wait()
        try:
            res = create_reservation(
                data=req, idempotency_key=None, current_user=user, db=db
            )
            return ("SUCCESS", res.data["id"])
        except BusinessException as err:
            db.rollback()
            return ("BLOCKED", err.message)


def main():
    with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        results = list(pool.map(try_book, range(1, CONCURRENCY + 1)))

    successes = [r for r in results if r[0] == "SUCCESS"]
    blocked = [r for r in results if r[0] == "BLOCKED"]
    print("5 并发抢约结果:", results)
    print(f"成功数: {len(successes)}，拦截数: {len(blocked)}")

    # 仅精确清理本次压测创建的预约记录，避免误删任何已有业务数据
    created_ids = [r[1] for r in successes]
    if created_ids:
        with SessionLocal() as db:
            db.query(Reservation).filter(Reservation.id.in_(created_ids)).delete(
                synchronize_session=False
            )
            db.commit()

    assert (
        len(successes) == 1
    ), f"发生并发超订！应只有 1 条成功，实际 {len(successes)} 条"
    assert len(blocked) == CONCURRENCY - 1
    print("====== 5 并发防超订验收 PASS！（精确 1 成功 4 拦截）======")


if __name__ == "__main__":
    main()
