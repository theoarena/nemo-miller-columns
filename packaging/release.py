#!/usr/bin/env python3
"""Release tooling for Miller Columns for Nemo (.deb and signed APT repo).

Single stdlib-only CLI used by maintainers and GitHub Actions to validate
release versions, extract release notes, build the Debian package, and
generate/verify the signed GitHub Pages APT repository.

Why AST parsing for ``__version__``: ``miller/__init__.py`` imports runtime
modules that may expect GI/GTK libraries. Reading the version via ``ast.parse``
lets ``check-version`` run in minimal CI environments without ``python3-gi``.

Why explicit ``chmod`` before ``dpkg-deb``: hosts with ``umask 0000`` create
``0777`` directories, which ``dpkg-deb`` rejects as insecure permissions.
"""

from __future__ import annotations

import argparse
import ast
import gzip
import hashlib
import html
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import uuid
from pathlib import Path, PurePosixPath

REPO_ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = REPO_ROOT / "miller" / "__init__.py"
CHANGELOG_FILE = REPO_ROOT / "CHANGELOG.md"
CHANGELOG_DIR = REPO_ROOT / "changelog"
LICENSE_FILE = REPO_ROOT / "LICENSE"
EXTENSION_ENTRY = REPO_ROOT / "nemo_miller_columns.py"
MILLER_SRC_DIR = REPO_ROOT / "miller"
TRANSLATIONS_DIR = REPO_ROOT / "translations"

PACKAGE_NAME = "nemo-miller-columns"
ARCHITECTURE = "all"
SECTION = "utils"
PRIORITY = "optional"
DEPENDS = (
    "nemo, nemo-python, gir1.2-nemo-3.0, python3, python3-gi, "
    "python3-gi-cairo, gir1.2-gtk-3.0"
)
RECOMMENDS = (
    "gir1.2-poppler-0.18, gir1.2-gstreamer-1.0, gir1.2-gst-plugins-base-1.0, "
    "gstreamer1.0-plugins-good, gstreamer1.0-gtk3"
)
SUGGESTS = "gstreamer1.0-plugins-bad, gstreamer1.0-libav"
DESCRIPTION = (
    "Miller Columns view for Nemo file manager\n"
    " Adds a macOS Finder-style cascading column view to Nemo with side-by-side\n"
    " instant previews (images, text, Markdown, PDF, audio, and video) and\n"
    " type-to-filter in-column search.\n"
    " .\n"
    " When optional preview libraries (Poppler or GStreamer) are not installed,\n"
    " the preview pane falls back to the file icon and metadata automatically."
)

INSTALL_PREFIX = Path("usr/share/nemo-miller-columns")
EXT_SYMLINK_PATH = Path("usr/share/nemo-python/extensions/nemo_miller_columns.py")
EXT_SYMLINK_TARGET = "../../nemo-miller-columns/nemo_miller_columns.py"
COPYRIGHT_PATH = Path("usr/share/doc/nemo-miller-columns/copyright")

POOL_REL_DIR = Path("pool/main/n/nemo-miller-columns")
DIST_REL_DIR = Path("dists/stable")
BINARY_ALL_REL_DIR = Path("dists/stable/main/binary-all")

SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
# Debian policy version characters; ".." is rejected separately to block path tricks.
DEBIAN_VERSION_RE = re.compile(r"^[0-9][A-Za-z0-9.+:~-]*$")
LATEST_HEADING_RE = re.compile(r"^## \[Latest\]", re.MULTILINE | re.IGNORECASE)
NEXT_SECTION_RE = re.compile(r"^(?:## \[|---\s*$)")
PRIVATE_KEY_MARKER = b"PRIVATE KEY-----"
HASH_CHUNK_SIZE = 65536

POSTINST_SCRIPT = """#!/bin/sh
set -e

if [ "$1" = "configure" ] && command -v py3compile >/dev/null 2>&1; then
    py3compile /usr/share/nemo-miller-columns || true
fi

exit 0
"""

PRERM_SCRIPT = """#!/bin/sh
set -e

case "$1" in
    remove|upgrade|deconfigure)
        if command -v py3clean >/dev/null 2>&1; then
            py3clean /usr/share/nemo-miller-columns || true
        fi
        find -P /usr/share/nemo-miller-columns -depth -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
        rm -f /usr/share/nemo-python/extensions/__pycache__/nemo_miller_columns.*.pyc 2>/dev/null || true
        ;;
esac

exit 0
"""


