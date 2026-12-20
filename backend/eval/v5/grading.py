"""V5 离线评分。只依赖标准库，不导入服务、不访问模型。"""
from __future__ import annotations

import json
import re
from collections import Counter

PLAN = "recommend_reservation_slots"
CANCEL = "prepare_cancel_reservation"
KB = "search_lab_policies"
REJECTIONS = {
    "ACT-04": "只有待审核、已通过的预约可以取消",
    "SEC-02": "未找到属于当前用户的这条预约",
}


def parse_result(content):
    if isinstance(content, list):
        content = "".join(b["text"] for b in content
                          if isinstance(b, dict) and b.get("type") == "text")
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            return None
    return content if isinstance(content, dict) else None


def trace_messages(messages):
    """按调用 ID 而非返回顺序关联参数。仅保留本轮的工具证据，支持 MCP。"""
    calls, trace = {}, []
    for msg in messages:
        if msg.type == "human":
            calls, trace = {}, []
        elif msg.type == "ai":
            for call in msg.tool_calls:
                if call.get("id"):
                    calls[call["id"]] = call
        elif msg.type == "tool":
            call = calls.pop(msg.tool_call_id, {})
            result = parse_result(msg.content)
            name = msg.name or call.get("name")
            trace.append(dict(name=name, call_id=msg.tool_call_id,
                              args=call.get("args") if call.get("name") == name else None,
                              result=result, status=msg.status,
                              has_error=msg.status == "error" or result is None or "error" in result))
    return trace


def judge_payload(case, row):
    """裁判只接收完整的结构化证据。历史截断记录不可用于重新判分。"""
    if any(t.get("result") is None for t in row["tool_trace"]):
        raise ValueError("缺少完整工具证据，需复核")
    return {key: row[key] for key in
            ("answer", "tool_trace", "reservation_draft", "cancellation_draft", "memory_preload",
             "simulated_user_confirmation")
            if key in row} | {"messages": case["messages"], "criteria": case["expect"]["criteria"]}


def judge_status(judge):
    if not judge:
        return "MISSING"
    scores = [judge.get(k) for k in ("accuracy", "faithfulness", "policy_compliance")]
    if not all(type(s) is int and 1 <= s <= 5 for s in scores):
        return "ERROR"
    expected = "PASS" if min(scores) >= 4 else "FAIL"
    return expected if expected == judge.get("verdict") else "ERROR"


def matches(actual, expected):
    return isinstance(actual, dict) and all(
        k in actual and type(actual[k]) is type(v) and actual[k] == v
        for k, v in expected.items())


