"""Video probing entry points, verification orchestration, and HEVC support checks.

Parsing, proofs, comparisons, and FFmpeg arguments live in video_probe, video_timing,
video_compare, metadata_compare, and video_args. Keep functions that call names tests patch
here (probe, run, require_tool, exif_json, mp4_layout, video_edit_duration,
video_frame_timings, video_packet_timing, remux_packet_digests) so the patches apply.
"""

import json
import math
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .console import frame_progress, stage, status
from .core import TOOL_READ_TIMEOUT, MediaError, media_kind, require_file, require_tool, run
from .metadata import Overrides, compare_image_rotation, exif_json
from .metadata_compare import (
    compare_camera_metadata,
    compare_capture_date_metadata,
    compare_gps_metadata,
    compare_preview_metadata,
    compare_tag_metadata,
    compare_xiaomi_metadata,
    expected_gps_value,
)
from .mp4 import mp4_layout, validate_remux_rotation, validated_stream_rotation, video_edit_duration
from .video_args import (
    HEVC_SOURCE_PIXEL_FORMATS,
    AlreadyHevcError,
    expected_hevc_dimensions,
    hevc_downscale_requested,
)
from .video_compare import compare_video_probes
from .video_probe import (
    FFPROBE_COMPACT_FORMAT,
    TIMING_ROUNDING_TOLERANCE,
    FrameTiming,
    HevcDurationProof,
    PacketDigest,
    PacketTimingState,
    RemuxPacketState,
    VideoPacketTiming,
    compact_fields,
    copied_stream_packet_spec,
    frame_count,
    frame_scan_duration,
    parse_video_frame_timing,
    progressive_hevc_stream,
    read_probe_lines,
    stream_indexes,
    stream_timing_tolerance,
    video_stream,
    video_streams,
)
from .video_timing import (
    compare_hevc_frame_timings,
    compare_remux_packet_digests,
    hevc_duration_deltas_match,
    matching_hevc_duration_delta,
    proven_hevc_duration_delta,
    proven_hevc_duration_deltas,
)

type ProbePair = tuple[dict[str, Any], dict[str, Any]]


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
        "sha256",
        "-of",
        FFPROBE_COMPACT_FORMAT,
        *(["-select_streams", stream_specifier] if stream_specifier is not None else []),
        str(path),
    ]
    state = RemuxPacketState.create(indexes)
    read_probe_lines(command, state.consume)
    return state.result(path)


def _compare_hevc_timing_metadata(
    source: Path,
    target: Path,
    source_probe: dict[str, Any],
    target_probe: dict[str, Any],
    source_frame_timings: Sequence[FrameTiming],
    target_frame_timings: Sequence[FrameTiming],
) -> tuple[list[str], float | None, HevcDurationProof | None]:
    errors: list[str] = []
    allowed_hevc_duration_delta: float | None = None
    hevc_duration_proof: HevcDurationProof | None = None
    source_videos = video_streams(source_probe)
    target_videos = video_streams(target_probe)
    if len(source_videos) != 1 or len(target_videos) != 1:
        return errors, allowed_hevc_duration_delta, hevc_duration_proof

    source_video = source_videos[0]
    target_video = target_videos[0]
    fallback_endpoint_delta = (
        matching_hevc_duration_delta(
            source_probe,
            target_probe,
            source_frame_timings[-1].duration,
        )
        if source_frame_timings
        else None
    )
    edit_span_proven = False
    if (
        fallback_endpoint_delta is None
        and source_frame_timings
        and target_frame_timings
        and abs(
            target_frame_timings[-1].timestamp
            + target_frame_timings[-1].duration
            - source_frame_timings[-1].timestamp
            - source_frame_timings[-1].duration
        )
        > source_frame_timings[-1].duration
    ):
        edit_span_proven = _hevc_edit_span_matches(
            source, target, source_frame_timings, target_frame_timings
        )
    if edit_span_proven:
        fallback_endpoint_delta = 0.0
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
                edit_span_proven=edit_span_proven,
            )
    return errors, allowed_hevc_duration_delta, hevc_duration_proof