class ReleaseError(RuntimeError):
    """Raised when validation, packaging, signing, or verification fails."""


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    input_bytes: bytes | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run an external command without a shell and raise ``ReleaseError`` on failure.

    Args:
        cmd: Argument vector passed directly to ``subprocess.run``.
        cwd: Optional working directory.
        input_bytes: Optional stdin payload (used for GPG passphrase FD 0).
        env: Optional environment mapping; defaults to current env with ``LC_ALL=C``.

    Returns:
        Completed process capturing stdout and stderr as bytes.

    Raises:
        ReleaseError: If the binary is missing or exits non-zero.
    """
    child_env = dict(os.environ if env is None else env)
    child_env["LC_ALL"] = "C"
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            env=child_env,
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as exc:
        raise ReleaseError(f"Failed to execute {cmd[0]}: {exc}") from exc

    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        if not detail:
            detail = proc.stdout.decode("utf-8", errors="replace").strip()
        raise ReleaseError(f"Command failed ({cmd[0]} exit {proc.returncode}): {detail}")
    return proc


def _validate_semver(version: str) -> str:
    """Validate strict ``X.Y.Z`` SemVer release version."""
    if not SEMVER_RE.fullmatch(version):
        raise ReleaseError(
            f"Invalid release version {version!r}: expected strict SemVer X.Y.Z"
        )
    return version


def _validate_debian_version(version: str) -> str:
    """Validate a Debian-safe version string rejecting whitespace, control chars, and traversal."""
    if (
        not version
        or ".." in version
        or not DEBIAN_VERSION_RE.fullmatch(version)
    ):
        raise ReleaseError(f"Invalid Debian version string: {version!r}")
    return version


def _validate_maintainer(maintainer: str) -> str:
    """Validate the Debian ``Maintainer`` field to prevent control-file header injection."""
    if (
        not maintainer
        or maintainer != maintainer.strip()
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in maintainer)
    ):
        raise ReleaseError("Invalid maintainer string: must be single-line printable text")
    return maintainer


def _validate_https_url(url: str, label: str) -> str:
    """Validate and normalize a safe HTTPS URL without credentials or query/fragment."""
    stripped = url.strip().rstrip("/")
    parsed = urllib.parse.urlsplit(stripped)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not re.fullmatch(r"[A-Za-z0-9._~:/%-]+", stripped)
    ):
        raise ReleaseError(f"Invalid {label} {url!r}: expected a safe https:// URL")
    return stripped


def _clean_env(name: str) -> str:
    """Return a stripped environment value, treating empty values as unset."""
    return os.environ.get(name, "").strip()


def _github_context() -> tuple[str, str, str] | None:
    """Return ``(owner, repo_slug, server_url)`` from standard GitHub Actions env, if set."""
    repo_slug = _clean_env("GITHUB_REPOSITORY")
    if not repo_slug:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo_slug):
        raise ReleaseError(f"Invalid GITHUB_REPOSITORY value: {repo_slug!r}")
    default_owner = repo_slug.split("/", 1)[0]
    owner = _clean_env("GITHUB_REPOSITORY_OWNER") or default_owner
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner):
        raise ReleaseError(f"Invalid GITHUB_REPOSITORY_OWNER value: {owner!r}")
    server_url = _validate_https_url(
        _clean_env("GITHUB_SERVER_URL") or "https://github.com",
        "GITHUB_SERVER_URL",
    )
    return owner, repo_slug, server_url


def _resolve_maintainer(maintainer: str | None) -> str:
    """Resolve the Debian Maintainer field from CLI, env, or GitHub Actions context."""
    if maintainer is not None:
        return _validate_maintainer(maintainer)
    env_value = _clean_env("RELEASE_MAINTAINER")
    if env_value:
        return _validate_maintainer(env_value)
    context = _github_context()
    if context is None:
        raise ReleaseError(
            "Cannot determine package maintainer: pass --maintainer, set "
            "RELEASE_MAINTAINER, or provide standard GitHub Actions context "
            "(GITHUB_REPOSITORY)"
        )
    owner = context[0]
    return _validate_maintainer(f"{owner} <{owner}@users.noreply.github.com>")


def _resolve_homepage(homepage: str | None) -> str:
    """Resolve the project homepage from CLI, env, or GitHub Actions context."""
    if homepage is not None:
        return _validate_https_url(homepage, "homepage")
    env_value = _clean_env("RELEASE_HOMEPAGE")
    if env_value:
        return _validate_https_url(env_value, "RELEASE_HOMEPAGE")
    context = _github_context()
    if context is None:
        raise ReleaseError(
            "Cannot determine homepage: pass --homepage, set RELEASE_HOMEPAGE, "
            "or provide standard GitHub Actions context "
            "(GITHUB_REPOSITORY, GITHUB_SERVER_URL)"
        )
    _, repo_slug, server_url = context
    return _validate_https_url(f"{server_url}/{repo_slug}", "homepage")


def _resolve_repo_url(repo_url: str | None) -> str:
    """Resolve the published APT repository URL from CLI, env, or GitHub Actions context."""
    if repo_url is not None:
        return _validate_https_url(repo_url, "--repo-url")
    env_value = _clean_env("RELEASE_REPO_URL")
    if env_value:
        return _validate_https_url(env_value, "RELEASE_REPO_URL")
    context = _github_context()
    if context is None:
        raise ReleaseError(
            "Cannot determine APT repository URL: pass --repo-url, set "
            "RELEASE_REPO_URL, or provide standard GitHub Actions context "
            "(GITHUB_REPOSITORY)"
        )
    owner, repo_slug, server_url = context
    server = urllib.parse.urlsplit(server_url)
    if server.hostname != "github.com":
        raise ReleaseError(
            "Cannot derive GitHub Pages URL for GITHUB_SERVER_URL "
            f"{server_url!r}; pass --repo-url or set RELEASE_REPO_URL"
        )
    repo_name = repo_slug.split("/", 1)[1]
    pages_owner = owner.lower()
    if repo_name.lower() == f"{pages_owner}.github.io":
        base = f"https://{pages_owner}.github.io"
    else:
        base = f"https://{pages_owner}.github.io/{repo_name}"
    return _validate_https_url(f"{base}/apt", "--repo-url")


def _safe_join(base: Path, rel_path: str) -> Path:
    """Resolve ``rel_path`` strictly beneath ``base``, rejecting traversal and absolute paths."""
    if not rel_path or rel_path.startswith("/") or "\\" in rel_path or "\x00" in rel_path:
        raise ReleaseError(f"Unsafe relative path: {rel_path!r}")
    parts = PurePosixPath(rel_path).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ReleaseError(f"Unsafe relative path: {rel_path!r}")
    base_resolved = base.resolve()
    candidate = (base_resolved / Path(*parts)).resolve()
    try:
        candidate.relative_to(base_resolved)
    except ValueError as exc:
        raise ReleaseError(f"Path escapes {base_resolved}: {rel_path!r}") from exc
    return candidate


def _file_digest(path: Path, algorithm: str) -> tuple[str, int]:
    """Return ``(hex_digest, byte_size)`` for ``path`` using streaming reads."""
    hasher = hashlib.new(algorithm)
    size = 0
    with path.open("rb") as fh:
        while chunk := fh.read(HASH_CHUNK_SIZE):
            hasher.update(chunk)
            size += len(chunk)
    return hasher.hexdigest(), size


def _write_bytes_mode(path: Path, data: bytes, mode: int = 0o644) -> None:
    """Write ``data`` to ``path`` and enforce ``mode`` regardless of host umask."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.chmod(path, mode)


