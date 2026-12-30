"""Tests for release consistency, .deb packaging, signed APT repos, and workflows.

Validates the release contract around ``packaging/release.py``, changelogs,
``README.md``, and ``.github/workflows/{ci,release}.yml`` without touching
``~/.gnupg``, git state, or system-wide APT/package paths.

Always invokes system ``python3`` (not ``.venv/bin/python``) so GI/GTK and
packaging dependencies match CI and user hosts.
"""

from __future__ import annotations

import ast
import importlib.util
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
RELEASE_SCRIPT = REPO_ROOT / "packaging" / "release.py"
VERSION_FILE = REPO_ROOT / "miller" / "__init__.py"
CHANGELOG_FILE = REPO_ROOT / "CHANGELOG.md"
VERSION_CHANGELOG_FILE = REPO_ROOT / "changelog" / "1.1.0.md"
LATEST_CHANGELOG_FILE = REPO_ROOT / "changelog" / "latest.md"
README_FILE = REPO_ROOT / "README.md"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"

EXPECTED_VERSION = "1.1.0"
EXPECTED_RELEASE_HEADING = "## [1.1.0] - 2026-12-30"
EXPECTED_GPG_FINGERPRINT = "CCF8F3B02FE493774FCC0AC2EFCA3D0A659555B0"
PACKAGE_NAME = "nemo-miller-columns"
GENERIC_OWNER = "example"
GENERIC_REPO = f"{GENERIC_OWNER}/miller-columns"
GENERIC_SERVER_URL = "https://github.com"
GENERIC_HOMEPAGE = f"{GENERIC_SERVER_URL}/{GENERIC_REPO}"
GENERIC_APT_URL = f"https://{GENERIC_OWNER}.github.io/miller-columns/apt"
GENERIC_MAINTAINER = f"{GENERIC_OWNER} <{GENERIC_OWNER}@users.noreply.github.com>"
FORBIDDEN_PATH_SEGMENTS = frozenset(
    {".git", ".venv", "bench", ".agents", ".cursor", "tests", "__pycache__"}
)


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str | None] | None = None,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``cmd`` under ``LC_ALL=C`` so tool output checks stay locale-independent."""
    merged_env = dict(os.environ)
    merged_env["LC_ALL"] = "C"
    if env:
        for key, value in env.items():
            if value is None:
                merged_env.pop(key, None)
            else:
                merged_env[key] = value
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=merged_env,
        input=input_text,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _kill_gpg_agent(gnupg_home: Path) -> None:
    """Stop any gpg-agent bound to ``gnupg_home`` before the directory is removed."""
    _run(["gpgconf", "--kill", "gpg-agent"], env={"GNUPGHOME": str(gnupg_home)})


def _create_isolated_gnupg_home(register_cleanup: Any) -> Path:
    """Create a ``0700`` temporary ``GNUPGHOME`` and schedule LIFO agent/dir cleanup."""
    tmp = tempfile.TemporaryDirectory(prefix="mc-gnupg-")
    gnupg_home = Path(tmp.name)
    os.chmod(gnupg_home, 0o700)
    # LIFO order ensures gpg-agent exits before the directory disappears.
    register_cleanup(tmp.cleanup)
    register_cleanup(_kill_gpg_agent, gnupg_home)
    return gnupg_home


def _generate_ephemeral_signing_key(gnupg_home: Path) -> None:
    """Generate an unprotected RSA-2048 signing key inside ``gnupg_home``."""
    spec = (
        "%no-protection\n"
        "Key-Type: RSA\n"
        "Key-Length: 2048\n"
        "Key-Usage: cert,sign\n"
        "Name-Real: Miller Columns Test\n"
        "Name-Email: test@example.invalid\n"
        "Expire-Date: 1d\n"
        "%commit\n"
    )
    proc = _run(
        ["gpg", "--batch", "--gen-key"],
        env={"GNUPGHOME": str(gnupg_home)},
        input_text=spec,
    )
    if proc.returncode != 0:
        raise AssertionError(f"gpg --gen-key failed: {proc.stderr or proc.stdout}")


def _release_env(overrides: dict[str, str | None] | None = None) -> dict[str, str | None]:
    """Provide deterministic generic GitHub context and clear host release overrides."""
    env: dict[str, str | None] = {
        "GITHUB_REPOSITORY": GENERIC_REPO,
        "GITHUB_REPOSITORY_OWNER": GENERIC_OWNER,
        "GITHUB_SERVER_URL": GENERIC_SERVER_URL,
        "RELEASE_MAINTAINER": None,
        "RELEASE_HOMEPAGE": None,
        "RELEASE_REPO_URL": None,
    }
    if overrides:
        env.update(overrides)
    return env


def _build_deb(
    output_dir: Path,
    version: str | None = None,
    *,
    env: dict[str, str | None] | None = None,
) -> Path:
    """Invoke ``packaging/release.py build-deb`` and return the resulting ``.deb`` path."""
    cmd = ["python3", str(RELEASE_SCRIPT), "build-deb", "--output-dir", str(output_dir)]
    if version is not None:
        cmd.extend(["--version", version])
    proc = _run(cmd, cwd=REPO_ROOT, env=_release_env(env))
    if proc.returncode != 0:
        raise AssertionError(f"build-deb failed: {proc.stderr or proc.stdout}")
    resolved_ver = version or EXPECTED_VERSION
    return output_dir / f"{PACKAGE_NAME}_{resolved_ver}_all.deb"


def _prepare_apt_sandbox(root: Path, apt_dir: Path) -> tuple[list[str], Path, Path]:
    """Create isolated APT state/cache/config dirs and return ``(opts, sources, status)``."""
    state_dir = root / "state"
    cache_dir = root / "cache"
    empty_sources_d = root / "sources.list.d"
    empty_prefs_d = root / "preferences.d"
    empty_trusted_d = root / "trusted.gpg.d"
    for directory in (
        state_dir / "lists" / "partial",
        cache_dir / "archives" / "partial",
        empty_sources_d,
        empty_prefs_d,
        empty_trusted_d,
    ):
        directory.mkdir(parents=True, exist_ok=True)

    empty_prefs = root / "preferences"
    empty_prefs.write_text("", encoding="utf-8")
    status_file = root / "status"
    status_file.write_text("", encoding="utf-8")
    sources_list = root / "sources.list"
    key_gpg = apt_dir / "KEY.gpg"
    sources_list.write_text(
        f"deb [arch=all signed-by={key_gpg}] {apt_dir.as_uri()} stable main\n",
        encoding="utf-8",
    )

    # APT::Sandbox::User=root keeps unprivileged tests from dropping to _apt, which
    # cannot traverse the private TemporaryDirectory created for this test run.
    opts = [
        "-o", f"Dir::Etc::sourcelist={sources_list}",
        "-o", f"Dir::Etc::sourceparts={empty_sources_d}",
        "-o", f"Dir::Etc::preferences={empty_prefs}",
        "-o", f"Dir::Etc::preferencesparts={empty_prefs_d}",
        "-o", "Dir::Etc::trusted=/dev/null",
        "-o", f"Dir::Etc::trustedparts={empty_trusted_d}",
        "-o", f"Dir::State={state_dir}",
        "-o", f"Dir::State::status={status_file}",
        "-o", f"Dir::Cache={cache_dir}",
        "-o", "Acquire::Languages=none",
        "-o", "APT::Sandbox::User=root",
        "-o", "Debug::NoLocking=1",
    ]
    return opts, sources_list, status_file


def _parse_deb_fields(raw_text: str) -> dict[str, str]:
    """Parse ``dpkg-deb --field`` RFC822 output preserving multiline values."""
    fields: dict[str, str] = {}
    last_key: str | None = None
    for line in raw_text.splitlines():
        if line.startswith((" ", "\t")) and last_key is not None:
            fields[last_key] = f"{fields[last_key]}\n{line}"
            continue
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        last_key = key.strip()
        fields[last_key] = value.strip()
    return fields


def _split_deps(value: str) -> set[str]:
    """Return stripped package names from a comma-separated Debian dependency field."""
    return {item.strip() for item in value.split(",") if item.strip()}


def _workflow_on(data: dict[str, Any]) -> Any:
    """Return a workflow's ``on:`` block despite PyYAML parsing YAML 1.1 ``on`` as ``True``."""
    return data["on"] if "on" in data else data[True]


