"""Contract tests for miller.data and miller.theme."""

import datetime
import inspect
import json
import math
import os
import sys
import tempfile
import time
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, GObject, Gio, Gtk

import miller
from miller.data import (
    DEFAULT_STORE_PATH,
    METADATA_KEY,
    RESERVED_VIEW_KEY,
    choose_drop_action,
    copy_to_clipboard,
    create_subfolder,
    filter_drop_uris,
    format_gnome_copied_files,
    format_uri_list,
    get_file_metadata,
    is_reserved_location,
    launch_with_app,
    list_directory,
    list_directory_async,
    open_in_same_window,
    parse_gnome_copied_files,
    paste_from_clipboard,
    recommended_apps,
    rename_entry,
    resolve_miller_view_preferred,
    same_filesystem,
    set_miller_view_preferred,
    show_file_preview,
    show_item_properties,
    transfer_uris,
    trash_entry,
)
import miller.config as miller_config
import miller.data as data_module
import miller.preference as preference_module
from miller.clipboard import _read_gnome_clipboard, _set_clipboard_targets
from miller.listing import _entry_from_info
from miller.theme import (
    ACCENT_INK_CLASS,
    _apply_accent_ink,
    accent_ink_for_context,
    bind_accent_ink,
    build_css,
    selected_row_uses_accent_ink,
)

_GTK_READY = None
_LOCATION_BAR_CLASS = None

_METADATA_KEYS = {
    "name",
    "path",
    "uri",
    "is_dir",
    "size_human",
    "mtime_human",
    "atime_human",
    "ctime_human",
    "content_type",
    "mime_description",
    "icon_name",
    "permissions",
    "preview_kind",
    "preview_text",
}


def ensure_gtk():
    """Initialize GTK once. Returns false when there is no display.

    ``Gtk.init`` aborts if the display is missing, so ``init_check`` decides.
    """
    global _GTK_READY
    if _GTK_READY is not None:
        return _GTK_READY
    checked = Gtk.init_check([])
    ok = checked[0] if isinstance(checked, tuple) else bool(checked)
    if ok:
        Gtk.init([])
    _GTK_READY = bool(ok)
    return _GTK_READY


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
        if os.path.isfile(trashed_file):
            os.remove(trashed_file)
        try:
            os.remove(info_path)
        except OSError:
            pass


def location_bar_class():
    """Register the NemoLocationBar test double a single time."""
    global _LOCATION_BAR_CLASS
    if _LOCATION_BAR_CLASS is None:

        class NemoLocationBar(Gtk.Box):
            __gtype_name__ = "NemoLocationBar"
            __gsignals__ = {
                "location-changed": (GObject.SignalFlags.RUN_FIRST, None, (Gio.File,)),
            }

        _LOCATION_BAR_CLASS = NemoLocationBar
    return _LOCATION_BAR_CLASS


def _rgba(red, green, blue, alpha=1.0):
    """Build a Gdk.RGBA without parsing a hex string."""
    color = Gdk.RGBA()
    color.red = red
    color.green = green
    color.blue = blue
    color.alpha = alpha
    return color


class _ThemeColors:
    """Style context stand-in. ``lookup_color`` matches the GTK return pair."""

    def __init__(self, colors):
        self.colors = colors
        self.classes = set()

    def lookup_color(self, name):
        color = self.colors.get(name)
        if color is None:
            return False, Gdk.RGBA()
        return True, color

    def has_class(self, name):
        return name in self.classes

    def add_class(self, name):
        self.classes.add(name)

    def remove_class(self, name):
        self.classes.discard(name)


class _InkWidget:
    """Widget whose class change re-enters the accent-ink update."""

    def __init__(self, context):
        self._context = context
        self.adds = 0

    def get_style_context(self):
        return self

    def lookup_color(self, name):
        return self._context.lookup_color(name)

    def has_class(self, name):
        return self._context.has_class(name)

    def add_class(self, name):
        self.adds += 1
        self._context.add_class(name)
        _apply_accent_ink(self)

    def remove_class(self, name):
        self._context.remove_class(name)
        _apply_accent_ink(self)



def _pump_until(predicate, seconds=5.0):
    """Iterate the main context until ``predicate`` is true."""
    context = GLib.main_context_default()
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        while context.pending():
            context.iteration(False)
        if predicate():
            return True
        time.sleep(0.01)
    return False


def _list_async(path, show_hidden=False, cancellable=None, seconds=5.0):
    box = {}

    def callback(entries):
        box["entries"] = entries

    list_directory_async(path, show_hidden, cancellable, callback)
    if not _pump_until(lambda: "entries" in box, seconds):
        return None
    return box["entries"]


def _file_info(name: str, file_type: Gio.FileType) -> Gio.FileInfo:
    info = Gio.FileInfo()
    info.set_name(name)
    info.set_file_type(file_type)
    return info


