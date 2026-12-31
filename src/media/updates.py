"""Find new releases on GitHub and install them into a packaged build.

This module loads after every command, so functions import heavy modules only when needed.
"""

import os
import re
import sys
import time
from pathlib import Path

from . import VERSION_LABEL, __version__
from .console import interactive, status
from .core import RUNTIME, WINDOWS, MediaError, is_link, run

API = "https://api.github.com/repos/ngoc-quoc-huynh/media-toolkit/releases/latest"
RELEASES = "https://github.com/ngoc-quoc-huynh/media-toolkit/releases"
MACOS_ASSET = "media-toolkit-macos-arm64.tar.gz"
WINDOWS_ASSET = "media-toolkit-windows-x64-setup.exe"
ASSET = WINDOWS_ASSET if WINDOWS else MACOS_ASSET
LAST_CHECK = ".last-update-check"
DAY = 24 * 60 * 60


def _numbers(tag: str) -> tuple[int, ...]:
    match = re.fullmatch(r"v([0-9]+)\.([0-9]+)\.([0-9]+)", tag)
    if not match:
        raise ValueError(f"unexpected version {tag!r}")
    return tuple(map(int, match.groups()))


def latest() -> tuple[str, str] | None:
    """Return a newer version with the SHA-256 of its download, or None."""
    import json
    from http.client import HTTPException
    from urllib.request import urlopen

    try:
        with urlopen(API, timeout=3) as response:
            release = json.load(response)
        tag = release["tag_name"]
        newer = _numbers(tag) > _numbers(f"v{__version__}")
        digests = {asset["name"]: asset["digest"] for asset in release["assets"]}
    except (OSError, HTTPException, ValueError, LookupError, TypeError) as error:
        raise MediaError(f"Could not check GitHub for a new version: {error}") from error
    if not newer:
        return None
    digest = digests.get(ASSET) or ""
    if RUNTIME and not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise MediaError(f"The new version is not ready to install yet. See {RELEASES}")
    return tag.removeprefix("v"), digest


def download(version: str, digest: str, archive: Path) -> None:
    import hashlib
    from urllib.request import urlopen

    checksum = hashlib.sha256()
    with (
        urlopen(f"{RELEASES}/download/v{version}/{ASSET}", timeout=30) as response,
        archive.open("xb") as output,
    ):
        while chunk := response.read(1024 * 1024):
            checksum.update(chunk)
            output.write(chunk)
    if f"sha256:{checksum.hexdigest()}" != digest:
        raise MediaError("The download failed its SHA-256 check.")


def remove_old_runtimes(root: Path) -> None:
    """Keep the running version and any newer installation from another terminal."""
    import shutil

    package = "bin/Lib/media/updates.py" if WINDOWS else "lib/python*/media/updates.py"
    current = _numbers(f"v{__version__}")
    for old in root.glob("runtime-*"):
        try:
            version = _numbers("v" + old.name.removeprefix("runtime-"))
            if version < current and not is_link(old) and any(old.glob(package)):
                shutil.rmtree(old, ignore_errors=True)
        except ValueError, OSError:
            continue


def install(runtime: Path, version: str, digest: str) -> None:
    """Add the new version beside the running one, then switch to it as the last step."""
    import tarfile
    from http.client import HTTPException
    from tempfile import TemporaryDirectory

    root = runtime.parent
    try:
        with TemporaryDirectory(
            prefix=".update-", dir=None if WINDOWS else root, ignore_cleanup_errors=True
        ) as folder:
            archive = Path(folder) / ASSET
            download(version, digest, archive)
            if WINDOWS:
                run([str(archive), "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART"])
            else:
                with tarfile.open(archive) as bundle:
                    bundle.extractall(folder, filter="data")
                launcher = Path(folder) / "media"
                if run([str(launcher), "--version"]).stdout.strip() != f"Media Toolkit {version}":
                    raise MediaError("The download contains the wrong version.")
                name = f"runtime-{version}"
                staged = Path(folder) / name
                if not staged.is_dir() or is_link(staged):
                    raise MediaError("The download is missing the new runtime.")
                installed = root / name
                try:
                    staged.rename(installed)
                    launcher.replace(root / "media")
                except OSError, KeyboardInterrupt:
                    # Ctrl+C can arrive after either rename has already succeeded.
                    if not staged.exists() and launcher.exists():
                        installed.rename(staged)
                    raise
    except (OSError, HTTPException, tarfile.TarError, MediaError) as error:
        raise MediaError(f"Media Toolkit {__version__} is still installed: {error}") from error
    remove_old_runtimes(root)


def offer(version: str, digest: str) -> None:
    status(f"Update available: Media Toolkit {version}. You have {__version__}.")
    if RUNTIME is None:
        print("Pull the changes, then run: mise install && uv tool install . --force")
        return
    answer = ""
    if interactive(sys.stdin) and interactive(sys.stdout):
        try:
            answer = input("Install it now? [y/N] ")
        except EOFError, KeyboardInterrupt:
            print()
    if answer.strip().lower() not in {"y", "yes"}:
        print("Not installed. To install it later, run media --update in a terminal.")
        return
    status(f"Downloading: Media Toolkit {version}")
    install(RUNTIME, version, digest)
    status(f"Updated: Media Toolkit {version} is ready.", "success")


def update() -> None:
    if found := latest():
        offer(*found)
    else:
        status(f"{VERSION_LABEL} is up to date.", "success")


def daily_check() -> None:
    """Offer updates once a day in an interactive terminal."""
    if (
        RUNTIME is None
        or os.environ.get("MEDIA_NO_UPDATE_CHECK") == "1"
        or not all(stream and interactive(stream) for stream in (sys.stdin, sys.stdout, sys.stderr))
    ):
        return
    marker = RUNTIME.parent / LAST_CHECK
    try:
        if marker.exists() and 0 <= time.time() - marker.stat().st_mtime < DAY:
            return
        marker.touch()
        found = latest()
    except OSError, MediaError:
        return  # A failed check must not affect the command that just worked.
    if found:
        try:
            offer(*found)
        except (OSError, MediaError) as error:
            status(f"Warning: Update failed: {error}", "warning", stderr=True)
