"""List, selection, and directory monitor for one Miller column.

Mixed into ``MillerColumn``. The column reports selection upward and reloads
itself after a directory change settles. A typed prefix hides rows in place;
the directory is not listed again on each key.

The first listing is asynchronous so a new column never blocks the GTK main
loop on a huge directory. A destroy cancels it, and anything that needs the
rows waits until they exist. Reloads after that stay synchronous: the folder
is already visible and delete, paste, rename, the hidden-file toggle, and the
directory monitor expect ``refresh`` to return only after the list matches disk.
"""

from __future__ import annotations

import os
import time
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gio, GLib, Gtk, Pango

from miller.config import (
    COLUMN_RESIZE_HANDLE_WIDTH,
    EMBLEM_ICON_SIZE,
    MONITOR_DEBOUNCE_MS,
    ROW_BUILD_CHUNK,
    ROW_ICON_SIZE,
)

# Max wall-clock time spent building rows in a single idle tick so input and
# GTK redraws stay responsive even when a large ListBox slows per-row inserts.
_ROW_BUILD_BUDGET_S = 0.014
from miller.data import FileEntry, list_directory, list_directory_async
from miller.i18n import _, ngettext
from miller.ui.dnd import attach_drag_and_drop

# Nemo draws the first emblem at the bottom-right, then the other corners.
_EMBLEM_CORNERS = (
    (Gtk.Align.END, Gtk.Align.END),
    (Gtk.Align.START, Gtk.Align.END),
    (Gtk.Align.START, Gtk.Align.START),
    (Gtk.Align.END, Gtk.Align.START),
)


def _item_count_label(count: int) -> str:
    """Count badge. The catalog supplies the plural forms.

    @tags: #scope/widget #action/render #type/helper
    """
    return ngettext("%d item", "%d items", count) % count


def _folder_title(path: str) -> str:
    """Basename shown in the column header. The filesystem root is ``/``.

    @tags: #scope/navigation #action/read #type/helper
    """
    absolute = os.path.abspath(path)
    if absolute == os.path.sep:
        return os.path.sep
    return os.path.basename(absolute)


def _directory_row_icon(entry: FileEntry) -> Gtk.Widget:
    """Folder face for one column row.

    ``icon_name`` stays ``folder-symbolic`` for preview and drag. The row
    paints the colored file when Nemo stored one, otherwise the filled
    theme folder. Emblems are drawn on top only when the directory has any.

    @tags: #scope/widget #action/render #type/helper #scope/file-ops #format/int #scope/shared
    """
    image = Gtk.Image()
    if entry.icon_file:
        # FileIcon scales with set_pixel_size. set_from_file would keep the
        # 48px PNG and ignore the row size.
        image.set_from_gicon(
            Gio.FileIcon.new(Gio.File.new_for_path(entry.icon_file)),
            Gtk.IconSize.MENU,
        )
    else:
        image.set_from_gicon(
            Gio.ThemedIcon.new_from_names(list(entry.folder_icon_names or ("folder",))),
            Gtk.IconSize.MENU,
        )
    image.set_pixel_size(ROW_ICON_SIZE)
    badges = _emblem_badges(entry.emblems)
    if not badges:
        return image
    overlay = Gtk.Overlay()
    overlay.set_size_request(ROW_ICON_SIZE, ROW_ICON_SIZE)
    overlay.add(image)
    for badge in badges:
        overlay.add_overlay(badge)
    return overlay


def _emblem_badges(names: tuple[str, ...]) -> list[Gtk.Image]:
    """Up to four corner badges. A name missing from the theme is skipped.

    @tags: #scope/widget #action/render #action/read #type/helper #scope/file-ops #format/int #scope/shared
    """
    theme = Gtk.IconTheme.get_default()
    if theme is None:
        return []
    badges: list[Gtk.Image] = []
    corners = iter(_EMBLEM_CORNERS)
    for name in names:
        if not theme.has_icon(name):
            continue
        try:
            halign, valign = next(corners)
        except StopIteration:
            break
        badge = Gtk.Image.new_from_icon_name(name, Gtk.IconSize.MENU)
        badge.set_pixel_size(EMBLEM_ICON_SIZE)
        badge.set_halign(halign)
        badge.set_valign(valign)
        badges.append(badge)
    return badges


