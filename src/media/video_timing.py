"""Frame, packet, and duration proofs for remux and HEVC outputs."""

import math
from collections.abc import Sequence
from typing import Any

from .video_probe import (
    MAX_HEVC_REORDERED_FRAMES,
    TIMING_ROUNDING_TOLERANCE,
    FrameTiming,
    FrameTimingProof,
    HevcDurationProof,
    PacketDigest,
    VideoPacketTiming,
    frame_count,
    numeric_time,
    stream_timing_tolerance,
    time_base_seconds,
    video_streams,
)


def compare_hevc_frame_timings(
    source_frames: Sequence[FrameTiming],
    target_frames: Sequence[FrameTiming],
    tolerance: float,
    fallback_endpoint_delta: float | None = None,
) -> tuple[list[str], FrameTimingProof | None]:
    if len(source_frames) != len(target_frames):
        return [f"Video frame count differs: {len(source_frames)} -> {len(target_frames)}"], None
    if not source_frames:
        return ["Video frame timing is unavailable"], None
    for position, (source, target) in enumerate(zip(source_frames, target_frames, strict=True)):
        if not math.isclose(source.timestamp, target.timestamp, rel_tol=0.0, abs_tol=tolerance):
            return [
                f"Video frame {position} timestamp differs: "
                f"{source.timestamp} -> {target.timestamp}"
            ], None
    source_final, target_final = source_frames[-1], target_frames[-1]
    endpoint_delta = (
        target_final.timestamp
        + target_final.duration
        - source_final.timestamp
        - source_final.duration
    )
    if abs(endpoint_delta) > source_final.duration:
        # FFprobe can associate an HEVC packet duration with the wrong
        # presentation frame after B-frame reordering. Only an independently
        # matching stream/container endpoint may replace that value.
        if fallback_endpoint_delta is None or abs(fallback_endpoint_delta) > source_final.duration:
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
    for position, (source_digest, target_digest) in enumerate(zip(source, target, strict=True)):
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


def copied_stream_configuration_matches(source: dict[str, Any], target: dict[str, Any]) -> bool:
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
    if (
        source_stream_duration is None
        or target_stream_duration is None
        or source_format_duration is None
        or target_format_duration is None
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
    if not math.isclose(proof.endpoint_delta, 0.0, rel_tol=0.0, abs_tol=tolerance):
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
    *,
    edit_span_proven: bool = False,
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
    source_frame_endpoint = frame_proof.source_final_timestamp + frame_proof.source_final_duration
    target_frame_endpoint = frame_proof.target_final_timestamp + frame_proof.target_final_duration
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
        and (
            edit_span_proven
            or math.isclose(
                target_packet_timing.presentation_endpoint
                - source_packet_timing.presentation_endpoint,
                frame_proof.endpoint_delta,
                rel_tol=0.0,
                abs_tol=TIMING_ROUNDING_TOLERANCE,
            )
        )
    ):
        return None
    stream_delta = target_stream_duration - source_stream_duration
    format_delta = target_format_duration - source_format_duration
    maximum_stream_delta = frame_proof.source_final_duration * (reordered_frames + 1)
    if edit_span_proven and abs(target_frame_endpoint - source_frame_endpoint) > (
        maximum_stream_delta + TIMING_ROUNDING_TOLERANCE
    ):
        return None
    target_format_endpoint = target_format_start + target_format_duration
    if (
        stream_delta > stream_tolerance
        or abs(stream_delta) > maximum_stream_delta + stream_tolerance
        or format_delta > TIMING_ROUNDING_TOLERANCE
        or abs(format_delta) > frame_proof.source_final_duration + TIMING_ROUNDING_TOLERANCE
        or target_format_endpoint < frame_proof.target_final_timestamp - TIMING_ROUNDING_TOLERANCE
    ):
        return None
    return HevcDurationProof(stream_delta, format_delta)