class ReleaseConsistencyTests(unittest.TestCase):
    """Checks version metadata, changelogs, release notes, and README guidance."""

    def test_version_constant_matches_release(self) -> None:
        tree = ast.parse(VERSION_FILE.read_text(encoding="utf-8"), filename=str(VERSION_FILE))
        versions = [
            node.value.value
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ]
        self.assertEqual(versions, [EXPECTED_VERSION])

    def test_check_version_accepts_matching_tag(self) -> None:
        proc = _run(["python3", str(RELEASE_SCRIPT), "check-version", "--tag", f"v{EXPECTED_VERSION}"], cwd=REPO_ROOT)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), EXPECTED_VERSION)

    def test_check_version_rejects_mismatched_tags(self) -> None:
        for bad_tag in ("v1.1", "v1.0.0", "1.1.0", ""):
            with self.subTest(tag=bad_tag):
                proc = _run(
                    ["python3", str(RELEASE_SCRIPT), "check-version", "--tag", bad_tag],
                    cwd=REPO_ROOT,
                )
                self.assertNotEqual(proc.returncode, 0)

    def test_changelog_md_and_release_notes_extraction(self) -> None:
        text = CHANGELOG_FILE.read_text(encoding="utf-8")
        self.assertIn(EXPECTED_RELEASE_HEADING, text)
        self.assertIsNone(re.search(r"^## \[Latest\]", text, re.MULTILINE | re.IGNORECASE))
        for phrase in (
            "Italian localization",
            "Media player",
            "PDF preview",
            "Rich preview",
            "column resizing",
            "Inline rename",
            "APT repository",
            PACKAGE_NAME,
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)

        proc = _run(
            ["python3", str(RELEASE_SCRIPT), "release-notes", "--version", EXPECTED_VERSION],
            cwd=REPO_ROOT,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        notes = proc.stdout
        self.assertIn("Media player", notes)
        self.assertIn("Italian localization", notes)
        self.assertIn(PACKAGE_NAME, notes)
        self.assertNotIn("[1.0.0]", notes)
        self.assertNotIn("Miller Columns view:", notes)

    def test_version_changelog_and_latest_placeholder(self) -> None:
        version_text = VERSION_CHANGELOG_FILE.read_text(encoding="utf-8")
        self.assertTrue(version_text.startswith(EXPECTED_RELEASE_HEADING))
        for phrase in (
            "Italian",
            "translations/it.po",
            "Media player",
            "Inline rename",
            "KEYBOARD_PREVIEW_DELAY_MS",
            "APT",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, version_text)
        self.assertEqual(LATEST_CHANGELOG_FILE.read_text(encoding="utf-8").strip(), "## [latest]")

    def test_readme_apt_first_and_safe_commands(self) -> None:
        readme = README_FILE.read_text(encoding="utf-8")
        apt_pos = readme.index("### Recommended: APT repository")
        manual_pos = readme.index("### Manual fallback: install.sh")
        self.assertLess(apt_pos, manual_pos)

        uninstall_pos = readme.index("./install.sh --uninstall")
        source_setup_pos = readme.index("tee /etc/apt/sources.list.d/nemo-miller-columns.list")
        self.assertLess(uninstall_pos, source_setup_pos)

        for required in (
            "Linux Mint",
            "Ubuntu",
            "Debian",
            "LMDE",
            PACKAGE_NAME,
            EXPECTED_VERSION,
            EXPECTED_GPG_FINGERPRINT,
            "sudo apt remove nemo-miller-columns",
            "https://theoarena.github.io/nemo-miller-columns/apt",
            "gpg --show-keys --with-fingerprint",
        ):
            with self.subTest(required=required):
                self.assertIn(required, readme)

        self.assertNotIn("<PRODUCTION_GPG_FINGERPRINT_TBD>", readme)

        for unsafe_pipe in ("| sudo bash", "| bash", "| sudo sh", "| sh"):
            with self.subTest(unsafe_pipe=unsafe_pipe):
                self.assertNotIn(unsafe_pipe, readme)


class DebPackagingTests(unittest.TestCase):
    """Builds the 1.1.0 .deb once and inspects checksums, metadata, layout, and imports."""

    @classmethod
    def setUpClass(cls) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="mc-deb-test-")
        cls.addClassCleanup(tmp.cleanup)
        cls.deb_dir = Path(tmp.name)
        cls.deb_path = _build_deb(cls.deb_dir)

    def test_sha256sums_valid(self) -> None:
        proc = _run(["sha256sum", "-c", "SHA256SUMS"], cwd=self.deb_dir)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_metadata_fields(self) -> None:
        proc = _run(["dpkg-deb", "--field", str(self.deb_path)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        fields = _parse_deb_fields(proc.stdout)

        self.assertEqual(fields.get("Package"), PACKAGE_NAME)
        self.assertEqual(fields.get("Version"), EXPECTED_VERSION)
        self.assertEqual(fields.get("Architecture"), "all")
        self.assertEqual(fields.get("Section"), "utils")
        self.assertEqual(fields.get("Priority"), "optional")
        self.assertEqual(fields.get("Maintainer"), GENERIC_MAINTAINER)
        self.assertEqual(fields.get("Homepage"), GENERIC_HOMEPAGE)
        self.assertTrue(fields.get("Description"))

        installed_size = fields.get("Installed-Size", "")
        self.assertTrue(installed_size.isdigit() and int(installed_size) > 0, installed_size)

        self.assertTrue(
            {
                "nemo",
                "nemo-python",
                "gir1.2-nemo-3.0",
                "python3",
                "python3-gi",
                "python3-gi-cairo",
                "gir1.2-gtk-3.0",
            }.issubset(_split_deps(fields.get("Depends", "")))
        )
        self.assertTrue(
            {
                "gir1.2-poppler-0.18",
                "gir1.2-gstreamer-1.0",
                "gir1.2-gst-plugins-base-1.0",
                "gstreamer1.0-plugins-good",
                "gstreamer1.0-gtk3",
            }.issubset(_split_deps(fields.get("Recommends", "")))
        )
        self.assertTrue(
            {"gstreamer1.0-plugins-bad", "gstreamer1.0-libav"}.issubset(
                _split_deps(fields.get("Suggests", ""))
            )
        )

    def test_contents_layout_exclusions_and_modes(self) -> None:
        proc = _run(["dpkg-deb", "--contents", str(self.deb_path)])
        self.assertEqual(proc.returncode, 0, proc.stderr)

        paths: set[str] = set()
        symlinks: dict[str, str] = {}
        for line in proc.stdout.splitlines():
            parts = line.split(None, 5)
            self.assertEqual(len(parts), 6, line)
            mode, entry = parts[0], parts[5]
            if " -> " in entry:
                path, target = entry.split(" -> ", 1)
                symlinks[path] = target
            else:
                path = entry
            paths.add(path)

            segments = set(path.strip("/").split("/"))
            self.assertTrue(segments.isdisjoint(FORBIDDEN_PATH_SEGMENTS), path)
            self.assertFalse(path.endswith((".pyc", ".po")), path)
            self.assertNotIn("PRIVATE KEY", path)

            if mode.startswith("d"):
                self.assertEqual(mode, "drwxr-xr-x", line)
            elif mode.startswith("-"):
                self.assertEqual(mode, "-rw-r--r--", line)

        for required in (
            "./usr/share/nemo-miller-columns/nemo_miller_columns.py",
            "./usr/share/nemo-miller-columns/miller/pdf_worker.py",
            "./usr/share/nemo-miller-columns/translations/pt/LC_MESSAGES/miller.mo",
            "./usr/share/nemo-miller-columns/translations/it/LC_MESSAGES/miller.mo",
            "./usr/share/doc/nemo-miller-columns/copyright",
        ):
            with self.subTest(required=required):
                self.assertIn(required, paths)

        self.assertEqual(
            symlinks.get("./usr/share/nemo-python/extensions/nemo_miller_columns.py"),
            "../../nemo-miller-columns/nemo_miller_columns.py",
        )

    def test_control_scripts_and_md5sums(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mc-deb-ctrl-") as tmp:
            ctrl_dir = Path(tmp)
            proc = _run(["dpkg-deb", "-e", str(self.deb_path), str(ctrl_dir)])
            self.assertEqual(proc.returncode, 0, proc.stderr)

            expected_modes = {
                "control": 0o644,
                "md5sums": 0o644,
                "postinst": 0o755,
                "prerm": 0o755,
            }
            for filename, expected_mode in expected_modes.items():
                actual_mode = stat.S_IMODE((ctrl_dir / filename).stat().st_mode)
                self.assertEqual(actual_mode, expected_mode, f"{filename}: {oct(actual_mode)}")

            for script_name in ("postinst", "prerm"):
                content = (ctrl_dir / script_name).read_text(encoding="utf-8")
                for forbidden in ("$HOME", "/home", ".config", ".local/share", "gsettings", "nemo -q"):
                    with self.subTest(script=script_name, forbidden=forbidden):
                        self.assertNotIn(forbidden, content)

            md5_lines = (ctrl_dir / "md5sums").read_text(encoding="utf-8").splitlines()
            self.assertTrue(md5_lines)
            rel_paths: list[str] = []
            for line in md5_lines:
                digest, rel_path = line.split("  ", 1)
                self.assertRegex(digest, r"^[0-9a-f]{32}$")
                self.assertFalse(rel_path.startswith("DEBIAN/"), rel_path)
                rel_paths.append(rel_path)
            self.assertEqual(rel_paths, sorted(rel_paths))

    def test_clean_extracted_import_smoke(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mc-deb-extract-") as tmp:
            root = Path(tmp)
            proc = _run(["dpkg-deb", "-x", str(self.deb_path), str(root)])
            self.assertEqual(proc.returncode, 0, proc.stderr)

            smoke_code = (
                "import importlib.util, pathlib, sys\n"
                "root = pathlib.Path(sys.argv[1]).resolve()\n"
                "repo = pathlib.Path(sys.argv[2]).resolve()\n"
                "assert str(repo) not in sys.path, sys.path\n"
                "ext = root / 'usr/share/nemo-python/extensions/nemo_miller_columns.py'\n"
                "spec = importlib.util.spec_from_file_location('nemo_miller_columns', ext)\n"
                "mod = importlib.util.module_from_spec(spec)\n"
                "try:\n"
                "    spec.loader.exec_module(mod)\n"
                "except RuntimeError as exc:\n"
                "    if 'display' in str(exc).lower():\n"
                "        print('SKIP_DISPLAY:' + str(exc))\n"
                "        raise SystemExit(0)\n"
                "    raise\n"
                "import miller, miller.i18n, miller.ui.preview\n"
                "expected_pkg = root / 'usr/share/nemo-miller-columns/miller'\n"
                "assert pathlib.Path(miller.__file__).resolve().is_relative_to(expected_pkg), miller.__file__\n"
                "assert miller.__version__ == sys.argv[3], miller.__version__\n"
                "miller.i18n.install(['pt'])\n"
                "assert miller.i18n._('Empty folder') == 'Pasta vazia', miller.i18n._('Empty folder')\n"
                "miller.i18n.install(['it'])\n"
                "assert miller.i18n._('Empty folder') == 'Cartella vuota', miller.i18n._('Empty folder')\n"
                "worker = pathlib.Path(miller.ui.preview._PDF_WORKER).resolve()\n"
                "assert worker == expected_pkg / 'pdf_worker.py', worker\n"
                "assert worker.is_file(), worker\n"
                "print('OK')\n"
            )
            smoke = _run(
                ["python3", "-I", "-c", smoke_code, str(root), str(REPO_ROOT), EXPECTED_VERSION],
                cwd=root,
                env={"PYTHONPATH": None},
            )
            self.assertEqual(smoke.returncode, 0, smoke.stderr or smoke.stdout)
            out = smoke.stdout.strip()
            if out.startswith("SKIP_DISPLAY:"):
                self.skipTest(out.removeprefix("SKIP_DISPLAY:"))
            self.assertEqual(out, "OK")


class AptRepoTests(unittest.TestCase):
    """Exercises signing, verification, tamper rejection, immutability, and APT upgrades."""

    @classmethod
    def setUpClass(cls) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="mc-apt-test-")
        cls.addClassCleanup(tmp.cleanup)
        cls.work_dir = Path(tmp.name)

        cls.deb_dir = cls.work_dir / "deb"
        cls.deb_1_1_0 = _build_deb(cls.deb_dir)
        cls.gnupg_home = _create_isolated_gnupg_home(cls.addClassCleanup)
        _generate_ephemeral_signing_key(cls.gnupg_home)

        # Matches the first GitHub Release where no prior .deb assets exist yet.
        empty_existing = cls.work_dir / "existing-empty"
        empty_existing.mkdir()
        cls.site_dir = cls.work_dir / "site"
        proc = _run(
            [
                "python3",
                str(RELEASE_SCRIPT),
                "build-apt-repo",
                "--deb",
                str(cls.deb_1_1_0),
                "--existing-debs-dir",
                str(empty_existing),
                "--output-dir",
                str(cls.site_dir),
            ],
            cwd=REPO_ROOT,
            env=_release_env({"GNUPGHOME": str(cls.gnupg_home)}),
        )
        if proc.returncode != 0:
            raise AssertionError(f"build-apt-repo failed: {proc.stderr or proc.stdout}")

    def test_missing_signing_key_fails_closed(self) -> None:
        empty_gnupg = _create_isolated_gnupg_home(self.addCleanup)
        with tempfile.TemporaryDirectory(prefix="mc-apt-nokey-") as tmp:
            out_dir = Path(tmp) / "pages-site"
            proc = _run(
                [
                    "python3",
                    str(RELEASE_SCRIPT),
                    "build-apt-repo",
                    "--deb",
                    str(self.deb_1_1_0),
                    "--output-dir",
                    str(out_dir),
                ],
                cwd=REPO_ROOT,
                env=_release_env({"GNUPGHOME": str(empty_gnupg)}),
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(out_dir.exists())

    def test_signed_repo_artifacts_and_gpgv(self) -> None:
        apt_dir = self.site_dir / "apt"
        verify = _run(
            ["python3", str(RELEASE_SCRIPT), "verify-apt-repo", "--apt-dir", str(apt_dir)],
            cwd=REPO_ROOT,
        )
        self.assertEqual(verify.returncode, 0, verify.stderr or verify.stdout)

        for required in (
            self.site_dir / ".nojekyll",
            self.site_dir / "index.html",
            apt_dir / "KEY.gpg",
            apt_dir / "KEY.asc",
            apt_dir / "dists" / "stable" / "main" / "binary-all" / "Packages",
            apt_dir / "dists" / "stable" / "main" / "binary-all" / "Packages.gz",
        ):
            with self.subTest(path=required.relative_to(self.site_dir)):
                self.assertTrue(required.is_file())

        gpgv_home = _create_isolated_gnupg_home(self.addCleanup)
        key_gpg = apt_dir / "KEY.gpg"
        release_file = apt_dir / "dists" / "stable" / "Release"
        release_gpg = apt_dir / "dists" / "stable" / "Release.gpg"
        inrelease = apt_dir / "dists" / "stable" / "InRelease"

        detached = _run(
            ["gpgv", "--homedir", str(gpgv_home), "--keyring", str(key_gpg), str(release_gpg), str(release_file)]
        )
        self.assertEqual(detached.returncode, 0, detached.stderr)
        inline = _run(["gpgv", "--homedir", str(gpgv_home), "--keyring", str(key_gpg), str(inrelease)])
        self.assertEqual(inline.returncode, 0, inline.stderr)

        for path in self.site_dir.rglob("*"):
            if path.is_file() and not path.is_symlink():
                self.assertNotIn(b"PRIVATE KEY", path.read_bytes(), str(path))

        index_html = (self.site_dir / "index.html").read_text(encoding="utf-8")
        for expected in (
            "./install.sh --uninstall",
            "sudo install -d -m 0755 /etc/apt/keyrings",
            "sudo chmod 0644 /etc/apt/keyrings/nemo-miller-columns.gpg",
            "arch=all signed-by=/etc/apt/keyrings/nemo-miller-columns.gpg",
            GENERIC_APT_URL,
            GENERIC_HOMEPAGE,
        ):
            with self.subTest(index_html=expected):
                self.assertIn(expected, index_html)
        self.assertNotIn("/usr/share/keyrings/", index_html)

    def test_apt_update_and_policy(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mc-apt-client-") as tmp:
            opts, _, _ = _prepare_apt_sandbox(Path(tmp), self.site_dir / "apt")
            update = _run(["apt-get", *opts, "update"])
            self.assertEqual(update.returncode, 0, update.stderr or update.stdout)
            self.assertEqual(update.stderr, "")

            policy = _run(["apt-cache", *opts, "policy", PACKAGE_NAME])
            self.assertEqual(policy.returncode, 0, policy.stderr or policy.stdout)
            self.assertIn(f"Candidate: {EXPECTED_VERSION}", policy.stdout)

    def test_tampered_packages_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mc-apt-tamper-") as tmp:
            tampered_site = Path(tmp) / "site"
            shutil.copytree(self.site_dir, tampered_site)
            tampered_apt = tampered_site / "apt"
            packages = tampered_apt / "dists" / "stable" / "main" / "binary-all" / "Packages"
            raw = bytearray(packages.read_bytes())
            raw[0] ^= 0x01
            packages.write_bytes(bytes(raw))

            verify = _run(
                ["python3", str(RELEASE_SCRIPT), "verify-apt-repo", "--apt-dir", str(tampered_apt)],
                cwd=REPO_ROOT,
            )
            self.assertNotEqual(verify.returncode, 0)

            client_root = Path(tmp) / "client"
            opts, _, _ = _prepare_apt_sandbox(client_root, tampered_apt)
            update = _run(["apt-get", *opts, "update"])
            self.assertNotEqual(update.returncode, 0)

    def test_verify_rejects_symlink_and_disguised_secret_key_asc(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mc-apt-symlink-") as tmp:
            apt_copy = Path(tmp) / "apt"
            shutil.copytree(self.site_dir / "apt", apt_copy)
            os.symlink("/etc/hostname", apt_copy / "sneaky-link")
            proc = _run(
                ["python3", str(RELEASE_SCRIPT), "verify-apt-repo", "--apt-dir", str(apt_copy)],
                cwd=REPO_ROOT,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("symlink", proc.stderr.lower())

        with tempfile.TemporaryDirectory(prefix="mc-apt-seckey-") as tmp:
            apt_copy = Path(tmp) / "apt"
            shutil.copytree(self.site_dir / "apt", apt_copy)
            exported = _run(
                ["gpg", "--batch", "--armor", "--export-secret-keys"],
                env={"GNUPGHOME": str(self.gnupg_home)},
            )
            self.assertEqual(exported.returncode, 0, exported.stderr)
            # Disguise the armor header so only OpenPGP packet inspection catches it.
            disguised = exported.stdout.replace("PRIVATE KEY BLOCK", "PUBLIC KEY BLOCK")
            self.assertNotIn("PRIVATE KEY", disguised)
            (apt_copy / "KEY.asc").write_text(disguised, encoding="utf-8")
            proc = _run(
                ["python3", str(RELEASE_SCRIPT), "verify-apt-repo", "--apt-dir", str(apt_copy)],
                cwd=REPO_ROOT,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("secret key packet", proc.stderr.lower())

    def test_immutability_rejects_duplicate_version(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mc-apt-immut-") as tmp:
            existing_dir = Path(tmp) / "existing"
            existing_dir.mkdir()
            shutil.copy2(self.deb_1_1_0, existing_dir / self.deb_1_1_0.name)
            out_dir = Path(tmp) / "site"

            proc = _run(
                [
                    "python3",
                    str(RELEASE_SCRIPT),
                    "build-apt-repo",
                    "--deb",
                    str(self.deb_1_1_0),
                    "--existing-debs-dir",
                    str(existing_dir),
                    "--output-dir",
                    str(out_dir),
                ],
                cwd=REPO_ROOT,
                env=_release_env({"GNUPGHOME": str(self.gnupg_home)}),
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(out_dir.exists())
            err = proc.stderr.lower()
            self.assertTrue("already exists" in err or "overwrite" in err, proc.stderr)

    def test_simulated_upgrade_1_1_0_to_1_1_1(self) -> None:
        cmp_proc = _run(["dpkg", "--compare-versions", "1.1.1", "gt", "1.1.0"])
        self.assertEqual(cmp_proc.returncode, 0)

        with tempfile.TemporaryDirectory(prefix="mc-apt-upgrade-") as tmp:
            root = Path(tmp)
            deb_1_1_1 = _build_deb(root / "v111", version="1.1.1")
            served_site = root / "served-site"
            shutil.copytree(self.site_dir, served_site)

            opts, sources_list, status_file = _prepare_apt_sandbox(root / "client", served_site / "apt")
            original_sources = sources_list.read_bytes()
            status_file.write_text(
                f"Package: {PACKAGE_NAME}\n"
                "Status: install ok installed\n"
                "Priority: optional\n"
                "Section: utils\n"
                "Architecture: all\n"
                "Version: 1.1.0\n\n",
                encoding="utf-8",
            )

            first_update = _run(["apt-get", *opts, "update"])
            self.assertEqual(first_update.returncode, 0, first_update.stderr or first_update.stdout)

            existing_dir = root / "existing"
            existing_dir.mkdir()
            shutil.copy2(self.deb_1_1_0, existing_dir / self.deb_1_1_0.name)
            staged_site = root / "staged-site"
            rebuild = _run(
                [
                    "python3",
                    str(RELEASE_SCRIPT),
                    "build-apt-repo",
                    "--deb",
                    str(deb_1_1_1),
                    "--existing-debs-dir",
                    str(existing_dir),
                    "--output-dir",
                    str(staged_site),
                ],
                cwd=REPO_ROOT,
                env=_release_env({"GNUPGHOME": str(self.gnupg_home)}),
            )
            self.assertEqual(rebuild.returncode, 0, rebuild.stderr or rebuild.stdout)

            # Replace the served tree at the same path to mirror GitHub Pages publishing.
            shutil.rmtree(served_site)
            os.replace(staged_site, served_site)

            second_update = _run(["apt-get", *opts, "update"])
            self.assertEqual(second_update.returncode, 0, second_update.stderr or second_update.stdout)
            self.assertEqual(sources_list.read_bytes(), original_sources)

            policy = _run(["apt-cache", *opts, "policy", PACKAGE_NAME])
            self.assertEqual(policy.returncode, 0, policy.stderr or policy.stdout)
            self.assertIn("Installed: 1.1.0", policy.stdout)
            self.assertIn("Candidate: 1.1.1", policy.stdout)


class ReleaseMetadataTests(unittest.TestCase):
    """Ensures release metadata is derived from env/context, never baked-in owner values."""

    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location("release_tool", RELEASE_SCRIPT)
        assert spec is not None and spec.loader is not None
        cls.release = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.release)

    def test_resolvers_derive_from_github_context(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "GITHUB_REPOSITORY": GENERIC_REPO,
                "GITHUB_REPOSITORY_OWNER": GENERIC_OWNER,
                "GITHUB_SERVER_URL": GENERIC_SERVER_URL,
                "RELEASE_MAINTAINER": "",
                "RELEASE_HOMEPAGE": "",
                "RELEASE_REPO_URL": "",
            },
            clear=False,
        ):
            self.assertEqual(self.release._resolve_maintainer(None), GENERIC_MAINTAINER)
            self.assertEqual(self.release._resolve_homepage(None), GENERIC_HOMEPAGE)
            self.assertEqual(self.release._resolve_repo_url(None), GENERIC_APT_URL)

    def test_resolvers_support_user_pages_repository(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "GITHUB_REPOSITORY": f"{GENERIC_OWNER}/{GENERIC_OWNER}.github.io",
                "GITHUB_REPOSITORY_OWNER": GENERIC_OWNER,
                "GITHUB_SERVER_URL": GENERIC_SERVER_URL,
                "RELEASE_MAINTAINER": "",
                "RELEASE_HOMEPAGE": "",
                "RELEASE_REPO_URL": "",
            },
            clear=False,
        ):
            self.assertEqual(
                self.release._resolve_repo_url(None),
                f"https://{GENERIC_OWNER}.github.io/apt",
            )
            self.assertEqual(
                self.release._resolve_homepage(None),
                f"{GENERIC_SERVER_URL}/{GENERIC_OWNER}/{GENERIC_OWNER}.github.io",
            )

    def test_resolvers_prefer_env_and_cli_overrides(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "RELEASE_MAINTAINER": "Example Packager <packager@example.invalid>",
                "RELEASE_HOMEPAGE": "https://example.invalid/project/",
                "RELEASE_REPO_URL": "https://packages.example.invalid/apt/",
                "GITHUB_REPOSITORY": "some-other/repo",
                "GITHUB_REPOSITORY_OWNER": "some-other",
                "GITHUB_SERVER_URL": GENERIC_SERVER_URL,
            },
            clear=False,
        ):
            self.assertEqual(
                self.release._resolve_maintainer(None),
                "Example Packager <packager@example.invalid>",
            )
            self.assertEqual(
                self.release._resolve_homepage(None),
                "https://example.invalid/project",
            )
            self.assertEqual(
                self.release._resolve_repo_url(None),
                "https://packages.example.invalid/apt",
            )
            self.assertEqual(
                self.release._resolve_repo_url("https://cli.example.invalid/apt"),
                "https://cli.example.invalid/apt",
            )

    def test_build_deb_fails_clearly_without_metadata_context(self) -> None:
        cleared_env: dict[str, str | None] = {
            "GITHUB_REPOSITORY": None,
            "GITHUB_REPOSITORY_OWNER": None,
            "GITHUB_SERVER_URL": None,
            "RELEASE_MAINTAINER": None,
            "RELEASE_HOMEPAGE": None,
            "RELEASE_REPO_URL": None,
        }
        with tempfile.TemporaryDirectory(prefix="mc-deb-noctx-") as tmp:
            out_dir = Path(tmp) / "out"
            proc = _run(
                ["python3", str(RELEASE_SCRIPT), "build-deb", "--output-dir", str(out_dir)],
                cwd=REPO_ROOT,
                env=cleared_env,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("maintainer", proc.stderr.lower())
            self.assertFalse(out_dir.exists())

            proc = _run(
                ["python3", str(RELEASE_SCRIPT), "build-deb", "--output-dir", str(out_dir)],
                cwd=REPO_ROOT,
                env={**cleared_env, "RELEASE_MAINTAINER": "Example <example@invalid.test>"},
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("homepage", proc.stderr.lower())
            self.assertFalse(out_dir.exists())

    def test_build_deb_uses_release_env_metadata(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mc-deb-envmeta-") as tmp:
            deb_path = _build_deb(
                Path(tmp),
                env={
                    "GITHUB_REPOSITORY": None,
                    "GITHUB_REPOSITORY_OWNER": None,
                    "GITHUB_SERVER_URL": None,
                    "RELEASE_MAINTAINER": "Example Packager <packager@example.invalid>",
                    "RELEASE_HOMEPAGE": "https://example.invalid/project",
                },
            )
            proc = _run(["dpkg-deb", "--field", str(deb_path)])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            fields = _parse_deb_fields(proc.stdout)
            self.assertEqual(
                fields.get("Maintainer"),
                "Example Packager <packager@example.invalid>",
            )
            self.assertEqual(fields.get("Homepage"), "https://example.invalid/project")


class WorkflowValidationTests(unittest.TestCase):
    """Validates triggers, least-privilege permissions, and safety guards in CI/release YAML."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.ci = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
        cls.release = yaml.safe_load(RELEASE_WORKFLOW.read_text(encoding="utf-8"))

    def test_ci_workflow_triggers_and_permissions(self) -> None:
        self.assertEqual(self.ci.get("permissions"), {"contents": "read"})
        on_cfg = _workflow_on(self.ci)
        self.assertIn("main", on_cfg["push"]["branches"])
        self.assertIn("main", on_cfg["pull_request"]["branches"])

    def test_release_workflow_triggers_and_permissions(self) -> None:
        self.assertEqual(_workflow_on(self.release), {"push": {"tags": ["v*"]}})
        self.assertEqual(self.release.get("permissions"), {})
        jobs = self.release["jobs"]
        self.assertEqual(jobs["build-and-verify"]["permissions"], {"contents": "read"})
        self.assertEqual(jobs["publish-release"]["permissions"], {"contents": "write"})
        self.assertEqual(
            jobs["deploy-pages"]["permissions"],
            {"pages": "write", "id-token": "write"},
        )

    def test_workflows_and_release_tooling_are_environment_agnostic(self) -> None:
        ci_text = CI_WORKFLOW.read_text(encoding="utf-8")
        release_text = RELEASE_WORKFLOW.read_text(encoding="utf-8")
        release_tool_text = RELEASE_SCRIPT.read_text(encoding="utf-8")

        workflow_forbidden = (
            "theoarena",
            "/home/",
            "/users/",
            "users.noreply.github.com",
            "private key",
        )
        for label, text in (("ci.yml", ci_text), ("release.yml", release_text)):
            lower = text.lower()
            for token in workflow_forbidden:
                with self.subTest(file=label, token=token):
                    self.assertNotIn(token, lower)
            for pattern in (
                r"gh[pousr]_[A-Za-z0-9]{20,}",
                r"github_pat_[A-Za-z0-9_]{20,}",
                r"BEGIN [A-Z ]*PRIVATE KEY",
            ):
                with self.subTest(file=label, pattern=pattern):
                    self.assertIsNone(re.search(pattern, text))

        for token in ("theoarena", "/home/", "/users/"):
            with self.subTest(file="packaging/release.py", token=token):
                self.assertNotIn(token, release_tool_text.lower())

        for var_name in ("RELEASE_MAINTAINER", "RELEASE_HOMEPAGE", "RELEASE_REPO_URL"):
            with self.subTest(var=var_name):
                self.assertIn(f"vars.{var_name}", release_text)
        for secret_name in (
            "APT_GPG_PRIVATE_KEY",
            "APT_GPG_PASSPHRASE",
            "GITHUB_TOKEN",
        ):
            with self.subTest(secret=secret_name):
                self.assertIn(f"secrets.{secret_name}", release_text)

    def test_no_inline_expressions_in_run_blocks(self) -> None:
        for label, workflow in (("ci.yml", self.ci), ("release.yml", self.release)):
            for job_name, job in workflow.get("jobs", {}).items():
                for idx, step in enumerate(job.get("steps", [])):
                    run_block = step.get("run")
                    if run_block is None:
                        continue
                    with self.subTest(workflow=label, job=job_name, step=step.get("name", idx)):
                        self.assertNotIn("${{", run_block)

    def test_release_workflow_required_guards_and_steps(self) -> None:
        jobs = self.release["jobs"]
        run_scripts = [
            step["run"]
            for job in jobs.values()
            for step in job.get("steps", [])
            if "run" in step
        ]
        combined_runs = "\n".join(run_scripts)

        self.assertTrue(
            any('if [ -z "$APT_GPG_PRIVATE_KEY" ]' in s and "exit 1" in s for s in run_scripts),
            "Missing fail-closed APT_GPG_PRIVATE_KEY guard",
        )
        for token in (
            "gh release view",
            "check-version",
            "build-deb",
            "build-apt-repo",
            "verify-apt-repo",
            "unset APT_GPG_PRIVATE_KEY",
            "unset APT_GPG_PASSPHRASE",
            "gpgconf --kill gpg-agent",
        ):
            with self.subTest(token=token):
                self.assertIn(token, combined_runs)

        for label, workflow in (("ci.yml", self.ci), ("release.yml", self.release)):
            for job_name, job in workflow.get("jobs", {}).items():
                for idx, step in enumerate(job.get("steps", [])):
                    uses = step.get("uses")
                    if not uses:
                        continue
                    with self.subTest(workflow=label, job=job_name, step=step.get("name", idx)):
                        self.assertRegex(uses, r"^[^@\s]+@[0-9a-f]{40}$")

        deploy_steps = jobs["deploy-pages"].get("steps", [])
        self.assertTrue(
            any(step.get("uses", "").startswith("actions/deploy-pages@") for step in deploy_steps)
        )
        for job_name, job in jobs.items():
            for step in job.get("steps", []):
                if step.get("uses", "").startswith("actions/configure-pages@"):
                    self.assertEqual(
                        job.get("permissions", {}).get("pages"),
                        "write",
                        f"configure-pages in {job_name} requires pages: write",
                    )


if __name__ == "__main__":
    unittest.main()
