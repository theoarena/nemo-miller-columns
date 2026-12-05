"""Folder actions that launch other programs or create files.

The column menu only builds rows. Spawning a terminal, starting Nemo as
root, and copying a template stay here so ``miller/ui`` never grows a
process launcher. Each action is hidden by the menu when its guard
returns false: a missing terminal, a non-local directory, or a Templates
folder that was never configured.

Terminal resolution follows the desktop default and then a fixed list.
Cinnamon is checked only when that schema is installed, so a GNOME or
Zorin session does not warn about a missing key. Zorin stores
``x-terminal-emulator`` in the GNOME terminal schema; that value is a
real command, not a special case.
"""

from __future__ import annotations

import os
from typing import Callable, Optional

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib

from miller.i18n import _

# Display variables pkexec drops. Carried through ``env`` so a root Nemo
# can open a window on the same session. ``GDK_BACKEND`` is left alone
# until a Wayland session proves root Nemo cannot map a window.
# @tags: #type/constant #scope/file-ops
_ROOT_ENV_KEYS = ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR")

# @tags: #type/constant #scope/view-preference
_CINNAMON_TERMINAL_SCHEMA = "org.cinnamon.desktop.default-applications.terminal"
# @tags: #type/constant #scope/view-preference
_GNOME_TERMINAL_SCHEMA = "org.gnome.desktop.default-applications.terminal"

# Tried, in order, after the desktop schemas and ``x-terminal-emulator``.
# @tags: #type/constant #scope/file-ops
_TERMINAL_FALLBACKS = (
    "gnome-terminal",
    "konsole",
    "xfce4-terminal",
    "kitty",
    "alacritty",
    "xterm",
)

# @tags: #type/constant #scope/file-ops
_EMPTY_DOCUMENT_NAME = "Empty Document"


def local_directory(path: str) -> bool:
    """Return whether ``path`` is a native local directory.

    Remote URIs are not paths we can use as a process working directory
    or as a ``pkexec`` target. A missing path is not a directory.

    Args:
        path: Filesystem path. ``~`` is expanded.

    @tags: #scope/file-ops #action/read #type/helper
    """
    if not path:
        return False
    absolute = os.path.abspath(os.path.expanduser(path))
    gfile = Gio.File.new_for_path(absolute)
    if not gfile.is_native():
        return False
    try:
        info = gfile.query_info("standard::type", Gio.FileQueryInfoFlags.NONE, None)
    except GLib.Error:
        return False
    return info.get_file_type() == Gio.FileType.DIRECTORY


def settings_exec(schema_id: str) -> Optional[str]:
    """Return the ``exec`` key of ``schema_id``, or None when it is absent.

    Looking up the schema first avoids the GLib warning ``Gio.Settings``
    prints for an unknown id. An empty string means the key exists and
    the user cleared it; callers treat that as "try the next step".

    Args:
        schema_id: GSettings schema id.

    @tags: #scope/view-preference #action/read #type/helper #side-effect/gsettings
    """
    source = Gio.SettingsSchemaSource.get_default()
    if source is None:
        return None
    schema = source.lookup(schema_id, True)
    if schema is None or not schema.has_key("exec"):
        return None
    return Gio.Settings.new(schema_id).get_string("exec")


def command_argv(command: str) -> list[str]:
    """Split a desktop ``exec`` string into argv.

    Args:
        command: Command line. Empty returns an empty list.

    Returns:
        Argv, or an empty list when the string does not parse.

    @tags: #scope/file-ops #action/read #type/helper #side-effect/pure-function
    """
    if not command or not command.strip():
        return []
    try:
        ok, argv = GLib.shell_parse_argv(command)
    except GLib.Error:
        return []
    if not ok or not argv:
        return []
    return list(argv)


