"""Horizontal Miller board: a chain of columns plus a file preview.

The board is an event box so Nemo can drop it into a view slot. Inside it,
a scrolled window reports a 100px minimum in both axes. Nemo's geometry
negotiation would otherwise refuse to shrink the window below the sum of
the column widths. The natural size still follows the columns.

Selecting a directory appends one column and points the active path at
that child, so the host path bar follows the folder that just opened.
The new column lists itself off the GTK thread. Up/Down onto a directory
opens that column on the next main-loop turn, so a folder that is still
building rows is destroyed before another slice runs. A click, a
file, and Right/Enter do not wait. Destroying a column cancels its
listing, which is how another click or a further Up/Down abandons a
folder that has not finished loading. Moving Left, climbing to a parent,
or returning along an already-open folder keeps deeper columns and any
mounted preview intact so the user can inspect ancestors without losing
context; only branching to a different item, selecting nothing, or
selecting several rows drops the columns to the right and points the
active path at the column that holds the selection.
``focused_index`` is the directory Nemo was asked to show. The accent
stays on the column the user is acting in, and keyboard focus follows
the accent. Horizontal scrolling is one-shot per navigation: moving within
the open chain reveals the focused column minimally, opening new content
scrolls to the right end, and window resizes keep the current scroll offset.

Same-window folder changes are the host's job via ``on_active_path_changed``.
This module does not call ``open_in_same_window`` and does not start a
file-manager process: doing either from a selection handler re-enters Nemo.
"""

from __future__ import annotations

import os
from typing import Callable, Optional

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk

from miller.config import (
    BOARD_MIN_SIZE,
    COLUMN_RIGHT_MARGIN,
    KEYBOARD_DIR_DELAY_MS,
    KEYBOARD_PREVIEW_DELAY_MS,
)
import miller.data as data
from miller.data import FileEntry
from miller.theme import bind_accent_ink, install_theme
from miller.ui.column import MillerColumn
from miller.ui.preview import PreviewPane


def _right_margin_width(columns_width: int, viewport_width: int, preview_open: bool) -> int:
    """Return trailing right-margin width in pixels after the last column.

    Returns 0 when a preview is mounted or there are no columns, clamps to
    remaining viewport space when the margin alone would overflow horizontally,
    and otherwise returns ``COLUMN_RIGHT_MARGIN``.

    @tags: #scope/widget #action/render #type/helper #format/int #side-effect/pure-function
    """
    if preview_open or columns_width <= 0:
        return 0
    if viewport_width <= 0:
        return COLUMN_RIGHT_MARGIN
    if columns_width <= viewport_width < columns_width + COLUMN_RIGHT_MARGIN:
        return max(0, viewport_width - columns_width)
    return COLUMN_RIGHT_MARGIN


class _RightMargin(Gtk.Box):
    """Trailing breathing spacer whose minimum width drops to 0 while columns fit.

    Reporting ``(0, COLUMN_RIGHT_MARGIN)`` lets GTK 3 compress the gap to
    remaining viewport slack in a single layout pass without forcing a
    horizontal scrollbar; flipping the minimum to ``COLUMN_RIGHT_MARGIN`` on
    overflow preserves the full trailing gap at the end of horizontal scroll.

    @tags: #scope/widget #type/widget #action/render
    """

    def __init__(self) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.get_style_context().add_class("mc-column-right-margin")
        self.set_can_focus(False)
        self.set_hexpand(False)
        self.set_vexpand(True)
        self.set_valign(Gtk.Align.FILL)
        self.set_no_show_all(True)
        self._min_width = 0

    def set_overflow(self, overflow: bool) -> None:
        """Toggle whether the spacer insists on its full minimum width.

        @tags: #scope/widget #action/render #type/helper
        """
        new_min = COLUMN_RIGHT_MARGIN if overflow else 0
        if new_min != self._min_width:
            self._min_width = new_min
            self.queue_resize_no_redraw()

    def do_get_preferred_width(self):
        return (self._min_width, COLUMN_RIGHT_MARGIN)

    def do_get_preferred_width_for_height(self, _height):
        return (self._min_width, COLUMN_RIGHT_MARGIN)


