"""File preview column for the Miller board.

Sits at the trailing edge of the column strip, outside the directory chain.
The pane stretches to the leftover width; the summary itself stays in a
fixed-width box so the title and metadata start at the same x no matter
how wide the window is.

``update_file`` paints the icon, heading, and metadata immediately.
Text, Markdown, and the first PDF page replace that icon from a worker
thread. A generation token drops a result that belongs to a file the
user has already left. Video and audio open a paused pipeline on select
so the poster or first frame and the timeline are ready; nothing plays
until Play.

GTK 3 only. Theme colors come from ``miller.theme``. A full-color icon's
tile tint is computed per icon, so it is not a stylesheet token.
Poppler and GStreamer are optional. When they are missing the icon stays.
"""

from __future__ import annotations

import io
import math
import os
import shutil
from typing import Optional

import cairo
import gi

gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango

from miller.config import (
    CAPTION_WIDTH,
    IMAGE_CORNER_RADIUS,
    IMAGE_FIT_HEIGHT,
    IMAGE_FIT_WIDTH,
    LARGE_ICON,
    PREVIEW_CONTENT_MARGIN,
    PREVIEW_CONTENT_WIDTH,
    TILE_SIZE,
)
from miller.data import format_size, get_file_metadata
from miller.i18n import _, ngettext
from miller.listing import _PREVIEW_LINE_LIMIT
from miller.markdown_blocks import parse_markdown
from miller import preview_support
from miller.theme import apply_markdown_tags

# The metadata helper still uses a short snippet. The pane reads more,
# off the UI thread, and still stops at the same line cap.
# @tags: #type/constant #scope/file-ops
TEXT_BYTE_LIMIT = 1024 * 1024
# @tags: #type/constant #scope/file-ops
MARKDOWN_BYTE_LIMIT = 2 * 1024 * 1024
# Pages above this size are left as the icon. Rendering them stalls the worker.
# @tags: #type/constant #scope/file-ops
PDF_BYTE_LIMIT = 200 * 1024 * 1024

# Chunk size for the async text/Markdown reader.
# @tags: #type/constant #scope/file-ops
_READ_CHUNK = 64 * 1024

# Child process that renders one PDF page. Nemo embeds CPython, so
# ``sys.executable`` is nemo itself; the worker needs a real interpreter.
# @tags: #type/constant #scope/file-ops
_PDF_WORKER = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "pdf_worker.py",
)

# Below this alpha-weighted saturation the icon is a grey glyph. A tint
# sampled from it would be mud, so the tile uses the theme accent instead.
# @tags: #type/constant #scope/widget
_NEAR_GREY_SATURATION = 0.12

# Label, then metadata key. Empty values are skipped.
# Full caption list; preview omits Type and Path: the heading already
# shows the type, and the path is available elsewhere.
# @tags: #type/constant #scope/file-ops #scope/widget
_METADATA_FIELDS = (
    ("Type", "mime_description"),
    ("Size", "size_human"),
    ("Created", "ctime_human"),
    ("Modified", "mtime_human"),
    ("Last access", "atime_human"),
    ("Permissions", "permissions"),
    ("Path", "path"),
)
# @tags: #type/constant #scope/file-ops #scope/widget #scope/view-preference
_PREVIEW_METADATA_FIELDS = tuple(
    (caption, key)
    for caption, key in _METADATA_FIELDS
    if key not in ("mime_description", "path")
)


