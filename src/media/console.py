"""Small, dependency-free terminal styling; redirected results stay plain."""

import math
import os
import shutil
import sys
import time
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Literal, TextIO

Tone = Literal["info", "success", "warning", "error"]
COLORS = {"info": "36", "success": "32", "warning": "33", "error": "31"}
OUTPUT_HELP = "Status colors are automatic in terminals; set NO_COLOR=1 to disable them."
BACKUP_HELP = "do not keep the original in backup/ beside the edited file"
DATE_HELP = "capture date/time (YYYY-MM-DD [HH:MM]; UTC for videos)"
# Usage and purpose of each command, shared by `media --help` and `media COMMAND --help`.
COMMANDS = {
    "inspect": ("FILE [--all] [--validate]", "Show the details of a photo or video."),
    "gps": ("FILE", "Show the GPS coordinates."),
    "validate": (
        "[FILE_OR_FOLDER] [--no-move-failed]",
        "Check files and move those that fail into failed/.",
    ),
    "fix": ("[FILE_OR_FOLDER] [--dry-run]", "Rename photos that have the wrong extension."),
    "gpsset": ("FILE LAT,LON", "Set the GPS coordinates, like -g."),
    "dateset": ("FILE DATE", "Set the capture date, like -d."),
    "tagadd": ("FILE TAG...", "Add tags, like -t."),
    "tagremove": ("FILE TAG...", "Remove tags, like -x."),
    "metadatacopy": ("SOURCE TARGET", "Copy details from one file to another, like -c."),
    "remux": (
        "[FILE_OR_FOLDER] [OUTPUT] [options]",
        "Let videos start before they fully load (faststart). Keeps the quality.",
    ),
    "hevc": (
        "[FILE_OR_FOLDER] [OUTPUT] [options]",
        "Make videos smaller by encoding them as HEVC (H.265).",
    ),
    "verify": ("SOURCE OUTPUT", "Compare a converted or edited file with its original."),
}


def interactive(stream: TextIO) -> bool:
    ci = os.environ.get("CI", "").lower()
    return (
        stream.isatty()
        and ci in {"", "0", "false", "no", "off"}
        and os.environ.get("TERM") not in {"dumb", "unknown"}
    )


def ansi_supported(stream: TextIO) -> bool:
    """Use Windows escape sequences only when the console has VT processing enabled."""
    if sys.platform != "win32":
        return True
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        handle = msvcrt.get_osfhandle(stream.fileno())
        mode = wintypes.DWORD()
        return bool(
            ctypes.windll.kernel32.GetConsoleMode(wintypes.HANDLE(handle), ctypes.byref(mode))
            and mode.value & 4
        )
    except AttributeError, OSError, ValueError:
        return False


def safe_text(value: str) -> str:
    """Escape control characters and undecodable bytes in filenames; keep all other text."""
    return "".join(
        repr(character)[1:-1] if unicodedata.category(character) in {"Cc", "Cs"} else character
        for character in value
    )


def terminal_width(stream: TextIO) -> int:
    try:
        columns = os.get_terminal_size(stream.fileno()).columns
    except AttributeError, OSError, ValueError:
        columns = shutil.get_terminal_size(fallback=(120, 24)).columns
    # Leave the last column free to avoid wrapping a progress line.
    return max(1, columns - 1)


def progress_prefix(stream: TextIO, width: int) -> str:
    """Clear the current line, including on legacy Windows consoles without VT support."""
    return "\x1b[2K\r" if ansi_supported(stream) else "\r" + " " * width + "\r"


def fit_text(value: str, width: int) -> str:
    """Clip plain text by terminal cells, keeping wide characters together."""
    used = 0
    result: list[str] = []
    for character in value:
        cells = (
            0
            if unicodedata.combining(character)
            else 2
            if unicodedata.east_asian_width(character) in {"W", "F"}
            else 1
        )
        if used + cells > width:
            break
        result.append(character)
        used += cells
    return "".join(result)


def styled(text: str, tone: Tone, stream: TextIO) -> str:
    if not interactive(stream) or os.environ.get("NO_COLOR") or not ansi_supported(stream):
        return text
    return f"\x1b[{COLORS[tone]}m{text}\x1b[0m"


def status(message: str, tone: Tone = "info", *, stderr: bool = False) -> None:
    stream = sys.stderr if stderr else sys.stdout
    # Preserve intentional line breaks in diagnostics while escaping other controls.
    message = "\n".join(safe_text(line) for line in message.split("\n"))
    label, separator, detail = message.partition(":")
    print(styled(label + separator, tone, stream) + detail, file=stream, flush=True)


def stage(message: str) -> None:
    if interactive(sys.stderr):
        status(fit_text(safe_text(message), terminal_width(sys.stderr)), stderr=True)


def format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


@contextmanager
def frame_progress(
    label: str, total_frames: int | None = None, duration_seconds: float | None = None
) -> Iterator[Callable[[int, float], None]]:
    """Report decoded frames at most once a second, without writing to redirected streams."""
    if not interactive(sys.stderr):
        yield lambda count, processed_seconds: None
        return
    started = last_update = time.monotonic()
    latest_count = 0
    latest_seconds = 0.0
    width = terminal_width(sys.stderr)

    def render(count: int, now: float) -> None:
        elapsed = max(0.0, now - started)
        processed = latest_seconds
        total: float | None = None
        if total_frames is not None and total_frames > 0:
            processed, total = count, total_frames
        elif (
            duration_seconds is not None
            and math.isfinite(duration_seconds)
            and duration_seconds > 0
        ):
            total = duration_seconds
        fraction = processed / total if total is not None else None
        remaining = (
            elapsed * max(0.0, total - processed) / processed
            if total is not None and processed > 0 and elapsed > 0
            else None
        )
        eta = format_elapsed(remaining) if remaining is not None else "--:--:--"
        parts = [f"{label}: eta {eta}"]
        frame_count = (
            f"frame {count}/{total_frames}"
            if total_frames is not None and total_frames > 0
            else f"frame {count}"
        )
        if len(parts[0]) > width or len(f"eta {eta} | {frame_count}") > width:
            parts = [f"eta {eta}"]
        if len(" | ".join((*parts, frame_count))) <= width:
            parts.append(frame_count)
        if fraction is not None:
            percentage = f"{min(100.0, 100 * fraction):.1f}%"
            if len(" | ".join((*parts, percentage))) <= width:
                parts.append(percentage)
        elapsed_text = f"elapsed {format_elapsed(elapsed)}"
        if len(" | ".join((*parts, elapsed_text))) <= width:
            parts.append(elapsed_text)
        print(
            progress_prefix(sys.stderr, width)
            + styled(fit_text(" | ".join(parts), width), "info", sys.stderr),
            end="",
            file=sys.stderr,
            flush=True,
        )

    def update(count: int, processed_seconds: float) -> None:
        nonlocal latest_count, latest_seconds, last_update
        latest_count = count
        latest_seconds = processed_seconds
        now = time.monotonic()
        if now - last_update >= 1:
            render(count, now)
            last_update = now

    render(0, started)
    try:
        yield update
    except BaseException:
        print(progress_prefix(sys.stderr, width), file=sys.stderr, flush=True)
        raise
    else:
        render(latest_count, time.monotonic())
        print(file=sys.stderr, flush=True)