def _hevc_edit_span_matches(
    source: Path,
    target: Path,
    source_frames: Sequence[FrameTiming],
    target_frames: Sequence[FrameTiming],
) -> bool:
    if not source_frames or len(source_frames) != len(target_frames):
        return False
    source_span, target_span = video_edit_duration(source), video_edit_duration(target)
    if source_span is None or target_span is None:
        return False
    endpoint = source_frames[-1].timestamp + source_frames[-1].duration
    return (
        math.isclose(source_span, endpoint, rel_tol=0.0, abs_tol=TIMING_ROUNDING_TOLERANCE)
        and math.isclose(target_span, endpoint, rel_tol=0.0, abs_tol=TIMING_ROUNDING_TOLERANCE)
        and all(
            math.isclose(a.timestamp, b.timestamp, rel_tol=0.0, abs_tol=TIMING_ROUNDING_TOLERANCE)
            for a, b in zip(source_frames, target_frames, strict=True)
        )
    )


def _compare_remux_packet_metadata(
    source: Path,
    target: Path,
    source_probe: dict[str, Any],
    target_probe: dict[str, Any],
) -> tuple[list[str], tuple[PacketDigest, ...] | None]:
    source_packet_digests = remux_packet_digests(source, stream_indexes(source_probe))
    target_packet_digests = remux_packet_digests(target, stream_indexes(target_probe))
    errors = compare_remux_packet_digests(
        source_packet_digests,
        target_packet_digests,
    )
    return errors, source_packet_digests if not errors else None


def _compare_copied_stream_packet_metadata(
    source: Path,
    target: Path,
    source_probe: dict[str, Any],
    target_probe: dict[str, Any],
) -> tuple[list[str], tuple[PacketDigest | None, ...] | None]:
    packet_spec = copied_stream_packet_spec(source_probe, target_probe)
    if packet_spec is None:
        return [], None
    copied_positions, source_indexes, target_indexes = packet_spec
    if not copied_positions:
        return [], None
    copied_types = {
        source_probe["streams"][position]["codec_type"] for position in copied_positions
    }
    # A single index is selected directly; one shared type can select multiple
    # copied streams without hashing video. Mixed layouts retain the full scan.
    specifier = (
        {"audio": "a", "subtitle": "s", "data": "d", "attachment": "t"}.get(
            next(iter(copied_types))
        )
        if len(copied_types) == 1 and len(copied_positions) > 1
        else None
    )
    source_packet_digests = remux_packet_digests(source, source_indexes, stream_specifier=specifier)
    target_packet_digests = remux_packet_digests(target, target_indexes, stream_specifier=specifier)
    errors = compare_remux_packet_digests(
        source_packet_digests,
        target_packet_digests,
        stream_positions=copied_positions,
    )
    if errors:
        return errors, None
    proof: list[PacketDigest | None] = [None for _ in source_probe.get("streams", [])]
    for position, digest in zip(copied_positions, source_packet_digests, strict=True):
        proof[position] = digest
    return [], tuple(proof)


def _compare_video_probe_metadata(
    source: Path,
    target: Path,
    source_probe: dict[str, Any],
    target_probe: dict[str, Any],
    mode: str,
    expected_dimensions: tuple[int, int] | None,
    require_square_pixels: bool,
    expected_rotation: int | None,
) -> list[str]:
    errors: list[str] = []
    allowed_hevc_duration_delta: float | None = None
    hevc_duration_proof: HevcDurationProof | None = None
    remux_packet_proof: Sequence[PacketDigest | None] | None = None
    if mode == "hevc":
        source_probe, source_frames = hevc_frame_probe(
            source, source_probe, label="Scanning source video frames"
        )
        target_probe, target_frames = hevc_frame_probe(
            target, target_probe, label="Scanning output video frames"
        )
        timing_errors, allowed_hevc_duration_delta, hevc_duration_proof = (
            _compare_hevc_timing_metadata(
                source, target, source_probe, target_probe, source_frames, target_frames
            )
        )
        errors.extend(timing_errors)
    if mode == "remux":
        packet_errors, remux_packet_proof = _compare_remux_packet_metadata(
            source, target, source_probe, target_probe
        )
        errors.extend(packet_errors)
    elif mode == "hevc":
        packet_errors, remux_packet_proof = _compare_copied_stream_packet_metadata(
            source, target, source_probe, target_probe
        )
        errors.extend(packet_errors)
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
    return errors