def choose_terminal(
    cinnamon_exec: Optional[str],
    gnome_exec: Optional[str],
    available: Callable[[str], bool],
) -> Optional[list[str]]:
    """Pick a terminal argv from schema values and then a fixed list.

    ``None`` means that schema is not installed and must be skipped.
    An empty exec string is skipped the same way. The first argv whose
    program ``available`` accepts wins. ``x-terminal-emulator`` is its
    own step so a desktop default that is not installed still reaches
    the Debian alternative and the fallback list.

    Args:
        cinnamon_exec: Cinnamon terminal ``exec``, or None if that
            schema is absent.
        gnome_exec: GNOME terminal ``exec``, or None if that schema
            is absent.
        available: True when the program name is on ``PATH``.

    Returns:
        Argv to spawn, or None when nothing is installed.

    @tags: #scope/file-ops #action/read #type/helper #side-effect/pure-function
    """
    candidates: list[str] = []
    if cinnamon_exec:
        candidates.append(cinnamon_exec)
    if gnome_exec:
        candidates.append(gnome_exec)
    candidates.append("x-terminal-emulator")
    candidates.extend(_TERMINAL_FALLBACKS)
    for candidate in candidates:
        argv = command_argv(candidate)
        if argv and available(argv[0]):
            return argv
    return None


def resolve_terminal() -> Optional[list[str]]:
    """Resolve the terminal command for this session.

    @tags: #scope/file-ops #action/read #type/helper #side-effect/gsettings
    """
    return choose_terminal(
        settings_exec(_CINNAMON_TERMINAL_SCHEMA),
        settings_exec(_GNOME_TERMINAL_SCHEMA),
        lambda name: GLib.find_program_in_path(name) is not None,
    )


def terminal_available(path: str) -> bool:
    """Return whether Open in Terminal should be shown for ``path``.

    @tags: #scope/file-ops #action/read #type/helper
    """
    return local_directory(path) and resolve_terminal() is not None


def open_terminal(directory: str) -> bool:
    """Start the resolved terminal with ``directory`` as its cwd.

    Args:
        directory: Local directory.

    Returns:
        True when ``GLib.spawn_async`` accepted the launch.

    @tags: #scope/file-ops #action/write #side-effect/filesystem
    """
    if not local_directory(directory):
        return False
    argv = resolve_terminal()
    if not argv:
        return False
    try:
        GLib.spawn_async(
            argv,
            working_directory=os.path.abspath(os.path.expanduser(directory)),
            flags=GLib.SpawnFlags.SEARCH_PATH,
        )
    except Exception as error:
        print(f"[miller] {error}")
        return False
    return True


def root_argv(directory: str, env: dict, have_pkexec: bool, have_nemo: bool) -> Optional[list[str]]:
    """Build ``pkexec env … nemo <directory>``.

    Only the display variables that are actually set are forwarded.
    ``have_pkexec`` and ``have_nemo`` are arguments so tests can lock
    the argv shape without looking at ``PATH``.

    Args:
        directory: Directory Nemo should open.
        env: Process environment to copy selected keys from.
        have_pkexec: False hides the action.
        have_nemo: False hides the action.

    Returns:
        Argv, or None when either program is missing.

    @tags: #scope/file-ops #action/read #type/helper #side-effect/pure-function
    """
    if not have_pkexec or not have_nemo:
        return None
    argv = ["pkexec", "env"]
    for key in _ROOT_ENV_KEYS:
        value = env.get(key)
        if value:
            argv.append(f"{key}={value}")
    argv.extend(["nemo", directory])
    return argv


def root_launch_available(path: str) -> bool:
    """Return whether Open as Root should be shown for ``path``.

    @tags: #scope/file-ops #action/read #type/helper
    """
    if not local_directory(path):
        return False
    have_pkexec = GLib.find_program_in_path("pkexec") is not None
    have_nemo = GLib.find_program_in_path("nemo") is not None
    return root_argv(path, {}, have_pkexec, have_nemo) is not None


def open_as_root(directory: str) -> bool:
    """Open ``directory`` in a root Nemo via ``pkexec``.

    Args:
        directory: Local directory.

    Returns:
        True when ``GLib.spawn_async`` accepted the launch.

    @tags: #scope/file-ops #action/write #side-effect/filesystem
    """
    if not local_directory(directory):
        return False
    absolute = os.path.abspath(os.path.expanduser(directory))
    have_pkexec = GLib.find_program_in_path("pkexec") is not None
    have_nemo = GLib.find_program_in_path("nemo") is not None
    argv = root_argv(absolute, dict(os.environ), have_pkexec, have_nemo)
    if argv is None:
        return False
    try:
        GLib.spawn_async(argv, flags=GLib.SpawnFlags.SEARCH_PATH)
    except Exception as error:
        print(f"[miller] {error}")
        return False
    return True