class ColumnWidthPreferenceTests(unittest.TestCase):
    """Per-folder width store: clamping, reset, metadata priority, cache."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = os.path.join(self.tmp.name, "widths.json")
        self.folder = os.path.join(self.tmp.name, "folder")
        os.makedirs(self.folder)
        self._old_flags = data_module._preference_flags
        data_module._preference_flags = lambda ignore, inherit: (bool(ignore), False)
        self.addCleanup(setattr, data_module, "_preference_flags", self._old_flags)
        preference_module._reset_caches()

    def test_default_without_record(self):
        self.assertEqual(
            data_module.resolve_column_width(self.folder, store_path=self.store, ignore_metadata=False),
            miller_config.COLUMN_WIDTH,
        )

    def test_roundtrip_and_no_parent_walk(self):
        child = os.path.join(self.folder, "child")
        os.makedirs(child)
        data_module.set_column_width(self.folder, 333, store_path=self.store)
        self.assertEqual(data_module.resolve_column_width(self.folder, self.store, False), 333)
        self.assertEqual(data_module.resolve_column_width(child, self.store, False), miller_config.COLUMN_WIDTH)

    def test_clamps_on_write_and_read(self):
        data_module.set_column_width(self.folder, 10, store_path=self.store)
        self.assertEqual(data_module.resolve_column_width(self.folder, self.store, False), miller_config.COLUMN_MIN_WIDTH)
        data_module.set_column_width(self.folder, 5000, store_path=self.store)
        self.assertEqual(data_module.resolve_column_width(self.folder, self.store, False), miller_config.COLUMN_MAX_WIDTH)
        preference_module._reset_caches()
        with open(self.store, "w", encoding="utf-8") as handle:
            json.dump({self.folder: 9999}, handle)
        self.assertEqual(data_module.resolve_column_width(self.folder, self.store, False), miller_config.COLUMN_MAX_WIDTH)

    def test_none_resets(self):
        data_module.set_column_width(self.folder, 400, store_path=self.store)
        data_module.set_column_width(self.folder, None, store_path=self.store)
        self.assertEqual(data_module.resolve_column_width(self.folder, self.store, False), miller_config.COLUMN_WIDTH)
        with open(self.store, encoding="utf-8") as handle:
            self.assertNotIn(self.folder, json.load(handle))

    def test_ignore_metadata_returns_default(self):
        data_module.set_column_width(self.folder, 400, store_path=self.store)
        self.assertEqual(data_module.resolve_column_width(self.folder, self.store, True), miller_config.COLUMN_WIDTH)

    def test_attribute_beats_store(self):
        data_module.set_column_width(self.folder, 300, store_path=self.store)
        try:
            Gio.File.new_for_path(self.folder).set_attribute_string(
                data_module.WIDTH_METADATA_KEY, "450", Gio.FileQueryInfoFlags.NONE, None
            )
        except Exception:
            self.skipTest("metadata attributes unavailable")
        self.assertEqual(data_module.resolve_column_width(self.folder, self.store, False), 450)

    def test_cache_invalidated_by_external_write(self):
        data_module.set_column_width(self.folder, 300, store_path=self.store)
        self.assertEqual(data_module.resolve_column_width(self.folder, self.store, False), 300)
        try:
            # The mirrored attribute would win over the store; blank it.
            Gio.File.new_for_path(self.folder).set_attribute_string(
                data_module.WIDTH_METADATA_KEY, "", Gio.FileQueryInfoFlags.NONE, None
            )
        except Exception:
            pass
        with open(self.store, "w", encoding="utf-8") as handle:
            json.dump({self.folder: 211, "pad": 1}, handle)
        self.assertEqual(data_module.resolve_column_width(self.folder, self.store, False), 211)

    def test_package_exports(self):
        self.assertIs(miller.resolve_column_width, data_module.resolve_column_width)
        self.assertIs(miller.set_column_width, data_module.set_column_width)
        self.assertEqual(miller.WIDTH_METADATA_KEY, "metadata::nemo-miller-columns-width")


class DataAndThemeTests(unittest.TestCase):
    def test_package_exports(self):
        self.assertEqual(miller.__version__, "1.1.0")
        self.assertEqual(miller.METADATA_KEY, METADATA_KEY)
        self.assertEqual(miller.METADATA_KEY, "metadata::nemo-miller-columns-view")
        self.assertEqual(miller.RESERVED_VIEW_KEY, RESERVED_VIEW_KEY)
        self.assertEqual(miller.RESERVED_VIEW_KEY, "metadata::nemo-reserved-view")
        self.assertEqual(
            DEFAULT_STORE_PATH,
            os.path.abspath(os.path.expanduser("~/.config/nemo-miller-columns/folder_views.json")),
        )

    def test_list_directory_natural_order_and_hidden(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("zebra", "apple", "banana"):
                os.makedirs(os.path.join(tmp, name))
            with open(os.path.join(tmp, "apple", "inside.txt"), "w", encoding="utf-8") as handle:
                handle.write("nested")
            for name in ("file10.txt", "file2.txt", "file1.txt", ".secret"):
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as handle:
                    handle.write(name)

            visible = list_directory(tmp, show_hidden=False)
            self.assertEqual(
                [entry.name for entry in visible],
                ["apple", "banana", "zebra", "file1.txt", "file2.txt", "file10.txt"],
            )
            self.assertTrue(all(entry.is_dir for entry in visible[:3]))
            self.assertTrue(all(not entry.is_dir for entry in visible[3:]))
            self.assertTrue(all(not entry.is_hidden for entry in visible))
            self.assertNotIn("inside.txt", [entry.name for entry in visible])
            apple = visible[0]
            self.assertEqual(apple.icon_name, "folder-symbolic")
            self.assertEqual(apple.icon_file, "")
            self.assertEqual(apple.emblems, ())
            self.assertIsInstance(apple.folder_icon_names, tuple)
            self.assertTrue(apple.uri.startswith("file://"))
            self.assertTrue(apple.path.startswith(os.path.abspath(tmp)))

            shown = list_directory(tmp, show_hidden=True)
            self.assertEqual(
                [entry.name for entry in shown],
                ["apple", "banana", "zebra", ".secret", "file1.txt", "file2.txt", "file10.txt"],
            )
            secret = next(entry for entry in shown if entry.name == ".secret")
            self.assertTrue(secret.is_hidden)
            self.assertFalse(secret.is_dir)
            self.assertEqual(secret.icon_file, "")
            self.assertEqual(secret.folder_icon_names, ())
            self.assertEqual(secret.emblems, ())
            dirs = [entry.name for entry in shown if entry.is_dir]
            self.assertEqual(dirs, ["apple", "banana", "zebra"])

            self.assertEqual(list_directory(os.path.join(tmp, "missing-dir")), [])
            self.assertEqual(list_directory(os.path.join(tmp, "file1.txt")), [])


    def test_list_directory_async_matches_sync_order_and_hidden(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("zebra", "apple", ".secret", "file10.txt", "file2.txt"):
                target = os.path.join(tmp, name)
                if name in ("zebra", "apple"):
                    os.makedirs(target)
                else:
                    with open(target, "w", encoding="utf-8") as handle:
                        handle.write(name)
            visible = _list_async(tmp, show_hidden=False)
            self.assertIsNotNone(visible)
            self.assertEqual(
                [entry.name for entry in visible],
                [entry.name for entry in list_directory(tmp, show_hidden=False)],
            )
            shown = _list_async(tmp, show_hidden=True)
            self.assertEqual(
                [entry.name for entry in shown],
                [entry.name for entry in list_directory(tmp, show_hidden=True)],
            )
            self.assertIs(data_module.list_directory_async, list_directory_async)

    def test_list_directory_async_missing_path_returns_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, "missing-dir")
            file_path = os.path.join(tmp, "file1.txt")
            with open(file_path, "w", encoding="utf-8") as handle:
                handle.write("x")
            self.assertEqual(_list_async(missing), [])
            self.assertEqual(_list_async(file_path), [])

    def test_list_directory_async_cancel_before_start_skips_callback(self):
        with tempfile.TemporaryDirectory() as tmp:
            called = []
            cancellable = Gio.Cancellable()
            cancellable.cancel()
            list_directory_async(tmp, False, cancellable, called.append)
            _pump_until(lambda: False, seconds=0.2)
            self.assertEqual(called, [])

    def test_list_directory_async_cancel_during_enumeration_skips_callback(self):
        with tempfile.TemporaryDirectory() as tmp:
            for index in range(5000):
                with open(os.path.join(tmp, f"f{index}.txt"), "w", encoding="utf-8") as handle:
                    handle.write("x")
            called = []
            cancellable = Gio.Cancellable()
            list_directory_async(tmp, False, cancellable, called.append)
            cancellable.cancel()
            _pump_until(lambda: False, seconds=0.5)
            self.assertEqual(called, [])
            self.assertTrue(cancellable.is_cancelled())

    def test_list_directory_async_large_directory_completes(self):
        with tempfile.TemporaryDirectory() as tmp:
            for index in range(5000):
                with open(os.path.join(tmp, f"n{index:04d}.txt"), "w", encoding="utf-8") as handle:
                    handle.write("x")
            async_entries = _list_async(tmp, seconds=20)
            self.assertIsNotNone(async_entries)
            sync_entries = list_directory(tmp)
            self.assertEqual(
                [entry.name for entry in async_entries],
                [entry.name for entry in sync_entries],
            )
            self.assertEqual(len(async_entries), 5000)

    def test_directory_face_reads_file_info(self):
        directory = Gio.File.new_for_path("/tmp")
        plain_icon = Gio.ThemedIcon.new_from_names(["inode-directory", "folder-symbolic"])
        with tempfile.TemporaryDirectory() as tmp:
            png = os.path.join(tmp, "folder-violet.png")
            with open(png, "wb") as handle:
                handle.write(b"png")
            colored = _file_info("Cursos", Gio.FileType.DIRECTORY)
            colored.set_attribute_string(
                "metadata::custom-icon",
                Gio.File.new_for_path(png).get_uri(),
            )
            colored.set_attribute_string("metadata::custom-icon-name", "folder-yellow")
            colored.set_icon(plain_icon)
            entry = _entry_from_info(directory, colored)
            self.assertEqual(entry.icon_file, os.path.abspath(png))
            self.assertEqual(entry.folder_icon_names, ())
            self.assertEqual(entry.icon_name, "folder-symbolic")

        missing = _file_info("Missing", Gio.FileType.DIRECTORY)
        missing.set_attribute_string(
            "metadata::custom-icon",
            "file:///tmp/miller-no-such-folder-icon.png",
        )
        missing.set_icon(plain_icon)
        entry = _entry_from_info(directory, missing)
        self.assertEqual(entry.icon_file, "")
        self.assertEqual(entry.folder_icon_names, ("inode-directory", "folder"))

        remote = _file_info("Remote", Gio.FileType.DIRECTORY)
        remote.set_attribute_string(
            "metadata::custom-icon",
            "https://example.com/folder-violet.png",
        )
        remote.set_icon(plain_icon)
        entry = _entry_from_info(directory, remote)
        self.assertEqual(entry.icon_file, "")
        self.assertEqual(entry.folder_icon_names, ("inode-directory", "folder"))

        named = _file_info("Areas", Gio.FileType.DIRECTORY)
        named.set_attribute_string("metadata::custom-icon-name", "folder-yellow")
        named.set_icon(plain_icon)
        entry = _entry_from_info(directory, named)
        self.assertEqual(entry.icon_file, "")
        self.assertEqual(entry.folder_icon_names, ("folder-yellow",))
        self.assertEqual(entry.icon_name, "folder-symbolic")

        badged = _file_info("Badged", Gio.FileType.DIRECTORY)
        badged.set_attribute_stringv("metadata::emblems", ["favorite", "emblem-new"])
        badged.set_icon(plain_icon)
        entry = _entry_from_info(directory, badged)
        self.assertEqual(entry.emblems, ("emblem-favorite", "emblem-new"))
        self.assertEqual(entry.folder_icon_names, ("inode-directory", "folder"))

        plain = _file_info("Plain", Gio.FileType.DIRECTORY)
        plain.set_icon(plain_icon)
        entry = _entry_from_info(directory, plain)
        self.assertEqual(entry.icon_file, "")
        self.assertEqual(entry.emblems, ())
        self.assertEqual(entry.folder_icon_names, ("inode-directory", "folder"))
        self.assertEqual(entry.icon_name, "folder-symbolic")

        text = _file_info("note.txt", Gio.FileType.REGULAR)
        text.set_attribute_string(
            "metadata::custom-icon",
            "file:///usr/share/icons/ZorinBlue-Dark/48x48/places/folder-violet.png",
        )
        text.set_attribute_string("metadata::custom-icon-name", "folder-yellow")
        text.set_attribute_stringv("metadata::emblems", ["favorite"])
        text.set_icon(plain_icon)
        entry = _entry_from_info(directory, text)
        self.assertEqual(entry.icon_file, "")
        self.assertEqual(entry.folder_icon_names, ())
        self.assertEqual(entry.emblems, ())

    def test_list_has_bottom_padding_for_empty_click_area(self):
        from miller import theme

        css = getattr(theme, "_CSS_TEMPLATE", None) or open(theme.__file__, encoding="utf-8").read()
        self.assertIn("padding: 2pt 2pt 72px 2pt;", css)
        self.assertIn(".mc-preview-loading", css)

    def test_list_attributes_avoid_content_sniffing(self):
        from miller.listing import _LIST_ATTRIBUTES, _METADATA_ATTRIBUTES

        list_attrs = set(_LIST_ATTRIBUTES.split(","))
        meta_attrs = set(_METADATA_ATTRIBUTES.split(","))
        self.assertIn("standard::fast-content-type", list_attrs)
        self.assertNotIn("standard::content-type", list_attrs)
        self.assertNotIn("standard::icon", list_attrs)
        self.assertIn("standard::content-type", meta_attrs)

        with tempfile.TemporaryDirectory() as tmp:
            folder = os.path.join(tmp, "Plain")
            os.mkdir(folder)
            info = _file_info("Plain", Gio.FileType.DIRECTORY)
            entry = _entry_from_info(Gio.File.new_for_path(tmp), info)
            self.assertTrue(entry.folder_icon_names)

    def test_get_file_metadata_preview_and_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = "miller-preview-source\n"
            encoded = marker.encode("utf-8")
            py_path = os.path.join(tmp, "sample.py")
            with open(py_path, "wb") as handle:
                handle.write(encoded + b"#" * (2048 - len(encoded)))

            meta = get_file_metadata(py_path)
            self.assertEqual(set(meta), _METADATA_KEYS)
            self.assertEqual(meta["preview_kind"], "text")
            self.assertIn("miller-preview-source", meta["preview_text"])
            self.assertEqual(meta["size_human"], "2.0 KB")
            self.assertIs(meta["is_dir"], False)
            self.assertEqual(meta["name"], "sample.py")
            self.assertEqual(meta["path"], os.path.abspath(py_path))
            self.assertRegex(
                meta["permissions"],
                r"^[r-][w-][x-][r-][w-][x-][r-][w-][x-] \([0-7]+\)$",
            )

            sized = os.path.join(tmp, "sized.txt")
            with open(sized, "wb") as handle:
                handle.write(b"x" * 1536)
            self.assertEqual(get_file_metadata(sized)["size_human"], "1.5 KB")

            png_path = os.path.join(tmp, "photo.png")
            with open(png_path, "wb") as handle:
                handle.write(b"\x89PNG\r\n")
            photo = get_file_metadata(png_path)
            self.assertEqual(photo["preview_kind"], "image")
            self.assertEqual(photo["preview_text"], "")

            bin_path = os.path.join(tmp, "data.bin")
            with open(bin_path, "wb") as handle:
                handle.write(b"\x00\x01\x02")
            binary = get_file_metadata(bin_path)
            self.assertEqual(binary["preview_kind"], "icon")
            self.assertEqual(binary["preview_text"], "")
            self.assertEqual(binary["size_human"], "3 B")

            lines_path = os.path.join(tmp, "lines.txt")
            with open(lines_path, "w", encoding="utf-8") as handle:
                handle.write("".join(f"line-{index}\n" for index in range(30)))
            preview = get_file_metadata(lines_path)["preview_text"]
            self.assertEqual(len(preview.splitlines()), 20)
            self.assertIn("line-0", preview)
            self.assertNotIn("line-20", preview)

            deferred = get_file_metadata(py_path, read_text=False)
            self.assertEqual(set(deferred), _METADATA_KEYS)
            self.assertEqual(deferred["preview_kind"], "text")
            self.assertEqual(deferred["preview_text"], "")

            for name, body, kind in (
                ("notes.md", b"# Title\n", "markdown"),
                ("spec.pdf", b"%PDF-1.4", "pdf"),
                ("clip.mp4", b"\x00\x00\x00", "video"),
                ("song.mp3", b"ID3", "audio"),
            ):
                path = os.path.join(tmp, name)
                with open(path, "wb") as handle:
                    handle.write(body)
                meta = get_file_metadata(path)
                self.assertEqual(meta["preview_kind"], kind, name)
                if kind == "markdown":
                    self.assertIn("Title", meta["preview_text"])
                else:
                    self.assertEqual(meta["preview_text"], "")

    def test_mtime_human_matches_local_strftime(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "note.txt")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("x")
            mtime = 1700000000
            atime = 1700003600
            os.utime(path, (atime, mtime))
            meta = get_file_metadata(path)
            self.assertEqual(
                meta["mtime_human"],
                datetime.datetime.fromtimestamp(mtime).strftime("%d/%m/%Y %H:%M"),
            )
            self.assertEqual(
                meta["atime_human"],
                datetime.datetime.fromtimestamp(atime).strftime("%d/%m/%Y %H:%M"),
            )
            created = meta["ctime_human"]
            self.assertIsInstance(created, str)
            if created:
                datetime.datetime.strptime(created, "%d/%m/%Y %H:%M")
            else:
                self.assertEqual(created, "")

    def test_view_preference_inheritance_and_json_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = os.path.join(tmp, "parent")
            child = os.path.join(parent, "child")
            grandchild = os.path.join(child, "grand")
            sibling = os.path.join(tmp, "sibling")
            os.makedirs(grandchild)
            os.makedirs(sibling)
            store = os.path.join(tmp, "folder_views.json")
            # A host that prefers Miller on / would make every inherit walk
            # return true. Keep this case about the JSON store only.
            real_attr = preference_module._read_view_attribute

            def scoped_attr(path, key=preference_module.METADATA_KEY):
                if os.path.abspath(path) == os.sep:
                    return None
                return real_attr(path, key)

            preference_module._read_view_attribute = scoped_attr
            self.addCleanup(
                setattr,
                preference_module,
                "_read_view_attribute",
                real_attr,
            )
            preference_module._reset_caches()

            set_miller_view_preferred(parent, True, store_path=store)
            self.assertTrue(resolve_miller_view_preferred(
                child,
                inherit_viewer=True,
                ignore_metadata=False,
                store_path=store,
            ))
            self.assertTrue(resolve_miller_view_preferred(
                grandchild,
                inherit_viewer=True,
                ignore_metadata=False,
                store_path=store,
            ))
            self.assertFalse(resolve_miller_view_preferred(
                sibling,
                inherited_state=False,
                inherit_viewer=True,
                ignore_metadata=False,
                store_path=store,
            ))
            self.assertFalse(resolve_miller_view_preferred(
                child,
                inherit_viewer=False,
                ignore_metadata=False,
                store_path=store,
            ))

            set_miller_view_preferred(child, False, store_path=store)
            self.assertFalse(resolve_miller_view_preferred(
                child,
                inherit_viewer=True,
                ignore_metadata=False,
                store_path=store,
            ))
            self.assertFalse(resolve_miller_view_preferred(
                grandchild,
                inherit_viewer=True,
                ignore_metadata=False,
                store_path=store,
            ))
            self.assertTrue(resolve_miller_view_preferred(
                parent,
                inherit_viewer=True,
                ignore_metadata=False,
                store_path=store,
            ))
            self.assertFalse(resolve_miller_view_preferred(
                parent,
                inherited_state=False,
                ignore_metadata=True,
                inherit_viewer=True,
                store_path=store,
            ))

            with open(store, encoding="utf-8") as handle:
                saved = json.load(handle)
            self.assertIs(saved[os.path.abspath(parent)], True)
            self.assertIs(saved[os.path.abspath(child)], False)

        for name in ("data.py", "preference.py"):
            source_path = os.path.join(ROOT, "miller", name)
            with open(source_path, encoding="utf-8") as handle:
                self.assertNotIn("nemo-default-view", handle.read(), name)

    def test_load_store_caches_by_file_signature(self):
        preference_module._reset_caches()
        with tempfile.TemporaryDirectory() as tmp:
            store = os.path.join(tmp, "folder_views.json")
            folder = os.path.join(tmp, "folder")
            os.makedirs(folder)
            preference_module.set_miller_view_preferred(folder, True, store_path=store)
            opens = []
            real_open = open

            def counting_open(path, *args, **kwargs):
                if path == store:
                    opens.append(path)
                return real_open(path, *args, **kwargs)

            import builtins
            builtins.open = counting_open
            try:
                first = preference_module._load_store(store)
                second = preference_module._load_store(store)
                self.assertEqual(first, second)
                self.assertEqual(len(opens), 1)
                preference_module.set_miller_view_preferred(folder, False, store_path=store)
                third = preference_module._load_store(store)
                self.assertIs(third[os.path.abspath(folder)], False)
                self.assertEqual(len(opens), 2)
                with real_open(store, "w", encoding="utf-8") as handle:
                    json.dump({os.path.abspath(folder): True}, handle)
                # External rewrite changes mtime/size; next load must reread.
                time.sleep(0.01)
                with real_open(store, "w", encoding="utf-8") as handle:
                    json.dump({os.path.abspath(folder): True}, handle)
                    handle.write("\n")
                fourth = preference_module._load_store(store)
                self.assertIs(fourth[os.path.abspath(folder)], True)
                self.assertEqual(len(opens), 3)
            finally:
                builtins.open = real_open
                preference_module._reset_caches()

            missing = preference_module._load_store(os.path.join(tmp, "nope.json"))
            self.assertEqual(missing, {})
            broken = os.path.join(tmp, "broken.json")
            with open(broken, "w", encoding="utf-8") as handle:
                handle.write("{not-json")
            self.assertEqual(preference_module._load_store(broken), {})

    def test_preference_flags_reuse_gio_settings(self):
        preference_module._reset_caches()
        created = []
        real_new = Gio.Settings.new

        class FakeSettings:
            def __init__(self):
                self.ignore = False
                self.inherit = True

            def get_boolean(self, key):
                if key == "ignore-view-metadata":
                    return self.ignore
                if key == "inherit-folder-viewer":
                    return self.inherit
                raise KeyError(key)

        def fake_new(schema):
            created.append(schema)
            return FakeSettings()

        Gio.Settings.new = fake_new
        try:
            first = preference_module._preference_flags(None, None)
            second = preference_module._preference_flags(None, None)
            self.assertEqual(first, (False, True))
            self.assertEqual(second, (False, True))
            self.assertEqual(created, ["org.nemo.preferences"])
            preference_module._PREFERENCE_SETTINGS.ignore = True
            preference_module._PREFERENCE_SETTINGS.inherit = False
            self.assertEqual(
                preference_module._preference_flags(None, None),
                (True, False),
            )
            self.assertEqual(created, ["org.nemo.preferences"])
        finally:
            Gio.Settings.new = real_new
            preference_module._reset_caches()

        def boom(_schema):
            raise RuntimeError("no schema")

        preference_module._reset_caches()
        Gio.Settings.new = boom
        try:
            self.assertEqual(preference_module._preference_flags(None, None), (False, False))
            # Failed creation is not cached: a later success can still open.
            Gio.Settings.new = fake_new
            self.assertEqual(preference_module._preference_flags(None, None), (False, True))
            self.assertEqual(created, ["org.nemo.preferences", "org.nemo.preferences"])
        finally:
            Gio.Settings.new = real_new
            preference_module._reset_caches()

    def test_is_reserved_location(self):
        with tempfile.TemporaryDirectory() as tmp:
            reserved = os.path.join(tmp, "reserved")
            child = os.path.join(reserved, "child")
            os.makedirs(child)
            Gio.File.new_for_path(reserved).set_attribute_string(
                RESERVED_VIEW_KEY,
                "true",
                Gio.FileQueryInfoFlags.NONE,
                None,
            )
            self.assertTrue(is_reserved_location(reserved))
            self.assertTrue(is_reserved_location("file://" + reserved))
            self.assertTrue(is_reserved_location(reserved + "/"))
            self.assertFalse(is_reserved_location(tmp))
            self.assertFalse(is_reserved_location(child))

    def test_create_subfolder_and_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                create_subfolder(tmp, "")
            with self.assertRaises(ValueError):
                create_subfolder(tmp, "a/b")
            with self.assertRaises(ValueError):
                create_subfolder(tmp, "a\x00b")

            created = create_subfolder(tmp, "alpha")
            self.assertTrue(os.path.isdir(created))
            self.assertEqual(os.path.basename(created), "alpha")
            self.assertEqual(created, os.path.abspath(created))

            with self.assertRaises(ValueError):
                rename_entry(created, "")
            with self.assertRaises(ValueError):
                rename_entry(created, "bad/name")

            renamed = rename_entry(created, "beta")
            self.assertTrue(os.path.isdir(renamed))
            self.assertEqual(os.path.basename(renamed), "beta")
            self.assertFalse(os.path.exists(created))
            self.assertEqual(renamed, os.path.join(os.path.abspath(tmp), "beta"))

    def test_trash_entry(self):
        # /tmp is often a system mount that refuses GVFS trash. A temp dir
        # under the home directory uses the same trash the file manager uses.
        with tempfile.TemporaryDirectory(dir=os.path.expanduser("~")) as tmp:
            target = os.path.join(tmp, "doomed.txt")
            with open(target, "w", encoding="utf-8") as handle:
                handle.write("bye")
            trashed = trash_entry(target)
            if not trashed:
                self.skipTest("GVFS trash unavailable")
            self.assertTrue(trashed)
            self.assertFalse(os.path.exists(target))
            _delete_trashed(target)

    def test_clipboard_payload_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = [
                os.path.join(tmp, "a.txt"),
                os.path.join(tmp, "b c.txt"),
            ]
            payload = format_gnome_copied_files(paths, cut=True)
            action, uris = parse_gnome_copied_files(payload)
            self.assertEqual(action, "cut")
            self.assertTrue(payload.startswith("cut\n"))
            self.assertFalse(payload.endswith("\n"))
            self.assertFalse(payload.endswith("\r\n"))
            self.assertNotIn("", payload.split("\n"))
            expected = [Gio.File.new_for_path(path).get_uri() for path in paths]
            self.assertEqual(uris, expected)
            self.assertIn("%20", uris[1])

            copy_payload = format_gnome_copied_files(paths, cut=False)
            self.assertFalse(copy_payload.endswith("\n"))
            self.assertNotIn("", copy_payload.split("\n"))
            copy_action, copy_uris = parse_gnome_copied_files(copy_payload)
            self.assertEqual(copy_action, "copy")
            self.assertEqual(copy_uris, expected)

            default_action, default_uris = parse_gnome_copied_files(expected[0] + "\n")
            self.assertEqual(default_action, "copy")
            self.assertEqual(default_uris, [expected[0]])

            uri_list = format_uri_list(paths)
            self.assertTrue(uri_list.endswith("\r\n"))
            self.assertGreaterEqual(uri_list.count("\r\n"), 2)
            self.assertNotIn("\n", uri_list.replace("\r\n", ""))
            self.assertEqual(uri_list.split("\r\n")[:-1], expected)

    def test_open_in_same_window_emits_location_changed(self):
        if not ensure_gtk():
            self.skipTest("GTK display unavailable")
        received = []
        bar = location_bar_class()()
        bar.connect(
            "location-changed",
            lambda _widget, gfile: received.append(gfile.get_path()),
        )
        window = Gtk.Window()
        try:
            window.add(bar)
            target = os.path.abspath(os.path.join(tempfile.gettempdir(), "miller-columns-nav-target"))
            open_in_same_window(target, bar)
            while GLib.main_context_default().pending():
                GLib.main_context_default().iteration(False)
            self.assertEqual(received, [target])
        finally:
            window.destroy()

    def test_build_css_uses_theme_colors(self):
        css = build_css()
        for token in (
            ".mc-root",
            ".mc-scroll",
            ".mc-column",
            ".mc-column-current",
            ".mc-column-header",
            ".mc-column-title",
            ".mc-column-count",
            ".mc-column-search",
            ".mc-column-search-icon",
            ".mc-list",
            ".mc-row",
            ".mc-row:selected",
            ".mc-column-current .mc-row:selected",
            ".mc-rename-entry",
            ".mc-rename-entry:focus",
            ".mc-chevron",
            ".mc-preview",
            ".mc-preview-content",
            ".mc-preview-tile",
            ".mc-preview-tile-accent",
            ".mc-preview-image",
            ".mc-preview-text",
            ".mc-preview-title",
            ".mc-preview-subtitle",
            ".mc-preview-section",
            ".mc-meta",
            ".mc-meta-label",
            ".mc-meta-value",
            ".mc-empty",
            ".mc-accent-ink",
            "alpha(@theme_selected_bg_color, 0.75)",
            "@theme_base_color",
            "@theme_fg_color",
            "@theme_bg_color",
            "@theme_selected_bg_color",
            "@theme_selected_fg_color",
            "min-width: 140px",
            ".mc-column-resize-handle:hover",
            "transition: background-color 250ms ease-in-out;",
            "alpha(@theme_fg_color, 0.12)",
            ".mc-header-btn",
            ".mc-header-btn:hover",
            ".mc-header-btn:focus",
            ".mc-header-btn:disabled",
            ".mc-sort-popover",
            ".mc-sort-section-label",
            ".mc-sort-option",
            ".mc-column-header .mc-header-btn:nth-child(1)",
            ".mc-column-header .mc-header-btn:nth-child(2)",
            ".mc-column-right-margin",
        ):
            self.assertIn(token, css)
        self.assertNotIn(".mc-column-last", css)
        margin_block = css.split(".mc-column-right-margin {", 1)[1].split("}", 1)[0]
        self.assertNotIn("@theme_base_color", margin_block)
        self.assertIn("background-color: transparent;", margin_block)
        header_btn_block = css.split(".mc-header-btn {", 1)[1].split("}", 1)[0]
        for rule in (
            "min-width: 28px;",
            "min-height: 28px;",
            "padding: 2px;",
            "border-width: 1px;",
        ):
            self.assertIn(rule, header_btn_block)
        for index, top, bottom in ((1, "1px", "3px"), (2, "2px", "2px")):
            rule = (
                ".mc-column-header .mc-header-btn:nth-child(%d) {\n" % index
                + "  padding-top: %s;\n" % top
                + "  padding-bottom: %s;\n" % bottom
                + "}"
            )
            self.assertIn(rule, css)
        self.assertIn(
            ".mc-rename-entry,\n.mc-rename-entry:focus {",
            css,
        )
        rename_block = css.split(".mc-rename-entry,\n.mc-rename-entry:focus {", 1)[1].split("}", 1)[0]
        for rule in (
            "background-color: transparent;",
            "background-image: none;",
            "border-width: 0;",
            "border-style: none;",
            "box-shadow: none;",
            "outline-width: 0;",
        ):
            self.assertIn(rule, rename_block)
        row_block = css.split(".mc-row {", 1)[1].split("}", 1)[0]
        self.assertNotIn("box-shadow: none", row_block)
        self.assertNotIn(".mc-action", css)
        self.assertNotRegex(css, r"#[0-9A-Fa-f]{3,8}")
        if not ensure_gtk():
            self.skipTest("GTK display unavailable")
        provider = Gtk.CssProvider()
        provider.load_from_data(css.encode("utf-8"))

    def test_current_row_ink_is_theme_fg_until_accent_wins(self):
        css = build_css()
        self.assertIn(
            ".mc-column-current .mc-row:selected {\n"
            "  background-color: alpha(@theme_selected_bg_color, 0.75);\n"
            "  color: @theme_fg_color;",
            css,
        )
        self.assertIn(
            ".mc-root.mc-accent-ink .mc-column-current .mc-row:selected label {\n"
            "  color: @theme_selected_fg_color;",
            css,
        )
        self.assertIn(
            ".mc-root.mc-accent-ink .mc-column-current .mc-row:selected .mc-rename-entry,\n"
            ".mc-root.mc-accent-ink .mc-column-current .mc-row:selected .mc-rename-entry:focus {\n"
            "  color: @theme_selected_fg_color;",
            css,
        )
        self.assertIn(
            ".mc-root.mc-accent-ink .mc-column-current .mc-row:selected .mc-chevron {\n"
            "  color: @theme_selected_fg_color;",
            css,
        )
        self.assertNotIn(
            ".mc-column-current .mc-row:selected {\n"
            "  background-color: alpha(@theme_selected_bg_color, 0.75);\n"
            "  color: @theme_selected_fg_color;",
            css,
        )

    def test_washed_accent_keeps_plain_ink_when_it_contrasts_more(self):
        # Opaque pair prefers white by a hair. The 75% wash over white prefers black.
        base = _rgba(1, 1, 1)
        selected_bg = _rgba(79 / 255, 119 / 255, 174 / 255)
        theme_fg = _rgba(0, 0, 0)
        selected_fg = _rgba(1, 1, 1)
        self.assertFalse(
            selected_row_uses_accent_ink(base, selected_bg, theme_fg, selected_fg)
        )

    def test_dark_wash_keeps_accent_ink(self):
        base = _rgba(1, 1, 1)
        selected_bg = _rgba(0, 0, 0)
        theme_fg = _rgba(0, 0, 0)
        selected_fg = _rgba(1, 1, 1)
        self.assertTrue(
            selected_row_uses_accent_ink(base, selected_bg, theme_fg, selected_fg)
        )

    def test_light_wash_on_a_dark_theme_uses_accent_ink(self):
        base = _rgba(0.12, 0.12, 0.12)
        selected_bg = _rgba(0.95, 0.85, 0.15)
        theme_fg = _rgba(0.93, 0.93, 0.93)
        selected_fg = _rgba(0.08, 0.08, 0.08)
        self.assertTrue(
            selected_row_uses_accent_ink(base, selected_bg, theme_fg, selected_fg)
        )

    def test_equal_contrast_keeps_plain_ink(self):
        color = _rgba(0.2, 0.2, 0.2)
        self.assertFalse(selected_row_uses_accent_ink(color, color, color, color))

    def test_missing_theme_color_leaves_accent_ink_off(self):
        context = _ThemeColors({"theme_fg_color": _rgba(0, 0, 0)})
        self.assertFalse(accent_ink_for_context(context))

    def test_accent_ink_reads_the_four_theme_tokens_in_order(self):
        context = _ThemeColors(
            {
                "theme_base_color": _rgba(1, 1, 1),
                "theme_selected_bg_color": _rgba(0, 0, 0),
                "theme_fg_color": _rgba(0, 0, 0),
                "theme_selected_fg_color": _rgba(1, 1, 1),
            }
        )
        self.assertTrue(accent_ink_for_context(context))

    def test_applying_accent_ink_does_not_reenter(self):
        context = _ThemeColors(
            {
                "theme_base_color": _rgba(1, 1, 1),
                "theme_selected_bg_color": _rgba(0, 0, 0),
                "theme_fg_color": _rgba(0, 0, 0),
                "theme_selected_fg_color": _rgba(1, 1, 1),
            }
        )
        widget = _InkWidget(context)
        _apply_accent_ink(widget)
        self.assertEqual(widget.adds, 1)
        self.assertIn(ACCENT_INK_CLASS, context.classes)
        _apply_accent_ink(widget)
        self.assertEqual(widget.adds, 1)

    def test_bind_accent_ink_listens_once(self):
        if not ensure_gtk():
            self.skipTest("GTK display unavailable")
        widget = Gtk.EventBox()
        widget.get_style_context().add_class("mc-root")
        connections = []
        real_connect = widget.connect

        def spy(signal, callback, *args):
            connections.append(signal)
            return real_connect(signal, callback, *args)

        widget.connect = spy
        bind_accent_ink(widget)
        bind_accent_ink(widget)
        self.assertEqual(connections, ["style-updated"])

    def test_choose_drop_action_follows_modifiers_and_filesystem(self):
        offered = (
            Gdk.DragAction.COPY
            | Gdk.DragAction.MOVE
            | Gdk.DragAction.LINK
            | Gdk.DragAction.ASK
        )
        cases = (
            (Gdk.ModifierType.CONTROL_MASK, True, Gdk.DragAction.COPY),
            (Gdk.ModifierType.SHIFT_MASK, False, Gdk.DragAction.MOVE),
            (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK, True, Gdk.DragAction.LINK),
            (Gdk.ModifierType.MOD1_MASK, False, Gdk.DragAction.ASK),
            (0, True, Gdk.DragAction.MOVE),
            (0, False, Gdk.DragAction.COPY),
        )
        for modifiers, same, expected in cases:
            got = choose_drop_action(offered, Gdk.DragAction.COPY, modifiers, same)
            self.assertEqual(got, expected)
        self.assertEqual(
            choose_drop_action(Gdk.DragAction.COPY, Gdk.DragAction.COPY, 0, True),
            Gdk.DragAction.COPY,
        )
        self.assertEqual(
            int(choose_drop_action(Gdk.DragAction.COPY, Gdk.DragAction.MOVE, 0, True)),
            0,
        )

    def test_filter_drop_uris_drops_self_descendant_and_same_dir_move(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = os.path.join(tmp, "folder")
            child = os.path.join(folder, "child")
            other = os.path.join(tmp, "other")
            os.makedirs(child)
            os.makedirs(other)
            file_path = os.path.join(tmp, "file.txt")
            with open(file_path, "w", encoding="utf-8") as handle:
                handle.write("file")

            def uri(path):
                return Gio.File.new_for_path(path).get_uri()

            self.assertEqual(filter_drop_uris([uri(folder)], folder, Gdk.DragAction.COPY), [])
            self.assertEqual(filter_drop_uris([uri(folder)], child, Gdk.DragAction.MOVE), [])
            self.assertEqual(filter_drop_uris([uri(file_path)], tmp, Gdk.DragAction.MOVE), [])
            self.assertEqual(
                filter_drop_uris([uri(file_path)], tmp, Gdk.DragAction.COPY),
                [uri(file_path)],
            )
            self.assertEqual(
                filter_drop_uris([uri(file_path)], other, Gdk.DragAction.MOVE),
                [uri(file_path)],
            )
            remote = "https://example.test/miller"
            self.assertEqual(filter_drop_uris([remote], other, Gdk.DragAction.MOVE), [remote])

    def test_same_filesystem_and_transfer_routing(self):
        import io
        from contextlib import redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            source = os.path.join(tmp, "source.txt")
            with open(source, "w", encoding="utf-8") as handle:
                handle.write("source")
            self.assertTrue(same_filesystem(Gio.File.new_for_path(source).get_uri(), tmp))
            self.assertFalse(same_filesystem("file:///no/such/miller-columns-path", tmp))

            calls = []
            original = data_module._call_nemo_file_operations
            data_module._call_nemo_file_operations = (
                lambda method, uris, dest: calls.append((method, list(uris), dest)) or True
            )
            try:
                dest = os.path.join(tmp, "dest")
                os.makedirs(dest)
                self.assertTrue(transfer_uris(["file:///a"], dest, Gdk.DragAction.MOVE))
                self.assertEqual(calls[-1][0], "MoveURIs")
                self.assertTrue(calls[-1][2].endswith("/dest"))
                self.assertTrue(transfer_uris(["file:///a"], dest, Gdk.DragAction.COPY))
                self.assertEqual(calls[-1][0], "CopyURIs")
            finally:
                data_module._call_nemo_file_operations = original

            link_dest = os.path.join(tmp, "links")
            os.makedirs(link_dest)
            source_uri = Gio.File.new_for_path(source).get_uri()
            self.assertTrue(transfer_uris([source_uri], link_dest, Gdk.DragAction.LINK))
            first = os.path.join(link_dest, "source.txt")
            self.assertTrue(os.path.islink(first))
            self.assertEqual(os.path.realpath(first), os.path.realpath(source))
            self.assertTrue(transfer_uris([source_uri], link_dest, Gdk.DragAction.LINK))
            second = os.path.join(link_dest, "source.txt 2")
            self.assertTrue(os.path.islink(second))
            self.assertEqual(os.path.realpath(second), os.path.realpath(source))

            other = os.path.join(tmp, "other.txt")
            with open(other, "w", encoding="utf-8") as handle:
                handle.write("other")
            other_uri = Gio.File.new_for_path(other).get_uri()
            rollback = os.path.join(tmp, "rollback")
            os.makedirs(rollback)
            original_unique = data_module._unique_link
            calls = {"n": 0}

            def fail_second(dest_dir, basename):
                calls["n"] += 1
                if calls["n"] >= 2:
                    return Gio.File.new_for_path(os.path.join(dest_dir, "missing", basename))
                return original_unique(dest_dir, basename)

            data_module._unique_link = fail_second
            try:
                self.assertFalse(transfer_uris([source_uri, other_uri], rollback, Gdk.DragAction.LINK))
            finally:
                data_module._unique_link = original_unique
            self.assertEqual(os.listdir(rollback), [])

        original_bus = Gio.bus_get_sync
        Gio.bus_get_sync = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("no bus"))
        try:
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                self.assertFalse(
                    data_module._call_nemo_file_operations("MoveURIs", ["file:///a"], "file:///tmp")
                )
            self.assertIn("[miller]", buffer.getvalue())
        finally:
            Gio.bus_get_sync = original_bus

    def test_show_item_properties_queues_file_manager1(self):
        self.assertFalse(show_item_properties([]))

        calls = []

        class _Bus:
            def call(self, *args, **kwargs):
                calls.append(args)

        original_available = data_module._nemo_bus_available
        original_bus = Gio.bus_get_sync
        data_module._nemo_bus_available = lambda: True
        Gio.bus_get_sync = lambda *a, **k: _Bus()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                note = os.path.join(tmp, "note.txt")
                with open(note, "w", encoding="utf-8") as handle:
                    handle.write("x")
                folder = os.path.join(tmp, "Docs")
                os.makedirs(folder)
                self.assertTrue(show_item_properties([note, folder]))
                self.assertEqual(len(calls), 1)
                bus_name, object_path, interface, method, variant = calls[0][:5]
                self.assertEqual(bus_name, "org.Nemo")
                self.assertEqual(object_path, "/org/freedesktop/FileManager1")
                self.assertEqual(interface, "org.freedesktop.FileManager1")
                self.assertEqual(method, "ShowItemProperties")
                uris, startup = variant.unpack()
                self.assertEqual(
                    list(uris),
                    [
                        Gio.File.new_for_path(note).get_uri(),
                        Gio.File.new_for_path(folder).get_uri(),
                    ],
                )
                self.assertEqual(startup, "")
        finally:
            data_module._nemo_bus_available = original_available
            Gio.bus_get_sync = original_bus

        calls.clear()
        data_module._nemo_bus_available = lambda: False
        Gio.bus_get_sync = lambda *a, **k: (_ for _ in ()).throw(AssertionError("bus"))
        try:
            self.assertFalse(show_item_properties(["/tmp"]))
            self.assertEqual(calls, [])
        finally:
            data_module._nemo_bus_available = original_available
            Gio.bus_get_sync = original_bus

    def test_recommended_apps_and_launch_with_app(self):
        class _App:
            def __init__(self, app_id):
                self.app_id = app_id

            def get_id(self):
                return self.app_id

        gedit = _App("gedit")
        code = _App("code")
        defaults = {"text/plain": gedit}
        groups = {"text/plain": [code], "text/x-python": [code]}
        original_default = Gio.AppInfo.get_default_for_type
        original_recommended = Gio.AppInfo.get_recommended_for_type
        Gio.AppInfo.get_default_for_type = lambda content_type, must: defaults.get(content_type)
        Gio.AppInfo.get_recommended_for_type = lambda content_type: list(groups.get(content_type, []))
        try:
            self.assertEqual(
                [app.get_id() for app in recommended_apps(["text/plain"])],
                ["gedit", "code"],
            )
            groups["text/plain"] = [gedit, code]
            self.assertEqual(
                [app.get_id() for app in recommended_apps(["text/plain", "text/x-python"])],
                ["code"],
            )
        finally:
            Gio.AppInfo.get_default_for_type = original_default
            Gio.AppInfo.get_recommended_for_type = original_recommended

        class _Launcher:
            def __init__(self):
                self.files = None

            def launch(self, files, context):
                self.files = files
                return True

        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(launch_with_app(_Launcher(), [tmp]))
            note = os.path.join(tmp, "note.txt")
            with open(note, "w", encoding="utf-8") as handle:
                handle.write("note")
            launcher = _Launcher()
            self.assertTrue(launch_with_app(launcher, [note]))
            self.assertEqual(len(launcher.files), 1)

    def test_data_exports_nemo_menu_helpers(self):
        from miller.data import (
            MenuTarget,
            NemoAction,
            ScriptNode,
            action_visible,
            expand,
            extension_items,
            load_actions,
            load_scripts,
            run_action,
            run_script,
        )

        self.assertTrue(callable(load_actions))
        self.assertTrue(callable(action_visible))
        self.assertTrue(callable(expand))
        self.assertTrue(callable(run_action))
        self.assertTrue(callable(load_scripts))
        self.assertTrue(callable(run_script))
        self.assertTrue(callable(extension_items))
        self.assertTrue(callable(MenuTarget))
        self.assertTrue(callable(NemoAction))
        self.assertTrue(callable(ScriptNode))

    def test_show_file_preview_builds_uri_and_swallows_bus_errors(self):
        import io
        from contextlib import redirect_stdout

        if not ensure_gtk():
            self.skipTest("GTK display unavailable")

        calls = []

        class _Bus:
            def call(self, *args, **kwargs):
                calls.append(args)

        original_bus = Gio.bus_get_sync
        Gio.bus_get_sync = lambda *a, **k: _Bus()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                note = os.path.join(tmp, "note.txt")
                with open(note, "w", encoding="utf-8") as handle:
                    handle.write("x")
                widget = Gtk.Label()
                show_file_preview(note, widget)
                self.assertEqual(len(calls), 1)
                bus_name, object_path, interface, method, variant = calls[0][:5]
                self.assertEqual(bus_name, "org.nemo.Preview")
                self.assertEqual(object_path, "/org/nemo/Preview")
                self.assertEqual(interface, "org.nemo.Preview")
                self.assertEqual(method, "ShowFile")
                uri, xid, close_if_shown = variant.unpack()
                self.assertEqual(uri, Gio.File.new_for_path(note).get_uri())
                self.assertEqual(xid, 0)
                self.assertTrue(close_if_shown)
        finally:
            Gio.bus_get_sync = original_bus

        class _Boom:
            def call(self, *args, **kwargs):
                raise RuntimeError("unknown service")

        Gio.bus_get_sync = lambda *a, **k: _Boom()
        try:
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                show_file_preview("/tmp", Gtk.Label())
            self.assertIn("[miller]", buffer.getvalue())
        finally:
            Gio.bus_get_sync = original_bus

    def test_name_has_owner_queries_the_given_name(self):
        calls = []

        class _Bus:
            def call_sync(self, *args, **kwargs):
                calls.append(args)
                return GLib.Variant("(b)", (True,))

        original = Gio.bus_get_sync
        Gio.bus_get_sync = lambda *a, **k: _Bus()
        try:
            self.assertTrue(data_module._name_has_owner("org.example.Foo"))
            self.assertEqual(calls[0][4].unpack()[0], "org.example.Foo")
        finally:
            Gio.bus_get_sync = original

    def test_second_copy_replaces_what_paste_reads(self):
        if not ensure_gtk():
            self.skipTest("GTK display unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            first, second, third = (
                os.path.join(tmp, name) for name in ("a.txt", "b.txt", "c.txt")
            )
            for path in (first, second, third):
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write("x")
            copy_to_clipboard([first])
            copy_to_clipboard([second, third])
            # The main loop is where GTK drops a copy whose target array
            # was freed. Paste has to see the second set after that turn.
            for _ in range(20):
                while GLib.main_context_default().pending():
                    GLib.main_context_default().iteration(False)
            action, uris = parse_gnome_copied_files(_read_gnome_clipboard())
            expected = [
                Gio.File.new_for_path(second).get_uri(),
                Gio.File.new_for_path(third).get_uri(),
            ]
            self.assertEqual(action, "copy")
            self.assertEqual(uris, expected)
            self.assertNotIn(Gio.File.new_for_path(first).get_uri(), uris)

            out = os.path.join(tmp, "out")
            os.makedirs(out)
            original = data_module.transfer_uris
            data_module.transfer_uris = lambda uris, dest, action: True
            try:
                pasted = paste_from_clipboard(out)
            finally:
                data_module.transfer_uris = original
            self.assertEqual(
                [os.path.basename(path) for path in pasted],
                ["b.txt", "c.txt"],
            )

    def test_copy_and_cut_switch_the_clipboard_action(self):
        if not ensure_gtk():
            self.skipTest("GTK display unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            first = os.path.join(tmp, "a.txt")
            second = os.path.join(tmp, "b.txt")
            for path in (first, second):
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write("x")
            copy_to_clipboard([first], cut=False)
            copy_to_clipboard([second], cut=True)
            action, uris = parse_gnome_copied_files(_read_gnome_clipboard())
            self.assertEqual(action, "cut")
            self.assertEqual(uris, [Gio.File.new_for_path(second).get_uri()])
            copy_to_clipboard([first], cut=False)
            action, uris = parse_gnome_copied_files(_read_gnome_clipboard())
            self.assertEqual(action, "copy")
            self.assertEqual(uris, [Gio.File.new_for_path(first).get_uri()])

    def test_clipboard_payload_keeps_order_spaces_and_accents(self):
        if not ensure_gtk():
            self.skipTest("GTK display unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            names = ("z.txt", "b c.txt", "ação.txt", "a.txt")
            paths = []
            for name in names:
                path = os.path.join(tmp, name)
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(name)
                paths.append(path)
            copy_to_clipboard(paths, cut=True)
            action, uris = parse_gnome_copied_files(_read_gnome_clipboard())
            self.assertEqual(action, "cut")
            self.assertEqual(
                uris,
                [Gio.File.new_for_path(path).get_uri() for path in paths],
            )

    def test_paste_errors_do_not_escape(self):
        if not ensure_gtk():
            self.skipTest("GTK display unavailable")
        import io
        from contextlib import redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "dest")
            os.makedirs(dest)
            buffer = io.StringIO()

            _set_clipboard_targets(b"copy\nnot a uri\n", b"")
            with redirect_stdout(buffer):
                self.assertEqual(paste_from_clipboard(dest), [])
            self.assertIn("[miller]", buffer.getvalue())

            missing = Gio.File.new_for_path(os.path.join(tmp, "gone.txt")).get_uri()
            _set_clipboard_targets(f"copy\n{missing}\n".encode(), b"")
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                self.assertEqual(paste_from_clipboard(dest), [])
            self.assertIn("[miller]", buffer.getvalue())

            source = os.path.join(tmp, "note.txt")
            with open(source, "w", encoding="utf-8") as handle:
                handle.write("n")
            copy_to_clipboard([source])
            locked = os.path.join(tmp, "locked")
            os.makedirs(locked)
            os.chmod(locked, 0o555)
            try:
                if os.access(locked, os.W_OK):
                    self.skipTest("process can write a mode 0555 directory")
                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    self.assertEqual(paste_from_clipboard(locked), [])
                self.assertIn("[miller]", buffer.getvalue())
            finally:
                os.chmod(locked, 0o755)

            _set_clipboard_targets(b"", b"")
            self.assertEqual(paste_from_clipboard(dest), [])
            _set_clipboard_targets(b"copy\n", b"")
            self.assertEqual(paste_from_clipboard(dest), [])

    def test_paste_copy_names_collisions_through_nemo(self):
        if not ensure_gtk():
            self.skipTest("GTK display unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            source_dir = os.path.join(tmp, "src")
            dest = os.path.join(tmp, "dest")
            os.makedirs(source_dir)
            os.makedirs(dest)
            source = os.path.join(source_dir, "note.txt")
            with open(source, "w", encoding="utf-8") as handle:
                handle.write("note")
            with open(os.path.join(dest, "note.txt"), "w", encoding="utf-8") as handle:
                handle.write("already")
            copy_to_clipboard([source])
            calls, original = _accepting_file_operation()
            data_module._call_nemo_file_operations = calls.append_operation
            try:
                first = paste_from_clipboard(dest)
                second = paste_from_clipboard(dest)
            finally:
                data_module._call_nemo_file_operations = original
            self.assertEqual(calls.methods, ["CopyURIs", "CopyURIs"])
            self.assertTrue(first[0].endswith("note (copy).txt"))
            self.assertTrue(os.path.isfile(first[0]))
            with open(first[0], encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "note")
            self.assertTrue(second[0].endswith("note (copy 2).txt"))
            self.assertTrue(os.path.isfile(second[0]))

    def test_paste_cut_moves_through_nemo(self):
        if not ensure_gtk():
            self.skipTest("GTK display unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            source_dir = os.path.join(tmp, "src")
            dest = os.path.join(tmp, "dest")
            os.makedirs(source_dir)
            os.makedirs(dest)
            source = os.path.join(source_dir, "move me.txt")
            with open(source, "w", encoding="utf-8") as handle:
                handle.write("cut")
            copy_to_clipboard([source], cut=True)
            calls, original = _accepting_file_operation()
            data_module._call_nemo_file_operations = calls.append_operation
            try:
                pasted = paste_from_clipboard(dest)
            finally:
                data_module._call_nemo_file_operations = original
            self.assertEqual(calls.methods, ["MoveURIs"])
            self.assertEqual(os.path.basename(pasted[0]), "move me.txt")
            self.assertFalse(os.path.exists(source))
            with open(pasted[0], encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "cut")


class _FileOperationLog:
    """Stand-in for Nemo's async copy and move, including collision names."""

    def __init__(self):
        self.methods = []

    def append_operation(self, method, uris, dest_uri):
        from miller.clipboard import _unique_destination

        self.methods.append(method)
        dest = Gio.File.new_for_uri(dest_uri).get_path()
        for uri in uris:
            source = Gio.File.new_for_uri(uri)
            basename = source.get_basename()
            path = source.get_path()
            if method == "MoveURIs":
                os.rename(path, os.path.join(dest, basename))
            else:
                target = _unique_destination(dest, basename).get_path()
                with open(path, "rb") as src, open(target, "wb") as out:
                    out.write(src.read())
        return True


