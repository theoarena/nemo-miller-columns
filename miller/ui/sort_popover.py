"""Sort-order popover anchored to a column header's Sort button.

Uses ``Gtk.ModelButton`` radio rows so clicking an option updates the column
live while keeping the popover open for further changes (such as flipping
criterion and direction together).

@tags: #scope/widget #scope/view-preference #action/render #type/widget
"""

from __future__ import annotations

from typing import Callable

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, Gtk

from miller.i18n import _

# Criterion and direction IDs paired with their untranslated msgids.
# @tags: #type/constant #scope/widget #scope/view-preference
SORT_CRITERION_LABELS: tuple[tuple[str, str], ...] = (
    ("name", "Name"),
    ("modified", "Modified"),
    ("size", "Size"),
    ("type", "Type"),
)

# @tags: #type/constant #scope/widget #scope/view-preference
SORT_DIRECTION_LABELS: tuple[tuple[str, str], ...] = (
    ("asc", "Ascending"),
    ("desc", "Descending"),
)

_CRITERION_LABEL_MAP = dict(SORT_CRITERION_LABELS)
_DIRECTION_LABEL_MAP = dict(SORT_DIRECTION_LABELS)


def sort_tooltip(criterion: str, direction: str) -> str:
    """Return the localized tooltip/accessible label for the Sort button.

    @tags: #scope/widget #action/render #type/helper #side-effect/pure-function
    """
    crit_label = _CRITERION_LABEL_MAP.get(criterion, "Name")
    dir_label = _DIRECTION_LABEL_MAP.get(direction, "Ascending")
    return _("Sort: %s, %s") % (_(crit_label), _(dir_label).lower())


def sort_icon_name(direction: str) -> str:
    """Return the symbolic sort icon matching ``direction``.

    @tags: #scope/widget #action/render #type/helper #side-effect/pure-function
    """
    if direction == "desc":
        return "view-sort-descending-symbolic"
    return "view-sort-ascending-symbolic"


