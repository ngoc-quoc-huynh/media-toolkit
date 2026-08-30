"""Video probing, preservation verification, and fixed HEVC policy."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import hashlib
import json
import math
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
from typing import Any, Sequence

from .core import MediaError, media_kind, require_file, require_tool, run
from .metadata import (
    Overrides,
    apply_tag_changes,
    camera_values,
    capture_date,
    current_tags,
    date_values,
    exif_capture_date,
    exif_json,
    expected_gps_representations,
    gps_representations,
    gps_value,
    image_date_values,
    image_gps_values,
    is_expected_capture_date,
    parse_gps,
    xiaomi_metadata_values,
)
from .mp4 import (
    REMUX_ROTATIONS,
    canonical_display_matrix,
    display_matrix_values,
    mp4_layout,
    non_display_side_data,
    rotation_matches,
    stream_rotation,
    validate_display_matrix,
    validate_remux_rotation,
    validated_stream_rotation,
)

COLOR_FIELDS = (
    "color_range", "color_space", "color_transfer", "color_primaries",
    "chroma_location",
)
HEVC_COLOR_VALUES = {
    "color_range": frozenset({"unknown", "tv", "pc"}),
    "color_space": frozenset({
        "unknown", "gbr", "bt709", "fcc", "bt470bg", "smpte170m",
        "smpte240m", "ycgco", "ycgco-re", "ycgco-ro", "bt2020nc",
        "bt2020c", "smpte2085", "chroma-derived-nc", "chroma-derived-c",
        "ictcp", "ipt-c2",
    }),
    "color_transfer": frozenset({
        "unknown", "bt709", "bt470m", "bt470bg", "smpte170m", "smpte240m",
        "linear", "log100", "log316", "iec61966-2-4", "bt1361e",
        "iec61966-2-1", "bt2020-10", "bt2020-12", "smpte2084", "smpte428",
        "arib-std-b67", "vlog",
    }),
    "color_primaries": frozenset({
        "unknown", "bt709", "bt470m", "bt470bg", "smpte170m", "smpte240m",
        "film", "bt2020", "smpte428", "smpte431", "smpte432", "jedec-p22",
        "ebu3213", "vgamut",
    }),
    "chroma_location": frozenset({
        "unknown", "left", "center", "topleft", "top", "bottomleft", "bottom",
    }),
}
HEVC_CRF = 20
HEVC_PRESET = "slow"
HEVC_PIXEL_FORMAT = "yuv420p10le"

HEVC_SOURCE_PIXEL_FORMATS = frozenset({
    "gray", "gray9be", "gray9le", "gray10be", "gray10le",
    "nv12", "nv21", "p010be", "p010le",
    "yuv420p", "yuv420p9be", "yuv420p9le", "yuv420p10be", "yuv420p10le",
    "yuvj420p",
})
TIMING_ROUNDING_TOLERANCE = 0.002
MAX_HEVC_REORDERED_FRAMES = 16


@dataclass(frozen=True)
class FrameTiming:
    timestamp: float
    duration: float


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


def probe(path: Path) -> dict[str, Any]:
    output = run([
        require_tool("ffprobe"), "-v", "error", "-show_format", "-show_streams",
        "-show_chapters", "-show_data_hash", "sha256", "-of", "json", str(path),
    ]).stdout
    try:
        return json.loads(output)
    except json.JSONDecodeError as error:
        raise MediaError(f"ffprobe returned invalid JSON for {path}: {error}") from error


def video_frame_timings(path: Path) -> tuple[FrameTiming, ...]:
    output = run([
        require_tool("ffprobe"), "-v", "error", "-select_streams", "v:0",
        "-show_frames", "-show_entries",
        "frame=best_effort_timestamp_time,duration_time", "-of", "json", str(path),
    ]).stdout
    try:
        data = json.loads(output)
    except json.JSONDecodeError as error:
        raise MediaError(f"ffprobe returned invalid frame timing JSON for {path}: {error}") from error
    if not isinstance(data, dict):
        raise MediaError(f"ffprobe returned malformed frame timing data for {path}")
    frames = data.get("frames")
    if not isinstance(frames, list) or not frames:
        raise MediaError(f"Could not verify video frame timing: {path}")
    timings: list[FrameTiming] = []
    for position, frame in enumerate(frames):
        if not isinstance(frame, dict):
            raise MediaError(f"Malformed video frame {position}: {path}")
        timestamp = numeric_time(frame.get("best_effort_timestamp_time"))
        duration = numeric_time(frame.get("duration_time"))
        if timestamp is None or duration is None or duration <= 0:
            raise MediaError(f"Malformed video frame timing at frame {position}: {path}")
        if timings and timestamp <= timings[-1].timestamp:
            raise MediaError(f"Non-increasing video timestamp at frame {position}: {path}")
        timings.append(FrameTiming(timestamp, duration))
    return tuple(timings)


def video_packet_timing(path: Path) -> VideoPacketTiming:
    command = [
        require_tool("ffprobe"), "-v", "error", "-select_streams", "v:0",
        "-show_packets", "-show_entries", "packet=pts_time,dts_time,duration_time",
        "-of", "compact=p=0:nk=0", str(path),
    ]
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as diagnostics:
        try:
            process = subprocess.Popen(
                command,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdout=subprocess.PIPE,
                stderr=diagnostics,
            )
        except OSError as error:
            raise MediaError(f"Could not run {command[0]}: {error}") from error

        assert process.stdout is not None
        first_dts: float | None = None
        final_decode_endpoint: float | None = None
        final_presentation_endpoint: float | None = None
        malformed = False
        try:
            for raw_line in process.stdout:
                fields: dict[str, str] = {}
                for item in raw_line.rstrip("\r\n").split("|"):
                    if "=" not in item:
                        malformed = True
                        continue
                    key, value = item.split("=", 1)
                    if key in fields:
                        malformed = True
                    fields[key] = value
                pts = numeric_time(fields.get("pts_time"))
                dts = numeric_time(fields.get("dts_time"))
                duration = numeric_time(fields.get("duration_time"))
                if pts is None or dts is None or duration is None or duration <= 0:
                    malformed = True
                    continue
                first_dts = dts if first_dts is None else min(first_dts, dts)
                decode_endpoint = dts + duration
                presentation_endpoint = pts + duration
                final_decode_endpoint = (
                    decode_endpoint
                    if final_decode_endpoint is None
                    else max(final_decode_endpoint, decode_endpoint)
                )
                final_presentation_endpoint = (
                    presentation_endpoint
                    if final_presentation_endpoint is None
                    else max(final_presentation_endpoint, presentation_endpoint)
                )
        except BaseException:
            process.stdout.close()
            if process.poll() is None:
                process.kill()
            process.wait()
            raise
        process.stdout.close()
        returncode = process.wait()
        diagnostics.seek(0)
        detail = diagnostics.read().strip()
    if returncode:
        raise MediaError(
            f"Command failed ({returncode}): {shlex.join(command)}"
            + (f"\n{detail}" if detail else "")
        )
    if (
        malformed
        or first_dts is None
        or final_decode_endpoint is None
        or final_presentation_endpoint is None
    ):
        raise MediaError(f"ffprobe returned malformed packet timing data for {path}")
    decode_duration = final_decode_endpoint - first_dts
    if not math.isfinite(decode_duration) or decode_duration <= 0:
        raise MediaError(f"Malformed video packet duration: {path}")
    return VideoPacketTiming(decode_duration, final_presentation_endpoint)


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
        for source_stream, target_stream in zip(source_streams, target_streams)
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


def remux_packet_digests(
    path: Path, indexes: Sequence[int]
) -> tuple[PacketDigest, ...]:
    command = [
        require_tool("ffprobe"), "-v", "error", "-show_packets",
        "-show_entries",
        "packet=stream_index,pts,dts,duration,flags,data_hash:packet_side_data",
        "-show_data_hash", "sha256", "-of", "compact=p=0:nk=0", str(path),
    ]
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as diagnostics:
        try:
            process = subprocess.Popen(
                command,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdout=subprocess.PIPE,
                stderr=diagnostics,
            )
        except OSError as error:
            raise MediaError(f"Could not run {command[0]}: {error}") from error

        assert process.stdout is not None
        positions = {index: position for position, index in enumerate(indexes)}
        counts = [0] * len(indexes)
        digests = [hashlib.sha256() for _ in indexes]
        trailing_discards = [0] * len(indexes)
        malformed = False
        try:
            for raw_line in process.stdout:
                line = raw_line.rstrip("\r\n")
                match = re.match(r"stream_index=(\d+)\|(.*)", line)
                if match is None:
                    malformed = True
                    continue
                stream_index = int(match.group(1))
                if stream_index not in positions:
                    continue
                fields = match.group(2)
                duration_match = re.search(r"(?:^|\|)duration=(\d+)(?:\||$)", fields)
                flags_match = re.search(r"(?:^|\|)flags=([^|]*)(?:\||$)", fields)
                if (
                    re.search(r"(?:^|\|)pts=-?\d+(?:\||$)", fields)
                    is None
                    or re.search(r"(?:^|\|)dts=-?\d+(?:\||$)", fields)
                    is None
                    or duration_match is None
                    or flags_match is None
                    or re.search(
                        r"(?:^|\|)data_hash=SHA256:[0-9a-f]{64}(?:\||$)",
                        fields,
                    )
                    is None
                ):
                    malformed = True
                    continue
                position = positions[stream_index]
                duration = int(duration_match.group(1))
                counts[position] += 1
                digests[position].update(fields.encode())
                digests[position].update(b"\n")
                trailing_discards[position] = (
                    trailing_discards[position] + duration
                    if "D" in flags_match.group(1)
                    else 0
                )
        except BaseException:
            process.stdout.close()
            if process.poll() is None:
                process.kill()
            process.wait()
            raise
        process.stdout.close()
        returncode = process.wait()
        diagnostics.seek(0)
        detail = diagnostics.read().strip()
    if returncode:
        raise MediaError(
            f"Command failed ({returncode}): {shlex.join(command)}"
            + (f"\n{detail}" if detail else "")
        )
    if malformed:
        raise MediaError(f"ffprobe returned malformed packet data for {path}")
    return tuple(
        PacketDigest(count, digest.hexdigest(), trailing_discard)
        for count, digest, trailing_discard in zip(
            counts, digests, trailing_discards
        )
    )


def video_stream(data: dict[str, Any]) -> dict[str, Any] | None:
    return next(iter(video_streams(data)), None)


def video_streams(data: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    return tuple(item for item in data.get("streams", []) if item.get("codec_type") == "video")


def effective_dimensions(stream: dict[str, Any]) -> tuple[int, int]:
    width, height = int(stream.get("width") or 0), int(stream.get("height") or 0)
    return (height, width) if int(round(abs(stream_rotation(stream)))) % 180 == 90 else (width, height)


def sample_aspect_ratio(stream: dict[str, Any]) -> Fraction | None:
    value = stream.get("sample_aspect_ratio")
    if value is None:
        return None
    try:
        ratio = Fraction(str(value).replace(":", "/"))
    except (ValueError, ZeroDivisionError):
        return None
    return ratio if ratio > 0 else None


def numeric_time(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def time_base_seconds(value: Any) -> float | None:
    try:
        result = float(Fraction(str(value)))
    except (ValueError, ZeroDivisionError):
        return None
    return result if math.isfinite(result) and result > 0 else None


def frame_count(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        result = int(str(value))
    except (TypeError, ValueError):
        return None
    return result if result >= 0 else None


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
    candidates = (TIMING_ROUNDING_TOLERANCE,) + tuple(
        value for value in time_bases if value is not None
    )
    tolerance = max(candidates)
    return tolerance if maximum is None else min(tolerance, maximum)


def compare_hevc_frame_timings(
    source_frames: Sequence[FrameTiming],
    target_frames: Sequence[FrameTiming],
    tolerance: float,
    fallback_endpoint_delta: float | None = None,
) -> tuple[list[str], FrameTimingProof | None]:
    if len(source_frames) != len(target_frames):
        return [
            f"Video frame count differs: {len(source_frames)} -> {len(target_frames)}"
        ], None
    if not source_frames:
        return ["Video frame timing is unavailable"], None
    for position, (source, target) in enumerate(zip(source_frames, target_frames)):
        if not math.isclose(
            source.timestamp, target.timestamp, rel_tol=0.0, abs_tol=tolerance
        ):
            return [
                f"Video frame {position} timestamp differs: "
                f"{source.timestamp} -> {target.timestamp}"
            ], None
    source_final, target_final = source_frames[-1], target_frames[-1]
    endpoint_delta = (
        target_final.timestamp + target_final.duration
        - source_final.timestamp - source_final.duration
    )
    if abs(endpoint_delta) > source_final.duration:
        # FFprobe can associate an HEVC packet duration with the wrong
        # presentation frame after B-frame reordering. Only an independently
        # matching stream/container endpoint may replace that value.
        if (
            fallback_endpoint_delta is None
            or abs(fallback_endpoint_delta) > source_final.duration
        ):
            return [
                "Final video frame endpoint differs by more than one source frame: "
                f"{endpoint_delta}"
            ], None
        endpoint_delta = fallback_endpoint_delta
    return [], FrameTimingProof(
        endpoint_delta,
        source_final.duration,
        source_final.timestamp,
        target_final.timestamp,
        target_final.duration,
    )


def compare_remux_packet_digests(
    source: Sequence[PacketDigest],
    target: Sequence[PacketDigest],
    *,
    stream_positions: Sequence[int] | None = None,
) -> list[str]:
    if len(source) != len(target):
        return [f"Packet stream count differs: {len(source)} -> {len(target)}"]
    errors: list[str] = []
    for position, (source_digest, target_digest) in enumerate(zip(source, target)):
        stream_position = (
            stream_positions[position]
            if stream_positions is not None and position < len(stream_positions)
            else position
        )
        if source_digest.count == 0 or target_digest.count == 0:
            errors.append(f"Stream {stream_position} packet proof is unavailable")
        elif source_digest != target_digest:
            errors.append(f"Stream {stream_position} packets differ")
    return errors


def chapter_time(chapter: dict[str, Any], field: str) -> float | None:
    timestamp = numeric_time(chapter.get(f"{field}_time"))
    if timestamp is not None:
        return timestamp
    value = numeric_time(chapter.get(field))
    time_base = time_base_seconds(chapter.get("time_base"))
    if value is None or time_base is None:
        return None
    return value * time_base


def compare_chapters(
    source: Sequence[dict[str, Any]], target: Sequence[dict[str, Any]]
) -> list[str]:
    if len(source) != len(target):
        return [f"Chapter count differs: {len(source)} -> {len(target)}"]
    errors: list[str] = []
    for position, (source_chapter, target_chapter) in enumerate(zip(source, target)):
        if not isinstance(source_chapter, dict) or not isinstance(target_chapter, dict):
            errors.append(f"Chapter {position} data is malformed")
            continue
        for field, label in (("start", "start time"), ("end", "end time")):
            source_time = chapter_time(source_chapter, field)
            target_time = chapter_time(target_chapter, field)
            if source_time is not None and target_time is not None:
                matches = math.isclose(
                    source_time,
                    target_time,
                    rel_tol=0.0,
                    abs_tol=TIMING_ROUNDING_TOLERANCE,
                )
            else:
                matches = (
                    source_chapter.get(f"{field}_time")
                    == target_chapter.get(f"{field}_time")
                    and source_chapter.get(field) == target_chapter.get(field)
                    and source_chapter.get("time_base")
                    == target_chapter.get("time_base")
                )
            if not matches:
                source_value = (
                    source_time if source_time is not None else source_chapter.get(field)
                )
                target_value = (
                    target_time if target_time is not None else target_chapter.get(field)
                )
                errors.append(
                    f"Chapter {position} {label} differs: "
                    f"{source_value} -> {target_value}"
                )
        if (source_chapter.get("tags") or {}) != (target_chapter.get("tags") or {}):
            errors.append(f"Chapter {position} metadata differs")
    return errors


def copied_stream_configuration_matches(
    source: dict[str, Any], target: dict[str, Any]
) -> bool:
    fields = ("extradata_size", "extradata_hash", "disposition", "side_data_list")
    if any(source.get(field) != target.get(field) for field in fields):
        return False
    extradata_size = frame_count(source.get("extradata_size"))
    return extradata_size in {None, 0} or bool(source.get("extradata_hash"))


def proven_remux_duration_delta(
    source: dict[str, Any],
    target: dict[str, Any],
    packet_digest: PacketDigest,
) -> float | None:
    if not copied_stream_configuration_matches(source, target):
        return None
    time_base = time_base_seconds(source.get("time_base"))
    if time_base is None or source.get("time_base") != target.get("time_base"):
        return None
    source_duration = numeric_time(source.get("duration"))
    target_duration = numeric_time(target.get("duration"))
    if source_duration is None or target_duration is None:
        return None
    expected_delta = -packet_digest.trailing_discard_duration * time_base
    tolerance = stream_timing_tolerance(source, target)
    actual_delta = target_duration - source_duration
    if expected_delta >= 0 or not math.isclose(
        actual_delta, expected_delta, rel_tol=0.0, abs_tol=tolerance
    ):
        return None
    return expected_delta


def matching_hevc_duration_delta(
    source_probe: dict[str, Any],
    target_probe: dict[str, Any],
    maximum_delta: float,
) -> float | None:
    if not math.isfinite(maximum_delta) or maximum_delta <= 0:
        return None
    source_videos = video_streams(source_probe)
    target_videos = video_streams(target_probe)
    if len(source_videos) != 1 or len(target_videos) != 1:
        return None
    source_video = source_videos[0]
    target_video = target_videos[0]

    source_stream_duration = numeric_time(source_video.get("duration"))
    target_stream_duration = numeric_time(target_video.get("duration"))
    source_format_duration = numeric_time(source_probe.get("format", {}).get("duration"))
    target_format_duration = numeric_time(target_probe.get("format", {}).get("duration"))
    if None in (
        source_stream_duration,
        target_stream_duration,
        source_format_duration,
        target_format_duration,
    ):
        return None

    stream_delta = target_stream_duration - source_stream_duration
    format_delta = target_format_duration - source_format_duration
    if (
        abs(stream_delta) <= maximum_delta
        and abs(format_delta) <= maximum_delta
        and math.isclose(
            stream_delta,
            format_delta,
            rel_tol=0.0,
            abs_tol=TIMING_ROUNDING_TOLERANCE,
        )
    ):
        return stream_delta
    return None


def proven_hevc_duration_delta(
    source_probe: dict[str, Any],
    target_probe: dict[str, Any],
    proof: FrameTimingProof,
) -> float:
    source_video = video_streams(source_probe)[0]
    target_video = video_streams(target_probe)[0]
    tolerance = stream_timing_tolerance(source_video, target_video)
    if not math.isclose(
        proof.endpoint_delta, 0.0, rel_tol=0.0, abs_tol=tolerance
    ):
        return proof.endpoint_delta

    matching_delta = matching_hevc_duration_delta(
        source_probe, target_probe, proof.source_final_duration
    )
    return proof.endpoint_delta if matching_delta is None else matching_delta


def hevc_duration_deltas_match(
    source_probe: dict[str, Any],
    target_probe: dict[str, Any],
    expected_delta: float,
) -> bool:
    source_video = video_streams(source_probe)[0]
    target_video = video_streams(target_probe)[0]
    pairs = (
        (
            numeric_time(source_video.get("duration")),
            numeric_time(target_video.get("duration")),
            stream_timing_tolerance(source_video, target_video),
        ),
        (
            numeric_time(source_probe.get("format", {}).get("duration")),
            numeric_time(target_probe.get("format", {}).get("duration")),
            TIMING_ROUNDING_TOLERANCE,
        ),
    )
    return all(
        source_duration is not None
        and target_duration is not None
        and math.isclose(
            target_duration - source_duration,
            expected_delta,
            rel_tol=0.0,
            abs_tol=tolerance,
        )
        for source_duration, target_duration, tolerance in pairs
    )


def proven_hevc_duration_deltas(
    source_probe: dict[str, Any],
    target_probe: dict[str, Any],
    frame_proof: FrameTimingProof,
    source_packet_timing: VideoPacketTiming,
    target_packet_timing: VideoPacketTiming,
) -> HevcDurationProof | None:
    source_video = video_streams(source_probe)[0]
    target_video = video_streams(target_probe)[0]
    source_stream_duration = numeric_time(source_video.get("duration"))
    target_stream_duration = numeric_time(target_video.get("duration"))
    source_format = source_probe.get("format", {})
    target_format = target_probe.get("format", {})
    source_format_duration = numeric_time(source_format.get("duration"))
    target_format_duration = numeric_time(target_format.get("duration"))
    target_format_start = numeric_time(target_format.get("start_time"))
    if None in (
        source_stream_duration,
        target_stream_duration,
        source_format_duration,
        target_format_duration,
        target_format_start,
    ):
        return None
    assert source_stream_duration is not None
    assert target_stream_duration is not None
    assert source_format_duration is not None
    assert target_format_duration is not None
    assert target_format_start is not None

    stream_tolerance = stream_timing_tolerance(
        source_video,
        target_video,
        maximum=TIMING_ROUNDING_TOLERANCE,
    )
    if not (
        math.isclose(
            source_stream_duration,
            source_packet_timing.decode_duration,
            rel_tol=0.0,
            abs_tol=stream_tolerance,
        )
        and math.isclose(
            target_stream_duration,
            target_packet_timing.decode_duration,
            rel_tol=0.0,
            abs_tol=stream_tolerance,
        )
    ):
        return None

    reordered_frames = frame_count(target_video.get("has_b_frames"))
    if (
        reordered_frames is None
        or reordered_frames <= 0
        or reordered_frames > MAX_HEVC_REORDERED_FRAMES
    ):
        return None
    source_frame_endpoint = (
        frame_proof.source_final_timestamp + frame_proof.source_final_duration
    )
    target_frame_endpoint = (
        frame_proof.target_final_timestamp + frame_proof.target_final_duration
    )
    if not (
        math.isclose(
            source_packet_timing.presentation_endpoint,
            source_frame_endpoint,
            rel_tol=0.0,
            abs_tol=TIMING_ROUNDING_TOLERANCE,
        )
        and math.isclose(
            target_packet_timing.presentation_endpoint,
            target_frame_endpoint,
            rel_tol=0.0,
            abs_tol=TIMING_ROUNDING_TOLERANCE,
        )
        and math.isclose(
            target_packet_timing.presentation_endpoint
            - source_packet_timing.presentation_endpoint,
            frame_proof.endpoint_delta,
            rel_tol=0.0,
            abs_tol=TIMING_ROUNDING_TOLERANCE,
        )
    ):
        return None
    stream_delta = target_stream_duration - source_stream_duration
    format_delta = target_format_duration - source_format_duration
    maximum_stream_delta = frame_proof.source_final_duration * (reordered_frames + 1)
    target_format_endpoint = target_format_start + target_format_duration
    if (
        stream_delta > stream_tolerance
        or abs(stream_delta) > maximum_stream_delta + stream_tolerance
        or format_delta > TIMING_ROUNDING_TOLERANCE
        or abs(format_delta)
        > frame_proof.source_final_duration + TIMING_ROUNDING_TOLERANCE
        or target_format_endpoint
        < frame_proof.target_final_timestamp - TIMING_ROUNDING_TOLERANCE
    ):
        return None
    return HevcDurationProof(stream_delta, format_delta)


def compare_video_probes(
    source_probe: dict[str, Any],
    target_probe: dict[str, Any],
    mode: str,
    expected_dimensions: tuple[int, int] | None = None,
    require_square_pixels: bool = False,
    allowed_hevc_duration_delta: float | None = None,
    hevc_duration_proof: HevcDurationProof | None = None,
    remux_packet_proof: Sequence[PacketDigest | None] | None = None,
    expected_rotation: int | None = None,
) -> list[str]:
    errors: list[str] = []
    source_streams = list(source_probe.get("streams", []))
    target_streams = list(target_probe.get("streams", []))
    if len(source_streams) != len(target_streams):
        errors.append(f"Stream count differs: {len(source_streams)} -> {len(target_streams)}")
        return errors
    if mode == "hevc" and (
        len(video_streams(source_probe)) != 1
        or len(video_streams(target_probe)) != 1
    ):
        return ["HEVC verification requires exactly one video stream"]
    if mode == "hevc":
        source_video = video_streams(source_probe)[0]
        target_video = video_streams(target_probe)[0]
        duration_values = (
            ("source video stream", source_video.get("duration")),
            ("target video stream", target_video.get("duration")),
            ("source format", source_probe.get("format", {}).get("duration")),
            ("target format", target_probe.get("format", {}).get("duration")),
        )
        for label, value in duration_values:
            if numeric_time(value) is None:
                errors.append(f"HEVC {label} duration is unavailable")

    for position, (source, target) in enumerate(zip(source_streams, target_streams)):
        source_type, target_type = source.get("codec_type"), target.get("codec_type")
        if source_type != target_type:
            errors.append(
                f"Stream {position} type differs: {source_type} -> {target_type}"
            )
            continue
        source_codec, target_codec = source.get("codec_name"), target.get("codec_name")
        if mode == "remux" or source_type != "video":
            if source_codec != target_codec:
                errors.append(
                    f"Stream {position} codec differs: {source_codec} -> {target_codec}"
                )
        elif mode == "hevc" and target_codec != "hevc":
            errors.append(f"Stream {position} is not HEVC: {target_codec}")

        if source_type == "video":
            for name in COLOR_FIELDS:
                value = source.get(name)
                if target.get(name) != value:
                    errors.append(
                        f"Video stream {position} {name} differs: {value} -> {target.get(name)}"
                    )
            source_dimensions = effective_dimensions(source)
            target_dimensions = effective_dimensions(target)
            if mode == "hevc":
                dimensions = expected_dimensions
            elif expected_rotation is not None:
                width = int(source.get("width") or 0)
                height = int(source.get("height") or 0)
                dimensions = (
                    (height, width) if abs(expected_rotation) % 180 == 90
                    else (width, height)
                )
            else:
                dimensions = source_dimensions
            if mode in {"hevc", "remux"} and dimensions != target_dimensions:
                errors.append(
                    f"Video dimensions differ: expected {dimensions}, got {target_dimensions}"
                )
            if mode == "hevc":
                if require_square_pixels:
                    if sample_aspect_ratio(target) != 1:
                        errors.append(
                            "Video sample aspect ratio is not square: "
                            f"{target.get('sample_aspect_ratio', 'unknown')}"
                        )
                elif (
                    sample_aspect_ratio(source) or Fraction(1)
                ) != (sample_aspect_ratio(target) or Fraction(1)):
                    errors.append(
                        "Video sample aspect ratio differs: "
                        f"{source.get('sample_aspect_ratio', 'unknown')} -> "
                        f"{target.get('sample_aspect_ratio', 'unknown')}"
                    )
            if source.get("field_order") != target.get("field_order"):
                errors.append(
                    "Video field order differs: "
                    f"{source.get('field_order', 'unknown')} -> "
                    f"{target.get('field_order', 'unknown')}"
                )
            if mode == "verify" and (source_dimensions[0] > source_dimensions[1]) != (
                target_dimensions[0] > target_dimensions[1]
            ):
                errors.append(
                    f"Displayed orientation differs: {source_dimensions} -> {target_dimensions}"
                )
            source_frame_value = source.get("nb_frames")
            if source_frame_value is not None:
                source_frames = frame_count(source_frame_value)
                target_frames = frame_count(target.get("nb_frames"))
                if source_frames is None or target_frames is None:
                    errors.append("Video frame count is malformed")
                elif target_frames != source_frames:
                    errors.append(
                        f"Frame count differs: {source_frames} -> {target_frames}"
                    )

        copied_stream = mode == "remux" or source_type != "video"
        if copied_stream and source.get("time_base") != target.get("time_base"):
            errors.append(
                f"Stream {position} time base differs: "
                f"{source.get('time_base')} -> {target.get('time_base')}"
            )
        if copied_stream:
            for field in ("extradata_size", "extradata_hash", "disposition"):
                if source.get(field) != target.get(field):
                    errors.append(f"Stream {position} {field} differs")
            if expected_rotation is not None and source_type == "video":
                if non_display_side_data(source) != non_display_side_data(target):
                    errors.append(f"Stream {position} non-display side data differs")
                try:
                    validate_display_matrix(source)
                    target_matrix = display_matrix_values(target)
                    if (
                        target_matrix != canonical_display_matrix(expected_rotation)
                        and not (
                            target_matrix is None and expected_rotation % 360 == 0
                        )
                    ):
                        errors.append(
                            "Video display matrix differs from the requested rotation"
                        )
                    actual_rotation = validated_stream_rotation(target)
                except MediaError as error:
                    errors.append(str(error))
                else:
                    if not rotation_matches(actual_rotation, expected_rotation):
                        errors.append(
                            "Video rotation differs: expected "
                            f"{expected_rotation}, got {actual_rotation:g}"
                        )
            elif source.get("side_data_list") != target.get("side_data_list"):
                errors.append(f"Stream {position} side_data_list differs")
        for field in ("start_time", "duration"):
            source_value = numeric_time(source.get(field))
            target_value = numeric_time(target.get(field))
            tolerance = stream_timing_tolerance(
                source,
                target,
                maximum=(
                    TIMING_ROUNDING_TOLERANCE
                    if mode == "hevc" and source_type == "video"
                    else None
                ),
            )
            if source_value is not None and (
                target_value is None
                or not math.isclose(
                    source_value, target_value, rel_tol=0.0, abs_tol=tolerance
                )
            ):
                if (
                    field == "duration"
                    and mode == "hevc"
                    and source_type == "video"
                    and target_value is not None
                    and (
                        allowed_hevc_duration_delta is not None
                        or hevc_duration_proof is not None
                    )
                    and math.isclose(
                        target_value - source_value,
                        (
                            hevc_duration_proof.stream_delta
                            if hevc_duration_proof is not None
                            else allowed_hevc_duration_delta
                        ),
                        rel_tol=0.0,
                        abs_tol=tolerance,
                    )
                ):
                    continue
                if (
                    field == "duration"
                    and remux_packet_proof is not None
                    and position < len(remux_packet_proof)
                    and remux_packet_proof[position] is not None
                    and (mode == "remux" or source_type != "video")
                    and proven_remux_duration_delta(
                        source,
                        target,
                        remux_packet_proof[position],
                    )
                    is not None
                ):
                    continue
                errors.append(
                    f"Stream {position} {field} differs: {source_value} -> {target_value}"
                )

    source_format = source_probe.get("format", {})
    target_format = target_probe.get("format", {})
    source_start = numeric_time(source_format.get("start_time"))
    target_start = numeric_time(target_format.get("start_time"))
    if source_start is not None or target_start is not None:
        if (
            source_start is None
            or target_start is None
            or not math.isclose(
                source_start,
                target_start,
                rel_tol=0.0,
                abs_tol=TIMING_ROUNDING_TOLERANCE,
            )
        ):
            errors.append(f"Format start_time differs: {source_start} -> {target_start}")

    source_duration = numeric_time(source_format.get("duration"))
    target_duration = numeric_time(target_format.get("duration"))
    if source_duration is not None:
        duration_matches = target_duration is not None and math.isclose(
            source_duration,
            target_duration,
            rel_tol=0.0,
            abs_tol=TIMING_ROUNDING_TOLERANCE,
        )
        if (
            not duration_matches
            and mode == "hevc"
            and target_duration is not None
            and (
                allowed_hevc_duration_delta is not None
                or hevc_duration_proof is not None
            )
        ):
            duration_matches = math.isclose(
                target_duration - source_duration,
                (
                    hevc_duration_proof.format_delta
                    if hevc_duration_proof is not None
                    else allowed_hevc_duration_delta
                ),
                rel_tol=0.0,
                abs_tol=TIMING_ROUNDING_TOLERANCE,
            )
        if not duration_matches:
            errors.append(f"Duration differs: {source_duration} -> {target_duration}")

    source_chapters = source_probe.get("chapters", [])
    target_chapters = target_probe.get("chapters", [])
    if isinstance(source_chapters, list) and isinstance(target_chapters, list):
        errors.extend(compare_chapters(source_chapters, target_chapters))
    elif source_chapters != target_chapters:
        errors.append("Chapter data is malformed")
    return errors


def compare_metadata(
    source: Path,
    target: Path,
    overrides: Overrides,
    mode: str,
    expected_dimensions: tuple[int, int] | None = None,
    require_square_pixels: bool = False,
    expected_rotation: int | None = None,
) -> list[str]:
    errors: list[str] = []
    kind = media_kind(source)
    source_meta, target_meta = exif_json(source), exif_json(target)
    expected_gps = (
        tuple(map(float, parse_gps(overrides.gps)))
        if overrides.gps is not None
        else gps_value(source_meta)
    )
    actual_gps = gps_value(target_meta)
    if expected_gps is None and actual_gps is not None:
        errors.append(f"Unexpected GPS coordinates: {actual_gps}")
    elif expected_gps is not None and (
        actual_gps is None or any(
            not math.isclose(left, right, abs_tol=1e-7)
            for left, right in zip(expected_gps, actual_gps)
        )
    ):
        errors.append(f"GPS differs: expected {expected_gps}, got {actual_gps}")
    expected_representations = expected_gps_representations(source_meta, kind, overrides)
    actual_representations = gps_representations(target_meta, kind)
    if actual_representations != expected_representations:
        errors.append(
            "GPS representations differ: "
            f"expected {sorted(expected_representations)}, got {sorted(actual_representations)}"
        )
    if kind == "image" and expected_gps is not None:
        for representation, value in image_gps_values(target_meta).items():
            if any(
                not math.isclose(left, right, abs_tol=1e-7)
                for left, right in zip(expected_gps, value)
            ):
                errors.append(
                    f"{representation} GPS differs: expected {expected_gps}, got {value}"
                )

    expected_tags = apply_tag_changes(current_tags(source_meta), overrides)
    if current_tags(target_meta) != expected_tags:
        errors.append(f"Tags differ: expected {expected_tags}, got {current_tags(target_meta)}")

    actual_date = capture_date(target_meta, kind)
    if overrides.date is not None:
        expected_date = exif_capture_date(overrides.date)
        if not is_expected_capture_date(actual_date, overrides.date, kind):
            errors.append(f"Capture date differs: expected {expected_date}, got {actual_date}")
        if kind == "image":
            expected_date_tags = frozenset(image_date_values(source_meta)) or frozenset({
                "ExifIFD:DateTimeOriginal", "ExifIFD:CreateDate",
            })
            actual_dates = image_date_values(target_meta)
            if frozenset(actual_dates) != expected_date_tags:
                errors.append(
                    "Image date representations differ: "
                    f"expected {sorted(expected_date_tags)}, got {sorted(actual_dates)}"
                )
            for tag, value in actual_dates.items():
                if not value.startswith(expected_date):
                    errors.append(f"Image date differs in {tag}: {value}")
        else:
            actual_dates = date_values(target_meta, kind)
            required_names = {"CreateDate", "TrackCreateDate", "MediaCreateDate"}
            if any(key.endswith(":CreationDate") for key in source_meta):
                required_names.add("CreationDate")
            for name in sorted(required_names):
                values = [
                    value
                    for key, value in actual_dates.items()
                    if key.rsplit(":", 1)[-1] == name
                ]
                if not values:
                    errors.append(f"Video date representation is missing: {name}")
                for value in values:
                    if not is_expected_capture_date(value, overrides.date, kind):
                        errors.append(f"Video date differs in {name}: {value}")
    else:
        expected_dates = date_values(source_meta, kind)
        actual_dates = date_values(target_meta, kind)
        if actual_dates != expected_dates:
            errors.append(f"Capture dates differ: expected {expected_dates}, got {actual_dates}")

    source_camera, target_camera = camera_values(source_meta), camera_values(target_meta)
    if target_camera != source_camera:
        errors.append(f"Camera metadata differs: expected {source_camera}, got {target_camera}")
    source_preview = "UserData:PreviewImage" in source_meta
    target_preview = "UserData:PreviewImage" in target_meta
    if target_preview != source_preview:
        errors.append(
            f"PreviewImage presence differs: expected {source_preview}, got {target_preview}"
        )
    source_xiaomi = xiaomi_metadata_values(source, source_meta)
    target_xiaomi = xiaomi_metadata_values(target, target_meta)
    if target_xiaomi != source_xiaomi:
        errors.append("Xiaomi/Android metadata differs")

    if kind == "video":
        source_probe, target_probe = probe(source), probe(target)
        if mode in {"hevc", "remux", "verify"}:
            allowed_hevc_duration_delta: float | None = None
            hevc_duration_proof: HevcDurationProof | None = None
            remux_packet_proof: Sequence[PacketDigest | None] | None = None
            source_videos = video_streams(source_probe)
            target_videos = video_streams(target_probe)
            if (
                mode == "hevc"
                and len(source_videos) == 1
                and len(target_videos) == 1
            ):
                source_video = source_videos[0]
                target_video = target_videos[0]
                source_frame_timings = video_frame_timings(source)
                target_frame_timings = video_frame_timings(target)
                fallback_endpoint_delta = (
                    matching_hevc_duration_delta(
                        source_probe,
                        target_probe,
                        source_frame_timings[-1].duration,
                    )
                    if source_frame_timings
                    else None
                )
                frame_errors, frame_timing_proof = compare_hevc_frame_timings(
                    source_frame_timings,
                    target_frame_timings,
                    stream_timing_tolerance(
                        source_video,
                        target_video,
                        maximum=TIMING_ROUNDING_TOLERANCE,
                    ),
                    fallback_endpoint_delta,
                )
                errors.extend(frame_errors)
                if frame_timing_proof is not None:
                    allowed_hevc_duration_delta = proven_hevc_duration_delta(
                        source_probe, target_probe, frame_timing_proof
                    )
                    if not hevc_duration_deltas_match(
                        source_probe,
                        target_probe,
                        allowed_hevc_duration_delta,
                    ):
                        hevc_duration_proof = proven_hevc_duration_deltas(
                            source_probe,
                            target_probe,
                            frame_timing_proof,
                            video_packet_timing(source),
                            video_packet_timing(target),
                        )
            if mode == "remux":
                source_packet_digests = remux_packet_digests(
                    source, stream_indexes(source_probe)
                )
                target_packet_digests = remux_packet_digests(
                    target, stream_indexes(target_probe)
                )
                packet_errors = compare_remux_packet_digests(
                    source_packet_digests,
                    target_packet_digests,
                )
                errors.extend(packet_errors)
                if not packet_errors:
                    remux_packet_proof = source_packet_digests
            elif mode == "hevc":
                packet_spec = copied_stream_packet_spec(source_probe, target_probe)
                if packet_spec is not None:
                    copied_positions, source_indexes, target_indexes = packet_spec
                    if copied_positions:
                        source_packet_digests = remux_packet_digests(source, source_indexes)
                        target_packet_digests = remux_packet_digests(target, target_indexes)
                        packet_errors = compare_remux_packet_digests(
                            source_packet_digests,
                            target_packet_digests,
                            stream_positions=copied_positions,
                        )
                        errors.extend(packet_errors)
                        if not packet_errors:
                            proof: list[PacketDigest | None] = [
                                None for _ in source_probe.get("streams", [])
                            ]
                            for position, digest in zip(
                                copied_positions, source_packet_digests
                            ):
                                proof[position] = digest
                            remux_packet_proof = tuple(proof)
            errors.extend(
                compare_video_probes(
                    source_probe,
                    target_probe,
                    mode,
                    expected_dimensions=expected_dimensions,
                    require_square_pixels=require_square_pixels,
                    allowed_hevc_duration_delta=allowed_hevc_duration_delta,
                    hevc_duration_proof=hevc_duration_proof,
                    remux_packet_proof=remux_packet_proof,
                    expected_rotation=expected_rotation,
                )
            )
        if mode in {"hevc", "remux"} and mp4_layout(target).faststart is not True:
            errors.append("Output is not faststart")
    return errors


def infer_verify_mode(source: Path, target: Path) -> str:
    if media_kind(source) != "video":
        return "copy"
    source_video, target_video = video_stream(probe(source)), video_stream(probe(target))
    if source_video is None or target_video is None:
        raise MediaError("Could not infer verification mode without video streams.")
    source_codec = source_video.get("codec_name")
    target_codec = target_video.get("codec_name")
    if source_codec != "hevc" and target_codec == "hevc":
        return "hevc"
    if source_codec == target_codec:
        return "remux"
    raise MediaError(
        "Could not infer verification mode; use --mode hevc, remux, or metadata."
    )


def verify_files(
    source: Path | str,
    target: Path | str,
    *,
    overrides: Overrides | None = None,
    mode: str = "auto",
    expected_dimensions: tuple[int, int] | None = None,
    max_long_edge: int | None = None,
    expected_rotation: int | None = None,
) -> None:
    validate_remux_rotation(expected_rotation)
    source_path, target_path = require_file(source, "Source"), require_file(target, "Output")
    if media_kind(source_path) != media_kind(target_path):
        raise MediaError("Source and output must both be images or both be videos.")
    if mode == "auto" and (max_long_edge is not None or expected_dimensions is not None):
        resolved_mode = "hevc"
    else:
        resolved_mode = infer_verify_mode(source_path, target_path) if mode == "auto" else mode
    if resolved_mode == "metadata":
        resolved_mode = "copy"
    if expected_rotation is not None and resolved_mode != "remux":
        raise MediaError("--rotate is only supported by remux verification.")
    if max_long_edge is not None and resolved_mode != "hevc":
        raise MediaError("--maxlongedge is only valid for HEVC verification.")
    if max_long_edge is not None and max_long_edge < 2:
        raise MediaError("--maxlongedge must be at least 2 pixels.")
    if resolved_mode == "hevc" and expected_dimensions is None:
        source_video = video_stream(probe(source_path))
        if source_video is None:
            raise MediaError("HEVC verification requires a source video stream.")
        expected_dimensions = expected_hevc_dimensions(source_video, max_long_edge)
    errors = compare_metadata(
        source_path,
        target_path,
        overrides or Overrides(),
        resolved_mode,
        expected_dimensions=expected_dimensions,
        require_square_pixels=resolved_mode == "hevc" and max_long_edge is not None,
        expected_rotation=expected_rotation,
    )
    if errors:
        raise MediaError("Verification failed:\n  - " + "\n  - ".join(errors))
    print("Verification: OK")


def assert_hevc_supported(
    data: dict[str, Any], *, max_long_edge: int | None = None
) -> None:
    streams = video_streams(data)
    if not streams:
        raise MediaError("HEVC conversion requires a video stream.")
    if len(streams) != 1:
        raise MediaError("The HEVC preset requires exactly one video stream.")
    stream = streams[0]
    validated_stream_rotation(stream)
    if stream.get("field_order") != "progressive":
        raise MediaError(
            "The HEVC preset refuses interlaced or unknown field order: "
            f"{stream.get('field_order', 'unknown')}."
        )
    side_types = {str(item.get("side_data_type", "")).lower() for item in stream.get("side_data_list", [])}
    if stream.get("color_transfer") in {"arib-std-b67", "smpte2084"} or any(
        "dovi" in item or "mastering display" in item for item in side_types
    ):
        raise MediaError("The HEVC preset refuses HDR/Dolby Vision.")
    if (
        stream.get("codec_name") == "hevc"
        and not hevc_downscale_requested(stream, max_long_edge)
    ):
        raise MediaError(
            "Input already uses HEVC; use `-r 1080p` only to downscale a larger "
            "video, or use `media remux INPUT OUTPUT`."
        )
    pixel_format = str(stream.get("pix_fmt", ""))
    alpha_prefixes = ("abgr", "argb", "ayuv", "bgra", "gbrap", "rgba", "ya", "yuva")
    if pixel_format.startswith(alpha_prefixes) or pixel_format == "pal8":
        raise MediaError("The HEVC preset does not support alpha video.")
    if pixel_format not in HEVC_SOURCE_PIXEL_FORMATS:
        raise MediaError(
            f"The HEVC preset refuses source pixel format {pixel_format or 'unknown'}; "
            "conversion to 4:2:0 10-bit could discard chroma or bit-depth information."
        )


def expected_hevc_dimensions(
    source_stream: dict[str, Any], max_long_edge: int | None
) -> tuple[int, int]:
    width, height = effective_dimensions(source_stream)
    if width <= 0 or height <= 0:
        raise MediaError("Could not determine source video dimensions.")
    if max_long_edge is None:
        return width, height
    display_width, display_height = hevc_display_dimensions(source_stream)
    scale = min(Fraction(1), Fraction(max_long_edge) / max(display_width, display_height))
    return tuple(
        max(2, math.floor(value * scale / 2) * 2)
        for value in (display_width, display_height)
    )


def hevc_display_dimensions(source_stream: dict[str, Any]) -> tuple[Fraction, Fraction]:
    width, height = effective_dimensions(source_stream)
    if width <= 0 or height <= 0:
        raise MediaError("Could not determine source video dimensions.")
    ratio = sample_aspect_ratio(source_stream)
    if source_stream.get("sample_aspect_ratio") is not None and ratio is None:
        raise MediaError(
            "Malformed video sample aspect ratio: "
            f"{source_stream['sample_aspect_ratio']}"
        )
    ratio = ratio or Fraction(1)
    rotated = int(round(abs(stream_rotation(source_stream)))) % 180 == 90
    display_width = Fraction(width) if rotated else Fraction(width) * ratio
    display_height = Fraction(height) * ratio if rotated else Fraction(height)
    return display_width, display_height


def hevc_downscale_requested(
    source_stream: dict[str, Any], max_long_edge: int | None
) -> bool:
    if max_long_edge is None:
        return False
    display_width, display_height = hevc_display_dimensions(source_stream)
    return max(display_width, display_height) > max_long_edge


HEVC_RESOLUTIONS: dict[str, int | None] = {
    "source": None,
    "1080p": 1920,
}


def resolution_max_long_edge(resolution: str, max_long_edge: int | None) -> int | None:
    if max_long_edge is not None:
        return max_long_edge
    return HEVC_RESOLUTIONS[resolution]


def remux_arguments(
    source: Path, target: Path, rotation: int | None = None
) -> list[str]:
    validate_remux_rotation(rotation)
    arguments = ["-y"]
    if rotation is not None:
        arguments.extend(["-display_rotation:v:0", str(rotation)])
    arguments.extend([
        "-i", str(source), "-map", "0", "-map_metadata", "0",
        "-map_chapters", "0", "-c", "copy", "-movflags",
        "+faststart+use_metadata_tags", str(target),
    ])
    return arguments


def hevc_color_filter(source_stream: dict[str, Any]) -> str | None:
    option_names = {
        "color_range": "range",
        "color_space": "colorspace",
        "color_transfer": "color_trc",
        "color_primaries": "color_primaries",
        "chroma_location": "chroma_location",
    }
    values: list[str] = []
    for field in COLOR_FIELDS:
        value = str(source_stream.get(field, "unknown"))
        if value not in HEVC_COLOR_VALUES[field]:
            raise MediaError(f"The HEVC preset cannot preserve {field}={value}.")
        values.append(f"{option_names[field]}={value}")
    return "setparams=" + ":".join(values) if values else None


def hevc_arguments(
    source: Path,
    target: Path,
    max_long_edge: int | None = None,
    source_stream: dict[str, Any] | None = None,
) -> list[str]:
    arguments = [
        "-y", "-i", str(source), "-map", "0", "-map_metadata", "0",
        "-map_chapters", "0", "-c", "copy", "-c:v:0", "libx265",
        "-preset:v:0", HEVC_PRESET, "-crf:v:0", str(HEVC_CRF),
        "-pix_fmt:v:0", HEVC_PIXEL_FORMAT, "-tag:v:0", "hvc1",
        "-fps_mode:v:0", "passthrough", "-enc_time_base:v:0", "demux",
    ]
    filters: list[str] = []
    if max_long_edge is not None:
        filters.append(
            f"scale=w='min({max_long_edge},iw)':h='min({max_long_edge},ih)':"
            "force_original_aspect_ratio=decrease:force_divisible_by=2:"
            "flags=lanczos+accurate_rnd:reset_sar=1"
        )
    if source_stream is not None:
        color_filter = hevc_color_filter(source_stream)
        if color_filter is not None:
            filters.append(color_filter)
    if filters:
        arguments.extend(["-filter:v:0", ",".join(filters)])
    arguments.extend(["-movflags", "+faststart+use_metadata_tags", str(target)])
    return arguments
