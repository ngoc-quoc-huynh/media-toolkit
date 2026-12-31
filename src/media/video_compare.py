"""Stream, format, and chapter comparison between source and output probes."""

import math
from collections.abc import Sequence
from fractions import Fraction
from typing import Any

from .core import MediaError
from .mp4 import (
    canonical_display_matrix,
    display_matrix_values,
    non_display_side_data,
    rotation_matches,
    validate_display_matrix,
    validated_stream_rotation,
)
from .video_args import COLOR_FIELDS
from .video_probe import (
    TIMING_ROUNDING_TOLERANCE,
    HevcDurationProof,
    PacketDigest,
    chapter_time,
    effective_dimensions,
    frame_count,
    numeric_time,
    sample_aspect_ratio,
    stream_timing_tolerance,
    video_streams,
)
from .video_timing import proven_remux_duration_delta


def _chapter_field_matches(
    source: dict[str, Any], target: dict[str, Any], field: str
) -> tuple[bool, Any, Any]:
    source_time = chapter_time(source, field)
    target_time = chapter_time(target, field)
    if source_time is not None and target_time is not None:
        matches = math.isclose(
            source_time,
            target_time,
            rel_tol=0.0,
            abs_tol=TIMING_ROUNDING_TOLERANCE,
        )
    else:
        matches = (
            source.get(f"{field}_time") == target.get(f"{field}_time")
            and source.get(field) == target.get(field)
            and source.get("time_base") == target.get("time_base")
        )
    source_value = source_time if source_time is not None else source.get(field)
    target_value = target_time if target_time is not None else target.get(field)
    return matches, source_value, target_value


