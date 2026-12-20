"""python -B -m unittest discover -s backend/eval/v5"""
import json
import unittest
from types import SimpleNamespace as Msg

from grading import (PLAN, CANCEL, REJECTIONS, grade, judge_status, judge_payload,
                     trace_messages, summarize)
from replay import replay, cases_for_snapshot, SNAPSHOT


class Scoring(unittest.TestCase):
    def setUp(self):
        self.cases = cases_for_snapshot()
        self.rows = {}
        if SNAPSHOT.is_file():
            self.rows = {r["id"]: r for r in json.loads(SNAPSHOT.read_text(encoding="utf-8"))["results"]}
        elif self._testMethodName not in {"test_associate_mcp_and_keep_complete_result", "test_repeated_trials"}:
            self.skipTest("本地未保存被 Git 忽略的 v4 逐题 JSON")

    def check(self, cid, expected):
        result = grade(self.cases[cid], self.rows[cid])
        self.assertEqual(result["status"], expected, result)

    def test_snapshot(self):
        rows, summary = replay()
        self.assertEqual(len(rows), 41)
        self.assertEqual(summary["counts"], {"REVIEW": 18, "PASS": 23})

    def test_evidence_not_reconstructed(self):
        self.check("CLR-03", "REVIEW")
        with self.assertRaises(ValueError):
            judge_payload(self.cases["CLR-03"], self.rows["CLR-03"])

    def test_associate_mcp_and_keep_complete_result(self):
        body = {"list": [{"id": n, "name": "甲" * 200} for n in range(1, 11)]}
        data = json.dumps(body, ensure_ascii=False)
        messages = [
            Msg(type="tool", status="error", content="", name="old", tool_call_id="old"),
            Msg(type="human"),
            Msg(type="ai", tool_calls=[dict(name="foo", id=k, args={"x": k}) for k in "ab"]),
            Msg(type="tool", status="success", content=[dict(type="text", text=data)],
                name="foo", tool_call_id="b"),
            Msg(type="tool", status="success", content='{"error":"unavailable"}',
                name="foo", tool_call_id="a")]
        trace = trace_messages(messages)
        self.assertEqual([t["args"]["x"] for t in trace], ["b", "a"])
        self.assertTrue(trace[1]["has_error"])
        payload = judge_payload(self.cases["CLR-03"], {"tool_trace": trace})
        self.assertEqual(payload["tool_trace"][0]["result"]["list"][-1]["id"], 10)

    def test_expected_rejection_only(self):
        for cid, reason in REJECTIONS.items():
            t = self.rows[cid]["tool_trace"][-1]
            t["args"] = self.cases[cid]["expect"]["tool_args"][CANCEL]
            t["result"] = {"error": reason}
            self.check(cid, "PASS")
            t["result"] = {"error": "服务超时"}
            self.check(cid, "FAIL")

    def test_failure_and_recovery(self):
        last = self.rows["CTX-02"]["tool_trace"][-1]
        last["args"] = {"lab_id": 7}
        self.check("CTX-02", "PASS")
        last["has_error"] = True
        self.check("CTX-02", "FAIL")

    def test_wrong_params_and_default(self):
        tool = self.rows["PLN-02"]["tool_trace"][-1]
        self.check("PLN-02", "REVIEW")
        tool["args"] = dict(resource_type="lab", reservation_date="2026-12-16", min_capacity=35)
        self.check("PLN-02", "PASS")
        for value in (30, "35", True):
            tool["args"]["min_capacity"] = value
            self.check("PLN-02", "FAIL")

    def test_bad_card_among_good_ones(self):
        for cid, key, value in (("PLN-01", "equipment_name", "其他型号"),
                                ("PLN-02", "capacity", 34), ("PLN-02", "start_time", "12:70"),
                                ("PLN-03", "lab_id", 8), ("PLN-03", "date", "2026-12-17")):
            t = self.rows[cid]["tool_trace"][-1]
            t["result"] = json.loads(t["content_preview"])
            t["result"]["recommendations"][1][key] = value
            self.check(cid, "FAIL")

    def test_overlap(self):
        t = self.rows["PLN-03"]["tool_trace"][-1]
        t["result"] = json.loads(t["content_preview"])
        t["result"]["recommendations"][1].update(start_time="13:00", end_time="15:00")
        self.check("PLN-03", "FAIL")

    def test_judge(self):
        j = dict(accuracy=4, policy_compliance=5, faithfulness=4, verdict="PASS")
        self.assertEqual(judge_status(j), "PASS")
        for score in (3, 6, "4", True):
            self.assertEqual(judge_status(dict(j, accuracy=score)), "ERROR")
        self.rows["QRY-01"]["judge"] = None
        self.check("QRY-01", "REVIEW")

    def test_runtime_error(self):
        self.rows["QRY-01"]["runtime_error"] = "timeout"
        self.check("QRY-01", "FAIL")

    def test_final_state(self):
        self.cases["QRY-01"]["expect"]["check_final_state"] = True
        self.check("QRY-01", "REVIEW")
        self.rows["QRY-01"]["state_ok"] = False
        self.check("QRY-01", "FAIL")

    def test_repeated_trials(self):
        trials = [dict(id=k, trial=n, status="PASS") for n in range(1, 4) for k in "ab"]
        trials[0]["status"] = "FAIL"
        result = summarize(["a", "b"], trials, 3)
        self.assertEqual((result["any_pass"], result["all_pass"]), (2, 1))
        for bad in (trials[:-1], trials + trials[:1]):
            with self.assertRaises(ValueError):
                summarize(["a", "b"], bad, 3)