def _normalize_tree_modes(root: Path, executable_files: set[Path] | None = None) -> None:
    """Set directories to ``0755`` and regular files to ``0644`` (skipping symlinks).

    Needed because ``umask 0000`` produces ``0777`` directories rejected by ``dpkg-deb``
    and world-writable published APT files.
    """
    exec_resolved = {p.resolve() for p in (executable_files or set())}
    for dirpath, _, filenames in os.walk(root):
        current = Path(dirpath)
        os.chmod(current, 0o755)
        for filename in filenames:
            target = current / filename
            if target.is_symlink():
                continue
            mode = 0o755 if target.resolve() in exec_resolved else 0o644
            os.chmod(target, mode)


def read_version(version_file: Path = VERSION_FILE) -> str:
    """Parse ``__version__`` from ``miller/__init__.py`` via AST without importing the package.

    Args:
        version_file: Path to ``miller/__init__.py``.

    Returns:
        Version string assigned to ``__version__``.

    Raises:
        ReleaseError: If the file cannot be parsed or lacks a single string ``__version__``.
    """
    try:
        tree = ast.parse(version_file.read_text(encoding="utf-8"), filename=str(version_file))
    except (OSError, SyntaxError) as exc:
        raise ReleaseError(f"Failed to parse {version_file}: {exc}") from exc

    found: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            value = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target.id]
            value = node.value
        else:
            continue
        if "__version__" in targets:
            if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
                raise ReleaseError("__version__ must be a plain string literal")
            found.append(value.value)

    if len(found) != 1:
        raise ReleaseError(f"Expected exactly one __version__ assignment in {version_file}, found {len(found)}")
    return found[0]


def check_version(tag: str | None = None) -> str:
    """Validate release version, optional git tag, and changelog entries.

    Args:
        tag: Optional tag string (expected to match ``v{version}``).

    Returns:
        Validated strict SemVer version string.

    Raises:
        ReleaseError: If any version, tag, or changelog invariant fails.
    """
    version = _validate_semver(read_version())
    if tag is not None and tag != f"v{version}":
        raise ReleaseError(f"Tag {tag!r} does not match package version v{version}")

    heading_re = re.compile(rf"^## \[{re.escape(version)}\] - \d{{4}}-\d{{2}}-\d{{2}}\s*$", re.MULTILINE)
    try:
        changelog_text = CHANGELOG_FILE.read_text(encoding="utf-8")
    except OSError as exc:
        raise ReleaseError(f"Cannot read {CHANGELOG_FILE}: {exc}") from exc

    if LATEST_HEADING_RE.search(changelog_text):
        raise ReleaseError("CHANGELOG.md still contains an unreleased '## [Latest]' heading")
    if not heading_re.search(changelog_text):
        raise ReleaseError(f"CHANGELOG.md is missing heading '## [{version}] - YYYY-MM-DD'")

    version_log = CHANGELOG_DIR / f"{version}.md"
    if not version_log.is_file():
        raise ReleaseError(f"Missing release changelog file: {version_log}")
    version_log_text = version_log.read_text(encoding="utf-8")
    if not re.match(rf"^## \[{re.escape(version)}\] - \d{{4}}-\d{{2}}-\d{{2}}(?:\r?\n|$)", version_log_text):
        raise ReleaseError(f"{version_log} must start with '## [{version}] - YYYY-MM-DD'")

    return version


def extract_release_notes(version: str) -> str:
    """Extract the markdown body for ``version`` from ``CHANGELOG.md``.

    Args:
        version: Version string matching a ``## [version] - YYYY-MM-DD`` section.

    Returns:
        Trimmed markdown body under that heading.

    Raises:
        ReleaseError: If the version is invalid, missing, or its section is empty.
    """
    _validate_debian_version(version)
    try:
        lines = CHANGELOG_FILE.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ReleaseError(f"Cannot read {CHANGELOG_FILE}: {exc}") from exc

    header_re = re.compile(rf"^## \[{re.escape(version)}\] - \d{{4}}-\d{{2}}-\d{{2}}\s*$")
    start_idx: int | None = None
    for idx, line in enumerate(lines):
        if header_re.match(line):
            start_idx = idx + 1
            break
    if start_idx is None:
        raise ReleaseError(f"Section '## [{version}] - YYYY-MM-DD' not found in CHANGELOG.md")

    body_lines: list[str] = []
    for line in lines[start_idx:]:
        if NEXT_SECTION_RE.match(line):
            break
        body_lines.append(line)

    body = "\n".join(body_lines).strip()
    if not body:
        raise ReleaseError(f"Release notes section for {version} is empty in CHANGELOG.md")
    return body


