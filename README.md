# Miller Columns for Nemo

A sleek Nemo extension bringing Miller columns to your active window, packed with instant file previews, in-column search, and top-tier responsiveness.

The view runs in-process through GTK 3 and nemo-python.

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/Q2O42A6NTE)

![Miller columns in Nemo: a chain of folders and a preview of the selected file](preview.png)

## Install

You can install by double-clicking `install.sh` in Nemo (choose **Run** or **Run in Terminal**) or from a terminal:

```bash
./install.sh
```

The installer opens a terminal if needed, checks and installs missing system dependencies (Nemo, `nemo-python`, and GTK 3 introspection packages), copies `nemo_miller_columns.py`, `miller/`, and `translations/` into `~/.local/share/nemo-python/extensions`, and restarts Nemo so the extension loads.

Once installed, you can safely delete the downloaded folder.

## Uninstall

```bash
./install.sh --uninstall
```

This removes the installed extension files from `~/.local/share/nemo-python/extensions`. Settings already stored by Nemo stay in place.

## Features

### Turn the view on

Use the toolbar button or press Ctrl+4.

### Search

Type in a column to filter files and folders. Matching ignores case.

![Miller columns in Nemo: a chain of folders and a preview of the selected file](search-preview.png)

### File previews

Selecting a file shows its metadata and a preview:

- **Images:** scaled thumbnail preview.
- **Text and source files:** readable text snippet.
- **Markdown:** formatted document preview.
- **PDF:** rendered page preview with previous/next navigation (uses Poppler).
- **Audio and video:** paused media player with a seek bar and play/pause control (uses GStreamer with `gtksink`).

`install.sh` installs the Poppler and GStreamer packages optionally; if they are missing, PDF and media files fall back to their themed icon.

### Folder preference

Each folder can remember this view. The extension follows Nemo's
`ignore-view-metadata` and `inherit-folder-viewer` preferences in
`org.nemo.preferences`. When view metadata is ignored, the toolbar choice
applies to the window and is not written onto the folder.

### Language

The interface default language is English.
New languages can be added in [`translations/`](translations/).

## Changelog

See [CHANGELOG.md](CHANGELOG.md) for release history and details on recent updates.

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/Q2O42A6NTE)