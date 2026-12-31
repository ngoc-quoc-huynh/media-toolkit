"""FFprobe calls, output parsing, and probe-field readers."""

import hashlib
import json
import math
import re
import shlex
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from .console import frame_progress
from .core import TOOL_READ_TIMEOUT, MediaError, require_tool, run
from .mp4 import stream_rotation

TIMING_ROUNDING_TOLERANCE = 0.002
MAX_HEVC_REORDERED_FRAMES = 16
FFPROBE_COMPACT_FORMAT = "compact=p=0:nk=0"


@dataclass(frozen=True, slots=True)
class FrameTiming:
    timestamp: float
    duration: float
    interlaced: bool | None = None


@dataclass(frozen=True)
class FrameTimingProof:
    endpoint_delta: float
    source_final_duration: float
    source_final_timestamp: float = 0.0
    target_final_timestamp: float = 0.0
    target_final_duration: float = 0.0


@dataclass(frozen=True)
class HevcDurationProof:
    stream_delta: float
    format_delta: float


@dataclass(frozen=True)
class VideoPacketTiming:
    decode_duration: float
    presentation_endpoint: float


@dataclass(frozen=True)
class PacketDigest:
    count: int
    sha256: str
    trailing_discard_duration: int


@dataclass
class PacketTimingState:
    first_dts: float | None = None
    final_decode_endpoint: float | None = None
    final_presentation_endpoint: float | None = None
    malformed: bool = False

    def consume(self, raw_line: str) -> None:
        fields = compact_fields(raw_line)
        if fields is None:
            self.malformed = True
            return
        pts = numeric_time(fields.get("pts_time"))
        dts = numeric_time(fields.get("dts_time"))
        duration = numeric_time(fields.get("duration_time"))
        if pts is None or dts is None or duration is None or duration <= 0:
            self.malformed = True
            return
        self.first_dts = dts if self.first_dts is None else min(self.first_dts, dts)
        self.final_decode_endpoint = _latest_endpoint(self.final_decode_endpoint, dts + duration)
        self.final_presentation_endpoint = _latest_endpoint(
            self.final_presentation_endpoint, pts + duration
        )

    def result(self, path: Path) -> VideoPacketTiming:
        if (
            self.malformed
            or self.first_dts is None
            or self.final_decode_endpoint is None
            or self.final_presentation_endpoint is None
        ):
            raise MediaError(f"ffprobe returned malformed packet timing data for {path}")
        decode_duration = self.final_decode_endpoint - self.first_dts
        if not math.isfinite(decode_duration) or decode_duration <= 0:
            raise MediaError(f"Malformed video packet duration: {path}")
        return VideoPacketTiming(decode_duration, self.final_presentation_endpoint)


@dataclass
class RemuxPacketState:
    positions: dict[int, int]
    counts: list[int]
    digests: list[Any]
    trailing_discards: list[int]
    malformed: bool = False

    @classmethod
    def create(cls, indexes: Sequence[int]) -> RemuxPacketState:
        return cls(
            positions={index: position for position, index in enumerate(indexes)},
            counts=[0] * len(indexes),
            digests=[hashlib.sha256() for _ in indexes],
            trailing_discards=[0] * len(indexes),
        )

    def consume(self, raw_line: str) -> None:
        malformed, parsed = _parse_remux_packet(raw_line, self.positions)
        if malformed:
            self.malformed = True
            return
        if parsed is None:
            return
        position, fields, duration, discarded = parsed
        self.counts[position] += 1
        self.digests[position].update(fields.encode())
        self.digests[position].update(b"\n")
        self.trailing_discards[position] = (
            self.trailing_discards[position] + duration if discarded else 0
        )

    def result(self, path: Path) -> tuple[PacketDigest, ...]:
        if self.malformed:
            raise MediaError(f"ffprobe returned malformed packet data for {path}")
        return tuple(
            PacketDigest(count, digest.hexdigest(), trailing_discard)
            for count, digest, trailing_discard in zip(
                self.counts, self.digests, self.trailing_discards, strict=True
            )
        )


def compact_fields(raw_line: str) -> dict[str, str] | None:
    fields: dict[str, str] = {}
    for item in raw_line.rstrip("\r\n").split("|"):
        if "=" not in item:
            return None
        key, value = item.split("=", 1)
        if key in fields:
            return None
        fields[key] = value
    return fields


def _latest_endpoint(current: float | None, candidate: float) -> float:
    return candidate if current is None else max(current, candidate)


