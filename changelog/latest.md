## [latest]

### Added
- Media player preloads paused on select (Nemo thumbnail poster or first frame, seekable timeline, circular play/pause). PDF pages paint a white paper fill so they stay readable on dark themes; render failures log `[miller]` (`fd112fe91d9ba036a0ce7dd4c9477ad3da67cf68`).
- Rich preview for Markdown, PDF (Poppler, first page, prev/next), and audio/video (GStreamer, Play starts the pipeline). Text, Markdown, and PDF load off the UI thread; a missing library keeps the icon (`fd112fe91d9ba036a0ce7dd4c9477ad3da67cf68`).
- Background menu: New Document from XDG Templates, Open in Terminal, and Open as Root. Optional preview packages in `install.sh` are non-fatal (`fd112fe91d9ba036a0ce7dd4c9477ad3da67cf68`).
- `KEYBOARD_PREVIEW_DELAY_MS` in `miller.config` debounces single-file preview after keyboard Up/Down (`bfcfcd92fc32a4e8e642239e69fe683913e3290a`).
- Unified preview loading state (`Loading…` spinner) across image, text, Markdown, PDF, video (when no cached thumbnail exists), and audio (`099f53e90bfc127a6f0319bb8fe9323256e0a8ac`).
- `72px` bottom padding on `.mc-list` creating a clickable empty area at the end of each column; left-clicking it clears the selection and focuses the column (`099f53e90bfc127a6f0319bb8fe9323256e0a8ac`).

### Changed
- Non-destructive Miller navigation and two-mode viewport scrolling: `Left`, climbing above root, revisiting an already-open folder, and `set_root_path` on an existing ancestor preserve deeper columns and any mounted preview (reusing identical trailing file previews without rebuilding and preserving multi-selection summaries). Horizontal scrolling is one-shot—revealing the focused column minimally inside the chain and scrolling to the right end only for new content or returning `Right` to a trailing preview/summary—while window resizes preserve the current scroll offset (`bf78be1d4047052269affb341c10c8aae2b01676`).
- Inline rename (`F2` and context-menu "Rename…") claims plain `F2` before Nemo window accelerators, keeps keyboard focus on the inline `Gtk.Entry` across menu popdown and `location-changed` echoes, pre-selects only the filename stem on files with extensions, and styles `.mc-rename-entry` without borders, drop-shadows, or outlines (`73fb010c69d50026653ce067dfbe007611b209d6`).
- Up/Down onto a file waits `KEYBOARD_PREVIEW_DELAY_MS` before the preview is built; clicks, multi-select, Right, and Enter stay immediate (`bfcfcd92fc32a4e8e642239e69fe683913e3290a`).
- Timing and layout knobs live in `miller.config` (`NAVIGATE_DELAY_MS`, `KEYBOARD_DIR_DELAY_MS`, `KEYBOARD_PREVIEW_DELAY_MS`, `MONITOR_DEBOUNCE_MS`, row-build chunk/interval, column and preview sizes, icon sizes). Call sites import those public names; CSS tokens stay in `miller.theme`, view prefs in `miller.preference`. Contract tests lock the values (`58ea83bbc8cfc70f1eae3cccb840b578b24b7afa`, `bfcfcd92fc32a4e8e642239e69fe683913e3290a`).

### Fixed
- Embedded video preview (`gtksink`) no longer opens a separate `"Gtk+ Cairo renderer"` window; `playback.pause()` now waits until the widget is inside a `Gtk.Window` (`099f53e90bfc127a6f0319bb8fe9323256e0a8ac`).
- PDF, image, text, and Markdown previews no longer stall in Nemo's embedded Python GIL: removed `threading.Thread` in favor of GIO async reads, `GdkPixbuf.new_from_stream_at_scale_async`, and an isolated `miller/pdf_worker.py` `Gio.Subprocess` (`099f53e90bfc127a6f0319bb8fe9323256e0a8ac`).
