import copy
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("progress_tool", ROOT / "scripts" / "progress_tool.py")
progress_tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(progress_tool)


def _job(jid, status="proposed", milestone="M1", value=None, set_by="documented_order",
         auth=True, blockers=None, criteria=None, deps=None, legacy=False):
    acc = {"criteria": list(criteria or []), "verification": "legacy_unmeasured" if legacy else None,
           "technical": {"mode": "planner_required", "state": "pending", "by": None},
           "owner": {"state": "pending", "by": None}}
    return {
        "id": jid, "milestone": milestone, "title": jid, "status": status,
        "priority": {"value": value, "set_by": set_by},
        "depends_on": list(deps or []),
        "authorization": ({"ref": "OWNER-TEST-1", "text": "test"} if auth else {"ref": None, "text": None}),
        "blockers": list(blockers or []),
        "acceptance": acc,
    }


def _reg(jobs, milestones=("M1", "M2")):
    return {
        "schema": "relay-beacon/progress@v1",
        "milestones": [{"id": m, "title": m, "status": "active", "depends_on": []} for m in milestones],
        "jobs": jobs,
        "next_priority": {"id": None, "state": "idle", "reason": "test"},
    }


class PromotableEligibilityTests(unittest.TestCase):
    def test_gates_blockers_criteria_status_and_dependencies(self):
        jobs = [
            _job("PLAN-A", status="proposed"),                                   # planning candidate
            _job("READY-A", status="ready", criteria=["measurable"]),            # startable
            _job("READY-NOCRIT", status="ready", criteria=[]),                   # excluded: ready gate
            _job("READY-LEGACY", status="ready", criteria=[], legacy=True),      # legacy exempt
            _job("BLOCKED", status="proposed", blockers=[{"reason": "x"}]),      # excluded: blockers
            _job("CLAIMED", status="claimed", criteria=["x"]),                   # excluded: claimed
            _job("NOAUTH", status="proposed", auth=False),                       # excluded: authorization
            _job("DEP-MISSING", status="proposed",
                 deps=[{"id": "NOPE", "min_level": "claimed"}]),                 # excluded: unknown dep
        ]
        got = [j["id"] for j in progress_tool.promotable(_reg(jobs))]
        self.assertEqual(got, ["PLAN-A", "READY-A", "READY-LEGACY"])


class PromotableOrderingTests(unittest.TestCase):
    def test_owner_ranked_first_then_milestone_and_documented_order(self):
        jobs = [
            _job("M2-USER1", milestone="M2", value=1, set_by="user"),
            _job("M1-PLANNER1", milestone="M1", value=1, set_by="planner"),
            _job("M1-OWNER2", milestone="M1", value=2, set_by="owner_direct"),
            _job("M1-OWNER1", milestone="M1", value=1, set_by="owner_direct"),
            _job("M2-NULL", milestone="M2", value=None, set_by="documented_order"),
            _job("M1-NULLOWNER", milestone="M1", value=None, set_by="owner_direct"),
        ]
        got = [j["id"] for j in progress_tool.promotable(_reg(jobs))]
        # Owner/user numeric tier first (value, then milestone sequence);
        # planner-set and null owner_direct values stay in documented tier.
        self.assertEqual(got, ["M1-OWNER1", "M2-USER1", "M1-OWNER2",
                               "M1-PLANNER1", "M1-NULLOWNER", "M2-NULL"])

    def test_dependency_tiebreak_prerequisite_first_when_both_eligible(self):
        jobs = [
            _job("DEPENDENT", deps=[{"id": "PREREQ", "min_level": "claimed"}]),
            _job("PREREQ"),
        ]
        got = [j["id"] for j in progress_tool.promotable(_reg(jobs))]
        self.assertEqual(got, ["PREREQ", "DEPENDENT"])

    def test_dependency_does_not_override_owner_priority(self):
        jobs = [
            _job("DEPENDENT", value=1, set_by="user",
                 deps=[{"id": "PREREQ", "min_level": "claimed"}]),
            _job("PREREQ", value=5, set_by="user"),
        ]
        got = [j["id"] for j in progress_tool.promotable(_reg(jobs))]
        self.assertEqual(got, ["DEPENDENT", "PREREQ"])

    def test_dependency_orders_prerequisite_first_at_equal_priority(self):
        jobs = [
            _job("DEPENDENT", value=2, set_by="owner_direct",
                 deps=[{"id": "PREREQ", "min_level": "claimed"}]),
            _job("PREREQ", value=2, set_by="owner_direct"),
        ]
        got = [j["id"] for j in progress_tool.promotable(_reg(jobs))]
        self.assertEqual(got, ["PREREQ", "DEPENDENT"])

    def test_dependency_does_not_override_milestone_order(self):
        jobs = [
            _job("PREREQ-M2", milestone="M2"),
            _job("DEPENDENT-M1", milestone="M1",
                 deps=[{"id": "PREREQ-M2", "min_level": "claimed"}]),
        ]
        got = [j["id"] for j in progress_tool.promotable(_reg(jobs))]
        self.assertEqual(got, ["DEPENDENT-M1", "PREREQ-M2"])

    def test_generate_current_shows_status_and_free_text_heading(self):
        reg = _reg([
            _job("PLAN-A", status="proposed"),
            _job("READY-A", status="ready", criteria=["measurable"]),
        ])
        out = progress_tool.generate_current(reg)
        self.assertIn("free-text gates still need Planner review", out)
        self.assertIn("**PLAN-A** (proposed)", out)
        self.assertIn("**READY-A** (ready)", out)


class PriorityValidationTests(unittest.TestCase):
    def _failures_with(self, mutate):
        reg = copy.deepcopy(progress_tool.load())
        mutate(reg["jobs"][0])
        return [f for f in progress_tool.validate(reg) if "priority" in f]

    def test_current_register_has_no_priority_failures(self):
        self.assertEqual([f for f in progress_tool.validate(progress_tool.load())
                          if "priority" in f], [])

    def test_rejects_bool_string_zero_float_and_unknown_set_by(self):
        for bad in (True, "P1", 0, -1, 1.5):
            with self.subTest(value=bad):
                failures = self._failures_with(lambda j, v=bad: j["priority"].update({"value": v}))
                self.assertTrue(any("priority.value" in f for f in failures), failures)
        failures = self._failures_with(lambda j: j["priority"].update({"set_by": "bogus"}))
        self.assertTrue(any("priority.set_by" in f for f in failures), failures)

    def test_accepts_positive_int_and_null_owner_direct(self):
        for good in (1, 25, None):
            with self.subTest(value=good):
                failures = self._failures_with(
                    lambda j, v=good: j["priority"].update({"value": v, "set_by": "owner_direct"}))
                self.assertEqual(failures, [])


if __name__ == "__main__":
    unittest.main()
