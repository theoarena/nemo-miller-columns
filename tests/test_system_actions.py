"""Terminal resolution, root launch argv, and new-document creation."""

import os
import sys
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from gi.repository import GLib

from miller import system_actions


class SystemActionTests(unittest.TestCase):
    def test_missing_schema_is_skipped_and_zorin_exec_wins(self):
        self.assertIsNone(system_actions.settings_exec("org.miller.columns.missing.terminal"))
        # Zorin stores the Debian alternative in the GNOME terminal schema.
        chosen = system_actions.choose_terminal(
            None,
            "x-terminal-emulator",
            lambda name: name == "x-terminal-emulator",
        )
        self.assertEqual(chosen, ["x-terminal-emulator"])
        live = system_actions.settings_exec(
            "org.gnome.desktop.default-applications.terminal"
        )
        if live == "x-terminal-emulator":
            self.assertEqual(
                system_actions.choose_terminal(None, live, lambda name: name == live),
                ["x-terminal-emulator"],
            )

    def test_fallback_list_and_exec_arguments(self):
        self.assertEqual(
            system_actions.choose_terminal(None, None, lambda name: name == "kitty"),
            ["kitty"],
        )
        self.assertEqual(
            system_actions.choose_terminal(
                "gnome-terminal --wait",
                "x-terminal-emulator",
                lambda name: name == "gnome-terminal",
            ),
            ["gnome-terminal", "--wait"],
        )
        # An installed schema value that is not on PATH falls through to
        # x-terminal-emulator before the hardcoded list.
        self.assertEqual(
            system_actions.choose_terminal(
                "gnome-terminal",
                None,
                lambda name: name in {"x-terminal-emulator", "kitty"},
            ),
            ["x-terminal-emulator"],
        )
        self.assertIsNone(system_actions.choose_terminal(None, None, lambda _name: False))

    def test_root_command_shape(self):
        env = {
            "DISPLAY": ":0",
            "XAUTHORITY": "/tmp/xauth",
            "WAYLAND_DISPLAY": "wayland-0",
            "XDG_RUNTIME_DIR": "/run/user/1",
            "HOME": "/home/someone",
        }
        argv = system_actions.root_argv("/data/docs", env, True, True)
        self.assertEqual(argv[:2], ["pkexec", "env"])
        self.assertIn("DISPLAY=:0", argv)
        self.assertIn("XAUTHORITY=/tmp/xauth", argv)
        self.assertIn("WAYLAND_DISPLAY=wayland-0", argv)
        self.assertIn("XDG_RUNTIME_DIR=/run/user/1", argv)
        self.assertNotIn("HOME=/home/someone", argv)
        self.assertEqual(argv[-2:], ["nemo", "/data/docs"])
        self.assertIsNone(system_actions.root_argv("/data/docs", env, False, True))
        self.assertIsNone(system_actions.root_argv("/data/docs", env, True, False))

    def test_open_terminal_uses_working_directory_and_refuses_a_file(self):
        calls = []
        original_spawn = GLib.spawn_async
        original_resolve = system_actions.resolve_terminal

        def fake_spawn(argv, **kwargs):
            calls.append((list(argv), kwargs.get("working_directory")))
            return True

        GLib.spawn_async = fake_spawn
        system_actions.resolve_terminal = lambda: ["x-terminal-emulator"]
        try:
            with tempfile.TemporaryDirectory() as tmp:
                self.assertTrue(system_actions.open_terminal(tmp))
                self.assertEqual(calls, [(["x-terminal-emulator"], os.path.abspath(tmp))])
                note = os.path.join(tmp, "note.txt")
                with open(note, "w", encoding="utf-8") as handle:
                    handle.write("x")
                self.assertFalse(system_actions.open_terminal(note))
                self.assertEqual(len(calls), 1)
                self.assertFalse(system_actions.open_terminal(os.path.join(tmp, "missing")))
        finally:
            GLib.spawn_async = original_spawn
            system_actions.resolve_terminal = original_resolve

    def test_open_as_root_spawns_the_argv(self):
        calls = []
        original_spawn = GLib.spawn_async
        GLib.spawn_async = lambda argv, **kwargs: calls.append(list(argv)) or True
        try:
            with tempfile.TemporaryDirectory() as tmp:
                if not (
                    GLib.find_program_in_path("pkexec") and GLib.find_program_in_path("nemo")
                ):
                    self.skipTest("pkexec or nemo is not installed")
                self.assertTrue(system_actions.open_as_root(tmp))
                self.assertEqual(calls[0][0], "pkexec")
                self.assertEqual(calls[0][1], "env")
                self.assertEqual(calls[0][-2], "nemo")
                self.assertEqual(calls[0][-1], os.path.abspath(tmp))
        finally:
            GLib.spawn_async = original_spawn

    def test_templates_dir_skipped_when_unset_missing_or_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = os.path.join(tmp, "home")
            templates = os.path.join(tmp, "Templates")
            os.makedirs(home)
            self.assertIsNone(system_actions.usable_templates_dir(None, home))
            self.assertIsNone(system_actions.usable_templates_dir(os.path.join(tmp, "missing"), home))
            self.assertIsNone(system_actions.usable_templates_dir(home, home))
            os.makedirs(templates)
            self.assertEqual(system_actions.usable_templates_dir(templates, home), templates)
            hidden = os.path.join(templates, ".secret")
            with open(hidden, "w", encoding="utf-8") as handle:
                handle.write("nope")
            visible = os.path.join(templates, "Notes.txt")
            with open(visible, "w", encoding="utf-8") as handle:
                handle.write("notes")
            os.makedirs(os.path.join(templates, "subdir"))
            listed = system_actions.list_template_files(templates)
            self.assertEqual(listed, [("Notes.txt", visible)])

    def test_create_document_copies_template_and_disambiguates(self):
        with tempfile.TemporaryDirectory() as tmp:
            template = os.path.join(tmp, "Notes.txt")
            with open(template, "w", encoding="utf-8") as handle:
                handle.write("body")
            dest_dir = os.path.join(tmp, "docs")
            os.makedirs(dest_dir)
            first = system_actions.create_document(dest_dir, template)
            self.assertEqual(os.path.basename(first), "Notes.txt")
            with open(first, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "body")
            second = system_actions.create_document(dest_dir, template)
            self.assertEqual(os.path.basename(second), "Notes 2.txt")
            with open(second, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "body")
            empty = system_actions.create_document(dest_dir, None)
            self.assertEqual(os.path.basename(empty), "Empty Document")
            self.assertEqual(os.path.getsize(empty), 0)
            again = system_actions.create_document(dest_dir, None)
            self.assertEqual(os.path.basename(again), "Empty Document 2")
            self.assertIsNone(system_actions.create_document(os.path.join(tmp, "missing"), None))
