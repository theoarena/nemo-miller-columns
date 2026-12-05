"""Markdown span parser. No GTK: the preview applies the tags later."""

import os
import sys
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from miller.markdown_blocks import parse_markdown


def _text(spans, tag=None):
    if tag is None:
        return "".join(text for text, _tag in spans)
    return "".join(text for text, span_tag in spans if span_tag == tag)


class MarkdownBlockTests(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(parse_markdown(""), [])

    def test_heading_bold_italic_code_and_link(self):
        spans = parse_markdown("# Title **bold** and *slant* `code` [docs](https://example.test)\n")
        self.assertIn("Title ", _text(spans, "h1"))
        self.assertEqual(_text(spans, "bold"), "bold")
        self.assertEqual(_text(spans, "italic"), "slant")
        self.assertEqual(_text(spans, "code"), "code")
        self.assertEqual(_text(spans, "link"), "docs")
        self.assertNotIn("https://example.test", _text(spans))

    def test_deeper_headings_share_h3(self):
        spans = parse_markdown("#### Deep\n")
        self.assertEqual(_text(spans, "h3").strip(), "Deep")
        self.assertEqual(_text(spans, "h1"), "")

    def test_fence_is_one_code_block_and_not_scanned(self):
        spans = parse_markdown("```\n**not bold**\n```\nAfter\n")
        self.assertEqual(_text(spans, "codeblock"), "**not bold**\n")
        self.assertEqual(_text(spans, "bold"), "")
        self.assertIn("After", _text(spans))

    def test_quote_and_list(self):
        spans = parse_markdown("> quoted\n- item\n1. second\n")
        self.assertIn("quoted", _text(spans, "quote"))
        listed = _text(spans, "list")
        self.assertIn("• ", listed)
        self.assertIn("item", listed)
        self.assertIn("second", listed)

    def test_unclosed_marker_stays_literal(self):
        single = parse_markdown("cost is 5 * 3\n")
        self.assertIn("cost is 5 * 3", _text(single))
        self.assertEqual(_text(single, "italic"), "")
        doubled = parse_markdown("a ** b\n")
        self.assertIn("a ** b", _text(doubled))
        self.assertEqual(_text(doubled, "bold"), "")
        self.assertEqual(_text(doubled, "italic"), "")
