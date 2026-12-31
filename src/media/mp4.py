"""MP4 box parsing, Xiaomi atom detection, and display rotation."""

import hashlib
import math
import os
import re
import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from .core import VIDEO_EXTENSIONS, MediaError, unreadable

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
        raise MediaError(unreadable(path, f"truncated MP4 box header at byte {position}"))
    stream.seek(position)
    header = stream.read(16)
    size32, kind_bytes = struct.unpack(">I4s", header[:8])
    header_size = 8
    if size32 == 1:
        if len(header) < 16:
            raise MediaError(unreadable(path, f"truncated extended MP4 box at byte {position}"))
        size = struct.unpack(">Q", header[8:16])[0]
        header_size = 16
    elif size32 == 0:
        size = limit - position
    else:
        size = size32
    if size < header_size or position + size > limit:
        kind = kind_bytes.decode("latin-1")
        raise MediaError(unreadable(path, f"invalid {kind!r} box at byte {position}"))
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
        raise MediaError(unreadable(path, f"expected one moov box, found {len(moov)}"))
    return Mp4Layout(top_level, read_boxes(path, moov[0].payload_offset, moov[0].end))


def direct_boxes(layout: Mp4Layout, kind: str) -> list[Box]:
    return [box for box in layout.moov_children if box.kind == kind]


def _one_box(path: Path, boxes: Sequence[Box], kind: str) -> Box:
    matches = [box for box in boxes if box.kind == kind]
    if len(matches) != 1:
        raise MediaError(f"Expected one {kind} box, found {len(matches)}: {path}")
    return matches[0]


def _box_payload(path: Path, box: Box) -> bytes:
    if box.size - box.header_size > 48:
        raise MediaError(f"Unsupported audio edit list size: {path}")
    with path.open("rb") as stream:
        stream.seek(box.payload_offset)
        return stream.read(box.size - box.header_size)


def _timing_header(path: Path, box: Box) -> tuple[int, int, int, int]:
    # Return timescale, duration, duration offset, and duration width.
    with path.open("rb") as stream:
        stream.seek(box.payload_offset)
        data = stream.read(min(box.size - box.header_size, 36))
    if not data or data[0] not in (0, 1):
        raise MediaError(f"Unsupported {box.kind} timing header: {path}")
    offset, width = (24, 8) if data[0] == 1 else (16, 4)
    if box.kind == "tkhd":
        offset += 4
        timescale = 0
    else:
        if len(data) < offset:
            raise MediaError(f"Truncated {box.kind} timing header: {path}")
        timescale = int.from_bytes(data[offset - 4 : offset], "big")
        if not timescale:
            raise MediaError(f"Invalid {box.kind} timescale: {path}")
    if len(data) < offset + width:
        raise MediaError(f"Truncated {box.kind} timing header: {path}")
    duration = int.from_bytes(data[offset : offset + width], "big")
    return timescale, duration, box.payload_offset + offset, width


def movie_timescale(path: Path) -> int:
    header = _one_box(path, mp4_layout(path).moov_children, "mvhd")
    return _timing_header(path, header)[0]


def _track_edit_boxes(
    path: Path, track: Box, handler_type: bytes = b"soun"
) -> tuple[Box, Box, Box] | None:
    children = read_boxes(path, track.payload_offset, track.end)
    media = _one_box(path, children, "mdia")
    media_children = read_boxes(path, media.payload_offset, media.end)
    handler = _one_box(path, media_children, "hdlr")
    if handler.size - handler.header_size < 12:
        raise MediaError(f"Truncated audio handler: {path}")
    with path.open("rb") as stream:
        stream.seek(handler.payload_offset + 8)
        matches = stream.read(4) == handler_type
    if not matches or not any(box.kind == "edts" for box in children):
        return None
    edits = _one_box(path, children, "edts")
    edit = _one_box(path, read_boxes(path, edits.payload_offset, edits.end), "elst")
    return edit, _one_box(path, children, "tkhd"), _one_box(path, media_children, "mdhd")


def _edit_duration(path: Path, payload: bytes) -> int:
    if len(payload) < 8 or payload[:4] not in (b"\0" * 4, b"\1\0\0\0"):
        raise MediaError(f"Unsupported audio edit list: {path}")
    count = int.from_bytes(payload[4:8], "big")
    entry_format = ">Qqhh" if payload[0] else ">Iihh"
    size = struct.calcsize(entry_format)
    if count not in (1, 2) or len(payload) != 8 + count * size:
        raise MediaError(f"Unsupported audio edit list layout: {path}")
    duration = 0
    for position in range(count):
        length, media_time, rate, fraction = struct.unpack_from(
            entry_format, payload, 8 + position * size
        )
        empty = count == 2 and position == 0
        if (rate, fraction) != (1, 0) or (media_time != -1 if empty else media_time < 0):
            raise MediaError(f"Unsupported audio edit list timing: {path}")
        duration += length
    return duration


