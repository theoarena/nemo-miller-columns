"""Lazy probes for optional preview libraries.

Poppler and GStreamer are not part of the core install. Importing either
typelib at startup would make the whole extension fail on a machine that
only has GTK. Each probe runs once, on first use, and the pane keeps the
icon when the answer is false.

The GStreamer check requires ``gtksink``. Audio and video share that
answer: a playback stack that cannot embed a video widget is not worth a
second code path.
"""

from __future__ import annotations

import gi

_poppler: bool | None = None
_gst: bool | None = None


def has_poppler() -> bool:
    """Return whether Poppler 0.18 can be imported.

    The typelib name is ``Poppler`` 0.18 on Debian, Fedora, Arch, and
    openSUSE. A missing install raises ``ValueError`` or ``ImportError``;
    both mean the preview should stay on the icon.

    @tags: #scope/file-ops #action/read #type/helper #side-effect/pure-function
    """
    global _poppler
    if _poppler is not None:
        return _poppler
    try:
        gi.require_version("Poppler", "0.18")
        from gi.repository import Poppler  # noqa: F401
    except (ValueError, ImportError):
        _poppler = False
    else:
        _poppler = True
    return _poppler


def has_gst_playback() -> bool:
    """Return whether GStreamer can build a ``gtksink`` element.

    ``ElementFactory.find`` needs ``Gst.init``. A missing typelib or a
    missing gtk plugin both report false so the pane does not offer a
    Play button it cannot honor.

    @tags: #scope/file-ops #action/read #type/helper #complexity/high
    """
    global _gst
    if _gst is not None:
        return _gst
    try:
        gi.require_version("Gst", "1.0")
        from gi.repository import Gst
        if not Gst.is_initialized():
            Gst.init(None)
        _gst = Gst.ElementFactory.find("gtksink") is not None
    except Exception:
        # A missing typelib, a failed Gst.init, or a missing factory are
        # the same answer for the pane: do not offer Play.
        _gst = False
    return _gst


def reset_cache() -> None:
    """Forget probe results so the next call looks again.

    Tests flip availability without restarting the process.

    @tags: #scope/file-ops #action/clear #type/helper
    """
    global _poppler, _gst
    _poppler = None
    _gst = None