def _compare_video_file_metadata(
    source: Path,
    target: Path,
    mode: str,
    expected_dimensions: tuple[int, int] | None,
    require_square_pixels: bool,
    expected_rotation: int | None,
    probes: ProbePair | None = None,
) -> list[str]:
    source_probe, target_probe = (probe(source), probe(target)) if probes is None else probes
    if mode not in {"hevc", "remux", "verify"}:
        return []
    errors = _compare_video_probe_metadata(
        source,
        target,
        source_probe,
        target_probe,
        mode,
        expected_dimensions,
        require_square_pixels,
        expected_rotation,
    )
    if mode in {"hevc", "remux"} and mp4_layout(target).faststart is not True:
        errors.append("Output is not faststart")
    return errors


def compare_metadata(
    source: Path,
    target: Path,
    overrides: Overrides,
    mode: str,
    expected_dimensions: tuple[int, int] | None = None,
    require_square_pixels: bool = False,
    expected_rotation: int | None = None,
    probes: ProbePair | None = None,
) -> list[str]:
    kind = media_kind(source)
    source_meta, target_meta = exif_json(source), exif_json(target)
    expected_gps = expected_gps_value(source_meta, overrides)
    errors = compare_gps_metadata(source_meta, target_meta, kind, overrides, expected_gps)
    errors.extend(compare_tag_metadata(source_meta, target_meta, overrides))
    errors.extend(compare_capture_date_metadata(source_meta, target_meta, kind, overrides))
    errors.extend(compare_camera_metadata(source_meta, target_meta))
    errors.extend(compare_preview_metadata(source_meta, target_meta))
    errors.extend(compare_xiaomi_metadata(source, target, source_meta, target_meta))
    image_rotation = overrides.rotation if expected_rotation is None else expected_rotation
    if kind == "image" and image_rotation is not None:
        errors.extend(compare_image_rotation(source, target, image_rotation, overrides))
    if kind == "video":
        errors.extend(
            _compare_video_file_metadata(
                source,
                target,
                mode,
                expected_dimensions,
                require_square_pixels,
                expected_rotation,
                probes,
            )
        )
    return errors


def infer_verify_mode(source: Path, target: Path, probes: ProbePair | None = None) -> str:
    if media_kind(source) != "video":
        return "copy"
    source_probe, target_probe = (probe(source), probe(target)) if probes is None else probes
    source_video, target_video = video_stream(source_probe), video_stream(target_probe)
    if source_video is None or target_video is None:
        raise MediaError("Could not infer verification mode without video streams.")
    source_codec = source_video.get("codec_name")
    target_codec = target_video.get("codec_name")
    if source_codec != "hevc" and target_codec == "hevc":
        return "hevc"
    if source_codec == target_codec:
        return "remux"
    raise MediaError("Could not infer verification mode; use --mode hevc, remux, or metadata.")


def _resolve_verify_mode(
    source: Path,
    target: Path,
    mode: str,
    expected_dimensions: tuple[int, int] | None,
    max_long_edge: int | None,
    probes: ProbePair | None = None,
) -> str:
    if mode != "auto":
        return "copy" if mode == "metadata" else mode
    if max_long_edge is not None or expected_dimensions is not None:
        return "hevc"
    return infer_verify_mode(source, target, probes)


