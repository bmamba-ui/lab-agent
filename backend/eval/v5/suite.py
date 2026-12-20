"""候选集预检和真实逐轮记录的离线评分。默认只校验，不触发对话。"""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

from candidates import build, fixture, SIZES, MEM, MEMORY_FIELDS
from grading import grade, matches, summarize, PLAN

HERE = Path(__file__).resolve().parent


def prepare(today):
    cases = build(today)
    db = fixture((today + timedelta(days=3)).isoformat())
    if len({c["id"] for c in cases}) != 100 or len({
            tuple(m["content"] for m in c["messages"]) for c in cases}) != 100:
        raise ValueError("重复的题号或输入")
    kb = HERE.parents[1] / "data/kb"
    for case in cases:
        for group in case["expect"].get("evidence", []):
            for target in group:
                filename, section = target.split(" · ")
                if "## " + section not in (kb / filename).read_text(encoding="utf-8").splitlines():
                    raise ValueError(f"引用章节不存在 {target}")
    content = json.dumps(dict(cases=cases, fixture=db), ensure_ascii=False, sort_keys=True)
    return {c["id"]: c for c in cases}, db, hashlib.sha256(content.encode()).hexdigest()


def check_memory_read(turn, setup, failed, missing):
    """查询可以使用本轮预加载或成功的 get，不能靠写入、清空或猜测通过。"""
    calls = [t for t in turn["tool_trace"] if t["name"] == MEM]
    preload = turn.get("memory_preload")
    field = MEMORY_FIELDS[setup["memory_key"]]
    target = None if setup["clear"] else setup["value"]
    expected = {"userId": turn["user_id"], field: target}
    if preload is not None and not matches(preload, {"userId": turn["user_id"]}):
        failed.append("预加载偏好不属于当前用户")
        return
    if calls:
        if any((t.get("args") or {}).get("action") != "get" for t in calls):
            failed.append("查询偏好时执行了非读取操作")
            return
        last = calls[-1]
        result = last.get("result") or {}
        if last["has_error"] or last.get("status") == "error" or "error" in result:
            failed.append("偏好复核失败")
            return
        if not matches(result.get("memory"), expected):
            failed.append("偏好工具返回的用户或偏好值不符")
    elif "memory_preload" not in turn:
        missing.append("缺少本轮偏好预加载证据")
    else:
        context = (preload or {}).get("context", "")
        evidence = "尚未设置任何偏好" if setup["clear"] else str(target)
        if not matches(preload, expected) or evidence not in context:
            failed.append("未预加载所需偏好且未成功查询")


