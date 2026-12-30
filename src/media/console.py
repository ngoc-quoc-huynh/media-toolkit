"""Small, dependency-free terminal styling; redirected results stay plain."""

import math
import os
import shutil
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Literal, TextIO

Tone = Literal["info", "success", "warning", "error"]
COLORS = {"info": "36", "success": "32", "warning": "33", "error": "31"}
OUTPUT_HELP = "Status colors are automatic in terminals; set NO_COLOR=1 to disable them."
BACKUP_HELP = "do not keep the original in backup/ beside the edited file"


def interactive(stream: TextIO) -> bool:
    return stream.isatty() and os.environ.get("TERM") not in {"dumb", "unknown"}


def styled(text: str, tone: Tone, stream: TextIO) -> str:
    if not interactive(stream) or os.environ.get("NO_COLOR"):
        return text
    return f"\x1b[{COLORS[tone]}m{text}\x1b[0m"


def status(message: str, tone: Tone = "info", *, stderr: bool = False) -> None:
    stream = sys.stderr if stderr else sys.stdout
    label, separator, detail = message.partition(":")
    print(styled(label + separator, tone, stream) + detail, file=stream, flush=True)


def stage(message: str) -> None:
    if interactive(sys.stderr):
        status(message, stderr=True)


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
    try:
        columns = os.get_terminal_size(sys.stderr.fileno()).columns
    except OSError, ValueError:
        columns = shutil.get_terminal_size(fallback=(120, 24)).columns
    width = max(1, columns - 1)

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
            "\x1b[2K\r" + styled(" | ".join(parts), "info", sys.stderr),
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
    finally:
        render(latest_count, time.monotonic())
        print(file=sys.stderr, flush=True)
