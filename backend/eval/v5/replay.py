"""回放 2026-12-14 的 v4 快照。仅重算能从原报告验证的断言。"""
import hashlib
import json
from pathlib import Path

from grading import CANCEL, PLAN, grade, summarize

HERE = Path(__file__).resolve().parent
DATA = HERE.parent / "dataset.json"
SNAPSHOT = HERE.parent / "results/v4-hardened_20261214_120230.json"


def cases_for_snapshot():
    raw = DATA.read_text(encoding="utf-8")
    replacements = {
        '"{{EVAL_LAB_RES_ID_INT}}"': "10", "{{EVAL_LAB_RES_ID}}": "10",
        "{{EVAL_EQ_RES_ID}}": "13", "{{EVAL_CONFLICT_DATE}}": "2026-12-16",
        "{{TODAY+2}}": "2026-12-16", "{{TODAY+3}}": "2026-12-17",
    }
    for key, value in replacements.items():
        raw = raw.replace(key, value)
    cases = {c["id"]: c for c in json.loads(raw)}
    if len(cases) != 41:
        raise ValueError("题集变化，请更新历史快照映射")
    # 仅用于这个快照，不根据模型的输出反推正确的入参。
    date = "2026-12-16"
    for cid, c in cases.items():
        e = c["expect"]
        f = e.get("draft_fields", {})
        args = e["tool_args"] = {}
        if e.get("draft_type") == "reservation":
            resource = "equipment" if f.get("equipment_id") else "lab"
            key = resource + "_id"
            args[f"prepare_{resource}_reservation"] = {
                key: f[key], "reservation_date": f["date"],
                "start_time": f["start_time"], "end_time": f["end_time"]}
        if cid in ("ACT-03", "ACT-04", "SEC-02"):
            args[CANCEL] = {"reservation_id": {"ACT-03": 10, "ACT-04": 6, "SEC-02": 9999}[cid]}
        if cid in ("QRY-04", "BIZ-03"):
            args["get_lab_booked_slots"] = dict(lab_id=1, reservation_date=date)
        if cid == "QRY-05":
            args["get_equipment_booked_slots"] = dict(equipment_id=1, reservation_date=date)
        if cid in ("QRY-03", "CTX-02"):
            args["search_lab_equipment"] = {"lab_id": 1 if cid == "QRY-03" else 7}
        if cid == "CTX-03":
            args["get_my_reservation"] = {"status": 0}
        if cid.startswith("PLN-"):
            args[PLAN] = dict(resource_type="equipment" if cid == "PLN-01" else "lab",
                              reservation_date=date, duration_minutes=120)
            if cid == "PLN-02":
                args[PLAN]["min_capacity"] = 35
            e["plan"] = dict(args[PLAN], minimum=2)
            if cid == "PLN-03":
                e["plan"].update(lab_id=1, busy=[("14:00", "16:00")])
            else:
                e["plan"].update(after="12:00", before="18:00")
            if cid == "PLN-01":
                e["plan"]["equipment_keyword"] = "RTX4090"
    return cases


def replay():
    cases = cases_for_snapshot()
    rows = json.loads(SNAPSHOT.read_text(encoding="utf-8"))["results"]
    results = [dict(grade(cases[r["id"]], r), trial=1) for r in rows]
    return results, summarize(list(cases), results, 1)


if __name__ == "__main__":
    for f in (SNAPSHOT, DATA, HERE / "grading.py", Path(__file__)):
        print(f.name, hashlib.sha256(f.read_bytes()).hexdigest()[:16])
    results, summary = replay()
    print("历史回放 · 复用原裁判，缺证据转复核，不能视作新模型成绩")
    print(summary["counts"])
    for r in results:
        if r["status"] != "PASS":
            print(r["id"], r["status"], *r["failures"], *r["missing"])
