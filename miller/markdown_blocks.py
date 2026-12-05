"""Turn a Markdown subset into ``(text, tag)`` spans.

The preview paints these spans in a read-only ``Gtk.TextView``. A real
Markdown library would be a new dependency for a pane that only needs
headings, emphasis, code, lists, quotes, and links. Links keep the
visible label and drop the URL: the pane is not a browser.

Unrecognized markup stays as characters. That is safer than dropping
text the user expected to see.
"""

from __future__ import annotations

import re

# The worker reads at most this many bytes. A longer note still shows
# its beginning; the rest is not parsed into the pane.
# @tags: #type/constant #scope/file-ops
MARKDOWN_BYTE_LIMIT = 2 * 1024 * 1024

# Heading levels above 3 share the h3 style. The theme only defines three.
_HEADING_LEVELS = 3
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_QUOTE = re.compile(r"^>\s?(.*)$")
_LIST = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s+(.*)$")


def parse_markdown(text: str) -> list[tuple[str, str]]:
    """Parse ``text`` into spans for a tagged text buffer.

    Each span is ``(text, tag)``. ``tag`` is empty for plain characters.
    A trailing newline is its own span so a heading does not glue itself
    to the next paragraph. Fenced blocks (`` ``` ``) become one
    ``codeblock`` span and are not scanned for inline markup.

    Args:
        text: Markdown source. Empty returns an empty list.

    Returns:
        Spans in source order.

    @tags: #scope/file-ops #action/read #type/helper #side-effect/pure-function
    """
    if not text:
        return []
    lines = text.splitlines()
    spans: list[tuple[str, str]] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith("```"):
            index += 1
            block: list[str] = []
            while index < len(lines) and not lines[index].startswith("```"):
                block.append(lines[index])
                index += 1
            spans.append(("\n".join(block) + "\n", "codeblock"))
            if index < len(lines):
                index += 1
            continue
        heading = _HEADING.match(line)
        if heading is not None:
            level = min(len(heading.group(1)), _HEADING_LEVELS)
            tag = f"h{level}"
            spans.extend(_inline(heading.group(2), tag))
            spans.append(("\n", tag))
            index += 1
            continue
        quote = _QUOTE.match(line)
        if quote is not None:
            spans.extend(_inline(quote.group(1), "quote"))
            spans.append(("\n", "quote"))
            index += 1
            continue
        listed = _LIST.match(line)
        if listed is not None:
            spans.append((f"{listed.group(1)}• ", "list"))
            spans.extend(_inline(listed.group(2), "list"))
            spans.append(("\n", "list"))
            index += 1
            continue
        spans.extend(_inline(line, ""))
        spans.append(("\n", ""))
        index += 1
    return spans


def _inline(text: str, tag: str) -> list[tuple[str, str]]:
    """Split one line into emphasis, code, and link spans.

    ``tag`` is the line style (a heading, a quote, a list item, or
    empty). Unmarked characters keep it. An inline marker that never
    closes is ordinary text, so a stray ``*`` does not eat the rest
    of the line.

    @tags: #scope/file-ops #action/read #type/helper #side-effect/pure-function
    """
    spans: list[tuple[str, str]] = []
    plain: list[str] = []
    index = 0

    def flush() -> None:
        """Append buffered plain text as one span.

        @tags: #scope/file-ops #action/write #type/helper #side-effect/pure-function
        """
        if plain:
            spans.append(("".join(plain), tag))
            plain.clear()

    while index < len(text):
        if text.startswith("**", index) or text.startswith("__", index):
            marker = text[index:index + 2]
            end = text.find(marker, index + 2)
            if end != -1:
                flush()
                spans.append((text[index + 2:end], "bold"))
                index = end + 2
                continue
        if text[index] == "`":
            end = text.find("`", index + 1)
            if end != -1:
                flush()
                spans.append((text[index + 1:end], "code"))
                index = end + 1
                continue
        if text[index] == "[":
            label_end = text.find("]", index + 1)
            if (
                label_end != -1
                and label_end + 1 < len(text)
                and text[label_end + 1] == "("
            ):
                url_end = text.find(")", label_end + 2)
                if url_end != -1:
                    flush()
                    spans.append((text[index + 1:label_end], "link"))
                    index = url_end + 1
                    continue
        if text[index] in "*_":
            marker = text[index]
            end = text.find(marker, index + 1)
            # A marker with nothing inside is not emphasis.
            if end > index + 1:
                flush()
                spans.append((text[index + 1:end], "italic"))
                index = end + 1
                continue
        plain.append(text[index])
        index += 1
    flush()
    return spans