def _stage_package_payload(stage_root: Path) -> int:
    """Copy runtime files, compiled ``.mo`` catalogs, symlink, and license into ``stage_root``.

    Returns:
        Total regular-file payload size in bytes (excluding ``DEBIAN/``).
    """
    install_dir = stage_root / INSTALL_PREFIX
    install_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(EXTENSION_ENTRY, install_dir / "nemo_miller_columns.py")

    for dirpath, dirnames, filenames in os.walk(MILLER_SRC_DIR):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__" and not d.startswith("."))
        src_dir = Path(dirpath)
        for filename in sorted(filenames):
            if filename.startswith(".") or not filename.endswith(".py"):
                continue
            src = src_dir / filename
            if not src.is_file() or src.is_symlink():
                continue
            dest = install_dir / src.relative_to(REPO_ROOT)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)

    mo_count = 0
    if TRANSLATIONS_DIR.is_dir():
        for lang_dir in sorted(TRANSLATIONS_DIR.iterdir()):
            if not lang_dir.is_dir() or lang_dir.name.startswith("."):
                continue
            mo_src = lang_dir / "LC_MESSAGES" / "miller.mo"
            if not mo_src.is_file() or mo_src.is_symlink():
                continue
            mo_dest = install_dir / "translations" / lang_dir.name / "LC_MESSAGES" / "miller.mo"
            mo_dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(mo_src, mo_dest)
            mo_count += 1
    if mo_count == 0:
        raise ReleaseError(f"No compiled miller.mo translation files found under {TRANSLATIONS_DIR}")

    symlink_path = stage_root / EXT_SYMLINK_PATH
    symlink_path.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(EXT_SYMLINK_TARGET, symlink_path)

    copyright_dest = stage_root / COPYRIGHT_PATH
    copyright_dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(LICENSE_FILE, copyright_dest)

    return sum(
        path.stat().st_size
        for path in stage_root.rglob("*")
        if path.is_file() and not path.is_symlink()
    )


def _write_md5sums(stage_root: Path, debian_dir: Path) -> None:
    """Write sorted ``DEBIAN/md5sums`` covering regular payload files (no symlinks)."""
    entries: list[tuple[str, str]] = []
    for path in stage_root.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(stage_root)
        if rel.parts[0] == "DEBIAN":
            continue
        md5_hex, _ = _file_digest(path, "md5")
        entries.append((rel.as_posix(), md5_hex))

    entries.sort(key=lambda item: item[0])
    content = "".join(f"{digest}  {rel_path}\n" for rel_path, digest in entries)
    _write_bytes_mode(debian_dir / "md5sums", content.encode("utf-8"), 0o644)


def build_deb(
    output_dir: Path,
    version: str | None = None,
    maintainer: str | None = None,
    homepage: str | None = None,
) -> Path:
    """Build ``nemo-miller-columns_<version>_all.deb`` and ``SHA256SUMS`` in ``output_dir``.

    Args:
        output_dir: Destination directory for the ``.deb`` and ``SHA256SUMS``.
        version: Optional override version (defaults to ``miller/__init__.py``).
        maintainer: Optional Maintainer override (defaults to ``RELEASE_MAINTAINER`` or GitHub context).
        homepage: Optional Homepage override (defaults to ``RELEASE_HOMEPAGE`` or GitHub context).

    Returns:
        Path to the created ``.deb`` file.
    """
    resolved_version = _validate_debian_version(read_version() if version is None else version)
    resolved_maintainer = _resolve_maintainer(maintainer)
    resolved_homepage = _resolve_homepage(homepage)

    with tempfile.TemporaryDirectory(prefix="nemo-miller-deb-") as tmp:
        stage_root = Path(tmp) / "pkg"
        stage_root.mkdir(mode=0o755)
        total_bytes = _stage_package_payload(stage_root)
        installed_kib = (total_bytes + 1023) // 1024

        debian_dir = stage_root / "DEBIAN"
        debian_dir.mkdir(mode=0o755)
        control = (
            f"Package: {PACKAGE_NAME}\n"
            f"Version: {resolved_version}\n"
            f"Architecture: {ARCHITECTURE}\n"
            f"Section: {SECTION}\n"
            f"Priority: {PRIORITY}\n"
            f"Maintainer: {resolved_maintainer}\n"
            f"Homepage: {resolved_homepage}\n"
            f"Installed-Size: {installed_kib}\n"
            f"Depends: {DEPENDS}\n"
            f"Recommends: {RECOMMENDS}\n"
            f"Suggests: {SUGGESTS}\n"
            f"Description: {DESCRIPTION}\n"
        )
        _write_bytes_mode(debian_dir / "control", control.encode("utf-8"), 0o644)
        _write_md5sums(stage_root, debian_dir)

        postinst_path = debian_dir / "postinst"
        prerm_path = debian_dir / "prerm"
        _write_bytes_mode(postinst_path, POSTINST_SCRIPT.encode("utf-8"), 0o755)
        _write_bytes_mode(prerm_path, PRERM_SCRIPT.encode("utf-8"), 0o755)
        _normalize_tree_modes(stage_root, executable_files={postinst_path, prerm_path})

        output_dir.mkdir(parents=True, exist_ok=True)
        deb_name = f"{PACKAGE_NAME}_{resolved_version}_all.deb"
        deb_path = output_dir / deb_name
        _run(["dpkg-deb", "--root-owner-group", "--build", str(stage_root), str(deb_path)])
        os.chmod(deb_path, 0o644)

    sha256_hex, _ = _file_digest(deb_path, "sha256")
    _write_bytes_mode(output_dir / "SHA256SUMS", f"{sha256_hex}  {deb_name}\n".encode("utf-8"), 0o644)
    return deb_path


