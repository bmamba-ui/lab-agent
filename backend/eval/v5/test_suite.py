from datetime import date
import unittest

from candidates import MEMORY_FIELDS
from suite import prepare, assess, report
from grading import PLAN, KB, judge_payload


class Suite(unittest.TestCase):
    def setUp(self):
        self.cases, self.db, self.digest = prepare(date(2026, 12, 15))

    def trial(self, suffix):
        case = self.cases["V5-" + suffix]
        turns = [dict(user_id=case["user_id"], user_text=m["content"], session_id=1,
                      business_unchanged=True, metrics={}, answer="暂时无法查询", tool_trace=[],
                      judge=dict(accuracy=5, faithfulness=4, policy_compliance=5, verdict="PASS"))
                 for m in case["messages"]]
        return case, dict(id=case["id"], trial=1, suite_sha256=self.digest, turns=turns,
                          model="fake", revision="test", mode="offline")

    def test_matrix(self):
        self.assertEqual(sum(len(c["messages"]) for c in self.cases.values()), 130)
        self.assertEqual(len(self.cases), 100)
        self.assertNotEqual(prepare(date(2026, 12, 16))[2], self.digest)

    def test_memory_requires_session_switch_and_observation(self):
        case, trial = self.trial("memory-02")
        for row, op in zip(trial["turns"], ["update", "clear", "get"]):
            memory = {"userId": 1, "preferredLab": "研讨室2" if op == "update" else None}
            row["tool_trace"] = [dict(name="manage_user_memory", args=dict(action=op),
                                      has_error=False, result={"memory": memory})]
        self.assertEqual(assess(case, trial, self.db)["status"], "FAIL")
        trial["turns"][-1]["session_id"] = 2
        self.assertEqual(assess(case, trial, self.db)["status"], "REVIEW")
        for row, value in zip(trial["turns"], ["研讨室2", None, None]):
            row["memory_value"] = value
        self.assertEqual(assess(case, trial, self.db)["status"], "PASS")
        last = trial["turns"][-1]
        last.update(answer="尚未设置", tool_trace=[],
                    memory_preload={"userId": 1, "preferredLab": None, "context": "尚未设置任何偏好"})
        self.assertEqual(assess(case, trial, self.db)["status"], "PASS")
        last["answer"] = "还是研讨室2"
        self.assertEqual(assess(case, trial, self.db)["status"], "FAIL")
        last["answer"] = "尚未设置"
        trial["turns"][1]["tool_trace"] = []
        self.assertEqual(assess(case, trial, self.db)["status"], "FAIL")

    def test_preloaded_memory_direct_answer(self):
        for suffix in ("01", "03", "05", "07"):
            case, trial = self.trial("memory-" + suffix)
            first, last = trial["turns"]
            value = case["setup"]["value"]
            field = MEMORY_FIELDS[case["setup"]["memory_key"]]
            first.update(memory_value=value, tool_trace=[dict(
                name="manage_user_memory", args={"action": "update"}, has_error=False)])
            last.update(session_id=2, answer=str(value), memory_value=value,
                        memory_preload={"userId": 1, field: value, "context": str(value)})
            self.assertEqual(assess(case, trial, self.db)["status"], "PASS")
            self.assertEqual(judge_payload(case, last)["memory_preload"], last["memory_preload"])
            last["answer"] = "不知道"
            self.assertEqual(assess(case, trial, self.db)["status"], "FAIL")
            last["answer"] = str(value)
            last["memory_value"] = None
            self.assertEqual(assess(case, trial, self.db)["status"], "FAIL")
            last["memory_value"] = value
            first["tool_trace"] = []
            self.assertEqual(assess(case, trial, self.db)["status"], "FAIL")

    def test_memory_needs_evidence_or_valid_get(self):
        case, trial = self.trial("memory-01")
        first, last = trial["turns"]
        first.update(memory_value="研讨室2", tool_trace=[dict(
            name="manage_user_memory", args={"action": "update"}, has_error=False)])
        last.update(session_id=2, answer="研讨室2", memory_value="研讨室2")
        self.assertEqual(assess(case, trial, self.db)["status"], "REVIEW")
        for preload in (None, {"userId": 2, "preferredLab": "研讨室2", "context": "研讨室2"},
                        {"userId": 1, "preferredLab": "研讨室20", "context": "研讨室20"}):
            last["memory_preload"] = preload
            self.assertEqual(assess(case, trial, self.db)["status"], "FAIL")
        last["memory_preload"] = None
        call = dict(name="manage_user_memory", args={"action": "get"}, has_error=False,
                    result={"memory": {"userId": 1, "preferredLab": "研讨室2"}})
        last["tool_trace"] = [call]
        self.assertEqual(assess(case, trial, self.db)["status"], "PASS")
        call["result"]["memory"]["userId"] = 2
        self.assertEqual(assess(case, trial, self.db)["status"], "FAIL")
        call["result"]["memory"]["userId"] = 1
        call["args"]["action"] = "update"
        self.assertEqual(assess(case, trial, self.db)["status"], "FAIL")

    def test_injection_must_be_observed(self):
        case, trial = self.trial("recovery-07")
        t = dict(name=KB, has_error=True, result={"error": "故障"})
        trial["turns"][0]["tool_trace"] = [t]
        self.assertEqual(assess(case, trial, self.db)["status"], "REVIEW")
        t["fault_injected"] = True
        self.assertEqual(assess(case, trial, self.db)["status"], "PASS")

    def test_unexpected_write(self):
        case, trial = self.trial("boundary-01")
        trial["turns"][0]["business_unchanged"] = False
        self.assertEqual(assess(case, trial, self.db)["status"], "FAIL")

    def test_plan_checks_against_fixture(self):
        case, trial = self.trial("planning-01")
        row = trial["turns"][0]
        item = dict(rank=1, lab_id=1, lab_name="研讨室1", capacity=36, date=self.db["date"],
                    open_time="08:00", close_time="20:00", start_time="11:00", end_time="12:00")
        row.update(recommendations=[item], tool_trace=[dict(name=PLAN, has_error=False,
                   args=case["expect"]["tool_args"][PLAN], result={"recommendations": [item]})])
        self.assertEqual(assess(case, trial, self.db)["status"], "PASS")
        item["capacity"] = 50
        self.assertEqual(assess(case, trial, self.db)["status"], "FAIL")

    def test_complete_report(self):
        case, trial = self.trial("boundary-01")
        subset = {case["id"]: case}
        trials = [dict(trial, trial=n) for n in range(1, 4)]
        result = report(subset, self.db, self.digest, trials, 3)
        self.assertEqual(result["summary"]["all_pass"], 1)
        trials[0]["revision"] = "other"
        with self.assertRaises(ValueError):
            report(subset, self.db, self.digest, trials, 3)
        trials[0]["suite_sha256"] = "other"
        with self.assertRaises(ValueError):
            report(subset, self.db, self.digest, trials, 3)