def _parse_remux_packet(
    raw_line: str, positions: dict[int, int]
) -> tuple[bool, tuple[int, str, int, bool] | None]:
    line = raw_line.rstrip("\r\n")
    match = re.match(r"stream_index=(\d+)\|(.*)", line)
    if match is None:
        return True, None
    stream_index = int(match.group(1))
    if stream_index not in positions:
        return False, None
    fields = match.group(2)
    duration_match = re.search(r"(?:^|\|)duration=(\d+)(?:\||$)", fields)
    flags_match = re.search(r"(?:^|\|)flags=([^|]*)(?:\||$)", fields)
    valid = (
        re.search(r"(?:^|\|)pts=-?\d+(?:\||$)", fields) is not None
        and re.search(r"(?:^|\|)dts=-?\d+(?:\||$)", fields) is not None
        and duration_match is not None
        and flags_match is not None
        and re.search(r"(?:^|\|)data_hash=SHA512/256:[0-9a-f]{64}(?:\||$)", fields) is not None
    )
    if not valid:
        return True, None
    assert duration_match is not None and flags_match is not None
    return (
        False,
        (
            positions[stream_index],
            fields,
            int(duration_match.group(1)),
            "D" in flags_match.group(1),
        ),
    )


def parse_video_frame_timing(frame: Any, position: int, path: Path) -> FrameTiming:
    if not isinstance(frame, dict):
        raise MediaError(f"Malformed video frame {position}: {path}")
    timestamp = numeric_time(frame.get("best_effort_timestamp_time"))
    duration = numeric_time(frame.get("duration_time"))
    if timestamp is None or duration is None or duration <= 0:
        raise MediaError(f"Malformed video frame timing at frame {position}: {path}")
    interlaced = frame.get("interlaced_frame")
    return FrameTiming(
        timestamp,
        duration,
        interlaced == "1" if interlaced in ("0", "1") else None,
    )


def progressive_hevc_stream(
    stream: dict[str, Any], frames: Sequence[FrameTiming] | None = None
) -> dict[str, Any]:
    field_order = stream.get("field_order")
    if field_order == "progressive":
        return stream
    if field_order not in (None, "unknown") or frames is None:
        raise MediaError(
            "The HEVC preset refuses interlaced or unknown field order: "
            f"{field_order or 'unknown'}."
        )
    if not frames:
        raise MediaError("Could not verify progressive field order: no decoded video frames.")
    if stream.get("nb_frames") is not None and frame_count(stream["nb_frames"]) != len(frames):
        raise MediaError("Could not verify progressive field order: decoded frame count differs.")
    for position, frame in enumerate(frames):
        if frame.interlaced is not False:
            raise MediaError(
                "Could not verify progressive field order: "
                f"frame {position} is interlaced or has unknown interlace flags."
            )
    return {**stream, "field_order": "progressive"}


def frame_scan_duration(data: dict[str, Any]) -> float | None:
    stream = video_streams(data)[0]
    for value in (stream.get("duration"), data.get("format", {}).get("duration")):
        duration = numeric_time(value)
        if duration is not None and duration > 0:
            return duration
    return None


def read_probe_lines(
    command: Sequence[str], consume: Callable[[str], None], *, reject_diagnostics: bool = False
) -> None:
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as diagnostics:
        try:
            process = subprocess.Popen(
                command,
                text=True,
                encoding="utf-8",
                errors="strict",
                stdout=subprocess.PIPE,
                stderr=diagnostics,
            )
        except OSError as error:
            raise MediaError(f"Could not run {command[0]}: {error}") from error

        assert process.stdout is not None
        try:
            for raw_line in process.stdout:
                consume(raw_line)
            returncode = process.wait()
        except BaseException as error:
            process.stdout.close()
            if process.poll() is None:
                process.kill()
            process.wait()
            if isinstance(error, UnicodeError):
                raise MediaError(f"Invalid UTF-8 output from {command[0]}") from error
            raise
        process.stdout.close()
        diagnostics.seek(0)
        detail = diagnostics.read().strip()
    if returncode:
        raise MediaError(
            f"Command failed ({returncode}): {shlex.join(command)}"
            + (f"\n{detail}" if detail else "")
        )
    if reject_diagnostics and detail:
        raise MediaError(f"Could not reliably decode video frames for {command[-1]}: {detail}")


def stream_indexes(data: dict[str, Any]) -> tuple[int, ...]:
    indexes: list[int] = []
    for position, stream in enumerate(data.get("streams", [])):
        value = stream.get("index")
        if isinstance(value, bool):
            raise MediaError(f"Malformed stream index at position {position}")
        try:
            index = int(value)
        except (TypeError, ValueError) as error:
            raise MediaError(f"Malformed stream index at position {position}") from error
        if index < 0 or index in indexes:
            raise MediaError(f"Malformed stream index at position {position}")
        indexes.append(index)
    return tuple(indexes)