def usable_templates_dir(templates: Optional[str], home: str) -> Optional[str]:
    """Return ``templates`` when it is a configured Templates directory.

    XDG uses ``$HOME`` itself when ``XDG_TEMPLATES_DIR`` was never set.
    Nemo hides New Document in that case. A missing directory is the
    same answer: there is nothing to list.

    Args:
        templates: Candidate directory, or None.
        home: Home directory to compare against.

    Returns:
        Absolute directory, or None when the submenu should be hidden.

    @tags: #scope/file-ops #action/read #type/helper #side-effect/pure-function
    """
    if not templates:
        return None
    absolute = os.path.abspath(os.path.expanduser(templates))
    if home and absolute == os.path.abspath(os.path.expanduser(home)):
        return None
    if not os.path.isdir(absolute):
        return None
    return absolute


def templates_dir() -> Optional[str]:
    """Return the user's Templates directory, or None when unconfigured.

    @tags: #scope/file-ops #action/read #type/helper
    """
    raw = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_TEMPLATES)
    return usable_templates_dir(raw, GLib.get_home_dir() or "")


def list_template_files(directory: str) -> list[tuple[str, str]]:
    """List regular files in ``directory`` as ``(name, path)``.

    Hidden names are skipped. Directories are not templates.

    @tags: #scope/file-ops #action/read #type/helper #side-effect/filesystem
    """
    found: list[tuple[str, str]] = []
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return []
    for name in names:
        if name.startswith("."):
            continue
        path = os.path.join(directory, name)
        if os.path.isfile(path):
            found.append((name, path))
    return found


def list_document_templates() -> Optional[list[tuple[str, str]]]:
    """Return template files, or None when the submenu must be hidden.

    None and an empty list are different. None hides New Document.
    An empty list still shows the submenu so Empty Document remains.

    @tags: #scope/file-ops #action/read #type/helper
    """
    directory = templates_dir()
    if directory is None:
        return None
    return list_template_files(directory)


def unique_filename(directory: str, name: str) -> str:
    """Return ``name`` or ``stem N.ext`` so nothing already on disk is overwritten.

    ``Readme.md`` becomes ``Readme 2.md``. A name with no suffix, such as
    ``Empty Document``, becomes ``Empty Document 2``.

    Args:
        directory: Directory the new file will live in.
        name: Preferred basename.

    @tags: #scope/file-ops #action/read #type/helper #side-effect/filesystem
    """
    stem, ext = os.path.splitext(name)
    candidate = name
    number = 2
    while os.path.exists(os.path.join(directory, candidate)):
        if ext:
            candidate = f"{stem} {number}{ext}"
        else:
            candidate = f"{name} {number}"
        number += 1
        if number > 10000:
            break
    return candidate


def create_document(directory: str, template: Optional[str]) -> Optional[str]:
    """Create a document in ``directory`` and return its path.

    ``template`` is copied. ``None`` creates an empty file named with the
    Empty Document msgid, translated the same way New Folder is. The
    name is disambiguated when it is already taken. The caller selects
    the new row and starts the inline rename.

    Args:
        directory: Local directory that receives the file.
        template: Template file to copy, or None for an empty file.

    Returns:
        Absolute path of the new file, or None when the create failed.

    @tags: #scope/file-ops #action/write #side-effect/filesystem
    """
    if not local_directory(directory):
        return None
    absolute = os.path.abspath(os.path.expanduser(directory))
    if template:
        name = os.path.basename(template)
        if not name or name in (".", ".."):
            return None
        source = Gio.File.new_for_path(template)
        if not source.query_exists(None):
            return None
    else:
        name = _("Empty Document")
        source = None
    chosen = unique_filename(absolute, name)
    dest = Gio.File.new_for_path(os.path.join(absolute, chosen))
    try:
        if source is not None:
            source.copy(dest, Gio.FileCopyFlags.NONE, None, None)
        else:
            stream = dest.create(Gio.FileCreateFlags.NONE, None)
            stream.close(None)
    except GLib.Error as error:
        print(f"[miller] {error}")
        return None
    return dest.get_path()
