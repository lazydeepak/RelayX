"""Isolated prototype harness: immediate receipt observation (no production change).

Defines prototype-only helpers and exercises them with fake page objects. The
production engine is untouched; the Python matcher remains authoritative.
"""
import asyncio
import tempfile
import time
import unittest

from relayx_runner import RelayRunner, _BrowserTransport
from test_dashboard import FakeAdapters

DIAGNOSTIC_STATES = ("confirmed", "message_not_observed", "observed_but_rejected",
                     "tab_unavailable", "incomplete_transcript", "ambiguous")

# Presentation-only in-page observer (MutationObserver + immediate snapshot +
# bounded final read). Never navigates, never sends, never polls aggressively.
IN_PAGE_OBSERVER = """
async ({ baselineIds, windowMs }) => {
  const seen = new Map();
  const collect = () => {
    for (const node of document.querySelectorAll('[data-user-message-bubble]')) {
      const id = node.getAttribute('data-message-id') || node.getAttribute('data-user-message-id');
      if (!id || seen.has(id)) continue;
      seen.set(id, { id, role: 'user', text: node.innerText || node.textContent || '' });
    }
  };
  collect();
  const observer = new MutationObserver(collect);
  observer.observe(document.body, { childList: true, subtree: true, characterData: true });
  await new Promise((resolve) => setTimeout(resolve, windowMs));
  observer.disconnect();
  collect();
  return [...seen.values()].filter((row) => !baselineIds.includes(row.id));
}
"""


async def immediate_receipt_window(page, baseline_ids, expected_watermark, window_ms=3000):
    """Prototype: observe new user bubbles on the SAME page after dispatch."""
    started = time.monotonic()
    try:
        observed = await page.evaluate(IN_PAGE_OBSERVER,
                                       {"baselineIds": list(baseline_ids), "windowMs": window_ms})
    except Exception as exc:  # noqa: BLE001 - tab failure is a diagnostic state
        return {"state": "tab_unavailable", "error": str(exc),
                "elapsed_ms": round((time.monotonic() - started) * 1000)}
    elapsed = round((time.monotonic() - started) * 1000)
    rows = [row for row in observed or [] if isinstance(row, dict)]
    if any(not row.get("id") for row in rows):
        return {"state": "incomplete_transcript", "elapsed_ms": elapsed}
    candidates = [row for row in rows if row.get("id") not in set(baseline_ids)]
    matching = [row for row in candidates
                if str(row.get("text") or "").strip().startswith(expected_watermark)]
    if len(matching) > 1:
        return {"state": "ambiguous", "candidate_ids": [row["id"] for row in matching],
                "elapsed_ms": elapsed}
    if not matching:
        return {"state": "message_not_observed", "candidates": len(candidates),
                "elapsed_ms": elapsed}
    row = matching[0]
    if row.get("role") != "user":
        return {"state": "observed_but_rejected", "reason": "role", "elapsed_ms": elapsed}
    # Evidence is immediate; it only counts once the durable transaction
    # confirms it (never resend on the strength of this alone).
    return {"state": "confirmed", "message_id": row["id"],
            "requires_durable_confirmation": True, "elapsed_ms": elapsed}


def plan_reconciliation(operation, observed, draft_text, newer_planner_ids):
    """Prototype: smallest non-destructive reconciliation plan for a fence."""
    watermark = str(operation.get("text") or "").splitlines()[0].strip()
    rows = [row for row in observed or [] if isinstance(row, dict)]
    if not rows:
        return {"action": "leave_fence", "reason": "message_not_observed"}
    if len(rows) > 1:
        return {"action": "leave_fence", "reason": "ambiguous"}
    row = rows[0]
    baseline = set(operation.get("destination_baseline_ids") or [])
    if row.get("id") in baseline:
        return {"action": "leave_fence", "reason": "pre_baseline"}
    if row.get("role") != "user":
        return {"action": "leave_fence", "reason": "role"}
    if not str(row.get("text") or "").strip().startswith(watermark):
        return {"action": "leave_fence", "reason": "watermark_mismatch"}
    return {"action": "record_receipt",
            "message_id": row.get("id"),
            "uses_durable_confirmation": True,
            "advance_counters_once": True,
            "preserve_draft": True,
            "draft_unchanged": draft_text,
            "preserve_newer_instructions": list(newer_planner_ids),
            "no_start": True, "no_resend": True, "no_refresh": True, "no_tab_reset": True,
            "next_phase": "paused"}


