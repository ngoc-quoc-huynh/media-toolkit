"""Shared media types, path validation, and external-tool execution."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Sequence

IMAGE_EXTENSIONS = {".heic", ".jpeg", ".jpg", ".png", ".webp"}
VIDEO_EXTENSIONS = {".m4v", ".mov", ".mp4"}
MEDIA_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS


class MediaError(RuntimeError):
    pass


def run(
    command: Sequence[str], *, capture: bool = True, check: bool = True, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            list(command),
            check=False,
            text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            cwd=cwd,
        )
    except OSError as error:
        raise MediaError(f"Could not run {command[0]}: {error}") from error
    if check and result.returncode:
        detail = (result.stderr or result.stdout or "").strip()
        raise MediaError(
            f"Command failed ({result.returncode}): {shlex.join(command)}"
            + (f"\n{detail}" if detail else "")
        )
    return result


def require_tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise MediaError(f"Required command is not installed or not in PATH: {name}")
    return path


def require_file(value: str | Path, label: str = "File") -> Path:
    path = Path(value).expanduser().resolve()
    if not path.is_file():
        raise MediaError(f"{label} not found: {path}")
    return path


def require_writable_file(value: str | Path, label: str = "File") -> Path:
    value_path = Path(value).expanduser()
    requested = value_path.parent.resolve() / value_path.name
    if os.path.lexists(requested) and requested.is_symlink():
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