def _compare_chapter(position: int, source: dict[str, Any], target: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    for field, label in (("start", "start time"), ("end", "end time")):
        matches, source_value, target_value = _chapter_field_matches(source, target, field)
        if not matches:
            errors.append(f"Chapter {position} {label} differs: {source_value} -> {target_value}")
    if (source.get("tags") or {}) != (target.get("tags") or {}):
        errors.append(f"Chapter {position} metadata differs")
    return errors


def compare_chapters(
    source: Sequence[dict[str, Any]], target: Sequence[dict[str, Any]]
) -> list[str]:
    if len(source) != len(target):
        return [f"Chapter count differs: {len(source)} -> {len(target)}"]
    errors: list[str] = []
    for position, (source_chapter, target_chapter) in enumerate(zip(source, target, strict=True)):
        if not isinstance(source_chapter, dict) or not isinstance(target_chapter, dict):
            errors.append(f"Chapter {position} data is malformed")
            continue
        errors.extend(_compare_chapter(position, source_chapter, target_chapter))
    return errors


def _hevc_stream_count_errors(
    source_probe: dict[str, Any], target_probe: dict[str, Any]
) -> list[str]:
    source_videos = video_streams(source_probe)
    if len(source_videos) != 1 or len(video_streams(target_probe)) != 1:
        return ["HEVC verification requires exactly one video stream"]
    return []


def _compare_hevc_probe_durations(
    source_probe: dict[str, Any], target_probe: dict[str, Any]
) -> list[str]:
    source_video = video_streams(source_probe)[0]
    target_video = video_streams(target_probe)[0]
    duration_values = (
        ("source video stream", source_video.get("duration")),
        ("target video stream", target_video.get("duration")),
        ("source format", source_probe.get("format", {}).get("duration")),
        ("target format", target_probe.get("format", {}).get("duration")),
    )
    return [
        f"HEVC {label} duration is unavailable"
        for label, value in duration_values
        if numeric_time(value) is None
    ]


def _expected_video_dimensions(
    source: dict[str, Any],
    source_dimensions: tuple[int, int],
    mode: str,
    expected_dimensions: tuple[int, int] | None,
    expected_rotation: int | None,
) -> tuple[int, int] | None:
    if mode == "hevc":
        return expected_dimensions
    if expected_rotation is None:
        return source_dimensions
    width = int(source.get("width") or 0)
    height = int(source.get("height") or 0)
    return (height, width) if abs(expected_rotation) % 180 == 90 else (width, height)


def _compare_video_sample_aspect_ratio(
    source: dict[str, Any], target: dict[str, Any], require_square_pixels: bool
) -> list[str]:
    if require_square_pixels:
        if sample_aspect_ratio(target) != 1:
            return [
                "Video sample aspect ratio is not square: "
                f"{target.get('sample_aspect_ratio', 'unknown')}"
            ]
        return []
    if (sample_aspect_ratio(source) or Fraction(1)) != (sample_aspect_ratio(target) or Fraction(1)):
        return [
            "Video sample aspect ratio differs: "
            f"{source.get('sample_aspect_ratio', 'unknown')} -> "
            f"{target.get('sample_aspect_ratio', 'unknown')}"
        ]
    return []


def _compare_video_frame_count(source: dict[str, Any], target: dict[str, Any]) -> list[str]:
    source_frame_value = source.get("nb_frames")
    if source_frame_value is None:
        return []
    source_frames = frame_count(source_frame_value)
    target_frames = frame_count(target.get("nb_frames"))
    if source_frames is None or target_frames is None:
        return ["Video frame count is malformed"]
    if target_frames != source_frames:
        return [f"Frame count differs: {source_frames} -> {target_frames}"]
    return []


def _states_implied_range(source: dict[str, Any], target: dict[str, Any]) -> bool:
    """YUV video without a color range is limited, and HEVC output always states its range."""
    return (
        source.get("color_range") in {None, "unknown"}
        and target.get("color_range") == "tv"
        and str(source.get("pix_fmt")).startswith(("yuv420p", "nv12", "nv21", "p010"))
    )


def _compare_probe_video_stream(
    position: int,
    source: dict[str, Any],
    target: dict[str, Any],
    mode: str,
    expected_dimensions: tuple[int, int] | None,
    require_square_pixels: bool,
    expected_rotation: int | None,
) -> list[str]:
    errors: list[str] = []
    for name in COLOR_FIELDS:
        value = source.get(name)
        if name == "color_range" and mode == "hevc" and _states_implied_range(source, target):
            continue
        if target.get(name) != value:
            errors.append(f"Video stream {position} {name} differs: {value} -> {target.get(name)}")
    source_dimensions = effective_dimensions(source)
    target_dimensions = effective_dimensions(target)
    dimensions = _expected_video_dimensions(
        source,
        source_dimensions,
        mode,
        expected_dimensions,
        expected_rotation,
    )
    if mode in {"hevc", "remux"} and dimensions != target_dimensions:
        errors.append(f"Video dimensions differ: expected {dimensions}, got {target_dimensions}")
    if mode == "hevc":
        errors.extend(_compare_video_sample_aspect_ratio(source, target, require_square_pixels))
    if source.get("field_order") != target.get("field_order"):
        errors.append(
            "Video field order differs: "
            f"{source.get('field_order', 'unknown')} -> "
            f"{target.get('field_order', 'unknown')}"
        )
    if mode == "verify" and (source_dimensions[0] > source_dimensions[1]) != (
        target_dimensions[0] > target_dimensions[1]
    ):
        errors.append(f"Displayed orientation differs: {source_dimensions} -> {target_dimensions}")
    source_timecode = (source.get("tags") or {}).get("timecode")
    target_timecode = (target.get("tags") or {}).get("timecode")
    if source_timecode != target_timecode:
        errors.append(
            f"Video stream {position} timecode differs: {source_timecode} -> {target_timecode}"
        )
    errors.extend(_compare_video_frame_count(source, target))
    return errors


def _compare_probe_stream_codec(
    position: int, source: dict[str, Any], target: dict[str, Any], mode: str
) -> list[str]:
    source_type = source.get("codec_type")
    source_codec, target_codec = source.get("codec_name"), target.get("codec_name")
    if mode == "remux" or source_type != "video":
        if source_codec != target_codec:
            return [f"Stream {position} codec differs: {source_codec} -> {target_codec}"]
    elif mode == "hevc" and target_codec != "hevc":
        return [f"Stream {position} is not HEVC: {target_codec}"]
    return []


def _compare_probe_display_rotation(
    position: int,
    source: dict[str, Any],
    target: dict[str, Any],
    expected_rotation: int,
) -> list[str]:
    errors: list[str] = []
    if non_display_side_data(source) != non_display_side_data(target):
        errors.append(f"Stream {position} non-display side data differs")
    try:
        validate_display_matrix(source)
        target_matrix = display_matrix_values(target)
        if target_matrix != canonical_display_matrix(expected_rotation) and not (
            target_matrix is None and expected_rotation % 360 == 0
        ):
            errors.append("Video display matrix differs from the requested rotation")
        actual_rotation = validated_stream_rotation(target)
    except MediaError as error:
        errors.append(str(error))
    else:
        if not rotation_matches(actual_rotation, expected_rotation):
            errors.append(
                f"Video rotation differs: expected {expected_rotation}, got {actual_rotation:g}"
            )
    return errors


def _compare_probe_copied_stream(
    position: int,
    source: dict[str, Any],
    target: dict[str, Any],
    expected_rotation: int | None,
) -> list[str]:
    errors: list[str] = []
    if source.get("time_base") != target.get("time_base"):
        errors.append(
            f"Stream {position} time base differs: "
            f"{source.get('time_base')} -> {target.get('time_base')}"
        )
    for field in ("extradata_size", "extradata_hash", "disposition"):
        if source.get(field) != target.get(field):
            errors.append(f"Stream {position} {field} differs")
    if expected_rotation is not None and source.get("codec_type") == "video":
        errors.extend(_compare_probe_display_rotation(position, source, target, expected_rotation))
    elif source.get("side_data_list") != target.get("side_data_list"):
        errors.append(f"Stream {position} side_data_list differs")
    return errors


def _hevc_stream_duration_is_allowed(
    field: str,
    mode: str,
    source_type: Any,
    source_value: float,
    target_value: float | None,
    tolerance: float,
    allowed_hevc_duration_delta: float | None,
    hevc_duration_proof: HevcDurationProof | None,
) -> bool:
    if field != "duration" or mode != "hevc" or source_type != "video" or target_value is None:
        return False
    if hevc_duration_proof is not None:
        expected_delta = hevc_duration_proof.stream_delta
    elif allowed_hevc_duration_delta is not None:
        expected_delta = allowed_hevc_duration_delta
    else:
        return False
    return math.isclose(
        target_value - source_value,
        expected_delta,
        rel_tol=0.0,
        abs_tol=tolerance,
    )


def _remux_stream_duration_is_proven(
    position: int,
    field: str,
    mode: str,
    source_type: Any,
    source: dict[str, Any],
    target: dict[str, Any],
    remux_packet_proof: Sequence[PacketDigest | None] | None,
) -> bool:
    if (
        field != "duration"
        or remux_packet_proof is None
        or position >= len(remux_packet_proof)
        or not (mode == "remux" or source_type != "video")
    ):
        return False
    proof = remux_packet_proof[position]
    return (
        proof is not None
        and proven_remux_duration_delta(
            source,
            target,
            proof,
        )
        is not None
    )


def _compare_probe_stream_timing(
    position: int,
    source: dict[str, Any],
    target: dict[str, Any],
    mode: str,
    allowed_hevc_duration_delta: float | None,
    hevc_duration_proof: HevcDurationProof | None,
    remux_packet_proof: Sequence[PacketDigest | None] | None,
) -> list[str]:
    errors: list[str] = []
    source_type = source.get("codec_type")
    for field in ("start_time", "duration"):
        source_value = numeric_time(source.get(field))
        target_value = numeric_time(target.get(field))
        tolerance = stream_timing_tolerance(
            source,
            target,
            maximum=(
                TIMING_ROUNDING_TOLERANCE if mode == "hevc" and source_type == "video" else None
            ),
        )
        if source_value is not None and (
            target_value is None
            or not math.isclose(source_value, target_value, rel_tol=0.0, abs_tol=tolerance)
        ):
            if _hevc_stream_duration_is_allowed(
                field,
                mode,
                source_type,
                source_value,
                target_value,
                tolerance,
                allowed_hevc_duration_delta,
                hevc_duration_proof,
            ):
                continue
            if _remux_stream_duration_is_proven(
                position,
                field,
                mode,
                source_type,
                source,
                target,
                remux_packet_proof,
            ):
                continue
            errors.append(f"Stream {position} {field} differs: {source_value} -> {target_value}")
    return errors


def _compare_probe_stream(
    position: int,
    source: dict[str, Any],
    target: dict[str, Any],
    mode: str,
    expected_dimensions: tuple[int, int] | None,
    require_square_pixels: bool,
    allowed_hevc_duration_delta: float | None,
    hevc_duration_proof: HevcDurationProof | None,
    remux_packet_proof: Sequence[PacketDigest | None] | None,
    expected_rotation: int | None,
) -> list[str]:
    source_type, target_type = source.get("codec_type"), target.get("codec_type")
    if source_type != target_type:
        return [f"Stream {position} type differs: {source_type} -> {target_type}"]
    errors = _compare_probe_stream_codec(position, source, target, mode)
    if source_type == "video":
        errors.extend(
            _compare_probe_video_stream(
                position,
                source,
                target,
                mode,
                expected_dimensions,
                require_square_pixels,
                expected_rotation,
            )
        )
    if mode == "remux" or source_type != "video":
        errors.extend(_compare_probe_copied_stream(position, source, target, expected_rotation))
    errors.extend(
        _compare_probe_stream_timing(
            position,
            source,
            target,
            mode,
            allowed_hevc_duration_delta,
            hevc_duration_proof,
            remux_packet_proof,
        )
    )
    return errors


def _compare_probe_format_start(
    source_format: dict[str, Any], target_format: dict[str, Any]
) -> list[str]:
    source_start = numeric_time(source_format.get("start_time"))
    target_start = numeric_time(target_format.get("start_time"))
    if (source_start is not None or target_start is not None) and (
        source_start is None
        or target_start is None
        or not math.isclose(
            source_start,
            target_start,
            rel_tol=0.0,
            abs_tol=TIMING_ROUNDING_TOLERANCE,
        )
    ):
        return [f"Format start_time differs: {source_start} -> {target_start}"]
    return []


def _compare_probe_format_duration(
    source_format: dict[str, Any],
    target_format: dict[str, Any],
    mode: str,
    allowed_hevc_duration_delta: float | None,
    hevc_duration_proof: HevcDurationProof | None,
) -> list[str]:
    source_duration = numeric_time(source_format.get("duration"))
    target_duration = numeric_time(target_format.get("duration"))
    if source_duration is None:
        return []
    duration_matches = target_duration is not None and math.isclose(
        source_duration,
        target_duration,
        rel_tol=0.0,
        abs_tol=TIMING_ROUNDING_TOLERANCE,
    )
    expected_delta = (
        hevc_duration_proof.format_delta
        if hevc_duration_proof is not None
        else allowed_hevc_duration_delta
    )
    if (
        not duration_matches
        and mode == "hevc"
        and target_duration is not None
        and expected_delta is not None
    ):
        duration_matches = math.isclose(
            target_duration - source_duration,
            expected_delta,
            rel_tol=0.0,
            abs_tol=TIMING_ROUNDING_TOLERANCE,
        )
    if duration_matches:
        return []
    return [f"Duration differs: {source_duration} -> {target_duration}"]


def _compare_probe_format(
    source_probe: dict[str, Any],
    target_probe: dict[str, Any],
    mode: str,
    allowed_hevc_duration_delta: float | None,
    hevc_duration_proof: HevcDurationProof | None,
) -> list[str]:
    source_format = source_probe.get("format", {})
    target_format = target_probe.get("format", {})
    errors = _compare_probe_format_start(source_format, target_format)
    errors.extend(
        _compare_probe_format_duration(
            source_format,
            target_format,
            mode,
            allowed_hevc_duration_delta,
            hevc_duration_proof,
        )
    )
    return errors


def _compare_probe_chapters(
    source_probe: dict[str, Any], target_probe: dict[str, Any]
) -> list[str]:
    source_chapters = source_probe.get("chapters", [])
    target_chapters = target_probe.get("chapters", [])
    if isinstance(source_chapters, list) and isinstance(target_chapters, list):
        return compare_chapters(source_chapters, target_chapters)
    if source_chapters != target_chapters:
        return ["Chapter data is malformed"]
    return []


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
    source_streams = list(source_probe.get("streams", []))
    target_streams = list(target_probe.get("streams", []))
    if len(source_streams) != len(target_streams):
        return [f"Stream count differs: {len(source_streams)} -> {len(target_streams)}"]
    if mode == "hevc":
        hevc_stream_errors = _hevc_stream_count_errors(source_probe, target_probe)
        if hevc_stream_errors:
            return hevc_stream_errors
        errors = _compare_hevc_probe_durations(source_probe, target_probe)
    else:
        errors = []
    for position, (source, target) in enumerate(zip(source_streams, target_streams, strict=True)):
        errors.extend(
            _compare_probe_stream(
                position,
                source,
                target,
                mode,
                expected_dimensions,
                require_square_pixels,
                allowed_hevc_duration_delta,
                hevc_duration_proof,
                remux_packet_proof,
                expected_rotation,
            )
        )
    errors.extend(
        _compare_probe_format(
            source_probe,
            target_probe,
            mode,
            allowed_hevc_duration_delta,
            hevc_duration_proof,
        )
    )
    errors.extend(_compare_probe_chapters(source_probe, target_probe))
    return errors
