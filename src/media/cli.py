#!/usr/bin/env python3
"""Safely inspect, edit, convert, and verify archived media."""

from __future__ import annotations

import argparse
import datetime as dt
import filecmp
from fractions import Fraction
import hashlib
import json
import math
import os
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterable, Sequence

IMAGE_EXTENSIONS = {".heic", ".jpeg", ".jpg", ".png", ".webp"}
VIDEO_EXTENSIONS = {".m4v", ".mov", ".mp4"}
MEDIA_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS
XIAOMI_PREFIXES = (b"com.android.", b"com.xiaomi.", b"xiaomi.")
VIDEO_GPS_TAGS = (
    "ItemList:GPSCoordinates",
    "Keys:GPSCoordinates",
    "UserData:GPSCoordinates",
    "UserData:LocationInformation",
)
IMAGE_DATE_TAGS = (
    "ExifIFD:DateTimeOriginal",
    "ExifIFD:CreateDate",
    "XMP-exif:DateTimeOriginal",
    "XMP-xmp:CreateDate",
    "XMP-photoshop:DateCreated",
)
IMPORTANT_TAGS = (
    "-FileType", "-MIMEType", "-GPS:GPSLatitude", "-GPS:GPSLatitudeRef",
    "-GPS:GPSLongitude", "-GPS:GPSLongitudeRef", "-Composite:GPSLatitude",
    "-Composite:GPSLongitude", "-XMP-exif:GPSLatitude",
    "-XMP-exif:GPSLongitude", "-ItemList:GPSCoordinates",
    "-Keys:GPSCoordinates", "-UserData:GPSCoordinates",
    "-UserData:LocationInformation", "-DateTimeOriginal", "-EXIF:CreateDate",
    "-XMP-xmp:CreateDate", "-XMP-photoshop:DateCreated",
    "-QuickTime:CreateDate", "-TrackCreateDate",
    "-MediaCreateDate", "-Keys:CreationDate", "-Make", "-Model",
    "-Android*", "-Xiaomi*", "-VideoFileType", "-XMP-digiKam:TagsList",
    "-PreviewImage",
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
REMUX_ROTATIONS = (0, -90, 90, 180)
HEVC_SOURCE_PIXEL_FORMATS = frozenset({
    "gray", "gray9be", "gray9le", "gray10be", "gray10le",
    "nv12", "nv21", "p010be", "p010le",
    "yuv420p", "yuv420p9be", "yuv420p9le", "yuv420p10be", "yuv420p10le",
    "yuvj420p",
})
TIMING_ROUNDING_TOLERANCE = 0.002
MAX_HEVC_REORDERED_FRAMES = 16
FILENAME_TIMESTAMP = re.compile(r"(\d{8})_(\d{6})")


class MediaError(RuntimeError):
    pass


@dataclass(frozen=True)
class Box:
    kind: str
    offset: int
    size: int
    header_size: int

    @property
    def payload_offset(self) -> int:
        return self.offset + self.header_size

    @property
    def end(self) -> int:
        return self.offset + self.size


@dataclass(frozen=True)
class Mp4Layout:
    top_level: tuple[Box, ...]
    moov_children: tuple[Box, ...]

    @property
    def fragmented(self) -> bool:
        return any(box.kind == "moof" for box in self.top_level)

    @property
    def faststart(self) -> bool | None:
        if self.fragmented:
            return None
        moov = next((box for box in self.top_level if box.kind == "moov"), None)
        mdat = next((box for box in self.top_level if box.kind == "mdat"), None)
        return None if moov is None or mdat is None else moov.offset < mdat.offset


@dataclass
class Overrides:
    gps: str | None = None
    date: str | None = None
    tagadd: list[str] = field(default_factory=list)
    tagremove: list[str] = field(default_factory=list)
    tagsreplace: list[str] = field(default_factory=list)

    @property
    def requested(self) -> bool:
        return bool(
            self.gps is not None
            or self.date is not None
            or self.tagadd
            or self.tagremove
            or self.tagsreplace
        )


@dataclass(frozen=True)
class AtomBaseline:
    hashes: dict[str, str]
    gps_groups: frozenset[str]
    has_keys_creation_date: bool


@dataclass(frozen=True)
class PreparedEdit:
    path: Path
    temporary: Path
    identity: tuple[int, int, int, int]


@dataclass(frozen=True)
class OutputTarget:
    path: Path
    identity: tuple[int, int, int, int] | None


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


def run(command: Sequence[str], *, capture: bool = True, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            list(command), check=False, text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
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


def read_boxes(path: Path, start: int = 0, end: int | None = None) -> tuple[Box, ...]:
    file_size = path.stat().st_size
    limit = file_size if end is None else end
    if start < 0 or limit < start or limit > file_size:
        raise MediaError(f"Invalid MP4 box range: {path}")
    boxes: list[Box] = []
    position = start
    with path.open("rb") as stream:
        while position < limit:
            if limit - position < 8:
                raise MediaError(f"Truncated MP4 box header at byte {position}: {path}")
            stream.seek(position)
            header = stream.read(16)
            size32, kind_bytes = struct.unpack(">I4s", header[:8])
            header_size = 8
            if size32 == 1:
                if len(header) < 16:
                    raise MediaError(f"Truncated extended MP4 box at byte {position}: {path}")
                size = struct.unpack(">Q", header[8:16])[0]
                header_size = 16
            elif size32 == 0:
                size = limit - position
            else:
                size = size32
            if size < header_size or position + size > limit:
                kind = kind_bytes.decode("latin-1")
                raise MediaError(f"Invalid {kind!r} box at byte {position} with size {size}: {path}")
            boxes.append(Box(kind_bytes.decode("latin-1"), position, size, header_size))
            position += size
    return tuple(boxes)


def mp4_layout(path: Path) -> Mp4Layout:
    top_level = read_boxes(path)
    moov = [box for box in top_level if box.kind == "moov"]
    if len(moov) != 1:
        raise MediaError(f"Expected one top-level moov box, found {len(moov)}: {path}")
    return Mp4Layout(top_level, read_boxes(path, moov[0].payload_offset, moov[0].end))


def direct_boxes(layout: Mp4Layout, kind: str) -> list[Box]:
    return [box for box in layout.moov_children if box.kind == kind]


def box_hash(path: Path, box: Box) -> str:
    digest = hashlib.sha256()
    remaining = box.size
    with path.open("rb") as stream:
        stream.seek(box.offset)
        while remaining:
            chunk = stream.read(min(1024 * 1024, remaining))
            if not chunk:
                raise MediaError(f"Unexpected end of file while hashing {box.kind}: {path}")
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()


def box_contains_any(path: Path, box: Box, needles: Sequence[bytes]) -> bool:
    overlap = max(map(len, needles)) - 1
    previous = b""
    remaining = box.size
    with path.open("rb") as stream:
        stream.seek(box.offset)
        while remaining:
            chunk = stream.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            data = previous + chunk
            if any(needle in data for needle in needles):
                return True
            previous = data[-overlap:]
            remaining -= len(chunk)
    return False


def detects_xiaomi(path: Path, layout: Mp4Layout | None = None) -> bool:
    if path.suffix.lower() not in VIDEO_EXTENSIONS:
        return False
    current = layout or mp4_layout(path)
    return any(
        box_contains_any(path, box, XIAOMI_PREFIXES)
        for kind in ("udta", "meta")
        for box in direct_boxes(current, kind)
    )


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


def exif_json(
    path: Path,
    tags: Iterable[str] = IMPORTANT_TAGS,
    *,
    numeric: bool = True,
    binary: bool = False,
) -> dict[str, Any]:
    command = [
        require_tool("exiftool"), "-j", "-a", "-G1", "-s", "-api", "QuickTimeUTC=1",
        "-api", "LargeFileSupport=1",
    ]
    if numeric:
        command.append("-n")
    if binary:
        command.append("-b")
    command.extend(tags)
    command.append(str(path))
    try:
        values = json.loads(run(command).stdout)
    except json.JSONDecodeError as error:
        raise MediaError(f"ExifTool returned invalid JSON for {path}: {error}") from error
    return values[0] if values else {}


def normalize_list(value: Any) -> list[str]:
    if value is None:
        return []
    return [str(item) for item in (value if isinstance(value, list) else [value])]


def current_tags(metadata: dict[str, Any]) -> list[str]:
    return normalize_list(metadata.get("XMP-digiKam:TagsList"))


def gps_value(metadata: dict[str, Any]) -> tuple[float, float] | None:
    pairs = (
        ("Composite:GPSLatitude", "Composite:GPSLongitude", None, None),
        ("XMP-exif:GPSLatitude", "XMP-exif:GPSLongitude", None, None),
        ("GPS:GPSLatitude", "GPS:GPSLongitude", "GPS:GPSLatitudeRef", "GPS:GPSLongitudeRef"),
    )
    for latitude_key, longitude_key, latitude_ref_key, longitude_ref_key in pairs:
        latitude = metadata.get(latitude_key)
        longitude = metadata.get(longitude_key)
        if latitude is None or longitude is None:
            continue
        try:
            result = float(latitude), float(longitude)
        except (TypeError, ValueError):
            continue
        if latitude_ref_key and str(metadata.get(latitude_ref_key, "")).upper() == "S":
            result = -abs(result[0]), result[1]
        if longitude_ref_key and str(metadata.get(longitude_ref_key, "")).upper() == "W":
            result = result[0], -abs(result[1])
        return result
    return None


def has_valid_gps(metadata: dict[str, Any]) -> bool:
    value = gps_value(metadata)
    return bool(
        value is not None
        and all(math.isfinite(coordinate) for coordinate in value)
        and -90 <= value[0] <= 90
        and -180 <= value[1] <= 180
    )


def gps_groups(metadata: dict[str, Any]) -> frozenset[str]:
    return frozenset(tag for tag in VIDEO_GPS_TAGS if tag in metadata)


def gps_representations(metadata: dict[str, Any], kind: str) -> frozenset[str]:
    if kind == "video":
        return gps_groups(metadata)
    representations: set[str] = set()
    if "GPS:GPSLatitude" in metadata and "GPS:GPSLongitude" in metadata:
        representations.add("EXIF")
    if "XMP-exif:GPSLatitude" in metadata and "XMP-exif:GPSLongitude" in metadata:
        representations.add("XMP-exif")
    return frozenset(representations)


def expected_gps_representations(
    metadata: dict[str, Any], kind: str, overrides: Overrides
) -> frozenset[str]:
    existing = gps_representations(metadata, kind)
    if overrides.gps is None:
        return existing
    if existing:
        return existing
    return frozenset({"EXIF" if kind == "image" else "Keys:GPSCoordinates"})


def image_date_values(metadata: dict[str, Any]) -> dict[str, str]:
    return {key: str(metadata[key]) for key in IMAGE_DATE_TAGS if key in metadata}


def image_gps_values(metadata: dict[str, Any]) -> dict[str, tuple[float, float]]:
    values: dict[str, tuple[float, float]] = {}
    if "GPS:GPSLatitude" in metadata and "GPS:GPSLongitude" in metadata:
        try:
            latitude = float(metadata["GPS:GPSLatitude"])
            longitude = float(metadata["GPS:GPSLongitude"])
        except (TypeError, ValueError):
            pass
        else:
            if str(metadata.get("GPS:GPSLatitudeRef", "")).upper() == "S":
                latitude = -abs(latitude)
            if str(metadata.get("GPS:GPSLongitudeRef", "")).upper() == "W":
                longitude = -abs(longitude)
            values["EXIF"] = (latitude, longitude)
    if "XMP-exif:GPSLatitude" in metadata and "XMP-exif:GPSLongitude" in metadata:
        try:
            values["XMP-exif"] = (
                float(metadata["XMP-exif:GPSLatitude"]),
                float(metadata["XMP-exif:GPSLongitude"]),
            )
        except (TypeError, ValueError):
            pass
    return values


def is_xiaomi_metadata_key(key: str) -> bool:
    return "Android" in key or "Xiaomi" in key or key.endswith(":VideoFileType")


def xiaomi_metadata_values(path: Path, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    keys = [key for key in (metadata or exif_json(path)) if is_xiaomi_metadata_key(key)]
    if not keys:
        return {}
    values = exif_json(path, (f"-{key}" for key in keys), binary=True)
    return {key: values.get(key) for key in keys}


def parse_gps(value: str) -> tuple[str, str]:
    parts = [part.strip() for part in value.split(",")]
    if len(parts) != 2 or not all(parts):
        raise MediaError('GPS must use "latitude,longitude".')
    try:
        latitude, longitude = map(Decimal, parts)
    except InvalidOperation as error:
        raise MediaError(f"Invalid GPS coordinates: {value}") from error
    if not latitude.is_finite() or not longitude.is_finite():
        raise MediaError(f"Invalid GPS coordinates: {value}")
    if not Decimal("-90") <= latitude <= Decimal("90"):
        raise MediaError("Latitude must be between -90 and 90.")
    if not Decimal("-180") <= longitude <= Decimal("180"):
        raise MediaError("Longitude must be between -180 and 180.")
    canonical = lambda number: "0" if number == 0 else format(number, "f")
    return canonical(latitude), canonical(longitude)


def parse_date(value: str) -> str:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2})?", value):
        raise MediaError("Date must use YYYY-MM-DD or YYYY-MM-DD HH:MM.")
    try:
        parsed = dt.datetime.fromisoformat(
            value if " " in value else f"{value} 00:00"
        )
    except ValueError as error:
        raise MediaError(f"Invalid date: {value}") from error
    expected = parsed.isoformat(sep=" ", timespec="minutes")
    if expected != (value if " " in value else f"{value} 00:00"):
        raise MediaError(f"Invalid date: {value}")
    return value


def exif_capture_date(value: str) -> str:
    date, separator, capture_time = parse_date(value).partition(" ")
    return f"{date.replace('-', ':')} {capture_time if separator else '12:00'}:00"


def validate_tags(values: Iterable[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        tag = value.strip()
        if not tag:
            raise MediaError("Tags must not be empty.")
        if tag not in result:
            result.append(tag)
    return result


def apply_tag_changes(existing: list[str], overrides: Overrides) -> list[str]:
    if overrides.tagsreplace:
        return validate_tags(overrides.tagsreplace)
    values = list(existing)
    for tag in validate_tags(overrides.tagremove):
        values = [item for item in values if item != tag]
    for tag in validate_tags(overrides.tagadd):
        if tag not in values:
            values.append(tag)
    return values


def validate_overrides(overrides: Overrides) -> None:
    if overrides.tagsreplace and (overrides.tagadd or overrides.tagremove):
        raise MediaError("--tagsreplace cannot be combined with --tagadd or --tagremove.")
    if overrides.gps is not None:
        parse_gps(overrides.gps)
    if overrides.date is not None:
        parse_date(overrides.date)
    validate_tags(overrides.tagadd)
    validate_tags(overrides.tagremove)
    validate_tags(overrides.tagsreplace)


def replace_location_coordinates(value: str, latitude: str, longitude: str) -> str:
    if not re.search(r"\bLat=[^ ]+", value) or not re.search(r"\bLon=[^ ]+", value):
        raise MediaError("Could not safely update UserData:LocationInformation.")
    value = re.sub(r"\bLat=[^ ]+", f"Lat={latitude}", value, count=1)
    return re.sub(r"\bLon=[^ ]+", f"Lon={longitude}", value, count=1)


def exif_write_base(path: Path, direct_edit: bool) -> list[str]:
    return [
        require_tool("exiftool"),
        "-overwrite_original_in_place" if direct_edit else "-overwrite_original",
        "-P", "-api", "LargeFileSupport=1",
    ]


def apply_overrides(path: Path, overrides: Overrides, *, direct_edit: bool) -> None:
    validate_overrides(overrides)
    if not overrides.requested:
        return
    kind = media_kind(path)
    before = exif_json(path)
    command = exif_write_base(path, direct_edit)
    if overrides.gps is not None:
        latitude, longitude = parse_gps(overrides.gps)
        if kind == "image":
            representations = gps_representations(before, kind) or frozenset({"EXIF"})
            if "EXIF" in representations:
                command.extend([
                    f"-GPSLatitude={latitude.lstrip('-')}",
                    f"-GPSLatitudeRef={'S' if latitude.startswith('-') else 'N'}",
                    f"-GPSLongitude={longitude.lstrip('-')}",
                    f"-GPSLongitudeRef={'W' if longitude.startswith('-') else 'E'}",
                ])
            if "XMP-exif" in representations:
                command.extend([
                    f"-XMP-exif:GPSLatitude={latitude}",
                    f"-XMP-exif:GPSLongitude={longitude}",
                ])
        else:
            groups = gps_groups(before) or frozenset({"Keys:GPSCoordinates"})
            for group in sorted(groups):
                if group == "UserData:LocationInformation":
                    readable = exif_json(path, ("-UserData:LocationInformation",), numeric=False).get(group)
                    if not isinstance(readable, str):
                        raise MediaError("Could not read UserData:LocationInformation.")
                    command.append(f"-{group}={replace_location_coordinates(readable, latitude, longitude)}")
                else:
                    command.append(f"-{group}={latitude}, {longitude}")
    if overrides.date is not None:
        exif_date = exif_capture_date(overrides.date)
        if kind == "image":
            date_tags = image_date_values(before) or {
                "ExifIFD:DateTimeOriginal": "",
                "ExifIFD:CreateDate": "",
            }
            command.extend(f"-{tag}={exif_date}" for tag in date_tags)
        else:
            command.extend([
                "-api", "QuickTimeUTC=1", f"-QuickTime:CreateDate={exif_date}Z",
                f"-TrackCreateDate={exif_date}Z", f"-MediaCreateDate={exif_date}Z",
            ])
            if "Keys:CreationDate" in before:
                command.append(f"-Keys:CreationDate={exif_date}+00:00")
    if overrides.tagsreplace:
        command.append("-XMP-digiKam:TagsList=")
        command.extend(f"-XMP-digiKam:TagsList+={tag}" for tag in validate_tags(overrides.tagsreplace))
    else:
        command.extend(f"-XMP-digiKam:TagsList-={tag}" for tag in validate_tags(overrides.tagremove))
        for tag in validate_tags(overrides.tagadd):
            command.extend([f"-XMP-digiKam:TagsList-={tag}", f"-XMP-digiKam:TagsList+={tag}"])
    command.append(str(path))
    run(command)


def copy_metadata_with_exiftool(source: Path, target: Path) -> None:
    kind = media_kind(target)
    cleanup = exif_write_base(target, False)
    if kind == "image":
        cleanup.extend([
            "-EXIF:All=", "-XMP:All=", "-IPTC:All=", "-ICC_Profile=",
        ])
    else:
        cleanup.extend([
            "-XMP:All=", "-QuickTime:CreateDate=", "-TrackCreateDate=",
            "-MediaCreateDate=",
            "-ItemList:GPSCoordinates=", "-Keys:GPSCoordinates=",
            "-UserData:GPSCoordinates=", "-UserData:LocationInformation=",
            "-Keys:CreationDate=", "-Keys:Make=", "-Keys:Model=",
        ])
    cleanup.append(str(target))
    cleanup_result = run(cleanup, check=False)
    cleanup_detail = (cleanup_result.stdout or "") + (cleanup_result.stderr or "")
    if cleanup_result.returncode not in (0, 1) or (
        cleanup_result.returncode == 1 and "Nothing to do" not in cleanup_detail
    ):
        raise MediaError(f"ExifTool metadata cleanup failed: {cleanup_detail.strip()}")

    command = exif_write_base(target, False) + ["-TagsFromFile", str(source)]
    if kind == "image":
        command.extend([
            "-EXIF:All", "-XMP:All", "-IPTC:All", "-ICC_Profile", "--Orientation",
            "--ExifImageWidth", "--ExifImageHeight", "--ImageWidth", "--ImageHeight",
            "--PixelXDimension", "--PixelYDimension",
        ])
    else:
        command.extend([
            "-XMP:All", "-QuickTime:CreateDate", "-TrackCreateDate", "-MediaCreateDate",
            "-ItemList:GPSCoordinates", "-Keys:GPSCoordinates", "-UserData:GPSCoordinates",
            "-UserData:LocationInformation", "-Keys:CreationDate", "-Keys:Make", "-Keys:Model",
        ])
    command.append(str(target))
    result = run(command, check=False)
    combined = (result.stdout or "") + (result.stderr or "")
    if result.returncode not in (0, 1) or (result.returncode == 1 and "Nothing to do" not in combined):
        raise MediaError(f"ExifTool metadata restoration failed: {combined.strip()}")


def file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def restore_xiaomi_atoms(source: Path, target: Path) -> AtomBaseline:
    mp4extract, mp4edit = require_tool("mp4extract"), require_tool("mp4edit")
    source_layout, target_layout = mp4_layout(source), mp4_layout(target)
    atoms: list[tuple[int, Box]] = []
    for kind in ("udta", "meta"):
        source_matches = direct_boxes(source_layout, kind)
        target_matches = direct_boxes(target_layout, kind)
        if len(source_matches) > 1 or len(target_matches) > 1:
            raise MediaError(f"Multiple direct moov/{kind} boxes are not supported.")
        if source_matches:
            atoms.append((source_layout.moov_children.index(source_matches[0]), source_matches[0]))
    if not atoms:
        raise MediaError("Xiaomi metadata was detected without a restorable moov atom.")

    metadata = exif_json(source)
    hashes: dict[str, str] = {}
    with tempfile.TemporaryDirectory(prefix="media-atoms-") as temporary:
        work = Path(temporary)
        atom_files: dict[str, Path] = {}
        for _, box in atoms:
            atom_file = work / f"source.{box.kind}"
            run([mp4extract, f"moov/{box.kind}", str(source), str(atom_file)])
            atom_files[box.kind] = atom_file
            hashes[box.kind] = file_hash(atom_file)

        commands: list[str] = []
        remaining = len(target_layout.moov_children)
        for kind in ("udta", "meta"):
            if direct_boxes(target_layout, kind):
                commands.extend(["--remove", f"moov/{kind}"])
                remaining -= 1
        inserted = 0
        for source_position, box in sorted(atoms):
            position = min(source_position, remaining + inserted)
            commands.extend(["--insert", f"moov:{atom_files[box.kind]}:{position}"])
            inserted += 1

        edited = work / f"edited{target.suffix}"
        run([mp4edit, *commands, str(target), str(edited)])
        if not edited.is_file() or not edited.stat().st_size:
            raise MediaError("Bento4 did not create a restored output.")
        restored_layout = mp4_layout(edited)
        for kind, expected_hash in hashes.items():
            matches = direct_boxes(restored_layout, kind)
            if len(matches) != 1:
                raise MediaError(f"Restored output does not contain exactly one moov/{kind} box.")
            extracted = work / f"restored.{kind}"
            run([mp4extract, f"moov/{kind}", str(edited), str(extracted)])
            if not filecmp.cmp(atom_files[kind], extracted, shallow=False):
                raise MediaError(f"Restored moov/{kind} is not byte-identical to the source.")
            if file_hash(extracted) != expected_hash:
                raise MediaError(f"Restored moov/{kind} hash differs from the source.")
        os.replace(edited, target)

    return AtomBaseline(hashes, gps_groups(metadata), "Keys:CreationDate" in metadata)


def verify_final_atoms(source: Path, target: Path, baseline: AtomBaseline, overrides: Overrides) -> None:
    allowed: set[str] = set()
    if overrides.gps is not None:
        groups = baseline.gps_groups or frozenset({"Keys:GPSCoordinates"})
        if any(group.startswith("Keys:") for group in groups):
            allowed.add("meta")
        if any(not group.startswith("Keys:") for group in groups):
            allowed.add("udta")
    if overrides.date is not None and baseline.has_keys_creation_date:
        allowed.add("meta")
    layout = mp4_layout(target)
    for kind, expected_hash in baseline.hashes.items():
        matches = direct_boxes(layout, kind)
        if len(matches) != 1:
            raise MediaError(f"Final output does not contain exactly one moov/{kind} box.")
        if kind not in allowed and box_hash(target, matches[0]) != expected_hash:
            raise MediaError(f"Final moov/{kind} differs without a relevant override.")

    source_values = xiaomi_metadata_values(source)
    target_values = xiaomi_metadata_values(target)
    for key, value in source_values.items():
        if target_values.get(key) != value:
            raise MediaError(f"Final Xiaomi/Android metadata differs: {key}")


def stream_rotation(stream: dict[str, Any]) -> float:
    for side_data in stream.get("side_data_list", []):
        if "rotation" in side_data:
            try:
                return float(side_data["rotation"])
            except (TypeError, ValueError):
                pass
    try:
        return float(stream.get("tags", {}).get("rotate", 0))
    except (TypeError, ValueError):
        return 0.0


def validated_stream_rotation(stream: dict[str, Any]) -> float:
    values = [
        item["rotation"]
        for item in stream.get("side_data_list", [])
        if "rotation" in item
    ]
    if "rotate" in stream.get("tags", {}):
        values.append(stream["tags"]["rotate"])
    if not values:
        return 0.0
    try:
        rotations = [float(value) for value in values]
    except (TypeError, ValueError) as error:
        raise MediaError("Malformed video rotation metadata.") from error
    if any(
        not math.isfinite(rotation)
        or not math.isclose(rotation % 90, 0, abs_tol=1e-6)
        for rotation in rotations
    ):
        raise MediaError("Malformed or non-right-angle video rotation metadata.")
    if any(
        not math.isclose((rotation - rotations[0]) % 360, 0, abs_tol=1e-6)
        for rotation in rotations[1:]
    ):
        raise MediaError("Conflicting video rotation metadata.")
    return rotations[0]


def rotation_matches(actual: float, expected: int) -> bool:
    return math.isclose((actual - expected) % 360, 0, abs_tol=1e-6)


def canonical_display_matrix(rotation: int) -> tuple[int, ...]:
    normalized = rotation % 360
    values = {
        0: (65536, 0, 0, 0, 65536, 0, 0, 0, 1073741824),
        90: (0, -65536, 0, 65536, 0, 0, 0, 0, 1073741824),
        180: (-65536, 0, 0, 0, -65536, 0, 0, 0, 1073741824),
        270: (0, 65536, 0, -65536, 0, 0, 0, 0, 1073741824),
    }
    try:
        return values[normalized]
    except KeyError as error:
        raise MediaError(f"Unsupported display rotation: {rotation}") from error


def display_matrix_variants(
    rotation: int, stream: dict[str, Any]
) -> frozenset[tuple[int, ...]]:
    canonical = canonical_display_matrix(rotation)
    variants = {canonical}
    try:
        width = int(stream.get("width") or 0)
        height = int(stream.get("height") or 0)
    except (TypeError, ValueError):
        return frozenset(variants)
    if width <= 0 or height <= 0:
        return frozenset(variants)

    translated = list(canonical)
    scale = 1 << 16
    normalized = rotation % 360
    if normalized == 90:
        translated[7] = width * scale
    elif normalized == 180:
        translated[6] = width * scale
        translated[7] = height * scale
    elif normalized == 270:
        translated[6] = height * scale
    variants.add(tuple(translated))
    return frozenset(variants)


def display_matrix_values(stream: dict[str, Any]) -> tuple[int, ...] | None:
    matrices: list[tuple[int, ...]] = []
    for side_data in stream.get("side_data_list", []):
        if str(side_data.get("side_data_type", "")).lower() != "display matrix":
            continue
        value = side_data.get("displaymatrix")
        if not isinstance(value, str):
            raise MediaError("Malformed video display matrix metadata.")
        matrix: list[int] = []
        for line in value.splitlines():
            _, separator, row = line.partition(":")
            if not separator:
                continue
            numbers = re.findall(r"-?\d+", row)
            if len(numbers) != 3:
                raise MediaError("Malformed video display matrix metadata.")
            matrix.extend(int(number) for number in numbers)
        if len(matrix) != 9:
            raise MediaError("Malformed video display matrix metadata.")
        matrices.append(tuple(matrix))
    if len(matrices) > 1:
        raise MediaError("Multiple video display matrices are not supported.")
    return matrices[0] if matrices else None


def validate_display_matrix(stream: dict[str, Any]) -> None:
    matrix = display_matrix_values(stream)
    if matrix is None:
        return
    rotation = validated_stream_rotation(stream)
    # QuickTime stores affine translation in elements 6 and 7. FFmpeg's
    # pure-rotation option intentionally resets those terms to zero, while
    # some phone encoders use the equivalent frame-bound translation.
    if matrix not in display_matrix_variants(round(rotation), stream):
        raise MediaError(
            "Unsupported non-canonical video display matrix; refusing rotation."
        )


def video_track_tkhd(path: Path) -> Box:
    layout = mp4_layout(path)
    candidates: list[Box] = []
    for track in direct_boxes(layout, "trak"):
        track_children = read_boxes(path, track.payload_offset, track.end)
        tkhd = [box for box in track_children if box.kind == "tkhd"]
        mdia = [box for box in track_children if box.kind == "mdia"]
        if len(tkhd) != 1 or len(mdia) != 1:
            continue
        media_children = read_boxes(path, mdia[0].payload_offset, mdia[0].end)
        handlers = [box for box in media_children if box.kind == "hdlr"]
        if len(handlers) != 1:
            continue
        with path.open("rb") as stream:
            stream.seek(handlers[0].payload_offset + 8)
            handler_type = stream.read(4)
        if handler_type == b"vide":
            candidates.append(tkhd[0])
    if len(candidates) != 1:
        raise MediaError(
            "Rotation requires exactly one identifiable video track in the MP4."
        )
    return candidates[0]


def tkhd_matrix_offset(path: Path, tkhd: Box) -> int:
    with path.open("rb") as stream:
        stream.seek(tkhd.payload_offset)
        version_flags = stream.read(4)
    if len(version_flags) != 4:
        raise MediaError("Malformed video track header.")
    version = version_flags[0]
    if version == 0:
        offset = tkhd.payload_offset + 40
    elif version == 1:
        offset = tkhd.payload_offset + 52
    else:
        raise MediaError(f"Unsupported video track header version: {version}")
    if offset + 9 * 4 > tkhd.end:
        raise MediaError("Malformed video track display matrix.")
    return offset


def set_display_rotation_matrix(path: Path, rotation: int) -> None:
    validate_remux_rotation(rotation)
    tkhd = video_track_tkhd(path)
    offset = tkhd_matrix_offset(path, tkhd)
    matrix = struct.pack(">9i", *canonical_display_matrix(rotation))
    with path.open("r+b") as stream:
        stream.seek(offset)
        stream.write(matrix)
        stream.flush()
        os.fsync(stream.fileno())


def non_display_side_data(stream: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        item
        for item in stream.get("side_data_list", [])
        if str(item.get("side_data_type", "")).lower() != "display matrix"
    ]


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


def capture_date(metadata: dict[str, Any], kind: str) -> str | None:
    keys = (
        IMAGE_DATE_TAGS
        if kind == "image" else ("QuickTime:CreateDate",)
    )
    return next((str(metadata[key]) for key in keys if key in metadata), None)


def is_expected_capture_date(value: str | None, date: str, kind: str) -> bool:
    expected = exif_capture_date(date)
    if value is None or kind == "image":
        return value is not None and value.startswith(expected)
    match = re.fullmatch(
        r"(\d{4}:\d{2}:\d{2} \d{2}:\d{2}:\d{2})(Z|[+-]\d{2}:\d{2})?",
        value,
    )
    if match is None:
        return False
    parsed = dt.datetime.strptime(match.group(1), "%Y:%m:%d %H:%M:%S")
    zone = match.group(2)
    if zone and zone != "Z":
        sign = 1 if zone[0] == "+" else -1
        hours, minutes = map(int, zone[1:].split(":"))
        parsed = parsed.replace(tzinfo=dt.timezone(sign * dt.timedelta(hours=hours, minutes=minutes)))
    else:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    expected_utc = dt.datetime.strptime(expected, "%Y:%m:%d %H:%M:%S").replace(
        tzinfo=dt.timezone.utc
    )
    return parsed.astimezone(dt.timezone.utc) == expected_utc


def date_values(metadata: dict[str, Any], kind: str) -> dict[str, str]:
    if kind == "image":
        return image_date_values(metadata)
    names = {"CreateDate", "TrackCreateDate", "MediaCreateDate", "CreationDate"}
    return {
        key: str(value)
        for key, value in metadata.items()
        if key.rsplit(":", 1)[-1] in names
    }


def camera_values(metadata: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in metadata.items()
        if key.endswith((":Make", ":Model"))
    }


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


def validate_output_path(
    source: Path, value: str | Path, force: bool
) -> OutputTarget:
    requested = Path(value).expanduser()
    output = requested.parent.resolve() / requested.name
    exists = os.path.lexists(output)
    if exists and output.is_symlink():
        raise MediaError(f"Refusing a symbolic-link output: {output}")
    if output == source or (output.exists() and os.path.samefile(source, output)):
        raise MediaError("Source and output must be different files.")
    if exists and not output.is_file():
        raise MediaError(f"Output is not a regular file: {output}")
    if exists and not force:
        raise MediaError(f"Output already exists; use --force to replace it: {output}")
    if not output.parent.is_dir():
        raise MediaError(f"Output directory does not exist: {output.parent}")
    return OutputTarget(output, file_identity(output) if exists else None)


def temporary_output(output: Path) -> Path:
    descriptor, name = tempfile.mkstemp(
        prefix=f".{output.stem}.media-", suffix=output.suffix, dir=output.parent
    )
    os.close(descriptor)
    return Path(name)


def publish(temporary: Path, target: OutputTarget) -> None:
    output = target.path
    if target.identity is None:
        if os.path.lexists(output):
            raise MediaError(
                f"Output appeared before publication; refusing to replace it: {output}"
            )
    elif (
        output.is_symlink()
        or not output.is_file()
        or file_identity(output) != target.identity
    ):
        raise MediaError(f"Output changed before publication: {output}")
    os.replace(temporary, output)


def format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def parse_ffmpeg_time(value: str | None) -> float | None:
    if value is None:
        return None
    match = re.fullmatch(r"(\d+):([0-5]\d):([0-5]\d(?:\.\d+)?)", value.strip())
    if match is None:
        return None
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def estimated_remaining(
    duration_seconds: float | None,
    processed_time: str | None,
    speed: str | None,
) -> float | None:
    processed_seconds = parse_ffmpeg_time(processed_time)
    speed_text = (speed or "").strip()
    speed_value = numeric_time(speed_text[:-1] if speed_text.endswith("x") else speed_text)
    if (
        duration_seconds is None
        or duration_seconds <= 0
        or processed_seconds is None
        or speed_value is None
        or speed_value <= 0
    ):
        return None
    return max(0.0, duration_seconds - processed_seconds) / speed_value


def ffmpeg_run(
    arguments: Sequence[str],
    *,
    label: str = "Processing",
    duration_seconds: float | None = None,
    show_eta: bool = False,
) -> None:
    command = [
        require_tool("ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error",
        "-stats_period", "1", "-progress", "pipe:2", "-nostats", *arguments,
    ]
    print(f"FFmpeg: {shlex.join(command)}")
    started = time.monotonic()
    progress: dict[str, str] = {}
    diagnostics: list[str] = []
    interactive = sys.stderr.isatty()
    terminal_width = max(1, shutil.get_terminal_size(fallback=(120, 24)).columns - 1)
    progress_keys = {
        "bitrate", "drop_frames", "dup_frames", "fps", "frame", "out_time",
        "out_time_ms", "out_time_us", "progress", "speed", "total_size",
    }
    try:
        process = subprocess.Popen(
            command,
            text=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            bufsize=1,
        )
    except OSError as error:
        raise MediaError(f"Could not run {command[0]}: {error}") from error

    assert process.stderr is not None
    try:
        for raw_line in process.stderr:
            line = raw_line.rstrip("\r\n")
            key, separator, value = line.partition("=")
            if separator and key in progress_keys:
                progress[key] = value
                if key == "progress":
                    parts = [f"{label}: elapsed {format_elapsed(time.monotonic() - started)}"]
                    if show_eta:
                        remaining = estimated_remaining(
                            duration_seconds, progress.get("out_time"), progress.get("speed")
                        )
                        parts.append(
                            f"eta {format_elapsed(remaining) if remaining is not None else '--:--:--'}"
                        )
                    if progress.get("out_time") not in {None, "N/A"}:
                        media_seconds = parse_ffmpeg_time(progress["out_time"])
                        if media_seconds is not None:
                            parts.append(f"media {format_elapsed(media_seconds)}")
                    for name, display in (("frame", "frame"), ("fps", "fps"), ("speed", "speed")):
                        if progress.get(name) not in {None, "N/A"}:
                            parts.append(f"{display} {progress[name]}")
                    status = " | ".join(parts)
                    if interactive:
                        visible_status = status[:terminal_width]
                        print(
                            f"\x1b[2K\r{visible_status}",
                            end="",
                            file=sys.stderr,
                            flush=True,
                        )
            elif line:
                diagnostics.append(line)
    finally:
        process.stderr.close()

    returncode = process.wait()
    final = f"{label} {'complete' if returncode == 0 else 'failed'}: elapsed {format_elapsed(time.monotonic() - started)}"
    prefix = "\x1b[2K\r" if interactive else ""
    print(f"{prefix}{final}", file=sys.stderr, flush=True)
    if returncode:
        detail = "\n".join(diagnostics[-50:]).strip()
        raise MediaError(
            f"Command failed ({returncode}): {shlex.join(command)}"
            + (f"\n{detail}" if detail else "")
        )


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


def validate_remux_rotation(rotation: int | None) -> None:
    if rotation is not None and rotation not in REMUX_ROTATIONS:
        allowed = ", ".join(str(value) for value in REMUX_ROTATIONS)
        raise MediaError(f"--rotate must be one of: {allowed}")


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


def format_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024
    raise AssertionError("unreachable")


def size_summary(source_size: int, output_size: int) -> str:
    if source_size <= 0:
        change = "change unavailable"
    else:
        percentage = abs(output_size - source_size) * 100 / source_size
        direction = "smaller" if output_size < source_size else "larger"
        change = f"{percentage:.1f}% {direction}" if output_size != source_size else "same size"
    return f"Size: {format_size(source_size)} -> {format_size(output_size)} ({change})"


def transform(
    source_value: str | Path,
    output_value: str | Path,
    *,
    mode: str,
    overrides: Overrides,
    force: bool,
    max_long_edge: int | None = None,
    rotation: int | None = None,
) -> None:
    source = require_file(source_value, "Source")
    source_kind = media_kind(source)
    if source_kind != "video":
        raise MediaError("FFmpeg transformations support videos only.")
    target = validate_output_path(source, output_value, force)
    output = target.path
    if media_kind(output) != source_kind:
        raise MediaError("Input and output must both be images or both be videos.")
    validate_overrides(overrides)
    validate_remux_rotation(rotation)
    if rotation is not None and mode != "remux":
        raise MediaError("--rotate is only supported by remux.")
    if rotation is not None:
        source_videos = video_streams(probe(source))
        if len(source_videos) != 1:
            raise MediaError("--rotate requires exactly one video stream.")
        validated_stream_rotation(source_videos[0])
        validate_display_matrix(source_videos[0])
    temporary = temporary_output(output)
    baseline: AtomBaseline | None = None
    expected_dimensions: tuple[int, int] | None = None
    try:
        layout = mp4_layout(source) if source.suffix.lower() in VIDEO_EXTENSIONS else None
        xiaomi = bool(layout and detects_xiaomi(source, layout))
        rotation_only = (
            mode == "remux"
            and rotation is not None
            and not overrides.requested
            and layout is not None
            and layout.faststart is True
            and source.suffix.lower() == output.suffix.lower()
        )
        skip = (
            mode == "remux" and layout is not None and layout.faststart is True
            and source.suffix.lower() == output.suffix.lower() and not overrides.requested
            and rotation is None
        )
        qt_faststart = shutil.which("qt-faststart")
        relocate_faststart = (
            mode == "remux"
            and layout is not None
            and layout.faststart is False
            and source.suffix.lower() == ".mp4"
            and output.suffix.lower() == ".mp4"
            and not overrides.requested
            and rotation is None
            and qt_faststart is not None
        )
        if rotation_only:
            shutil.copyfile(source, temporary)
            assert rotation is not None
            set_display_rotation_matrix(temporary, rotation)
            print("Rotation metadata updated without re-encoding.")
        elif skip:
            print("Remux skipped: source is already faststart.")
            shutil.copyfile(source, temporary)
        elif relocate_faststart:
            assert qt_faststart is not None
            run([qt_faststart, str(source), str(temporary)])
            probe(temporary)
            print("Faststart relocation complete.")
        else:
            if xiaomi:
                require_tool("mp4extract")
                require_tool("mp4edit")
            duration_seconds: float | None = None
            if mode == "remux":
                arguments = remux_arguments(source, temporary, rotation)
            elif mode == "hevc":
                source_probe = probe(source)
                duration_seconds = numeric_time(source_probe.get("format", {}).get("duration"))
                if max_long_edge is not None and max_long_edge < 2:
                    raise MediaError("--maxlongedge must be at least 2 pixels.")
                source_stream = video_stream(source_probe)
                assert source_stream is not None
                expected_dimensions = expected_hevc_dimensions(source_stream, max_long_edge)
                assert_hevc_supported(source_probe, max_long_edge=max_long_edge)
                arguments = hevc_arguments(
                    source,
                    temporary,
                    max_long_edge,
                    source_stream=source_stream,
                )
            else:
                raise MediaError(f"Unknown transform mode: {mode}")
            ffmpeg_run(
                arguments,
                label="Encoding" if mode == "hevc" else "Remuxing",
                duration_seconds=duration_seconds,
                show_eta=mode == "hevc",
            )
            probe(temporary)
            copy_metadata_with_exiftool(source, temporary)
            if xiaomi:
                baseline = restore_xiaomi_atoms(source, temporary)
            apply_overrides(temporary, overrides, direct_edit=False)
            if baseline:
                verify_final_atoms(source, temporary, baseline, overrides)
        verify_files(
            source,
            temporary,
            overrides=overrides,
            mode=mode,
            expected_dimensions=expected_dimensions,
            max_long_edge=max_long_edge,
            expected_rotation=rotation,
        )
        source_size, output_size = source.stat().st_size, temporary.stat().st_size
        if mode == "hevc" and output_size >= source_size:
            raise MediaError(
                "HEVC output is not smaller; refusing to publish. "
                + size_summary(source_size, output_size)
            )
        publish(temporary, target)
        print(f"Output: {output}")
        if mode == "hevc":
            print(size_summary(source_size, output_size))
    finally:
        if temporary.exists():
            temporary.unlink()


def metadata_copy(source_value: str | Path, target_value: str | Path) -> None:
    source = require_file(source_value, "Source")
    target = require_writable_file(target_value, "Target")
    if source == target or os.path.samefile(source, target):
        raise MediaError("Source and target must be different files.")
    if media_kind(source) != media_kind(target):
        raise MediaError("Source and target must both be images or both be videos.")
    target_identity = file_identity(target)
    temporary = temporary_output(target)
    try:
        shutil.copy2(target, temporary)
        copy_metadata_with_exiftool(source, temporary)
        baseline = None
        if source.suffix.lower() in VIDEO_EXTENSIONS and detects_xiaomi(source):
            baseline = restore_xiaomi_atoms(source, temporary)
        if baseline:
            verify_final_atoms(source, temporary, baseline, Overrides())
        verify_files(source, temporary, mode="copy")
        if target.is_symlink() or file_identity(target) != target_identity:
            raise MediaError(f"Target changed before publication: {target}")
        os.replace(temporary, target)
        print(f"Metadata copied to: {target}")
    finally:
        if temporary.exists():
            temporary.unlink()


def file_identity(path: Path) -> tuple[int, int, int, int]:
    stat = path.stat(follow_symlinks=False)
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def prepare_edit(path_value: str | Path, overrides: Overrides) -> PreparedEdit:
    path = require_writable_file(path_value)
    media_kind(path)
    validate_overrides(overrides)
    if not overrides.requested:
        raise MediaError("media edit requires at least one metadata change.")
    identity = file_identity(path)
    temporary = temporary_output(path)
    try:
        shutil.copy2(path, temporary)
        apply_overrides(temporary, overrides, direct_edit=False)
        errors = compare_metadata(path, temporary, overrides, mode="edit")
        if errors:
            raise MediaError("Metadata edit verification failed:\n  - " + "\n  - ".join(errors))
        return PreparedEdit(path, temporary, identity)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def publish_edits(prepared: Sequence[PreparedEdit]) -> None:
    backups: list[tuple[Path, Path]] = []
    try:
        for item in prepared:
            if item.path.is_symlink() or file_identity(item.path) != item.identity:
                raise MediaError(f"File changed before publication: {item.path}")
            backup = temporary_output(item.path)
            os.replace(item.path, backup)
            backups.append((item.path, backup))
            os.replace(item.temporary, item.path)
    except BaseException as error:
        rollback_errors: list[str] = []
        for path, backup in reversed(backups):
            try:
                os.replace(backup, path)
            except OSError as rollback_error:
                rollback_errors.append(f"{path}: {rollback_error}")
        if rollback_errors:
            raise MediaError(
                f"Edit publication failed: {error}\nRollback also failed:\n  - "
                + "\n  - ".join(rollback_errors)
            ) from error
        if isinstance(error, MediaError):
            raise
        if not isinstance(error, Exception):
            raise
        raise MediaError(f"Edit publication failed: {error}") from error
    else:
        for _, backup in backups:
            try:
                backup.unlink(missing_ok=True)
            except OSError as error:
                print(f"Warning: could not remove edit backup {backup}: {error}", file=sys.stderr)
    finally:
        for item in prepared:
            item.temporary.unlink(missing_ok=True)


def edit_file(path_value: str | Path, overrides: Overrides) -> None:
    prepared = prepare_edit(path_value, overrides)
    publish_edits((prepared,))
    print(f"Updated: {prepared.path}")


def edit_directory(directory_value: str | Path, overrides: Overrides) -> None:
    directory = Path(directory_value).expanduser().resolve()
    if not directory.is_dir():
        raise MediaError(f"Directory not found: {directory}")
    validate_overrides(overrides)
    if not overrides.requested:
        raise MediaError("Directory editing requires at least one metadata change.")
    files = sorted(
        path for path in directory.iterdir()
        if not path.is_symlink()
        and path.is_file()
        and path.suffix.lower() in MEDIA_EXTENSIONS
    )
    if not files:
        raise MediaError(f"No supported media files found in: {directory}")
    print(f"Updating {len(files)} media file(s) in: {directory}")
    prepared: list[PreparedEdit] = []
    try:
        for path in files:
            prepared.append(prepare_edit(path, overrides))
        publish_edits(prepared)
    finally:
        for item in prepared:
            item.temporary.unlink(missing_ok=True)
    for item in prepared:
        print(f"Updated: {item.path}")


def inspect_file(path_value: str | Path, *, show_all: bool, validate: bool) -> None:
    path = require_file(path_value)
    kind, data = media_kind(path), probe(path)
    print(f"File: {path}\nType: {kind}\nSize: {path.stat().st_size} bytes")
    if path.suffix.lower() in VIDEO_EXTENSIONS:
        layout = mp4_layout(path)
        status = "not applicable (fragmented)" if layout.fragmented else "yes" if layout.faststart else "no"
        print("Boxes: " + " -> ".join(box.kind for box in layout.top_level))
        print(f"Fragmented: {'yes' if layout.fragmented else 'no'}")
        print(f"Faststart: {status}")
        print(f"Xiaomi/Android atoms: {'yes' if detects_xiaomi(path, layout) else 'no'}")
    format_data = data.get("format", {})
    if format_data.get("duration") is not None:
        print(f"Duration: {format_data['duration']} s")
    if format_data.get("bit_rate") is not None:
        print(f"Bitrate: {format_data['bit_rate']} bit/s")
    for stream in data.get("streams", []):
        details = [f"stream {stream.get('index', '?')}", stream.get("codec_type", "unknown"), stream.get("codec_name", "unknown")]
        if stream.get("codec_type") == "video":
            width, height = effective_dimensions(stream)
            details.extend([
                f"stored={stream.get('width')}x{stream.get('height')}", f"display={width}x{height}",
                f"rotation={stream_rotation(stream):g}", f"pix_fmt={stream.get('pix_fmt', 'unknown')}",
                f"fps={stream.get('avg_frame_rate', 'unknown')}",
                "color=" + "/".join(str(stream.get(field, "unknown")) for field in COLOR_FIELDS),
            ])
        elif stream.get("codec_type") == "audio":
            details.extend([f"rate={stream.get('sample_rate', 'unknown')}", f"channels={stream.get('channels', 'unknown')}"])
        if stream.get("bit_rate") is not None:
            details.append(f"bitrate={stream['bit_rate']}")
        print("Stream: " + ", ".join(details))
    exiftool = require_tool("exiftool")
    print("\nMetadata:", flush=True)
    command = [exiftool, "-a", "-G1", "-s", "-api", "QuickTimeUTC=1", "-api", "LargeFileSupport=1"]
    if not show_all:
        command.extend(["-n", *IMPORTANT_TAGS])
    run([*command, str(path)], capture=False)
    if validate:
        print("\nValidation:", flush=True)
        run([exiftool, "-validate", "-warning", "-error", "-a", "-G1", "-s", "-api", "LargeFileSupport=1", str(path)], capture=False)


def show_gps(path_value: str | Path) -> None:
    path = require_file(path_value)
    run([require_tool("exiftool"), "-a", "-G1", "-s", "-n", "-GPS*", "-LocationInformation", str(path)], capture=False)


def has_filename_timestamp(path: Path) -> bool:
    for date_value, time_value in FILENAME_TIMESTAMP.findall(path.stem):
        try:
            dt.datetime.strptime(date_value + time_value, "%Y%m%d%H%M%S")
        except ValueError:
            continue
        return True
    return False


def validation_files(path_value: str | Path) -> list[Path]:
    path = Path(path_value).expanduser().resolve()
    if path.is_file():
        media_kind(path)
        return [path]
    if not path.is_dir():
        raise MediaError(f"File or directory not found: {path}")
    return sorted(
        candidate
        for candidate in path.iterdir()
        if not candidate.is_symlink()
        and candidate.is_file()
        and candidate.suffix.lower() in MEDIA_EXTENSIONS
    )


def validate_archive(path_value: str | Path = ".") -> int:
    files = validation_files(path_value)
    if not files:
        print("No supported media files found.")
        print("\nScanned: 0 file(s)")
        print("Failed: 0 file(s)")
        return 1
    require_tool("exiftool")
    failed: list[Path] = []
    for path in files:
        errors: list[str] = []
        try:
            if not has_valid_gps(exif_json(path)):
                errors.append("missing or invalid GPS coordinates")
        except MediaError as error:
            errors.append(str(error))
        if not has_filename_timestamp(path):
            errors.append("name has no valid YYYYMMDD_HHMMSS timestamp")
        if path.suffix.lower() in VIDEO_EXTENSIONS:
            try:
                faststart = mp4_layout(path).faststart
            except MediaError as error:
                errors.append(str(error))
            else:
                if faststart is not True:
                    errors.append("video is not faststart")
        if errors:
            failed.append(path)
            print(f"FAILED: {path}")
            for error in errors:
                print(f"  - {error}")
        else:
            print(f"OK: {path}")

    print(f"\nScanned: {len(files)} file(s)")
    print(f"Failed: {len(failed)} file(s)")
    if failed:
        print("Failed files:")
        for path in failed:
            print(f"  {path}")
    return 1 if failed else 0


def add_override_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--gps")
    parser.add_argument(
        "--date", metavar="DATE", help="capture date/time (YYYY-MM-DD [HH:MM])"
    )
    parser.add_argument(
        "-t", "--tag", "--tags", "--tagadd",
        dest="tagadd", action="append", default=[], metavar="TAG",
    )
    parser.add_argument("--tagremove", action="append", default=[], metavar="TAG")
    parser.add_argument("--tagsreplace", action="append", default=[], metavar="TAG")


def overrides_from_args(args: argparse.Namespace) -> Overrides:
    return Overrides(
        gps=getattr(args, "gps", None), date=getattr(args, "date", None),
        tagadd=list(getattr(args, "tagadd", [])), tagremove=list(getattr(args, "tagremove", [])),
        tagsreplace=list(getattr(args, "tagsreplace", [])),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="media", description="Safely manage photo/video metadata and conversions.")
    commands = parser.add_subparsers(dest="command", required=True)
    item = commands.add_parser("inspect"); item.add_argument("file"); item.add_argument("--all", action="store_true", dest="show_all"); item.add_argument("--validate", action="store_true")
    item = commands.add_parser("gps"); item.add_argument("file")
    item = commands.add_parser("validate", help="check GPS and filename timestamps"); item.add_argument("path", nargs="?", default=".", metavar="FILE_OR_DIRECTORY", help="supported file or directory (default: current directory)")
    item = commands.add_parser("edit"); item.add_argument("file"); add_override_arguments(item)
    item = commands.add_parser("gpsset"); item.add_argument("file"); item.add_argument("coordinates")
    item = commands.add_parser("dateset"); item.add_argument("file"); item.add_argument("capturedate", metavar="DATE", help="capture date/time (YYYY-MM-DD [HH:MM])")
    item = commands.add_parser("tagadd"); item.add_argument("file"); item.add_argument("tags", nargs="+")
    item = commands.add_parser("tagremove"); item.add_argument("file"); item.add_argument("tags", nargs="+")
    item = commands.add_parser("metadatacopy"); item.add_argument("source"); item.add_argument("target")
    item = commands.add_parser("remux"); item.add_argument("input"); item.add_argument("output"); item.add_argument("-r", "--rotate", type=int, choices=REMUX_ROTATIONS, metavar="DEGREES", help="set display rotation without re-encoding (positive is counter-clockwise)"); item.add_argument("--force", action="store_true"); add_override_arguments(item)
    item = commands.add_parser("hevc"); item.add_argument("input"); item.add_argument("output"); hevc_size = item.add_mutually_exclusive_group(); hevc_size.add_argument("-r", "--resolution", choices=HEVC_RESOLUTIONS, default="source", help="output resolution limit (default: source)"); hevc_size.add_argument("--maxlongedge", type=int, help=argparse.SUPPRESS); item.add_argument("--force", action="store_true"); add_override_arguments(item)
    item = commands.add_parser("verify"); item.add_argument("source"); item.add_argument("output"); item.add_argument("--mode", choices=("auto", "hevc", "remux", "metadata"), default="auto"); item.add_argument("--rotate", type=int, choices=REMUX_ROTATIONS, metavar="DEGREES", help="expected remux display rotation"); verify_size = item.add_mutually_exclusive_group(); verify_size.add_argument("-r", "--resolution", choices=HEVC_RESOLUTIONS, default="source", help="expected HEVC resolution limit (default: source)"); verify_size.add_argument("--maxlongedge", type=int, help=argparse.SUPPRESS)
    return parser


COMMAND_NAMES = frozenset({
    "inspect", "gps", "validate", "edit", "gpsset", "dateset",
    "tagadd", "tagremove", "metadatacopy", "remux", "hevc", "verify",
})


def command_main(argv: Sequence[str]) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "inspect": inspect_file(args.file, show_all=args.show_all, validate=args.validate)
    elif args.command == "gps": show_gps(args.file)
    elif args.command == "validate": return validate_archive(args.path)
    elif args.command == "edit": edit_file(args.file, overrides_from_args(args))
    elif args.command == "gpsset": edit_file(args.file, Overrides(gps=args.coordinates))
    elif args.command == "dateset": edit_file(args.file, Overrides(date=args.capturedate))
    elif args.command == "tagadd": edit_file(args.file, Overrides(tagadd=args.tags))
    elif args.command == "tagremove": edit_file(args.file, Overrides(tagremove=args.tags))
    elif args.command == "metadatacopy": metadata_copy(args.source, args.target)
    elif args.command == "remux": transform(args.input, args.output, mode="remux", overrides=overrides_from_args(args), force=args.force, rotation=args.rotate)
    elif args.command == "hevc": transform(args.input, args.output, mode="hevc", overrides=overrides_from_args(args), force=args.force, max_long_edge=resolution_max_long_edge(args.resolution, args.maxlongedge))
    elif args.command == "verify": verify_files(args.source, args.output, mode=args.mode, max_long_edge=resolution_max_long_edge(args.resolution, args.maxlongedge), expected_rotation=args.rotate)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] in COMMAND_NAMES:
        return command_main(arguments)
    from . import short
    return short.main(arguments)


def entrypoint() -> int:
    try:
        return main()
    except MediaError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(entrypoint())
