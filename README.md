# Miller Columns for Nemo

A sleek Nemo extension bringing Miller columns to your active window, packed with instant file previews, in-column search, and top-tier responsiveness.

The view runs in-process through GTK 3 and nemo-python.

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/Q2O42A6NTE)

![Miller columns in Nemo: a chain of folders and a preview of the selected file](preview.png)

## Install

### Recommended: APT repository (automatic updates)

Install `nemo-miller-columns` once via APT to receive future updates automatically alongside your regular system updates (with `apt` or Linux Mint's Update Manager) — no GitHub account, cloning, or re-running an installer needed.

Supported distributions: **Linux Mint, Ubuntu, Debian, and LMDE**.

> **Already installed with `install.sh`?**
> Run `./install.sh --uninstall` first so no user-level copy in `~/.local/share/nemo-python/extensions` shadows the system package.

This one-time setup downloads the repository's public signing key to `/etc/apt/keyrings/nemo-miller-columns.gpg` and writes the APT source entry to `/etc/apt/sources.list.d/nemo-miller-columns.list`. Only this one-time setup and package install or upgrade steps use `sudo`.

1. Add the signing key and APT source:

```bash
sudo install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://theoarena.github.io/nemo-miller-columns/apt/KEY.gpg | sudo tee /etc/apt/keyrings/nemo-miller-columns.gpg > /dev/null
sudo chmod 0644 /etc/apt/keyrings/nemo-miller-columns.gpg
echo "deb [arch=all signed-by=/etc/apt/keyrings/nemo-miller-columns.gpg] https://theoarena.github.io/nemo-miller-columns/apt stable main" | sudo tee /etc/apt/sources.list.d/nemo-miller-columns.list > /dev/null
```

2. Install `nemo-miller-columns`:

```bash
sudo apt update
sudo apt install nemo-miller-columns
```

Poppler and GStreamer preview packages are installed automatically as recommended dependencies. If recommended packages are omitted, PDF and media previews fall back cleanly to their themed icon.

3. Restart Nemo (`nemo -q`, or close and reopen Nemo, or log out and back in), then turn on Miller Columns using the toolbar button or `Ctrl+4`.

#### Verify repository & signing key

- **Repository URL:** `https://theoarena.github.io/nemo-miller-columns/apt`
- **Public key URL:** `https://theoarena.github.io/nemo-miller-columns/apt/KEY.gpg`
- **Signing identity:** `nemo-miller-columns APT`
- **Expected fingerprint:** `CCF8F3B02FE493774FCC0AC2EFCA3D0A659555B0`

Verify the downloaded key fingerprint locally:

```bash
gpg --show-keys --with-fingerprint /etc/apt/keyrings/nemo-miller-columns.gpg
```

### Manual fallback: install.sh (manual updates)

Intended for development or distributions outside Linux Mint, Ubuntu, Debian, and LMDE. Manual installs do **not** auto-update; to update later, download the latest release and re-run `./install.sh`.

You can install by double-clicking `install.sh` in Nemo (choose **Run** or **Run in Terminal**) or from a terminal:

```bash
./install.sh
```

The installer opens a terminal if needed, checks and installs missing system dependencies (Nemo, `nemo-python`, and GTK 3 introspection packages), copies `nemo_miller_columns.py`, `miller/`, and `translations/` into `~/.local/share/nemo-python/extensions`, and restarts Nemo so the extension loads.

Once installed, you can safely delete the downloaded folder.

## Updates

- **APT installs:** updates arrive automatically with your regular system updates (`sudo apt update && sudo apt upgrade`, or through Linux Mint's Update Manager).
- **Manual (`install.sh`) installs:** download the latest release and re-run `./install.sh`.

## Uninstall

### APT package

```bash
sudo apt remove nemo-miller-columns
```

Existing folder preferences and Nemo settings stay in place.

Optionally remove the repository entry and signing key as well:

```bash
sudo rm -f /etc/apt/sources.list.d/nemo-miller-columns.list /etc/apt/keyrings/nemo-miller-columns.gpg
```

### Manual (`install.sh`) install

```bash
./install.sh --uninstall
```

This removes the installed extension files from `~/.local/share/nemo-python/extensions`. Settings already stored by Nemo stay in place.

## Troubleshooting

- **Old manual copy shadowing the package:** run `./install.sh --uninstall` and restart Nemo so the system package in `/usr/share/nemo-python/extensions` takes effect.
- **Extension not visible after install:** restart Nemo with `nemo -q` (or close and reopen it, or log out and back in).
- **Unsupported distribution:** APT packages target Linux Mint, Ubuntu, Debian, and LMDE; on other distros (Fedora, Arch, openSUSE), use `./install.sh`.
- **Missing PDF or media previews:** if recommended packages were skipped (for example with `--no-install-recommends`), install `gir1.2-poppler-0.18 gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 gstreamer1.0-plugins-good gstreamer1.0-gtk3` (and optionally `gstreamer1.0-plugins-bad gstreamer1.0-libav` for extra codecs).

## Features

### Turn the view on

Use the toolbar button or press Ctrl+4.

![Column headers with the New Folder and Sort buttons](column-actions-preview.png)

### New folder from a column

Use the New Folder button in a column header to create a subfolder directly inside that column.

![New Folder button in a column header creating a subfolder with inline rename](new-folder-preview.png)

### Sort per folder

Use the Sort button in a column header to sort that column by name, modification date, size, or type, in ascending or descending order. Each folder remembers its own sort choice independently from other folders.

![Sort popover on a column header with Modified and Descending selected](sort-per-folder-preview.png)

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

APT installs Poppler and GStreamer preview packages automatically as recommended dependencies, and `install.sh` installs them optionally; if they are missing, PDF and media files fall back to their themed icon.

### Folder preference

Each folder can remember this view. The extension follows Nemo's
`ignore-view-metadata` and `inherit-folder-viewer` preferences in
`org.nemo.preferences`. When view metadata is ignored, the toolbar choice
applies to the window and is not written onto the folder.

### Language

The interface default language is English. Portuguese (`pt`) and Italian (`it`) translation catalogs are included, and new languages can be added in [`translations/`](translations/).

## Changelog

Current release: **1.1.0**. See [CHANGELOG.md](CHANGELOG.md) for release history and details on recent updates.

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/Q2O42A6NTE)