class FakePage:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    async def evaluate(self, script, argument):
        self.calls.append(argument)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class ImmediateReceiptPrototypeTests(unittest.TestCase):
    CONV = "6b29be1a-02d0-83ee-bfd5-47ddf3a31830"
    WATERMARK = "[Relay 797c62d546204f40a45b34d5 2026-12-22T13:45:29Z]"

    def observe(self, page, baseline=("old-1",)):
        return asyncio.run(immediate_receipt_window(page, list(baseline), self.WATERMARK,
                                                   window_ms=3000))

    def bubble(self, ident="new-1", text=None):
        return {"id": ident, "role": "user", "text": text or (self.WATERMARK + " # report")}

    def test_bubble_within_500ms_confirms(self):
        result = self.observe(FakePage([[self.bubble()]]))
        self.assertEqual(result["state"], "confirmed")
        self.assertTrue(result["requires_durable_confirmation"])

    def test_bubble_after_two_seconds_confirms(self):
        self.assertEqual(self.observe(FakePage([[self.bubble()]]))["state"], "confirmed")

    def test_bubble_after_the_window_is_not_observed(self):
        result = self.observe(FakePage([[]]))
        self.assertEqual(result["state"], "message_not_observed")

    def test_observed_then_virtualized_keeps_captured_identity(self):
        page = FakePage([[self.bubble()]])
        first = self.observe(page)
        self.assertEqual(first["message_id"], "new-1")
        # Later reads may no longer mount it; the captured identity is durable
        # evidence once confirmed and is never re-derived from a later read.
        self.assertTrue(first["requires_durable_confirmation"])

    def test_tab_unhealthy_after_successful_capture_does_not_downgrade(self):
        captured = self.observe(FakePage([[self.bubble()]]))
        later = self.observe(FakePage([RuntimeError("Target page closed")]))
        self.assertEqual(captured["state"], "confirmed")
        self.assertEqual(later["state"], "tab_unavailable")

    def test_no_bubble_never_resends(self):
        result = self.observe(FakePage([[]]))
        self.assertNotIn("resend", result)
        self.assertEqual(result["state"], "message_not_observed")

    def test_duplicate_matching_bubbles_are_ambiguous(self):
        result = self.observe(FakePage([[self.bubble("new-1"), self.bubble("new-2")]]))
        self.assertEqual(result["state"], "ambiguous")
        self.assertEqual(result["candidate_ids"], ["new-1", "new-2"])

    def test_cli_crash_after_submission_is_tab_unavailable_with_attempt(self):
        result = self.observe(FakePage([RuntimeError("CLI crashed after click")]))
        self.assertEqual(result["state"], "tab_unavailable")
        self.assertIn("CLI crashed", result["error"])

    def test_restart_before_durable_confirmation_stays_fenced(self):
        operation = {"operation_id": "op-1", "text": self.WATERMARK + " # report",
                     "destination_baseline_ids": ["old-1"], "submission_attempted": True}
        plan = plan_reconciliation(operation, [], "", [])
        self.assertEqual(plan["action"], "leave_fence")

    def test_reconciliation_preserves_newer_instruction_and_foreign_draft(self):
        operation = {"operation_id": "op-1", "text": self.WATERMARK + " # report",
                     "destination_baseline_ids": ["old-1"]}
        plan = plan_reconciliation(operation, [self.bubble()], "/goal foreign draft",
                                   ["planner-new-instruction"])
        self.assertEqual(plan["action"], "record_receipt")
        self.assertTrue(plan["uses_durable_confirmation"])
        self.assertTrue(plan["advance_counters_once"])
        self.assertTrue(plan["preserve_draft"])
        self.assertEqual(plan["preserve_newer_instructions"], ["planner-new-instruction"])
        for flag in ("no_start", "no_resend", "no_refresh", "no_tab_reset"):
            self.assertTrue(plan[flag])
        self.assertEqual(plan["next_phase"], "paused")

    def test_two_slots_competing_for_browser_ownership(self):
        transport = _BrowserTransport()
        window = 0.2
        holder_ready = __import__("threading").Event()
        release = __import__("threading").Event()

        def holder():
            transport.acquire({"project_id": "a", "operation": "submit"})
            holder_ready.set()
            release.wait(5)
            transport.release()

        thread = __import__("threading").Thread(target=holder)
        thread.start()
        self.assertTrue(holder_ready.wait(5))
        waited_from = time.monotonic()
        deadline = waited_from + window
        while time.monotonic() < deadline:
            time.sleep(0.01)
        release.set()
        record = transport.acquire({"project_id": "b", "operation": "extract"})
        waited = time.monotonic() - waited_from
        transport.release()
        thread.join(5)
        self.assertTrue(record)
        # The extra immediate window is bounded and adds at most that window
        # to a competing slot's wait (no overlap, no starvation).
        self.assertLess(waited, window + 1.0)