def video_edit_duration(path: Path) -> float | None:
    layout = mp4_layout(path)
    if layout.fragmented:
        return None
    tracks = [
        boxes
        for track in direct_boxes(layout, "trak")
        if (boxes := _track_edit_boxes(path, track, b"vide")) is not None
    ]
    if len(tracks) != 1:
        return None
    edit, header, _ = tracks[0]
    payload = _box_payload(path, edit)
    if payload[4:8] != b"\0\0\0\1":
        return None
    duration = _edit_duration(path, payload)
    if not duration or duration != _timing_header(path, header)[1]:
        return None
    return duration / movie_timescale(path)


def _sample_timing_hashes(path: Path, track: Box) -> tuple[str, str | None]:
    media = _one_box(path, read_boxes(path, track.payload_offset, track.end), "mdia")
    information = _one_box(path, read_boxes(path, media.payload_offset, media.end), "minf")
    table = _one_box(path, read_boxes(path, information.payload_offset, information.end), "stbl")
    children = read_boxes(path, table.payload_offset, table.end)
    decode = _one_box(path, children, "stts")
    composition = [box for box in children if box.kind == "ctts"]
    if len(composition) > 1:
        raise MediaError(f"Expected at most one ctts box: {path}")
    return box_hash(path, decode), box_hash(path, composition[0]) if composition else None


def restore_audio_edit_lists(source: Path, target: Path) -> None:
    """Restore copied audio edits without moving boxes or changing sample tables."""
    source_layout, target_layout = mp4_layout(source), mp4_layout(target)
    source_tracks, target_tracks = (
        direct_boxes(source_layout, "trak"),
        direct_boxes(target_layout, "trak"),
    )
    source_audio = [_track_edit_boxes(source, track) for track in source_tracks]
    if not any(source_audio):
        return
    if source_layout.fragmented or target_layout.fragmented:
        raise MediaError("Cannot restore copied audio edit lists in fragmented media.")
    if len(source_tracks) != len(target_tracks) or movie_timescale(source) != movie_timescale(
        target
    ):
        raise MediaError("Cannot restore copied audio edits: track layout or movie clock differs.")
    writes: list[tuple[int, bytes]] = []
    track_durations: list[int] = []
    for source_boxes, source_track, target_track in zip(
        source_audio, source_tracks, target_tracks, strict=True
    ):
        tkhd = _one_box(
            target, read_boxes(target, target_track.payload_offset, target_track.end), "tkhd"
        )
        _, duration, offset, width = _timing_header(target, tkhd)
        if source_boxes is not None:
            target_boxes = _track_edit_boxes(target, target_track)
            if target_boxes is None:
                raise MediaError("Cannot restore copied audio edits: output edit list is missing.")
            source_edit, _, source_media = source_boxes
            target_edit, _, target_media = target_boxes
            source_scale, source_duration, _, _ = _timing_header(source, source_media)
            target_scale, target_duration, media_offset, media_width = _timing_header(
                target, target_media
            )
            if source_scale != target_scale:
                raise MediaError("Cannot restore copied audio edits: media timeline differs.")
            if source_duration != target_duration:
                # Some cameras' mdhd durations differ from their sample-table
                # totals. FFmpeg recalculates the header even for copied audio.
                # Restore it only with exact decode/composition timing proof;
                # the final verifier still checks packet payloads and timing.
                if _sample_timing_hashes(source, source_track) != _sample_timing_hashes(
                    target, target_track
                ):
                    raise MediaError("Cannot restore copied audio edits: media timeline differs.")
                if source_duration >= 1 << (8 * media_width):
                    raise MediaError("Cannot restore copied audio edits: media duration overflows.")
                writes.append((media_offset, source_duration.to_bytes(media_width, "big")))
            payload = _box_payload(source, source_edit)
            duration = _edit_duration(source, payload)
            if len(payload) != target_edit.size - target_edit.header_size:
                raise MediaError(
                    "Cannot restore copied audio edits: output edit list size differs."
                )
            writes.append((target_edit.payload_offset, payload))
            if duration >= 1 << (8 * width):
                raise MediaError("Cannot restore copied audio edits: track duration overflows.")
            writes.append((offset, duration.to_bytes(width, "big")))
        track_durations.append(duration)
    mvhd = _one_box(target, target_layout.moov_children, "mvhd")
    _, _, offset, width = _timing_header(target, mvhd)
    duration = max(track_durations)
    if duration >= 1 << (8 * width):
        raise MediaError("Cannot restore copied audio edits: movie duration overflows.")
    writes.append((offset, duration.to_bytes(width, "big")))
    with target.open("r+b") as stream:
        for offset, data in writes:
            stream.seek(offset)
            stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _track_header_offsets(path: Path, track: Box) -> tuple[int, int]:
    """Offsets of the 2-byte tkhd volume and mdhd language fields of one track."""
    children = read_boxes(path, track.payload_offset, track.end)
    tkhd = _one_box(path, children, "tkhd")
    media = _one_box(path, children, "mdia")
    mdhd = _one_box(path, read_boxes(path, media.payload_offset, media.end), "mdhd")
    with path.open("rb") as stream:
        stream.seek(mdhd.payload_offset)
        version = stream.read(1)
    if version not in (b"\0", b"\1"):
        raise MediaError(f"Unsupported mdhd version: {path}")
    language = mdhd.payload_offset + (32 if version == b"\1" else 20)
    if language + 2 > mdhd.end:
        raise MediaError(f"Truncated mdhd header: {path}")
    # tkhd volume (2 bytes) and reserved (2 bytes) precede the display matrix.
    return tkhd_matrix_offset(path, tkhd) - 4, language