class ColumnListMixin:
    """Rows, selection state, and the directory monitor."""

    def refresh(self) -> None:
        """Reload the directory on the GTK thread. Selection is not announced.

        The first open uses ``_load_async``. This stays synchronous because
        those code paths already run on the GTK thread and expect to continue
        with an up-to-date list when ``refresh`` returns; only the initial
        population moves work off-thread. Delete, paste, rename, the hidden-file
        toggle, and the directory monitor need the new rows before they return.
        An initial load that has not finished is cancelled first; its callback must not paint
        over the rows this rebuild just installed.

        The rebuild swallows ``row-selected`` so emptying the list does not
        look like the user cleared the selection. Callers that need the
        board to follow (delete, paste, rename) select again afterwards.
        Destroying the focused row clears window focus, so ownership is
        checked before the rebuild and restored afterwards.

        @tags: #scope/file-ops #scope/navigation #action/read #action/bind #action/render #scope/widget #action/clear #lifecycle/destroy
        """
        self._cancel_load()
        had_focus = self._owns_focus()
        self._rebuilding = True
        try:
            self._clear_list_rows()
            entries = list_directory(self.directory_path, show_hidden=self.show_hidden)
            if entries:
                for entry in entries:
                    self.listbox.add(self._make_row(entry))
            else:
                self.listbox.add(self._make_empty_row())
        finally:
            self._rebuilding = False
        self.listbox.show_all()
        # show_all would otherwise undo a filter that was already applied.
        self._sync_search_chrome()
        if had_focus:
            self.focus_row()
        self._flush_after_load()

    def get_selected_entries(self) -> list[FileEntry]:
        """Return the selected real rows, in list order.

        The empty-folder placeholder is not a file and is omitted. Rows
        hidden by the column search are omitted too, so copy and trash
        cannot see a name the user cannot see. Order follows the list, not
        the order the user clicked.

        Returns:
            Selected entries. Empty when nothing real is selected.

        @tags: #scope/file-ops #scope/navigation #action/read #scope/widget
        """
        chosen = set(self.listbox.get_selected_rows())
        entries = []
        for row in self.listbox.get_children():
            if row not in chosen:
                continue
            entry = getattr(row, "file_entry", None)
            if entry is None or not self._name_matches(entry.name):
                continue
            entries.append(entry)
        return entries

    def get_selected(self) -> Optional[FileEntry]:
        """Return the only selected entry.

        Several rows, no row, or the empty placeholder all return None.
        Rename, Right, and open-in-tab depend on that: they have no single
        path to act on.

        Returns:
            The entry when exactly one real row is selected, else None.

        @tags: #scope/file-ops #scope/navigation #action/read #scope/widget
        """
        entries = self.get_selected_entries()
        if len(entries) == 1:
            return entries[0]
        return None

    def focus_row(self) -> None:
        """Move keyboard focus onto a row in this column.

        While the first listing is still running there is no row to focus.
        The call waits and runs again once the rows exist, so a tab restore
        does not land on the loading placeholder and then get stuck there.
        When an inline rename entry is open, focus stays on that entry via
        ``grab_focus_without_selecting`` so a delayed host ``location-changed``
        echo does not steal focus back to the row or reset the stem selection.

        ``Gtk.ListBox`` itself is not focusable. Focus goes to the selected
        row when that row still matches the search, otherwise the first
        visible row, otherwise the empty-folder placeholder. A search that
        hides every row focuses the column itself so Left and Escape still
        arrive. The search label stays unfocusable.

        @tags: #scope/navigation #action/bind #scope/widget #complexity/high
        """
        if self._defer_until_loaded(self.focus_row):
            return
        for child in self.listbox.get_children():
            rename_widget = getattr(child, "rename_widget", None)
            if rename_widget is not None:
                self.set_can_focus(False)
                rename_widget.grab_focus_without_selecting()
                return
        selected = self.listbox.get_selected_row()
        row = selected if self._is_visible_real_row(selected) else None
        if row is None:
            visible = self._visible_real_rows()
            row = visible[0] if visible else None
        if row is None:
            for child in self.listbox.get_children():
                if getattr(child, "file_entry", None) is None:
                    row = child
                    break
        if row is not None:
            self.set_can_focus(False)
            # The row is already selected. A focus grab can emit
            # selected-rows-changed, and the guard would treat that as a
            # cursor move and clear the selection the reload just restored.
            keep = row.is_selected()
            if keep:
                self._suppress_select = True
            try:
                row.grab_focus()
            finally:
                if keep:
                    self._suppress_select = False
            return
        if self._search_query:
            self.set_can_focus(True)
            self.grab_focus()

    def select_name(self, name: str) -> None:
        """Select the row named ``name`` and run the normal select path.

        A second call for the row that is already selected still notifies.
        ``Gtk.ListBox`` would otherwise swallow it, and the board would not
        hear a repeated click on the same folder.

        Args:
            name: Basename to select. Unknown names are ignored.

        @tags: #scope/navigation #action/bind #scope/widget #complexity/high
        """
        if self._loading:
            self._after_load.append(lambda name=name: self.select_name(name))
            return
        for row in self.listbox.get_children():
            entry = getattr(row, "file_entry", None)
            if entry is None or entry.name != name:
                continue
            selected = self.get_selected_entries()
            if len(selected) == 1 and selected[0].name == name:
                self._anchor_row = row
                self.on_select(self, entry)
                if self._owns_focus():
                    row.grab_focus()
            else:
                self._user_select_row(row)
            return

    def set_show_hidden(self, show: bool) -> None:
        """Show or hide dotfiles in this column and reload when it changes.

        A no-op when the value already matches: the host syncs every new
        column, and an unconditional refresh would cancel ``_load_async``.

        Does not write the file-manager preference. The host pushes the
        setting into each column when it wants them to agree.

        Args:
            show: True to list names that start with a dot.

        @tags: #scope/view-preference #scope/file-ops #action/read #action/toggle
            #action/render #scope/widget #complexity/high
        """
        show = bool(show)
        if show == self.show_hidden:
            return
        self.show_hidden = show
        self.refresh()

    def _select_first_real(self) -> bool:
        """Select the first real row without notifying the board.

        Used when stepping into a column: the row should look selected, but
        the selection signal would open yet another column.

        Returns:
            True when a real row was selected. False for an empty folder.
            Also false when the listing is still running: the select is
            queued and the board's enter path retries after the rows exist.

        @tags: #scope/navigation #action/bind #scope/widget #type/helper #complexity/high
        """
        if self._defer_until_loaded(self._select_first_real):
            return False
        for row in self._visible_real_rows():
            self._set_selection([row], notify=False)
            self._anchor_row = row
            return True
        return False

    def _owns_focus(self) -> bool:
        """Return True when the window focus is inside this column.

        Checked before destroying rows. Removing the focused widget clears
        window focus, so the test must happen first.

        @tags: #scope/navigation #action/read #scope/widget #type/helper
        """
        toplevel = self.get_toplevel()
        if not isinstance(toplevel, Gtk.Window):
            return False
        focused = toplevel.get_focus()
        if focused is None:
            return False
        current = focused
        while current is not None:
            if current is self:
                return True
            current = current.get_parent()
        return False

    def _build_header(self) -> None:
        """_build_header.

        @tags: #scope/widget #action/render
        """
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        header.get_style_context().add_class("mc-column-header")

        self.title_label = Gtk.Label(label=_folder_title(self.directory_path))
        self.title_label.get_style_context().add_class("mc-column-title")
        self.title_label.set_halign(Gtk.Align.START)
        self.title_label.set_hexpand(True)
        self.title_label.set_xalign(0)
        self.title_label.set_ellipsize(Pango.EllipsizeMode.END)

        self.count_label = Gtk.Label(label=_item_count_label(0))
        self.count_label.get_style_context().add_class("mc-column-count")
        self.count_label.set_halign(Gtk.Align.END)

        header.pack_start(self.title_label, True, True, 0)
        header.pack_end(self.count_label, False, False, 0)
        self.pack_start(header, False, False, 0)

    def _build_list(self) -> None:
        """_build_list.

        @tags: #scope/widget #action/render #format/int #scope/shared #lifecycle/init
        """
        self.listbox = Gtk.ListBox()
        self.listbox.get_style_context().add_class("mc-list")
        self.listbox.set_selection_mode(Gtk.SelectionMode.MULTIPLE)
        self.listbox.set_activate_on_single_click(False)
        self.listbox.set_vexpand(True)
        self.listbox.connect("selected-rows-changed", self._on_selected_rows_changed)
        self.listbox.connect("row-activated", self._on_row_activated)
        self.listbox.connect("activate-cursor-row", self._on_activate_cursor_row)
        self.listbox.connect("key-press-event", self._on_key_press)
        self.listbox.connect("button-press-event", self._on_button_press)
        self.listbox.connect("button-release-event", self._on_button_release)

        self.list_scroll = Gtk.ScrolledWindow()
        self.list_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.list_scroll.set_vexpand(True)
        self.list_scroll.get_style_context().add_class("mc-scroll")
        self.list_scroll.add(self.listbox)
        # The chip floats over the first rows, directly under the header.
        # It does not take focus: keyboard focus stays on a row. The box
        # paints the column color; a bare label was shading the theme
        # background into a black slab.
        self.search_label = Gtk.Label()
        self.search_label.set_halign(Gtk.Align.START)
        self.search_label.set_valign(Gtk.Align.CENTER)
        self.search_label.set_can_focus(False)
        self.search_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.search_label.set_max_width_chars(24)
        search_icon = Gtk.Image.new_from_icon_name("edit-find-symbolic", Gtk.IconSize.MENU)
        search_icon.set_pixel_size(ROW_ICON_SIZE)
        search_icon.set_valign(Gtk.Align.CENTER)
        search_icon.get_style_context().add_class("mc-column-search-icon")
        self.search_chip = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.search_chip.get_style_context().add_class("mc-column-search")
        self.search_chip.set_halign(Gtk.Align.START)
        self.search_chip.set_valign(Gtk.Align.START)
        self.search_chip.set_can_focus(False)
        self.search_chip.set_no_show_all(True)
        self.search_chip.pack_start(search_icon, False, False, 0)
        self.search_chip.pack_start(self.search_label, False, False, 0)
        self.search_chip.hide()
        self.search_label.hide()
        self._search_im = Gtk.IMContextSimple()
        self._search_im.connect("commit", self._on_search_commit)
        self.listbox.connect("realize", self._on_search_realize)
        self.listbox.connect("unrealize", self._on_search_unrealize)
        self.listbox.set_filter_func(self._filter_row, None)
        overlay = Gtk.Overlay()
        overlay.set_vexpand(True)
        overlay.add(self.list_scroll)
        overlay.add_overlay(self.search_chip)
        # Right-edge drag strip. Gestures live in ``ColumnInputMixin``.
        self.resize_handle = Gtk.EventBox()
        # Needs its own window so the CSS :hover background actually paints.
        self.resize_handle.set_visible_window(True)
        self.resize_handle.set_above_child(True)
        self.resize_handle.set_halign(Gtk.Align.END)
        self.resize_handle.set_valign(Gtk.Align.FILL)
        self.resize_handle.set_size_request(COLUMN_RESIZE_HANDLE_WIDTH, -1)
        self.resize_handle.get_style_context().add_class("mc-column-resize-handle")
        self._bind_resize_handle()
        overlay.add_overlay(self.resize_handle)
        self.pack_start(overlay, True, True, 0)
        attach_drag_and_drop(self)

    def _on_activate_cursor_row(self, listbox: Gtk.ListBox) -> None:
        """Stop Space from activating the row so the key can still bubble.

        ListBox maps Space onto this signal. Returning True from key-press
        would swallow the event; stopping only this emission leaves Return
        and double-click on the normal open path.

        @tags: #scope/widget #scope/navigation #scope/file-ops #action/bind #action/clear #type/helper
        """
        if getattr(self, "_space_passthrough", False):
            listbox.stop_emission_by_name("activate-cursor-row")

    def _name_matches(self, name: str) -> bool:
        """Return whether ``name`` passes the column prefix.

        Matching is ``casefold`` plus ``startswith``, so ``Readme`` matches
        ``rea`` and a character in the middle of the name does not. An empty
        query matches every name. The same test feeds the list filter, the
        selection, and the arrow keys, so a hidden row cannot stay selected.

        @tags: #scope/navigation #action/read #type/helper #scope/widget #side-effect/pure-function
        """
        query = self._search_query.casefold()
        if not query:
            return True
        return name.casefold().startswith(query)

    def _filter_row(self, row: Gtk.ListBoxRow, _user_data=None) -> bool:
        """Show placeholder rows and names that match the prefix.

        @tags: #scope/navigation #scope/widget #action/read #action/render #type/helper
        """
        entry = getattr(row, "file_entry", None)
        if entry is None:
            return True
        return self._name_matches(entry.name)

    def _is_visible_real_row(self, row) -> bool:
        """Return whether ``row`` is a file or folder the search still shows.

        @tags: #scope/navigation #scope/widget #action/read #type/helper
        """
        entry = getattr(row, "file_entry", None)
        if entry is None:
            return False
        return self._name_matches(entry.name)

    def _visible_real_rows(self) -> list:
        """Return real rows that pass the current prefix.

        @tags: #scope/navigation #scope/widget #action/read #type/helper
        """
        return [row for row in self._real_rows() if self._name_matches(row.file_entry.name)]

    def _sync_search_chrome(self) -> None:
        """Show the query chip and the count of rows the user can see.

        The chip stays hidden while the query is empty. The badge then
        counts the directory, not a filter of it. The chip is an overlay, so
        the list reserves the chip's height as top padding. Margin would sit
        outside the list and show the scrolled window's color instead.

        @tags: #scope/navigation #scope/widget #action/render #action/toggle
        """
        self.listbox.invalidate_filter()
        query = self._search_query
        if query:
            self.search_label.set_text(query)
            # no_show_all makes show_all skip the chip and its children.
            # Drop it for this show, then put it back so a later column
            # show_all cannot reveal an empty query.
            self.search_chip.set_no_show_all(False)
            self.search_chip.show_all()
            self.search_chip.set_no_show_all(True)
            _minimum, natural = self.search_chip.get_preferred_height()
            margin = self.search_chip.get_style_context().get_margin(Gtk.StateFlags.NORMAL)
            self._set_search_list_padding(natural + margin.top + margin.bottom)
            self.count_label.set_text(_item_count_label(len(self._visible_real_rows())))
            return
        self.search_chip.hide()
        self.search_label.hide()
        self._set_search_list_padding(0)
        self.count_label.set_text(_item_count_label(len(self._real_rows())))

    def _set_search_list_padding(self, top: int) -> None:
        """Inset the rows by ``top`` pixels, or restore the stylesheet.

        The gap has to be padding on the list. Top margin is outside the
        list's background, so it shows the scrolled window instead of the
        column.

        Args:
            top: Pixels of padding above the first row. Zero removes the
                override and the stylesheet's own padding applies again.

        @tags: #scope/widget #action/render #scope/navigation
        """
        self.listbox.set_margin_top(0)
        context = self.listbox.get_style_context()
        provider = getattr(self, "_search_padding_provider", None)
        if top <= 0:
            if provider is not None:
                context.remove_provider(provider)
                self._search_padding_provider = None
            return
        if provider is None:
            provider = Gtk.CssProvider()
            context.add_provider(provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
            self._search_padding_provider = provider
        provider.load_from_data(f".mc-list {{ padding-top: {int(top)}px; }}".encode("utf-8"))

    def _drop_filtered_selection(self) -> None:
        """Unselect rows the prefix just hid, and tell the board if that changed.

        A folder that disappears must prune the columns to its right. The
        board already does that when the selection becomes empty. Rows that
        still match stay selected, so an open child column stays put.

        @tags: #scope/navigation #action/bind #scope/widget
        """
        current = [
            row
            for row in self.listbox.get_selected_rows()
            if getattr(row, "file_entry", None) is not None
        ]
        kept = [row for row in current if self._name_matches(row.file_entry.name)]
        if [row.file_entry.name for row in kept] == [row.file_entry.name for row in current]:
            return
        self._set_selection(kept, notify=True)

    def _set_search_query(self, query: str) -> None:
        """Replace the prefix and hide rows that no longer match.

        The directory is not read again. Focus follows a visible row when
        this column already has the keyboard, and does not jump the
        selection onto the first remaining name.

        Args:
            query: New prefix. Empty restores the directory.

        @tags: #scope/navigation #action/write #action/bind #action/render #action/clear #scope/widget
        """
        if query == self._search_query:
            return
        had_focus = self._owns_focus()
        self._search_query = query
        self._sync_search_chrome()
        self._drop_filtered_selection()
        if not had_focus:
            return
        # Hiding the focused row clears window focus. A row that is still
        # selected already has the keyboard; grabbing it again makes GTK
        # treat the focus as a new selection and the guard drops it.
        selected = self.listbox.get_selected_row()
        if self._is_visible_real_row(selected):
            if not self._owns_focus():
                selected.grab_focus()
            return
        self.focus_row()

    def _make_row(self, entry: FileEntry) -> Gtk.ListBoxRow:
        """_make_row.

        @tags: #scope/widget #action/render #scope/file-ops #format/int #scope/shared
        """
        row = Gtk.ListBoxRow()
        row.get_style_context().add_class("mc-row")
        row.file_entry = entry
        row.rename_widget = None
        row.set_tooltip_text(entry.name)
        row.get_accessible().set_name(entry.name)

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        if entry.is_dir:
            icon = _directory_row_icon(entry)
        else:
            icon = Gtk.Image.new_from_icon_name(
                entry.icon_name or "text-x-generic-symbolic",
                Gtk.IconSize.MENU,
            )
            icon.set_pixel_size(ROW_ICON_SIZE)
        name = Gtk.Label(label=entry.name)
        # FILL, not START, with no char cap: START pins the allocation to the
        # natural width, so a widened column would never show more of the name.
        name.set_halign(Gtk.Align.FILL)
        name.set_hexpand(True)
        name.set_xalign(0)
        name.set_ellipsize(Pango.EllipsizeMode.END)
        row.name_label = name

        box.pack_start(icon, False, False, 0)
        box.pack_start(name, True, True, 0)
        if entry.is_dir:
            chevron = Gtk.Image.new_from_icon_name("pan-end-symbolic", Gtk.IconSize.MENU)
            chevron.set_pixel_size(ROW_ICON_SIZE)
            chevron.get_style_context().add_class("mc-chevron")
            box.pack_end(chevron, False, False, 0)
        row.add(box)
        return row

    def _make_empty_row(self) -> Gtk.ListBoxRow:
        """_make_empty_row.

        @tags: #scope/widget #action/render
        """
        row = Gtk.ListBoxRow()
        row.set_selectable(False)
        row.set_activatable(False)
        row.file_entry = None
        label = Gtk.Label(label=_("Empty folder"))
        label.get_style_context().add_class("mc-empty")
        label.set_halign(Gtk.Align.CENTER)
        label.set_hexpand(True)
        label.set_margin_top(12)
        label.set_margin_bottom(12)
        row.add(label)
        return row

    def _on_selected_rows_changed(self, _listbox: Gtk.ListBox) -> None:
        """Reject a selection GTK made while focusing, otherwise notify.

        ``row-selected`` does not fire for every row once the list allows
        several. Realizing a column still selects the first row, and that
        is not a click, so the same guard lives on this signal.

        @tags: #scope/navigation #action/bind #scope/widget
        """
        if self._rebuilding or self._dead or self._suppress_select:
            return
        if not self._selection_from_user:
            if self.listbox.get_selected_rows():
                self._suppress_select = True
                try:
                    self.listbox.unselect_all()
                finally:
                    self._suppress_select = False
            return
        self._emit_selection()

    def _user_select_row(self, row: Gtk.ListBoxRow) -> None:
        """Select only ``row`` and keep keyboard focus when we already own it.

        Mouse clicks focus the clicked row themselves. Up/Down and
        ``select_name`` after a reload need the explicit grab so focus does
        not stay on a destroyed or previous row. Multiple mode adds a row
        on ``select_row``, so the previous selection is cleared first.

        @tags: #scope/navigation #action/bind #scope/widget
        """
        self._set_selection([row], notify=True)
        if self._owns_focus():
            row.grab_focus()

    def _set_selection(self, rows, notify: bool) -> None:
        """Replace the selection, then notify once.

        ``select_row`` in multiple mode adds a row. Clearing first is what
        makes a plain arrow collapse to one row. The signal during that
        clear would tell the board the selection is empty and prune the chain.

        Args:
            rows: Rows that should remain selected.
            notify: When true, emit ``on_select`` after the list settles.

        @tags: #scope/navigation #action/bind #scope/widget
        """
        self._suppress_select = True
        try:
            self.listbox.unselect_all()
            for row in rows:
                self.listbox.select_row(row)
        finally:
            self._suppress_select = False
        if notify:
            self._emit_selection()

    def _emit_selection(self) -> None:
        """Tell the board about the selection.

        One real row passes that entry and becomes the shift-anchor.
        Several rows pass None; the board reads ``get_selected_entries``
        and shows the summary instead of opening a folder.

        @tags: #scope/navigation #action/bind #scope/widget
        """
        entries = self.get_selected_entries()
        if len(entries) == 1:
            self._anchor_row = self._row_named(entries[0].name)
            self.on_select(self, entries[0])
            return
        self.on_select(self, None)

    def _real_rows(self) -> list:
        """Return list rows that represent a file or folder.

        @tags: #scope/widget #action/read #type/helper
        """
        return [
            row
            for row in self.listbox.get_children()
            if getattr(row, "file_entry", None) is not None
        ]

    def _row_named(self, name: str):
        """Return the real row called ``name``, or None.

        @tags: #scope/widget #action/read #type/helper
        """
        for row in self._real_rows():
            if row.file_entry.name == name:
                return row
        return None

    def _focused_row(self):
        """Return the focused ``ListBoxRow``, if focus is on one.

        @tags: #scope/navigation #action/read #type/helper
        """
        toplevel = self.get_toplevel()
        if not isinstance(toplevel, Gtk.Window):
            return None
        focused = toplevel.get_focus()
        while focused is not None:
            if isinstance(focused, Gtk.ListBoxRow):
                return focused
            focused = focused.get_parent()
        return None

    def _end_user_selection(self) -> bool:
        """_end_user_selection.

        @tags: #scope/navigation #type/helper
        """
        self._selection_from_user = False
        return False


    def _load_async(self) -> None:
        """Start the first listing and show a loading row until it finishes.

        The rows are not built here. Enumeration happens off the GTK thread, and
        painting waits until the sorted result is in hand so a cancel never
        shows a partial folder the user already left. Sorting completes in the
        worker before ``done`` runs, so chunks always append in final order.

        @tags: #scope/file-ops #action/read #action/render #lifecycle/init #scope/widget #complexity/high #side-effect/filesystem
        """
        self._cancel_load()
        generation = self._load_generation
        self._loading = True
        self._rebuilding = True
        self._clear_list_rows()
        self.listbox.add(self._make_loading_row())
        self.listbox.show_all()
        cancellable = Gio.Cancellable()
        self._load_cancellable = cancellable

        def done(entries: list[FileEntry]) -> None:
            # Generation covers a sync refresh that won the race after the
            # worker had already queued this callback.
            if (
                self._dead
                or generation != self._load_generation
                or cancellable.is_cancelled()
            ):
                return
            self._start_row_chunks(entries)

        list_directory_async(
            self.directory_path,
            self.show_hidden,
            cancellable,
            done,
        )

    def _start_row_chunks(self, entries: list[FileEntry]) -> None:
        """Replace the loading row, then add real rows a slice at a time.

        ``_rebuilding`` stays set across every slice so ``row-selected``
        from the list realizing itself cannot open another column.

        ``entries`` are already in display order. A folder that fits in one
        slice replaces the loading row immediately, so a normal directory
        does not flash it. A larger folder keeps "Loading…" up and builds
        rows on a timeout: the main loop has to poll between slices or the
        frame clock never paints and a key never arrives.

        @tags: #scope/widget #action/render #scope/file-ops #complexity/high #format/int #scope/shared #action/bind #complexity/idle
        """
        if self._dead or not self._loading:
            return
        self._pending_entries = entries
        self._chunk_index = 0
        if not entries:
            self._clear_list_rows()
            self.listbox.add(self._make_empty_row())
            self._finish_load()
            return
        if len(entries) <= ROW_BUILD_CHUNK:
            self._clear_list_rows()
            self._add_row_slice(budget=_ROW_BUILD_BUDGET_S)
            self._pending_entries = []
            self._finish_load()
            return
        # Run at DEFAULT_IDLE (lower priority than GDK input and frame-clock
        # redraws) so the loading row paints first and each slice yields to
        # user input and painting instead of starving the main loop.
        self._load_idle = GLib.idle_add(
            self._add_row_chunk,
            priority=GLib.PRIORITY_DEFAULT_IDLE,
        )

    def _add_row_chunk(self) -> bool:
        """Add the next slice of rows. Returning true keeps the idle source.

        @tags: #scope/widget #action/render #scope/file-ops #lifecycle/destroy #format/int #scope/shared #action/bind #complexity/idle
        """
        if (
            self._dead
            or not self._loading
            or self._load_cancellable is None
            or self._load_cancellable.is_cancelled()
        ):
            self._load_idle = 0
            return False
        if self._chunk_index == 0:
            # The loading row has had a turn to paint. Drop it before the
            # real rows, not in the enumeration callback.
            self._clear_list_rows()
        self._add_row_slice(budget=_ROW_BUILD_BUDGET_S)
        if self._chunk_index < len(self._pending_entries):
            return True
        self._load_idle = 0
        self._pending_entries = []
        self._finish_load()
        return False

    def _add_row_slice(self, budget: Optional[float] = None) -> None:
        """Append up to ``ROW_BUILD_CHUNK`` rows, stopping early when ``budget`` expires.

        @tags: #scope/widget #action/render #scope/file-ops #type/helper #format/int #scope/shared
        """
        entries = self._pending_entries
        limit = min(self._chunk_index + ROW_BUILD_CHUNK, len(entries))
        deadline = (time.perf_counter() + budget) if budget is not None else None
        index = self._chunk_index
        while index < limit:
            row = self._make_row(entries[index])
            self.listbox.add(row)
            row.show_all()
            index += 1
            if deadline is not None and index < limit and time.perf_counter() >= deadline:
                break
        self._chunk_index = index

    def _finish_load(self) -> None:
        """Show the finished list and run calls that were waiting for rows.

        Same tail as ``refresh``: ``show_all`` would reveal a search chip
        that should stay hidden, and focus has to come back if this column
        still owns it. Queued callers run after that, once ``_loading`` is
        clear, so they see the real rows.

        @tags: #scope/widget #action/render #action/bind #scope/navigation #scope/file-ops
        """
        if self._dead:
            return
        self._loading = False
        self._load_cancellable = None
        self._rebuilding = False
        had_focus = self._owns_focus()
        self.listbox.show_all()
        self._sync_search_chrome()
        if had_focus:
            self.focus_row()
        self._flush_after_load()

    def _cancel_load(self) -> None:
        """Drop an in-flight listing and its idle row builder.

        Bumping the generation makes a callback that was already queued
        a no-op, even when the worker finished before ``cancel`` landed.

        @tags: #scope/file-ops #lifecycle/destroy #action/clear #scope/widget
        """
        self._load_generation += 1
        cancellable = self._load_cancellable
        self._load_cancellable = None
        if cancellable is not None:
            cancellable.cancel()
        if self._load_idle:
            GLib.source_remove(self._load_idle)
            self._load_idle = 0
        self._pending_entries = []
        self._loading = False

    def _defer_until_loaded(self, callback: Callable[[], None]) -> bool:
        """Queue ``callback`` while the first listing is still running.

        Args:
            callback: Called once, after the rows exist. Not called if the
                column is destroyed first.

        Returns:
            True when the caller should return. The work was queued.

        @tags: #scope/navigation #action/bind #type/helper #scope/widget
        """
        if not self._loading:
            return False
        self._after_load.append(callback)
        return True

    def _flush_after_load(self) -> None:
        """Run queued selects and focus grabs, now that rows exist.

        @tags: #scope/navigation #action/bind #type/helper #scope/widget
        """
        pending = self._after_load
        self._after_load = []
        for callback in pending:
            if self._dead:
                return
            callback()

    def _clear_list_rows(self) -> None:
        """Remove every row. Caller holds ``_rebuilding`` when that matters.

        @tags: #scope/widget #action/clear #type/helper
        """
        self.listbox.unselect_all()
        for row in list(self.listbox.get_children()):
            self.listbox.remove(row)
            row.destroy()

    def _make_loading_row(self) -> Gtk.ListBoxRow:
        """One non-selectable status row shown until the listing returns.

        Same treatment as the empty-folder placeholder: it is not a file,
        so selection, copy, and trash skip it.

        @tags: #scope/widget #action/render
        """
        row = Gtk.ListBoxRow()
        row.set_selectable(False)
        row.set_activatable(False)
        row.file_entry = None
        label = Gtk.Label(label=_("Loading…"))
        label.get_style_context().add_class("mc-empty")
        label.set_halign(Gtk.Align.CENTER)
        label.set_hexpand(True)
        label.set_margin_top(12)
        label.set_margin_bottom(12)
        row.add(label)
        return row

    def _on_destroy(self, *_args) -> None:
        """Cancel the listing. A late callback must not touch this widget.

        @tags: #scope/widget #lifecycle/destroy
        """
        self._dead = True
        # Drop queued selects before cancel. A callback that still runs
        # belongs to a column the user already left.
        self._after_load.clear()
        self._cancel_load()
        self._stop_directory_monitor()
        if self._context_menu is not None:
            self._context_menu.destroy()
            self._context_menu = None

    def _start_directory_monitor(self) -> None:
        """Watch this directory so a drop Nemo finishes later shows up.

        @tags: #scope/file-ops #lifecycle/init #scope/widget
        """
        self._stop_directory_monitor()
        try:
            monitor = Gio.File.new_for_path(self.directory_path).monitor_directory(
                Gio.FileMonitorFlags.WATCH_MOVES,
                None,
            )
        except GLib.Error as error:
            print(f"[miller] Failed to watch {self.directory_path}: {error}")
            return
        self._monitor = monitor
        self._monitor_changed_id = monitor.connect("changed", self._on_directory_changed)

    def _stop_directory_monitor(self) -> None:
        """Cancel the directory watch and any pending reload.

        @tags: #scope/file-ops #lifecycle/destroy #scope/widget
        """
        if self._monitor_source:
            GLib.source_remove(self._monitor_source)
            self._monitor_source = 0
        monitor = self._monitor
        self._monitor = None
        if monitor is None:
            return
        if self._monitor_changed_id:
            monitor.disconnect(self._monitor_changed_id)
            self._monitor_changed_id = 0
        monitor.cancel()

    def _on_directory_changed(self, _monitor, _file, _other, _event_type) -> None:
        """Debounce a directory event into one reload.

        @tags: #scope/file-ops #action/bind #scope/widget
        """
        if self._dead:
            return
        self._schedule_directory_reload()

    def _schedule_directory_reload(self) -> None:
        """Schedule a selection-preserving reload after the debounce.

        @tags: #scope/file-ops #action/bind #type/helper #format/int #scope/shared #side-effect/filesystem
        """
        if self._dead:
            return
        if self._monitor_source:
            GLib.source_remove(self._monitor_source)
        self._monitor_source = GLib.timeout_add(MONITOR_DEBOUNCE_MS, self._on_monitor_timeout)

    def _on_monitor_timeout(self) -> bool:
        """Run the debounced reload unless a rename entry is open.

        Returns:
            False, so the timeout source is removed.

        @tags: #scope/file-ops #action/read #lifecycle/destroy
        """
        self._monitor_source = 0
        if self._dead:
            return False
        if self._rename_active():
            self._monitor_deferred = True
            return False
        self._reload_keeping_selection()
        return False

    def _reload_keeping_selection(self) -> None:
        """Reload and reselect the same names.

        An unchanged selection does not notify the board. A redundant
        signal would prune the columns to the right. A name that disappeared
        does notify, with whatever is still selected. The reload waits while
        a rename entry is open so it does not destroy that entry.

        @tags: #scope/file-ops #scope/navigation #action/read #action/bind #action/render #scope/widget #side-effect/clipboard #side-effect/filesystem #type/helper
        """
        if self._dead:
            return
        if self._rename_active():
            self._monitor_deferred = True
            return
        previous = [
            row.file_entry.name
            for row in self.listbox.get_selected_rows()
            if getattr(row, "file_entry", None) is not None
        ]
        anchor_entry = getattr(self._anchor_row, "file_entry", None)
        anchor_name = anchor_entry.name if anchor_entry is not None else None
        pending = self._pending_paste_name
        self.refresh()
        # ``_pending_paste_name`` is set when paste ran before rows matched
        # disk. Prefer that basename on this reload instead of restoring the
        # pre-paste selection.
        if pending:
            row = self._row_named(pending)
            if row is not None and self._name_matches(pending):
                self._pending_paste_name = None
                self.select_name(pending)
                return
        wanted = set(previous)
        rows = [
            row
            for row in self._visible_real_rows()
            if row.file_entry.name in wanted
        ]
        self._set_selection(rows, notify=False)
        anchor_row = self._row_named(anchor_name) if anchor_name else None
        if anchor_row is not None and not self._name_matches(anchor_name):
            anchor_row = None
        self._anchor_row = anchor_row
        if self._anchor_row is None and rows:
            self._anchor_row = rows[0]
        current = {entry.name for entry in self.get_selected_entries()}
        if current != wanted:
            self._emit_selection()
        if self._owns_focus():
            self.focus_row()
