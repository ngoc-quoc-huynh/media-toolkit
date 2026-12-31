"""Shared media types, path validation, and external-tool execution."""

import os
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


def unreadable(path: Path, reason: str = "") -> str:
    return (
        f"Could not read {path}. It may be damaged or incomplete{f' ({reason})' if reason else ''}."
    )


def tool_failure(command: Sequence[str], returncode: int, detail: str) -> str:
    """Name the tool, not its long command line, which no user typed."""
    message = f"{Path(command[0]).stem} failed (exit code {returncode})"
    return f"{message}:\n{detail}" if detail else f"{message}."


def exiftool_input(arguments: Sequence[str]) -> str:
    """One argument per line, escaped so that ExifTool reads back exactly the same text."""
    escapes = str.maketrans({"\\": r"\\", "\n": r"\n", "\r": r"\r"})
    return "".join(f"#[CSTR]{argument.translate(escapes)}\n" for argument in arguments)


def run(
    command: Sequence[str],
    *,
    capture: bool = True,
    check: bool = True,
    cwd: Path | None = None,
    timeout: float | None = None,
    failure: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a tool; `failure` explains to the user what a failed command means."""
    arguments, standard_input = list(command), None
    if WINDOWS and Path(command[0]).stem == "exiftool":
        # ExifTool reads its Windows command line in the system code page, but its input in UTF-8.
        arguments = [command[0], "-charset", "filename=utf8", "-@", "-"]
        standard_input = exiftool_input(command[1:])
    try:
        result = subprocess.run(
            arguments,
            input=standard_input,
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
        raise MediaError(f"Timed out after {timeout:g}s: {Path(command[0]).stem}") from error
    except (OSError, UnicodeError) as error:
        raise MediaError(f"Could not run {command[0]}: {error}") from error
    if check and result.returncode:
        detail = (result.stderr or result.stdout or "").strip()
        reason = tool_failure(command, result.returncode, detail)
        raise MediaError(f"{failure}\n{reason}" if failure else reason)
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
