"""智能预约规划（Constraint-Based Slot & Resource Planner）专项自动化验证。

全动态未来日期 + 自建自清理冲突固件，永不因日期过期而静默跳过任何断言。

验证覆盖：
[1] 跨实验室设备规划（RTX4090，下午 2 小时）：自动过滤维修设备与关闭实验室，跨多室召回
[2] 容量约束 + 空间最贴合排序（>=35人组会）：排除容量不足与关闭实验室，优先匹配最贴合容量
[3] 时段冲突自动绕开 + 最近首尾相接备选（期望 15:00，但 14:00-16:00 已被占用）
[4] 实验室与设备冲突隔离（实验室 14:00-16:00 已占，同室设备 14:00-16:00 仍精确命中）
[5] 全量推荐结果与 validate_reservation_rules 单一事实来源 100% 一致性核验
[6] 确定性 ID 溯源护栏联动：放行本轮规划返回的真实 ID，严格拦截伪造 ID
[7] 当天分钟级回退（09:01 时请求 09:05-10:05 60分钟）：不因 15 分钟刻度取整而漏召回，同时常规请求仍优先对齐刻度
"""

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from langchain_core.messages import HumanMessage, ToolMessage

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.ai.agent import _check_verified_id
from app.database import SessionLocal
from app.models.reservation import Reservation
from app.services import reservation_planner as planner_mod
from app.services.reservation_planner import plan_reservation_slots
from app.services.reservation_service import validate_reservation_rules
from app.utils.time_utils import now_china