def _round_pixbuf(pixbuf: GdkPixbuf.Pixbuf, radius: int) -> GdkPixbuf.Pixbuf:
    """Clip pixbuf corners so they follow the preview drop shadow.

    GTK paints the image on top of the frame and does not clip it to the
    frame's border-radius, so a square pixbuf would cover the shadow curve.

    @tags: #scope/widget #action/render #type/helper
    """
    width = pixbuf.get_width()
    height = pixbuf.get_height()
    radius = max(0, min(int(radius), width // 2, height // 2))
    if radius == 0:
        return pixbuf
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
    context = cairo.Context(surface)
    context.arc(radius, radius, radius, math.pi, 3 * math.pi / 2)
    context.arc(width - radius, radius, radius, 3 * math.pi / 2, 0)
    context.arc(width - radius, height - radius, radius, 0, math.pi / 2)
    context.arc(radius, height - radius, radius, math.pi / 2, math.pi)
    context.close_path()
    context.clip()
    Gdk.cairo_set_source_pixbuf(context, pixbuf, 0, 0)
    context.paint()
    rounded = Gdk.pixbuf_get_from_surface(surface, 0, 0, width, height)
    return rounded if rounded is not None else pixbuf


def icon_tint(pixbuf: GdkPixbuf.Pixbuf) -> Optional[tuple[int, int, int]]:
    """Return a tint sampled from the icon, or None when it is near grey.

    Each pixel is weighted by opacity and saturation, so transparent
    padding and grey outlines do not pull the color toward white. A
    symbolic or flat-grey icon has nothing to sample; the caller paints
    the theme accent instead of inventing a hue.

    Args:
        pixbuf: Icon pixels. 8-bit RGB, with or without alpha.

    Returns:
        ``(red, green, blue)`` in 0–255, or None.

    @tags: #scope/widget #scope/file-ops #action/read #action/render #type/helper
    """
    if pixbuf.get_bits_per_sample() != 8 or pixbuf.get_colorspace() != GdkPixbuf.Colorspace.RGB:
        return None
    channels = pixbuf.get_n_channels()
    if channels < 3:
        return None
    width = pixbuf.get_width()
    height = pixbuf.get_height()
    rowstride = pixbuf.get_rowstride()
    raw = pixbuf.get_pixels()
    has_alpha = bool(pixbuf.get_has_alpha()) and channels >= 4
    red = green = blue = 0.0
    weight = 0.0
    alpha_sum = 0.0
    saturation_sum = 0.0
    for y in range(height):
        row = y * rowstride
        for x in range(width):
            offset = row + x * channels
            red_byte = raw[offset]
            green_byte = raw[offset + 1]
            blue_byte = raw[offset + 2]
            alpha = raw[offset + 3] / 255.0 if has_alpha else 1.0
            if alpha <= 0.0:
                continue
            alpha_sum += alpha
            peak = red_byte if red_byte > green_byte else green_byte
            if blue_byte > peak:
                peak = blue_byte
            floor = red_byte if red_byte < green_byte else green_byte
            if blue_byte < floor:
                floor = blue_byte
            saturation = 0.0 if peak == 0 else (peak - floor) / float(peak)
            saturation_sum += saturation * alpha
            sample = alpha * saturation
            if sample <= 0.0:
                continue
            red += red_byte * sample
            green += green_byte * sample
            blue += blue_byte * sample
            weight += sample
    if alpha_sum <= 0.0 or weight <= 0.0:
        return None
    if saturation_sum / alpha_sum < _NEAR_GREY_SATURATION:
        return None
    scale = 1.0 / weight
    return (
        max(0, min(255, int(round(red * scale)))),
        max(0, min(255, int(round(green * scale)))),
        max(0, min(255, int(round(blue * scale)))),
    )


def pack_metadata_rows(
    box: Gtk.Box,
    meta: dict,
    heading: str = "INFORMATION",
    fields=_METADATA_FIELDS,
) -> None:
    """Pack a metadata block into ``box``.

    Rows with an empty value are omitted so a missing birth time does not
    render a blank line. The path row is a single ellipsized line because
    it is the one people copy; the others wrap but stay labels.

    Args:
        box: Vertical container that receives the heading and rows.
        meta: Dict from ``get_file_metadata``.
        heading: Section title. Pass an empty string to skip it.
        fields: Caption/key pairs to render. Preview passes
            ``_PREVIEW_METADATA_FIELDS`` for the preview pane.

    @tags: #scope/file-ops #scope/widget #scope/view-preference #action/render
    """
    if heading:
        title = Gtk.Label(label=_(heading))
        title.get_style_context().add_class("mc-preview-section")
        title.set_halign(Gtk.Align.START)
        title.set_xalign(0)
        title.set_margin_top(6)
        box.pack_start(title, False, False, 0)

    for caption, key in fields:
        value = meta.get(key) or ""
        if not value:
            continue
        box.pack_start(
            _metadata_row(_(caption), value, path=(key == "path")),
            False,
            False,
            0,
        )


def _metadata_row(caption: str, value: str, path: bool) -> Gtk.Box:
    """Build one caption/value row for preview metadata.

    @tags: #scope/widget #scope/file-ops #action/render #format/int #scope/shared
    """
    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    row.get_style_context().add_class("mc-meta")

    label = Gtk.Label(label=caption)
    label.get_style_context().add_class("mc-meta-label")
    label.set_halign(Gtk.Align.START)
    label.set_valign(Gtk.Align.START)
    label.set_xalign(0)
    label.set_size_request(CAPTION_WIDTH, -1)

    value_label = Gtk.Label(label=value)
    value_label.get_style_context().add_class("mc-meta-value")
    value_label.set_halign(Gtk.Align.START)
    value_label.set_hexpand(True)
    value_label.set_xalign(0)
    if path:
        # One line, middle ellipsis: the filename stays visible and the
        # tooltip still carries the full path for copying.
        value_label.set_line_wrap(False)
        value_label.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        value_label.set_max_width_chars(24)
        value_label.set_selectable(True)
        value_label.set_tooltip_text(value)
    else:
        value_label.set_line_wrap(True)
        value_label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        value_label.set_max_width_chars(28)
        value_label.set_selectable(False)

    row.pack_start(label, False, False, 0)
    row.pack_start(value_label, True, True, 0)
    return row


def load_text_preview(path: str) -> Optional[str]:
    """Read a text preview off the UI thread.

    Stops at ``TEXT_BYTE_LIMIT`` and at ``_PREVIEW_LINE_LIMIT`` lines.
    ``None`` means the file could not be opened; the pane keeps the icon.
    An empty file returns an empty string so the text frame still appears.

    Args:
        path: Local file path.

    @tags: #scope/file-ops #action/read #type/helper #side-effect/filesystem
    """
    try:
        with open(path, "rb") as handle:
            raw = handle.read(TEXT_BYTE_LIMIT)
    except OSError:
        return None
    return _decode_text(raw)


def _decode_text(raw: bytes) -> str:
    """Decode bytes and cap them at ``_PREVIEW_LINE_LIMIT`` lines.

    @tags: #scope/file-ops #type/helper #side-effect/pure-function
    """
    text = raw.decode("utf-8", errors="replace")
    return "".join(text.splitlines(keepends=True)[:_PREVIEW_LINE_LIMIT])


def load_markdown_preview(path: str) -> Optional[list]:
    """Read and parse a Markdown file, capped at ``MARKDOWN_BYTE_LIMIT``.

    Args:
        path: Local file path.

    Returns:
        Spans from ``parse_markdown``, or None when the file cannot be read.

    @tags: #scope/file-ops #action/read #type/helper #side-effect/filesystem
    """
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MARKDOWN_BYTE_LIMIT)
    except OSError:
        return None
    return parse_markdown(raw.decode("utf-8", errors="replace"))


def load_pdf_preview(path: str, page: int, fit_width: int) -> Optional[dict]:
    """Render one PDF page to PNG bytes.

    Files larger than ``PDF_BYTE_LIMIT`` are skipped. The pixbuf is built
    on the main thread from ``png`` so Poppler and Cairo stay off GTK.
    ``page`` is clamped to the document.

    Args:
        path: Local PDF path.
        page: Zero-based page index.
        fit_width: Target width in pixels.

    Returns:
        ``png``, ``page``, and ``pages``, or None when the page cannot
        be drawn.

    @tags: #scope/file-ops #scope/widget #action/read #action/render #type/helper #format/int #side-effect/filesystem #complexity/high
    """
    try:
        if os.path.getsize(path) > PDF_BYTE_LIMIT:
            return None
    except OSError:
        return None
    try:
        gi.require_version("Poppler", "0.18")
        from gi.repository import Poppler
    except (ValueError, ImportError) as error:
        print(f"[miller] Poppler unavailable for PDF preview: {error}")
        return None
    try:
        uri = GLib.filename_to_uri(os.path.abspath(path), None)
        document = Poppler.Document.new_from_file(uri, None)
        count = document.get_n_pages()
        if count <= 0:
            return None
        index = max(0, min(int(page), count - 1))
        pdf_page = document.get_page(index)
        width, height = pdf_page.get_size()
        if width <= 0 or height <= 0:
            return None
        scale = float(fit_width) / float(width) if fit_width else 1.0
        pixel_w = max(1, int(width * scale))
        pixel_h = max(1, int(height * scale))
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, pixel_w, pixel_h)
        context = cairo.Context(surface)
        # Blank PDF paper is transparent. Without a white fill, black
        # text disappears on a dark theme and the page looks empty.
        context.set_source_rgb(1.0, 1.0, 1.0)
        context.paint()
        context.scale(scale, scale)
        pdf_page.render(context)
        return {
            "png": _surface_png(surface),
            "page": index,
            "pages": count,
        }
    except Exception as error:
        print(f"[miller] Failed to render PDF {path}: {error}")
        return None


def _surface_png(surface: cairo.ImageSurface) -> bytes:
    """Encode a Cairo surface as PNG bytes.

    @tags: #scope/widget #action/render #type/helper
    """
    buffer = io.BytesIO()
    surface.write_to_png(buffer)
    return buffer.getvalue()


def _pixbuf_from_png(data: bytes) -> GdkPixbuf.Pixbuf:
    """Build a pixbuf from PNG bytes on the main thread.

    @tags: #scope/widget #action/render #type/helper
    """
    loader = GdkPixbuf.PixbufLoader.new_with_type("png")
    loader.write(data)
    loader.close()
    pixbuf = loader.get_pixbuf()
    if pixbuf is None:
        raise RuntimeError("png pixbuf")
    return _round_pixbuf(pixbuf, IMAGE_CORNER_RADIUS)