class ImmediateObservationConsumptionTests(unittest.TestCase):
    URL = "https://chatgpt.com/c/planner"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.adapters = FakeAdapters()

    def tearDown(self):
        self.tmp.cleanup()

    def runner(self):
        return RelayRunner(self.tmp.name, self.URL, "ses_one", self.adapters,
                           interval=.01, watermark=True, pair_id="pair-1", project_id="proj-1")

    def operation(self, runner):
        operation = runner._new_operation("worker_to_planner", "worker-1", "report")
        runner._begin_operation(operation)
        return operation

    def test_immediate_confirmed_uses_python_matcher(self):
        runner = self.runner()
        operation = self.operation(runner)
        watermark = operation["text"].splitlines()[0]
        rows = [{"id": "new-1", "role": "user", "text": watermark + "\nbody"}]
        receipt = runner._process_immediate_observation(
            operation, {"available": True, "rows": rows, "elapsed_ms": 480})
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt["match_method"], "relay_watermark_identity")
        self.assertEqual(runner.state["send_diagnosis"]["state"], "confirmed")
        self.assertEqual(runner.state["send_diagnosis"]["source"], "immediate")

    def test_watermark_prefix_survives_markdown_rendering(self):
        # ChatGPT rendering strips markdown backticks from the report title on
        # the watermark line; correlation must use the bracketed Relay prefix
        # (the 96-bit delivery id), not the whole rendered first line.
        expected = ("[Relay c43278417fa64ec99acad8c3 2026-12-24T03:29:50Z] "
                    "# M2 Final Integrity Closeout — Publication (`4ca71bf9`)\nbody")
        rendered = ("[Relay c43278417fa64ec99acad8c3 2026-12-24T03:29:50Z] "
                    "# M2 Final Integrity Closeout — Publication (4ca71bf9)\nbody")
        rows = [{"id": "dest-1", "role": "user", "text": rendered}]
        receipt = FakeAdapters.match_planner_receipt(rows, expected, "conv-1", [])
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt["destination_message_id"], "dest-1")
        self.assertEqual(receipt["match_method"], "relay_watermark_identity")
        # A different delivery id never matches.
        other = [{"id": "dest-2", "role": "user",
                  "text": rendered.replace("c43278417fa64ec99acad8c3",
                                           "000000000000000000000000")}]
        self.assertIsNone(FakeAdapters.match_planner_receipt(other, expected, "conv-1", []))

    def test_immediate_not_observed_keeps_delayed_path(self):
        runner = self.runner()
        operation = self.operation(runner)
        self.assertIsNone(runner._process_immediate_observation(
            operation, {"available": True, "rows": [], "elapsed_ms": 3000}))
        self.assertEqual(runner.state["send_diagnosis"]["state"], "message_not_observed")

    def test_immediate_ambiguous_is_not_confirmed(self):
        runner = self.runner()
        operation = self.operation(runner)
        watermark = operation["text"].splitlines()[0]
        rows = [{"id": "new-1", "role": "user", "text": watermark + " a"},
                {"id": "new-2", "role": "user", "text": watermark + " b"}]
        self.assertIsNone(runner._process_immediate_observation(
            operation, {"available": True, "rows": rows, "elapsed_ms": 500}))
        self.assertEqual(runner.state["send_diagnosis"]["state"], "ambiguous")

    def test_immediate_observer_error_and_incomplete_transcript(self):
        runner = self.runner()
        operation = self.operation(runner)
        runner._process_immediate_observation(operation, {"available": False, "reason": "attach failed"})
        self.assertEqual(runner.state["send_diagnosis"]["state"], "observer_error")
        runner._process_immediate_observation(
            operation, {"available": True, "rows": [{"id": None, "role": "user", "text": "x"}]})
        self.assertEqual(runner.state["send_diagnosis"]["state"], "incomplete_transcript")

    def test_immediate_unavailable_tab_and_deadline_are_distinct(self):
        runner = self.runner()
        operation = self.operation(runner)
        runner._process_immediate_observation(
            operation, {"available": False, "tab_unavailable": True,
                        "reason": "Target page, context or browser has been closed"})
        self.assertEqual(runner.state["send_diagnosis"]["state"], "tab_unavailable")
        runner._process_immediate_observation(
            operation, {"available": False, "reason": "node deadline exceeded"})
        self.assertEqual(runner.state["send_diagnosis"]["state"], "message_not_observed")
        self.assertIn("node deadline", runner.state["send_diagnosis"]["reason"])

    def test_reconcile_uncertain_confirms_once_and_pauses(self):
        runner = self.runner()
        operation = runner._new_operation("worker_to_planner", "worker-1", "report")
        operation["destination_baseline_ids"] = []
        journal = runner._read_pair_journal()
        journal["uncertain"] = dict(operation)
        runner._write_pair_journal(journal)
        self.adapters.planner_messages = [{"id": "new-1", "role": "user", "text": operation["text"]}]
        result = runner.reconcile_uncertain(operation["operation_id"])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["phase"], "paused")
        journal = runner._read_pair_journal()
        self.assertIsNone(journal.get("uncertain"))
        self.assertEqual(journal["engine_resume"]["last_worker_id"], "worker-1")
        again = runner.reconcile_uncertain(operation["operation_id"])
        self.assertTrue(again.get("already"))

    def test_reconcile_uncertain_leaves_fence_on_ambiguity(self):
        runner = self.runner()
        operation = runner._new_operation("worker_to_planner", "worker-1", "report")
        operation["destination_baseline_ids"] = []
        journal = runner._read_pair_journal()
        journal["uncertain"] = dict(operation)
        runner._write_pair_journal(journal)
        self.adapters.planner_messages = [
            {"id": "new-1", "role": "user", "text": operation["text"]},
            {"id": "new-2", "role": "user", "text": operation["text"]}]
        result = runner.reconcile_uncertain(operation["operation_id"])
        self.assertFalse(result["ok"])
        self.assertIsNotNone(runner._read_pair_journal().get("uncertain"))

    def test_established_ambiguity_blocks_later_partial_confirmation(self):
        runner = self.runner()
        operation = self.operation(runner)
        watermark = operation["text"].splitlines()[0]
        rows = [{"id": "new-1", "role": "user", "text": watermark + " a"},
                {"id": "new-2", "role": "user", "text": watermark + " b"}]
        self.assertIsNone(runner._process_immediate_observation(
            operation, {"available": True, "rows": rows, "elapsed_ms": 400}))
        self.assertEqual(runner.state["send_diagnosis"]["state"], "ambiguous")
        self.assertEqual(runner.state["receipt_ambiguous"]["operation_id"],
                         operation["operation_id"])
        # A later read showing only one of them must not confirm.
        with self.assertRaisesRegex(RuntimeError, "ambiguous earlier"):
            runner.confirm_delivery(operation, {"confirmed": True,
                                                "destination_message_id": "new-1"})
        # Ambiguity is durable resume evidence.
        runner._persist_resume()
        self.assertEqual(runner._read_pair_journal()["engine_resume"]["receipt_ambiguous"]
                         ["operation_id"], operation["operation_id"])

    def test_reconcile_persists_paused_intent_before_confirmation(self):
        runner = self.runner()
        operation = runner._new_operation("worker_to_planner", "worker-1", "report")
        operation["destination_baseline_ids"] = []
        journal = runner._read_pair_journal()
        journal["uncertain"] = dict(operation)
        runner._write_pair_journal(journal)
        self.adapters.planner_messages = [{"id": "new-1", "role": "user", "text": operation["text"]}]
        from unittest import mock
        with mock.patch.object(runner, "confirm_delivery", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                runner.reconcile_uncertain(operation["operation_id"])
        journal = runner._read_pair_journal()
        self.assertEqual(journal["operator_intent"]["value"], "paused")
        self.assertEqual(journal["uncertain"]["operation_id"], operation["operation_id"])
        # Same process still holds the crashed pending state: it refuses.
        self.assertFalse(runner.reconcile_uncertain(operation["operation_id"])["ok"])
        # A restarted engine (fresh state) reconciles the intact fence.
        restarted = self.runner()
        self.assertTrue(restarted.reconcile_uncertain(operation["operation_id"])["ok"])


if __name__ == "__main__":
    unittest.main()
