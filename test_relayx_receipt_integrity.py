"""Receipt-integrity regression matrix for the Planner user-message matcher."""
import re
import unittest

from relayx_runner import LiveAdapters, _markdown_content_stream

CONV = "6adc5b5f-3a24-83ee-b128-847313444919"
WATERMARK = "[Relay abc123def456 2026-12-22T00:00:00Z]"


def render(markdown):
    """Approximate ChatGPT user-bubble rendering (independent of the matcher)."""
    lines, in_code = [], False
    for line in markdown.splitlines():
        if line.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            lines.append(line)
            continue
        line = re.sub(r"^#{1,6}\s*", "", line)
        line = re.sub(r"^[-*+]\s+", "• ", line)
        line = re.sub(r"^\d+[.)]\s+", "", line)
        if re.match(r"^\|?[\s:|-]+\|?$", line):
            continue
        line = line.replace("|", " ")
        line = line.replace("**", "").replace("__", "")
        line = re.sub(r"`([^`]*)`", r"\1", line)
        line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
        lines.append(line)
    return "\n".join(lines)


def payload(target=400, ident="EXP-TEST"):
    parts = [f"{WATERMARK}\n# Heading {ident}\n\n",
             "1. First item\n2. Second item\n\n",
             "| Field | Value |\n| --- | --- |\n| id | %s |\n\n" % ident,
             "```python\ndef synthetic(value):\n    return value * 2\n```\n\n",
             "Escaped \\[brackets\\] and \\*stars\\* plus `inline code` and [a link](https://example.invalid/x).\n\n",
             "नेपाली पाठ। 日本語のテキスト。 emoji ✅\n\n"]
    index = 0
    while len("".join(parts)) < target:
        index += 1
        parts.append(f"Paragraph {index}: synthetic multilingual content for {ident}, "
                     f"value={index * 37 % 97}, नेपाली {index}, 日本語 {index}.\n\n")
    return "".join(parts)