class SortPopover(Gtk.Popover):
    """Per-column sort popover with radio criterion and direction groups.

    Attributes:
        criterion_buttons: Map of criterion id -> ``Gtk.ModelButton``.
        direction_buttons: Map of direction id -> ``Gtk.ModelButton``.
        option_buttons: All six radio buttons in vertical keyboard order.

    @tags: #scope/widget #scope/view-preference #type/widget #action/bind
    """

    def __init__(
        self,
        relative_to: Gtk.Widget,
        criterion: str,
        direction: str,
        on_choose: Callable[[str, str], None],
    ) -> None:
        """Build the radio sections and wire keyboard navigation.

        @tags: #lifecycle/init #scope/widget #action/bind #action/render
        """
        super().__init__()
        self.set_relative_to(relative_to)
        self.set_constrain_to(Gtk.PopoverConstraint.WINDOW)
        self.set_position(Gtk.PositionType.BOTTOM)
        self.get_style_context().add_class("mc-sort-popover")

        self._criterion = criterion if criterion in _CRITERION_LABEL_MAP else "name"
        self._direction = direction if direction in _DIRECTION_LABEL_MAP else "asc"
        self._on_choose = on_choose
        self._syncing = False

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.criterion_buttons: dict[str, Gtk.ModelButton] = {}
        self.direction_buttons: dict[str, Gtk.ModelButton] = {}
        self.option_buttons: list[Gtk.ModelButton] = []

        self._criterion_heading = self._make_section_label(_("Sort by"))
        box.pack_start(self._criterion_heading, False, False, 0)
        for key, msgid in SORT_CRITERION_LABELS:
            button = self._make_option_button(_(msgid))
            button.connect("clicked", self._on_criterion_clicked, key)
            self.criterion_buttons[key] = button
            self.option_buttons.append(button)
            box.pack_start(button, False, False, 0)

        box.pack_start(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL), False, False, 2)

        self._direction_heading = self._make_section_label(_("Direction"))
        box.pack_start(self._direction_heading, False, False, 0)
        for key, msgid in SORT_DIRECTION_LABELS:
            button = self._make_option_button(_(msgid))
            button.connect("clicked", self._on_direction_clicked, key)
            self.direction_buttons[key] = button
            self.option_buttons.append(button)
            box.pack_start(button, False, False, 0)

        box.show_all()
        self.add(box)
        self.connect("key-press-event", self._on_key_press)
        self.sync(self._criterion, self._direction)

    def _make_section_label(self, text: str) -> Gtk.Label:
        """Create a muted left-aligned section heading label.

        @tags: #scope/widget #action/render #type/helper
        """
        label = Gtk.Label(label=text)
        label.get_style_context().add_class("mc-sort-section-label")
        label.set_halign(Gtk.Align.START)
        label.set_xalign(0)
        label.get_accessible().set_name(text)
        return label

    def _make_option_button(self, text: str) -> Gtk.ModelButton:
        """Create a left-aligned radio ``Gtk.ModelButton``.

        @tags: #scope/widget #action/render #type/helper
        """
        button = Gtk.ModelButton()
        button.set_property("role", Gtk.ButtonRole.RADIO)
        button.set_property("centered", False)
        button.set_property("text", text)
        button.get_style_context().add_class("mc-sort-option")
        button.get_accessible().set_name(text)
        return button

    def sync(self, criterion: str, direction: str) -> None:
        """Sync radio states and translated labels with current sort state.

        @tags: #scope/widget #action/render #scope/view-preference
        """
        self._criterion = criterion if criterion in _CRITERION_LABEL_MAP else "name"
        self._direction = direction if direction in _DIRECTION_LABEL_MAP else "asc"
        self._syncing = True
        try:
            sort_by_text = _("Sort by")
            self._criterion_heading.set_text(sort_by_text)
            self._criterion_heading.get_accessible().set_name(sort_by_text)
            for key, msgid in SORT_CRITERION_LABELS:
                label = _(msgid)
                button = self.criterion_buttons[key]
                button.set_property("text", label)
                button.get_accessible().set_name(label)
                button.set_property("active", key == self._criterion)

            direction_text = _("Direction")
            self._direction_heading.set_text(direction_text)
            self._direction_heading.get_accessible().set_name(direction_text)
            for key, msgid in SORT_DIRECTION_LABELS:
                label = _(msgid)
                button = self.direction_buttons[key]
                button.set_property("text", label)
                button.get_accessible().set_name(label)
                button.set_property("active", key == self._direction)
        finally:
            self._syncing = False

    def focus_active(self) -> None:
        """Place keyboard focus on the active criterion option.

        @tags: #scope/navigation #scope/widget #action/bind
        """
        button = self.criterion_buttons.get(self._criterion)
        if button is not None:
            button.grab_focus()

    def dismiss(self) -> None:
        """Close the popover safely without raising on destroyed anchors.

        @tags: #scope/widget #lifecycle/destroy #action/clear
        """
        target = self.get_relative_to()
        if isinstance(target, Gtk.ToggleButton) and target.get_active():
            target.set_active(False)
        if self.get_visible():
            self.popdown()
            self.hide()

    def _on_criterion_clicked(self, _button: Gtk.ModelButton, key: str) -> None:
        """Apply a criterion click while keeping the popover open.

        @tags: #scope/widget #scope/view-preference #action/bind
        """
        if self._syncing:
            return
        self._on_choose(key, self._direction)

    def _on_direction_clicked(self, _button: Gtk.ModelButton, key: str) -> None:
        """Apply a direction click while keeping the popover open.

        @tags: #scope/widget #scope/view-preference #action/bind
        """
        if self._syncing:
            return
        self._on_choose(self._criterion, key)

    def _focused_option_index(self) -> int:
        """Return the index of the currently focused option, or ``-1``.

        @tags: #scope/navigation #action/read #type/helper
        """
        toplevel = self.get_toplevel()
        focused = toplevel.get_focus() if isinstance(toplevel, Gtk.Window) else None
        for index, button in enumerate(self.option_buttons):
            if button is focused or button.has_focus():
                return index
        return -1

    def _on_key_press(self, _widget: Gtk.Widget, event: Gdk.EventKey) -> bool:
        """Handle Up/Down/Home/End cycling and Escape dismissal.

        @tags: #scope/navigation #scope/widget #action/bind
        """
        keyval = event.keyval
        if keyval in (Gdk.KEY_Up, Gdk.KEY_KP_Up):
            index = self._focused_option_index()
            target = (index - 1) % len(self.option_buttons) if index >= 0 else len(self.option_buttons) - 1
            self.option_buttons[target].grab_focus()
            return True
        if keyval in (Gdk.KEY_Down, Gdk.KEY_KP_Down):
            index = self._focused_option_index()
            target = (index + 1) % len(self.option_buttons) if index >= 0 else 0
            self.option_buttons[target].grab_focus()
            return True
        if keyval in (Gdk.KEY_Home, Gdk.KEY_KP_Home):
            self.option_buttons[0].grab_focus()
            return True
        if keyval in (Gdk.KEY_End, Gdk.KEY_KP_End):
            self.option_buttons[-1].grab_focus()
            return True
        if keyval == Gdk.KEY_Escape:
            target = self.get_relative_to()
            self.dismiss()
            if target is not None:
                target.grab_focus()
            return True
        return False
