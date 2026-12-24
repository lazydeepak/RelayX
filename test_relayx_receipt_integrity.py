"""Receipt-identity regression matrix: Relay watermark correlation."""
import json
import re
import tempfile
import unittest
from pathlib import Path

from relayx_runner import LiveAdapters, RelayRunner
from test_dashboard import FakeAdapters

CONV = "6adc5b5f-3a24-83ee-b128-847313444919"
WATERMARK = "[Relay abc123def456 2026-12-22T00:00:00Z]"


def payload(target=400, ident="EXP-TEST"):
    parts = [f"{WATERMARK}\n# Heading {ident}\n\n",
             "1. First item\n2. Second item\n\n",
             "| Field | Value |\n| --- | --- |\n| id | %s |\n\n" % ident,
             "```python\ndef synthetic(value):\n    return value * 2\n```\n\n",
             "Escaped \\[brackets\\] and \\*stars\\* plus `inline code` and "
             "[a link](https://example.invalid/x).\n\n",
             "नेपाली पाठ। 日本語のテキスト。 emoji ✅\n\n"]
    index = 0
    while len("".join(parts)) < target:
        index += 1
        parts.append(f"Paragraph {index}: synthetic multilingual content for {ident}, "
                     f"value={index * 37 % 97}, नेपाली {index}, 日本語 {index}.\n\n")
    return "".join(parts)


def render(markdown):
    """Observed ChatGPT behavior: literal text kept, whitespace runs changed."""
    return re.sub(r"[ \t]+", " ", markdown)


class ReceiptIdentityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.runtime = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()
    def match(self, messages, expected, baseline=None, conversation=CONV):
        # Planner user bubbles carry verified user-role evidence; an explicit
        # role in the fixture wins.
        rows = [{"role": "user", **row} for row in messages]
        return LiveAdapters.match_planner_receipt(rows, expected, conversation, baseline or [])

    def test_real_dom_2k_and_10k_deliveries_confirm(self):
        fixtures = json.loads((Path(__file__).resolve().parent
                               / "receipt_dom_fixtures.json").read_text(encoding="utf8"))
        classes = {row["class"] for row in fixtures}
        self.assertTrue({"2K", "10K"}.issubset(classes))
        for row in fixtures:
            with self.subTest(row["class"]):
                # The retained experiment payloads were pasted by the driver
                # WITHOUT the Relay watermark. Production always prepends it,
                # and the DOM preserves the literal first line, so the
                # watermark prefix is reconstructed on both sides and clearly
                # labeled as a fixture transformation.
                expected = f"{WATERMARK}\n{row['original']}"
                observed = f"{WATERMARK}\n{row['observed_inner_text']}"
                receipt = self.match([{"id": f"dom-{row['class']}", "text": observed}], expected)
                self.assertIsNotNone(receipt)
                self.assertEqual(receipt["match_method"], "relay_watermark_identity")

    def test_synthetic_30k_payload_confirms(self):
        expected = payload(30000)
        self.assertIsNotNone(self.match([{"id": "new-1", "text": render(expected)}], expected))

    def test_markdown_and_whitespace_rendering_changes_do_not_block(self):
        expected = payload(2000)
        rendered = render(expected).replace("\n\n", "\n").replace("**", "").replace("```", "")
        self.assertIsNotNone(self.match([{"id": "new-1", "text": rendered}], expected))

    def test_short_message_and_recovery_prompt(self):
        expected = (f"{WATERMARK} Prompt, please. You can resend the prompt "
                    "if the report is not received by you.")
        self.assertIsNotNone(self.match([{"id": "new-1", "text": expected}], expected))

    def test_wrong_watermark_and_missing_watermark_are_not_confirmed(self):
        expected = payload(400)
        wrong = render(expected).replace(WATERMARK, "[Relay deadbeef0000 2026-12-22T00:00:01Z]")
        self.assertIsNone(self.match([{"id": "new-1", "text": wrong}], expected))
        self.assertIsNone(self.match([{"id": "new-1", "text": "no watermark here " * 40}], expected))

    def test_assistant_role_is_never_accepted(self):
        expected = payload(400)
        self.assertIsNone(self.match(
            [{"id": "new-1", "role": "assistant", "text": render(expected)}], expected))

    def test_wrong_conversation_is_never_accepted(self):
        expected = payload(400)
        self.assertIsNone(self.match(
            [{"id": "new-1", "conversation_id": "other", "text": render(expected)}], expected))

    def test_historical_and_duplicate_messages(self):
        expected = payload(400)
        rendered = render(expected)
        self.assertIsNone(self.match([{"id": "old-1", "text": rendered}], expected,
                                     baseline=["old-1"]))
        with self.assertRaisesRegex(RuntimeError, "ambiguous"):
            self.match([{"id": "new-1", "text": rendered},
                        {"id": "new-2", "text": rendered}], expected)

    def test_manual_message_between_baseline_and_receipt_is_ignored(self):
        expected = payload(400)
        receipt = self.match([{"id": "manual", "text": "hey, quick manual note"},
                              {"id": "new-1", "text": render(expected)}], expected)
        self.assertEqual(receipt["destination_message_id"], "new-1")

    def test_incidental_watermark_quotation_is_not_accepted(self):
        expected = payload(400)
        self.assertIsNone(self.match(
            [{"id": "new-1", "text": "Earlier the relay said: " + render(expected)}], expected))

    def test_partial_watermark_is_not_accepted(self):
        expected = payload(400)
        partial = render(expected).replace("2026-12-22T00:00:00Z", "")
        self.assertIsNone(self.match([{"id": "new-1", "text": partial}], expected))

    def test_concurrent_slots_are_isolated(self):
        first = payload(400, "EXP-ONE")
        second = payload(400, "EXP-TWO").replace(
            WATERMARK, "[Relay ffffffffffff 2026-12-22T00:00:05Z]")
        self.assertIsNotNone(self.match([{"id": "a-1", "text": render(first)}], first))
        self.assertIsNotNone(self.match([{"id": "b-1", "text": render(second)}], second))
        self.assertIsNone(self.match([{"id": "b-1", "text": render(second)}], first))

    def test_legacy_operation_without_watermark_keeps_exact_rule(self):
        self.assertIsNotNone(self.match([{"id": "new-1", "text": "legacy report"}], "legacy report"))
        self.assertIsNone(self.match([{"id": "new-1", "text": "legacy report changed"}], "legacy report"))

    # -- unique per-operation watermark ----------------------------------

    def test_watermark_is_unique_within_one_frozen_second(self):
        from datetime import datetime, timezone
        from unittest import mock
        frozen = datetime(2026, 12, 22, 0, 0, 0, tzinfo=timezone.utc)

        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return frozen

        runner = RelayRunner(self.runtime, "https://chatgpt.com/c/x", "ses_x", FakeAdapters())
        with mock.patch("relayx_runner.datetime", FrozenDatetime):
            first, second = runner._watermark(), runner._watermark()
        self.assertNotEqual(first, second)
        self.assertRegex(first, r"^\[Relay [0-9a-f]{24} 2026-12-22T00:00:00Z\]$")
        self.assertRegex(second, r"^\[Relay [0-9a-f]{24} 2026-12-22T00:00:00Z\]$")

    def test_identical_payloads_across_operations_get_distinct_watermarks(self):
        runner = RelayRunner(self.runtime, "https://chatgpt.com/c/x", "ses_x", FakeAdapters())
        first = runner._new_operation("worker_to_planner", "worker-1", "same report")
        second = runner._new_operation("worker_to_planner", "worker-1", "same report")
        self.assertNotEqual(first["text"].splitlines()[0], second["text"].splitlines()[0])
        self.assertNotEqual(first["payload_sha256"], second["payload_sha256"])

    def test_concurrent_slots_sharing_a_conversation_have_distinct_watermarks(self):
        url = "https://chatgpt.com/c/shared"
        one = RelayRunner(self.runtime, url, "ses_one", FakeAdapters())
        two = RelayRunner(self.runtime, url, "ses_two", FakeAdapters())
        self.assertNotEqual(one._watermark().split()[1], two._watermark().split()[1])

    def test_legacy_watermark_remains_readable(self):
        legacy = "[Relay abc 2026-12-13T00:00:00Z] stale worker report payload"
        receipt = self.match([{"id": "new-1", "text": legacy + "\nbody"}], legacy + "\nbody")
        self.assertEqual(receipt["match_method"], "relay_watermark_identity")

    # -- strict role / conversation identity ------------------------------

    def test_missing_system_tool_and_assistant_roles_are_rejected(self):
        expected = payload(400)
        observed = render(expected)
        for role in (None, "system", "tool", "assistant"):
            with self.subTest(role=role):
                row = {"id": "new-1", "text": observed}
                if role is not None:
                    row["role"] = role
                self.assertIsNone(LiveAdapters.match_planner_receipt([row], expected, CONV, []))

    def test_missing_or_conflicting_conversation_evidence_fails_closed(self):
        expected = payload(400)
        observed = render(expected)
        with self.assertRaisesRegex(RuntimeError, "conversation identity"):
            LiveAdapters.match_planner_receipt([{"id": "n", "role": "user", "text": observed}],
                                              expected, "", [])
        self.assertIsNone(self.match(
            [{"id": "n", "role": "user", "conversation_id": "other", "text": observed}], expected))

    def test_unmounted_message_with_the_same_operation_watermark_is_safe(self):
        # Virtualization may hide an older message from the baseline. Because
        # the watermark is unique per operation, such a message can only belong
        # to the same operation, so confirming delivery remains correct.
        expected = payload(400)
        observed = render(expected)
        receipt = self.match([{"id": "mounted", "text": observed},
                              {"id": "unmounted-older", "text": observed}], expected,
                             baseline=["mounted"])
        self.assertEqual(receipt["destination_message_id"], "unmounted-older")

    def test_watermark_boundary_is_required(self):
        expected = payload(400)
        reference = expected.splitlines()[0]
        for value in (reference[:-1], reference + "EXTRA", "quoted " + reference + "\nbody"):
            with self.subTest(value=value[:40]):
                self.assertIsNone(self.match([{"id": "n", "text": value + "\nbody"}], expected))


if __name__ == "__main__":
    unittest.main()