class FlexScrolledWindow(Gtk.ScrolledWindow):
    """Scrolled window whose minimum size stays small enough for Nemo.

    Vertical scrolling is disabled on the board (columns scroll themselves),
    which would otherwise publish the child's full width as the minimum.
    Reporting 100px lets the user shrink the window; the columns scroll
    horizontally inside this widget.

    @tags: #scope/widget #type/widget #scope/slot-lifecycle
    """

    def __init__(self) -> None:
        super().__init__()
        self.on_pre_allocate: Optional[Callable[[int], None]] = None

    def do_size_allocate(self, allocation) -> None:
        if self.on_pre_allocate is not None:
            self.on_pre_allocate(allocation.width)
        Gtk.ScrolledWindow.do_size_allocate(self, allocation)

    def do_get_preferred_width(self):
        """do_get_preferred_width.

        @tags: #scope/widget #type/widget #scope/slot-lifecycle #format/int #action/render #scope/shared #type/helper
        """
        _minimum, natural = Gtk.ScrolledWindow.do_get_preferred_width(self)
        return (BOARD_MIN_SIZE, max(BOARD_MIN_SIZE, natural))

    def do_get_preferred_height(self):
        """do_get_preferred_height.

        @tags: #scope/widget #type/widget #scope/slot-lifecycle #format/int #action/render #scope/shared #type/helper
        """
        _minimum, natural = Gtk.ScrolledWindow.do_get_preferred_height(self)
        return (BOARD_MIN_SIZE, max(BOARD_MIN_SIZE, natural))

    def do_get_preferred_width_for_height(self, height):
        """do_get_preferred_width_for_height.

        @tags: #scope/widget #type/widget #scope/slot-lifecycle #format/int #action/render #scope/shared #type/helper
        """
        _minimum, natural = Gtk.ScrolledWindow.do_get_preferred_width_for_height(self, height)
        return (BOARD_MIN_SIZE, max(BOARD_MIN_SIZE, natural))

    def do_get_preferred_height_for_width(self, width):
        """do_get_preferred_height_for_width.

        @tags: #scope/widget #type/widget #scope/slot-lifecycle #format/int #action/render #scope/shared #type/helper
        """
        _minimum, natural = Gtk.ScrolledWindow.do_get_preferred_height_for_width(self, width)
        return (BOARD_MIN_SIZE, max(BOARD_MIN_SIZE, natural))