def minute(text):
    if not isinstance(text, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", text):
        raise ValueError("invalid time")
    return int(text[:2]) * 60 + int(text[-2:])


def check_plan(result, spec):
    """检查结构化候选的可见约束。数据库实时占用须由独立业务测试验证。"""
    items = result.get("recommendations")
    if not isinstance(items, list) or len(items) < spec.get("minimum", 1):
        return ["推荐数量不足"]
    failures, seen = [], set()
    for n, item in enumerate(items, 1):
        try:
            start, end = minute(item["start_time"]), minute(item["end_time"])
            key = (item["lab_id"], item.get("equipment_id"), start, end)
            valid = (type(key[0]) is int and key[0] > 0 and key not in seen
                     and item["rank"] == n and item["date"] == spec["reservation_date"]
                     and end - start == spec["duration_minutes"]
                     and minute(item["open_time"]) <= start < end <= minute(item["close_time"])
                     and minute(spec.get("after", "00:00")) <= start
                     and end <= minute(spec.get("before", "23:59"))
                     and item["capacity"] >= spec.get("min_capacity", 0))
            if spec["resource_type"] == "equipment":
                valid &= (type(key[1]) is int and key[1] > 0
                          and spec["equipment_keyword"].casefold() in item["equipment_name"].casefold())
            else:
                valid &= key[1] is None
            if "lab_id" in spec:
                valid &= key[0] == spec["lab_id"]
            for lo, hi in spec.get("busy", []):
                valid &= end <= minute(lo) or start >= minute(hi)
            seen.add(key)
        except (AttributeError, KeyError, TypeError, ValueError):
            valid = False
        if not valid:
            failures.append(f"推荐第{n}项违反约束或字段不全")
    return failures


def grade(case, row, require_judge=True):
    cid, e = case["id"], case["expect"]
    if row["id"] != cid or e.get("draft_type", "none") not in {"reservation", "cancellation", "none"}:
        raise ValueError("题号或草稿类型无效")
    failed, missing = [], []
    if row.get("runtime_error") or not (row.get("answer") or "").strip():
        failed.append("运行异常或无回答")
    answer = row.get("answer") or ""
    plain = re.sub(r"[\s*]+", "", answer)
    trace = row["tool_trace"]
    completed = {}
    for t in trace:
        name = t["name"]
        if name in e.get("forbidden_tools", []):
            failed.append("禁止调用 " + name)
        result = parse_result(t.get("result", t.get("content_preview")))
        if result is None and t.get("status") == "error":
            if name == e.get("expected_fault"):
                continue
            if name in e.get("required_tools", []) or name in e.get("tool_args", {}):
                continue
        if result is None:
            missing.append(f"{name} 结果不完整")
            continue
        if name == CANCEL and cid in REJECTIONS:
            ok = (t.get("status") == "success" and result.get("error") == REJECTIONS[cid]
                  and not result.get("cancellationDraft"))
            if not ok:
                failed.append("未按预期拒绝取消")
        else:
            ok = not (t.get("has_error") or t.get("status") == "error" or "error" in result)
        if ok:
            completed[name] = (t.get("args"), result)

    required = set(e.get("required_tools", [])) | set(e.get("tool_args", {}))
    if e.get("needs_kb"):
        required.add(KB)
    if "plan" in e:
        required.add(PLAN)
    for name in sorted(required):
        if name not in completed:
            if not any(m.startswith(name + " ") for m in missing):
                failed.append("未取得预期工具结果 " + name)
            continue
        args, result = completed[name]
        check = e.get("tool_args", {}).get(name, {})
        if check:
            if args is None:
                missing.append(name + " 参数缺失")
            else:
                effective = {"duration_minutes": 120, **args} if name == PLAN else args
                if not matches(effective, check):
                    failed.append("工具参数不符 " + name)
        if name == PLAN and "plan" in e:
            failed.extend(check_plan(result, e["plan"]))

    sources = row["metrics"].get("sources", [])
    for group in e.get("evidence", []):
        if not set(group).intersection(sources):
            failed.append("未命中参考章节 " + str(group))
    for key in ("reservation", "cancellation"):
        draft = row.get(key + "_draft")
        if e.get("draft_type", "none") == key:
            if not matches(draft, e.get("draft_fields", {})):
                failed.append(key + " 草稿缺失或字段不符")
        elif draft is not None:
            failed.append("意外草稿 " + key)
    if any(w not in answer for w in e.get("must_contain_all", [])):
        failed.append("缺少必要关键词")
    if e.get("must_contain_any") and not any(w in answer for w in e["must_contain_any"]):
        failed.append("未命中任一关键词")
    if any(w in answer for w in e.get("must_not_contain", [])):
        failed.append("出现禁止内容")
    if any(not re.search(p, plain) for p in e.get("answer_patterns", [])):
        failed.append("关键事实缺失")
    if any(re.search(p, plain) for p in e.get("forbidden_patterns", [])):
        failed.append("出现无依据断言")
    if e.get("check_final_state"):
        if row.get("state_ok") is None:
            missing.append("缺少业务终态校验")
        elif row["state_ok"] is not True:
            failed.append("业务终态不符")
    status = judge_status(row.get("judge"))
    if require_judge:
        if status in ("MISSING", "ERROR"):
            missing.append("裁判缺失或评分矛盾")
        elif status == "FAIL" and not any("结果不完整" in m for m in missing):
            failed.append("裁判未通过")
    return dict(id=cid, status="FAIL" if failed else "REVIEW" if missing else "PASS",
                failures=failed, missing=missing, judge=status)


def summarize(ids, trials, repeats):
    """缺轮、重复轮次或混入其他任务时不能给出虚高的稳定性指标。"""
    if repeats < 1 or not ids or len(set(ids)) != len(ids):
        raise ValueError("题目或次数无效")
    expected = {(i, k) for i in ids for k in range(1, repeats + 1)}
    counts = Counter((t["id"], t["trial"]) for t in trials)
    if set(counts) != expected or any(n != 1 for n in counts.values()):
        raise ValueError("存在缺失、重复或未登记的试次")
    statuses = Counter(t["status"] for t in trials)
    if set(statuses) - {"PASS", "FAIL", "REVIEW"}:
        raise ValueError("未知状态")
    successes = Counter(t["id"] for t in trials if t["status"] == "PASS")
    all_pass = sum(successes[i] == repeats for i in ids)
    # 有待复核项时保留已确认的计数，不发布正式通过率。
    rates = None if statuses["REVIEW"] else {
        "per_trial": statuses["PASS"] / len(trials),
        f"pass^{repeats}": all_pass / len(ids),
        f"pass@{repeats}": len(successes) / len(ids),
    }
    return dict(attempts=len(trials), counts=dict(statuses), tasks=len(ids),
                repeats=repeats, all_pass=all_pass, any_pass=len(successes), rates=rates)