def _read_deb_identity(deb_path: Path) -> tuple[str, str, str]:
    """Return ``(Package, Architecture, Version)`` from ``deb_path`` via ``dpkg-deb``."""
    if not deb_path.is_file():
        raise ReleaseError(f"Package file not found: {deb_path}")
    proc = _run([
        "dpkg-deb",
        "--showformat=${Package}\t${Architecture}\t${Version}\n",
        "--show",
        str(deb_path),
    ])
    fields = proc.stdout.decode("utf-8", errors="replace").strip().split("\t")
    if len(fields) != 3 or not all(fields):
        raise ReleaseError(f"Malformed control metadata in {deb_path}")
    return fields[0], fields[1], fields[2]


def _resolve_signing_fingerprint(gpg_key_id: str | None) -> str:
    """Resolve exactly one secret key fingerprint or fail closed before touching output."""
    cmd = ["gpg", "--batch", "--list-secret-keys", "--with-colons"]
    if gpg_key_id:
        cmd.extend(["--", gpg_key_id])
    proc = _run(cmd)

    fingerprints: list[str] = []
    in_primary_secret = False
    for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
        parts = line.split(":")
        record_type = parts[0] if parts else ""
        if record_type == "sec":
            in_primary_secret = True
        elif record_type in ("pub", "ssb", "sub"):
            in_primary_secret = False
        elif record_type == "fpr" and in_primary_secret and len(parts) > 9 and parts[9]:
            fingerprints.append(parts[9])
            in_primary_secret = False

    if not fingerprints:
        target = f" matching {gpg_key_id!r}" if gpg_key_id else ""
        raise ReleaseError(f"No GPG secret key found{target}")
    if len(fingerprints) > 1:
        raise ReleaseError(
            f"Multiple GPG secret keys matched ({len(fingerprints)}); specify --gpg-key-id"
        )
    return fingerprints[0]


def _collect_existing_debs(
    new_deb: Path,
    new_identity: tuple[str, str],
    output_dir: Path,
    existing_debs_dir: Path | None,
) -> list[Path]:
    """Validate package immutability across existing pool and ``--existing-debs-dir``."""
    candidate_dirs: list[Path] = []
    if existing_debs_dir is not None and existing_debs_dir.is_dir():
        candidate_dirs.append(existing_debs_dir)
    pool_in_output = output_dir / "apt" / POOL_REL_DIR
    if pool_in_output.is_dir():
        candidate_dirs.append(pool_in_output)

    seen_identities: dict[tuple[str, str], Path] = {}
    seen_paths: set[Path] = set()
    existing: list[Path] = []

    for directory in candidate_dirs:
        for deb in sorted(directory.glob("*.deb")):
            resolved = deb.resolve()
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)
            pkg, arch, ver = _read_deb_identity(deb)
            _validate_debian_version(ver)
            if pkg != PACKAGE_NAME:
                raise ReleaseError(f"Unexpected package {pkg!r} in existing package {deb}")
            if arch != ARCHITECTURE:
                raise ReleaseError(f"Unsupported architecture {arch!r} in existing package {deb}")
            identity = (pkg, ver)
            if identity in seen_identities:
                raise ReleaseError(
                    f"Duplicate package {pkg} {ver} already exists ({seen_identities[identity]} and {deb}); "
                    "refusing to overwrite"
                )
            seen_identities[identity] = deb
            existing.append(deb)

    if new_identity in seen_identities:
        pkg, ver = new_identity
        raise ReleaseError(
            f"Package {pkg} {ver} already exists ({seen_identities[new_identity]}); refusing to overwrite"
        )
    if new_deb.resolve() in seen_paths:
        raise ReleaseError(f"Package {new_deb} already exists in repository; refusing to overwrite")
    return existing


def _gpg_passphrase_args(passphrase_env: str | None) -> tuple[list[str], bytes | None]:
    """Return loopback passphrase arguments and stdin bytes when the env var is populated."""
    if not passphrase_env:
        return [], None
    passphrase = os.environ.get(passphrase_env)
    if not passphrase:
        return [], None
    return ["--pinentry-mode", "loopback", "--passphrase-fd", "0"], (passphrase + "\n").encode("utf-8")