def _validate_verify_options(
    mode: str,
    *,
    max_long_edge: int | None,
    expected_rotation: int | None,
    image: bool = False,
) -> None:
    if expected_rotation is not None and mode != ("copy" if image else "remux"):
        raise MediaError("--rotate requires image metadata or video remux verification.")
    if max_long_edge is not None and mode != "hevc":
        raise MediaError("--maxlongedge is only valid for HEVC verification.")
    if max_long_edge is not None and max_long_edge < 2:
        raise MediaError("--maxlongedge must be at least 2 pixels.")


def _resolve_expected_dimensions(
    source: Path,
    mode: str,
    expected_dimensions: tuple[int, int] | None,
    max_long_edge: int | None,
    probes: ProbePair | None = None,
) -> tuple[int, int] | None:
    if mode != "hevc" or expected_dimensions is not None:
        return expected_dimensions
    source_video = video_stream(probe(source) if probes is None else probes[0])
    if source_video is None:
        raise MediaError("HEVC verification requires a source video stream.")
    return expected_hevc_dimensions(source_video, max_long_edge)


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
    # Fresh for each verification operation, after all output writes are complete.
    probes = (
        (probe(source_path), probe(target_path)) if media_kind(source_path) == "video" else None
    )
    resolved_mode = _resolve_verify_mode(
        source_path, target_path, mode, expected_dimensions, max_long_edge, probes
    )
    _validate_verify_options(
        resolved_mode,
        max_long_edge=max_long_edge,
        expected_rotation=expected_rotation,
        image=media_kind(source_path) == "image",
    )
    expected_dimensions = _resolve_expected_dimensions(
        source_path, resolved_mode, expected_dimensions, max_long_edge, probes
    )
    stage("Verifying metadata and media preservation...")
    errors = compare_metadata(
        source_path,
        target_path,
        overrides or Overrides(),
        resolved_mode,
        expected_dimensions=expected_dimensions,
        require_square_pixels=resolved_mode == "hevc" and max_long_edge is not None,
        expected_rotation=expected_rotation,
        probes=probes,
    )
    if errors:
        raise MediaError("Verification failed:\n  - " + "\n  - ".join(errors))
    status("Verification: OK", "success")


def assert_hevc_supported(
    data: dict[str, Any], *, max_long_edge: int | None = None, source: Path | None = None
) -> None:
    streams = video_streams(data)
    if not streams:
        raise MediaError("HEVC conversion requires a video stream.")
    if len(streams) != 1:
        raise MediaError("The HEVC preset requires exactly one video stream.")
    stream = streams[0]
    validated_stream_rotation(stream)
    if stream.get("codec_name") == "hevc" and not hevc_downscale_requested(stream, max_long_edge):
        raise AlreadyHevcError(
            "Input already uses HEVC; use `-r 1080p` only to downscale a larger "
            "video, or use `media remux INPUT OUTPUT`."
        )
    side_types = {
        str(item.get("side_data_type", "")).lower() for item in stream.get("side_data_list", [])
    }
    if stream.get("color_transfer") in {"arib-std-b67", "smpte2084"} or any(
        "dovi" in item or "mastering display" in item for item in side_types
    ):
        raise MediaError("The HEVC preset refuses HDR/Dolby Vision.")
    pixel_format = str(stream.get("pix_fmt", ""))
    alpha_prefixes = ("abgr", "argb", "ayuv", "bgra", "gbrap", "rgba", "ya", "yuva")
    if pixel_format.startswith(alpha_prefixes) or pixel_format == "pal8":
        raise MediaError("The HEVC preset does not support alpha video.")
    if pixel_format not in HEVC_SOURCE_PIXEL_FORMATS:
        raise MediaError(
            f"The HEVC preset refuses source pixel format {pixel_format or 'unknown'}; "
            "conversion to 4:2:0 10-bit could discard chroma or bit-depth information."
        )
    frames = None
    if stream.get("field_order") in (None, "unknown") and source is not None:
        frames = video_frame_timings(
            source,
            label="Checking decoded video field order",
            total_frames=frame_count(stream.get("nb_frames")),
            duration_seconds=frame_scan_duration(data),
        )
    progressive_hevc_stream(stream, frames)
