"""Widget tests for the Miller column, preview, and board."""

import base64
import contextlib
import cairo
import inspect
import os
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# This session's Wayland backend blocks inside the Gtk import. XWayland is
# available on DISPLAY, and the widgets do not choose a GDK backend.
if os.environ.get("GDK_BACKEND") == "wayland":
    os.environ["GDK_BACKEND"] = "x11"

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gtk", "3.0")
gi.require_version("Gst", "1.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, Pango

from miller.config import COLUMN_MIN_WIDTH, COLUMN_RIGHT_MARGIN
from miller.data import FileEntry, get_file_metadata
from miller.i18n import install, reset
from miller.ui import MillerColumn, MillerColumnsView, PreviewPane
from miller.ui.board import _right_margin_width
from miller.ui.column_list import ColumnListMixin
from miller.ui import dnd as dnd_module
from miller.ui.column import BACKGROUND_MENU_LABELS, CONTEXT_MENU_LABELS
from miller.ui.open_with import build_app_chooser
from miller.ui.preview import _PREVIEW_METADATA_FIELDS, icon_tint, pack_metadata_rows
import miller.data as data_module
import miller.preference as preference_module
import miller.preview_support as preview_support
import miller.ui.column as column_module
import miller.ui.preview as preview_module
import miller.ui.nemo_items as nemo_items
import miller.ui.open_with as open_with_module

_GTK_READY = None

_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

_EXPECTED_MENU = (
    "Open",
    "Open With",
    "Open in New Tab",
    "Open in New Window",
    "New Folder",
    "Cut",
    "Copy",
    "Paste",
    "Rename\u2026",
    "Move to Trash",
    "Copy Path",
    "Properties",
)


def ensure_gtk():
    """Initialize GTK once. Returns false when there is no display."""
    global _GTK_READY
    if _GTK_READY is not None:
        return _GTK_READY
    checked = Gtk.init_check([])
    ok = checked[0] if isinstance(checked, tuple) else bool(checked)
    if ok:
        Gtk.init([])
    _GTK_READY = bool(ok)
    return _GTK_READY


def _walk(widget):
    yield widget
    if isinstance(widget, Gtk.Container):
        for child in widget.get_children():
            yield from _walk(child)


def pump():
    context = GLib.main_context_default()
    for _ in range(8):
        while context.pending():
            context.iteration(False)


@contextlib.contextmanager
def isolated_icon_theme(emblems=(), mimetypes=()):
    """Run a test against a small private icon theme.

    Minimal CI runners may ship only an empty hicolor theme, while developer
    desktops provide full-color file icons and emblem names. Badge and
    accent-tile tests need deterministic lookups instead of host state.
    """
    settings = Gtk.Settings.get_default()
    theme = Gtk.IconTheme.get_default()
    if settings is None or theme is None:
        raise unittest.SkipTest("GTK icon theme unavailable")
    old_name = settings.get_property("gtk-icon-theme-name")
    old_path = list(theme.get_search_path())
    name = "MillerColumnsTestTheme"
    with tempfile.TemporaryDirectory() as tmp:
        base = os.path.join(tmp, "icons")
        theme_dir = os.path.join(base, name)
        dirs = []
        for folder, icon_names in (("emblems", emblems), ("mimetypes", mimetypes)):
            icon_names = tuple(icon_names)
            if not icon_names:
                continue
            rel = os.path.join("16x16", folder)
            os.makedirs(os.path.join(theme_dir, rel))
            dirs.append(rel)
            pixbuf = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 16, 16)
            pixbuf.fill(0xFF0000FF)
            for icon_name in icon_names:
                path = os.path.join(theme_dir, rel, f"{icon_name}.png")
                pixbuf.savev(path, "png", [], [])
        with open(os.path.join(theme_dir, "index.theme"), "w", encoding="utf-8") as handle:
            handle.write("[Icon Theme]\n")
            handle.write(f"Name={name}\n")
            handle.write(f"Directories={','.join(dirs)}\n")
            for rel in dirs:
                handle.write(f"\n[{rel}]\nSize=16\nType=Fixed\n")
        theme.set_search_path([base] + old_path)
        settings.set_property("gtk-icon-theme-name", name)
        theme.rescan_if_needed()
        try:
            yield
        finally:
            settings.set_property("gtk-icon-theme-name", old_name or "hicolor")
            theme.set_search_path(old_path)
            theme.rescan_if_needed()


def pump_until(predicate, seconds=2.0):
    """Iterate the main context until ``predicate`` is true or time runs out."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        pump()
        if predicate():
            return True
        time.sleep(0.02)
    return False


def wait_loaded(column, seconds=5.0):
    """Pump until ``column`` has finished its initial listing."""
    if not pump_until(lambda: not getattr(column, "_loading", False), seconds=seconds):
        raise AssertionError("column load timed out: %s" % column.directory_path)


def install_column_load_wait():
    """Block test construction on the initial listing.

    Production leaves the column loading. Existing tests read rows as soon
    as the column exists, so the test double waits unless a case opts out
    with ``MillerColumnsView._wait_for_column_load``.
    """
    if getattr(MillerColumnsView, "_load_wait_installed", False):
        return
    original = MillerColumnsView._make_column

    def wrapped(self, path):
        column = original(self, path)
        if getattr(MillerColumnsView, "_wait_for_column_load", False):
            wait_loaded(column)
        return column

    MillerColumnsView._make_column = wrapped
    MillerColumnsView._load_wait_installed = True
    MillerColumnsView._wait_for_column_load = True


install_column_load_wait()


def _delete_trashed(original_path: str) -> None:
    """Drop a file this test just trashed so the user trash stays clean."""
    info_dir = os.path.expanduser("~/.local/share/Trash/info")
    files_dir = os.path.expanduser("~/.local/share/Trash/files")
    if not os.path.isdir(info_dir):
        return
    for name in os.listdir(info_dir):
        info_path = os.path.join(info_dir, name)
        try:
            with open(info_path, encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            continue
        if original_path not in text:
            continue
        base = name[: -len(".trashinfo")] if name.endswith(".trashinfo") else name
        trashed_file = os.path.join(files_dir, base)
        if os.path.lexists(trashed_file):
            if os.path.isdir(trashed_file) and not os.path.islink(trashed_file):
                os.rmdir(trashed_file)
            else:
                os.remove(trashed_file)
        try:
            os.remove(info_path)
        except OSError:
            pass


def _has_ancestor(widget, ancestor) -> bool:
    current = widget.get_parent()
    while current is not None:
        if current is ancestor:
            return True
        current = current.get_parent()
    return False


def _walk(widget):
    yield widget
    if isinstance(widget, Gtk.Container):
        for child in widget.get_children():
            yield from _walk(child)


def _label_texts(widget):
    texts = []
    for child in _walk(widget):
        if isinstance(child, Gtk.Label):
            texts.append(child.get_text())
    return texts


def _entry_names(column):
    names = []
    for row in column.listbox.get_children():
        entry = getattr(row, "file_entry", None)
        if entry is not None:
            names.append(entry.name)
    return names


def _visible_names(column):
    """Names the column search still shows. Hidden rows stay in the list."""
    names = []
    for row in column.listbox.get_children():
        entry = getattr(row, "file_entry", None)
        if entry is None or not row.get_child_visible():
            continue
        names.append(entry.name)
    return names


def _focused_column(view):
    """Return the column that contains the window's current focus widget."""
    toplevel = view.get_toplevel()
    focused = toplevel.get_focus() if isinstance(toplevel, Gtk.Window) else None
    if focused is None:
        return None
    for column in view.columns:
        current = focused
        while current is not None:
            if current is column:
                return column
            current = current.get_parent()
    return None


def _current_columns(view):
    return [
        column
        for column in view.columns
        if column.get_style_context().has_class("mc-column-current")
    ]


def _menu_outline(menu):
    outline = []
    for item in menu.get_children():
        if isinstance(item, Gtk.SeparatorMenuItem):
            outline.append("---")
            continue
        label = item.get_label()
        if not label:
            texts = _label_texts(item)
            label = texts[0] if texts else None
        outline.append(label)
    return outline


def _row_named(column, name):
    for row in column.listbox.get_children():
        entry = getattr(row, "file_entry", None)
        if entry is not None and entry.name == name:
            return row
    raise AssertionError(name)


def _button_event(column, row, event_type, state=0):
    allocation = row.get_allocation()
    # EventButton.new, not Event.new: the signal handler reads button as an
    # int, and the generic Event wrapper hides that field.
    event = Gdk.EventButton.new(event_type)
    window = column.listbox.get_window()
    if window is not None:
        event.window = window
    event.button = 1
    event.x = allocation.x + max(allocation.width, 1) / 2
    event.y = allocation.y + max(allocation.height, 1) / 2
    event.x_root = event.x
    event.y_root = event.y
    event.state = state
    event.time = Gdk.CURRENT_TIME
    return event


def _click_row(column, row):
    """Press, pump, select, release, pump. Mirrors a ListBox that selects on release.

    Multiple mode makes ``select_row`` add a row. A plain click replaces the
    selection, so the previous rows are cleared without a notify first.
    """
    column.listbox.emit("button-press-event", _button_event(column, row, Gdk.EventType.BUTTON_PRESS))
    # Rows may be unallocated in the test window, so the press can miss the
    # row; a real press on a row always sets these.
    column._selection_from_user = True
    column._press_row = row
    pump()
    column._suppress_select = True
    try:
        column.listbox.unselect_all()
    finally:
        column._suppress_select = False
    column.listbox.select_row(row)
    column.listbox.emit("button-release-event", _button_event(column, row, Gdk.EventType.BUTTON_RELEASE))
    pump()



def _dispatch_key(toplevel, keyval, state=0):
    """Send a real key through GTK with a keyboard device.

    Direct handler calls never reach ListBox's Space binding. This is
    the same path the verification probe used.
    """
    display = Gdk.Display.get_default()
    seat = display.get_default_seat() if display is not None else None
    device = seat.get_keyboard() if seat is not None else None
    if device is None:
        raise unittest.SkipTest("no keyboard device")
    gdk_window = toplevel.get_window()
    if gdk_window is None:
        raise unittest.SkipTest("window is not realized")
    event = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
    event.window = gdk_window
    event.send_event = True
    event.keyval = keyval
    event.state = state
    event.time = Gdk.CURRENT_TIME
    keymap = Gdk.Keymap.get_for_display(display)
    found, keys = keymap.get_entries_for_keyval(keyval)
    if found and keys:
        event.hardware_keycode = keys[0].keycode
    event.set_device(device)
    Gtk.main_do_event(event)
    pump()


def _focused_row_entry(view):
    """Return the FileEntry on the focused ListBoxRow, or None."""
    toplevel = view.get_toplevel()
    focused = toplevel.get_focus() if isinstance(toplevel, Gtk.Window) else None
    current = focused
    while current is not None:
        if isinstance(current, Gtk.ListBoxRow):
            return getattr(current, "file_entry", None)
        current = current.get_parent()
    return None