def _accepting_file_operation():
    """Replace the Nemo bus call with a fake that finishes immediately."""
    return _FileOperationLog(), data_module._call_nemo_file_operations


def _make_entry(name, is_dir=False, size=0, mtime=0.0, content_type=""):
    return data_module.FileEntry(
        name=name,
        path=f"/tmp/{name}",
        uri=f"file:///tmp/{name}",
        is_dir=is_dir,
        size=size,
        mtime=mtime,
        atime=0.0,
        content_type=content_type,
        icon_name="folder-symbolic" if is_dir else "text-x-generic-symbolic",
        permissions_str="rw-r--r-- (644)",
        is_hidden=name.startswith("."),
    )


class SortEntriesTests(unittest.TestCase):
    """Per-column sorting: all criteria, directions, ties, and unknown buckets."""

    def test_name_natural_order_and_case_ties(self):
        entries = [
            _make_entry("file10.txt"),
            _make_entry("alpha"),
            _make_entry("Alpha"),
            _make_entry("dir10", is_dir=True),
            _make_entry("dir2", is_dir=True),
            _make_entry("file2.txt"),
        ]
        returned = data_module.sort_entries(entries, "name", "asc")
        self.assertIs(returned, entries)
        self.assertEqual(
            [e.name for e in entries],
            ["dir2", "dir10", "Alpha", "alpha", "file2.txt", "file10.txt"],
        )
        data_module.sort_entries(entries, "name", "desc")
        self.assertEqual(
            [e.name for e in entries],
            ["dir10", "dir2", "file10.txt", "file2.txt", "Alpha", "alpha"],
        )

    def test_modified_sorts_folders_and_files_unknown_last(self):
        entries = [
            _make_entry("d_zero", is_dir=True, mtime=0.0),
            _make_entry("d_new", is_dir=True, mtime=200.0),
            _make_entry("d_old", is_dir=True, mtime=100.0),
            _make_entry("d_nan", is_dir=True, mtime=math.nan),
            _make_entry("f_none", mtime=None),
            _make_entry("f10", mtime=100.0),
            _make_entry("f2", mtime=100.0),
            _make_entry("f_new", mtime=300.0),
            _make_entry("f_zero", mtime=0.0),
            _make_entry("f_nan", mtime=math.nan),
        ]
        data_module.sort_entries(entries, "modified", "asc")
        self.assertEqual(
            [e.name for e in entries],
            [
                "d_old", "d_new", "d_nan", "d_zero",
                "f2", "f10", "f_new", "f_nan", "f_none", "f_zero",
            ],
        )
        data_module.sort_entries(entries, "modified", "desc")
        self.assertEqual(
            [e.name for e in entries],
            [
                "d_new", "d_old", "d_nan", "d_zero",
                "f_new", "f2", "f10", "f_nan", "f_none", "f_zero",
            ],
        )

    def test_size_folders_name_asc_zero_known_unknown_last(self):
        entries = [
            _make_entry("d10", is_dir=True, size=999),
            _make_entry("d2", is_dir=True, size=1),
            _make_entry("f_neg", size=-1),
            _make_entry("f_none", size=None),
            _make_entry("f_ten", size=10),
            _make_entry("f_zero", size=0),
            _make_entry("f10", size=50),
            _make_entry("f2", size=50),
        ]
        data_module.sort_entries(entries, "size", "asc")
        self.assertEqual(
            [e.name for e in entries],
            [
                "d2", "d10",
                "f_zero", "f_ten", "f2", "f10", "f_neg", "f_none",
            ],
        )
        data_module.sort_entries(entries, "size", "desc")
        self.assertEqual(
            [e.name for e in entries],
            [
                "d2", "d10",
                "f2", "f10", "f_ten", "f_zero", "f_neg", "f_none",
            ],
        )

    def test_type_folders_name_asc_octet_empty_none_last(self):
        entries = [
            _make_entry("d10", is_dir=True, content_type="inode/directory"),
            _make_entry("d2", is_dir=True, content_type="inode/directory"),
            _make_entry("f_empty", content_type=""),
            _make_entry("f_none", content_type=None),
            _make_entry("f_octet", content_type="application/octet-stream"),
            _make_entry("f_pdf", content_type="  Application/PDF "),
            _make_entry("f10", content_type="text/plain"),
            _make_entry("f2", content_type="text/plain"),
        ]
        data_module.sort_entries(entries, "type", "asc")
        self.assertEqual(
            [e.name for e in entries],
            [
                "d2", "d10",
                "f_pdf", "f2", "f10", "f_empty", "f_none", "f_octet",
            ],
        )
        data_module.sort_entries(entries, "type", "desc")
        self.assertEqual(
            [e.name for e in entries],
            [
                "d2", "d10",
                "f2", "f10", "f_pdf", "f_empty", "f_none", "f_octet",
            ],
        )

    def test_invalid_criterion_and_direction_fall_back_to_default(self):
        entries = [_make_entry("file10.txt"), _make_entry("file2.txt")]
        data_module.sort_entries(entries, "bogus", "sideways")
        self.assertEqual([e.name for e in entries], ["file2.txt", "file10.txt"])

    def test_list_directory_accepts_sort_args(self):
        with tempfile.TemporaryDirectory() as tmp:
            small = os.path.join(tmp, "a_small.txt")
            large = os.path.join(tmp, "z_large.txt")
            os.makedirs(os.path.join(tmp, "folder"))
            with open(small, "wb") as handle:
                handle.write(b"1")
            with open(large, "wb") as handle:
                handle.write(b"1" * 100)
            os.utime(small, (1700000100, 1700000100))
            os.utime(large, (1700000000, 1700000000))

            by_size_desc = list_directory(tmp, sort_by="size", sort_order="desc")
            self.assertEqual(
                [e.name for e in by_size_desc],
                ["folder", "z_large.txt", "a_small.txt"],
            )
            by_mtime_asc = list_directory(tmp, sort_by="modified", sort_order="asc")
            self.assertEqual(
                [e.name for e in by_mtime_asc],
                ["folder", "z_large.txt", "a_small.txt"],
            )

    def test_list_directory_async_keeps_four_arg_signature(self):
        params = list(inspect.signature(list_directory_async).parameters)
        self.assertEqual(params, ["path", "show_hidden", "cancellable", "callback"])