def copied_stream_packet_spec(
    source: dict[str, Any], target: dict[str, Any]
) -> tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...]] | None:
    source_streams = list(source.get("streams", []))
    target_streams = list(target.get("streams", []))
    if len(source_streams) != len(target_streams) or any(
        source_stream.get("codec_type") != target_stream.get("codec_type")
        for source_stream, target_stream in zip(source_streams, target_streams, strict=True)
    ):
        return None
    source_indexes = stream_indexes(source)
    target_indexes = stream_indexes(target)
    positions = tuple(
        position
        for position, stream in enumerate(source_streams)
        if stream.get("codec_type") != "video"
    )
    return (
        positions,
        tuple(source_indexes[position] for position in positions),
        tuple(target_indexes[position] for position in positions),
    )


def is_codecless_data_stream(stream: dict[str, Any]) -> bool:
    """FFmpeg reads these data tracks (e.g. tmcd, GoPro fdsc) but cannot write them to MP4."""
    return stream.get("codec_type") == "data" and not stream.get("codec_name")


def codecless_data_streams(data: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    return tuple(item for item in data.get("streams", []) if is_codecless_data_stream(item))


def without_codecless_data_streams(data: dict[str, Any]) -> dict[str, Any]:
    streams = [item for item in data.get("streams", []) if not is_codecless_data_stream(item)]
    return {**data, "streams": streams}


def track_number_map(source: dict[str, Any], target: dict[str, Any]) -> dict[int, int] | None:
    """Map 1-based source track numbers to output tracks after codecless tracks were dropped.

    Copied streams keep their relative order. A codecless output track (FFmpeg's rebuilt tmcd)
    pairs with an unused source track of the same tag; dropped source tracks are omitted.
    """
    source_streams = list(source.get("streams", []))
    if not codecless_data_streams(source):
        return None
    numbered = list(enumerate(source_streams, 1))
    kept = iter(n for n, item in numbered if not is_codecless_data_stream(item))
    unused = [n for n, item in numbered if is_codecless_data_stream(item)]
    mapping: dict[int, int] = {}
    for number, item in enumerate(target.get("streams", []), 1):
        if not is_codecless_data_stream(item):
            if (source_number := next(kept, None)) is not None:
                mapping[source_number] = number
            continue
        tag = item.get("codec_tag_string")
        source_number = next(
            (n for n in unused if source_streams[n - 1].get("codec_tag_string") == tag), None
        )
        if source_number is None:
            raise MediaError(f"Unexpected codecless data track in output: #{number - 1} {tag}")
        unused.remove(source_number)
        mapping[source_number] = number
    return mapping


def video_stream(data: dict[str, Any]) -> dict[str, Any] | None:
    return next(iter(video_streams(data)), None)


def video_streams(data: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    return tuple(item for item in data.get("streams", []) if item.get("codec_type") == "video")


def effective_dimensions(stream: dict[str, Any]) -> tuple[int, int]:
    width, height = int(stream.get("width") or 0), int(stream.get("height") or 0)
    return (height, width) if round(abs(stream_rotation(stream))) % 180 == 90 else (width, height)


def sample_aspect_ratio(stream: dict[str, Any]) -> Fraction | None:
    value = stream.get("sample_aspect_ratio")
    if value is None:
        return None
    try:
        ratio = Fraction(str(value).replace(":", "/"))
    except ValueError, ZeroDivisionError:
        return None
    return ratio if ratio > 0 else None


def numeric_time(value: Any) -> float | None:
    try:
        result = float(value)
    except TypeError, ValueError:
        return None
    return result if math.isfinite(result) else None


def time_base_seconds(value: Any) -> float | None:
    try:
        result = float(Fraction(str(value)))
    except ValueError, ZeroDivisionError:
        return None
    return result if math.isfinite(result) and result > 0 else None


def frame_count(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        result = int(str(value))
    except TypeError, ValueError:
        return None
    return result if result >= 0 else None


def frame_rate(stream: dict[str, Any]) -> float | None:
    try:
        rate = Fraction(str(stream.get("avg_frame_rate")))
    except ValueError, ZeroDivisionError:
        return None
    return float(rate) if rate > 0 else None


def stream_timing_tolerance(
    source_stream: dict[str, Any],
    target_stream: dict[str, Any],
    *,
    maximum: float | None = None,
) -> float:
    time_bases = (
        time_base_seconds(source_stream.get("time_base")),
        time_base_seconds(target_stream.get("time_base")),
    )
    candidates = (
        TIMING_ROUNDING_TOLERANCE,
        *(value for value in time_bases if value is not None),
    )
    tolerance = max(candidates)
    return tolerance if maximum is None else min(tolerance, maximum)


def chapter_time(chapter: dict[str, Any], field: str) -> float | None:
    timestamp = numeric_time(chapter.get(f"{field}_time"))
    if timestamp is not None:
        return timestamp
    value = numeric_time(chapter.get(field))
    time_base = time_base_seconds(chapter.get("time_base"))
    if value is None or time_base is None:
        return None
    return value * time_base


def probe(path: Path) -> dict[str, Any]:
    output = run(
        [
            require_tool("ffprobe"),
            "-v",
            "error",
            "-show_format",
            "-show_streams",
            "-show_chapters",
            "-show_data_hash",
            "sha256",
            "-of",
            "json",
            str(path),
        ],
        timeout=TOOL_READ_TIMEOUT,
    ).stdout
    try:
        return json.loads(output)
    except json.JSONDecodeError as error:
        raise MediaError(f"ffprobe returned invalid JSON for {path}: {error}") from error


def video_frame_timings(
    path: Path,
    *,
    label: str = "Scanning video frames",
    total_frames: int | None = None,
    duration_seconds: float | None = None,
) -> tuple[FrameTiming, ...]:
    timings: list[FrameTiming] = []

    def consume(line: str) -> None:
        # Empty, deliberately excluded side-data sections leave trailing separators.
        fields = compact_fields(line.rstrip("\r\n").rstrip("|"))
        timing = parse_video_frame_timing(fields, len(timings), path)
        if timings and timing.timestamp <= timings[-1].timestamp:
            raise MediaError(f"Non-increasing video timestamp at frame {len(timings)}: {path}")
        timings.append(timing)
        report_progress(len(timings), timing.timestamp - timings[0].timestamp + timing.duration)

    with frame_progress(label, total_frames, duration_seconds) as report_progress:
        read_probe_lines(
            [
                require_tool("ffprobe"),
                "-v",
                "error",
                # FFprobe decodes with one thread unless told to use all cores.
                "-threads",
                "0",
                "-select_streams",
                "v:0",
                "-show_frames",
                "-show_entries",
                "frame=best_effort_timestamp_time,duration_time,interlaced_frame:frame_side_data=",
                "-of",
                FFPROBE_COMPACT_FORMAT,
                str(path),
            ],
            consume,
            reject_diagnostics=True,
        )
        if not timings:
            raise MediaError(f"Could not verify video frame timing: {path}")
    return tuple(timings)


def hevc_frame_probe(
    path: Path, data: dict[str, Any], *, label: str = "Scanning video frames"
) -> tuple[dict[str, Any], tuple[FrameTiming, ...]]:
    if len(video_streams(data)) != 1:
        return data, ()
    frames = video_frame_timings(
        path,
        label=label,
        total_frames=frame_count(video_streams(data)[0].get("nb_frames")),
        duration_seconds=frame_scan_duration(data),
    )
    return {
        **data,
        "streams": [
            progressive_hevc_stream(stream, frames)
            if stream.get("codec_type") == "video"
            else stream
            for stream in data.get("streams", [])
        ],
    }, frames


def video_packet_timing(path: Path) -> VideoPacketTiming:
    state = PacketTimingState()
    read_probe_lines(
        [
            require_tool("ffprobe"),
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_packets",
            "-show_entries",
            "packet=pts_time,dts_time,duration_time",
            "-of",
            FFPROBE_COMPACT_FORMAT,
            str(path),
        ],
        state.consume,
    )
    return state.result(path)


def remux_packet_digests(
    path: Path, indexes: Sequence[int], *, stream_specifier: str | None = None
) -> tuple[PacketDigest, ...]:
    if stream_specifier is None and len(indexes) == 1:
        stream_specifier = str(indexes[0])
    command = [
        require_tool("ffprobe"),
        "-v",
        "error",
        "-show_packets",
        "-show_entries",
        "packet=stream_index,pts,dts,duration,flags,data_hash:packet_side_data",
        "-show_data_hash",
        "SHA512/256",  # As strong as SHA-256 and faster in FFmpeg's portable code.
        "-of",
        FFPROBE_COMPACT_FORMAT,
        *(["-select_streams", stream_specifier] if stream_specifier is not None else []),
        str(path),
    ]
    state = RemuxPacketState.create(indexes)
    read_probe_lines(command, state.consume)
    return state.result(path)
