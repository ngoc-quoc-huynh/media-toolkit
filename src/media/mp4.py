"""MP4 box parsing, Xiaomi atom detection, and display rotation."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
import os
from pathlib import Path
import re
import struct
from typing import Any, BinaryIO, Sequence

from .core import VIDEO_EXTENSIONS, MediaError

XIAOMI_PREFIXES = (b"com.android.", b"com.xiaomi.", b"xiaomi.")
REMUX_ROTATIONS = (0, -90, 90, 180)
MALFORMED_DISPLAY_MATRIX = "Malformed video display matrix metadata."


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


def read_box(stream: BinaryIO, path: Path, position: int, limit: int) -> Box:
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
    return Box(kind_bytes.decode("latin-1"), position, size, header_size)


def read_boxes(path: Path, start: int = 0, end: int | None = None) -> tuple[Box, ...]:
    file_size = path.stat().st_size
    limit = file_size if end is None else end
    if start < 0 or limit < start or limit > file_size:
        raise MediaError(f"Invalid MP4 box range: {path}")
    boxes: list[Box] = []
    position = start
    with path.open("rb") as stream:
        while position < limit:
            box = read_box(stream, path, position, limit)
            boxes.append(box)
            position = box.end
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


def parse_display_matrix(value: Any) -> tuple[int, ...]:
    if not isinstance(value, str):
        raise MediaError(MALFORMED_DISPLAY_MATRIX)
    matrix: list[int] = []
    for line in value.splitlines():
        _, separator, row = line.partition(":")
        if not separator:
            continue
        numbers = re.findall(r"-?\d+", row)
        if len(numbers) != 3:
            raise MediaError(MALFORMED_DISPLAY_MATRIX)
        matrix.extend(int(number) for number in numbers)
    if len(matrix) != 9:
        raise MediaError(MALFORMED_DISPLAY_MATRIX)
    return tuple(matrix)


def display_matrix_values(stream: dict[str, Any]) -> tuple[int, ...] | None:
    matrices = [
        parse_display_matrix(side_data.get("displaymatrix"))
        for side_data in stream.get("side_data_list", [])
        if str(side_data.get("side_data_type", "")).lower() == "display matrix"
    ]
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


def validate_remux_rotation(rotation: int | None) -> None:
    if rotation is not None and rotation not in REMUX_ROTATIONS:
        allowed = ", ".join(str(value) for value in REMUX_ROTATIONS)
        raise MediaError(f"--rotate must be one of: {allowed}")