def _format_clock(nanoseconds: int) -> str:
    """Format a GStreamer time as ``m:ss``.

    @tags: #scope/widget #action/render #type/helper #side-effect/pure-function
    """
    seconds = max(0, int(nanoseconds // 1_000_000_000))
    return f"{seconds // 60}:{seconds % 60:02d}"


class Playback:
    """One playbin pipeline and the widget it draws into, if any.

    ``stop`` returns the pipeline to NULL and drops the bus watch.
    Changing the selection always calls it, so a clip cannot keep
    playing behind the next file's icon.

    @tags: #scope/widget #scope/file-ops #type/widget
    """

    def __init__(self, pipeline, bus, widget) -> None:
        """Hold the pipeline pieces the pane starts and stops.

        @tags: #lifecycle/init #scope/widget #scope/file-ops
        """
        self.pipeline = pipeline
        self.bus = bus
        self.widget = widget

    def play(self) -> None:
        """Set the pipeline to PLAYING.

        @tags: #scope/widget #action/render #scope/file-ops
        """
        from gi.repository import Gst

        self.pipeline.set_state(Gst.State.PLAYING)

    def pause(self) -> None:
        """Set the pipeline to PAUSED.

        @tags: #scope/widget #action/render #scope/file-ops
        """
        from gi.repository import Gst

        self.pipeline.set_state(Gst.State.PAUSED)

    def stop(self) -> None:
        """Tear the pipeline down so the device is released.

        @tags: #scope/widget #action/clear #lifecycle/destroy #scope/file-ops
        """
        bus = self.bus
        self.bus = None
        if bus is not None:
            try:
                bus.remove_signal_watch()
            except Exception:
                pass
        try:
            from gi.repository import Gst

            self.pipeline.set_state(Gst.State.NULL)
        except Exception:
            pass

    def query_times(self) -> tuple[int, int]:
        """Return position and duration in nanoseconds.

        A pipeline that does not know its duration yet returns zeros.
        The scale stays put until a real duration arrives.

        @tags: #scope/widget #action/read #scope/file-ops
        """
        from gi.repository import Gst

        ok_position, position = self.pipeline.query_position(Gst.Format.TIME)
        ok_duration, duration = self.pipeline.query_duration(Gst.Format.TIME)
        return (
            int(position) if ok_position and position else 0,
            int(duration) if ok_duration and duration else 0,
        )

    def seek(self, fraction: float) -> None:
        """Seek to ``fraction`` of the duration, from 0 to 1.

        @tags: #scope/widget #action/bind #scope/file-ops
        """
        _position, duration = self.query_times()
        if duration <= 0:
            return
        from gi.repository import Gst

        target = int(duration * min(1.0, max(0.0, float(fraction))))
        self.pipeline.seek_simple(
            Gst.Format.TIME,
            Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT,
            target,
        )



def video_thumbnail_path(path: str) -> Optional[str]:
    """Return a cached Nemo/GIO thumbnail path for ``path``, or None.

    Prefers the largest available valid thumbnail. Does not generate one.
    A missing or failed thumbnail leaves the caller on the paused first
    frame from ``gtksink``.

    @tags: #scope/file-ops #scope/widget #action/read #type/helper #side-effect/filesystem
    """
    attributes = (
        (Gio.FILE_ATTRIBUTE_THUMBNAIL_PATH_XXLARGE, Gio.FILE_ATTRIBUTE_THUMBNAIL_IS_VALID_XXLARGE),
        (Gio.FILE_ATTRIBUTE_THUMBNAIL_PATH_XLARGE, Gio.FILE_ATTRIBUTE_THUMBNAIL_IS_VALID_XLARGE),
        (Gio.FILE_ATTRIBUTE_THUMBNAIL_PATH_LARGE, Gio.FILE_ATTRIBUTE_THUMBNAIL_IS_VALID_LARGE),
        (Gio.FILE_ATTRIBUTE_THUMBNAIL_PATH, Gio.FILE_ATTRIBUTE_THUMBNAIL_IS_VALID),
    )
    names = ",".join(attr for pair in attributes for attr in pair)
    try:
        info = Gio.File.new_for_path(path).query_info(
            names,
            Gio.FileQueryInfoFlags.NONE,
            None,
        )
    except Exception:
        return None
    for path_attr, valid_attr in attributes:
        try:
            if not info.get_attribute_boolean(valid_attr):
                continue
        except Exception:
            continue
        try:
            thumb = info.get_attribute_as_string(path_attr)
        except Exception:
            thumb = None
        if thumb and os.path.isfile(thumb):
            return thumb
    return None


def open_playback(path: str, kind: str) -> Optional[Playback]:
    """Build a playbin for ``path``. The pane calls this on select, paused.

    Video embeds ``gtksink``. Audio uses playbin's own sink and the pane
    draws the scale. ``None`` means the pipeline could not be built; the
    pane falls back to the icon.

    Args:
        path: Local media path.
        kind: ``video`` or ``audio``.

    @tags: #scope/file-ops #scope/widget #action/render #action/bind #type/helper #lifecycle/init #complexity/high
    """
    try:
        gi.require_version("Gst", "1.0")
        from gi.repository import Gst

        if not Gst.is_initialized():
            Gst.init(None)
        pipeline = Gst.ElementFactory.make("playbin", "miller-player")
        if pipeline is None:
            print("[miller] GStreamer playbin is unavailable for media preview")
            return None
        pipeline.set_property("uri", GLib.filename_to_uri(os.path.abspath(path), None))
        widget = None
        if kind == "video":
            sink = Gst.ElementFactory.make("gtksink", "miller-video")
            if sink is None:
                print("[miller] gtksink is unavailable for video preview")
                return None
            pipeline.set_property("video-sink", sink)
            widget = sink.get_property("widget")
        bus = pipeline.get_bus()
        bus.add_signal_watch()
        return Playback(pipeline, bus, widget)
    except Exception as error:
        print(f"[miller] Failed to open playback for {path}: {error}")
        return None


class PreviewPane(Gtk.Box):
    """Summary of the file selected in the focused column.

    ``preview_kind`` mirrors the metadata kind and is an empty string
    when nothing is selected. The kind stays on that value when a loader
    fails or a library is missing and the icon stands in, so the caller
    can tell a PDF from a generic file.

    Attributes:
        preview_kind: ``image``, ``markdown``, ``pdf``, ``video``,
            ``audio``, ``text``, ``icon``, or ``""``.

    @tags: #scope/widget #type/widget #scope/file-ops
    """

    def __init__(self) -> None:
        """Create the preview content box and show the empty state.

        @tags: #lifecycle/init #scope/widget #scope/file-ops #action/render #format/int #scope/shared #type/widget
        """
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.get_style_context().add_class("mc-preview")
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_halign(Gtk.Align.FILL)
        self.set_valign(Gtk.Align.FILL)
        self.preview_kind = ""
        self._title = ""
        self._path: Optional[str] = None
        self._generation = 0
        self._body: Optional[Gtk.Box] = None
        self._meta: Optional[dict] = None
        self._playback: Optional[Playback] = None
        self._tick = 0
        self._pdf_page = 0
        self._playing = False
        self._scale = None
        self._elapsed = None
        self._seeking = False
        self._play_button = None
        self._video_stack = None
        self._media_kind = ""
        self._media_spinner = None
        self._cancellable: Optional[Gio.Cancellable] = None
        self._pdf_proc: Optional[Gio.Subprocess] = None

        self._content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._content.get_style_context().add_class("mc-preview-content")
        self._content.set_size_request(PREVIEW_CONTENT_WIDTH, -1)
        self._content.set_halign(Gtk.Align.START)
        self._content.set_valign(Gtk.Align.START)
        self._content.set_margin_start(PREVIEW_CONTENT_MARGIN)
        self._content.set_margin_end(PREVIEW_CONTENT_MARGIN)
        self._content.set_margin_top(PREVIEW_CONTENT_MARGIN)
        self._content.set_margin_bottom(PREVIEW_CONTENT_MARGIN)
        self.pack_start(self._content, True, True, 0)
        self.update_file(None)

    def get_title(self) -> str:
        """Return the selected filename, or ``""`` when the pane is empty."""
        return self._title

    def update_file(self, path: Optional[str]) -> None:
        """Show ``path``, or the empty state when ``path`` is None.

        The icon, heading, and metadata are packed before this returns.
        Text, Markdown, and PDF replace the icon later. Video and audio
        open a paused pipeline here so the poster or first frame and the
        timeline are ready. Images are scaled to fit ``IMAGE_FIT_WIDTH``
        by ``IMAGE_FIT_HEIGHT`` on this thread, same as before. A loader
        failure still leaves ``preview_kind`` as the file's kind and draws
        the themed icon instead.

        Args:
            path: Local file path, or None to clear the pane.

        @tags: #scope/file-ops #scope/widget #scope/view-preference #action/render #format/int #scope/shared
        """
        self._clear()
        if not path:
            self._path = None
            self._title = ""
            self.preview_kind = ""
            self._pack_empty_state()
            self.show_all()
            return

        # read_text stays false: the body is loaded off this thread.
        meta = get_file_metadata(path, read_text=False)
        self._meta = meta
        self._path = meta["path"]
        self._title = meta["name"] or ""
        self.preview_kind = meta["preview_kind"] or ""
        self._body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._content.pack_start(self._body, False, False, 0)
        self._pack_initial_body(meta)
        self._pack_heading(meta)
        pack_metadata_rows(self._content, meta, fields=_PREVIEW_METADATA_FIELDS)
        self.show_all()

    def update_selection(self, entries) -> None:
        """Summarize several selected rows.

        The heading is the selected-count msgid. The subtitle counts folders
        and files and omits a count of zero. Size is the sum of the
        file sizes. Directories are not walked; a folder's own size is not
        the size of what is inside it.

        Args:
            entries: Selected entries, folders and files.

        @tags: #scope/file-ops #scope/widget #action/render
        """
        self._clear()
        self._path = None
        self.preview_kind = ""
        count = len(entries)
        self._title = ngettext("%d item selected", "%d items selected", count) % count
        folders = sum(1 for entry in entries if entry.is_dir)
        files = count - folders
        parts = []
        if folders:
            parts.append(ngettext("%d folder", "%d folders", folders) % folders)
        if files:
            parts.append(ngettext("%d file", "%d files", files) % files)
        self._pack_heading_text(self._title, ", ".join(parts))
        total = sum(int(getattr(entry, "size", 0) or 0) for entry in entries if not entry.is_dir)
        pack_metadata_rows(self._content, {"size_human": format_size(total)}, heading="")
        self.show_all()

    def _clear(self) -> None:
        """Drop the current summary and invalidate in-flight loads.

        The generation bump is what makes a late worker result harmless.
        Playback is stopped first so a clip cannot outlive the widget
        that was showing it.

        @tags: #scope/widget #action/clear
        """
        self._generation += 1
        self._cancel_loads()
        self._stop_playback()
        self._body = None
        self._meta = None
        self._media_spinner = None
        self._scale = None
        self._elapsed = None
        self._pdf_page = 0
        self._seeking = False
        self._play_button = None
        self._video_stack = None
        self._media_kind = ""
        for child in list(self._content.get_children()):
            self._content.remove(child)
            child.destroy()

    def _pack_empty_state(self) -> None:
        """_pack_empty_state.

        @tags: #scope/widget #action/render
        """
        empty = Gtk.Label(label=_("No file selected"))
        empty.get_style_context().add_class("mc-empty")
        empty.set_halign(Gtk.Align.START)
        empty.set_xalign(0)
        empty.set_line_wrap(True)
        empty.set_max_width_chars(28)
        self._content.pack_start(empty, False, False, 0)

    def _visible_kind(self, kind: str) -> str:
        """Downgrade a kind to ``icon`` when its library is missing.

        The stored ``preview_kind`` stays the classified kind. Only the
        widget changes, so a PDF without Poppler still looks like today's
        icon preview.

        @tags: #scope/widget #scope/file-ops #action/read #type/helper
        """
        if kind == "pdf" and not preview_support.has_poppler():
            return "icon"
        if kind in ("video", "audio") and not preview_support.has_gst_playback():
            return "icon"
        return kind

    def _pack_initial_body(self, meta: dict) -> None:
        """Pack the widget the user sees before any worker finishes.

        @tags: #scope/widget #action/render #scope/file-ops
        """
        kind = self._visible_kind(self.preview_kind)
        if kind in ("image", "text", "markdown", "pdf"):
            self._body.pack_start(self._loading_widget(), False, False, 0)
            self._start_async_load(kind, 0)
            return
        if kind in ("video", "audio"):
            widget = self._prepare_media(kind)
            self._body.pack_start(widget, False, False, 0)
            playback = self._playback
            if playback is not None:
                self._start_media_preroll(kind, playback)
            return
        self._body.pack_start(self._icon_widget(meta), False, False, 0)

    def _replace_body(self, widget: Gtk.Widget) -> None:
        """Swap the preview body without touching the heading or metadata.

        The new child is not allowed to take keyboard focus. The swap runs
        on idle, after a column or a location entry already owns the key
        focus, and a selectable label would otherwise accept the next key.

        @tags: #scope/widget #action/render #action/clear
        """
        if self._body is None:
            return
        for child in list(self._body.get_children()):
            self._body.remove(child)
            child.destroy()
        widget.set_can_focus(False)
        self._body.pack_start(widget, False, False, 0)
        self._body.show_all()

    def _show_icon_body(self) -> None:
        """Put the themed icon back in the body slot.

        @tags: #scope/widget #action/render #scope/file-ops
        """
        if self._meta is None:
            return
        self._replace_body(self._icon_widget(self._meta))

    def _loading_widget(self, width: int = TILE_SIZE, height: int = TILE_SIZE) -> Gtk.Widget:
        """Spinner and "Loading…" label shown until a preview is ready.

        Fixed size so the heading and metadata below do not jump when the
        real preview replaces it.

        @tags: #scope/widget #action/render #type/widget
        """
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.get_style_context().add_class("mc-preview-loading")
        box.set_size_request(width, height)
        box.set_halign(Gtk.Align.CENTER)
        spinner = Gtk.Spinner()
        spinner.set_size_request(24, 24)
        spinner.set_halign(Gtk.Align.CENTER)
        spinner.set_valign(Gtk.Align.END)
        spinner.start()
        label = Gtk.Label(label=_("Loading…"))
        label.set_halign(Gtk.Align.CENTER)
        label.set_valign(Gtk.Align.START)
        box.pack_start(spinner, True, True, 0)
        box.pack_start(label, True, True, 0)
        return box

    def _cancel_loads(self) -> None:
        """Cancel in-flight GIO reads and kill a running PDF worker.

        @tags: #scope/file-ops #action/clear #lifecycle/destroy
        """
        cancellable = self._cancellable
        self._cancellable = None
        if cancellable is not None:
            cancellable.cancel()
        proc = self._pdf_proc
        self._pdf_proc = None
        if proc is not None:
            try:
                proc.force_exit()
            except Exception:
                pass

    def _start_async_load(self, kind: str, page: int) -> None:
        """Start the GIO-async loader for ``kind``; apply only if still current.

        No Python threads: the Nemo-embedded interpreter holds the GIL
        while GTK idles, so a worker thread would stall until some other
        Python code happened to yield.

        @tags: #scope/file-ops #action/read #scope/widget #complexity/high
        """
        self._cancel_loads()
        token = self._generation
        cancellable = Gio.Cancellable()
        self._cancellable = cancellable
        path = self._path
        if kind == "pdf":
            self._start_pdf_load(token, cancellable, path, page)
        elif kind == "image":
            self._start_image_load(token, cancellable, path)
        else:
            self._start_bytes_load(token, cancellable, kind, path)

    def _async_failed(self, token: int, error) -> None:
        """Log a loader failure and put the icon back, if still current.

        @tags: #scope/widget #action/render #scope/file-ops
        """
        if token != self._generation or self._body is None:
            return
        if isinstance(error, GLib.Error) and error.matches(
            Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED
        ):
            return
        print(f"[miller] Preview load failed for {self._path}: {error}")
        self._show_icon_body()

    def _start_bytes_load(self, token: int, cancellable, kind: str, path: str) -> None:
        """Read up to the kind's byte limit in chunks, then build the widget.

        @tags: #scope/file-ops #action/read #complexity/high
        """
        limit = MARKDOWN_BYTE_LIMIT if kind == "markdown" else TEXT_BYTE_LIMIT
        chunks: list[bytes] = []
        total = [0]

        def on_open(gfile, result, _data) -> None:
            try:
                stream = gfile.read_finish(result)
            except GLib.Error as error:
                self._async_failed(token, error)
                return

            def close() -> None:
                try:
                    stream.close(None)
                except GLib.Error:
                    pass

            def on_chunk(source, chunk_result, _chunk_data) -> None:
                try:
                    data = source.read_bytes_finish(chunk_result).get_data()
                except GLib.Error as error:
                    close()
                    self._async_failed(token, error)
                    return
                if data:
                    chunks.append(bytes(data))
                    total[0] += len(data)
                if data and total[0] < limit:
                    source.read_bytes_async(
                        min(_READ_CHUNK, limit - total[0]),
                        GLib.PRIORITY_DEFAULT,
                        cancellable,
                        on_chunk,
                        None,
                    )
                    return
                close()
                raw = b"".join(chunks)[:limit]
                try:
                    if kind == "markdown":
                        payload = parse_markdown(raw.decode("utf-8", errors="replace"))
                    else:
                        payload = _decode_text(raw)
                except Exception as error:
                    self._async_failed(token, error)
                    return
                self._apply_async(token, kind, payload)

            stream.read_bytes_async(
                min(_READ_CHUNK, limit), GLib.PRIORITY_DEFAULT, cancellable, on_chunk, None
            )

        Gio.File.new_for_path(path).read_async(GLib.PRIORITY_DEFAULT, cancellable, on_open, None)

    def _start_image_load(self, token: int, cancellable, path: str) -> None:
        """Decode and scale the image through GdkPixbuf's async stream API.

        @tags: #scope/file-ops #action/read #action/render #complexity/high
        """

        def on_open(gfile, result, _data) -> None:
            try:
                stream = gfile.read_finish(result)
            except GLib.Error as error:
                self._async_failed(token, error)
                return

            def on_pixbuf(_source, pixbuf_result, _pixbuf_data) -> None:
                try:
                    stream.close(None)
                except GLib.Error:
                    pass
                try:
                    pixbuf = GdkPixbuf.Pixbuf.new_from_stream_finish(pixbuf_result)
                except GLib.Error as error:
                    self._async_failed(token, error)
                    return
                self._apply_async(token, "image", pixbuf)

            GdkPixbuf.Pixbuf.new_from_stream_at_scale_async(
                stream, IMAGE_FIT_WIDTH, IMAGE_FIT_HEIGHT, True, cancellable, on_pixbuf, None
            )

        Gio.File.new_for_path(path).read_async(GLib.PRIORITY_DEFAULT, cancellable, on_open, None)

    def _start_pdf_load(self, token: int, cancellable, path: str, page: int) -> None:
        """Render one page in ``pdf_worker.py`` and read PNG bytes from stdout.

        @tags: #scope/file-ops #action/read #action/render #complexity/high
        """
        interpreter = shutil.which("python3") or "/usr/bin/python3"
        try:
            proc = Gio.Subprocess.new(
                [interpreter, _PDF_WORKER, path, str(int(page)), str(IMAGE_FIT_WIDTH)],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE,
            )
        except GLib.Error as error:
            self._async_failed(token, error)
            return
        self._pdf_proc = proc

        def on_done(source, result, _data) -> None:
            try:
                _ok, out, err = source.communicate_finish(result)
            except GLib.Error as error:
                self._async_failed(token, error)
                return
            if token != self._generation:
                return
            self._pdf_proc = None
            raw = bytes(out.get_data()) if out is not None else b""
            if source.get_exit_status() != 0 or b"\n" not in raw:
                message = bytes(err.get_data()).decode("utf-8", "replace").strip() if err else ""
                self._async_failed(token, message or "worker failed")
                return
            header, _sep, png = raw.partition(b"\n")
            try:
                index, count = (int(part) for part in header.split())
            except ValueError as error:
                self._async_failed(token, error)
                return
            self._apply_async(token, "pdf", {"png": png, "page": index, "pages": count})

        proc.communicate_async(None, cancellable, on_done, None)

    def _apply_async(self, token: int, kind: str, data) -> None:
        """Install a loader result, or drop it when the selection moved.

        @tags: #scope/widget #action/render #scope/file-ops #complexity/high
        """
        if token != self._generation or self._body is None:
            return
        try:
            if kind == "text":
                widget = self._text_widget(data)
            elif kind == "markdown":
                widget = self._markdown_widget(data)
            elif kind == "image":
                widget = self._image_frame(data, self._meta or {})
            elif kind == "pdf":
                self._pdf_page = int(data["page"])
                widget = self._pdf_widget(data)
            else:
                return
            self._replace_body(widget)
        except Exception as error:
            self._async_failed(token, error)

    def _markdown_widget(self, spans: list) -> Gtk.Widget:
        """Build a read-only text view from parser spans.

        @tags: #scope/widget #action/render #scope/file-ops
        """
        frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        frame.get_style_context().add_class("mc-preview-markdown")
        view = Gtk.TextView()
        view.set_editable(False)
        view.set_cursor_visible(False)
        view.set_can_focus(False)
        view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        view.set_hexpand(True)
        tags = apply_markdown_tags(view)
        buffer = view.get_buffer()
        for text, tag in spans:
            if tag and tag in tags:
                buffer.insert_with_tags(buffer.get_end_iter(), text, tags[tag])
            else:
                buffer.insert(buffer.get_end_iter(), text)
        frame.pack_start(view, False, False, 0)
        return frame

    def _pdf_widget(self, data: dict) -> Gtk.Widget:
        """Show one rendered page plus the controls that ask for another.

        @tags: #scope/widget #action/render #scope/file-ops
        """
        frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        frame.get_style_context().add_class("mc-preview-image")
        frame.set_halign(Gtk.Align.CENTER)
        image = Gtk.Image()
        image.set_halign(Gtk.Align.CENTER)
        try:
            image.set_from_pixbuf(_pixbuf_from_png(data["png"]))
        except Exception as error:
            print(f"[miller] Failed to show PDF page image: {error}")
            image.set_from_icon_name("application-pdf-symbolic", Gtk.IconSize.DIALOG)
            image.set_pixel_size(LARGE_ICON)
        frame.pack_start(image, False, False, 0)
        page = int(data["page"]) + 1
        pages = int(data["pages"])
        label = Gtk.Label(label=_("Page %d of %d") % (page, pages))
        label.get_style_context().add_class("mc-preview-subtitle")
        label.set_halign(Gtk.Align.CENTER)
        frame.pack_start(label, False, False, 0)
        controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        controls.set_halign(Gtk.Align.CENTER)
        previous = Gtk.Button(label=_("Previous"))
        previous.set_sensitive(int(data["page"]) > 0)
        previous.connect("clicked", self._on_pdf_step, -1)
        nxt = Gtk.Button(label=_("Next"))
        nxt.set_sensitive(int(data["page"]) + 1 < pages)
        nxt.connect("clicked", self._on_pdf_step, 1)
        controls.pack_start(previous, False, False, 0)
        controls.pack_start(nxt, False, False, 0)
        frame.pack_start(controls, False, False, 0)
        return frame

    def _on_pdf_step(self, _button: Gtk.Button, delta: int) -> None:
        """Load the neighboring page without rebuilding the metadata block.

        @tags: #scope/widget #action/bind #scope/file-ops
        """
        if not self._path:
            return
        self._generation += 1
        self._replace_body(self._loading_widget())
        self._start_async_load("pdf", self._pdf_page + delta)

    def _prepare_media(self, kind: str) -> Gtk.Widget:
        """Open a paused pipeline and build the player chrome.

        Nothing plays until the user presses Play. A missing pipeline
        falls back to the themed icon while the metadata stays put.

        @tags: #scope/widget #action/render #action/bind #scope/file-ops #lifecycle/init #complexity/high
        """
        self._media_kind = kind
        if not self._path:
            return self._icon_widget(self._meta) if self._meta else Gtk.Box()
        playback = open_playback(self._path, kind)
        if playback is None:
            return self._icon_widget(self._meta) if self._meta else Gtk.Box()
        self._playback = playback
        if playback.bus is not None:
            playback.bus.connect("message", self._on_bus_message)
        # No state change here: gtksink opens its own "Gtk+ Cairo renderer"
        # window if it reaches PAUSED while its widget has no toplevel.
        # ``_start_media_preroll`` pauses once the widget is in the window.
        return self._media_widget(kind, playback)

    def _start_media_preroll(self, kind: str, playback: Playback) -> None:
        """Pause the pipeline, but only once a video widget sits in a window.

        @tags: #scope/widget #action/render #scope/file-ops #complexity/high
        """
        widget = playback.widget
        if kind != "video" or widget is None:
            playback.pause()
            return
        if isinstance(widget.get_toplevel(), Gtk.Window):
            playback.pause()
            return
        handler = [0]

        def on_hierarchy(changed, _previous) -> None:
            if self._playback is not playback:
                changed.disconnect(handler[0])
                return
            if isinstance(changed.get_toplevel(), Gtk.Window):
                changed.disconnect(handler[0])
                playback.pause()

        handler[0] = widget.connect("hierarchy-changed", on_hierarchy)

    def _media_widget(self, kind: str, playback: Playback) -> Gtk.Widget:
        """Poster or first frame, then the shared play/scale/clock row.

        @tags: #scope/widget #action/render #action/read #scope/file-ops #type/widget
        """
        frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        frame.get_style_context().add_class("mc-preview-media")
        frame.set_halign(Gtk.Align.CENTER)
        if kind == "video":
            stack = Gtk.Stack()
            stack.set_transition_type(Gtk.StackTransitionType.NONE)
            stack.set_homogeneous(True)
            self._video_stack = stack
            thumb = video_thumbnail_path(self._path) if self._path else None
            loading = self._loading_widget(IMAGE_FIT_WIDTH, IMAGE_FIT_HEIGHT)
            loading.show_all()
            stack.add_named(loading, "loading")
            poster = self._poster_widget(thumb)
            video = playback.widget
            if video is None:
                video = Gtk.Box()
            video.set_size_request(IMAGE_FIT_WIDTH, IMAGE_FIT_HEIGHT)
            # Stack only switches to a child that is already visible.
            poster.show_all()
            video.show_all()
            stack.add_named(poster, "poster")
            stack.add_named(video, "video")
            stack.set_visible_child_name("poster" if thumb else "loading")
            frame.pack_start(stack, False, False, 0)
        frame.pack_start(self._media_controls(), False, False, 0)
        return frame

    def _poster_widget(self, thumb_path: Optional[str]) -> Gtk.Widget:
        """Show a cached thumbnail, or an empty box when none exists.

        @tags: #scope/widget #action/render #action/read #scope/file-ops #side-effect/filesystem
        """
        frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        frame.get_style_context().add_class("mc-preview-image")
        frame.set_halign(Gtk.Align.CENTER)
        image = Gtk.Image()
        image.set_halign(Gtk.Align.CENTER)
        if thumb_path:
            try:
                pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_size(
                    thumb_path,
                    IMAGE_FIT_WIDTH,
                    IMAGE_FIT_HEIGHT,
                )
                if pixbuf is not None:
                    image.set_from_pixbuf(_round_pixbuf(pixbuf, IMAGE_CORNER_RADIUS))
            except Exception as error:
                print(f"[miller] Failed to load video thumbnail: {error}")
        frame.pack_start(image, False, False, 0)
        frame.set_size_request(IMAGE_FIT_WIDTH, IMAGE_FIT_HEIGHT)
        return frame

    def _media_controls(self) -> Gtk.Widget:
        """Circular play/pause, seek scale, and elapsed clock.

        @tags: #scope/widget #action/render #action/bind #scope/file-ops #type/widget
        """
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.set_halign(Gtk.Align.FILL)
        row.set_size_request(IMAGE_FIT_WIDTH, -1)
        button = Gtk.Button()
        button.get_style_context().add_class("circular")
        button.get_style_context().add_class("mc-preview-play")
        button.set_valign(Gtk.Align.CENTER)
        button.connect("clicked", self._on_play_clicked)
        self._play_button = button
        self._set_play_icon(False)
        row.pack_start(button, False, False, 0)
        self._scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1, 0.01)
        self._scale.set_draw_value(False)
        self._scale.set_hexpand(True)
        self._scale.connect("button-press-event", self._on_seek_press)
        self._scale.connect("button-release-event", self._on_seek_release)
        self._scale.connect("change-value", self._on_seek)
        row.pack_start(self._scale, True, True, 0)
        self._media_spinner = Gtk.Spinner()
        self._media_spinner.start()
        row.pack_start(self._media_spinner, False, False, 0)
        self._elapsed = Gtk.Label(label="0:00 / 0:00")
        self._elapsed.set_halign(Gtk.Align.END)
        self._elapsed.set_valign(Gtk.Align.CENTER)
        row.pack_start(self._elapsed, False, False, 0)
        return row

    def _set_play_icon(self, playing: bool) -> None:
        """Swap the play button between start and pause glyphs.

        @tags: #scope/widget #action/render #action/toggle #subject/i18n
        """
        button = self._play_button
        if button is None:
            return
        name = "media-playback-pause-symbolic" if playing else "media-playback-start-symbolic"
        image = Gtk.Image.new_from_icon_name(name, Gtk.IconSize.BUTTON)
        button.set_image(image)
        button.set_always_show_image(True)
        button.set_tooltip_text(_("Pause") if playing else _("Play"))

    def _show_video_surface(self) -> None:
        """Reveal the gtksink once playback or seeking needs the real frame.

        @tags: #scope/widget #action/render #action/toggle
        """
        stack = self._video_stack
        if stack is not None:
            stack.set_visible_child_name("video")

    def _on_seek_press(self, _scale, _event) -> bool:
        """Remember that the user is dragging so the tick does not fight them.

        @tags: #scope/widget #action/bind
        """
        self._seeking = True
        return False

    def _on_seek_release(self, _scale, _event) -> bool:
        """Allow the tick to move the scale again.

        @tags: #scope/widget #action/bind
        """
        self._seeking = False
        return False

    def _on_seek(self, _scale, _scroll, value: float) -> bool:
        """Seek the preloaded pipeline. Switches video off the poster.

        @tags: #scope/widget #action/bind #scope/file-ops
        """
        playback = self._playback
        seek = getattr(playback, "seek", None) if playback is not None else None
        if seek is not None:
            if self._media_kind == "video":
                self._show_video_surface()
            seek(float(value))
            self._refresh_clock()
        return False

    def _on_play_clicked(self, _button: Gtk.Button) -> None:
        """Toggle play and pause on the pipeline opened at select time.

        @tags: #scope/widget #action/bind #action/toggle #scope/file-ops
        """
        playback = self._playback
        if playback is None:
            return
        if self._playing:
            pause = getattr(playback, "pause", None)
            if pause is not None:
                pause()
            self._playing = False
            self._set_play_icon(False)
            if self._tick:
                GLib.source_remove(self._tick)
                self._tick = 0
            return
        if self._media_kind == "video":
            self._show_video_surface()
        play = getattr(playback, "play", None)
        if play is not None:
            play()
        self._playing = True
        self._set_play_icon(True)
        if self._tick:
            GLib.source_remove(self._tick)
        self._tick = GLib.timeout_add(200, self._on_playback_tick)

    def _refresh_clock(self) -> None:
        """Update the elapsed label and scale from the current pipeline times.

        @tags: #scope/widget #action/render #action/read #scope/file-ops
        """
        playback = self._playback
        if playback is None or self._elapsed is None:
            return
        query = getattr(playback, "query_times", None)
        if query is None:
            return
        try:
            position, duration = query()
        except Exception:
            return
        if duration > 0:
            self._elapsed.set_text(f"{_format_clock(position)} / {_format_clock(duration)}")
            if self._scale is not None and not self._seeking:
                self._scale.set_value(position / float(duration))
        else:
            self._elapsed.set_text(f"{_format_clock(position)} / 0:00")

    def _on_playback_tick(self) -> bool:
        """Refresh the elapsed label and the scale from the pipeline.

        @tags: #scope/widget #action/render #scope/file-ops
        """
        if self._playback is None or not self._playing:
            self._tick = 0
            return False
        self._refresh_clock()
        return True

    def _on_bus_message(self, _bus, message) -> None:
        """Refresh duration, handle end-of-stream, or fall back on error.

        @tags: #scope/widget #action/bind #action/clear #scope/file-ops #complexity/high
        """
        try:
            from gi.repository import Gst

            message_type = message.type
            if message_type == Gst.MessageType.ERROR:
                err, _debug = message.parse_error()
                print(f"[miller] Playback error: {err}")
                self._fail_playback()
                return
            if message_type in (
                Gst.MessageType.ASYNC_DONE,
                Gst.MessageType.DURATION_CHANGED,
            ):
                self._media_ready()
                self._refresh_clock()
                return
            if message_type == Gst.MessageType.EOS:
                playback = self._playback
                if playback is not None:
                    seek = getattr(playback, "seek", None)
                    pause = getattr(playback, "pause", None)
                    if seek is not None:
                        seek(0.0)
                    if pause is not None:
                        pause()
                self._playing = False
                self._set_play_icon(False)
                if self._tick:
                    GLib.source_remove(self._tick)
                    self._tick = 0
                self._refresh_clock()
        except Exception:
            self._fail_playback()

    def _media_ready(self) -> None:
        """Preroll finished: hide the spinner and reveal the first frame.

        @tags: #scope/widget #action/render #action/toggle
        """
        spinner = self._media_spinner
        if spinner is not None:
            spinner.stop()
            spinner.hide()
        stack = self._video_stack
        if stack is not None and stack.get_visible_child_name() == "loading":
            stack.set_visible_child_name("video")

    def _fail_playback(self) -> None:
        """Stop the pipeline and show the icon plus the metadata already on screen.

        @tags: #scope/widget #action/clear #scope/file-ops
        """
        self._stop_playback()
        self._show_icon_body()

    def _stop_playback(self) -> None:
        """NULL the pipeline and drop the position tick.

        @tags: #scope/widget #action/clear #lifecycle/destroy #scope/file-ops
        """
        tick = self._tick
        self._tick = 0
        if tick:
            GLib.source_remove(tick)
        playback = self._playback
        self._playback = None
        self._playing = False
        self._play_button = None
        self._video_stack = None
        self._media_spinner = None
        self._media_kind = ""
        if playback is not None:
            stop = getattr(playback, "stop", None)
            if stop is not None:
                stop()

    def _image_frame(self, pixbuf: Optional[GdkPixbuf.Pixbuf], meta: dict) -> Gtk.Widget:
        """Frame a decoded, already-scaled pixbuf; a themed icon when None.

        @tags: #scope/file-ops #scope/widget #action/render #format/int #scope/shared #type/widget
        """
        frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        frame.get_style_context().add_class("mc-preview-image")
        frame.set_halign(Gtk.Align.CENTER)
        image = Gtk.Image()
        image.set_halign(Gtk.Align.CENTER)
        try:
            if pixbuf is None:
                raise ValueError("no pixbuf")
            image.set_from_pixbuf(_round_pixbuf(pixbuf, IMAGE_CORNER_RADIUS))
        except (GLib.Error, OSError, Exception):
            # Kind stays "image". The icon is only a stand-in for the pixels.
            image.set_from_icon_name(
                meta.get("icon_name") or "image-x-generic-symbolic",
                Gtk.IconSize.DIALOG,
            )
            image.set_pixel_size(LARGE_ICON)
        frame.pack_start(image, False, False, 0)
        return frame

    def _text_widget(self, text: str) -> Gtk.Widget:
        """_text_widget.

        @tags: #scope/file-ops #scope/widget #action/render
        """
        frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        frame.get_style_context().add_class("mc-preview-text")
        frame.set_halign(Gtk.Align.FILL)
        label = Gtk.Label(label=text)
        label.set_selectable(True)
        # Focus stays on the column. Mouse selection still works.
        label.set_can_focus(False)
        label.set_line_wrap(True)
        label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        label.set_halign(Gtk.Align.START)
        label.set_xalign(0)
        label.set_yalign(0)
        label.set_max_width_chars(40)
        frame.pack_start(label, False, False, 0)
        return frame

    def _icon_widget(self, meta: dict) -> Gtk.Widget:
        """_icon_widget.

        @tags: #scope/file-ops #scope/widget #action/render #format/int #scope/shared #type/widget
        """
        content_type = meta.get("content_type") or ""
        theme = Gtk.IconTheme.get_default()
        gicon = Gio.content_type_get_icon(content_type) if content_type else None
        info = None
        if gicon is not None and theme is not None:
            info = theme.lookup_by_gicon(gicon, LARGE_ICON, Gtk.IconLookupFlags.FORCE_SIZE)

        pixbuf = None
        symbolic = info is None or info.is_symbolic()
        if info is not None and not symbolic:
            try:
                pixbuf = info.load_icon()
            except (GLib.Error, OSError):
                pixbuf = None
        tint = icon_tint(pixbuf) if pixbuf is not None else None
        # A symbolic glyph and a grey full-color icon both have no hue.
        use_accent = symbolic or tint is None

        tile = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        tile.get_style_context().add_class("mc-preview-tile")
        tile.set_size_request(TILE_SIZE, TILE_SIZE)
        tile.set_halign(Gtk.Align.CENTER)
        image = Gtk.Image()
        image.set_halign(Gtk.Align.CENTER)
        image.set_valign(Gtk.Align.CENTER)
        tile.pack_start(image, True, True, 0)

        if use_accent:
            tile.get_style_context().add_class("mc-preview-tile-accent")
            self._set_accent_icon(image, tile, info, gicon, theme, meta)
        else:
            self._paint_tile_tint(tile, tint)
            image.set_from_pixbuf(pixbuf)
        return tile

    def _set_accent_icon(self, image, tile, info, gicon, theme, meta: dict) -> None:
        """Recolor a symbolic icon with the theme's selected foreground.

        @tags: #scope/widget #scope/file-ops #action/render #format/int #scope/shared
        """
        symbolic_info = info
        if gicon is not None and theme is not None and (info is None or not info.is_symbolic()):
            forced = theme.lookup_by_gicon(
                gicon,
                LARGE_ICON,
                Gtk.IconLookupFlags.FORCE_SIZE | Gtk.IconLookupFlags.FORCE_SYMBOLIC,
            )
            if forced is not None:
                symbolic_info = forced
        if symbolic_info is not None:
            try:
                colored, _was_symbolic = symbolic_info.load_symbolic_for_context(tile.get_style_context())
                image.set_from_pixbuf(colored)
                return
            except (GLib.Error, TypeError, ValueError):
                pass
        image.set_from_icon_name(
            meta.get("icon_name") or "text-x-generic-symbolic",
            Gtk.IconSize.DIALOG,
        )
        image.set_pixel_size(LARGE_ICON)

    def _paint_tile_tint(self, tile: Gtk.Widget, tint: tuple[int, int, int]) -> None:
        """Fill the tile with the icon's own color at low opacity.

        The stylesheet cannot name this color: it is sampled from the file's
        icon. The provider stays on the widget so the color survives a
        style refresh.

        @tags: #scope/widget #scope/file-ops #action/render
        """
        red, green, blue = tint
        provider = Gtk.CssProvider()
        css = f".mc-preview-tile {{ background-color: rgba({red}, {green}, {blue}, 0.28); }}"
        provider.load_from_data(css.encode("utf-8"))
        tile.get_style_context().add_provider(provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        tile._tint_provider = provider

    def _pack_heading(self, meta: dict) -> None:
        """Pack the file name and its type description.

        @tags: #scope/widget #action/render
        """
        self._pack_heading_text(self._title, meta.get("mime_description") or "")

    def _pack_heading_text(self, title: str, subtitle: str) -> None:
        """Pack a centered title and an optional subtitle.

        Args:
            title: Heading text.
            subtitle: Second line. Empty skips the label.

        @tags: #scope/widget #action/render
        """
        title_label = Gtk.Label(label=title)
        title_label.get_style_context().add_class("mc-preview-title")
        title_label.set_line_wrap(True)
        title_label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        title_label.set_justify(Gtk.Justification.CENTER)
        title_label.set_halign(Gtk.Align.CENTER)
        title_label.set_xalign(0.5)
        title_label.set_max_width_chars(24)
        self._content.pack_start(title_label, False, False, 0)
        if not subtitle:
            return
        sub = Gtk.Label(label=subtitle)
        sub.get_style_context().add_class("mc-preview-subtitle")
        sub.set_line_wrap(True)
        sub.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        sub.set_justify(Gtk.Justification.CENTER)
        sub.set_halign(Gtk.Align.CENTER)
        sub.set_xalign(0.5)
        sub.set_max_width_chars(28)
        self._content.pack_start(sub, False, False, 0)
