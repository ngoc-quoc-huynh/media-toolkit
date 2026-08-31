"""Small, dependency-free terminal styling; redirected results stay plain."""

from __future__ import annotations

import os
import sys
from typing import Literal, TextIO

Tone = Literal["info", "success", "warning", "error"]
COLORS = {"info": "36", "success": "32", "warning": "33", "error": "31"}
OUTPUT_HELP = "Status colors are automatic in terminals; set NO_COLOR=1 to disable them."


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