class ColumnSortPreferenceTests(unittest.TestCase):
    """Per-folder sort store: roundtrip, independence, reset, attribute, cache."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = os.path.join(self.tmp.name, "sorts.json")
        self.folder = os.path.join(self.tmp.name, "folder")
        os.makedirs(self.folder)
        self._old_flags = data_module._preference_flags
        data_module._preference_flags = lambda ignore, inherit: (bool(ignore), False)
        self.addCleanup(setattr, data_module, "_preference_flags", self._old_flags)
        preference_module._reset_caches()

    def test_default_without_record(self):
        self.assertEqual(
            data_module.resolve_column_sort(self.folder, store_path=self.store, ignore_metadata=False),
            data_module.DEFAULT_SORT,
        )

    def test_roundtrip_and_no_parent_walk(self):
        child = os.path.join(self.folder, "child")
        os.makedirs(child)
        data_module.set_column_sort(self.folder, "modified", "desc", store_path=self.store)
        self.assertEqual(
            data_module.resolve_column_sort(self.folder, self.store, False),
            ("modified", "desc"),
        )
        self.assertEqual(
            data_module.resolve_column_sort(child, self.store, False),
            data_module.DEFAULT_SORT,
        )
        with open(self.store, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)[os.path.abspath(self.folder)], "modified:desc")

    def test_none_resets(self):
        data_module.set_column_sort(self.folder, "size", "desc", store_path=self.store)
        data_module.set_column_sort(self.folder, None, store_path=self.store)
        self.assertEqual(
            data_module.resolve_column_sort(self.folder, self.store, False),
            data_module.DEFAULT_SORT,
        )
        with open(self.store, encoding="utf-8") as handle:
            self.assertNotIn(self.folder, json.load(handle))

    def test_ignore_metadata_returns_default(self):
        data_module.set_column_sort(self.folder, "type", "desc", store_path=self.store)
        self.assertEqual(
            data_module.resolve_column_sort(self.folder, self.store, True),
            data_module.DEFAULT_SORT,
        )

    def test_attribute_beats_store_and_invalid_attribute_falls_through(self):
        data_module.set_column_sort(self.folder, "size", "asc", store_path=self.store)
        try:
            Gio.File.new_for_path(self.folder).set_attribute_string(
                data_module.SORT_METADATA_KEY, "modified:desc", Gio.FileQueryInfoFlags.NONE, None
            )
        except Exception:
            self.skipTest("metadata attributes unavailable")
        self.assertEqual(
            data_module.resolve_column_sort(self.folder, self.store, False),
            ("modified", "desc"),
        )
        Gio.File.new_for_path(self.folder).set_attribute_string(
            data_module.SORT_METADATA_KEY, "bogus:token", Gio.FileQueryInfoFlags.NONE, None
        )
        self.assertEqual(
            data_module.resolve_column_sort(self.folder, self.store, False),
            ("size", "asc"),
        )

    def test_cache_invalidated_by_external_write_and_invalid_tokens_ignored(self):
        data_module.set_column_sort(self.folder, "size", "asc", store_path=self.store)
        self.assertEqual(
            data_module.resolve_column_sort(self.folder, self.store, False),
            ("size", "asc"),
        )
        try:
            Gio.File.new_for_path(self.folder).set_attribute_string(
                data_module.SORT_METADATA_KEY, "", Gio.FileQueryInfoFlags.NONE, None
            )
        except Exception:
            pass
        with open(self.store, "w", encoding="utf-8") as handle:
            json.dump({self.folder: "type:desc", "pad": "name:asc"}, handle)
        self.assertEqual(
            data_module.resolve_column_sort(self.folder, self.store, False),
            ("type", "desc"),
        )
        time.sleep(0.01)
        with open(self.store, "w", encoding="utf-8") as handle:
            json.dump({self.folder: "invalid:nope", "other": 123}, handle)
            handle.write("\n")
        self.assertEqual(
            data_module.resolve_column_sort(self.folder, self.store, False),
            data_module.DEFAULT_SORT,
        )

    def test_invalid_inputs_raise_value_error(self):
        with self.assertRaises(ValueError):
            data_module.set_column_sort("sftp://example.invalid/dir", "name", "asc", self.store)
        with self.assertRaises(ValueError):
            data_module.set_column_sort(self.folder, "name", None, self.store)
        with self.assertRaises(ValueError):
            data_module.set_column_sort(self.folder, "bogus", "asc", self.store)
        with self.assertRaises(ValueError):
            data_module.set_column_sort(self.folder, "size", "up", self.store)
        self.assertEqual(
            data_module.resolve_column_sort("sftp://example.invalid/dir", self.store, False),
            data_module.DEFAULT_SORT,
        )

    def test_data_reexports_match(self):
        from miller import listing as listing_module
        from miller import transfer as transfer_module

        expected = (
            "SORT_CRITERIA",
            "SORT_DIRECTIONS",
            "DEFAULT_SORT_CRITERION",
            "DEFAULT_SORT_DIRECTION",
            "DEFAULT_SORT",
            "sort_entries",
            "SORT_METADATA_KEY",
            "DEFAULT_SORT_STORE_PATH",
            "resolve_column_sort",
            "set_column_sort",
            "is_directory_writable",
        )
        for name in expected:
            self.assertIn(name, data_module.__all__)
        self.assertIs(data_module.sort_entries, listing_module.sort_entries)
        self.assertIs(data_module.SORT_CRITERIA, listing_module.SORT_CRITERIA)
        self.assertIs(data_module.SORT_DIRECTIONS, listing_module.SORT_DIRECTIONS)
        self.assertIs(data_module.DEFAULT_SORT, listing_module.DEFAULT_SORT)
        self.assertIs(data_module.resolve_column_sort, preference_module.resolve_column_sort)
        self.assertIs(data_module.set_column_sort, preference_module.set_column_sort)
        self.assertEqual(data_module.SORT_METADATA_KEY, "metadata::nemo-miller-columns-sort")
        self.assertEqual(
            data_module.DEFAULT_SORT_STORE_PATH,
            os.path.abspath(os.path.expanduser("~/.config/nemo-miller-columns/column_sorts.json")),
        )
        self.assertIs(data_module.is_directory_writable, transfer_module.is_directory_writable)


class DirectoryWritableTests(unittest.TestCase):
    """Directory writability helper via Gio access::can-write with POSIX fallback."""

    def test_is_directory_writable(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(data_module.is_directory_writable(tmp))
            self.assertTrue(data_module.is_directory_writable(Gio.File.new_for_path(tmp).get_uri()))
            missing = os.path.join(tmp, "missing")
            self.assertFalse(data_module.is_directory_writable(missing))
            file_path = os.path.join(tmp, "file.txt")
            with open(file_path, "w", encoding="utf-8") as handle:
                handle.write("x")
            self.assertFalse(data_module.is_directory_writable(file_path))
            self.assertFalse(data_module.is_directory_writable("sftp://example.invalid/dir"))

            locked = os.path.join(tmp, "locked")
            os.makedirs(locked)
            os.chmod(locked, 0o555)
            try:
                if os.access(locked, os.W_OK):
                    self.skipTest("process can write a mode 0555 directory")
                self.assertFalse(data_module.is_directory_writable(locked))
            finally:
                os.chmod(locked, 0o755)


if __name__ == "__main__":
    unittest.main()