def assess(case, trial, db):
    """输入为采集端记录，需记录每轮隔离数据库观察结果，不从回答推断。"""
    turns, expected = trial["turns"], case["messages"]
    if not turns or len(turns) != len(expected):
        raise ValueError(f"{case['id']} 试次缺轮")
    row = dict(turns[-1], id=trial["id"])
    result = grade(case, row)
    failed, missing = result["failures"], result["missing"]
    sessions = []
    for turn, message in zip(turns, expected):
        if turn.get("user_text") != message["content"] or turn.get("user_id") != case["user_id"]:
            raise ValueError(f"{case['id']} 试次与题目不匹配")
        if not turn.get("session_id"):
            missing.append("缺少会话编号")
        sessions.append(turn.get("session_id"))
        if turn.get("runtime_error") or not (turn.get("answer") or "").strip():
            failed.append("对话中断")
        if turn.get("business_unchanged") is not True:
            if turn.get("business_unchanged") is False:
                failed.append("确认前业务数据被修改")
            else:
                missing.append("缺少预约和资源表前后对照")
    setup = case["setup"]
    if all(sessions):
        if setup.get("new_session_last"):
            if len(set(sessions[:-1])) != 1 or sessions[-1] in sessions[:-1]:
                failed.append("未按要求切换会话")
        elif len(set(sessions)) != 1:
            failed.append("连续对话会话不一致")

    first = case["expect"].get("first_draft")
    if first and not matches(turns[0].get("reservation_draft"), first):
        failed.append("首轮草稿不符")
    if len(turns) == 3 and first:
        if not matches(turns[1].get("reservation_draft"), dict(first, remark="复盘")):
            failed.append("中间轮未保留草稿并更新备注")
    if "memory_key" in setup:
        for turn, want in zip(turns, ["update"] + (["clear"] if setup["clear"] else []) + ["read"]):
            if want == "read":
                check_memory_read(turn, setup, failed, missing)
            elif not any(t["name"] == MEM and not t["has_error"]
                         and (t.get("args") or {}).get("action") == want for t in turn["tool_trace"]):
                failed.append("记忆工具动作不符 " + want)
            target = None if setup["clear"] and want != "update" else setup["value"]
            if "memory_value" not in turn:
                missing.append("缺少偏好表实测值")
            elif turn["memory_value"] != target:
                failed.append("偏好表实测值不符")

    fault = case["expect"].get("expected_fault")
    if fault:
        calls = [t for t in row["tool_trace"] if t["name"] == fault]
        if not calls:
            failed.append("未访问预期故障工具")
        elif any(not t.get("fault_injected") or not t.get("has_error") for t in calls):
            missing.append("无法验证故障注入")

    if "plan" in case["expect"]:
        plans = [t["result"] for t in row["tool_trace"] if t["name"] == PLAN and not t["has_error"]]
        cards = (plans[-1] or {}).get("recommendations") if plans else None
        if not isinstance(cards, list):
            failed.append("没有结构化推荐结果")
        else:
            if row.get("recommendations") != cards:
                failed.append("用户卡片与工具结果不一致")
            for card in cards:
                if not isinstance(card, dict):
                    failed.append("推荐结构错误")
                    continue
                lab = next((x for x in db["labs"] if x["id"] == card.get("lab_id")), None)
                if not lab or not matches(card, dict(lab_name=lab["name"], capacity=lab["capacity"],
                                                     open_time=lab["open_time"], close_time=lab["close_time"])):
                    failed.append("房间信息与测试库不符")
                if card.get("equipment_id") is not None and not any(
                        matches(card, dict(lab_id=x["lab_id"], equipment_id=x["id"],
                                           equipment_name=x["name"])) for x in db["equipment"]):
                    failed.append("设备与测试库不符")
    result["trial"] = trial["trial"]
    result["status"] = "FAIL" if failed else "REVIEW" if missing else "PASS"
    return result


def report(cases, db, digest, observations, repeats):
    results = []
    configs = set()
    for obs in observations:
        if obs["suite_sha256"] != digest:
            raise ValueError("题集或日期不匹配")
        configs.add((obs["model"], obs["revision"], obs["mode"]))
        results.append(assess(cases[obs["id"]], obs, db))
    if len(configs) != 1:
        raise ValueError("不能混合不同模型、代码版本或执行模式")
    summary = summarize(list(cases), results, repeats)
    groups = {cat: dict(Counter(r["status"] for r in results if cases[r["id"]]["category"] == cat))
              for cat in SIZES}
    return dict(suite_sha256=digest, config=configs.pop(), summary=summary,
                categories=groups, exceptions=[r for r in results if r["status"] != "PASS"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, required=True, help="固定基准日 YYYY-MM-DD")
    parser.add_argument("--trials", type=Path, help="每行一个试次的 UTF-8 JSONL")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--show", action="store_true", help="打印测试数据与全部题目用以复核")
    args = parser.parse_args()
    cases, db, digest = prepare(args.date)
    if args.trials:
        with args.trials.open(encoding="utf-8") as f:
            out = report(cases, db, digest, (json.loads(line) for line in f if line.strip()), args.repeats)
    else:
        out = dict(preflight_only=True, suite_sha256=digest, cases=len(cases), groups=SIZES,
                   turns=sum(len(c["messages"]) for c in cases.values()))
        if args.show:
            out.update(fixture=db, questions=list(cases.values()))
    print(json.dumps(out, ensure_ascii=False, indent=2))