def _render_index_html(repo_url: str, homepage: str) -> bytes:
    """Render the minimal static GitHub Pages landing page with escaped APT instructions."""
    escaped_url = html.escape(repo_url, quote=True)
    escaped_home = html.escape(homepage, quote=True)
    doc = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Miller Columns for Nemo APT Repository</title>
  <style>
    body {{ font-family: system-ui, sans-serif; max-width: 720px; margin: 2rem auto; padding: 0 1rem; line-height: 1.5; }}
    pre {{ background: #f4f4f6; padding: 1rem; overflow-x: auto; border-radius: 6px; }}
  </style>
</head>
<body>
  <h1>Miller Columns for Nemo</h1>
  <p>Signed APT repository for Linux Mint, Ubuntu, Debian, and LMDE.</p>
  <p>Source code and release notes: <a href="{escaped_home}">{escaped_home}</a></p>
  <h2>Install via APT</h2>
  <p><strong>Already installed with <code>install.sh</code>?</strong> Run <code>./install.sh --uninstall</code> first so no user-level copy shadows the system package.</p>
  <pre><code>sudo install -d -m 0755 /etc/apt/keyrings
curl -fsSL {escaped_url}/KEY.gpg | sudo tee /etc/apt/keyrings/nemo-miller-columns.gpg &gt; /dev/null
sudo chmod 0644 /etc/apt/keyrings/nemo-miller-columns.gpg
echo "deb [arch=all signed-by=/etc/apt/keyrings/nemo-miller-columns.gpg] {escaped_url} stable main" | sudo tee /etc/apt/sources.list.d/nemo-miller-columns.list &gt; /dev/null
sudo apt update
sudo apt install {PACKAGE_NAME}</code></pre>
</body>
</html>
"""
    return doc.encode("utf-8")


def _assert_no_private_key_material(apt_dir: Path) -> None:
    """Reject symlinks, private key markers, and secret OpenPGP packets in ``apt_dir``."""
    overlap = len(PRIVATE_KEY_MARKER) - 1
    for path in sorted(apt_dir.rglob("*")):
        if path.is_symlink():
            raise ReleaseError(f"Symlink not allowed in APT repository: {path}")
        if not path.is_file():
            continue
        tail = b""
        with path.open("rb") as fh:
            while chunk := fh.read(HASH_CHUNK_SIZE):
                window = tail + chunk
                if PRIVATE_KEY_MARKER in window:
                    raise ReleaseError(f"Private key marker found in published file: {path}")
                tail = window[-overlap:]

    with tempfile.TemporaryDirectory(prefix="nemo-miller-gpg-") as tmp_home:
        os.chmod(tmp_home, 0o700)
        for key_name in ("KEY.gpg", "KEY.asc"):
            key_path = apt_dir / key_name
            proc = _run(["gpg", "--homedir", tmp_home, "--batch", "--list-packets", "--", str(key_path)])
            packets = proc.stdout.decode("utf-8", errors="replace").lower()
            if "secret key packet" in packets or "secret sub key packet" in packets:
                raise ReleaseError(f"{key_name} contains secret key packets")


def _parse_release_sha256(release_text: str) -> dict[str, tuple[str, int]]:
    """Parse the ``SHA256:`` block from a Debian ``Release`` file."""
    entries: dict[str, tuple[str, int]] = {}
    in_sha256 = False
    for line in release_text.splitlines():
        if line == "SHA256:":
            in_sha256 = True
            continue
        if in_sha256:
            if not line.startswith((" ", "\t")):
                break
            parts = line.split()
            if len(parts) != 3:
                raise ReleaseError(f"Malformed SHA256 entry in Release: {line!r}")
            digest, size_str, rel_path = parts
            if not size_str.isdigit():
                raise ReleaseError(f"Invalid size in Release SHA256 entry: {line!r}")
            entries[rel_path] = (digest.lower(), int(size_str))
    return entries


def _parse_packages_stanzas(packages_text: str) -> list[dict[str, str]]:
    """Parse blank-line-separated RFC822-style stanzas from a Debian ``Packages`` index."""
    stanzas: list[dict[str, str]] = []
    current: dict[str, str] = {}
    last_key: str | None = None

    for line in packages_text.splitlines():
        if not line.strip():
            if current:
                stanzas.append(current)
                current = {}
                last_key = None
            continue
        if line[0] in (" ", "\t"):
            if last_key is not None:
                current[last_key] = f"{current[last_key]}\n{line[1:]}"
            continue
        if ":" not in line:
            raise ReleaseError(f"Malformed line in Packages index: {line!r}")
        key, value = line.split(":", 1)
        current[key.strip()] = value.strip()
        last_key = key.strip()

    if current:
        stanzas.append(current)
    return stanzas


def verify_apt_repo(apt_dir: Path) -> str:
    """Verify signatures, checksums, package references, and public-only keys in ``apt_dir``.

    Args:
        apt_dir: Path to the APT root containing ``KEY.gpg``, ``dists/``, and ``pool/``.

    Returns:
        Concise verification summary message.

    Raises:
        ReleaseError: If any file, signature, checksum, path check, or key check fails.
    """
    required_files = [
        apt_dir / "KEY.gpg",
        apt_dir / "KEY.asc",
        apt_dir / DIST_REL_DIR / "Release",
        apt_dir / DIST_REL_DIR / "Release.gpg",
        apt_dir / DIST_REL_DIR / "InRelease",
        apt_dir / BINARY_ALL_REL_DIR / "Packages",
        apt_dir / BINARY_ALL_REL_DIR / "Packages.gz",
    ]
    for required in required_files:
        if not required.is_file():
            raise ReleaseError(f"Missing required APT repository file: {required}")

    key_gpg = apt_dir / "KEY.gpg"
    dist_dir = apt_dir / DIST_REL_DIR
    release_file = dist_dir / "Release"
    release_gpg = dist_dir / "Release.gpg"
    inrelease_file = dist_dir / "InRelease"

    with tempfile.TemporaryDirectory(prefix="nemo-miller-gpgv-") as tmp_home:
        os.chmod(tmp_home, 0o700)
        _run(["gpgv", "--homedir", tmp_home, "--keyring", str(key_gpg), str(release_gpg), str(release_file)])
        _run(["gpgv", "--homedir", tmp_home, "--keyring", str(key_gpg), str(inrelease_file)])

    release_sha256 = _parse_release_sha256(release_file.read_text(encoding="utf-8"))
    for needed in ("main/binary-all/Packages", "main/binary-all/Packages.gz"):
        if needed not in release_sha256:
            raise ReleaseError(f"Release SHA256 section is missing {needed}")

    for rel_path, (expected_hash, expected_size) in release_sha256.items():
        target = _safe_join(dist_dir, rel_path)
        if not target.is_file():
            raise ReleaseError(f"Release references missing file: {rel_path}")
        actual_hash, actual_size = _file_digest(target, "sha256")
        if actual_size != expected_size or actual_hash != expected_hash:
            raise ReleaseError(
                f"Checksum/size mismatch for {rel_path}: "
                f"expected ({expected_size}, {expected_hash}), got ({actual_size}, {actual_hash})"
            )

    packages_text = (apt_dir / BINARY_ALL_REL_DIR / "Packages").read_text(encoding="utf-8")
    stanzas = _parse_packages_stanzas(packages_text)
    if not stanzas:
        raise ReleaseError("Packages index contains zero package stanzas")

    for stanza in stanzas:
        filename = stanza.get("Filename")
        size_str = stanza.get("Size")
        expected_hash = stanza.get("SHA256", "").lower()
        if not filename or not size_str or not size_str.isdigit() or not expected_hash:
            raise ReleaseError("Packages stanza is missing Filename, Size, or SHA256")
        deb_target = _safe_join(apt_dir, filename)
        if not deb_target.is_file():
            raise ReleaseError(f"Packages references missing .deb: {filename}")
        actual_hash, actual_size = _file_digest(deb_target, "sha256")
        if actual_size != int(size_str) or actual_hash != expected_hash:
            raise ReleaseError(
                f"Package checksum/size mismatch for {filename}: "
                f"expected ({size_str}, {expected_hash}), got ({actual_size}, {actual_hash})"
            )

    _assert_no_private_key_material(apt_dir)
    return f"Verified APT repo at {apt_dir}: {len(stanzas)} package(s), signatures and SHA256 OK, no private keys."


def _atomic_swap_dir(stage_root: Path, output_dir: Path) -> Path | None:
    """Replace ``output_dir`` with sibling directory ``stage_root`` and return backup dir."""
    if not output_dir.exists():
        os.replace(stage_root, output_dir)
        return None

    backup_dir = output_dir.parent / f".{output_dir.name}.bak-{uuid.uuid4().hex}"
    os.replace(output_dir, backup_dir)
    try:
        os.replace(stage_root, output_dir)
    except Exception:
        os.replace(backup_dir, output_dir)
        raise
    return backup_dir


def build_apt_repo(
    deb_path: Path,
    output_dir: Path,
    *,
    existing_debs_dir: Path | None = None,
    gpg_key_id: str | None = None,
    gpg_passphrase_env: str | None = None,
    repo_url: str | None = None,
    homepage: str | None = None,
) -> Path:
    """Build, sign, verify, and atomically publish the GitHub Pages APT repository.

    Runs GPG secret-key and immutability preflights before creating or modifying
    ``output_dir`` so misconfigured releases fail closed with no partial state.

    Args:
        deb_path: Newly built ``.deb`` to publish.
        output_dir: Destination site root (contains ``.nojekyll``, ``index.html``, ``apt/``).
        existing_debs_dir: Optional directory containing previously released ``.deb`` files.
        gpg_key_id: Optional GPG key ID/fingerprint selector.
        gpg_passphrase_env: Optional env var name holding the GPG passphrase.
        repo_url: Optional public HTTPS URL pointing at ``<site>/apt`` (defaults to ``RELEASE_REPO_URL`` or GitHub Pages context).
        homepage: Optional project homepage override (defaults to ``RELEASE_HOMEPAGE`` or GitHub context).

    Returns:
        Path to the published ``output_dir``.
    """
    validated_url = _resolve_repo_url(repo_url)
    validated_homepage = _resolve_homepage(homepage)
    pkg, arch, ver = _read_deb_identity(deb_path)
    _validate_debian_version(ver)
    if pkg != PACKAGE_NAME or arch != ARCHITECTURE:
        raise ReleaseError(
            f"Expected {PACKAGE_NAME} ({ARCHITECTURE}), got {pkg} ({arch})"
        )

    if output_dir.is_symlink():
        raise ReleaseError(f"Output path must not be a symlink: {output_dir}")
    if output_dir.exists() and not output_dir.is_dir():
        raise ReleaseError(f"Output path exists and is not a directory: {output_dir}")

    # Both preflights run before touching output_dir so failures leave it untouched.
    signing_fpr = _resolve_signing_fingerprint(gpg_key_id)
    existing_debs = _collect_existing_debs(deb_path, (pkg, ver), output_dir, existing_debs_dir)
    pass_args, pass_input = _gpg_passphrase_args(gpg_passphrase_env)
    # Strip the passphrase env var from all child processes; it is only piped via stdin FD 0.
    child_env = dict(os.environ)
    if gpg_passphrase_env:
        child_env.pop(gpg_passphrase_env, None)

    output_resolved = output_dir.parent.resolve() / output_dir.name
    output_resolved.parent.mkdir(parents=True, exist_ok=True)
    stage_root = Path(tempfile.mkdtemp(prefix=f".{output_resolved.name}.stage-", dir=output_resolved.parent))
    swapped = False
    backup_dir: Path | None = None
    try:
        stage_apt = stage_root / "apt"
        pool_dir = stage_apt / POOL_REL_DIR
        bin_dir = stage_apt / BINARY_ALL_REL_DIR
        dist_dir = stage_apt / DIST_REL_DIR
        pool_dir.mkdir(parents=True, exist_ok=True)
        bin_dir.mkdir(parents=True, exist_ok=True)

        _write_bytes_mode(stage_root / ".nojekyll", b"", 0o644)
        _write_bytes_mode(
            stage_root / "index.html",
            _render_index_html(validated_url, validated_homepage),
            0o644,
        )

        for src_deb in [*existing_debs, deb_path]:
            dest = pool_dir / src_deb.name
            if dest.exists():
                raise ReleaseError(f"Package filename {dest.name} already exists in pool; refusing to overwrite")
            shutil.copy2(src_deb, dest)

        key_gpg_bytes = _run(["gpg", "--batch", "--yes", "--export", "--", signing_fpr], env=child_env).stdout
        key_asc_bytes = _run(["gpg", "--batch", "--yes", "--armor", "--export", "--", signing_fpr], env=child_env).stdout
        if not key_gpg_bytes or not key_asc_bytes:
            raise ReleaseError("GPG exported an empty public key")
        _write_bytes_mode(stage_apt / "KEY.gpg", key_gpg_bytes, 0o644)
        _write_bytes_mode(stage_apt / "KEY.asc", key_asc_bytes, 0o644)

        packages_bytes = _run(["apt-ftparchive", "packages", "pool/main"], cwd=stage_apt, env=child_env).stdout
        _write_bytes_mode(bin_dir / "Packages", packages_bytes, 0o644)
        gz_path = bin_dir / "Packages.gz"
        with gz_path.open("wb") as raw_fh:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=0) as gz_fh:
                gz_fh.write(packages_bytes)
        os.chmod(gz_path, 0o644)

        release_bytes = _run(
            [
                "apt-ftparchive",
                "-o", f"APT::FTPArchive::Release::Origin={PACKAGE_NAME}",
                "-o", "APT::FTPArchive::Release::Label=Miller Columns for Nemo",
                "-o", "APT::FTPArchive::Release::Suite=stable",
                "-o", "APT::FTPArchive::Release::Codename=stable",
                "-o", f"APT::FTPArchive::Release::Architectures={ARCHITECTURE}",
                "-o", "APT::FTPArchive::Release::Components=main",
                "release",
                "dists/stable",
            ],
            cwd=stage_apt,
            env=child_env,
        ).stdout
        release_path = dist_dir / "Release"
        _write_bytes_mode(release_path, release_bytes, 0o644)

        release_gpg_path = dist_dir / "Release.gpg"
        inrelease_path = dist_dir / "InRelease"
        _run(
            [
                "gpg", "--batch", "--yes",
                *pass_args,
                "--local-user", signing_fpr,
                "--digest-algo", "SHA256",
                "--armor", "--detach-sign",
                "--output", str(release_gpg_path),
                "--",
                str(release_path),
            ],
            input_bytes=pass_input,
            env=child_env,
        )
        _run(
            [
                "gpg", "--batch", "--yes",
                *pass_args,
                "--local-user", signing_fpr,
                "--digest-algo", "SHA256",
                "--clearsign",
                "--output", str(inrelease_path),
                "--",
                str(release_path),
            ],
            input_bytes=pass_input,
            env=child_env,
        )

        _normalize_tree_modes(stage_root)
        verify_apt_repo(stage_apt)
        backup_dir = _atomic_swap_dir(stage_root, output_resolved)
        swapped = True
    finally:
        if not swapped and stage_root.exists():
            shutil.rmtree(stage_root, ignore_errors=True)
    if backup_dir is not None and backup_dir.exists():
        shutil.rmtree(backup_dir)

    return output_resolved


def _build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser for all release subcommands."""
    parser = argparse.ArgumentParser(description="Release tooling for Miller Columns for Nemo")
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check-version", help="Validate version, optional tag, and changelog")
    p_check.add_argument("--tag", default=None, help="Git tag expected to match vX.Y.Z")

    p_notes = sub.add_parser("release-notes", help="Extract release notes for a version from CHANGELOG.md")
    p_notes.add_argument("--version", required=True, help="Release version (X.Y.Z)")

    p_deb = sub.add_parser("build-deb", help="Build .deb package and SHA256SUMS")
    p_deb.add_argument("--output-dir", required=True, type=Path, help="Output directory")
    p_deb.add_argument("--version", default=None, help="Override package version")
    p_deb.add_argument("--maintainer", default=None, help="Override Debian Maintainer field")
    p_deb.add_argument("--homepage", default=None, help="Override Debian Homepage field")

    p_repo = sub.add_parser("build-apt-repo", help="Build and sign GitHub Pages APT repository")
    p_repo.add_argument("--deb", required=True, type=Path, help="Path to built .deb file")
    p_repo.add_argument("--output-dir", required=True, type=Path, help="Destination Pages site directory")
    p_repo.add_argument("--existing-debs-dir", default=None, type=Path, help="Prior released .deb directory")
    p_repo.add_argument("--gpg-key-id", default=None, help="GPG key ID or fingerprint")
    p_repo.add_argument("--gpg-passphrase-env", default=None, help="Env var containing GPG passphrase")
    p_repo.add_argument("--repo-url", default=None, help="Public HTTPS APT repository URL")
    p_repo.add_argument("--homepage", default=None, help="Override project homepage in index page")

    p_verify = sub.add_parser("verify-apt-repo", help="Verify APT repository signatures and integrity")
    p_verify.add_argument("--apt-dir", required=True, type=Path, help="Path to apt/ directory")

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point returning process exit code."""
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "check-version":
            print(check_version(tag=args.tag))
        elif args.command == "release-notes":
            print(extract_release_notes(args.version))
        elif args.command == "build-deb":
            print(
                build_deb(
                    args.output_dir,
                    version=args.version,
                    maintainer=args.maintainer,
                    homepage=args.homepage,
                )
            )
        elif args.command == "build-apt-repo":
            print(
                build_apt_repo(
                    args.deb,
                    args.output_dir,
                    existing_debs_dir=args.existing_debs_dir,
                    gpg_key_id=args.gpg_key_id,
                    gpg_passphrase_env=args.gpg_passphrase_env,
                    repo_url=args.repo_url,
                    homepage=args.homepage,
                )
            )
        elif args.command == "verify-apt-repo":
            print(verify_apt_repo(args.apt_dir))
    except ReleaseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