def main():
    future_day = (now_china().date() + timedelta(days=3)).strftime("%Y-%m-%d")
    conflict_date = (now_china().date() + timedelta(days=5)).strftime("%Y-%m-%d")
    all_recs_to_verify = []
    created_fixture_id: int | None = None

    try:
        with SessionLocal() as db:
            # 自建独立冲突固件：自动化实验室在 conflict_date 14:00-16:00 仅预约实验室被占
            fixture = Reservation(
                user_id=1,
                lab_id=1,
                equipment_id=None,
                date=conflict_date,
                start_time="14:00",
                end_time="16:00",
                remark="test_planner_conflict_fixture",
                status=0,
            )
            db.add(fixture)
            db.commit()
            created_fixture_id = fixture.id

            # [1] 跨实验室设备规划：后 3 天下午用 2 小时 RTX4090
            r1 = plan_reservation_slots(
                db,
                resource_type="equipment",
                reservation_date=future_day,
                duration_minutes=120,
                equipment_keyword="RTX4090",
                earliest_start="13:00",
                latest_end="18:00",
                limit=5,
            )
            recs1 = r1["recommendations"]
            print(
                f"[1] 跨室 RTX4090 规划({future_day} 下午 2h): 命中 {len(recs1)} 个方案 -> "
                + ", ".join(
                    f"{x['lab_name']}({x['start_time']}-{x['end_time']})" for x in recs1
                )
            )
            assert len(recs1) >= 3, "应跨至少 3 个开放实验室找到可用 RTX4090"
            assert all("RTX4090" in x["equipment_name"] for x in recs1)
            assert all(
                x["start_time"] >= "13:00" and x["end_time"] <= "18:00" for x in recs1
            )
            all_recs_to_verify.extend(recs1)

            # [2] 容量约束 + 空间最贴合排序：35 人组会用 2 小时
            r2 = plan_reservation_slots(
                db,
                resource_type="lab",
                reservation_date=future_day,
                duration_minutes=120,
                min_capacity=35,
                earliest_start="14:00",
                latest_end="18:00",
                limit=5,
            )
            recs2 = r2["recommendations"]
            print(
                f"[2] >=35人实验室规划({future_day} 下午 2h): "
                + ", ".join(f"{x['lab_name']}(容量{x['capacity']})" for x in recs2)
            )
            assert len(recs2) >= 2
            assert all(x["capacity"] >= 35 for x in recs2)
            assert all(x["lab_id"] != 13 for x in recs2)
            caps = [x["capacity"] for x in recs2]
            assert caps[0] < 99, f"应优先推荐容量更贴合的实验室，实际排序容量: {caps}"
            all_recs_to_verify.extend(recs2)

            # [3] 冲突绕开 + 最近首尾相接推荐（动态未来日期，永不跳过）
            r3 = plan_reservation_slots(
                db,
                resource_type="lab",
                reservation_date=conflict_date,
                duration_minutes=120,
                lab_keyword="自动化实验室",
                preferred_start_time="15:00",
                limit=3,
            )
            recs3 = r3["recommendations"]
            print(
                f"[3] 冲突绕开备选(自动化实验室 {conflict_date} 期望 15:00 2h): "
                + ", ".join(
                    f"{x['start_time']}-{x['end_time']}(偏移{x['time_shift_minutes']}m)"
                    for x in recs3
                )
            )
            assert len(recs3) >= 1
            for x in recs3:
                assert not (x["start_time"] < "16:00" and x["end_time"] > "14:00")
            assert recs3[0]["time_shift_minutes"] == 60
            all_recs_to_verify.extend(recs3)

            # [4] 冲突隔离：自动化实验室 14:00-16:00 仅实验室被占，预约开发主机同一时段应精确命中
            r4 = plan_reservation_slots(
                db,
                resource_type="equipment",
                reservation_date=conflict_date,
                duration_minutes=120,
                lab_keyword="自动化实验室",
                equipment_keyword="开发主机",
                preferred_start_time="14:00",
                limit=2,
            )
            recs4 = r4["recommendations"]
            print(
                f"[4] 冲突隔离验证(自动化实验室·开发主机 {conflict_date} 期望 14:00 2h): "
                f"{recs4[0]['start_time']}-{recs4[0]['end_time']}, exact={recs4[0]['exact_match']}"
            )
            assert recs4[0]["exact_match"] is True
            assert recs4[0]["start_time"] == "14:00" and recs4[0]["end_time"] == "16:00"
            all_recs_to_verify.extend(recs4)

            # [5] 与 validate_reservation_rules 单一事实来源 100% 一致性核验
            for rec in all_recs_to_verify:
                validate_reservation_rules(
                    db,
                    lab_id=rec["lab_id"],
                    equipment_id=rec["equipment_id"],
                    reservation_date=rec["date"],
                    start_time_str=rec["start_time"],
                    end_time_str=rec["end_time"],
                    remark="planner consistency check",
                    for_update=False,
                )
            print(
                f"[5] 规则一致性核验: 共 {len(all_recs_to_verify)} 条推荐方案全部通过 validate_reservation_rules (100%)"
            )

            # [6] 确定性 ID 溯源护栏联动验证
            sample_rec = recs1[0]
            planner_tool_msg = ToolMessage(
                content=json.dumps({"recommendations": [sample_rec]}, ensure_ascii=False),
                name="recommend_reservation_slots",
                tool_call_id="tc_plan_1",
            )
            fake_state = {
                "messages": [HumanMessage(content="按推荐约一下"), planner_tool_msg]
            }
            ok_req = SimpleNamespace(
                state=fake_state,
                tool_call={
                    "id": "tc_prep_ok",
                    "name": "prepare_equipment_reservation",
                    "args": {"equipment_id": sample_rec["equipment_id"]},
                },
            )
            assert _check_verified_id(ok_req) is None
            bad_req = SimpleNamespace(
                state=fake_state,
                tool_call={
                    "id": "tc_prep_bad",
                    "name": "prepare_equipment_reservation",
                    "args": {"equipment_id": 999},
                },
            )
            blocked = _check_verified_id(bad_req)
            assert blocked is not None and blocked.status == "error"
            print(
                f"[6] 确定性 ID 护栏联动: 真实 equipment_id={sample_rec['equipment_id']} 放行=True, "
                f"伪造 ID=999 拦截=True"
            )

            # [7] 当天分钟级回退测试：模拟当天 09:01，窗口 09:05-10:05 需连续 60 分钟
            sim_day = (now_china().date() + timedelta(days=7)).strftime("%Y-%m-%d")
            sim_now = datetime.strptime(f"{sim_day} 09:01:00", "%Y-%m-%d %H:%M:%S")
            orig_now = planner_mod.now_china
            planner_mod.now_china = lambda: sim_now
            try:
                r7_exact = plan_reservation_slots(
                    db,
                    resource_type="lab",
                    reservation_date=sim_day,
                    duration_minutes=60,
                    lab_keyword="自动化实验室",
                    earliest_start="09:05",
                    latest_end="10:05",
                    limit=1,
                )
                assert len(r7_exact["recommendations"]) == 1, f"分钟级回退失败: {r7_exact}"
                rec7 = r7_exact["recommendations"][0]
                assert rec7["start_time"] == "09:05" and rec7["end_time"] == "10:05"

                r7_aligned = plan_reservation_slots(
                    db,
                    resource_type="lab",
                    reservation_date=sim_day,
                    duration_minutes=60,
                    lab_keyword="自动化实验室",
                    limit=1,
                )
                assert r7_aligned["recommendations"][0]["start_time"] == "09:30" or r7_aligned["recommendations"][0]["start_time"] == "09:15"
            finally:
                planner_mod.now_china = orig_now
            print(
                f"[7] 当天分钟级回退: 09:01 查 09:05-10:05 命中={rec7['start_time']}-{rec7['end_time']}, "
                f"无窄窗时对齐起点={r7_aligned['recommendations'][0]['start_time']}"
            )

        print("\n====== 全部 7 项智能预约规划专项验证 PASS（0 跳过）！======")
    finally:
        if created_fixture_id is not None:
            with SessionLocal() as db:
                db.query(Reservation).filter(
                    Reservation.id == created_fixture_id
                ).delete(synchronize_session=False)
                db.commit()


if __name__ == "__main__":
    main()
