"""Shared media types, path validation, and external-tool execution."""

import os
import shlex
import shutil
import stat
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

IMAGE_EXTENSIONS = {".heic", ".jpeg", ".jpg", ".png", ".webp"}
VIDEO_EXTENSIONS = {".m4v", ".mov", ".mp4"}
MEDIA_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS

# Upper bound for metadata reads whose work does not grow with decoding or rewriting the file.
# Writes, frame scans, faststart copies, and encodes stay unbounded.
TOOL_READ_TIMEOUT = 300.0
WINDOWS = os.name == "nt"
# The launcher of a packaged build sets this flag; the runtime folder holds Python and the tools.
PACKAGED = getattr(sys, "_media_runtime", False)
RUNTIME = Path(sys.executable).resolve().parent.parent if PACKAGED else None


class MediaError(RuntimeError):
    pass


def run(
    command: Sequence[str],
    *,
    capture: bool = True,
    check: bool = True,
    cwd: Path | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            list(command),
            check=False,
            text=True,
            encoding="utf-8",
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            cwd=cwd,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        # subprocess.run has already killed and reaped the child.
        raise MediaError(f"Timed out after {timeout:g}s: {shlex.join(command)}") from error
    except (OSError, UnicodeError) as error:
        raise MediaError(f"Could not run {command[0]}: {error}") from error
    if check and result.returncode:
        detail = (result.stderr or result.stdout or "").strip()
        raise MediaError(
            f"Command failed ({result.returncode}): {shlex.join(command)}"
            + (f"\n{detail}" if detail else "")
        )
    return result


def find_tool(name: str) -> str | None:
    """Packaged builds use only their own tools; source installs search PATH."""
    if RUNTIME is None:
        return shutil.which(name)
    tool = RUNTIME / "tools" / (f"{name}.exe" if WINDOWS else name)
    return str(tool) if tool.is_file() else None


def require_tool(name: str) -> str:
    path = find_tool(name)
    if path is not None:
        return path
    guidance = (
        "Repair or reinstall Media Toolkit."
        if RUNTIME is not None
        else "Install the project tools and run through mise, or add their directory to PATH."
    )
    raise MediaError(f"Required tool not found: {name}. {guidance}")


def is_link_stat(info: os.stat_result) -> bool:
    """Treat Windows junctions and other reparse points as links too."""
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def is_link(path: Path) -> bool:
    try:
        return is_link_stat(path.lstat())
    except FileNotFoundError:
        return False


def reject_reparse_parents(path: Path) -> None:
    """Do not let Windows junctions redirect writes outside the requested directory."""
    if WINDOWS:
        for parent in path.absolute().parents:
            if is_link(parent):
                raise MediaError(f"Refusing a reparse-point directory: {parent}")


def require_file(value: str | Path, label: str = "File") -> Path:
    path = Path(value).expanduser().resolve()
    if not path.is_file():
        raise MediaError(f"{label} not found: {path}")
    return path


def require_writable_file(value: str | Path, label: str = "File") -> Path:
    value_path = Path(value).expanduser()
    reject_reparse_parents(value_path)
    requested = value_path.parent.resolve() / value_path.name
    if is_link(requested):
        raise MediaError(f"Refusing a symbolic-link {label.lower()}: {requested}")
    if not requested.is_file():
        raise MediaError(f"{label} not found: {requested}")
    return requested


def media_kind(path: Path) -> str:
    if path.suffix.lower() in IMAGE_EXTENSIONS:
        return "image"
    if path.suffix.lower() in VIDEO_EXTENSIONS:
        return "video"
    raise MediaError(f"Unsupported media type: {path.suffix or '(no extension)'}")