def track_header_values(path: Path) -> tuple[tuple[int, int], ...]:
    """Per-track (tkhd volume, packed mdhd language) in track order."""
    values: list[tuple[int, int]] = []
    with path.open("rb") as stream:
        for track in direct_boxes(mp4_layout(path), "trak"):
            fields = []
            for offset in _track_header_offsets(path, track):
                stream.seek(offset)
                fields.append(int.from_bytes(stream.read(2), "big"))
            values.append((fields[0], fields[1]))
    return tuple(values)


def _track_pairs(
    source: Path, target: Path, track_map: Mapping[int, int] | None
) -> list[tuple[int, int]]:
    """1-based (source, target) track pairs; identity unless tracks were dropped."""
    source_count = len(direct_boxes(mp4_layout(source), "trak"))
    target_count = len(direct_boxes(mp4_layout(target), "trak"))
    if track_map is None:
        if source_count != target_count:
            raise MediaError("Cannot match track headers: track count differs.")
        return [(number, number) for number in range(1, source_count + 1)]
    if any(not 1 <= s <= source_count or not 1 <= t <= target_count for s, t in track_map.items()):
        raise MediaError("Cannot match track headers: track map is out of range.")
    return sorted(track_map.items())


def compare_track_headers(
    source: Path, target: Path, track_map: Mapping[int, int] | None = None
) -> list[str]:
    source_values, target_values = track_header_values(source), track_header_values(target)
    errors: list[str] = []
    for source_number, target_number in _track_pairs(source, target, track_map):
        expected, actual = source_values[source_number - 1], target_values[target_number - 1]
        for name, before, after in zip(("volume", "language"), expected, actual, strict=True):
            if before != after:
                errors.append(
                    f"Track {source_number} {name} differs: 0x{before:04x} -> 0x{after:04x}"
                )
    return errors


def restore_track_headers(
    source: Path, target: Path, track_map: Mapping[int, int] | None = None
) -> None:
    """Copy tkhd volume and mdhd language, which FFmpeg rewrites, in place (same size)."""
    source_values = track_header_values(source)
    target_tracks = direct_boxes(mp4_layout(target), "trak")
    pairs = _track_pairs(source, target, track_map)
    with target.open("r+b") as stream:
        for source_number, target_number in pairs:
            offsets = _track_header_offsets(target, target_tracks[target_number - 1])
            for offset, value in zip(offsets, source_values[source_number - 1], strict=True):
                stream.seek(offset)
                stream.write(value.to_bytes(2, "big"))
        stream.flush()
        os.fsync(stream.fileno())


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


def detects_gopro(path: Path, layout: Mp4Layout | None = None) -> bool:
    """GoPro keeps camera model, serials, and settings in a GPMF box inside moov/udta."""
    if path.suffix.lower() not in VIDEO_EXTENSIONS:
        return False
    current = layout or mp4_layout(path)
    return any(box_contains_any(path, box, (b"GPMF",)) for box in direct_boxes(current, "udta"))


def detects_camera_atoms(path: Path, layout: Mp4Layout | None = None) -> bool:
    """Camera metadata FFmpeg drops; restored byte-for-byte from moov/udta and moov/meta."""
    current = layout or (mp4_layout(path) if path.suffix.lower() in VIDEO_EXTENSIONS else None)
    return current is not None and (detects_xiaomi(path, current) or detects_gopro(path, current))


def stream_rotation(stream: dict[str, Any]) -> float:
    for side_data in stream.get("side_data_list", []):
        if "rotation" in side_data:
            try:
                return float(side_data["rotation"])
            except TypeError, ValueError:
                pass
    try:
        return float(stream.get("tags", {}).get("rotate", 0))
    except TypeError, ValueError:
        return 0.0


def validated_stream_rotation(stream: dict[str, Any]) -> float:
    values = [item["rotation"] for item in stream.get("side_data_list", []) if "rotation" in item]
    if "rotate" in stream.get("tags", {}):
        values.append(stream["tags"]["rotate"])
    if not values:
        return 0.0
    try:
        rotations = [float(value) for value in values]
    except (TypeError, ValueError) as error:
        raise MediaError("Malformed video rotation metadata.") from error
    if any(
        not math.isfinite(rotation) or not math.isclose(rotation % 90, 0, abs_tol=1e-6)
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


def display_matrix_variants(rotation: int, stream: dict[str, Any]) -> frozenset[tuple[int, ...]]:
    canonical = canonical_display_matrix(rotation)
    variants = {canonical}
    try:
        width = int(stream.get("width") or 0)
        height = int(stream.get("height") or 0)
    except TypeError, ValueError:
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
        raise MediaError("Unsupported non-canonical video display matrix; refusing rotation.")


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
        raise MediaError("Rotation requires exactly one identifiable video track in the MP4.")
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
