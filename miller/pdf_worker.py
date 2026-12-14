"""Render one PDF page to PNG in a child process.

Run as ``python3 pdf_worker.py <path> <page> <fit_width>``. The preview pane
starts it with ``Gio.Subprocess`` so Poppler and Cairo run outside the Nemo
process: the embedded interpreter keeps the GIL while GTK idles, which starves
any Python thread. Stdout is ``"<index> <count>\\n"`` followed by raw PNG bytes.
Errors go to stderr with a non-zero exit code. Standalone: imports nothing
from ``miller``.
"""

from __future__ import annotations

import os
import sys

PDF_BYTE_LIMIT = 200 * 1024 * 1024


def render(path: str, page: int, fit_width: int) -> tuple[int, int, bytes]:
    """Return ``(index, page_count, png_bytes)`` for ``page`` of ``path``."""
    import io

    import cairo
    import gi

    if os.path.getsize(path) > PDF_BYTE_LIMIT:
        raise ValueError("file too large")
    gi.require_version("Poppler", "0.18")
    from gi.repository import GLib, Poppler

    uri = GLib.filename_to_uri(os.path.abspath(path), None)
    document = Poppler.Document.new_from_file(uri, None)
    count = document.get_n_pages()
    if count <= 0:
        raise ValueError("no pages")
    index = max(0, min(int(page), count - 1))
    pdf_page = document.get_page(index)
    width, height = pdf_page.get_size()
    if width <= 0 or height <= 0:
        raise ValueError("empty page")
    scale = float(fit_width) / float(width) if fit_width else 1.0
    surface = cairo.ImageSurface(
        cairo.FORMAT_ARGB32, max(1, int(width * scale)), max(1, int(height * scale))
    )
    context = cairo.Context(surface)
    # Blank PDF paper is transparent; black text vanishes on dark themes.
    context.set_source_rgb(1.0, 1.0, 1.0)
    context.paint()
    context.scale(scale, scale)
    pdf_page.render(context)
    buffer = io.BytesIO()
    surface.write_to_png(buffer)
    return index, count, buffer.getvalue()


def main(argv: list[str]) -> int:
    """CLI entry point."""
    if len(argv) != 4:
        print("usage: pdf_worker.py <path> <page> <fit_width>", file=sys.stderr)
        return 2
    try:
        index, count, png = render(argv[1], int(argv[2]), int(argv[3]))
    except Exception as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        return 1
    out = sys.stdout.buffer
    out.write(f"{index} {count}\n".encode("ascii"))
    out.write(png)
    out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