class ReceiptIntegrityTests(unittest.TestCase):
    def match(self, messages, expected, baseline=None):
        return LiveAdapters.match_planner_receipt(messages, expected, CONV, baseline or [])

    def test_complete_rendered_messages_match(self):
        for size in (120, 400, 2000, 10000, 30000):
            with self.subTest(size=size):
                expected = payload(size)
                result = self.match([{"id": "new-1", "text": render(expected)}], expected)
                self.assertIsNotNone(result, f"complete {size}-char payload was not matched")
                self.assertTrue(result["content_match"])

    def test_truncations_never_match(self):
        expected = payload(2000)
        rendered = render(expected)
        for fraction in (0.51, 0.60, 0.90, 0.95, 0.99):
            with self.subTest(fraction=fraction):
                truncated = rendered[:int(len(rendered) * fraction)]
                self.assertIsNone(self.match([{"id": "new-1", "text": truncated}], expected),
                                  f"{int(fraction * 100)}% truncation must not confirm delivery")

    def test_missing_middle_with_intact_ends_never_matches(self):
        expected = payload(2000)
        rendered = render(expected)
        head, tail = rendered[: len(rendered) // 3], rendered[-len(rendered) // 3:]
        self.assertIsNone(self.match([{"id": "new-1", "text": head + "\n\n" + tail}], expected))

    def test_modified_content_never_matches(self):
        expected = payload(1200)
        rendered = render(expected)
        mutations = {
            "code": rendered.replace("return value * 2", "return value * 3"),
            "number": rendered.replace("value=37", "value=38", 1),
            "instruction": rendered.replace("Paragraph 1", "Paragraph one", 1),
        }
        for label, mutated in mutations.items():
            with self.subTest(label=label):
                self.assertNotEqual(mutated, rendered)
                self.assertIsNone(self.match([{"id": "new-1", "text": mutated}], expected))

    def test_reordered_sections_never_match(self):
        expected = payload(1200)
        rendered = render(expected)
        blocks = rendered.split("\n\n")
        swapped = "\n\n".join(blocks[:2] + [blocks[3], blocks[2]] + blocks[4:])
        self.assertIsNone(self.match([{"id": "new-1", "text": swapped}], expected))

    def test_watermark_with_unrelated_content_never_matches(self):
        expected = payload(800)
        self.assertIsNone(self.match(
            [{"id": "new-1", "text": WATERMARK + "\nUnrelated body that is long enough to pass any length check."}],
            expected))

    def test_duplicate_post_baseline_messages_are_ambiguous(self):
        expected = payload(400)
        rendered = render(expected)
        with self.assertRaisesRegex(RuntimeError, "ambiguous"):
            self.match([{"id": "new-1", "text": rendered}, {"id": "new-2", "text": rendered}], expected)

    def test_historical_messages_are_excluded(self):
        expected = payload(400)
        self.assertIsNone(self.match([{"id": "old-1", "text": render(expected)}], expected,
                                     baseline=["old-1"]))

    def test_content_stream_is_order_preserving(self):
        first = _markdown_content_stream("## Alpha\n\nbeta")
        second = _markdown_content_stream("## Beta\n\nalpha")
        self.assertNotEqual(first, second)
    def test_code_indentation_changes_never_match(self):
        expected = payload(900)
        rendered = render(expected).replace("    return value * 2", "  return value * 2")
        self.assertIsNone(self.match([{"id": "new-1", "text": rendered}], expected))

    def test_operator_changes_never_match(self):
        expected = ("[Relay abc123def456 2026-12-22T00:00:00Z]\n"
                    "Comparison a <= b and a >= c with 10 - 3 = 7.\n" * 20)
        rendered = expected.replace("a <= b", "a >= b", 1)
        self.assertIsNone(self.match([{"id": "new-1", "text": rendered}], expected))

    def test_missing_table_cells_never_match(self):
        expected = payload(900)
        rendered = render(expected).replace(" id   EXP-TEST ", " ", 1)
        self.assertIsNone(self.match([{"id": "new-1", "text": rendered}], expected))

    def test_unicode_equivalence_matches_but_punctuation_difference_does_not(self):
        expected = ("[Relay abc123def456 2026-12-22T00:00:00Z]\n"
                    "Caf\u00e9, na\u00efve, \u0939\u093e\u092e\u094d\u0930\u094b.\n" * 20)
        decomposed = expected.replace("\u00e9", "e\u0301")
        self.assertIsNotNone(self.match([{"id": "new-1", "text": decomposed}], expected))
        self.assertIsNone(self.match(
            [{"id": "new-1", "text": expected.replace(",", "\uff0c", 1)}], expected))

    def test_documented_ambiguities_of_rendered_evidence(self):
        # Whitespace inside a quoted string collapses in the content stream.
        expected = ('[Relay abc123def456 2026-12-22T00:00:00Z]\n'
                    'He said "hello   world" clearly.\n' * 20)
        collapsed = expected.replace('"hello   world"', '"hello world"')
        self.assertIsNotNone(self.match([{"id": "new-1", "text": collapsed}], expected),
                             "documented ambiguity: rendered whitespace is not authoritative")
        # A link's URL is not part of the rendered evidence: identical labels
        # with different targets normalize identically.
        linked = ("[Relay abc123def456 2026-12-22T00:00:00Z]\n"
                  "See [docs](https://example.test/a) now.\n" * 20)
        rendered_other = linked.replace("https://example.test/a", "https://example.test/b")
        self.assertIsNotNone(self.match([{"id": "new-1", "text": rendered_other}], linked),
                             "documented ambiguity: link target is not rendered")
        # Presentation markers and literal text collide by construction.
        self.assertEqual(_markdown_content_stream("**bold**"), _markdown_content_stream("bold"))
        self.assertEqual(_markdown_content_stream("- item"), _markdown_content_stream("item"))


if __name__ == "__main__":
    unittest.main()