class MillerColumnsView(Gtk.EventBox):
    """The column chain and the preview, left to right.

    ``columns`` is the live chain. ``focused_index`` is the directory Nemo
    was asked to show. A click moves it: a folder points at the opened
    column, and a file points at the column that holds the selection.
    The accent is the column the user is acting in, and a click leaves
    it there. The preview is not a column; it is packed at the end of
    the strip only while a file is selected.

    Attributes:
        columns: Live ``MillerColumn`` chain, left to right.
        preview_pane: File summary. Unparented until a file is selected.
        focused_index: Index of the directory Nemo was asked to show.
        target_window: Host window, stored for the extension. Unused for
            navigation so a column change cannot re-enter Nemo.
        show_hidden: Dotfile visibility passed to every new column.

    @tags: #scope/widget #type/widget #scope/navigation #scope/view-preference
    """

    def __init__(
        self,
        initial_path: str,
        target_window: Optional[Gtk.Window] = None,
        on_active_path_changed: Optional[Callable[[str], None]] = None,
        show_hidden: bool = False,
        ) -> None:
        """Wire scroller, preview slot, and the initial column chain.

        ``show_hidden`` is applied when each column is built so the host
        can sync Nemo's preference without a refresh that cancels the
        first async listing.

        @tags: #lifecycle/init #scope/widget #scope/navigation #scope/view-preference
            #action/bind #side-effect/gsettings
        """
        super().__init__()
        self.get_style_context().add_class("mc-root")
        self.set_hexpand(True)
        self.set_vexpand(True)
        install_theme()
        bind_accent_ink(self)

        self.target_window = target_window
        self.on_active_path_changed = on_active_path_changed
        self.show_hidden = bool(show_hidden)
        self.columns: list[MillerColumn] = []
        self.focused_index = 0
        self._suspend_chain = False
        self._select_timer = 0
        self._pending: Optional[tuple[MillerColumn, Optional[FileEntry]]] = None
        self._scroll_source = 0
        self._scrolling = False
        self._pending_scroll: Optional[str] = None
        self._pending_scroll_wait_layout = False
        # True while a column handle is dragged: the strip keeps its scroll
        # offset instead of jumping.
        self._resizing_column = False
        self._hscroll_changed_id = 0
        self._columns_alloc_id = 0
        self._notified_path: Optional[str] = None
        self._dead = False
        self._current_column: Optional[MillerColumn] = None

        self._right_margin = _RightMargin()

        self.preview_pane = PreviewPane()
        self._preview_scroll = Gtk.ScrolledWindow()
        self._preview_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._preview_scroll.set_vexpand(True)
        self._preview_scroll.set_hexpand(True)
        self._preview_scroll.set_halign(Gtk.Align.FILL)
        self._preview_scroll.get_style_context().add_class("mc-scroll")
        self._preview_scroll.add(self.preview_pane)

        self.scroller = FlexScrolledWindow()
        self.scroller.on_pre_allocate = self._update_right_margin_overflow
        self.scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self.scroller.set_hexpand(True)
        self.scroller.set_vexpand(True)
        self.scroller.set_halign(Gtk.Align.FILL)
        self.scroller.set_valign(Gtk.Align.FILL)
        self.scroller.get_style_context().add_class("mc-scroll")

        self.columns_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        self.columns_box.set_hexpand(True)
        self.columns_box.set_vexpand(True)
        self.scroller.add(self.columns_box)
        self.add(self.scroller)
        # Only apply a pending navigation scroll when layout settles; window
        # resizes without a queued scroll leave the viewport where it is.
        hadjustment = self.scroller.get_hadjustment()
        if hadjustment is not None:
            self._hscroll_changed_id = hadjustment.connect("changed", self._on_hscroll_changed)
        # Connect after Gtk.Box allocates its children so child allocations are
        # up to date even when total width stays within page_size and
        # hadjustment::changed does not emit.
        self._columns_alloc_id = self.columns_box.connect_after(
            "size-allocate", self._on_columns_size_allocate
        )

        self.connect("destroy", self._on_destroy)
        self._append_column(os.path.abspath(os.path.expanduser(initial_path)))
        self.focused_index = 0
        self._mark_current_column(self.columns[0])
        self._notify_active_path()
        self.focus_active_column()
        self._queue_scroll("end", wait_layout=True)

    def set_root_path(self, path: str) -> None:
        """Focus ``path`` if it is already a column, otherwise start over.

        An existing column keeps the entire open chain and any mounted preview
        intact and minimally reveals that column. A path that is not in the
        chain replaces the chain with one new root column. The active-path
        callback runs only when the focused directory changes.

        Args:
            path: Directory to focus. Normalized with ``os.path.abspath``.

        @tags: #scope/navigation #action/bind #scope/widget
        """
        path = os.path.abspath(os.path.expanduser(path))
        self._cancel_pending()
        for index, column in enumerate(self.columns):
            if column.directory_path != path:
                continue
            self.focused_index = index
            self._mark_current_column(self.columns[self.focused_index])
            self.focus_active_column()
            self._queue_scroll("focus")
            self._notify_active_path()
            return

        self._clear_columns()
        self._unparent_preview()
        self._append_column(path)
        self.focused_index = 0
        self._mark_current_column(self.columns[0])
        self.focus_active_column()
        self._queue_scroll("end", wait_layout=True)
        self._notify_active_path()

    def get_active_path(self) -> str:
        """Return the focused column's directory."""
        return self.columns[self.focused_index].directory_path

    def focus_active_column(self) -> None:
        """Grab keyboard focus on a row in the column the user is acting in.

        That is the accent column. ``focused_index`` is the directory Nemo
        was asked to show, and a click does move it. Restoring focus from
        ``focused_index`` after a tab switch handed Up/Down to the root
        column, which pruned the chain. Tab restore has to keep using the
        accent. When an inline rename entry is open in any column, focus
        stays on that column's rename entry.

        ``Gtk.ListBox`` does not take focus. The column focuses its selected
        row, or the first real row, or the empty placeholder.

        @tags: #scope/navigation #action/bind #scope/widget
        """
        for item in self.columns:
            if item._rename_active():
                item.focus_row()
                return
        column = self._current_column
        if column not in self.columns:
            if self.focused_index < 0 or self.focused_index >= len(self.columns):
                return
            column = self.columns[self.focused_index]
        column.focus_row()

    def flush_selection(self) -> None:
        """Apply a keyboard folder open or file preview that is still waiting.

        Up/Down onto a directory waits ``KEYBOARD_DIR_DELAY_MS`` so keys
        already queued collapse into one folder. Up/Down onto a file waits
        ``KEYBOARD_PREVIEW_DELAY_MS`` before the preview is built. Clicks,
        multi-select, and Right/Enter apply in the select handler, so this
        is a no-op unless that wait is still pending. Tests call it to open
        the last folder or show the last file preview without sleeping.

        @tags: #scope/navigation #action/bind #scope/widget #action/read #action/navigate #format/int #scope/shared
        """
        pending = self._pending
        self._cancel_pending()
        if pending is None:
            return
        self._apply_selection(pending[0], pending[1])

    def _scroll_to_end(self) -> None:
        """Keep the right edge of the strip in view.

        The chain grows to the right and the preview lives there. Anchoring
        on the focused column left the newest column clipped after a resize.
        Does nothing until the view is realized: the adjustment is not
        meaningful before the first allocate.

        @tags: #scope/widget #action/render
        """
        if (
            self._dead
            or self._scrolling
            or self._resizing_column
            or not self.get_realized()
        ):
            return
        adjustment = self.scroller.get_hadjustment()
        if adjustment is None:
            return
        lower = adjustment.get_lower()
        value = adjustment.get_upper() - adjustment.get_page_size()
        if value < lower:
            value = lower
        self._scrolling = True
        try:
            adjustment.set_value(value)
        finally:
            self._scrolling = False

    def _scroll_column_into_view(self, column: MillerColumn) -> None:
        """Scroll horizontally only as far as needed to keep ``column`` visible.

        Columns already 100% inside the viewport leave the scroll offset
        unchanged. Off-left (or wider-than-viewport) columns align to the left
        edge; off-right columns align to the right edge.

        @tags: #scope/widget #action/render
        """
        if (
            self._dead
            or self._scrolling
            or self._resizing_column
            or not self.get_realized()
            or column not in self.columns
        ):
            return
        adjustment = self.scroller.get_hadjustment()
        if adjustment is None:
            return
        alloc = column.get_allocation()
        coords = column.translate_coordinates(self.columns_box, 0, 0) if alloc.width > 1 else None
        if coords is not None:
            col_left = float(coords[0])
            col_right = col_left + float(alloc.width)
        else:
            # Before first allocation, sum fixed column widths (columns_box has spacing=0).
            idx = self.columns.index(column)
            col_left = float(sum(c.get_column_width() for c in self.columns[:idx]))
            col_right = col_left + float(column.get_column_width())

        lower = adjustment.get_lower()
        upper = adjustment.get_upper()
        page = adjustment.get_page_size()
        max_val = max(lower, upper - page)
        view_left = adjustment.get_value()
        view_right = view_left + page
        if col_left >= view_left and col_right <= view_right:
            return
        if col_left < view_left or (col_right - col_left) >= page:
            target = col_left
        else:
            target = col_right - page
        target = max(lower, min(max_val, target))
        self._scrolling = True
        try:
            adjustment.set_value(target)
        finally:
            self._scrolling = False

    def _on_hscroll_changed(self, _adjustment: Gtk.Adjustment) -> None:
        """Apply a pending navigation scroll when adjustment bounds update.

        Returns immediately when no scroll is pending so window resizes never
        pull the viewport away from the user's current offset.

        @tags: #scope/widget #action/bind #action/render
        """
        if self._pending_scroll is None:
            return
        self._apply_pending_scroll(consume=True)

    def _on_columns_size_allocate(self, _widget: Gtk.Widget, _allocation) -> None:
        """Consume layout-waiting scrolls when ``columns_box`` finishes layout.

        Adding a widget while total width stays within ``page_size`` does not
        change ``hadjustment`` bounds; consuming here prevents a stale scroll
        from firing on a later window resize.

        @tags: #scope/widget #action/bind #action/render
        """
        if self._pending_scroll is not None and self._pending_scroll_wait_layout:
            self._apply_pending_scroll(consume=True)

    def _update_right_margin_overflow(self, viewport_width: int) -> None:
        """Tell ``_right_margin`` whether columns alone overflow the viewport.

        Runs before ``Gtk.ScrolledWindow.do_size_allocate`` so preferred width
        negotiation settles exact-fit and partial-slack cases in one pass.

        @tags: #scope/widget #action/render #type/helper
        """
        if self._dead or self._right_margin.get_parent() is not self.columns_box:
            return
        columns_width = sum(col.get_column_width() for col in self.columns)
        self._right_margin.set_overflow(viewport_width > 1 and columns_width > viewport_width)

    def _sync_right_margin(self) -> None:
        """Maintain ``mc-column-last`` and the trailing ``_right_margin`` spacer.

        @tags: #scope/widget #action/render #type/helper
        """
        if self._dead:
            return
        preview_open = self._preview_scroll.get_parent() is self.columns_box
        last_column = self.columns[-1] if (self.columns and not preview_open) else None
        for column in self.columns:
            style = column.get_style_context()
            if column is last_column:
                if not style.has_class("mc-column-last"):
                    style.add_class("mc-column-last")
            elif style.has_class("mc-column-last"):
                style.remove_class("mc-column-last")

        if preview_open or not self.columns:
            parent = self._right_margin.get_parent()
            if parent is not None:
                parent.remove(self._right_margin)
            if self._right_margin.get_visible():
                self._right_margin.hide()
            return

        if self._right_margin.get_parent() is None:
            self.columns_box.pack_start(self._right_margin, False, False, 0)
        children = self.columns_box.get_children()
        if children and children[-1] is not self._right_margin:
            self.columns_box.reorder_child(self._right_margin, -1)
        if not self._right_margin.get_visible():
            self._right_margin.show()
        self._update_right_margin_overflow(self.scroller.get_allocated_width())

    def _on_column_select(self, column: MillerColumn, entry: Optional[FileEntry]) -> None:
        """Apply a click now, and wait for a keyboard move onto a row.

        Up/Down shares this callback with clicks. A folder reached by arrow
        waits ``KEYBOARD_DIR_DELAY_MS`` so a column that is still building
        rows is destroyed before another slice runs. A file reached by
        arrow waits ``KEYBOARD_PREVIEW_DELAY_MS`` before the preview is
        built. The row highlight is already on the column; only the chain
        to the right waits. A click, Shift+extend, ``select_name``, Right,
        or Enter cancels that wait and updates the chain in this call.

        @tags: #scope/navigation #action/bind #scope/widget #action/read #complexity/high #format/int #scope/shared
        """
        # Auto-select while stepping into a column must not schedule a chain
        # update. The flag is only set around that select.
        if self._suspend_chain or self._dead or getattr(column, "_dead", False):
            return
        # Read before ``_move_selection`` clears the flag. This callback runs
        # inside that try, and a later statement must not depend on it.
        keyboard = bool(getattr(column, "_keyboard_select", False))
        # The accent follows the row immediately. Only keyboard Up/Down
        # delays the listing or preview.
        self._mark_current_column(column)
        if keyboard and entry is not None:
            self._pending = (column, entry)
            if self._select_timer:
                GLib.source_remove(self._select_timer)
            self._select_timer = GLib.timeout_add(
                KEYBOARD_DIR_DELAY_MS if entry.is_dir else KEYBOARD_PREVIEW_DELAY_MS,
                self._on_select_timeout,
            )
            return
        self._cancel_pending()
        self._apply_selection(column, entry)

    def _on_select_timeout(self) -> bool:
        """_on_select_timeout.

        @tags: #scope/navigation #action/bind #lifecycle/destroy
        """
        pending = self._pending
        self._select_timer = 0
        self._pending = None
        if pending is not None and not self._dead:
            self._apply_selection(pending[0], pending[1])
        return False

    def _apply_selection(self, column: MillerColumn, entry: Optional[FileEntry]) -> None:
        """Open, preview, or preserve the chain to the right of ``column``.

        ``focused_index`` follows the directory Nemo should show: the child
        when a folder opens, otherwise ``column`` itself. Re-selecting an
        already-open folder or an already-previewed file keeps the deeper
        chain and preview intact without rebuilding; selecting anything else
        prunes deeper columns, updates the strip, and scrolls to the right end.

        A path already reported is ignored by ``_notify_active_path``, so
        choosing the folder that is already open does not ask the host again.

        @tags: #scope/navigation #scope/widget #scope/file-ops #action/bind #action/navigate #action/render #action/clear #type/helper
        """
        if column not in self.columns or getattr(column, "_dead", False):
            return
        index = self.columns.index(column)
        # More than one row is a summary, not a folder to open. The column
        # reports None for that case; the entries are still on the column.
        entries = column.get_selected_entries()
        active_index = index
        if len(entries) > 1:
            self._prune_from(index + 1)
            self._unparent_preview()
            self._show_selection_summary(entries)
            self._queue_scroll("end", wait_layout=True)
        elif entry is not None and entry.is_dir:
            target = os.path.abspath(entry.path)
            # Re-selecting the folder that is already open preserves any deeper
            # columns and preview instead of tearing down or stacking columns.
            if (
                index + 1 < len(self.columns)
                and self.columns[index + 1].directory_path == target
            ):
                self._queue_scroll("focus")
            else:
                self._prune_from(index + 1)
                self._unparent_preview()
                self._append_column(target)
            active_index = index + 1
        elif entry is not None and self._is_trailing_file_preview(index, entry):
            # Already-previewed file at the end of the chain: keep preview intact.
            self._queue_scroll("end")
        else:
            self._prune_from(index + 1)
            self._unparent_preview()
            if entry is not None:
                self._show_preview(entry.path)
                self._queue_scroll("end", wait_layout=True)
            else:
                self._queue_scroll("end")
        # Set this after the prune. ``_prune_from`` falls back to the old
        # index when the accent column is gone, and a new index here would
        # paint the accent on the opened column.
        self.focused_index = active_index
        self._notify_active_path()

    def _is_trailing_file_preview(self, index: int, entry: FileEntry) -> bool:
        """Return True when ``entry`` is already previewed at the end of ``columns``."""
        return (
            index == len(self.columns) - 1
            and self._preview_scroll.get_parent() is self.columns_box
            and self.preview_pane._path == os.path.abspath(entry.path)
        )

    def _on_nav_right(self, column: MillerColumn, entry: FileEntry) -> None:
        """Enter a folder column from the keyboard (Right or Enter).

        The first child row is highlighted without notifying the board so a
        folder does not open its own children until the user asks. A file does
        run ``_apply_selection`` so the preview follows that selection at once.
        An empty folder stays visible and keyboard focus stays on the parent
        row, because there is no row to enter. The active path still follows
        the opened column: ``_apply_selection`` already reported it.

        When the child is still on its first async listing, the steps that need
        real rows run from ``_after_load`` instead of here. Otherwise
        ``_select_first_real`` would see only the loading row and behave like
        an empty folder.

        @tags: #scope/navigation #scope/widget #scope/file-ops #action/bind #action/navigate #action/render #action/clear #type/helper
        """
        if entry is None or not entry.is_dir or column not in self.columns:
            return
        self._cancel_pending()
        self._apply_selection(column, entry)
        if column not in self.columns:
            return
        child_index = self.columns.index(column) + 1
        if child_index >= len(self.columns):
            return
        child = self.columns[child_index]
        # The child may still be listing. Running the select now would see
        # the loading row, treat the folder as empty, and leave focus here.
        if child._loading:
            child._after_load.append(lambda child=child: self._finish_nav_right(child))
            return
        self._finish_nav_right(child)

    def _finish_nav_right(self, child: MillerColumn) -> None:
        """Focus ``child`` and preserve or open its selection once loaded.

        Runs at once when the listing is already done, or from the child's
        load queue. Destroy clears that queue; the guard covers a callback
        that started before the column died.

        Auto-select uses ``_suspend_chain`` around ``_select_first_real``
        because that path emits ``on_select``; leaving the flag clear would
        let ``_on_column_select`` treat the keyboard-driven highlight like a
        user choice and append another column.

        @tags: #scope/navigation #action/bind #action/navigate #scope/widget #type/helper #complexity/high
        """
        if self._dead or child._dead or child not in self.columns:
            return
        # Check get_selected_entries() rather than get_selected() so a
        # preserved multi-selection in child is not replaced by _select_first_real.
        if not child.get_selected_entries():
            self._suspend_chain = True
            try:
                entered = child._select_first_real()
            finally:
                self._suspend_chain = False
            if not entered:
                return
        selected = child.get_selected()
        child_index = self.columns.index(child)
        preview_mounted = self._preview_scroll.get_parent() is self.columns_box
        scroll_end = False
        if selected is not None and not selected.is_dir:
            if not self._is_trailing_file_preview(child_index, selected):
                self._apply_selection(child, selected)
            scroll_end = True
        elif child_index == len(self.columns) - 1 and preview_mounted:
            # Returning Right to the trailing column with a preserved summary
            # reveals both the column and its preview.
            scroll_end = True
        self.focused_index = child_index
        self._mark_current_column(child)
        self._notify_active_path()
        self.focus_active_column()
        self._queue_scroll("end" if scroll_end else "focus")

    def _on_nav_left(self, column: MillerColumn) -> None:
        """Move focus to the parent column without pruning explored columns or preview.

        @tags: #scope/navigation #action/bind #scope/widget
        """
        if column not in self.columns:
            return
        self._cancel_pending()
        index = self.columns.index(column)
        if index == 0:
            self._climb_to_parent(column)
            return
        self.focused_index = index - 1
        self._mark_current_column(self.columns[self.focused_index])
        self._notify_active_path()
        self.focus_active_column()
        self._queue_scroll("focus")

    def _climb_to_parent(self, column: MillerColumn) -> None:
        """Insert the parent directory at index 0 while preserving the open chain.

        ``select_name`` fires ``on_select``; ``_replay_suspended_select`` raises
        ``_suspend_chain`` so that highlight does not open the child again.
        When the parent is still listing, the same deferred path runs from
        ``_after_load``; otherwise the suspend window would be missed and the
        child column would re-append.

        @tags: #scope/navigation #action/render #scope/widget
        """
        parent_path = os.path.dirname(column.directory_path)
        # The filesystem root's parent is itself, and a missing parent cannot
        # be listed. Both have to fail the climb or we would loop on "/".
        if parent_path == column.directory_path or not os.path.isdir(parent_path):
            return
        previous_name = os.path.basename(column.directory_path)
        parent_column = self._make_column(parent_path)
        if previous_name.startswith("."):
            parent_column.set_show_hidden(True)
        self.columns.insert(0, parent_column)
        self.columns_box.pack_start(parent_column, False, False, 0)
        self.columns_box.reorder_child(parent_column, 0)
        parent_column.show_all()
        self._sync_right_margin()
        # The select notifies the board. If it is deferred until the listing
        # finishes, the suspend flag has to be raised again then or the
        # highlight opens the folder we just climbed out of.
        if parent_column._loading:
            parent_column._after_load.append(
                lambda column=parent_column, name=previous_name: self._replay_suspended_select(
                    column, name
                )
            )
        else:
            self._replay_suspended_select(parent_column, previous_name)
        self.focused_index = 0
        self._mark_current_column(self.columns[0])
        self._notify_active_path()
        self.focus_active_column()
        self._queue_scroll("focus", wait_layout=True)

    def _replay_suspended_select(self, column: MillerColumn, name: str) -> None:
        """Select ``name`` without letting that selection open another column.

        Climbing highlights the folder we just left. The select signal would
        otherwise append that same folder again.

        @tags: #scope/navigation #action/bind #scope/widget #type/helper #complexity/high
        """
        if self._dead or column._dead or column not in self.columns:
            return
        self._suspend_chain = True
        try:
            column.select_name(name)
        finally:
            self._suspend_chain = False

    def _make_column(self, path: str) -> MillerColumn:
        """Build one column that inherits the board's show-hidden flag.

        @tags: #scope/widget #scope/view-preference #action/render #lifecycle/init
        """
        column = MillerColumn(
            path,
            on_select=self._on_column_select,
            on_activate_dir=self._on_nav_right,
            on_nav_left=self._on_nav_left,
            on_nav_right=self._on_nav_right,
            show_hidden=self.show_hidden,
        )
        column.set_column_width(data.resolve_column_width(column.directory_path))
        column.on_resize_state = self._on_resize_state
        column.on_width_changed = self._on_column_width_changed
        column.on_sort_changed = self._on_column_sort_changed
        return column

    def _on_column_sort_changed(
        self, column: MillerColumn, criterion: str, direction: str
    ) -> None:
        """Persist a column sort change and mirror it to same-folder columns.

        @tags: #scope/widget #scope/view-preference #action/write #side-effect/filesystem
        """
        ignore_metadata, _inherit = data._preference_flags(None, None)
        if not ignore_metadata:
            data.set_column_sort(column.directory_path, criterion, direction)
        for other in self.columns:
            if other is column or other.directory_path != column.directory_path:
                continue
            other.set_sort(criterion, direction, notify=False)

    def _on_resize_state(self, active: bool) -> None:
        """Freeze or release the horizontal auto-scroll around a drag.

        @tags: #scope/widget #action/bind #type/helper
        """
        self._resizing_column = bool(active)

    def _on_column_width_changed(self, column: MillerColumn, width: Optional[int]) -> None:
        """Persist a finished resize and mirror it to same-folder columns.

        ``None`` resets: the saved entry is cleared and the width returns to
        the default. Nothing is written when Nemo is set to ignore folder
        metadata.

        @tags: #scope/widget #scope/view-preference #action/write #side-effect/filesystem #format/int
        """
        ignore_metadata, _inherit = data._preference_flags(None, None)
        if not ignore_metadata:
            data.set_column_width(column.directory_path, width)
        for other in self.columns:
            if other is column or other.directory_path != column.directory_path:
                continue
            if width is None:
                other.reset_column_width()
            else:
                other.set_column_width(width)
        self._sync_right_margin()

    def _append_column(self, path: str) -> MillerColumn:
        """Create and append a column for ``path``, scheduling an end scroll.

        @tags: #scope/navigation #action/render #scope/widget
        """
        column = self._make_column(path)
        self.columns.append(column)
        self.columns_box.pack_start(column, False, False, 0)
        column.show_all()
        self._sync_right_margin()
        self._queue_scroll("end", wait_layout=True)
        return column

    def _prune_from(self, index: int) -> None:
        """_prune_from.

        @tags: #scope/navigation #lifecycle/destroy #scope/widget
        """
        while len(self.columns) > index:
            column = self.columns.pop()
            parent = column.get_parent()
            if parent is not None:
                parent.remove(column)
            column.destroy()
        self._fallback_current_column()
        self._sync_right_margin()

    def _mark_current_column(self, column: MillerColumn) -> None:
        """Paint the accent on ``column`` and clear it everywhere else.

        Breadcrumb columns keep a neutral selection. Exactly one column,
        the one the user is acting in, takes the theme accent.

        @tags: #scope/widget #action/render #scope/navigation
        """
        self._current_column = column
        for item in self.columns:
            style = item.get_style_context()
            if item is column:
                style.add_class("mc-column-current")
            elif style.has_class("mc-column-current"):
                style.remove_class("mc-column-current")

    def _fallback_current_column(self) -> None:
        """Move the accent to the focused column when the marked one is gone.

        @tags: #scope/navigation #action/render #scope/widget
        """
        current = self._current_column
        if current is not None and current in self.columns:
            return
        if 0 <= self.focused_index < len(self.columns):
            self._mark_current_column(self.columns[self.focused_index])
            return
        self._current_column = None

    def _clear_columns(self) -> None:
        """_clear_columns.

        @tags: #scope/navigation #lifecycle/destroy #scope/widget
        """
        self._prune_from(0)

    def _unparent_preview(self) -> None:
        """_unparent_preview.

        @tags: #scope/file-ops #action/clear #scope/widget
        """
        self.preview_pane.update_file(None)
        parent = self._preview_scroll.get_parent()
        if parent is not None:
            parent.remove(self._preview_scroll)
        self._sync_right_margin()

    def _show_preview(self, path: str) -> None:
        """_show_preview.

        @tags: #scope/file-ops #scope/widget #action/render
        """
        if self._preview_scroll.get_parent() is None:
            self.columns_box.pack_start(self._preview_scroll, True, True, 0)
        self.preview_pane.update_file(path)
        self._preview_scroll.show_all()
        self._sync_right_margin()

    def _show_selection_summary(self, entries) -> None:
        """Show the multi-selection summary in the preview slot.

        Args:
            entries: Selected entries from the column.

        @tags: #scope/file-ops #scope/widget #action/render
        """
        if self._preview_scroll.get_parent() is None:
            self.columns_box.pack_start(self._preview_scroll, True, True, 0)
        self.preview_pane.update_selection(entries)
        self._preview_scroll.show_all()
        self._sync_right_margin()

    def _notify_active_path(self) -> None:
        """_notify_active_path.

        @tags: #scope/navigation #action/navigate
        """
        if not self.columns:
            return
        path = self.get_active_path()
        if path == self._notified_path:
            return
        self._notified_path = path
        if self.on_active_path_changed is not None:
            self.on_active_path_changed(path)

    def _cancel_pending(self) -> None:
        """_cancel_pending.

        @tags: #scope/navigation #lifecycle/destroy
        """
        if self._select_timer:
            GLib.source_remove(self._select_timer)
            self._select_timer = 0
        self._pending = None

    def _has_unallocated_children(self) -> bool:
        """Return True while any column or mounted preview awaits allocation."""
        if not self.get_realized():
            return True
        for column in self.columns:
            if column.get_allocation().width <= 1:
                return True
        if (
            self._preview_scroll.get_parent() is self.columns_box
            and self._preview_scroll.get_allocation().width <= 1
        ):
            return True
        return False

    def _apply_pending_scroll(self, consume: bool = True) -> None:
        """Execute the queued scroll mode and optionally clear pending state.

        @tags: #scope/widget #action/render
        """
        mode = self._pending_scroll
        if mode is None:
            return
        if (
            self._dead
            or self._scrolling
            or self._resizing_column
            or not self.get_realized()
        ):
            return
        if consume:
            self._pending_scroll = None
            self._pending_scroll_wait_layout = False
        if mode == "end":
            self._scroll_to_end()
        elif mode == "focus":
            target = self._current_column
            if target not in self.columns:
                if 0 <= self.focused_index < len(self.columns):
                    target = self.columns[self.focused_index]
                else:
                    target = None
            if target is not None:
                self._scroll_column_into_view(target)

    def _queue_scroll(self, mode: str = "end", wait_layout: bool = False) -> None:
        """Schedule a one-shot viewport scroll (``"end"`` or ``"focus"``).

        Args:
            mode: ``"end"`` to reveal the right end of the strip, or ``"focus"``
                to reveal the active column with minimal scrolling.
            wait_layout: True when following a widget add/insert/mount so the
                scroll waits for allocation before clearing pending state.

        @tags: #scope/widget #action/bind
        """
        if self._dead:
            return
        self._pending_scroll = mode
        if wait_layout:
            self._pending_scroll_wait_layout = True
        if not self._scroll_source:
            self._scroll_source = GLib.idle_add(self._on_scroll_idle)

    def _on_scroll_idle(self) -> bool:
        """Apply a queued scroll on idle once layout has settled.

        @tags: #scope/widget #action/render #lifecycle/destroy
        """
        self._scroll_source = 0
        if self._pending_scroll is None:
            return False
        if self._pending_scroll_wait_layout and self._has_unallocated_children():
            self._apply_pending_scroll(consume=False)
            return False
        self._apply_pending_scroll(consume=True)
        return False

    def _on_destroy(self, *_args) -> None:
        """Disconnect scroll/resize hooks and cancel pending idle callbacks.

        @tags: #scope/widget #lifecycle/destroy
        """
        self._dead = True
        self._cancel_pending()
        self._pending_scroll = None
        self._pending_scroll_wait_layout = False
        if self._hscroll_changed_id:
            hadjustment = self.scroller.get_hadjustment()
            if hadjustment is not None:
                hadjustment.disconnect(self._hscroll_changed_id)
            self._hscroll_changed_id = 0
        if self._columns_alloc_id:
            self.columns_box.disconnect(self._columns_alloc_id)
            self._columns_alloc_id = 0
        if self._scroll_source:
            GLib.source_remove(self._scroll_source)
            self._scroll_source = 0