class MillerColumnsUiTests(unittest.TestCase):
    def setUp(self):
        if not ensure_gtk():
            self.skipTest("GTK display unavailable")
        # Never touch the user's real width store.
        self._width_tmp = tempfile.TemporaryDirectory()
        self._old_width_store = data_module.DEFAULT_WIDTH_STORE_PATH
        self._old_sort_store = data_module.DEFAULT_SORT_STORE_PATH
        self._old_flags = data_module._preference_flags
        data_module.DEFAULT_WIDTH_STORE_PATH = os.path.join(self._width_tmp.name, "widths.json")
        data_module.DEFAULT_SORT_STORE_PATH = os.path.join(self._width_tmp.name, "sorts.json")
        data_module._preference_flags = lambda ignore, inherit: (False, False)
        preference_module._reset_caches()
        self.window = Gtk.Window()
        self.window.set_default_size(960, 480)
        self._nemo_saved = {
            "load_actions": nemo_items.load_actions,
            "load_scripts": nemo_items.load_scripts,
            "extension_items": nemo_items.extension_items,
            "run_action": nemo_items.run_action,
            "run_script": nemo_items.run_script,
        }
        nemo_items.load_actions = lambda *a, **k: []
        nemo_items.load_scripts = lambda *a, **k: []
        nemo_items.extension_items = lambda *a, **k: []
        # Background extras depend on the host (Templates, a terminal, pkexec).
        # Tests that care about them opt in. The rest keep the old layout.
        self._system_saved = {
            "terminal_available": data_module.terminal_available,
            "root_launch_available": data_module.root_launch_available,
            "list_document_templates": data_module.list_document_templates,
            "open_terminal": data_module.open_terminal,
            "open_as_root": data_module.open_as_root,
            "create_document": data_module.create_document,
        }
        data_module.terminal_available = lambda path: False
        data_module.root_launch_available = lambda path: False
        data_module.list_document_templates = lambda: None

    def tearDown(self):
        if hasattr(self, "_old_width_store"):
            data_module.DEFAULT_WIDTH_STORE_PATH = self._old_width_store
            data_module.DEFAULT_SORT_STORE_PATH = self._old_sort_store
            data_module._preference_flags = self._old_flags
            self._width_tmp.cleanup()
            preference_module._reset_caches()
        saved = getattr(self, "_nemo_saved", None)
        if saved is not None:
            for name, value in saved.items():
                setattr(nemo_items, name, value)
        system = getattr(self, "_system_saved", None)
        if system is not None:
            for name, value in system.items():
                setattr(data_module, name, value)
        window = getattr(self, "window", None)
        if window is not None:
            window.destroy()
            pump()

    def mount(self, view, wait=True):
        child = self.window.get_child()
        if child is not None:
            self.window.remove(child)
            child.destroy()
        self.window.add(view)
        self.window.show_all()
        rect = Gdk.Rectangle()
        rect.x = 0
        rect.y = 0
        rect.width = 960
        rect.height = 480
        view.size_allocate(rect)
        pump()
        if wait:
            for column in view.columns:
                wait_loaded(column)
        view._scroll_to_end()
        return view

    def test_constructor_signatures(self):
        column_params = list(inspect.signature(MillerColumn.__init__).parameters)
        self.assertEqual(
            column_params,
            [
                "self",
                "directory_path",
                "on_select",
                "on_activate_dir",
                "on_nav_left",
                "on_nav_right",
                "show_hidden",
            ],
        )
        self.assertIs(inspect.signature(MillerColumn.__init__).parameters["show_hidden"].default, False)

        view_params = list(inspect.signature(MillerColumnsView.__init__).parameters)
        self.assertEqual(
            view_params,
            ["self", "initial_path", "target_window", "on_active_path_changed", "show_hidden"],
        )
        self.assertIs(
            inspect.signature(MillerColumnsView.__init__).parameters["show_hidden"].default,
            False,
        )
        preview_params = list(inspect.signature(PreviewPane.update_file).parameters)
        self.assertEqual(preview_params, ["self", "path"])

    def test_root_column_lists_folder_then_file_and_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = os.path.join(tmp, "docs")
            os.makedirs(folder)
            with open(os.path.join(tmp, "readme.txt"), "w", encoding="utf-8") as handle:
                handle.write("hello")
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            self.assertEqual(_entry_names(column), ["docs", "readme.txt"])
            badges = [
                child.get_text()
                for child in _walk(column)
                if isinstance(child, Gtk.Label) and child.get_style_context().has_class("mc-column-count")
            ]
            self.assertEqual(badges, ["2 items"])
            self.assertIsNone(column.get_selected())

            single = os.path.join(tmp, "only")
            os.makedirs(single)
            with open(os.path.join(single, "one.txt"), "w", encoding="utf-8") as handle:
                handle.write("x")
            alone = self.mount(MillerColumnsView(single))
            alone_badges = [
                child.get_text()
                for child in _walk(alone.columns[0])
                if isinstance(child, Gtk.Label) and child.get_style_context().has_class("mc-column-count")
            ]
            self.assertEqual(alone_badges, ["1 item"])

    def test_selecting_folder_appends_column_without_preview(self):
        with tempfile.TemporaryDirectory() as tmp:
            sub = os.path.join(tmp, "sub")
            os.makedirs(sub)
            with open(os.path.join(sub, "inside.txt"), "w", encoding="utf-8") as handle:
                handle.write("inside")
            with open(os.path.join(tmp, "readme.txt"), "w", encoding="utf-8") as handle:
                handle.write("hello")
            view = self.mount(MillerColumnsView(tmp))
            view.columns[0].select_name("sub")
            view.flush_selection()
            self.assertEqual(len(view.columns), 2)
            self.assertEqual(view.columns[1].directory_path, os.path.abspath(sub))
            self.assertEqual(view.focused_index, 1)
            self.assertEqual(view.get_active_path(), os.path.abspath(sub))
            self.assertEqual(view.preview_pane.preview_kind, "")
            self.assertEqual(view.preview_pane.get_title(), "")
            # The pane stays inside its own scrolled window. That window is
            # not in the column strip until a file is selected. GTK inserts a
            # viewport, so the pane's direct parent is never the strip.
            self.assertFalse(_has_ancestor(view.preview_pane, view.columns_box))

            view.columns[0].select_name("sub")
            view.flush_selection()
            self.assertEqual(len(view.columns), 2)
            self.assertEqual(view.columns[1].directory_path, os.path.abspath(sub))

    @staticmethod
    def _press(column, kind, x=0.0, button=1):
        event = SimpleNamespace(type=kind, button=button, x_root=x, x=0.0)
        handler = (
            column._on_resize_release
            if kind == Gdk.EventType.BUTTON_RELEASE
            else column._on_resize_press
        )
        return handler(column.resize_handle, event)

    def _drag(self, column, dx):
        self._press(column, Gdk.EventType.BUTTON_PRESS, 100.0)
        column._on_resize_motion(
            column.resize_handle, SimpleNamespace(x_root=100.0 + dx)
        )
        self._press(column, Gdk.EventType.BUTTON_RELEASE, 100.0 + dx)
        pump()

    def test_resize_drag_clamps_and_persists_per_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            sub = os.path.join(tmp, "sub")
            os.makedirs(sub)
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            self.assertEqual(column.get_column_width(), 240)
            self._drag(column, 100)
            self.assertEqual(column.get_column_width(), 340)
            self.assertEqual(data_module.resolve_column_width(tmp), 340)
            self._drag(column, 5000)
            self.assertEqual(column.get_column_width(), 600)
            self._drag(column, -5000)
            self.assertEqual(column.get_column_width(), 140)
            self._drag(column, 150)
            # Another view of the same folder opens at the saved width.
            other = self.mount(MillerColumnsView(tmp))
            self.assertEqual(other.columns[0].get_column_width(), 290)
            # A different folder keeps the default.
            self.assertEqual(data_module.resolve_column_width(sub), 240)

    def test_resize_handle_highlight_on_enter_and_leave(self):
        with tempfile.TemporaryDirectory() as tmp:
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            context = column.resize_handle.get_style_context()
            hot = "mc-column-resize-handle--hot"
            self.assertFalse(context.has_class(hot))
            column._on_resize_enter(column.resize_handle, None)
            self.assertTrue(context.has_class(hot))
            column._on_resize_leave(column.resize_handle, None)
            self.assertFalse(context.has_class(hot))

    def test_resize_double_click_resets_and_clears_saved_width(self):
        with tempfile.TemporaryDirectory() as tmp:
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            self._drag(column, 120)
            self.assertEqual(column.get_column_width(), 360)
            self._press(column, Gdk.EventType.BUTTON_PRESS, 0.0)
            self._press(column, Gdk.EventType._2BUTTON_PRESS, 0.0)
            pump()
            self.assertEqual(column.get_column_width(), 240)
            self.assertEqual(data_module.resolve_column_width(tmp), 240)
            reopened = self.mount(MillerColumnsView(tmp))
            self.assertEqual(reopened.columns[0].get_column_width(), 240)

    def test_resize_keeps_horizontal_scroll(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = tmp
            for index in range(5):
                path = os.path.join(path, f"d{index}")
                os.makedirs(path)
            view = self.mount(MillerColumnsView(path))
            pump()
            adjustment = view.scroller.get_hadjustment()
            adjustment.set_value(0)
            pump()
            before = adjustment.get_value()
            self._press(view.columns[0], Gdk.EventType.BUTTON_PRESS, 100.0)
            self.assertTrue(view._resizing_column)
            view.columns[0]._on_resize_motion(
                view.columns[0].resize_handle, SimpleNamespace(x_root=180.0)
            )
            pump()
            self.assertEqual(adjustment.get_value(), before)
            self._press(view.columns[0], Gdk.EventType.BUTTON_RELEASE, 180.0)
            pump()
            self.assertFalse(view._resizing_column)

    def test_selecting_file_shows_text_preview_and_drops_extra_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            sub = os.path.join(tmp, "sub")
            os.makedirs(sub)
            note = os.path.join(tmp, "note.txt")
            with open(note, "w", encoding="utf-8") as handle:
                handle.write("hello miller")
            calls = []
            view = self.mount(MillerColumnsView(tmp, on_active_path_changed=calls.append))
            view.columns[0].select_name("sub")
            view.flush_selection()
            self.assertEqual(len(view.columns), 2)
            before = len(calls)
            view.columns[0].select_name("note.txt")
            view.flush_selection()
            self.assertEqual(len(view.columns), 1)
            self.assertEqual(view.focused_index, 0)
            self.assertEqual(view.get_active_path(), os.path.abspath(tmp))
            self.assertEqual(calls[before:], [os.path.abspath(tmp)])
            self.assertEqual(view.preview_pane.get_title(), "note.txt")
            self.assertEqual(view.preview_pane.preview_kind, "text")
            self.assertTrue(
                pump_until(lambda: "hello miller" in "\n".join(_label_texts(view.preview_pane)))
            )
            blob = "\n".join(_label_texts(view.preview_pane))
            meta = get_file_metadata(note)
            self.assertTrue(meta["size_human"] in blob or "Size" in blob)
            self.assertIn("hello miller", blob)
            self.assertNotIn("Criado em", blob)
            buttons = [child for child in _walk(view.preview_pane) if isinstance(child, Gtk.Button)]
            self.assertEqual(buttons, [])

    def test_folder_click_reports_opened_directory_and_keeps_accent(self):
        with tempfile.TemporaryDirectory() as tmp:
            sub = os.path.join(tmp, "sub")
            os.makedirs(sub)
            with open(os.path.join(sub, "inside.txt"), "w", encoding="utf-8") as handle:
                handle.write("inside")
            with open(os.path.join(tmp, "note.txt"), "w", encoding="utf-8") as handle:
                handle.write("n")
            calls = []
            view = self.mount(MillerColumnsView(tmp, on_active_path_changed=calls.append))
            _click_row(view.columns[0], _row_named(view.columns[0], "sub"))
            view.flush_selection()
            self.assertEqual(calls[-1], os.path.abspath(sub))
            self.assertEqual(view.focused_index, 1)
            self.assertEqual(view.get_active_path(), os.path.abspath(sub))
            self.assertEqual(len(view.columns), 2)
            self.assertEqual(_current_columns(view), [view.columns[0]])

            marked = len(calls)
            _click_row(view.columns[0], _row_named(view.columns[0], "sub"))
            view.flush_selection()
            self.assertEqual(len(calls), marked)
            self.assertEqual(view.focused_index, 1)
            self.assertEqual(len(view.columns), 2)
            self.assertEqual(_current_columns(view), [view.columns[0]])

            view.columns[0].select_name("note.txt")
            view.flush_selection()
            self.assertEqual(calls[-1], os.path.abspath(tmp))
            self.assertEqual(view.focused_index, 0)
            self.assertEqual(len(view.columns), 1)
            self.assertEqual(view.preview_pane.get_title(), "note.txt")
            self.assertEqual(_current_columns(view), [view.columns[0]])

    def test_keyboard_down_on_folder_waits_for_flush(self):
        with tempfile.TemporaryDirectory() as tmp:
            alpha = os.path.join(tmp, "alpha")
            os.makedirs(alpha)
            with open(os.path.join(tmp, "note.txt"), "w", encoding="utf-8") as handle:
                handle.write("n")
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            column.handle_key(Gdk.KEY_Down)
            self.assertEqual(column.get_selected().name, "alpha")
            self.assertFalse(column._keyboard_select)
            self.assertEqual(len(view.columns), 1)
            self.assertNotEqual(view._select_timer, 0)
            self.assertEqual(view._pending[1].name, "alpha")
            self.assertEqual(_current_columns(view), [column])
            view.flush_selection()
            self.assertEqual(view._select_timer, 0)
            self.assertIsNone(view._pending)
            self.assertEqual(len(view.columns), 2)
            self.assertEqual(view.columns[1].directory_path, os.path.abspath(alpha))

    def test_repeated_keyboard_down_opens_only_the_last_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            alpha = os.path.join(tmp, "alpha")
            beta = os.path.join(tmp, "beta")
            os.makedirs(alpha)
            os.makedirs(beta)
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            column.handle_key(Gdk.KEY_Down)
            column.handle_key(Gdk.KEY_KP_Down)
            self.assertEqual(column.get_selected().name, "beta")
            self.assertEqual(len(view.columns), 1)
            self.assertEqual(view._pending[1].name, "beta")
            view.flush_selection()
            self.assertEqual(len(view.columns), 2)
            self.assertEqual(view.columns[1].directory_path, os.path.abspath(beta))

    def test_folder_click_appends_without_flush(self):
        with tempfile.TemporaryDirectory() as tmp:
            sub = os.path.join(tmp, "sub")
            os.makedirs(sub)
            view = self.mount(MillerColumnsView(tmp))
            _click_row(view.columns[0], _row_named(view.columns[0], "sub"))
            self.assertEqual(len(view.columns), 2)
            self.assertEqual(view.columns[1].directory_path, os.path.abspath(sub))
            self.assertEqual(view._select_timer, 0)
            self.assertIsNone(view._pending)

    def test_keyboard_down_onto_file_waits_for_flush(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "alpha"))
            with open(os.path.join(tmp, "note.txt"), "w", encoding="utf-8") as handle:
                handle.write("hello")
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            column.handle_key(Gdk.KEY_Down)
            self.assertEqual(column.get_selected().name, "alpha")
            self.assertEqual(len(view.columns), 1)
            column.handle_key(Gdk.KEY_Down)
            self.assertEqual(column.get_selected().name, "note.txt")
            self.assertEqual(view.preview_pane.get_title(), "")
            self.assertEqual(len(view.columns), 1)
            self.assertNotEqual(view._select_timer, 0)
            self.assertEqual(view._pending[1].name, "note.txt")
            view.flush_selection()
            self.assertEqual(view._select_timer, 0)
            self.assertIsNone(view._pending)
            self.assertEqual(view.preview_pane.get_title(), "note.txt")
            self.assertEqual(view.preview_pane.preview_kind, "text")

    def test_click_cancels_pending_keyboard_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            alpha = os.path.join(tmp, "alpha")
            beta = os.path.join(tmp, "beta")
            os.makedirs(alpha)
            os.makedirs(beta)
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            column.handle_key(Gdk.KEY_Down)
            self.assertEqual(view._pending[1].name, "alpha")
            self.assertEqual(len(view.columns), 1)
            _click_row(column, _row_named(column, "beta"))
            self.assertEqual(len(view.columns), 2)
            self.assertEqual(view.columns[1].directory_path, os.path.abspath(beta))
            self.assertEqual(view._select_timer, 0)
            self.assertIsNone(view._pending)
            view.flush_selection()
            self.assertEqual(view.columns[1].directory_path, os.path.abspath(beta))

    def test_png_preview_kind_is_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            png = os.path.join(tmp, "dot.png")
            with open(png, "wb") as handle:
                handle.write(_PNG_1X1)
            view = self.mount(MillerColumnsView(tmp))
            view.columns[0].select_name("dot.png")
            view.flush_selection()
            self.assertEqual(view.preview_pane.preview_kind, "image")
            self.assertEqual(view.preview_pane.get_title(), "dot.png")

    def test_right_moves_to_child_and_selects_first_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            child = os.path.join(tmp, "child")
            os.makedirs(os.path.join(child, "alpha"))
            with open(os.path.join(child, "notes.txt"), "w", encoding="utf-8") as handle:
                handle.write("n")
            calls = []
            view = self.mount(MillerColumnsView(tmp, on_active_path_changed=calls.append))
            view.columns[0].select_name("child")
            view.flush_selection()
            handled = view.columns[0].handle_key(Gdk.KEY_Right)
            self.assertTrue(handled)
            self.assertEqual(view.focused_index, 1)
            selected = view.columns[1].get_selected()
            self.assertIsNotNone(selected)
            self.assertEqual(selected.name, "alpha")
            self.assertEqual(view.get_active_path(), os.path.abspath(child))
            self.assertIn(os.path.abspath(child), calls)
            self.assertEqual(calls[-1], os.path.abspath(child))
            self.assertEqual(len(view.columns), 2)
            # First row is a folder: highlight only, no grandchild and no preview.
            self.assertEqual(view.preview_pane.preview_kind, "")
            self.assertEqual(view.preview_pane.get_title(), "")
            self.assertFalse(_has_ancestor(view.preview_pane, view.columns_box))

    def test_right_into_files_shows_preview_for_first_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            child = os.path.join(tmp, "child")
            os.makedirs(child)
            note = os.path.join(child, "alpha.txt")
            with open(note, "w", encoding="utf-8") as handle:
                handle.write("hello preview")
            with open(os.path.join(child, "beta.txt"), "w", encoding="utf-8") as handle:
                handle.write("second")
            view = self.mount(MillerColumnsView(tmp))
            view.columns[0].select_name("child")
            view.flush_selection()
            handled = view.columns[0].handle_key(Gdk.KEY_Right)
            self.assertTrue(handled)
            self.assertEqual(view.focused_index, 1)
            selected = view.columns[1].get_selected()
            self.assertIsNotNone(selected)
            self.assertEqual(selected.name, "alpha.txt")
            self.assertEqual(len(view.columns), 2)
            self.assertEqual(view.preview_pane.get_title(), "alpha.txt")
            self.assertEqual(view.preview_pane.preview_kind, "text")
            self.assertTrue(_has_ancestor(view.preview_pane, view.columns_box))
            self.assertTrue(
                pump_until(lambda: "hello preview" in "\n".join(_label_texts(view.preview_pane)))
            )
            blob = "\n".join(_label_texts(view.preview_pane))
            self.assertIn("hello preview", blob)

    def test_left_returns_to_parent_and_preserves_grandchildren(self):
        with tempfile.TemporaryDirectory() as tmp:
            child = os.path.join(tmp, "child")
            alpha = os.path.join(child, "alpha")
            os.makedirs(alpha)
            with open(os.path.join(child, "notes.txt"), "w", encoding="utf-8") as handle:
                handle.write("n")
            view = self.mount(MillerColumnsView(tmp))
            view.columns[0].select_name("child")
            view.flush_selection()
            view.columns[0].handle_key(Gdk.KEY_Right)
            self.assertEqual(view.focused_index, 1)
            view.columns[1].select_name("notes.txt")
            view.flush_selection()
            view.columns[1].select_name("alpha")
            view.flush_selection()
            self.assertEqual(len(view.columns), 3)
            self.assertEqual(view.columns[2].directory_path, os.path.abspath(alpha))
            view.columns[1].handle_key(Gdk.KEY_Left)
            self.assertEqual(view.focused_index, 0)
            self.assertEqual(len(view.columns), 3)
            self.assertEqual(view.columns[0].directory_path, os.path.abspath(tmp))
            self.assertEqual(view.columns[1].directory_path, os.path.abspath(child))
            self.assertEqual(view.columns[2].directory_path, os.path.abspath(alpha))
            self.assertEqual(view.get_active_path(), os.path.abspath(tmp))

    def test_left_on_root_climbs_to_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = os.path.join(tmp, "parent")
            child = os.path.join(parent, "child")
            os.makedirs(child)
            with open(os.path.join(child, "keep.txt"), "w", encoding="utf-8") as handle:
                handle.write("k")
            view = self.mount(MillerColumnsView(child))
            self.assertEqual(view.columns[0].directory_path, os.path.abspath(child))
            view.columns[0].handle_key(Gdk.KEY_Left)
            self.assertEqual(view.focused_index, 0)
            self.assertEqual(view.columns[0].directory_path, os.path.abspath(parent))
            self.assertEqual(view.get_active_path(), os.path.abspath(parent))
            self.assertEqual(view.columns[1].directory_path, os.path.abspath(child))
            selected = view.columns[0].get_selected()
            self.assertIsNotNone(selected)
            self.assertEqual(os.path.abspath(selected.path), os.path.abspath(child))

    def test_set_root_path_keeps_left_columns_or_replaces_chain(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            sub = os.path.join(root, "sub")
            deep = os.path.join(sub, "deep")
            os.makedirs(deep)
            note = os.path.join(deep, "note.txt")
            with open(note, "w", encoding="utf-8") as handle:
                handle.write("deep note")
            elsewhere = os.path.join(tmp, "elsewhere")
            os.makedirs(elsewhere)
            calls = []
            view = self.mount(MillerColumnsView(root, on_active_path_changed=calls.append))
            view.columns[0].select_name("sub")
            view.flush_selection()
            view.columns[1].select_name("deep")
            view.flush_selection()
            view.columns[2].select_name("note.txt")
            view.flush_selection()
            self.assertEqual(len(view.columns), 3)
            self.assertTrue(_has_ancestor(view.preview_pane, view.columns_box))
            left = view.columns[0]
            child = view.columns[2]
            marked = len(calls)
            view.set_root_path(root)
            self.assertIs(view.columns[0], left)
            self.assertEqual(view.focused_index, 0)
            self.assertEqual(view.get_active_path(), os.path.abspath(root))
            self.assertEqual(len(view.columns), 3)
            self.assertIs(view.columns[2], child)
            self.assertEqual(view.columns[2].directory_path, os.path.abspath(deep))
            self.assertTrue(_has_ancestor(view.preview_pane, view.columns_box))
            self.assertEqual(view.preview_pane.get_title(), "note.txt")
            self.assertEqual(calls[-1], os.path.abspath(root))

            view.set_root_path(sub)
            self.assertIs(view.columns[0], left)
            self.assertEqual(view.columns[0].directory_path, os.path.abspath(root))
            self.assertEqual(view.focused_index, 1)
            self.assertEqual(view.get_active_path(), os.path.abspath(sub))
            self.assertIs(view.columns[2], child)
            self.assertEqual(view.columns[2].directory_path, os.path.abspath(deep))
            self.assertTrue(_has_ancestor(view.preview_pane, view.columns_box))
            self.assertEqual(view.preview_pane.get_title(), "note.txt")
            self.assertEqual(calls[-1], os.path.abspath(sub))

            again = len(calls)
            view.set_root_path(sub)
            self.assertEqual(len(calls), again)
            self.assertEqual(marked < len(calls), True)

            view.set_root_path(elsewhere)
            self.assertEqual(len(view.columns), 1)
            self.assertEqual(view.columns[0].directory_path, os.path.abspath(elsewhere))
            self.assertEqual(view.focused_index, 0)
            self.assertEqual(view.get_active_path(), os.path.abspath(elsewhere))
            self.assertFalse(_has_ancestor(view.preview_pane, view.columns_box))
            self.assertEqual(calls[-1], os.path.abspath(elsewhere))

    def test_create_rename_and_trash(self):
        home = os.path.expanduser("~")
        with tempfile.TemporaryDirectory(dir=home) as tmp:
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            created = column.create_folder("Docs")
            self.assertTrue(os.path.isdir(created))
            self.assertEqual(os.path.basename(created), "Docs")
            selected = column.get_selected()
            self.assertIsNotNone(selected)
            self.assertEqual(selected.name, "Docs")

            column.commit_rename("Docs2")
            renamed = os.path.join(os.path.abspath(tmp), "Docs2")
            self.assertTrue(os.path.isdir(renamed))
            self.assertFalse(os.path.exists(created))
            self.assertEqual(column.get_selected().name, "Docs2")
            self.assertIn("Docs2", _entry_names(column))
            self.assertNotIn("Docs", _entry_names(column))

            column.delete_selected()
            if os.path.exists(renamed):
                self.skipTest("trash unavailable")
            self.assertNotIn("Docs2", _entry_names(column))
            self.assertIsNone(column.get_selected())
            _delete_trashed(renamed)

    def test_invalid_rename_leaves_the_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            created = column.create_folder("Docs")
            column.commit_rename("bad/name")
            self.assertTrue(os.path.isdir(created))
            self.assertEqual(column.get_selected().name, "Docs")
            self.assertIn("Docs", _entry_names(column))

    def test_context_menu_labels_and_properties(self):
        self.assertEqual(CONTEXT_MENU_LABELS, _EXPECTED_MENU)
        calls = []
        original = column_module.show_item_properties
        column_module.show_item_properties = (
            lambda paths: calls.append(list(paths)) or True
        )
        try:
            with tempfile.TemporaryDirectory() as tmp:
                note = os.path.join(tmp, "note.txt")
                with open(note, "w", encoding="utf-8") as handle:
                    handle.write("meta")
                view = self.mount(MillerColumnsView(tmp))
                column = view.columns[0]
                column.select_name("note.txt")
                self.assertFalse(hasattr(column, "build_properties_dialog"))
                column._menu_properties()
                self.assertEqual(calls, [[os.path.abspath(note)]])
        finally:
            column_module.show_item_properties = original

    def test_show_hidden_is_local_to_the_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "visible.txt"), "w", encoding="utf-8") as handle:
                handle.write("v")
            with open(os.path.join(tmp, ".secret"), "w", encoding="utf-8") as handle:
                handle.write("s")
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            self.assertIn("visible.txt", _entry_names(column))
            self.assertNotIn(".secret", _entry_names(column))
            column.set_show_hidden(True)
            self.assertIn(".secret", _entry_names(column))
            self.assertTrue(column.show_hidden)
            column.set_show_hidden(False)
            self.assertNotIn(".secret", _entry_names(column))
            self.assertFalse(column.show_hidden)

    def test_set_show_hidden_same_value_skips_refresh(self):
        import miller.ui.column_list as column_list

        with tempfile.TemporaryDirectory() as tmp:
            held = {}
            real = column_list.list_directory_async
            refreshes = []

            def fake(path, show_hidden, cancellable, callback):
                held["callback"] = callback
                held["cancellable"] = cancellable

            column_list.list_directory_async = fake
            previous = MillerColumnsView._wait_for_column_load
            MillerColumnsView._wait_for_column_load = False
            try:
                column = MillerColumn(
                    tmp,
                    lambda *_args: None,
                    lambda *_args: None,
                    lambda *_args: None,
                    lambda *_args: None,
                )
                column.refresh = lambda: refreshes.append(True)
                self.assertTrue(column._loading)
                self.assertFalse(column.show_hidden)
                column.set_show_hidden(False)
                self.assertEqual(refreshes, [])
                self.assertTrue(column._loading)
                self.assertFalse(
                    held["cancellable"].is_cancelled()
                    if held.get("cancellable") is not None
                    else False
                )
            finally:
                column_list.list_directory_async = real
                MillerColumnsView._wait_for_column_load = previous

    def test_view_show_hidden_seeds_new_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            child = os.path.join(tmp, "child")
            os.makedirs(child)
            with open(os.path.join(tmp, ".secret"), "w", encoding="utf-8") as handle:
                handle.write("s")
            with open(os.path.join(child, "note.txt"), "w", encoding="utf-8") as handle:
                handle.write("n")
            view = self.mount(MillerColumnsView(tmp, show_hidden=True))
            column = view.columns[0]
            self.assertTrue(view.show_hidden)
            self.assertTrue(column.show_hidden)
            self.assertIn(".secret", _entry_names(column))
            refreshes = []
            original_refresh = column.refresh

            def spy_refresh():
                refreshes.append(True)
                return original_refresh()

            column.refresh = spy_refresh
            column.set_show_hidden(True)
            self.assertEqual(refreshes, [])
            column.select_name("child")
            view.flush_selection()
            self.assertTrue(column.handle_key(Gdk.KEY_Right))
            wait_loaded(view.columns[-1])
            child_column = view.columns[-1]
            self.assertTrue(child_column.show_hidden)
            self.assertEqual(child_column.directory_path, os.path.abspath(child))

    def test_ctrl_h_toggles_hidden_on_that_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "visible.txt"), "w", encoding="utf-8") as handle:
                handle.write("v")
            with open(os.path.join(tmp, ".secret"), "w", encoding="utf-8") as handle:
                handle.write("s")
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            handled = column.handle_key(Gdk.KEY_h, Gdk.ModifierType.CONTROL_MASK)
            self.assertTrue(handled)
            self.assertIn(".secret", _entry_names(column))
            column.handle_key(Gdk.KEY_h, Gdk.ModifierType.CONTROL_MASK)
            self.assertNotIn(".secret", _entry_names(column))

    def test_return_on_file_calls_open_file_default(self):
        opened = []
        original = column_module.open_file_default
        column_module.open_file_default = lambda path: opened.append(path)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                note = os.path.join(tmp, "note.txt")
                with open(note, "w", encoding="utf-8") as handle:
                    handle.write("open-me")
                view = self.mount(MillerColumnsView(tmp))
                column = view.columns[0]
                column.select_name("note.txt")
                handled = column.handle_key(Gdk.KEY_Return, 0)
                self.assertTrue(handled)
                self.assertEqual(opened, [os.path.abspath(note)])
        finally:
            column_module.open_file_default = original

    def test_empty_directory_placeholder_ignores_arrows(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty = os.path.join(tmp, "empty")
            os.makedirs(empty)
            view = self.mount(MillerColumnsView(empty))
            column = view.columns[0]
            self.assertEqual(_entry_names(column), [])
            self.assertIsNone(column.get_selected())
            blob = "\n".join(_label_texts(column))
            self.assertIn("Empty folder", blob)
            column.handle_key(Gdk.KEY_Down)
            column.handle_key(Gdk.KEY_Up)
            column.handle_key(Gdk.KEY_Right)
            self.assertIsNone(column.get_selected())
            self.assertEqual(len(view.columns), 1)


    def test_portuguese_catalog_empty_folder_and_badge(self):
        install(languages=["pt"])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                view = self.mount(MillerColumnsView(tmp))
                blob = "\n".join(_label_texts(view.columns[0]))
                self.assertIn("Pasta vazia", blob)
            with tempfile.TemporaryDirectory() as tmp:
                os.makedirs(os.path.join(tmp, "docs"))
                with open(os.path.join(tmp, "readme.txt"), "w", encoding="utf-8") as handle:
                    handle.write("hello")
                filled = self.mount(MillerColumnsView(tmp))
                badges = [
                    child.get_text()
                    for child in _walk(filled.columns[0])
                    if isinstance(child, Gtk.Label) and child.get_style_context().has_class("mc-column-count")
                ]
                self.assertEqual(badges, ["2 itens"])
        finally:
            reset()

    def test_refocus_keeps_up_down_in_the_clicked_column(self):
        """Tab return focuses the accent column, so Up/Down does not prune to the root."""
        with tempfile.TemporaryDirectory() as tmp:
            beta = os.path.join(tmp, "beta")
            child = os.path.join(beta, "child")
            os.makedirs(os.path.join(child, "leaf"))
            os.makedirs(os.path.join(child, "other"))
            os.makedirs(os.path.join(tmp, "alpha"))
            with open(os.path.join(tmp, "zed.txt"), "w", encoding="utf-8") as handle:
                handle.write("z")
            view = self.mount(MillerColumnsView(tmp))
            _click_row(view.columns[0], _row_named(view.columns[0], "beta"))
            view.flush_selection()
            _click_row(view.columns[1], _row_named(view.columns[1], "child"))
            view.flush_selection()
            _click_row(view.columns[2], _row_named(view.columns[2], "leaf"))
            view.flush_selection()
            self.assertEqual(view.focused_index, 3)
            self.assertEqual(len(view.columns), 4)
            view.focus_active_column()
            self.assertIs(_focused_column(view), view.columns[2])
            self.assertEqual(view.columns[2].get_selected().name, "leaf")
            _focused_column(view).handle_key(Gdk.KEY_Down)
            view.flush_selection()
            self.assertEqual(view.focused_index, 3)
            self.assertEqual(
                [column.directory_path for column in view.columns],
                [
                    os.path.abspath(tmp),
                    os.path.abspath(beta),
                    os.path.abspath(child),
                    os.path.abspath(os.path.join(child, "other")),
                ],
            )
            self.assertEqual(view.columns[0].get_selected().name, "beta")
            self.assertEqual(view.columns[2].get_selected().name, "other")

    def test_right_moves_keyboard_focus_into_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            child = os.path.join(tmp, "child")
            os.makedirs(os.path.join(child, "alpha"))
            with open(os.path.join(child, "notes.txt"), "w", encoding="utf-8") as handle:
                handle.write("n")
            view = self.mount(MillerColumnsView(tmp))
            view.columns[0].select_name("child")
            view.flush_selection()
            view.focus_active_column()
            focused = _focused_column(view)
            self.assertIs(focused, view.columns[0])
            focused.handle_key(Gdk.KEY_Right)
            self.assertEqual(view.focused_index, 1)
            self.assertIs(_focused_column(view), view.columns[1])
            entry = _focused_row_entry(view)
            self.assertIsNotNone(entry)
            self.assertEqual(entry.name, "alpha")
            self.assertEqual(view.columns[1].get_selected().name, "alpha")
            _focused_column(view).handle_key(Gdk.KEY_Down)
            self.assertEqual(view.columns[1].get_selected().name, "notes.txt")
            self.assertEqual(view.columns[0].get_selected().name, "child")

    def test_left_moves_focus_back_to_parent_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            child = os.path.join(tmp, "child")
            os.makedirs(os.path.join(child, "alpha"))
            with open(os.path.join(child, "notes.txt"), "w", encoding="utf-8") as handle:
                handle.write("n")
            view = self.mount(MillerColumnsView(tmp))
            view.columns[0].select_name("child")
            view.flush_selection()
            view.focus_active_column()
            _focused_column(view).handle_key(Gdk.KEY_Right)
            self.assertIs(_focused_column(view), view.columns[1])
            _focused_column(view).handle_key(Gdk.KEY_Left)
            self.assertEqual(view.focused_index, 0)
            self.assertIs(_focused_column(view), view.columns[0])
            entry = _focused_row_entry(view)
            self.assertIsNotNone(entry)
            self.assertEqual(entry.name, "child")

    def test_left_on_root_focuses_selected_row_in_new_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = os.path.join(tmp, "parent")
            child = os.path.join(parent, "child")
            os.makedirs(child)
            with open(os.path.join(child, "keep.txt"), "w", encoding="utf-8") as handle:
                handle.write("k")
            view = self.mount(MillerColumnsView(child))
            view.focus_active_column()
            _focused_column(view).handle_key(Gdk.KEY_Left)
            self.assertEqual(view.focused_index, 0)
            self.assertIs(_focused_column(view), view.columns[0])
            entry = _focused_row_entry(view)
            self.assertIsNotNone(entry)
            self.assertEqual(entry.name, "child")
            self.assertEqual(view.columns[0].get_selected().name, "child")

    def test_right_on_empty_folder_keeps_focus(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty = os.path.join(tmp, "empty")
            os.makedirs(empty)
            calls = []
            view = self.mount(MillerColumnsView(tmp, on_active_path_changed=calls.append))
            view.columns[0].select_name("empty")
            view.flush_selection()
            view.focus_active_column()
            marked = len(calls)
            active = view.get_active_path()
            self.assertEqual(active, os.path.abspath(empty))
            _focused_column(view).handle_key(Gdk.KEY_Right)
            self.assertEqual(view.focused_index, 1)
            self.assertIs(_focused_column(view), view.columns[0])
            entry = _focused_row_entry(view)
            self.assertIsNotNone(entry)
            self.assertEqual(entry.name, "empty")
            self.assertEqual(view.get_active_path(), active)
            self.assertEqual(len(calls), marked)
            self.assertEqual(len(view.columns), 2)
            self.assertEqual(view.columns[1].directory_path, os.path.abspath(empty))

    def test_initial_focus_is_inside_root_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.txt"), "w", encoding="utf-8") as handle:
                handle.write("a")
            view = self.mount(MillerColumnsView(tmp))
            self.assertIs(_focused_column(view), view.columns[0])
            self.assertIsNone(view.columns[0].get_selected())

    def test_refresh_keeps_focus_in_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.txt"), "w", encoding="utf-8") as handle:
                handle.write("a")
            with open(os.path.join(tmp, ".secret"), "w", encoding="utf-8") as handle:
                handle.write("s")
            elsewhere = os.path.join(tmp, "elsewhere")
            os.makedirs(elsewhere)
            view = self.mount(MillerColumnsView(tmp))
            view.focus_active_column()
            _focused_column(view).handle_key(Gdk.KEY_h, Gdk.ModifierType.CONTROL_MASK)
            self.assertIsNotNone(_focused_column(view))
            self.assertIs(_focused_column(view), view.columns[0])
            view.set_root_path(elsewhere)
            self.assertIsNotNone(_focused_column(view))
            self.assertIs(_focused_column(view), view.columns[0])

    def test_rename_escape_returns_focus_to_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            column.create_folder("Docs")
            rename = None
            for row in column.listbox.get_children():
                rename = getattr(row, "rename_widget", None)
                if rename is not None:
                    break
            self.assertIsNotNone(rename)
            self.assertIs(self.window.get_focus(), rename)
            # Escape is handled by the entry, not the column's handle_key.
            event = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
            event.keyval = Gdk.KEY_Escape
            event.state = 0
            column._on_rename_key(rename, event)
            self.assertIs(_focused_column(view), column)
            entry = _focused_row_entry(view)
            self.assertIsNotNone(entry)
            self.assertEqual(entry.name, "Docs")
            self.assertEqual(column.get_selected().name, "Docs")

    def test_rename_selects_stem_keeps_focus_and_uses_flat_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("report.txt", "archive.tar.gz", "Makefile", ".bashrc"):
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as handle:
                    handle.write(name)
            os.makedirs(os.path.join(tmp, "folder.v1"))
            view = self.mount(MillerColumnsView(tmp, show_hidden=True))
            column = view.columns[0]

            cases = (
                ("report.txt", (0, 6)),
                ("archive.tar.gz", (0, 11)),
                ("Makefile", (0, 8)),
                (".bashrc", (0, 7)),
                ("folder.v1", (0, 9)),
            )
            for name, expected_bounds in cases:
                column.select_name(name)
                view.flush_selection()
                column.begin_rename()
                row = _row_named(column, name)
                rename = getattr(row, "rename_widget", None)
                self.assertIsNotNone(rename, name)
                self.assertFalse(rename.get_has_frame(), name)
                self.assertTrue(
                    rename.get_style_context().has_class("mc-rename-entry"),
                    name,
                )
                self.assertIs(self.window.get_focus(), rename, name)
                self.assertEqual(tuple(rename.get_selection_bounds()), expected_bounds, name)

                # A custom cursor selection must survive column.focus_row() and
                # view.focus_active_column() without resetting to (0, -1).
                rename.select_region(1, 3)
                column.focus_row()
                self.assertIs(self.window.get_focus(), rename, name)
                self.assertEqual(tuple(rename.get_selection_bounds()), (1, 3), name)

                view.focus_active_column()
                self.assertIs(self.window.get_focus(), rename, name)
                self.assertEqual(tuple(rename.get_selection_bounds()), (1, 3), name)

                # Calling begin_rename again on an open widget restores stem selection.
                column.begin_rename()
                self.assertIs(self.window.get_focus(), rename, name)
                self.assertEqual(tuple(rename.get_selection_bounds()), expected_bounds, name)

                column._end_rename_widget()

            # Context-menu "Rename…" activation followed by menu popdown / focus loss
            # restores focus and stem selection on the next idle tick.
            column.select_name("report.txt")
            view.flush_selection()
            menu = column._build_context_menu()
            rename_item = next(
                item for item in menu.get_children() if item.get_label() == "Rename\u2026"
            )
            rename_item.activate()
            row = _row_named(column, "report.txt")
            rename = getattr(row, "rename_widget", None)
            self.assertIsNotNone(rename)
            # Simulate Gtk.Menu popdown moving focus back to the row before idle runs.
            row.grab_focus()
            self.assertIs(self.window.get_focus(), row)
            pump()
            self.assertIs(self.window.get_focus(), rename)
            self.assertEqual(tuple(rename.get_selection_bounds()), (0, 6))
            column._end_rename_widget()

    def test_create_folder_disambiguates_existing_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "New Folder"))
            view = self.mount(MillerColumnsView(tmp))
            created = view.columns[0].create_folder()
            self.assertEqual(os.path.basename(created), "New Folder 2")
            self.assertTrue(os.path.isdir(created))
            self.assertEqual(view.columns[0].get_selected().name, "New Folder 2")

    def test_preview_content_is_fixed_and_has_no_buttons(self):
        pane = PreviewPane()
        self.assertEqual(
            [child for child in _walk(pane) if isinstance(child, Gtk.Button)],
            [],
        )
        content = next(
            child for child in _walk(pane) if child.get_style_context().has_class("mc-preview-content")
        )
        width, _height = content.get_size_request()
        self.assertEqual(width, 360)
        self.assertEqual(content.get_halign(), Gtk.Align.START)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        meta = {
            "mime_description": "Texto",
            "size_human": "1 B",
            "ctime_human": "01/01/2020 00:00",
            "mtime_human": "",
            "atime_human": "02/01/2020 00:00",
            "permissions": "rw-r--r-- (644)",
            "path": "/tmp/a/very/long/path/note.txt",
        }
        pack_metadata_rows(box, meta)
        labels = _label_texts(box)
        self.assertIn("INFORMATION", labels)
        self.assertIn("Type", labels)
        self.assertIn("Created", labels)
        self.assertIn("Last access", labels)
        self.assertIn("Permissions", labels)
        self.assertIn("Path", labels)
        self.assertNotIn("Modified", labels)
        path_label = next(
            child
            for child in _walk(box)
            if isinstance(child, Gtk.Label) and child.get_text() == meta["path"]
        )
        self.assertEqual(path_label.get_ellipsize(), Pango.EllipsizeMode.MIDDLE)
        self.assertEqual(path_label.get_tooltip_text(), meta["path"])
        self.assertTrue(path_label.get_selectable())
        self.assertFalse(path_label.get_line_wrap())

        preview_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        pack_metadata_rows(preview_box, meta, fields=_PREVIEW_METADATA_FIELDS)
        preview_labels = _label_texts(preview_box)
        self.assertIn("Size", preview_labels)
        self.assertNotIn("Type", preview_labels)
        self.assertNotIn("Path", preview_labels)
        self.assertNotIn(meta["path"], preview_labels)

    def test_icon_tint_saturated_and_grey(self):
        red = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 8, 8)
        red.fill(0xFF0000FF)
        tint = icon_tint(red)
        self.assertIsNotNone(tint)
        red_channel, green_channel, blue_channel = tint
        self.assertGreater(red_channel, 200)
        self.assertLess(green_channel, 30)
        self.assertLess(blue_channel, 30)

        grey = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 8, 8)
        grey.fill(0x808080FF)
        self.assertIsNone(icon_tint(grey))

    def test_symbolic_icon_uses_accent_tile(self):
        icon_theme = isolated_icon_theme(mimetypes=("application-pdf", "x-office-document"))
        icon_theme.__enter__()
        self.addCleanup(icon_theme.__exit__, None, None, None)
        with tempfile.TemporaryDirectory() as tmp:
            pdf = os.path.join(tmp, "spec.pdf")
            with open(pdf, "wb") as handle:
                handle.write(b"%PDF-1.4")
            pane = PreviewPane()
            pane.update_file(pdf)
            # The fake PDF fails in the worker, which restores the icon.
            self.assertTrue(
                pump_until(
                    lambda: any(
                        child.get_style_context().has_class("mc-preview-tile")
                        for child in _walk(pane)
                    )
                )
            )
            tiles = [child for child in _walk(pane) if child.get_style_context().has_class("mc-preview-tile")]
            self.assertTrue(tiles)
            self.assertFalse(tiles[0].get_style_context().has_class("mc-preview-tile-accent"))

            original = Gtk.IconInfo.is_symbolic
            Gtk.IconInfo.is_symbolic = lambda _info: True
            try:
                pane.update_file(pdf)
                # The icon is built when the worker fails, so keep the patch.
                self.assertTrue(
                    pump_until(
                        lambda: any(
                            child.get_style_context().has_class("mc-preview-tile")
                            for child in _walk(pane)
                        )
                    )
                )
            finally:
                Gtk.IconInfo.is_symbolic = original
            tiles = [child for child in _walk(pane) if child.get_style_context().has_class("mc-preview-tile")]
            self.assertTrue(tiles)
            self.assertTrue(tiles[0].get_style_context().has_class("mc-preview-tile-accent"))

    def test_narrow_window_scrolls_to_the_end(self):
        self.window.set_default_size(500, 420)
        with tempfile.TemporaryDirectory() as tmp:
            child = os.path.join(tmp, "child")
            nested = os.path.join(child, "nested")
            os.makedirs(nested)
            with open(os.path.join(nested, "note.txt"), "w", encoding="utf-8") as handle:
                handle.write("n")
            view = MillerColumnsView(tmp)
            self.window.add(view)
            self.window.show_all()
            self.window.resize(500, 420)
            rect = Gdk.Rectangle()
            rect.x = 0
            rect.y = 0
            rect.width = 500
            rect.height = 420
            view.size_allocate(rect)
            pump()
            view.columns[0].select_name("child")
            view.flush_selection()
            view.columns[1].select_name("nested")
            view.flush_selection()
            view.columns[2].select_name("note.txt")
            view.flush_selection()
            pump()
            view.size_allocate(rect)
            pump()
            adjustment = view.scroller.get_hadjustment()
            upper = adjustment.get_upper()
            page = adjustment.get_page_size()
            self.assertGreater(upper, page)
            self.assertAlmostEqual(adjustment.get_value(), upper - page, places=3)
            self.assertGreaterEqual(len(view.columns), 3)
            self.assertTrue(_has_ancestor(view.preview_pane, view.columns_box))

    def test_current_column_marker_follows_selection_and_arrows(self):
        with tempfile.TemporaryDirectory() as tmp:
            child = os.path.join(tmp, "child")
            os.makedirs(os.path.join(child, "alpha"))
            with open(os.path.join(tmp, "note.txt"), "w", encoding="utf-8") as handle:
                handle.write("n")
            view = self.mount(MillerColumnsView(tmp))
            self.assertEqual(_current_columns(view), [view.columns[0]])

            view.columns[0].select_name("child")
            self.assertEqual(_current_columns(view), [view.columns[0]])
            view.flush_selection()
            self.assertEqual(len(view.columns), 2)
            self.assertEqual(_current_columns(view), [view.columns[0]])

            view.columns[0].handle_key(Gdk.KEY_Right)
            self.assertEqual(_current_columns(view), [view.columns[1]])

            view.columns[1].handle_key(Gdk.KEY_Left)
            self.assertEqual(_current_columns(view), [view.columns[0]])

            view.columns[0].select_name("note.txt")
            self.assertEqual(_current_columns(view), [view.columns[0]])
            view.flush_selection()
            self.assertEqual(len(view.columns), 1)
            self.assertEqual(_current_columns(view), [view.columns[0]])

            parent = os.path.join(tmp, "parent")
            nested = os.path.join(parent, "nested")
            os.makedirs(nested)
            climbed = self.mount(MillerColumnsView(nested))
            climbed.columns[0].handle_key(Gdk.KEY_Left)
            self.assertEqual(climbed.focused_index, 0)
            self.assertEqual(_current_columns(climbed), [climbed.columns[0]])

            climbed.set_root_path(parent)
            self.assertEqual(_current_columns(climbed), [climbed.columns[climbed.focused_index]])
            self.assertEqual(len(_current_columns(climbed)), 1)

    def test_folder_click_keeps_selection_and_appends_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            sub = os.path.join(tmp, "sub")
            os.makedirs(sub)
            with open(os.path.join(sub, "inside.txt"), "w", encoding="utf-8") as handle:
                handle.write("inside")
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            row = _row_named(column, "sub")
            _click_row(column, row)
            view.flush_selection()
            selected = column.get_selected()
            self.assertIsNotNone(selected)
            self.assertEqual(selected.name, "sub")
            self.assertEqual(len(view.columns), 2)
            self.assertEqual(view.columns[1].directory_path, os.path.abspath(sub))
            self.assertEqual(_current_columns(view), [column])

    def test_file_click_policy_opens_once_or_not_at_all(self):
        opened = []
        original = column_module.open_file_default
        column_module.open_file_default = lambda path: opened.append(path)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                note = os.path.join(tmp, "note.txt")
                with open(note, "w", encoding="utf-8") as handle:
                    handle.write("open-me")
                view = self.mount(MillerColumnsView(tmp))
                column = view.columns[0]
                row = _row_named(column, "note.txt")
                target = os.path.abspath(note)

                column.file_click_policy = lambda: "double"
                _click_row(column, row)
                self.assertEqual(opened, [])

                column.file_click_policy = None
                _click_row(column, row)
                self.assertEqual(opened, [])

                column.file_click_policy = lambda: "single"
                _click_row(column, row)
                self.assertEqual(opened, [target])
                column._on_row_activated(column.listbox, row)
                self.assertEqual(opened, [target])
        finally:
            column_module.open_file_default = original

    def test_ui_sources_do_not_launch_nemo_or_write_view_metadata(self):
        ui_dir = os.path.join(ROOT, "miller", "ui")
        for name in os.listdir(ui_dir):
            if not name.endswith(".py"):
                continue
            with open(os.path.join(ui_dir, name), encoding="utf-8") as handle:
                source = handle.read()
            self.assertNotIn("subprocess", source)
            self.assertNotIn("os.system", source)
            self.assertNotIn("nemo-default-view", source)
            self.assertNotIn("org.nemo.preferences", source)
            self.assertNotIn("Adw", source)
            self.assertNotIn("add_css_class", source)
            self.assertNotIn("set_child", source)


    def test_shift_arrows_ctrl_a_and_bulk_edit(self):
        copied = []
        original_copy = column_module.copy_to_clipboard
        column_module.copy_to_clipboard = lambda paths, cut=False: copied.append((list(paths), cut))
        opened = []
        original_open = column_module.open_file_default
        column_module.open_file_default = lambda path: opened.append(path)
        try:
            home = os.path.expanduser("~")
            with tempfile.TemporaryDirectory(dir=home) as tmp:
                paths = []
                for name in ("a.txt", "b.txt", "c.txt"):
                    path = os.path.join(tmp, name)
                    with open(path, "w", encoding="utf-8") as handle:
                        handle.write(name)
                    paths.append(os.path.abspath(path))
                os.makedirs(os.path.join(tmp, "sub"))
                view = self.mount(MillerColumnsView(tmp))
                column = view.columns[0]
                column.select_name("a.txt")
                column.handle_key(Gdk.KEY_Down, Gdk.ModifierType.SHIFT_MASK)
                self.assertEqual(
                    [entry.name for entry in column.get_selected_entries()],
                    ["a.txt", "b.txt"],
                )
                self.assertIsNone(column.get_selected())
                column.handle_key(Gdk.KEY_Down)
                self.assertEqual(len(column.get_selected_entries()), 1)

                column.handle_key(Gdk.KEY_a, Gdk.ModifierType.CONTROL_MASK)
                self.assertEqual(
                    [entry.name for entry in column.get_selected_entries()],
                    ["sub", "a.txt", "b.txt", "c.txt"],
                )
                column.copy_selected(True)
                self.assertEqual(copied[-1][1], True)
                self.assertEqual(
                    copied[-1][0],
                    [os.path.abspath(os.path.join(tmp, "sub"))] + paths,
                )

                menu = column._build_context_menu()
                sensitive = {item.get_label(): item.get_sensitive() for item in menu.get_children()}
                self.assertFalse(sensitive["Rename\u2026"])
                self.assertTrue(sensitive["Properties"])
                self.assertFalse(sensitive["Copy Path"])
                self.assertFalse(sensitive["Open in New Tab"])
                self.assertFalse(sensitive["Open With"])
                self.assertTrue(sensitive["Copy"])
                self.assertTrue(sensitive["Open"])
                self.assertTrue(sensitive["New Folder"])

                props = []
                original_props = column_module.show_item_properties
                column_module.show_item_properties = (
                    lambda paths: props.append(list(paths)) or True
                )
                try:
                    column._menu_properties()
                finally:
                    column_module.show_item_properties = original_props
                self.assertEqual(
                    props,
                    [[os.path.abspath(os.path.join(tmp, "sub"))] + paths],
                )

                column.handle_key(Gdk.KEY_Return)
                self.assertEqual(opened, paths)

                column._set_selection(
                    [_row_named(column, "a.txt"), _row_named(column, "b.txt")],
                    notify=False,
                )
                column.delete_selected()
                if os.path.exists(paths[0]) or os.path.exists(paths[1]):
                    self.skipTest("trash unavailable")
                self.assertTrue(os.path.exists(paths[2]))
                _delete_trashed(paths[0])
                _delete_trashed(paths[1])
        finally:
            column_module.copy_to_clipboard = original_copy
            column_module.open_file_default = original_open

    def test_right_click_keeps_or_replaces_selection(self):
        original_popup = Gtk.Menu.popup
        Gtk.Menu.popup = lambda *args, **kwargs: None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                for name in ("a.txt", "b.txt", "c.txt"):
                    with open(os.path.join(tmp, name), "w", encoding="utf-8") as handle:
                        handle.write(name)
                view = self.mount(MillerColumnsView(tmp))
                column = view.columns[0]
                column._set_selection(
                    [_row_named(column, "a.txt"), _row_named(column, "b.txt")],
                    notify=False,
                )
                event = _button_event(column, _row_named(column, "a.txt"), Gdk.EventType.BUTTON_PRESS)
                event.button = 3
                column.listbox.emit("button-press-event", event)
                self.assertEqual(
                    [entry.name for entry in column.get_selected_entries()],
                    ["a.txt", "b.txt"],
                )
                event = _button_event(column, _row_named(column, "c.txt"), Gdk.EventType.BUTTON_PRESS)
                event.button = 3
                column.listbox.emit("button-press-event", event)
                self.assertEqual(
                    [entry.name for entry in column.get_selected_entries()],
                    ["c.txt"],
                )
                blank = Gdk.EventButton.new(Gdk.EventType.BUTTON_PRESS)
                window = column.listbox.get_window()
                if window is not None:
                    blank.window = window
                blank.button = 3
                blank.x = 1
                blank.y = 4000
                blank.time = Gdk.CURRENT_TIME
                column.listbox.emit("button-press-event", blank)
                self.assertEqual(column.get_selected_entries(), [])
                labels = _menu_outline(column._context_menu)
                self.assertEqual(labels[0], "New Folder")
                self.assertEqual(labels[1], "Paste")
                self.assertEqual(labels[-1], "Properties")
        finally:
            Gtk.Menu.popup = original_popup

    def test_multi_selection_prunes_columns_and_summarizes(self):
        with tempfile.TemporaryDirectory() as tmp:
            sub = os.path.join(tmp, "sub")
            os.makedirs(sub)
            with open(os.path.join(sub, "big.bin"), "wb") as handle:
                handle.write(b"x" * 1000)
            with open(os.path.join(tmp, "a.txt"), "w", encoding="utf-8") as handle:
                handle.write("hello")
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            column.select_name("sub")
            view.flush_selection()
            self.assertEqual(len(view.columns), 2)
            column.handle_key(Gdk.KEY_Down, Gdk.ModifierType.SHIFT_MASK)
            view.flush_selection()
            self.assertEqual(len(view.columns), 1)
            self.assertEqual(view.preview_pane.get_title(), "2 items selected")
            labels = _label_texts(view.preview_pane)
            self.assertIn("1 folder, 1 file", labels)
            self.assertIn("5 B", labels)
            self.assertNotIn("1000", " ".join(labels))

    def test_directory_monitor_keeps_selection_and_waits_for_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            keep = os.path.join(tmp, "keep.txt")
            with open(keep, "w", encoding="utf-8") as handle:
                handle.write("keep")
            calls = []
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            column.on_select = lambda *args: calls.append(args)
            column.select_name("keep.txt")
            calls.clear()
            new_path = os.path.join(tmp, "new.txt")
            with open(new_path, "w", encoding="utf-8") as handle:
                handle.write("new")
            self.assertTrue(pump_until(lambda: "new.txt" in _entry_names(column)), "create")
            self.assertEqual([entry.name for entry in column.get_selected_entries()], ["keep.txt"])
            self.assertEqual(calls, [])

            os.remove(keep)
            self.assertTrue(pump_until(lambda: "keep.txt" not in _entry_names(column)), "delete")
            self.assertEqual(column.get_selected_entries(), [])
            self.assertTrue(calls)

            with open(keep, "w", encoding="utf-8") as handle:
                handle.write("keep")
            self.assertTrue(pump_until(lambda: "keep.txt" in _entry_names(column)), "recreate")
            column.select_name("keep.txt")
            column.begin_rename()
            extra = os.path.join(tmp, "extra.txt")
            with open(extra, "w", encoding="utf-8") as handle:
                handle.write("extra")
            time.sleep(0.45)
            pump()
            self.assertNotIn("extra.txt", _entry_names(column))
            column._end_rename_widget()
            self.assertTrue(pump_until(lambda: "extra.txt" in _entry_names(column)), "after rename")
            self.assertEqual(column.get_selected().name, "keep.txt")

    def test_drag_source_payload_and_silent_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "folder"))
            with open(os.path.join(tmp, "a.txt"), "w", encoding="utf-8") as handle:
                handle.write("a")
            calls = []
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            column.select_name("a.txt")
            column.on_select = lambda *args: calls.append(args)
            column._press_row = _row_named(column, "folder")
            column._selection_from_user = True
            column._primary_presses = 1
            icons = {}
            original_name = Gtk.drag_set_icon_name
            Gtk.drag_set_icon_name = lambda context, name, hot_x, hot_y: icons.setdefault("name", name)
            try:
                dnd_module.on_drag_begin(column, object())
            finally:
                Gtk.drag_set_icon_name = original_name
            self.assertEqual(calls, [])
            self.assertEqual(column.get_selected().name, "folder")
            self.assertFalse(column._selection_from_user)
            self.assertEqual(column._primary_presses, 0)
            self.assertEqual(icons["name"], "folder-symbolic")

            column._set_selection(
                [_row_named(column, "folder"), _row_named(column, "a.txt")],
                notify=False,
            )
            column._press_row = _row_named(column, "folder")
            widgets = {}
            original_widget = Gtk.drag_set_icon_widget
            Gtk.drag_set_icon_widget = lambda context, widget, hot_x, hot_y: widgets.setdefault("widget", widget)
            try:
                dnd_module.on_drag_begin(column, object())
            finally:
                Gtk.drag_set_icon_widget = original_widget
            self.assertEqual(
                [entry.name for entry in column.get_selected_entries()],
                ["folder", "a.txt"],
            )
            self.assertIn("2", _label_texts(widgets["widget"]))

            class _Selection:
                def set_uris(self, uris):
                    self.uris = list(uris)

            selection = _Selection()
            dnd_module.on_drag_data_get(column, None, selection, 0, 0)
            self.assertEqual(selection.uris, [entry.uri for entry in column.get_selected_entries()])

    def test_directory_row_paints_colored_file_and_emblems(self):
        icon_theme = isolated_icon_theme(emblems=("emblem-favorite", "emblem-new"))
        icon_theme.__enter__()
        self.addCleanup(icon_theme.__exit__, None, None, None)
        with tempfile.TemporaryDirectory() as tmp:
            png = os.path.join(tmp, "folder-violet.png")
            with open(png, "wb") as handle:
                handle.write(_PNG_1X1)
            folder = FileEntry(
                name="Cursos",
                path=os.path.join(tmp, "Cursos"),
                uri="file:///tmp/Cursos",
                is_dir=True,
                size=0,
                mtime=0.0,
                atime=0.0,
                content_type="inode/directory",
                icon_name="folder-symbolic",
                permissions_str="rwxr-xr-x (755)",
                is_hidden=False,
                icon_file=png,
                folder_icon_names=(),
                emblems=("emblem-favorite", "no-such-miller-emblem", "emblem-new"),
            )
            row = ColumnListMixin._make_row(object(), folder)
            images = [widget for widget in _walk(row) if isinstance(widget, Gtk.Image)]
            colored = []
            for image in images:
                stored = image.get_gicon()
                icon = getattr(stored, "gicon", None)
                if icon is None and stored:
                    icon = stored[0]
                if isinstance(icon, Gio.FileIcon):
                    colored.append((image, icon))
            self.assertEqual(len(colored), 1)
            image, icon = colored[0]
            self.assertEqual(image.get_pixel_size(), 16)
            self.assertEqual(icon.get_file().get_path(), os.path.abspath(png))
            badges = [image for image in images if image.get_pixel_size() == 8]
            self.assertEqual(len(badges), 2)
            self.assertEqual(
                [(badge.get_halign(), badge.get_valign()) for badge in badges],
                [(Gtk.Align.END, Gtk.Align.END), (Gtk.Align.START, Gtk.Align.END)],
            )
            overlays = [widget for widget in _walk(row) if isinstance(widget, Gtk.Overlay)]
            self.assertEqual(len(overlays), 1)

            text = FileEntry(
                name="note.txt",
                path=os.path.join(tmp, "note.txt"),
                uri="file:///tmp/note.txt",
                is_dir=False,
                size=1,
                mtime=0.0,
                atime=0.0,
                content_type="text/plain",
                icon_name="text-x-generic-symbolic",
                permissions_str="rw-r--r-- (644)",
                is_hidden=False,
                icon_file=png,
                folder_icon_names=("folder-yellow",),
                emblems=("emblem-favorite",),
            )
            row = ColumnListMixin._make_row(object(), text)
            self.assertFalse(any(isinstance(widget, Gtk.Overlay) for widget in _walk(row)))
            images = [widget for widget in _walk(row) if isinstance(widget, Gtk.Image)]
            self.assertEqual(len(images), 1)
            stored = images[0].get_icon_name()
            icon_name = stored if isinstance(stored, str) else stored.icon_name
            self.assertEqual(icon_name, "text-x-generic-symbolic")
            self.assertEqual(images[0].get_pixel_size(), 16)

            plain = FileEntry(
                name="Plain",
                path=os.path.join(tmp, "Plain"),
                uri="file:///tmp/Plain",
                is_dir=True,
                size=0,
                mtime=0.0,
                atime=0.0,
                content_type="inode/directory",
                icon_name="folder-symbolic",
                permissions_str="rwxr-xr-x (755)",
                is_hidden=False,
                folder_icon_names=("inode-directory", "folder"),
            )
            row = ColumnListMixin._make_row(object(), plain)
            self.assertFalse(any(isinstance(widget, Gtk.Overlay) for widget in _walk(row)))
            images = [widget for widget in _walk(row) if isinstance(widget, Gtk.Image)]
            stored = images[0].get_gicon()
            icon = getattr(stored, "gicon", None) if stored else None
            self.assertIsInstance(icon, Gio.ThemedIcon)
            self.assertEqual(list(icon.get_names())[:2], ["inode-directory", "folder"])
            self.assertEqual(images[0].get_pixel_size(), 16)

    def test_drop_refuses_same_directory_move_and_ask_copies(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.txt"), "w", encoding="utf-8") as handle:
                handle.write("a")
            foreign_dir = os.path.join(tmp, "foreign")
            os.makedirs(foreign_dir)
            foreign = os.path.join(foreign_dir, "note.txt")
            with open(foreign, "w", encoding="utf-8") as handle:
                handle.write("note")
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            column.select_name("a.txt")

            class _Context:
                def get_actions(self):
                    return (
                        Gdk.DragAction.COPY
                        | Gdk.DragAction.MOVE
                        | Gdk.DragAction.LINK
                        | Gdk.DragAction.ASK
                    )

                def get_suggested_action(self):
                    return Gdk.DragAction.MOVE

                def get_device(self):
                    return None

            statuses = []
            fetched = []
            transferred = []
            finished = []
            original_status = Gdk.drag_status
            original_same = dnd_module.same_filesystem
            original_modifiers = dnd_module.pointer_modifiers
            original_transfer = dnd_module.transfer_uris
            original_finish = Gtk.drag_finish
            original_popup = Gtk.Menu.popup
            original_get = column.listbox.drag_get_data
            Gdk.drag_status = lambda context, action, time_: statuses.append(int(action))
            dnd_module.same_filesystem = lambda source, dest: True
            dnd_module.transfer_uris = lambda uris, dest, action: transferred.append((list(uris), dest, action)) or True
            Gtk.drag_finish = lambda context, ok, delete, time_: finished.append((ok, delete, time_))
            Gtk.Menu.popup = lambda *args, **kwargs: None
            column.listbox.drag_get_data = lambda *args: fetched.append(args)
            try:
                context = _Context()
                dnd_module.pointer_modifiers = lambda widget, ctx: 0
                dnd_module.on_drag_motion(column, context, 0, 10000, 3)
                dnd_module.on_drag_motion(column, context, 0, 10000, 4)
                self.assertEqual(len(fetched), 1)
                self.assertEqual(statuses[-1], 0)

                column._drag_uris[id(context)] = [column.get_selected().uri]
                dnd_module.on_drag_motion(column, context, 0, 10000, 5)
                self.assertEqual(statuses[-1], 0)

                note_uri = __import__("gi").repository.Gio.File.new_for_path(foreign).get_uri()
                ask = _Context()
                column._drag_uris[id(ask)] = [note_uri]
                dnd_module.pointer_modifiers = lambda widget, ctx: Gdk.ModifierType.MOD1_MASK
                dnd_module.on_drag_drop(column, ask, 0, 10000, 9)
                labels = [item.get_label() for item in column._drop_menu.get_children()]
                self.assertEqual(labels, ["Move Here", "Copy Here", "Link Here", "Cancel"])
                for item in column._drop_menu.get_children():
                    if item.get_label() == "Copy Here":
                        item.emit("activate")
                self.assertEqual(transferred[-1][0], [note_uri])
                self.assertEqual(transferred[-1][1], column.directory_path)
                self.assertEqual(transferred[-1][2], Gdk.DragAction.COPY)
                self.assertEqual(finished[-1], (True, False, 9))

                dismissed = _Context()
                column._drag_uris[id(dismissed)] = [note_uri]
                transferred_before = len(transferred)
                dnd_module.on_drag_drop(column, dismissed, 0, 10000, 11)
                column._drop_menu.emit("deactivate")
                self.assertEqual(len(transferred), transferred_before)
                self.assertEqual(finished[-1], (False, False, 11))
            finally:
                Gdk.drag_status = original_status
                dnd_module.same_filesystem = original_same
                dnd_module.pointer_modifiers = original_modifiers
                dnd_module.transfer_uris = original_transfer
                Gtk.drag_finish = original_finish
                Gtk.Menu.popup = original_popup
                column.listbox.drag_get_data = original_get

    def test_open_with_submenu_chooser_and_folder_guard(self):
        class _App:
            def __init__(self, app_id, name):
                self._id = app_id
                self._name = name

            def get_id(self):
                return self._id

            def get_display_name(self):
                return self._name

            def get_name(self):
                return self._name

            def get_icon(self):
                return None

        original_apps = open_with_module.recommended_apps
        open_with_module.recommended_apps = lambda content_types: [_App("gedit.desktop", "Editor")]
        try:
            with tempfile.TemporaryDirectory() as tmp:
                note = os.path.join(tmp, "note.txt")
                other = os.path.join(tmp, "other.txt")
                with open(note, "w", encoding="utf-8") as handle:
                    handle.write("note")
                with open(other, "w", encoding="utf-8") as handle:
                    handle.write("other")
                os.makedirs(os.path.join(tmp, "sub"))
                view = self.mount(MillerColumnsView(tmp))
                column = view.columns[0]
                column.select_name("note.txt")
                menu = column._build_context_menu()
                item = next(child for child in menu.get_children() if child.get_label() == "Open With")
                self.assertTrue(item.get_sensitive())
                labels = []
                for child in item.get_submenu().get_children():
                    if isinstance(child, Gtk.SeparatorMenuItem):
                        labels.append("---")
                    else:
                        texts = _label_texts(child)
                        labels.append(texts[0] if texts else child.get_label())
                self.assertEqual(labels, ["Editor", "---", "Other Application\u2026"])
                icons = [
                    child
                    for child in item.get_submenu().get_children()
                    if not isinstance(child, Gtk.SeparatorMenuItem)
                    for child in _walk(child)
                    if isinstance(child, Gtk.Image)
                ]
                self.assertTrue(icons)
                self.assertTrue(all(icon.get_pixel_size() == open_with_module.MENU_ICON_SIZE for icon in icons))

                column.select_name("sub")
                folder_menu = column._build_context_menu()
                folder_item = next(child for child in folder_menu.get_children() if child.get_label() == "Open With")
                self.assertFalse(folder_item.get_sensitive())
                self.assertIsNone(folder_item.get_submenu())

                one = build_app_chooser(self.window, [note])
                self.assertIsInstance(one, Gtk.AppChooserDialog)
                one.destroy()
                several = build_app_chooser(self.window, [note, other])
                self.assertIsInstance(several, Gtk.AppChooserDialog)
                several.destroy()
        finally:
            open_with_module.recommended_apps = original_apps


    def test_selection_menu_inserts_nemo_sections_and_activates(self):
        from miller.nemo_actions import MenuTarget, NemoAction, ScriptNode

        action = NemoAction(
            path="/tmp/a.nemo_action",
            file_name="a.nemo_action",
            parent_dir="/tmp",
            label="Zip %f",
            tooltip="tip %f",
            icon_name="folder",
            exec_line="true %F",
            use_parent_dir=False,
            selection="any",
            extensions=["any"],
            mimetypes=[],
            conditions=[],
            separator=None,
            quote="none",
            terminal=False,
            uri_scheme=None,
        )
        script = ScriptNode(label="echo.sh", path="/tmp/echo.sh", children=[])
        runs = []
        scripts = []
        ext_calls = []

        class _Ext:
            def __init__(self, label, sensitive=True, separator=False, menu=None, widget=None):
                self._label = label
                self._sensitive = sensitive
                self._separator = separator
                self._menu = menu
                self._widget = widget
                self.activated = False

            def get_property(self, name):
                return {
                    "separator": self._separator,
                    "label": self._label,
                    "tip": "",
                    "sensitive": self._sensitive,
                    "icon": "",
                    "menu": self._menu,
                    "widget-a": self._widget,
                    "widget-b": None,
                }[name]

            def activate(self):
                self.activated = True
                ext_calls.append(self._label)

        class _Sub:
            def get_items(self):
                return [_Ext("Nested")]

        ext_main = _Ext("Compactar")
        ext_sep = _Ext("", separator=True)
        ext_off = _Ext("Quiet", sensitive=False)
        ext_sub = _Ext("More", menu=_Sub())
        ext_widget = _Ext("", widget=object())
        nemo_items.load_actions = lambda *a, **k: [action]
        nemo_items.load_scripts = lambda *a, **k: [script]
        nemo_items.extension_items = lambda *a, **k: [ext_main, ext_sep, ext_off, ext_sub, ext_widget]
        nemo_items.run_action = lambda chosen, target, xid: runs.append((chosen, target, xid)) or True
        nemo_items.run_script = lambda path, target, geometry="": scripts.append((path, target, geometry)) or True
        original_popup = Gtk.Menu.popup
        Gtk.Menu.popup = lambda *args, **kwargs: None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                note = os.path.join(tmp, "note.txt")
                with open(note, "w", encoding="utf-8") as handle:
                    handle.write("x")
                view = self.mount(MillerColumnsView(tmp))
                column = view.columns[0]
                column.select_name("note.txt")
                menu = column._build_context_menu()
                self.assertEqual(
                    _menu_outline(menu),
                    [
                        "Open",
                        "Open With",
                        "Open in New Tab",
                        "Open in New Window",
                        "---",
                        "Zip note.txt",
                        "Scripts",
                        "New Folder",
                        "Cut",
                        "Copy",
                        "Paste",
                        "Rename\u2026",
                        "Move to Trash",
                        "Copy Path",
                        "---",
                        "Compactar",
                        "---",
                        "Quiet",
                        "More",
                        "Properties",
                    ],
                )
                items = dict(zip(_menu_outline(menu), menu.get_children()))
                self.assertFalse(items["Quiet"].get_sensitive())
                self.assertIsNotNone(items["More"].get_submenu())
                self.assertEqual(
                    [child.get_label() for child in items["More"].get_submenu().get_children()],
                    ["Nested"],
                )
                items["Zip note.txt"].activate()
                self.assertEqual(runs[0][0], action)
                self.assertEqual(runs[0][1].paths, [os.path.abspath(note)])
                self.assertIsInstance(runs[0][1], MenuTarget)
                script_item = items["Scripts"].get_submenu().get_children()[0]
                script_item.activate()
                self.assertEqual(scripts[0][0], "/tmp/echo.sh")
                items["Compactar"].activate()
                self.assertEqual(ext_calls, ["Compactar"])
                self.assertTrue(ext_main.activated)
        finally:
            Gtk.Menu.popup = original_popup

    def test_background_menu_layout_and_properties(self):
        from miller.nemo_actions import NemoAction

        action = NemoAction(
            path="/tmp/none.nemo_action",
            file_name="none.nemo_action",
            parent_dir="/tmp",
            label="Empty action",
            tooltip="",
            icon_name="",
            exec_line="true",
            use_parent_dir=False,
            selection="none",
            extensions=["any"],
            mimetypes=[],
            conditions=[],
            separator=None,
            quote="none",
            terminal=False,
            uri_scheme=None,
        )
        nemo_items.load_actions = lambda *a, **k: [action]
        nemo_items.load_scripts = lambda *a, **k: []
        nemo_items.extension_items = lambda *a, **k: []
        calls = []
        original = column_module.show_item_properties
        column_module.show_item_properties = lambda paths: calls.append(list(paths)) or True
        try:
            with tempfile.TemporaryDirectory() as tmp:
                view = self.mount(MillerColumnsView(tmp))
                column = view.columns[0]
                saved_actions = (
                    data_module.terminal_available,
                    data_module.root_launch_available,
                    data_module.list_document_templates,
                    data_module.open_terminal,
                    data_module.create_document,
                )
                launched = []
                data_module.terminal_available = lambda path: True
                data_module.root_launch_available = lambda path: True
                data_module.list_document_templates = lambda: [("Notes.txt", os.path.join(tmp, "Notes.txt"))]
                data_module.open_terminal = lambda path: launched.append(path) or True
                try:
                    menu = column._build_context_menu(background=True)
                    self.assertEqual(
                        _menu_outline(menu),
                        [
                            "New Folder",
                            "New Document",
                            "Paste",
                            "---",
                            "Open in Terminal",
                            "Open as Root",
                            "---",
                            "Empty action",
                            "Properties",
                        ],
                    )
                    self.assertEqual(
                        BACKGROUND_MENU_LABELS,
                        (
                            "New Folder",
                            "New Document",
                            "Paste",
                            "Open in Terminal",
                            "Open as Root",
                            "Properties",
                        ),
                    )
                    items = dict(zip(_menu_outline(menu), menu.get_children()))
                    items["Open in Terminal"].activate()
                    self.assertEqual(launched, [column.directory_path])
                    column._on_menu_activate(None, "Properties", True)
                    self.assertEqual(calls, [[column.directory_path]])

                    data_module.terminal_available = lambda path: False
                    data_module.root_launch_available = lambda path: False
                    data_module.list_document_templates = lambda: None
                    hidden = column._build_context_menu(background=True)
                    self.assertEqual(
                        _menu_outline(hidden),
                        ["New Folder", "Paste", "---", "Empty action", "Properties"],
                    )
                finally:
                    (
                        data_module.terminal_available,
                        data_module.root_launch_available,
                        data_module.list_document_templates,
                        data_module.open_terminal,
                        data_module.create_document,
                    ) = saved_actions
        finally:
            column_module.show_item_properties = original

    def test_preview_shell_paints_before_text_arrives_and_drops_stale_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = {}
            for name, body in (("note", "hello miller"), ("old", "OLD-TEXT-BODY"), ("new", "NEW-TEXT-BODY")):
                paths[name] = os.path.join(tmp, f"{name}.txt")
                with open(paths[name], "w", encoding="utf-8") as handle:
                    handle.write(body)

            pane = PreviewPane()
            pane.update_file(paths["note"])
            self.assertEqual(pane.get_title(), "note.txt")
            self.assertEqual(pane.preview_kind, "text")
            # Shell and loading state paint before any async read finishes.
            self.assertNotIn("hello miller", "\n".join(_label_texts(pane)))
            self.assertIn("Loading…", _label_texts(pane))
            self.assertIn("Size", _label_texts(pane))
            self.assertTrue(pump_until(lambda: "hello miller" in "\n".join(_label_texts(pane))))
            self.assertNotIn("Loading…", _label_texts(pane))

            pane.update_file(paths["old"])
            pane.update_file(paths["new"])
            self.assertTrue(pump_until(lambda: "NEW-TEXT-BODY" in "\n".join(_label_texts(pane))))
            pump()
            time.sleep(0.05)
            pump()
            blob = "\n".join(_label_texts(pane))
            self.assertIn("NEW-TEXT-BODY", blob)
            self.assertNotIn("OLD-TEXT-BODY", blob)
            self.assertNotIn("hello miller", blob)

    def test_image_preview_loads_async_with_loading_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "dot.png")
            with open(path, "wb") as handle:
                handle.write(_PNG_1X1)
            pane = PreviewPane()
            pane.update_file(path)
            self.assertIn("Loading…", _label_texts(pane))
            self.assertTrue(
                pump_until(
                    lambda: any(
                        isinstance(child, Gtk.Image) and child.get_pixbuf() is not None
                        for child in _walk(pane)
                    )
                )
            )
            self.assertNotIn("Loading…", _label_texts(pane))

    def test_preview_does_not_use_threads(self):
        import inspect

        self.assertNotIn("threading", inspect.getsource(preview_module))

    def test_video_pause_waits_for_toplevel_window(self):
        pauses = []

        class FakeBus:
            def connect(self, signal, callback):
                self.callback = callback

        class FakePlayback:
            def __init__(self):
                self.bus = FakeBus()
                self.widget = Gtk.Label(label="sink")

            def play(self):
                pass

            def pause(self):
                pauses.append(self.widget.get_toplevel())

            def stop(self):
                pass

            def seek(self, fraction):
                pass

            def query_times(self):
                return (0, 0)

        original_open = preview_module.open_playback
        original_thumb = preview_module.video_thumbnail_path
        original_gst = preview_support.has_gst_playback
        preview_module.open_playback = lambda path, kind: FakePlayback()
        preview_module.video_thumbnail_path = lambda path: None
        preview_support.has_gst_playback = lambda: True
        try:
            with tempfile.TemporaryDirectory() as tmp:
                clip = os.path.join(tmp, "clip.mp4")
                with open(clip, "wb") as handle:
                    handle.write(b"ftyp")
                pane = PreviewPane()
                pane.update_file(clip)
                self.assertEqual(pauses, [])
                self.assertEqual(pane._video_stack.get_visible_child_name(), "loading")
                window = Gtk.Window()
                window.add(pane)
                window.show_all()
                pump()
                self.assertEqual(len(pauses), 1)
                self.assertIsInstance(pauses[0], Gtk.Window)
                window.destroy()
        finally:
            preview_module.open_playback = original_open
            preview_module.video_thumbnail_path = original_thumb
            preview_support.has_gst_playback = original_gst

    def test_left_click_below_last_row_clears_selection_and_focuses_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "alpha", "inner"))
            with open(os.path.join(tmp, "zed.txt"), "w", encoding="utf-8") as handle:
                handle.write("z")
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            _click_row(column, _row_named(column, "alpha"))
            view.flush_selection()
            self.assertEqual(len(view.columns), 2)
            import types

            event = types.SimpleNamespace(
                button=1, type=Gdk.EventType.BUTTON_PRESS, x=5, y=100000
            )
            self.assertTrue(column._on_button_press(column.listbox, event))
            pump()
            view.flush_selection()
            self.assertEqual(column.get_selected_entries(), [])
            self.assertEqual(len(view.columns), 1)
            self.assertTrue(column._owns_focus())

    def test_pdf_worker_renders_page_and_reports_failure(self):
        import subprocess
        import sys

        worker = preview_module._PDF_WORKER
        with tempfile.TemporaryDirectory() as tmp:
            bad = os.path.join(tmp, "bad.pdf")
            with open(bad, "wb") as handle:
                handle.write(b"%PDF-nope")
            result = subprocess.run([sys.executable, worker, bad, "0", "320"], capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(result.stderr)
            if preview_support.has_poppler():
                good = os.path.join(tmp, "good.pdf")
                surface = cairo.PDFSurface(good, 200, 100)
                cairo.Context(surface).show_page()
                surface.finish()
                result = subprocess.run([sys.executable, worker, good, "5", "320"], capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                header, _sep, png = result.stdout.partition(b"\n")
                self.assertEqual(header, b"0 1")
                self.assertTrue(png.startswith(b"\x89PNG"))

    def test_missing_capability_keeps_the_icon(self):
        original_poppler = preview_support.has_poppler
        original_gst = preview_support.has_gst_playback
        preview_support.has_poppler = lambda: False
        preview_support.has_gst_playback = lambda: False
        try:
            with tempfile.TemporaryDirectory() as tmp:
                pdf = os.path.join(tmp, "spec.pdf")
                with open(pdf, "wb") as handle:
                    handle.write(b"%PDF-1.4")
                song = os.path.join(tmp, "song.mp3")
                with open(song, "wb") as handle:
                    handle.write(b"ID3")
                pane = PreviewPane()
                pane.update_file(pdf)
                pump()
                self.assertEqual(pane.preview_kind, "pdf")
                self.assertTrue(
                    any(child.get_style_context().has_class("mc-preview-tile") for child in _walk(pane))
                )
                self.assertFalse(any(isinstance(child, Gtk.Button) for child in _walk(pane)))
                pane.update_file(song)
                pump()
                self.assertEqual(pane.preview_kind, "audio")
                self.assertTrue(
                    any(child.get_style_context().has_class("mc-preview-tile") for child in _walk(pane))
                )
                self.assertFalse(any(isinstance(child, Gtk.Button) for child in _walk(pane)))
        finally:
            preview_support.has_poppler = original_poppler
            preview_support.has_gst_playback = original_gst

    def test_media_preloads_paused_pipeline_and_stops_on_selection_change(self):
        events = []

        class FakeBus:
            def connect(self, signal, callback):
                events.append(("connect", signal))
                self.callback = callback

        class FakePlayback:
            def __init__(self):
                self.bus = FakeBus()
                self.widget = Gtk.Label(label="sink")

            def play(self):
                events.append("play")

            def pause(self):
                events.append("pause")

            def stop(self):
                events.append("stop")

            def seek(self, fraction):
                events.append(("seek", fraction))

            def query_times(self):
                return (0, 10_000_000_000)

        def open_playback(path, kind):
            events.append(("open", kind, path))
            return FakePlayback()

        original_open = preview_module.open_playback
        original_gst = preview_support.has_gst_playback
        preview_module.open_playback = open_playback
        preview_support.has_gst_playback = lambda: True
        try:
            with tempfile.TemporaryDirectory() as tmp:
                song = os.path.join(tmp, "song.mp3")
                with open(song, "wb") as handle:
                    handle.write(b"ID3")
                other = os.path.join(tmp, "other.txt")
                with open(other, "w", encoding="utf-8") as handle:
                    handle.write("later")
                pane = PreviewPane()
                pane.update_file(song)
                self.assertEqual(pane.preview_kind, "audio")
                self.assertEqual(events[0], ("open", "audio", os.path.abspath(song)))
                self.assertIn("pause", events)
                self.assertNotIn("play", events)
                self.assertIsNotNone(pane._playback)
                buttons = [
                    child
                    for child in _walk(pane)
                    if isinstance(child, Gtk.Button)
                    and child.get_style_context().has_class("mc-preview-play")
                ]
                self.assertEqual(len(buttons), 1)
                self.assertEqual(buttons[0].get_tooltip_text(), "Play")
                buttons[0].clicked()
                self.assertIn("play", events)
                self.assertEqual(buttons[0].get_tooltip_text(), "Pause")
                buttons[0].clicked()
                self.assertEqual(events.count("pause"), 2)
                self.assertEqual(buttons[0].get_tooltip_text(), "Play")
                pane.update_file(other)
                self.assertIn("stop", events)
                self.assertIsNone(pane._playback)
                self.assertEqual(pane.preview_kind, "text")
        finally:
            preview_module.open_playback = original_open
            preview_support.has_gst_playback = original_gst

    def test_video_poster_uses_thumbnail_then_switches_on_play(self):
        events = []

        class FakeBus:
            def connect(self, signal, callback):
                self.callback = callback

        class FakePlayback:
            def __init__(self):
                self.bus = FakeBus()
                self.widget = Gtk.Label(label="sink")

            def play(self):
                events.append("play")

            def pause(self):
                events.append("pause")

            def stop(self):
                events.append("stop")

            def seek(self, fraction):
                events.append(("seek", fraction))

            def query_times(self):
                return (0, 5_000_000_000)

        original_open = preview_module.open_playback
        original_thumb = preview_module.video_thumbnail_path
        original_gst = preview_support.has_gst_playback
        preview_module.open_playback = lambda path, kind: FakePlayback()
        preview_support.has_gst_playback = lambda: True
        try:
            with tempfile.TemporaryDirectory() as tmp:
                clip = os.path.join(tmp, "clip.mp4")
                with open(clip, "wb") as handle:
                    handle.write(b"ftyp")
                thumb = os.path.join(tmp, "thumb.png")
                with open(thumb, "wb") as handle:
                    handle.write(_PNG_1X1)
                preview_module.video_thumbnail_path = lambda path: thumb
                pane = PreviewPane()
                pane.update_file(clip)
                self.assertEqual(pane.preview_kind, "video")
                self.assertIsNotNone(pane._video_stack)
                self.assertEqual(pane._video_stack.get_visible_child_name(), "poster")
                self.assertIsNotNone(pane._play_button)
                pane._play_button.clicked()
                self.assertEqual(pane._video_stack.get_visible_child_name(), "video")
                self.assertIn("play", events)

                preview_module.video_thumbnail_path = lambda path: None
                pane.update_file(clip)
                self.assertEqual(pane._video_stack.get_visible_child_name(), "loading")
        finally:
            preview_module.open_playback = original_open
            preview_module.video_thumbnail_path = original_thumb
            preview_support.has_gst_playback = original_gst

    def test_media_timeline_seeks_and_shows_duration(self):
        class FakeBus:
            def connect(self, signal, callback):
                self.callback = callback

        class FakePlayback:
            def __init__(self):
                self.bus = FakeBus()
                self.widget = Gtk.Label(label="sink")
                self.seeks = []

            def play(self):
                pass

            def pause(self):
                pass

            def stop(self):
                pass

            def seek(self, fraction):
                self.seeks.append(fraction)

            def query_times(self):
                return (2_000_000_000, 10_000_000_000)

        playback = FakePlayback()
        original_open = preview_module.open_playback
        original_gst = preview_support.has_gst_playback
        original_thumb = preview_module.video_thumbnail_path
        preview_module.open_playback = lambda path, kind: playback
        preview_module.video_thumbnail_path = lambda path: None
        preview_support.has_gst_playback = lambda: True
        try:
            with tempfile.TemporaryDirectory() as tmp:
                for name, kind in (("song.mp3", "audio"), ("clip.mp4", "video")):
                    path_media = os.path.join(tmp, name)
                    with open(path_media, "wb") as handle:
                        handle.write(b"data")
                    playback.seeks.clear()
                    pane = PreviewPane()
                    pane.update_file(path_media)
                    self.assertEqual(pane.preview_kind, kind)
                    scales = [child for child in _walk(pane) if isinstance(child, Gtk.Scale)]
                    self.assertEqual(len(scales), 1)
                    scales[0].emit("change-value", Gtk.ScrollType.NONE, 0.5)
                    self.assertEqual(playback.seeks, [0.5])
                    # Duration arrives on the bus after preroll.
                    from gi.repository import Gst

                    class Msg:
                        type = Gst.MessageType.DURATION_CHANGED

                    playback.bus.callback(playback.bus, Msg())
                    self.assertIn("0:02 / 0:10", _label_texts(pane))
        finally:
            preview_module.open_playback = original_open
            preview_module.video_thumbnail_path = original_thumb
            preview_support.has_gst_playback = original_gst

    def test_media_eos_resets_to_play(self):
        class FakeBus:
            def connect(self, signal, callback):
                self.callback = callback

        class FakePlayback:
            def __init__(self):
                self.bus = FakeBus()
                self.widget = None
                self.events = []

            def play(self):
                self.events.append("play")

            def pause(self):
                self.events.append("pause")

            def stop(self):
                self.events.append("stop")

            def seek(self, fraction):
                self.events.append(("seek", fraction))

            def query_times(self):
                return (0, 4_000_000_000)

        playback = FakePlayback()
        original_open = preview_module.open_playback
        original_gst = preview_support.has_gst_playback
        preview_module.open_playback = lambda path, kind: playback
        preview_support.has_gst_playback = lambda: True
        try:
            with tempfile.TemporaryDirectory() as tmp:
                song = os.path.join(tmp, "song.mp3")
                with open(song, "wb") as handle:
                    handle.write(b"ID3")
                pane = PreviewPane()
                pane.update_file(song)
                button = next(
                    child
                    for child in _walk(pane)
                    if isinstance(child, Gtk.Button)
                    and child.get_style_context().has_class("mc-preview-play")
                )
                button.clicked()
                self.assertEqual(button.get_tooltip_text(), "Pause")
                from gi.repository import Gst

                class Msg:
                    type = Gst.MessageType.EOS

                playback.bus.callback(playback.bus, Msg())
                self.assertEqual(button.get_tooltip_text(), "Play")
                self.assertIn(("seek", 0.0), playback.events)
                self.assertFalse(pane._playing)
        finally:
            preview_module.open_playback = original_open
            preview_support.has_gst_playback = original_gst

    def test_open_playback_failure_on_select_shows_icon(self):
        original_open = preview_module.open_playback
        original_gst = preview_support.has_gst_playback
        preview_module.open_playback = lambda path, kind: None
        preview_support.has_gst_playback = lambda: True
        try:
            with tempfile.TemporaryDirectory() as tmp:
                song = os.path.join(tmp, "song.mp3")
                with open(song, "wb") as handle:
                    handle.write(b"ID3")
                pane = PreviewPane()
                pane.update_file(song)
                self.assertEqual(pane.preview_kind, "audio")
                self.assertTrue(
                    any(child.get_style_context().has_class("mc-preview-tile") for child in _walk(pane))
                )
                self.assertFalse(
                    any(
                        isinstance(child, Gtk.Button)
                        and child.get_style_context().has_class("mc-preview-play")
                        for child in _walk(pane)
                    )
                )
        finally:
            preview_module.open_playback = original_open
            preview_support.has_gst_playback = original_gst

    def test_video_thumbnail_path_returns_none_without_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = os.path.join(tmp, "fresh.mp4")
            with open(clip, "wb") as handle:
                handle.write(b"ftyp")
            self.assertIsNone(preview_module.video_thumbnail_path(clip))

    @unittest.skipUnless(preview_support.has_poppler(), "Poppler typelib missing")
    def test_pdf_loader_and_pane_render_real_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = os.path.join(tmp, "page.pdf")
            surface = cairo.PDFSurface(pdf_path, 200, 100)
            context = cairo.Context(surface)
            context.set_source_rgb(0, 0, 0)
            context.move_to(20, 50)
            context.show_text("miller")
            context.show_page()
            surface.finish()
            self.assertTrue(os.path.isfile(pdf_path))
            payload = preview_module.load_pdf_preview(pdf_path, 0, 320)
            self.assertIsNotNone(payload)
            self.assertEqual(payload["page"], 0)
            self.assertEqual(payload["pages"], 1)
            self.assertTrue(payload["png"])
            pane = PreviewPane()
            pane.update_file(pdf_path)
            self.assertEqual(pane.preview_kind, "pdf")
            self.assertTrue(
                pump_until(lambda: any("Page 1 of" in text for text in _label_texts(pane)))
            )
            self.assertTrue(
                any(
                    isinstance(child, Gtk.Image) and child.get_pixbuf() is not None
                    for child in _walk(pane)
                )
            )

    def test_corrupt_pdf_returns_none_and_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = os.path.join(tmp, "broken.pdf")
            with open(pdf_path, "wb") as handle:
                handle.write(b"%PDF-not-a-real-file")
            import io

            capture = io.StringIO()
            with contextlib.redirect_stdout(capture):
                result = preview_module.load_pdf_preview(pdf_path, 0, 320)
            self.assertIsNone(result)
            self.assertIn("[miller]", capture.getvalue())

    def test_preview_loaders_honor_limits(self):
        original_text = preview_module.TEXT_BYTE_LIMIT
        original_size = preview_module.os.path.getsize
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "lines.txt")
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write("".join(f"line-{index}\n" for index in range(30)))
                text = preview_module.load_text_preview(path)
                self.assertEqual(len(text.splitlines()), 20)
                preview_module.TEXT_BYTE_LIMIT = 4
                self.assertEqual(preview_module.load_text_preview(path), "line")
                preview_module.os.path.getsize = lambda _path: preview_module.PDF_BYTE_LIMIT + 1
                self.assertIsNone(preview_module.load_pdf_preview(path, 0, 320))
        finally:
            preview_module.TEXT_BYTE_LIMIT = original_text
            preview_module.os.path.getsize = original_size

    def test_new_document_creates_file_and_starts_rename(self):
        saved = data_module.list_document_templates
        data_module.list_document_templates = lambda: []
        try:
            with tempfile.TemporaryDirectory() as tmp:
                view = self.mount(MillerColumnsView(tmp))
                column = view.columns[0]
                menu = column._build_context_menu(background=True)
                new_doc = next(item for item in menu.get_children() if item.get_label() == "New Document")
                empty = next(
                    child
                    for child in new_doc.get_submenu().get_children()
                    if child.get_label() == "Empty Document"
                )
                empty.activate()
                created = os.path.join(os.path.abspath(tmp), "Empty Document")
                self.assertTrue(os.path.isfile(created))
                self.assertEqual(column.get_selected().name, "Empty Document")
                row = _row_named(column, "Empty Document")
                self.assertIsNotNone(getattr(row, "rename_widget", None))
        finally:
            data_module.list_document_templates = saved

    def test_nemo_menu_item_conversion(self):
        class _Ext:
            def __init__(self, label="", sensitive=True, separator=False, menu=None, widget=None):
                self._label = label
                self._sensitive = sensitive
                self._separator = separator
                self._menu = menu
                self._widget = widget
                self.activated = False

            def get_property(self, name):
                return {
                    "separator": self._separator,
                    "label": self._label,
                    "tip": "hint" if self._label else "",
                    "sensitive": self._sensitive,
                    "icon": "",
                    "menu": self._menu,
                    "widget-a": self._widget,
                    "widget-b": None,
                }[name]

            def activate(self):
                self.activated = True

        class _Sub:
            def get_items(self):
                return [_Ext("Child")]

        converted = []
        for raw in (
            _Ext(separator=True),
            _Ext("Off", sensitive=False),
            _Ext("Parent", menu=_Sub()),
            _Ext(widget=object()),
        ):
            item = nemo_items._nemo_item_to_gtk(raw)
            converted.append(item)
        self.assertIsInstance(converted[0], Gtk.SeparatorMenuItem)
        self.assertFalse(converted[1].get_sensitive())
        self.assertEqual(converted[1].get_tooltip_text(), "hint")
        self.assertIsNotNone(converted[2].get_submenu())
        self.assertEqual(
            [child.get_label() for child in converted[2].get_submenu().get_children()],
            ["Child"],
        )
        self.assertIsNone(converted[3])

    def test_prefix_search_filters_files_and_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "Projects"))
            os.makedirs(os.path.join(tmp, "photos"))
            with open(os.path.join(tmp, "Readme.txt"), "w", encoding="utf-8") as handle:
                handle.write("r")
            with open(os.path.join(tmp, "my-note.txt"), "w", encoding="utf-8") as handle:
                handle.write("n")
            with open(os.path.join(tmp, "note.txt"), "w", encoding="utf-8") as handle:
                handle.write("n")
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            view.focus_active_column()
            self.assertFalse(column.search_label.get_visible())
            self.assertFalse(column.search_label.get_can_focus())

            self.assertTrue(column.handle_key(Gdk.KEY_r))
            self.assertEqual(column._search_query, "r")
            self.assertEqual(column.search_label.get_text(), "r")
            self.assertTrue(column.search_label.get_visible())
            self.assertEqual(column.listbox.get_margin_top(), 0)
            self.assertGreater(
                column.listbox.get_style_context().get_padding(Gtk.StateFlags.NORMAL).top,
                2,
            )
            self.assertEqual(_visible_names(column), ["Readme.txt"])
            self.assertIn("my-note.txt", _entry_names(column))
            focused = self.window.get_focus()
            self.assertIsInstance(focused, Gtk.ListBoxRow)
            self.assertIsNot(focused, column.search_label)
            count = next(
                child.get_text()
                for child in _walk(column)
                if isinstance(child, Gtk.Label)
                and child.get_style_context().has_class("mc-column-count")
            )
            self.assertEqual(count, "1 item")

            column.handle_key(Gdk.KEY_BackSpace)
            self.assertEqual(column._search_query, "")
            self.assertFalse(column.search_label.get_visible())
            self.assertEqual(column.listbox.get_margin_top(), 0)
            self.assertLessEqual(
                column.listbox.get_style_context().get_padding(Gtk.StateFlags.NORMAL).top,
                4,
            )
            self.assertEqual(_visible_names(column), _entry_names(column))

            column.handle_key(Gdk.KEY_n)
            self.assertEqual(_visible_names(column), ["note.txt"])
            column.handle_key(Gdk.KEY_Escape)
            self.assertEqual(column._search_query, "")
            self.assertEqual(sorted(_visible_names(column)), sorted(_entry_names(column)))

            column.handle_key(Gdk.KEY_p)
            self.assertEqual(
                sorted(name.casefold() for name in _visible_names(column)),
                ["photos", "projects"],
            )
            column._on_search_commit(None, "ã")
            self.assertEqual(column._search_query, "pã")
            self.assertEqual(_visible_names(column), [])
            self.assertTrue(column._owns_focus())
            self.assertFalse(column.search_label.get_can_focus())

    def test_leading_space_does_not_start_search(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("a b.txt", "ab.txt", "other.txt"):
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as handle:
                    handle.write("x")
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            view.focus_active_column()

            self.assertFalse(column.handle_key(Gdk.KEY_space))
            self.assertEqual(column._search_query, "")
            self.assertFalse(column.search_label.get_visible())
            self.assertEqual(sorted(_visible_names(column)), sorted(_entry_names(column)))

            for keyval in (Gdk.KEY_space, Gdk.KEY_KP_Space):
                event = SimpleNamespace(keyval=keyval, state=0)
                self.assertFalse(column._on_key_press(column, event))
                self.assertEqual(column._search_query, "")
                self.assertFalse(column.search_label.get_visible())

            self.assertTrue(column.handle_key(Gdk.KEY_a))
            self.assertTrue(column.handle_key(Gdk.KEY_space))
            self.assertEqual(column._search_query, "a ")
            self.assertEqual(column.search_label.get_text(), "a ")
            self.assertEqual(_visible_names(column), ["a b.txt"])

            column.handle_key(Gdk.KEY_BackSpace)
            column.handle_key(Gdk.KEY_BackSpace)
            self.assertEqual(column._search_query, "")
            self.assertFalse(column.handle_key(Gdk.KEY_space))
            self.assertEqual(column._search_query, "")


    def test_leading_space_does_not_open_and_still_bubbles(self):
        opened = []
        original = column_module.open_file_default
        column_module.open_file_default = lambda path: opened.append(path)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                note = os.path.join(tmp, "note.txt")
                with open(note, "w", encoding="utf-8") as handle:
                    handle.write("open-me")
                with open(os.path.join(tmp, "a b.txt"), "w", encoding="utf-8") as handle:
                    handle.write("x")
                view = self.mount(MillerColumnsView(tmp))
                column = view.columns[0]
                self.window.present()
                view.focus_active_column()
                column.select_name("note.txt")
                column.focus_row()
                pump()

                bubbled = []
                view.connect(
                    "key-press-event",
                    lambda _widget, event: bubbled.append(event.keyval) or False,
                )

                _dispatch_key(self.window, Gdk.KEY_space)
                self.assertEqual(opened, [])
                self.assertEqual(column._search_query, "")
                self.assertIn(Gdk.KEY_space, bubbled)

                opened.clear()
                _dispatch_key(self.window, Gdk.KEY_Return)
                self.assertEqual(opened, [os.path.abspath(note)])

                opened.clear()
                column.handle_key(Gdk.KEY_a)
                bubbled.clear()
                _dispatch_key(self.window, Gdk.KEY_space)
                self.assertEqual(column._search_query, "a ")
                self.assertEqual(opened, [])
                self.assertNotIn(Gdk.KEY_space, bubbled)

                column.handle_key(Gdk.KEY_Escape)
                column.select_name("note.txt")
                column.file_click_policy = None
                _click_row(column, _row_named(column, "note.txt"))
                self.assertEqual(opened, [])
                column._on_row_activated(column.listbox, _row_named(column, "note.txt"))
                self.assertEqual(opened, [os.path.abspath(note)])
        finally:
            column_module.open_file_default = original

    def test_search_ignores_shortcuts_rename_and_keeps_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "visible.txt"), "w", encoding="utf-8") as handle:
                handle.write("v")
            with open(os.path.join(tmp, ".secret"), "w", encoding="utf-8") as handle:
                handle.write("s")
            with open(os.path.join(tmp, "other.txt"), "w", encoding="utf-8") as handle:
                handle.write("o")
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            self.assertTrue(column.handle_key(Gdk.KEY_h, Gdk.ModifierType.CONTROL_MASK))
            self.assertEqual(column._search_query, "")
            self.assertIn(".secret", _visible_names(column))

            column.handle_key(Gdk.KEY_v)
            self.assertEqual(_visible_names(column), ["visible.txt"])
            column.refresh()
            self.assertEqual(column._search_query, "v")
            self.assertEqual(_visible_names(column), ["visible.txt"])
            self.assertEqual(column.search_label.get_text(), "v")

            column.select_name("visible.txt")
            column.begin_rename()
            self.assertEqual(column._search_query, "")
            self.assertFalse(column.handle_key(Gdk.KEY_a))
            self.assertEqual(column._search_query, "")
            self.assertIn("other.txt", _visible_names(column))

    def test_search_prunes_hidden_folder_and_leaves_the_child_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            beta = os.path.join(tmp, "beta")
            os.makedirs(os.path.join(beta, "child"))
            with open(os.path.join(tmp, "alpha.txt"), "w", encoding="utf-8") as handle:
                handle.write("a")
            view = self.mount(MillerColumnsView(tmp))
            _click_row(view.columns[0], _row_named(view.columns[0], "beta"))
            view.flush_selection()
            self.assertEqual(len(view.columns), 2)

            parent = view.columns[0]
            parent.handle_key(Gdk.KEY_b)
            view.flush_selection()
            self.assertEqual(_visible_names(parent), ["beta"])
            self.assertEqual(len(view.columns), 2)
            self.assertEqual(view.columns[1]._search_query, "")
            self.assertIn("child", _visible_names(view.columns[1]))

            child_names = list(_visible_names(view.columns[1]))
            parent.handle_key(Gdk.KEY_Right)
            self.assertEqual(parent._search_query, "b")
            self.assertEqual(view.columns[1]._search_query, "")
            self.assertEqual(_visible_names(view.columns[1]), child_names)

            parent.handle_key(Gdk.KEY_z)
            view.flush_selection()
            self.assertEqual(len(view.columns), 1)
            self.assertEqual(_visible_names(parent), [])

            parent.handle_key(Gdk.KEY_Escape)
            self.assertIn("alpha.txt", _visible_names(parent))
            self.assertIn("beta", _visible_names(parent))

    def test_search_arrows_and_select_all_skip_hidden_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("aa.txt", "ab.txt", "zz.txt"):
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as handle:
                    handle.write("x")
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            column.handle_key(Gdk.KEY_a)
            column.handle_key(Gdk.KEY_Down)
            self.assertEqual(column.get_selected().name, "aa.txt")
            column.handle_key(Gdk.KEY_Down)
            self.assertEqual(column.get_selected().name, "ab.txt")
            column.handle_key(Gdk.KEY_Down)
            self.assertEqual(column.get_selected().name, "ab.txt")
            column.handle_key(Gdk.KEY_a, Gdk.ModifierType.CONTROL_MASK)
            self.assertEqual(
                [entry.name for entry in column.get_selected_entries()],
                ["aa.txt", "ab.txt"],
            )
            self.assertNotIn("zz.txt", [entry.name for entry in column.get_selected_entries()])



    def test_loading_row_is_present_until_the_listing_returns(self):
        import miller.ui.column_list as column_list

        with tempfile.TemporaryDirectory() as tmp:
            held = {}
            real = column_list.list_directory_async

            def fake(path, show_hidden, cancellable, callback):
                held["callback"] = callback
                held["cancellable"] = cancellable

            column_list.list_directory_async = fake
            try:
                column = MillerColumn(
                    tmp,
                    lambda *_args: None,
                    lambda *_args: None,
                    lambda *_args: None,
                    lambda *_args: None,
                )
                self.window.add(column)
                self.window.show_all()
                pump()
                self.assertTrue(column._loading)
                self.assertIn("Loading…", _label_texts(column))
                self.assertEqual(_entry_names(column), [])
                self.assertFalse(column.listbox.get_children()[0].get_selectable())
                with open(os.path.join(tmp, "a.txt"), "w", encoding="utf-8") as handle:
                    handle.write("a")
                from miller.data import list_directory
                held["callback"](list_directory(tmp))
                wait_loaded(column)
                self.assertEqual(_entry_names(column), ["a.txt"])
                self.assertNotIn("Loading…", _label_texts(column))

                from miller.data import FileEntry
                many = [
                    FileEntry(
                        f"f{index:03d}.txt",
                        os.path.join(tmp, f"f{index:03d}.txt"),
                        "file:///x",
                        False,
                        1,
                        0,
                        0,
                        "text/plain",
                        "text-x-generic-symbolic",
                        "rw-r--r-- (644)",
                        False,
                    )
                    for index in range(80)
                ]
                wide = MillerColumn(
                    tmp,
                    lambda *_args: None,
                    lambda *_args: None,
                    lambda *_args: None,
                    lambda *_args: None,
                )
                held["callback"](many)
                # A large result must not replace the loading row in the
                # enumeration callback. The rows arrive on a later timeout.
                self.assertTrue(wide._loading)
                self.assertIn("Loading…", _label_texts(wide))
                self.assertEqual(_entry_names(wide), [])
                wait_loaded(wide)
                self.assertEqual(len(_entry_names(wide)), 80)
                self.assertNotIn("Loading…", _label_texts(wide))
            finally:
                column_list.list_directory_async = real

    def test_destroy_during_load_cancels_and_skips_the_callback(self):
        import miller.ui.column_list as column_list

        with tempfile.TemporaryDirectory() as tmp:
            held = {}
            selected = []
            real = column_list.list_directory_async

            def fake(path, show_hidden, cancellable, callback):
                held["callback"] = callback
                held["cancellable"] = cancellable

            column_list.list_directory_async = fake
            try:
                column = MillerColumn(
                    tmp,
                    lambda _column, entry: selected.append(entry),
                    lambda *_args: None,
                    lambda *_args: None,
                    lambda *_args: None,
                )
                self.window.add(column)
                self.window.show_all()
                pump()
                cancellable = held["cancellable"]
                callback = held["callback"]
                column.destroy()
                pump()
                self.assertTrue(cancellable.is_cancelled())
                from miller.data import FileEntry
                callback([
                    FileEntry(
                        "late.txt",
                        os.path.join(tmp, "late.txt"),
                        "file:///late.txt",
                        False,
                        1,
                        0,
                        0,
                        "text/plain",
                        "text-x-generic-symbolic",
                        "rw-r--r-- (644)",
                        False,
                    )
                ])
                pump()
                self.assertEqual(selected, [])
            finally:
                column_list.list_directory_async = real

    def test_down_click_and_left_discard_a_loading_column(self):
        import miller.ui.column_list as column_list

        real = column_list.list_directory_async
        held = []
        hold_names = {"alpha"}

        def fake(path, show_hidden, cancellable, callback):
            if os.path.basename(path) in hold_names:
                held.append((path, cancellable, callback))
                return
            real(path, show_hidden, cancellable, callback)

        column_list.list_directory_async = fake
        previous = MillerColumnsView._wait_for_column_load
        MillerColumnsView._wait_for_column_load = False
        try:
            with tempfile.TemporaryDirectory() as tmp:
                alpha = os.path.join(tmp, "alpha")
                beta = os.path.join(tmp, "beta")
                os.makedirs(alpha)
                os.makedirs(beta)
                view = self.mount(MillerColumnsView(tmp), wait=False)
                wait_loaded(view.columns[0])
                column = view.columns[0]
                column.handle_key(Gdk.KEY_Down)
                view.flush_selection()
                self.assertEqual(len(view.columns), 2)
                loading = view.columns[1]
                self.assertTrue(loading._loading)
                self.assertIn("Loading…", _label_texts(loading))
                alpha_cancel = held[-1][1]
                column.handle_key(Gdk.KEY_Down)
                view.flush_selection()
                self.assertTrue(alpha_cancel.is_cancelled())
                self.assertNotIn(loading, view.columns)
                self.assertEqual(view.columns[1].directory_path, os.path.abspath(beta))
                wait_loaded(view.columns[1])

            held.clear()
            hold_names.clear()
            hold_names.add("slow")
            with tempfile.TemporaryDirectory() as tmp:
                alpha = os.path.join(tmp, "alpha")
                slow = os.path.join(tmp, "slow")
                os.makedirs(alpha)
                os.makedirs(slow)
                view = self.mount(MillerColumnsView(tmp), wait=False)
                wait_loaded(view.columns[0])
                _click_row(view.columns[0], _row_named(view.columns[0], "slow"))
                loading = view.columns[1]
                self.assertTrue(loading._loading)
                slow_cancel = held[-1][1]
                _click_row(view.columns[0], _row_named(view.columns[0], "alpha"))
                self.assertTrue(slow_cancel.is_cancelled())
                self.assertNotIn(loading, view.columns)
                self.assertEqual(view.columns[1].directory_path, os.path.abspath(alpha))
                wait_loaded(view.columns[1])

            held.clear()
            hold_names.clear()
            hold_names.add("leaf")
            with tempfile.TemporaryDirectory() as tmp:
                mid = os.path.join(tmp, "mid")
                other = os.path.join(tmp, "other")
                leaf = os.path.join(mid, "leaf")
                os.makedirs(leaf)
                os.makedirs(other)
                view = self.mount(MillerColumnsView(tmp), wait=False)
                wait_loaded(view.columns[0])
                view.columns[0].select_name("mid")
                wait_loaded(view.columns[1])
                view.columns[1].select_name("leaf")
                loading = view.columns[2]
                self.assertTrue(loading._loading)
                leaf_cancel = held[-1][1]
                view.columns[1].handle_key(Gdk.KEY_Left)
                self.assertFalse(leaf_cancel.is_cancelled())
                self.assertIn(loading, view.columns)
                self.assertEqual(len(view.columns), 3)
                self.assertEqual(view.focused_index, 0)

                # Branching to another item afterwards discards and cancels it.
                view.columns[0].handle_key(Gdk.KEY_Down)
                view.flush_selection()
                self.assertTrue(leaf_cancel.is_cancelled())
                self.assertNotIn(loading, view.columns)
                self.assertEqual(view.columns[1].directory_path, os.path.abspath(other))
                wait_loaded(view.columns[1])
        finally:
            column_list.list_directory_async = real
            MillerColumnsView._wait_for_column_load = previous

    def test_refresh_stays_synchronous_after_the_initial_load(self):
        import miller.ui.column_list as column_list

        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.txt"), "w", encoding="utf-8") as handle:
                handle.write("a")
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            self.assertFalse(column._loading)
            self.assertEqual(_entry_names(column), ["a.txt"])
            with open(os.path.join(tmp, "b.txt"), "w", encoding="utf-8") as handle:
                handle.write("b")
            column.refresh()
            self.assertFalse(column._loading)
            self.assertEqual(_entry_names(column), ["a.txt", "b.txt"])
            column.select_name("b.txt")
            self.assertEqual(column.get_selected().name, "b.txt")

            held = {}
            real = column_list.list_directory_async

            def fake(path, show_hidden, cancellable, callback):
                held["callback"] = callback

            column_list.list_directory_async = fake
            previous = MillerColumnsView._wait_for_column_load
            MillerColumnsView._wait_for_column_load = False
            try:
                fresh = MillerColumn(
                    tmp,
                    lambda *_args: None,
                    lambda *_args: None,
                    lambda *_args: None,
                    lambda *_args: None,
                )
                self.assertTrue(fresh._loading)
                fresh.refresh()
                self.assertFalse(fresh._loading)
                self.assertEqual(_entry_names(fresh), ["a.txt", "b.txt"])
                held["callback"]([])
                pump()
                self.assertEqual(_entry_names(fresh), ["a.txt", "b.txt"])
            finally:
                column_list.list_directory_async = real
                MillerColumnsView._wait_for_column_load = previous

    def test_copy_uses_the_selection_at_key_time(self):
        copied = []
        original_copy = column_module.copy_to_clipboard
        column_module.copy_to_clipboard = lambda paths, cut=False: copied.append((list(paths), cut))
        original_popup = Gtk.Menu.popup
        Gtk.Menu.popup = lambda *args, **kwargs: None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                paths = {}
                for name in ("a.txt", "b.txt", "c.txt"):
                    path = os.path.join(tmp, name)
                    with open(path, "w", encoding="utf-8") as handle:
                        handle.write(name)
                    paths[name] = os.path.abspath(path)
                os.makedirs(os.path.join(tmp, "sub"))
                with open(os.path.join(tmp, "sub", "inside.txt"), "w", encoding="utf-8") as handle:
                    handle.write("in")
                view = self.mount(MillerColumnsView(tmp))
                column = view.columns[0]
                _click_row(column, _row_named(column, "a.txt"))
                column.handle_key(Gdk.KEY_c, Gdk.ModifierType.CONTROL_MASK)
                self.assertEqual(copied[-1], ([paths["a.txt"]], False))

                column.handle_key(Gdk.KEY_Down, Gdk.ModifierType.SHIFT_MASK)
                column.handle_key(Gdk.KEY_c, Gdk.ModifierType.CONTROL_MASK)
                self.assertEqual(copied[-1][0], [paths["a.txt"], paths["b.txt"]])

                column.handle_key(Gdk.KEY_a, Gdk.ModifierType.CONTROL_MASK)
                column._set_search_query("b")
                column.handle_key(Gdk.KEY_x, Gdk.ModifierType.CONTROL_MASK)
                self.assertEqual(copied[-1], ([paths["b.txt"]], True))
                column._set_search_query("")

                event = _button_event(column, _row_named(column, "c.txt"), Gdk.EventType.BUTTON_PRESS)
                event.button = 3
                column.listbox.emit("button-press-event", event)
                _activate_menu(column._context_menu, "Copy")
                self.assertEqual(copied[-1], ([paths["c.txt"]], False))
                _activate_menu(column._context_menu, "Cut")
                self.assertEqual(copied[-1], ([paths["c.txt"]], True))

                column._set_selection([], notify=False)
                before = len(copied)
                column.handle_key(Gdk.KEY_c, Gdk.ModifierType.CONTROL_MASK)
                column.copy_selected(False)
                self.assertEqual(len(copied), before)

                column.select_name("a.txt")
                with open(os.path.join(tmp, "extra.txt"), "w", encoding="utf-8") as handle:
                    handle.write("extra")
                self.assertTrue(
                    pump_until(lambda: "extra.txt" in _entry_names(column), seconds=2.0)
                )
                column.handle_key(Gdk.KEY_c, Gdk.ModifierType.CONTROL_MASK)
                self.assertEqual(copied[-1], ([paths["a.txt"]], False))

                column.select_name("sub")
                view.flush_selection()
                self.assertEqual(len(view.columns), 2)
                child = view.columns[1]
                child.select_name("inside.txt")
                child.focus_row()
                pump()
                self.assertIs(_focused_column(view), child)
                child.handle_key(Gdk.KEY_c, Gdk.ModifierType.CONTROL_MASK)
                self.assertEqual(
                    copied[-1],
                    ([os.path.abspath(os.path.join(tmp, "sub", "inside.txt"))], False),
                )
        finally:
            column_module.copy_to_clipboard = original_copy
            Gtk.Menu.popup = original_popup

    def test_paste_targets_the_other_folder(self):
        calls = []
        original_transfer = data_module.transfer_uris

        def fake(uris, dest, action):
            calls.append((list(uris), os.path.abspath(dest), action))
            for uri in uris:
                source = Gio.File.new_for_uri(uri).get_path()
                target = os.path.join(dest, os.path.basename(source))
                if action == Gdk.DragAction.MOVE:
                    os.rename(source, target)
                else:
                    with open(source, "rb") as src, open(target, "wb") as out:
                        out.write(src.read())
            return True

        data_module.transfer_uris = fake
        original_popup = Gtk.Menu.popup
        Gtk.Menu.popup = lambda *args, **kwargs: None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                source = os.path.join(tmp, "a.txt")
                with open(source, "w", encoding="utf-8") as handle:
                    handle.write("alpha")
                sub = os.path.join(tmp, "sub")
                nested = os.path.join(sub, "nested")
                os.makedirs(nested)
                with open(os.path.join(sub, "keep.txt"), "w", encoding="utf-8") as handle:
                    handle.write("keep")
                view = self.mount(MillerColumnsView(tmp))
                column = view.columns[0]
                column.select_name("a.txt")
                column_module.copy_to_clipboard([os.path.abspath(source)])

                column.select_name("sub")
                view.flush_selection()
                child = view.columns[1]
                child.select_name("keep.txt")
                child.focus_row()
                child.handle_key(Gdk.KEY_v, Gdk.ModifierType.CONTROL_MASK)
                self.assertEqual(os.path.abspath(calls[-1][1]), os.path.abspath(sub))
                self.assertEqual(calls[-1][2], Gdk.DragAction.COPY)
                self.assertEqual(child.get_selected().name, "a.txt")

                os.remove(os.path.join(sub, "a.txt"))
                calls.clear()
                child._set_selection([], notify=False)
                blank = Gdk.EventButton.new(Gdk.EventType.BUTTON_PRESS)
                window = child.listbox.get_window()
                if window is not None:
                    blank.window = window
                blank.button = 3
                blank.x = 1
                blank.y = 4000
                blank.time = Gdk.CURRENT_TIME
                child.listbox.emit("button-press-event", blank)
                _activate_menu(child._context_menu, "Paste")
                self.assertEqual(os.path.abspath(calls[-1][1]), os.path.abspath(sub))
                self.assertEqual(child.get_selected().name, "a.txt")

                os.remove(os.path.join(sub, "a.txt"))
                calls.clear()
                column.select_name("sub")
                column.paste_clipboard()
                self.assertEqual(os.path.abspath(calls[-1][1]), os.path.abspath(sub))
                self.assertEqual(child.get_selected().name, "a.txt")
        finally:
            data_module.transfer_uris = original_transfer
            Gtk.Menu.popup = original_popup

    def _mount_narrow_chain(self, root_dir, segments, file_name=None, width=500, height=420):
        self.window.set_default_size(width, height)
        view = MillerColumnsView(root_dir)
        self.window.add(view)
        self.window.show_all()
        self.window.resize(width, height)
        rect = Gdk.Rectangle()
        rect.x = 0
        rect.y = 0
        rect.width = width
        rect.height = height
        view.size_allocate(rect)
        pump()
        wait_loaded(view.columns[0])
        for idx, name in enumerate(segments):
            view.columns[idx].select_name(name)
            view.flush_selection()
            wait_loaded(view.columns[idx + 1])
        if file_name is not None:
            view.columns[-1].select_name(file_name)
            view.flush_selection()
        pump()
        view.size_allocate(rect)
        pump()
        return view, rect

    def _column_bounds(self, view, column):
        coords = column.translate_coordinates(view.columns_box, 0, 0)
        self.assertIsNotNone(coords)
        left = float(coords[0])
        return left, left + float(column.get_allocation().width)

    def test_left_preserves_deep_chain_and_preview_with_minimal_scroll(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = os.path.join(tmp, "A")
            b = os.path.join(a, "B")
            c = os.path.join(b, "C")
            os.makedirs(c)
            with open(os.path.join(c, "file.txt"), "w", encoding="utf-8") as handle:
                handle.write("preview body")
            view, _rect = self._mount_narrow_chain(tmp, ["A", "B", "C"], file_name="file.txt")
            self.assertEqual(len(view.columns), 4)
            self.assertTrue(_has_ancestor(view.preview_pane, view.columns_box))
            adjustment = view.scroller.get_hadjustment()
            initial_value = adjustment.get_value()
            self.assertGreater(initial_value, 0.0)

            # Moving Left from C to B: B is partially clipped on the left, so
            # its left edge snaps to the viewport's left edge.
            col_b_left, col_b_right = self._column_bounds(view, view.columns[2])
            self.assertLess(col_b_left, initial_value)
            view.columns[3].handle_key(Gdk.KEY_Left)
            pump()
            self.assertEqual(view.focused_index, 2)
            self.assertEqual(len(view.columns), 4)
            self.assertTrue(_has_ancestor(view.preview_pane, view.columns_box))
            self.assertAlmostEqual(adjustment.get_value(), col_b_left, places=3)

            # Moving Left from B to A: A is off-left, so A snaps to the left edge.
            col_a_left, _ = self._column_bounds(view, view.columns[1])
            view.columns[2].handle_key(Gdk.KEY_Left)
            pump()
            self.assertEqual(view.focused_index, 1)
            self.assertEqual(len(view.columns), 4)
            self.assertTrue(_has_ancestor(view.preview_pane, view.columns_box))
            self.assertAlmostEqual(adjustment.get_value(), col_a_left, places=3)
            self.assertGreaterEqual(col_b_right, adjustment.get_value())

    def test_left_keeps_scroll_when_target_column_is_already_visible(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = os.path.join(tmp, "A")
            b = os.path.join(a, "B")
            os.makedirs(b)
            # Total width of 3 columns (720px) in a 520px viewport puts col 1
            # and col 2 both completely inside [200, 720] at the right end.
            view, _rect = self._mount_narrow_chain(tmp, ["A", "B"], width=520, height=420)
            adjustment = view.scroller.get_hadjustment()
            page = adjustment.get_page_size()
            col1_left, col1_right = self._column_bounds(view, view.columns[1])
            before = adjustment.get_value()
            self.assertGreaterEqual(col1_left, before)
            self.assertLessEqual(col1_right, before + page)

            view.columns[2].handle_key(Gdk.KEY_Left)
            pump()
            self.assertEqual(view.focused_index, 1)
            self.assertEqual(len(view.columns), 3)
            self.assertAlmostEqual(adjustment.get_value(), before, places=3)

    def test_left_on_root_climbs_preserving_chain_and_scrolls_left(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "root")
            a = os.path.join(root, "A")
            b = os.path.join(a, "B")
            os.makedirs(b)
            with open(os.path.join(b, "note.txt"), "w", encoding="utf-8") as handle:
                handle.write("keep me")
            view, rect = self._mount_narrow_chain(root, ["A", "B"], file_name="note.txt")
            self.assertEqual(len(view.columns), 3)
            adjustment = view.scroller.get_hadjustment()
            self.assertGreater(adjustment.get_value(), 0.0)

            # Move Left to column 0 (root), then Left again to climb to tmp.
            view.columns[2].handle_key(Gdk.KEY_Left)
            pump()
            view.columns[1].handle_key(Gdk.KEY_Left)
            pump()
            self.assertEqual(view.focused_index, 0)
            view.columns[0].handle_key(Gdk.KEY_Left)
            wait_loaded(view.columns[0])
            view.size_allocate(rect)
            pump()
            self.assertEqual(len(view.columns), 4)
            self.assertEqual(view.columns[0].directory_path, os.path.abspath(tmp))
            self.assertEqual(view.columns[3].directory_path, os.path.abspath(b))
            self.assertTrue(_has_ancestor(view.preview_pane, view.columns_box))
            self.assertEqual(view.preview_pane.get_title(), "note.txt")
            self.assertAlmostEqual(adjustment.get_value(), adjustment.get_lower(), places=3)

    def test_right_into_already_open_folder_uses_minimal_scroll(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = os.path.join(tmp, "A")
            b = os.path.join(a, "B")
            c = os.path.join(b, "C")
            os.makedirs(c)
            with open(os.path.join(c, "file.txt"), "w", encoding="utf-8") as handle:
                handle.write("content")
            view, _rect = self._mount_narrow_chain(tmp, ["A", "B", "C"], file_name="file.txt")
            adjustment = view.scroller.get_hadjustment()
            page = adjustment.get_page_size()

            # Step Left all the way back to column 0 (viewport aligns at 0).
            view.columns[3].handle_key(Gdk.KEY_Left)
            pump()
            view.columns[2].handle_key(Gdk.KEY_Left)
            pump()
            view.columns[1].handle_key(Gdk.KEY_Left)
            pump()
            self.assertEqual(view.focused_index, 0)
            self.assertAlmostEqual(adjustment.get_value(), 0.0, places=3)

            # Right into A (column 1): already 100% visible in [0, ~500], so no scroll.
            col1_left, col1_right = self._column_bounds(view, view.columns[1])
            self.assertLessEqual(col1_right, page)
            view.columns[0].handle_key(Gdk.KEY_Right)
            pump()
            self.assertEqual(view.focused_index, 1)
            self.assertEqual(len(view.columns), 4)
            self.assertTrue(_has_ancestor(view.preview_pane, view.columns_box))
            self.assertAlmostEqual(adjustment.get_value(), 0.0, places=3)

            # Right into B (column 2): off-right, so right edge aligns to viewport right.
            _col2_left, col2_right = self._column_bounds(view, view.columns[2])
            self.assertGreater(col2_right, page)
            view.columns[1].handle_key(Gdk.KEY_Right)
            pump()
            self.assertEqual(view.focused_index, 2)
            self.assertEqual(len(view.columns), 4)
            self.assertTrue(_has_ancestor(view.preview_pane, view.columns_box))
            self.assertAlmostEqual(adjustment.get_value(), col2_right - page, places=3)

    def test_right_back_into_already_previewed_file_and_multiselection_scrolls_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = os.path.join(tmp, "A")
            b = os.path.join(a, "B")
            os.makedirs(b)
            with open(os.path.join(b, "one.txt"), "w", encoding="utf-8") as handle:
                handle.write("one")
            with open(os.path.join(b, "two.txt"), "w", encoding="utf-8") as handle:
                handle.write("two")

            view, _rect = self._mount_narrow_chain(tmp, ["A", "B"], file_name="one.txt")
            adjustment = view.scroller.get_hadjustment()
            upper = adjustment.get_upper()
            page = adjustment.get_page_size()

            update_file_calls = []
            orig_update_file = view.preview_pane.update_file
            view.preview_pane.update_file = lambda path: (
                update_file_calls.append(path) or orig_update_file(path)
            )
            update_sel_calls = []
            orig_update_sel = view.preview_pane.update_selection
            view.preview_pane.update_selection = lambda entries: (
                update_sel_calls.append(list(entries)) or orig_update_sel(entries)
            )
            try:
                view.columns[2].handle_key(Gdk.KEY_Left)
                pump()
                view.columns[1].handle_key(Gdk.KEY_Left)
                pump()
                self.assertAlmostEqual(adjustment.get_value(), 0.0, places=3)

                view.columns[0].handle_key(Gdk.KEY_Right)
                pump()
                view.columns[1].handle_key(Gdk.KEY_Right)
                pump()
                self.assertEqual(view.focused_index, 2)
                self.assertEqual(update_file_calls, [])
                self.assertEqual(view.preview_pane.get_title(), "one.txt")
                self.assertAlmostEqual(adjustment.get_value(), upper - page, places=3)

                # Multi-selection summary in the trailing column is also preserved
                # and scrolled into full view when returning Right.
                col_b = view.columns[2]
                col_b._set_selection(
                    [_row_named(col_b, "one.txt"), _row_named(col_b, "two.txt")],
                    notify=True,
                )
                view.flush_selection()
                pump()
                self.assertEqual(len(update_sel_calls), 1)
                update_sel_calls.clear()

                col_b.handle_key(Gdk.KEY_Left)
                pump()
                view.columns[1].handle_key(Gdk.KEY_Left)
                pump()
                self.assertAlmostEqual(adjustment.get_value(), 0.0, places=3)

                view.columns[0].handle_key(Gdk.KEY_Right)
                pump()
                view.columns[1].handle_key(Gdk.KEY_Right)
                pump()
                self.assertEqual(view.focused_index, 2)
                self.assertEqual(update_sel_calls, [])
                self.assertEqual(
                    [entry.name for entry in col_b.get_selected_entries()],
                    ["one.txt", "two.txt"],
                )
                upper = adjustment.get_upper()
                page = adjustment.get_page_size()
                self.assertAlmostEqual(adjustment.get_value(), upper - page, places=3)
            finally:
                view.preview_pane.update_file = orig_update_file
                view.preview_pane.update_selection = orig_update_sel

    def test_click_already_open_folder_preserves_and_reveals_while_other_folder_prunes(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = os.path.join(tmp, "A")
            other = os.path.join(tmp, "other")
            b = os.path.join(a, "B")
            c = os.path.join(b, "C")
            os.makedirs(c)
            os.makedirs(other)
            with open(os.path.join(c, "file.txt"), "w", encoding="utf-8") as handle:
                handle.write("hello")

            view, rect = self._mount_narrow_chain(tmp, ["A", "B", "C"], file_name="file.txt")
            adjustment = view.scroller.get_hadjustment()
            # Move left to column 0 so C + preview are off-right and col 0 is at 0.
            view.columns[3].handle_key(Gdk.KEY_Left)
            pump()
            view.columns[2].handle_key(Gdk.KEY_Left)
            pump()
            view.columns[1].handle_key(Gdk.KEY_Left)
            pump()
            self.assertAlmostEqual(adjustment.get_value(), 0.0, places=3)

            # Click the already-open folder "A" in column 0: preserves chain and preview,
            # keeps scroll on column 0 (no jump to the right end).
            _click_row(view.columns[0], _row_named(view.columns[0], "A"))
            pump()
            self.assertEqual(len(view.columns), 4)
            self.assertTrue(_has_ancestor(view.preview_pane, view.columns_box))
            self.assertAlmostEqual(adjustment.get_value(), 0.0, places=3)

            # Click a different folder "other" in column 0: prunes A..C + preview and scrolls to end.
            _click_row(view.columns[0], _row_named(view.columns[0], "other"))
            wait_loaded(view.columns[1])
            view.size_allocate(rect)
            pump()
            self.assertEqual(len(view.columns), 2)
            self.assertEqual(view.columns[1].directory_path, os.path.abspath(other))
            self.assertFalse(_has_ancestor(view.preview_pane, view.columns_box))

    def test_set_root_path_to_ancestor_preserves_chain_and_reveals_minimally(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = os.path.join(tmp, "A")
            b = os.path.join(a, "B")
            c = os.path.join(b, "C")
            os.makedirs(c)
            with open(os.path.join(c, "file.txt"), "w", encoding="utf-8") as handle:
                handle.write("hello")

            view, _rect = self._mount_narrow_chain(tmp, ["A", "B", "C"], file_name="file.txt")
            adjustment = view.scroller.get_hadjustment()
            self.assertGreater(adjustment.get_value(), 0.0)

            view.set_root_path(a)
            pump()
            self.assertEqual(view.focused_index, 1)
            self.assertEqual(len(view.columns), 4)
            self.assertTrue(_has_ancestor(view.preview_pane, view.columns_box))
            col_a_left, _ = self._column_bounds(view, view.columns[1])
            self.assertAlmostEqual(adjustment.get_value(), col_a_left, places=3)

    def test_window_resize_does_not_auto_scroll(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = os.path.join(tmp, "A")
            b = os.path.join(a, "B")
            c = os.path.join(b, "C")
            os.makedirs(c)
            with open(os.path.join(c, "file.txt"), "w", encoding="utf-8") as handle:
                handle.write("hello")

            view, rect = self._mount_narrow_chain(tmp, ["A", "B", "C"], file_name="file.txt")
            adjustment = view.scroller.get_hadjustment()
            # Move back to column 0 so scroll is at 0.0 and columns overflow on the right.
            view.columns[3].handle_key(Gdk.KEY_Left)
            pump()
            view.columns[2].handle_key(Gdk.KEY_Left)
            pump()
            view.columns[1].handle_key(Gdk.KEY_Left)
            pump()
            self.assertAlmostEqual(adjustment.get_value(), 0.0, places=3)

            # Resize wider and narrower without navigation; scroll offset stays at 0.0.
            for new_width in (620, 460):
                rect.width = new_width
                self.window.resize(new_width, rect.height)
                view.size_allocate(rect)
                pump()
                self.assertAlmostEqual(adjustment.get_value(), 0.0, places=3)

            # Also verify an arbitrary user scroll offset is preserved on resize.
            adjustment.set_value(120.0)
            pump()
            rect.width = 520
            self.window.resize(520, rect.height)
            view.size_allocate(rect)
            pump()
            self.assertAlmostEqual(adjustment.get_value(), 120.0, places=3)

    @staticmethod
    def _key_event(keyval, string="", state=0):
        event = Gdk.EventKey.new(Gdk.EventType.KEY_PRESS)
        event.keyval = keyval
        event.string = string
        event.state = state
        event.time = Gdk.CURRENT_TIME
        return event

    def _allocate_view(self, view, width, height=480):
        self.window.resize(width, height)
        rect = Gdk.Rectangle()
        rect.x = 0
        rect.y = 0
        rect.width = width
        rect.height = height
        view.size_allocate(rect)
        pump()

    def test_header_layout_order_and_min_width_visibility(self):
        with tempfile.TemporaryDirectory() as tmp:
            sub = os.path.join(tmp, "sub")
            os.makedirs(sub)
            with open(os.path.join(tmp, "alpha.txt"), "w", encoding="utf-8") as handle:
                handle.write("a")
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            self.assertEqual(
                column._header.get_children(),
                [column.title_label, column.count_label, column._header_actions],
            )
            self.assertEqual(
                column._header_actions.get_children(),
                [column.new_folder_button, column.sort_button],
            )
            self.assertTrue(column.title_label.get_visible())
            self.assertTrue(column.count_label.get_visible())
            self.assertTrue(column.new_folder_button.get_visible())
            self.assertTrue(column.sort_button.get_visible())

            xs = [
                widget.translate_coordinates(column._header, 0, 0)[0]
                for widget in (
                    column.title_label,
                    column.count_label,
                    column.new_folder_button,
                    column.sort_button,
                )
            ]
            self.assertEqual(xs, sorted(xs))
            self.assertLess(xs[0], xs[1])
            self.assertLess(xs[1], xs[2])
            self.assertLess(xs[2], xs[3])

            column.set_column_width(COLUMN_MIN_WIDTH)
            self._allocate_view(view, 960)
            for button in (column.new_folder_button, column.sort_button):
                self.assertTrue(button.get_visible())
                alloc = button.get_allocation()
                self.assertEqual(alloc.width, 34)
                self.assertEqual(alloc.height, 34)

    def test_header_count_hides_before_title_truncates(self):
        with tempfile.TemporaryDirectory() as tmp:
            long_dir = os.path.join(tmp, "Very Long Folder Name Example")
            os.makedirs(long_dir)
            for index in range(12):
                with open(os.path.join(long_dir, f"f{index:02d}.txt"), "w", encoding="utf-8") as handle:
                    handle.write("x")
            view = self.mount(MillerColumnsView(long_dir))
            column = view.columns[0]
            self.assertEqual(column.title_label.get_ellipsize(), Pango.EllipsizeMode.END)
            self.assertTrue(column.title_label.get_single_line_mode())

            col_ctx = column.get_style_context()
            col_border = col_ctx.get_border(col_ctx.get_state())
            hdr_ctx = column._header.get_style_context()
            hdr_state = hdr_ctx.get_state()
            hdr_pad = hdr_ctx.get_padding(hdr_state)
            hdr_border = hdr_ctx.get_border(hdr_state)
            chrome = (
                col_border.left
                + col_border.right
                + hdr_pad.left
                + hdr_pad.right
                + hdr_border.left
                + hdr_border.right
            )
            title_nat = column.title_label.create_pango_layout(column.title_label.get_text()).get_pixel_size()[0]
            count_nat = column.count_label.create_pango_layout(column.count_label.get_text()).get_pixel_size()[0]
            actions_nat = column._header_actions.get_preferred_width()[1]
            spacing = column._header.get_spacing()
            count_threshold = chrome + title_nat + count_nat + actions_nat + 2 * spacing
            title_threshold = chrome + title_nat + actions_nat + spacing

            wide = min(600, max(480, count_threshold + 16))
            column.set_column_width(wide)
            self._allocate_view(view, 960)
            self.assertTrue(column.count_label.get_visible())

            # Just below the count threshold, count hides while the title still fits untruncated.
            mid = max(COLUMN_MIN_WIDTH, count_threshold - 4)
            self.assertGreaterEqual(mid, title_threshold)
            column.set_column_width(mid)
            self._allocate_view(view, 960)
            self.assertFalse(column.count_label.get_visible())
            self.assertTrue(column.new_folder_button.get_visible())
            self.assertTrue(column.sort_button.get_visible())
            self.assertGreaterEqual(column.title_label.get_allocation().width, title_nat)

            column.set_column_width(COLUMN_MIN_WIDTH)
            self._allocate_view(view, 960)
            self.assertFalse(column.count_label.get_visible())
            self.assertTrue(column.new_folder_button.get_visible())
            self.assertTrue(column.sort_button.get_visible())

            column.set_column_width(wide)
            self._allocate_view(view, 960)
            self.assertTrue(column.count_label.get_visible())

    def test_header_new_folder_button_creates_disambiguates_and_renames(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "New Folder"))
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            self.assertTrue(column.new_folder_button.get_sensitive())
            column.new_folder_button.clicked()
            pump()
            expected = os.path.join(tmp, "New Folder 2")
            self.assertTrue(os.path.isdir(expected))
            self.assertEqual(column.get_selected().name, "New Folder 2")
            row = _row_named(column, "New Folder 2")
            rename = getattr(row, "rename_widget", None)
            self.assertIsNotNone(rename)
            self.assertEqual(tuple(rename.get_selection_bounds()), (0, len("New Folder 2")))
            column._end_rename_widget()

            # Blank-area context menu keeps the exact "New Folder" item.
            self.assertIn("New Folder", BACKGROUND_MENU_LABELS)
            menu = column._build_context_menu(background=True)
            self.assertIn("New Folder", _menu_outline(menu))

            install(languages=["pt"])
            try:
                pt_dir = os.path.join(tmp, "pt-folder")
                os.makedirs(pt_dir)
                pt_view = self.mount(MillerColumnsView(pt_dir))
                pt_col = pt_view.columns[0]
                pt_col.new_folder_button.clicked()
                pump()
                self.assertTrue(os.path.isdir(os.path.join(pt_dir, "Nova Pasta")))
                self.assertEqual(pt_col.get_selected().name, "Nova Pasta")
                pt_row = _row_named(pt_col, "Nova Pasta")
                pt_rename = getattr(pt_row, "rename_widget", None)
                self.assertIsNotNone(pt_rename)
                self.assertEqual(tuple(pt_rename.get_selection_bounds()), (0, len("Nova Pasta")))
                pt_col._end_rename_widget()
            finally:
                reset()

    def test_header_new_folder_button_disabled_on_read_only_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            ro_dir = os.path.join(tmp, "readonly")
            os.makedirs(ro_dir)
            os.chmod(ro_dir, 0o555)
            try:
                view = self.mount(MillerColumnsView(ro_dir))
                column = view.columns[0]
                self.assertFalse(column.new_folder_button.get_sensitive())
                self.assertEqual(column.new_folder_button.get_tooltip_text(), "Folder is read-only")
                self.assertEqual(
                    column.new_folder_button.get_accessible().get_description(),
                    "Folder is read-only",
                )
                column._on_new_folder_clicked(column.new_folder_button)
                column.new_folder_button.clicked()
                pump()
                self.assertEqual(os.listdir(ro_dir), [])
            finally:
                os.chmod(ro_dir, 0o755)

    def test_sort_button_icon_tooltip_and_localization(self):
        with tempfile.TemporaryDirectory() as tmp:
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            self.assertEqual(column.get_sort(), ("name", "asc"))
            self.assertEqual(column._sort_icon.get_icon_name().icon_name, "view-sort-ascending-symbolic")
            self.assertEqual(column.sort_button.get_tooltip_text(), "Sort: Name, ascending")
            self.assertEqual(column.sort_button.get_accessible().get_name(), "Sort: Name, ascending")

            column.set_sort("modified", "desc")
            self.assertEqual(column._sort_icon.get_icon_name().icon_name, "view-sort-descending-symbolic")
            self.assertEqual(column.sort_button.get_tooltip_text(), "Sort: Modified, descending")
            self.assertEqual(column.sort_button.get_accessible().get_name(), "Sort: Modified, descending")

            column.set_sort("size", "asc")
            self.assertEqual(column._sort_icon.get_icon_name().icon_name, "view-sort-ascending-symbolic")
            self.assertEqual(column.sort_button.get_tooltip_text(), "Sort: Size, ascending")

            column.set_sort("type", "desc")
            self.assertEqual(column._sort_icon.get_icon_name().icon_name, "view-sort-descending-symbolic")
            self.assertEqual(column.sort_button.get_tooltip_text(), "Sort: Type, descending")

            install(languages=["pt"])
            try:
                ro_pt = os.path.join(tmp, "ro_pt")
                os.makedirs(ro_pt)
                os.chmod(ro_pt, 0o555)
                try:
                    pt_view = self.mount(MillerColumnsView(ro_pt))
                    pt_col = pt_view.columns[0]
                    self.assertEqual(pt_col.sort_button.get_tooltip_text(), "Ordenar: Nome, crescente")
                    self.assertEqual(pt_col.sort_button.get_accessible().get_name(), "Ordenar: Nome, crescente")
                    self.assertEqual(pt_col.new_folder_button.get_tooltip_text(), "A pasta é somente leitura")
                    self.assertEqual(pt_col.sort_popover.criterion_buttons["modified"].get_property("text"), "Modificado")
                    self.assertEqual(pt_col.sort_popover.criterion_buttons["size"].get_property("text"), "Tamanho")
                    self.assertEqual(pt_col.sort_popover.criterion_buttons["type"].get_property("text"), "Tipo")
                    self.assertEqual(pt_col.sort_popover.direction_buttons["asc"].get_property("text"), "Crescente")
                    self.assertEqual(pt_col.sort_popover.direction_buttons["desc"].get_property("text"), "Decrescente")
                finally:
                    os.chmod(ro_pt, 0o755)
            finally:
                reset()

            install(languages=["it"])
            try:
                ro_it = os.path.join(tmp, "ro_it")
                os.makedirs(ro_it)
                os.chmod(ro_it, 0o555)
                try:
                    it_view = self.mount(MillerColumnsView(ro_it))
                    it_col = it_view.columns[0]
                    self.assertEqual(it_col.sort_button.get_tooltip_text(), "Ordina: Nome, crescente")
                    self.assertEqual(it_col.sort_button.get_accessible().get_name(), "Ordina: Nome, crescente")
                    self.assertEqual(it_col.new_folder_button.get_tooltip_text(), "La cartella è di sola lettura")
                    self.assertEqual(it_col.sort_popover.criterion_buttons["modified"].get_property("text"), "Modificato")
                    self.assertEqual(it_col.sort_popover.criterion_buttons["size"].get_property("text"), "Dimensione")
                    self.assertEqual(it_col.sort_popover.criterion_buttons["type"].get_property("text"), "Tipo")
                    self.assertEqual(it_col.sort_popover.direction_buttons["asc"].get_property("text"), "Crescente")
                    self.assertEqual(it_col.sort_popover.direction_buttons["desc"].get_property("text"), "Decrescente")
                finally:
                    os.chmod(ro_it, 0o755)
            finally:
                reset()

    def test_sort_popover_radios_stay_open_and_keyboard_navigation(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("alpha.txt", "beta.txt", "gamma.txt"):
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as handle:
                    handle.write(name)
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            popover = column.sort_popover
            self.assertIsInstance(popover, Gtk.Popover)
            self.assertEqual(popover.get_constrain_to(), Gtk.PopoverConstraint.WINDOW)
            self.assertEqual(list(popover.criterion_buttons), ["name", "modified", "size", "type"])
            self.assertEqual(list(popover.direction_buttons), ["asc", "desc"])
            self.assertEqual(len(popover.option_buttons), 6)
            for button in popover.option_buttons:
                self.assertEqual(button.get_property("role"), Gtk.ButtonRole.RADIO)
                self.assertTrue(button.get_accessible().get_name())

            column.sort_button.set_active(True)
            pump()
            self.assertTrue(popover.get_visible())
            self.assertTrue(popover.criterion_buttons["name"].get_property("active"))
            self.assertTrue(popover.direction_buttons["asc"].get_property("active"))
            self.assertFalse(popover.criterion_buttons["modified"].get_property("active"))
            self.assertFalse(popover.direction_buttons["desc"].get_property("active"))

            # Picking direction applies live AND keeps popover open.
            popover.direction_buttons["desc"].emit("clicked")
            pump()
            self.assertEqual(column.get_sort(), ("name", "desc"))
            self.assertEqual(_entry_names(column), ["gamma.txt", "beta.txt", "alpha.txt"])
            self.assertTrue(popover.get_visible())
            self.assertTrue(column.sort_button.get_active())
            self.assertTrue(popover.direction_buttons["desc"].get_property("active"))

            # Picking criterion applies live AND keeps popover open.
            popover.criterion_buttons["size"].emit("clicked")
            pump()
            self.assertEqual(column.get_sort(), ("size", "desc"))
            self.assertTrue(popover.get_visible())
            self.assertTrue(popover.criterion_buttons["size"].get_property("active"))

            # Toggling sort_button off closes popover.
            column.sort_button.set_active(False)
            pump()
            self.assertFalse(popover.get_visible())

            # Reopen and test Up/Down wrapping, Home/End, and Escape.
            column.sort_button.set_active(True)
            pump()
            options = popover.option_buttons
            options[0].grab_focus()
            pump()
            self.assertIs(self.window.get_focus(), options[0])
            for expected_idx in (1, 2, 3, 4, 5, 0):
                self.assertTrue(popover.emit("key-press-event", self._key_event(Gdk.KEY_Down)))
                pump()
                self.assertIs(self.window.get_focus(), options[expected_idx])
            self.assertTrue(popover.emit("key-press-event", self._key_event(Gdk.KEY_Up)))
            pump()
            self.assertIs(self.window.get_focus(), options[5])
            self.assertTrue(popover.emit("key-press-event", self._key_event(Gdk.KEY_Home)))
            pump()
            self.assertIs(self.window.get_focus(), options[0])
            self.assertTrue(popover.emit("key-press-event", self._key_event(Gdk.KEY_End)))
            pump()
            self.assertIs(self.window.get_focus(), options[-1])

            self.assertTrue(popover.emit("key-press-event", self._key_event(Gdk.KEY_Escape)))
            pump()
            self.assertFalse(popover.get_visible())
            self.assertFalse(column.sort_button.get_active())
            self.assertIs(self.window.get_focus(), column.sort_button)

    def test_header_and_popover_keyboard_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "alpha.txt"), "w", encoding="utf-8") as handle:
                handle.write("alpha")
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            column.select_name("alpha.txt")
            view.flush_selection()
            keys = (
                self._key_event(Gdk.KEY_space, " "),
                self._key_event(Gdk.KEY_Return),
                self._key_event(Gdk.KEY_a, "a"),
            )

            # Active sort popover isolates column key handling.
            column.sort_button.set_active(True)
            pump()
            for event in keys:
                self.assertFalse(column._on_key_press(column.listbox, event))
            self.assertEqual(column._search_query, "")
            column.sort_button.set_active(False)
            pump()

            # Focused header buttons isolate column key handling.
            for button in (column.new_folder_button, column.sort_button):
                button.grab_focus()
                pump()
                self.assertIs(self.window.get_focus(), button)
                for event in keys:
                    self.assertFalse(column._on_key_press(column.listbox, event))
                self.assertEqual(column._search_query, "")

    def test_live_resort_preserves_selection_preview_and_chain(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder_a = os.path.join(tmp, "A")
            folder_b = os.path.join(folder_a, "B")
            os.makedirs(folder_b)
            os.makedirs(os.path.join(tmp, "Z"))
            target_file = os.path.join(folder_b, "note.txt")
            with open(target_file, "w", encoding="utf-8") as handle:
                handle.write("keep me")
            with open(os.path.join(tmp, "alpha.txt"), "w", encoding="utf-8") as handle:
                handle.write("a")
            with open(os.path.join(tmp, "omega.txt"), "w", encoding="utf-8") as handle:
                handle.write("o")

            calls = []
            view = self.mount(MillerColumnsView(tmp, on_active_path_changed=calls.append))
            view.columns[0].select_name("A")
            view.flush_selection()
            wait_loaded(view.columns[1])
            view.columns[1].select_name("B")
            view.flush_selection()
            wait_loaded(view.columns[2])
            view.columns[2].select_name("note.txt")
            view.flush_selection()
            pump()

            before_columns = list(view.columns)
            before_focused = view.focused_index
            before_calls = len(calls)
            update_calls = []
            real_update = view.preview_pane.update_file
            view.preview_pane.update_file = lambda path: (update_calls.append(path), real_update(path))
            try:
                view.columns[0].set_sort("name", "desc")
                pump()
            finally:
                view.preview_pane.update_file = real_update

            self.assertEqual(_entry_names(view.columns[0]), ["Z", "A", "omega.txt", "alpha.txt"])
            self.assertEqual(list(view.columns), before_columns)
            self.assertEqual(view.focused_index, before_focused)
            self.assertEqual(len(calls), before_calls)
            self.assertEqual(update_calls, [])
            self.assertEqual(view.preview_pane._path, os.path.abspath(target_file))
            self.assertEqual(view.preview_pane.get_title(), "note.txt")
            self.assertEqual(view.columns[0].get_selected().name, "A")

            # Multi-selection preserved without notifying or dropping rows.
            col = view.columns[0]
            col._set_selection(
                [_row_named(col, "alpha.txt"), _row_named(col, "omega.txt")],
                notify=True,
            )
            pump()
            multi_calls = len(calls)
            col.set_sort("name", "asc")
            pump()
            self.assertEqual(
                [entry.name for entry in col.get_selected_entries()],
                ["alpha.txt", "omega.txt"],
            )
            self.assertEqual(len(calls), multi_calls)

    def test_live_resort_scrolls_selected_row_into_view(self):
        with tempfile.TemporaryDirectory() as tmp:
            for index in range(30):
                with open(os.path.join(tmp, f"f{index:02d}.txt"), "w", encoding="utf-8") as handle:
                    handle.write("x")
            view = self.mount(MillerColumnsView(tmp))
            self._allocate_view(view, 500, height=220)
            column = view.columns[0]
            column.select_name("f00.txt")
            view.flush_selection()
            pump()

            vadj = column.list_scroll.get_vadjustment()
            self.assertGreater(vadj.get_upper(), vadj.get_page_size())
            column.set_sort("name", "desc")
            self._allocate_view(view, 500, height=220)
            pump()
            row = _row_named(column, "f00.txt")
            coords = row.translate_coordinates(column.listbox, 0, 0)
            alloc = row.get_allocation()
            self.assertIsNotNone(coords)
            self.assertGreater(vadj.get_value(), 0.0)
            self.assertGreaterEqual(coords[1], vadj.get_value() - 1.0)
            self.assertLessEqual(coords[1] + alloc.height, vadj.get_value() + vadj.get_page_size() + 1.0)

            column.set_sort("name", "asc")
            self._allocate_view(view, 500, height=220)
            pump()
            coords = row.translate_coordinates(column.listbox, 0, 0)
            alloc = row.get_allocation()
            self.assertGreaterEqual(coords[1], vadj.get_value() - 1.0)
            self.assertLessEqual(coords[1] + alloc.height, vadj.get_value() + vadj.get_page_size() + 1.0)

    def test_sort_survives_filter_reload_and_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("alpha.txt", "apricot.txt", "beta.txt", "zeta.txt"):
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as handle:
                    handle.write(name)
            view = self.mount(MillerColumnsView(tmp))
            column = view.columns[0]
            column.set_sort("name", "desc")
            pump()
            column._set_search_query("a")
            pump()
            self.assertEqual(_visible_names(column), ["apricot.txt", "alpha.txt"])
            column._set_search_query("")
            pump()
            self.assertEqual(_visible_names(column), ["zeta.txt", "beta.txt", "apricot.txt", "alpha.txt"])

            column.select_name("beta.txt")
            view.flush_selection()
            column._reload_keeping_selection()
            pump()
            self.assertEqual(_entry_names(column), ["zeta.txt", "beta.txt", "apricot.txt", "alpha.txt"])
            self.assertEqual(column.get_selected().name, "beta.txt")

            column.commit_rename("mu.txt")
            pump()
            self.assertEqual(_entry_names(column), ["zeta.txt", "mu.txt", "apricot.txt", "alpha.txt"])
            self.assertEqual(column.get_selected().name, "mu.txt")

    def test_sort_persistence_independence_and_mirroring(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder_a = os.path.join(tmp, "A")
            folder_b = os.path.join(tmp, "B")
            os.makedirs(folder_a)
            os.makedirs(folder_b)
            for name in ("one.txt", "two.txt"):
                with open(os.path.join(folder_a, name), "w", encoding="utf-8") as handle:
                    handle.write(name)
                with open(os.path.join(folder_b, name), "w", encoding="utf-8") as handle:
                    handle.write(name)

            view = self.mount(MillerColumnsView(tmp))
            self.assertEqual(view.columns[0].get_sort(), ("name", "asc"))
            view.columns[0].select_name("A")
            view.flush_selection()
            wait_loaded(view.columns[1])
            col_a = view.columns[1]
            self.assertEqual(col_a.get_sort(), ("name", "asc"))
            col_a.set_sort("modified", "desc")
            pump()

            # Resize preserves sort.
            self._drag(col_a, 80)
            self.assertEqual(col_a.get_sort(), ("modified", "desc"))

            # Close/reopen via sibling folder leaves B independent and restores A.
            view.columns[0].select_name("B")
            view.flush_selection()
            wait_loaded(view.columns[1])
            self.assertEqual(view.columns[1].get_sort(), ("name", "asc"))
            view.columns[0].select_name("A")
            view.flush_selection()
            wait_loaded(view.columns[1])
            self.assertEqual(view.columns[1].get_sort(), ("modified", "desc"))

            # Navigate away and back.
            view.set_root_path(folder_b)
            wait_loaded(view.columns[0])
            self.assertEqual(view.columns[0].get_sort(), ("name", "asc"))
            view.set_root_path(folder_a)
            wait_loaded(view.columns[0])
            self.assertEqual(view.columns[0].get_sort(), ("modified", "desc"))

            # Second view (multi-tab simulation).
            other = MillerColumnsView(folder_a)
            try:
                wait_loaded(other.columns[0])
                self.assertEqual(other.columns[0].get_sort(), ("modified", "desc"))
            finally:
                other.destroy()

            # Live mirroring across simultaneously open columns for the same folder.
            mirror_col = view._make_column(folder_a)
            view.columns.append(mirror_col)
            try:
                wait_loaded(mirror_col)
                view.columns[0].set_sort("size", "asc")
                pump()
                self.assertEqual(mirror_col.get_sort(), ("size", "asc"))
            finally:
                view.columns.remove(mirror_col)
                mirror_col.destroy()

            # Cache reset simulates Nemo restart.
            preference_module._reset_caches()
            restarted = self.mount(MillerColumnsView(folder_a))
            self.assertEqual(restarted.columns[0].get_sort(), ("size", "asc"))
            self.assertEqual(data_module.resolve_column_sort(folder_b), ("name", "asc"))

    def test_right_margin_width_helper(self):
        self.assertEqual(_right_margin_width(240, 500, preview_open=True), 0)
        self.assertEqual(_right_margin_width(500, 300, preview_open=True), 0)
        self.assertEqual(_right_margin_width(0, 500, preview_open=False), 0)
        self.assertEqual(_right_margin_width(-10, 500, preview_open=False), 0)
        self.assertEqual(_right_margin_width(240, 0, preview_open=False), COLUMN_RIGHT_MARGIN)
        self.assertEqual(_right_margin_width(240, 252, preview_open=False), COLUMN_RIGHT_MARGIN)
        self.assertEqual(_right_margin_width(240, 500, preview_open=False), COLUMN_RIGHT_MARGIN)
        self.assertEqual(_right_margin_width(240, 240, preview_open=False), 0)
        self.assertEqual(_right_margin_width(240, 245, preview_open=False), 5)
        self.assertEqual(_right_margin_width(240, 251, preview_open=False), 11)
        self.assertEqual(_right_margin_width(500, 300, preview_open=False), COLUMN_RIGHT_MARGIN)

    def test_right_margin_lifecycle_and_preview_toggle(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder_a = os.path.join(tmp, "A")
            folder_b = os.path.join(folder_a, "B")
            folder_c = os.path.join(tmp, "C")
            os.makedirs(folder_b)
            os.makedirs(folder_c)
            for name in ("f1.txt", "f2.txt"):
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as handle:
                    handle.write(name)
            view = self.mount(MillerColumnsView(tmp))
            margin = view._right_margin
            self.assertFalse(margin.get_can_focus())
            self.assertEqual(view.columns[0].get_column_width(), 240)
            self.assertIs(view.columns_box.get_children()[-1], margin)
            self.assertTrue(margin.get_visible())
            self.assertEqual(margin.get_preferred_width()[1], COLUMN_RIGHT_MARGIN)
            self.assertEqual(margin.get_allocation().width, COLUMN_RIGHT_MARGIN)
            self.assertFalse(any(c.get_style_context().has_class("mc-column-last") for c in view.columns))

            # Append A then B: margin stays strictly at the end.
            view.columns[0].select_name("A")
            view.flush_selection()
            wait_loaded(view.columns[1])
            pump()
            self.assertEqual(view.columns_box.get_children(), [view.columns[0], view.columns[1], margin])
            self.assertFalse(any(c.get_style_context().has_class("mc-column-last") for c in view.columns))

            view.columns[1].select_name("B")
            view.flush_selection()
            wait_loaded(view.columns[2])
            pump()
            self.assertEqual(
                view.columns_box.get_children(),
                [view.columns[0], view.columns[1], view.columns[2], margin],
            )
            self.assertFalse(any(c.get_style_context().has_class("mc-column-last") for c in view.columns))

            # Prune by selecting sibling C.
            view.columns[0].select_name("C")
            view.flush_selection()
            wait_loaded(view.columns[1])
            pump()
            self.assertEqual(view.columns_box.get_children(), [view.columns[0], view.columns[1], margin])
            self.assertFalse(any(c.get_style_context().has_class("mc-column-last") for c in view.columns))

            # File preview removes margin.
            view.columns[0].select_name("f1.txt")
            view.flush_selection()
            pump()
            self.assertIsNone(margin.get_parent())
            self.assertFalse(margin.get_visible())

            # Closing preview restores margin and last column keeps its normal border.
            view.columns[0].select_name("C")
            view.flush_selection()
            wait_loaded(view.columns[1])
            pump()
            self.assertIs(view.columns_box.get_children()[-1], margin)
            self.assertTrue(margin.get_visible())
            last_style = view.columns[-1].get_style_context()
            self.assertFalse(last_style.has_class("mc-column-last"))
            self.assertEqual(last_style.get_property("border-right-width", Gtk.StateFlags.NORMAL), 1)

            # Multi-selection summary also removes margin.
            col0 = view.columns[0]
            col0._set_selection(
                [_row_named(col0, "f1.txt"), _row_named(col0, "f2.txt")],
                notify=True,
            )
            pump()
            self.assertIsNone(margin.get_parent())
            self.assertFalse(margin.get_visible())

            # Clearing preview back to folder restores margin.
            col0.select_name("C")
            view.flush_selection()
            wait_loaded(view.columns[1])
            pump()
            self.assertIs(view.columns_box.get_children()[-1], margin)
            self.assertTrue(margin.get_visible())

    def test_right_margin_horizontal_scroll_behavior(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = os.path.join(tmp, "A")
            b = os.path.join(a, "B")
            os.makedirs(b)
            view = self.mount(MillerColumnsView(tmp))
            view.columns[0].select_name("A")
            view.flush_selection()
            wait_loaded(view.columns[1])
            hadj = view.scroller.get_hadjustment()
            margin = view._right_margin

            # Exact fit (480px for two 240px columns): margin compresses without forcing scrollbar.
            self._allocate_view(view, 480)
            self.assertLessEqual(hadj.get_upper(), hadj.get_page_size())
            self.assertLessEqual(margin.get_allocation().width, 1)

            # Partial slack (+5px): margin shrinks to slack and does not force scrollbar.
            self._allocate_view(view, 485)
            self.assertLessEqual(hadj.get_upper(), hadj.get_page_size())
            self.assertIs(margin.get_parent(), view.columns_box)
            self.assertEqual(margin.get_allocation().width, 5)

            # Overflow (three 240px columns = 720px in 500px viewport): full 12px at scroll end.
            view.columns[1].select_name("B")
            view.flush_selection()
            wait_loaded(view.columns[2])
            self._allocate_view(view, 500)
            self.assertIs(view.columns_box.get_children()[-1], margin)
            self.assertTrue(margin.get_visible())
            self.assertEqual(margin.get_allocation().width, COLUMN_RIGHT_MARGIN)
            self.assertGreaterEqual(hadj.get_upper(), 720 + COLUMN_RIGHT_MARGIN)


def _activate_menu(menu, label):
    for item in menu.get_children():
        if isinstance(item, Gtk.MenuItem) and item.get_label() == label:
            item.emit("activate")
            return
    raise AssertionError(label)


if __name__ == "__main__":
    unittest.main()
