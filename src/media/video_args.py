"""Fixed HEVC policy and FFmpeg argument builders."""

import math
from collections.abc import Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any

from .core import MediaError
from .mp4 import movie_timescale, stream_rotation, validate_remux_rotation
from .video_probe import effective_dimensions, sample_aspect_ratio, video_streams

COLOR_FIELDS = (
    "color_range",
    "color_space",
    "color_transfer",
    "color_primaries",
    "chroma_location",
)
HEVC_COLOR_VALUES = {
    "color_range": frozenset({"unknown", "tv", "pc"}),
    "color_space": frozenset(
        {
            "unknown",
            "gbr",
            "bt709",
            "fcc",
            "bt470bg",
            "smpte170m",
            "smpte240m",
            "ycgco",
            "ycgco-re",
            "ycgco-ro",
            "bt2020nc",
            "bt2020c",
            "smpte2085",
            "chroma-derived-nc",
            "chroma-derived-c",
            "ictcp",
            "ipt-c2",
        }
    ),
    "color_transfer": frozenset(
        {
            "unknown",
            "bt709",
            "bt470m",
            "bt470bg",
            "smpte170m",
            "smpte240m",
            "linear",
            "log100",
            "log316",
            "iec61966-2-4",
            "bt1361e",
            "iec61966-2-1",
            "bt2020-10",
            "bt2020-12",
            "smpte2084",
            "smpte428",
            "arib-std-b67",
            "vlog",
        }
    ),
    "color_primaries": frozenset(
        {
            "unknown",
            "bt709",
            "bt470m",
            "bt470bg",
            "smpte170m",
            "smpte240m",
            "film",
            "bt2020",
            "smpte428",
            "smpte431",
            "smpte432",
            "jedec-p22",
            "ebu3213",
            "vgamut",
        }
    ),
    "chroma_location": frozenset(
        {
            "unknown",
            "left",
            "center",
            "topleft",
            "top",
            "bottomleft",
            "bottom",
        }
    ),
}
HEVC_CRF = 20
HEVC_PRESET = "slow"
HEVC_PIXEL_FORMAT = "yuv420p10le"
# Disable smoothing in x265 4.4+ to preserve grain and reduce memory use.
HEVC_X265_PARAMS = "no-mcstf=1"

HEVC_SOURCE_PIXEL_FORMATS = frozenset(
    {
        "gray",
        "gray9be",
        "gray9le",
        "gray10be",
        "gray10le",
        "nv12",
        "nv21",
        "p010be",
        "p010le",
        "yuv420p",
        "yuv420p9be",
        "yuv420p9le",
        "yuv420p10be",
        "yuv420p10le",
        "yuvj420p",
    }
)


class AlreadyHevcError(MediaError):
    """An HEVC input does not need the requested downscale."""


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
    width, height = (
        max(2, math.floor(value * scale / 2) * 2) for value in (display_width, display_height)
    )
    return width, height


def hevc_display_dimensions(source_stream: dict[str, Any]) -> tuple[Fraction, Fraction]:
    width, height = effective_dimensions(source_stream)
    if width <= 0 or height <= 0:
        raise MediaError("Could not determine source video dimensions.")
    ratio = sample_aspect_ratio(source_stream)
    if source_stream.get("sample_aspect_ratio") is not None and ratio is None:
        raise MediaError(
            f"Malformed video sample aspect ratio: {source_stream['sample_aspect_ratio']}"
        )
    ratio = ratio or Fraction(1)
    rotated = round(abs(stream_rotation(source_stream))) % 180 == 90
    display_width = Fraction(width) if rotated else Fraction(width) * ratio
    display_height = Fraction(height) * ratio if rotated else Fraction(height)
    return display_width, display_height


def hevc_downscale_requested(source_stream: dict[str, Any], max_long_edge: int | None) -> bool:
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


def stream_map_arguments(dropped_indexes: Sequence[int] = ()) -> list[str]:
    arguments = ["-map", "0"]
    for index in dropped_indexes:
        arguments.extend(["-map", f"-0:{index}"])
    return arguments


def remux_arguments(
    source: Path,
    target: Path,
    rotation: int | None = None,
    dropped_indexes: Sequence[int] = (),
) -> list[str]:
    validate_remux_rotation(rotation)
    arguments = ["-y"]
    if rotation is not None:
        arguments.extend(["-display_rotation:v:0", str(rotation)])
    arguments.extend(
        [
            "-i",
            str(source),
            *stream_map_arguments(dropped_indexes),
            "-map_metadata",
            "0",
            "-map_chapters",
            "0",
            "-c",
            "copy",
            "-movflags",
            "+faststart+use_metadata_tags",
            str(target),
        ]
    )
    return arguments


def preservation_timing_arguments(source: Path, data: dict[str, Any]) -> list[str]:
    scale = movie_timescale(source)
    if scale > 2**31 - 1:
        raise MediaError("The source movie timescale exceeds FFmpeg's supported range.")
    arguments = [
        "-copyts",
        "-avoid_negative_ts",
        "disabled",
        "-movie_timescale",
        str(scale),
    ]
    time_bases: set[Fraction] = set()
    for stream in video_streams(data):
        try:
            time_base = Fraction(str(stream.get("time_base")))
        except ValueError, ZeroDivisionError:
            raise MediaError("Could not determine the source video time base.") from None
        if time_base <= 0:
            raise MediaError("Invalid source video time base.")
        time_bases.add(time_base)
    # FFmpeg's option applies to all video tracks. Mixed clocks must still pass
    # the per-stream verifier rather than being coerced to one shared clock.
    if len(time_bases) == 1:
        time_base = next(iter(time_bases))
        if time_base.numerator == 1 and time_base.denominator <= 2**31 - 1:
            arguments.extend(["-video_track_timescale", str(time_base.denominator)])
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
            raise MediaError(
                f"Cannot convert to HEVC: the color setting {field}={value} cannot be kept."
            )
        values.append(f"{option_names[field]}={value}")
    return "setparams=" + ":".join(values) if values else None


def hevc_arguments(
    source: Path,
    target: Path,
    max_long_edge: int | None = None,
    source_stream: dict[str, Any] | None = None,
    dropped_indexes: Sequence[int] = (),
) -> list[str]:
    arguments = [
        "-y",
        "-i",
        str(source),
        *stream_map_arguments(dropped_indexes),
        "-map_metadata",
        "0",
        "-map_chapters",
        "0",
        "-c",
        "copy",
        "-c:v:0",
        "libx265",
        "-preset:v:0",
        HEVC_PRESET,
        "-crf:v:0",
        str(HEVC_CRF),
        "-x265-params:v:0",
        HEVC_X265_PARAMS,
        "-pix_fmt:v:0",
        HEVC_PIXEL_FORMAT,
        "-tag:v:0",
        "hvc1",
        "-fps_mode:v:0",
        "passthrough",
        "-enc_time_base:v:0",
        "demux",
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
