"""Proof that a write changed nothing except what was requested.

ExifTool, Bento4, and qt-faststart copy everything they do not edit byte for byte. These checks
compare the stored blocks of two files, normalizing only what a correct write moves: file offsets,
empty padding, and container fields that record which metadata is present.
"""

import bisect
import io
import json
import re
import struct
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .core import MediaError
from .metadata import (
    IMAGE_DATE_TAGS,
    IMAGE_GEOMETRY_TAGS,
    Overrides,
    exif_json,
    exif_json_many,
    png_preservation_hash,
)
from .mp4 import Box, read_box, read_boxes

type Block = tuple[str, bytes]
type Span = tuple[str, Box]

XMP_UUID = "be7acfcb97a942e89c71999491e3afac"
GEOMETRY_TAGS = "|".join(IMAGE_GEOMETRY_TAGS)
GPS_TAGS = r".*:(GPS(Latitude|Longitude)(Ref)?|GPSCoordinates|LocationInformation)"
VIDEO_DATE_TAGS = r"QuickTime:(Track\d+:)?(Track|Media)?CreateDate|.*:Keys:CreationDate"
XMP_BLOCKS = rf"XMP|moov/udta/(XMP_)?|uuid {XMP_UUID}"
KEYS_BLOCK = "moov/meta"
GPS_BLOCKS = rf"EXIF|XMP|{KEYS_BLOCK}|moov/udta/(\xa9xyz|loci|meta)?"
# Values ExifTool derives from where or how it stores data. The data itself is compared.
DERIVED_TAGS = re.compile(
    r".*:(ThumbnailOffset|StripOffsets|(PreviewImage|OtherImage|JpgFromRaw|MPImage)Start"
    r"|HiddenDataOffset|MediaData(Offset|Size)|XMPToolkit|HasExtendedXMP)"
    r"|QuickTime:Handler\w+|File:(FileType|ExifByteOrder)|RIFF:WebP_Flags"
)
# ExifTool edits inside these trailers of old photo software; their tags are compared instead.
EDITED_TRAILERS = re.compile(
    rb"AXS[!*].{8}\Z|\xa1\xb2\xc3\xd4\Z|\ACANON OPTIONAL DATA\0|~\0\x04\0zmie~", re.DOTALL
)
# Boxes compared child by child; every other box is compared as a whole.
CONTAINER_BOXES = re.compile(
    r"moov(/udta|/trak(/mdia(/minf(/stbl)?)?)?)?|meta(/iprp(/ipco)?)?",
)
# Tables of absolute file offsets. Dashcams list the position and size of GPS data in "gps ".
OFFSET_TABLES = {
    "moov/trak/mdia/minf/stbl/stco": ">I",
    "moov/trak/mdia/minf/stbl/co64": ">Q",
    "moov/gps ": ">II",
}


class UnsupportedLayoutError(MediaError):
    """The source is stored in a way these comparisons cannot describe."""


@dataclass(frozen=True)
class PermittedChanges:
    """What a request may change, as regular expressions over tag and stored block names."""

    tags: str
    blocks: str
    dates: bool = False
    repacked: bool = False  # Bento4 may merge media boxes and drop unused bytes between chunks.


NO_CHANGES = PermittedChanges("", "")


def copy_changes(kind: str, *, camera_atoms: bool) -> PermittedChanges:
    if kind == "image":
        return PermittedChanges(
            tags=rf"(EXIF|XMP|IPTC):(?!(.*:)?({GEOMETRY_TAGS})\Z).*|(MakerNotes|PrintIM):.*"
            r"|.*:(Current)?IPTCDigest",
            blocks="EXIF|XMP|Photoshop",
        )
    blocks = f"{GPS_BLOCKS}|{XMP_BLOCKS}"
    if camera_atoms:
        # Restored atoms replace the target's own; their exact bytes are verified separately.
        return PermittedChanges(".*", rf"{blocks}|moov/udta/.*", dates=True, repacked=True)
    tags = rf"XMP:.*|{GPS_TAGS}|{VIDEO_DATE_TAGS}|.*:Keys:(Make|Model)"
    return PermittedChanges(tags, blocks, dates=True)


def edit_changes(overrides: Overrides) -> PermittedChanges:
    tags: list[str] = []
    blocks: list[str] = []
    if overrides.gps is not None:
        tags.append(GPS_TAGS)
        blocks.append(GPS_BLOCKS)
    if overrides.date is not None:
        tags.extend((VIDEO_DATE_TAGS, *(f".*:{tag}" for tag in IMAGE_DATE_TAGS)))
        blocks.append(f"EXIF|XMP|{KEYS_BLOCK}")
    if overrides.tagadd or overrides.tagremove or overrides.tagsreplace or overrides.tagsclear:
        tags.append(".*:XMP-digiKam:TagsList")
        blocks.append(XMP_BLOCKS)
    if overrides.rotation is not None:
        tags.append(".*:(Orientation|Rotation)")
        blocks.append("EXIF|XMP|meta/iprp/ipco/irot")
    return PermittedChanges("|".join(tags), "|".join(blocks), overrides.date is not None)


def _jpeg_blocks(data: bytes) -> Iterator[Block]:
    """Every segment before the image, the image itself, and whatever is stored behind it."""
    position, mpf = 2, 0
    while True:
        start = data.index(b"\xff", position)
        if start > position:
            yield "bytes between segments", data[position:start]
        while data[start] == 0xFF:  # ExifTool drops repeated fill bytes.
            start += 1
        marker, position = data[start], start + 1
        if marker == 0xDA:
            break
        if marker in {0x00, 0x01, *range(0xD0, 0xD8)}:
            yield f"marker FF{marker:02X}", b""
            continue
        length = int.from_bytes(data[position : position + 2], "big")
        segment = data[position + 2 : position + length]
        if len(segment) != length - 2:
            raise ValueError("truncated segment")
        position += length
        if marker == 0xE1 and re.match(rb".{0,4}Exif\0", segment, re.DOTALL | re.IGNORECASE):
            yield "EXIF", segment
        elif marker == 0xE1 and segment.startswith(b"http://ns.adobe.com/x"):
            yield "XMP", segment
        elif marker == 0xED and segment.startswith(b"Photoshop 3.0\0"):
            yield "Photoshop", segment
        elif marker == 0xE2 and segment.startswith(b"MPF\0"):
            mpf = position
            yield "segment MPF", segment
        else:
            yield f"segment FF{marker:02X}", segment
    found = data.find(b"\xff\xd9", position)
    end = found + 2 if found >= 0 else len(data)
    yield "image data", data[position:end]
    if mpf:
        # Offsets to further images count from the MPF segment, so its distance must stay.
        yield "segment MPF", (end - mpf).to_bytes(8, "big")
    # ExifTool drops zero padding behind some cameras' previews.
    yield "JPEG trailer", data[end:].rstrip(b"\0")


def _webp_blocks(data: bytes) -> Iterator[Block]:
    chunks: list[tuple[str, bytes]] = []
    position, end = 12, 8 + int.from_bytes(data[4:8], "little")
    while position < end:
        kind, length = struct.unpack_from("<4sI", data, position)
        payload = data[position + 8 : position + 8 + length]
        if len(payload) != length:
            raise ValueError("truncated chunk")
        chunks.append((kind.decode("latin-1"), payload))
        position += 8 + length + length % 2
    # The VP8X header exists only when needed, for example once metadata is present.
    flags, width, height = 0, 0, 0
    for name, payload in chunks:
        if name == "VP8X":
            # Presence of EXIF and XMP, and of an ICC profile unless there is one to apply.
            flags = payload[0] & ~(0x0C if "ICCP" in dict(chunks) else 0x2C)
            width, height = (int.from_bytes(payload[i : i + 3], "little") + 1 for i in (4, 7))
            break
        if name == "VP8 ":
            width, height = (size & 0x3FFF for size in struct.unpack_from("<HH", payload, 6))
        elif name == "VP8L":
            bits = int.from_bytes(payload[1:5], "little")
            flags = (bits >> 28 & 1) << 4
            width, height = (bits & 0x3FFF) + 1, (bits >> 14 & 0x3FFF) + 1
    yield "canvas", struct.pack(">BII", flags, width, height)
    for name, payload in chunks:
        if name != "VP8X":
            yield "XMP" if name in {"XMP ", "XMP\0"} else name, payload
    yield "trailer", data[position:]


def _payload(path: Path, box: Box) -> bytes:
    with path.open("rb") as stream:
        stream.seek(box.payload_offset)
        return stream.read(box.end - box.payload_offset)


def _top_level_boxes(path: Path) -> list[Box]:
    """Top-level boxes, with unparsable data behind them as one opaque box."""
    boxes: list[Box] = []
    position, size = 0, path.stat().st_size
    with path.open("rb") as stream:
        while position < size:
            try:
                box = read_box(stream, path, position, size)
            except MediaError:
                if not boxes:
                    raise
                box = Box("trailer", position, size - position, 0)
            boxes.append(box)
            position = box.end
    return boxes


def _leaf_boxes(path: Path, boxes: Sequence[Box], prefix: str = "") -> Iterator[Span]:
    for box in boxes:
        name = prefix + box.kind
        if not CONTAINER_BOXES.fullmatch(name):
            yield name, box
            continue
        yield name + "/", Box(box.kind, box.offset, 0, 0)  # separates the contents of tracks
        start = box.payload_offset + (4 if name == "meta" else 0)  # skip version and flags
        try:
            children = read_boxes(path, start, box.end)
        except MediaError:
            # QuickTime files may end a container with four zero bytes.
            if _payload(path, box)[-4:] != b"\0" * 4:
                raise
            children = read_boxes(path, start, box.end - 4)
        yield from _leaf_boxes(path, children, name + "/")


def _relative_offsets(payload: bytes, entry_format: str, media: Sequence[Box]) -> bytes:
    """File offsets as positions inside the media data, which a write must not change."""
    entry = struct.Struct(entry_format)
    count = min(int.from_bytes(payload[4:8], "big"), (len(payload) - 8) // entry.size)
    end = 8 + count * entry.size
    starts = [box.payload_offset for box in media]
    result = [payload[:8]]
    for offset, *rest in entry.iter_unpack(payload[8:end]):
        index = bisect.bisect_right(starts, offset) - 1
        if index < 0 or offset > media[index].end:
            raise MediaError("file offsets outside the media data")
        result.append(struct.pack(f">IQ{len(rest)}I", index, offset - starts[index], *rest))
    return b"".join((*result, payload[end:]))


def _item_extents(payload: bytes) -> dict[int, list[tuple[int, int, int]]]:
    """HEIC item number to the (construction method, offset, length) of its stored parts."""
    stream = io.BytesIO(payload)

    def number(size: int) -> int:
        data = stream.read(size)
        if len(data) != size:
            raise MediaError("truncated HEIC item locations")
        return int.from_bytes(data, "big")

    version, sizes = number(4) >> 24, number(2)
    offset_size, length_size, base_size, index_size = (sizes >> i & 15 for i in (12, 8, 4, 0))
    number_size = 4 if version == 2 else 2
    items: dict[int, list[tuple[int, int, int]]] = {}
    for _ in range(number(number_size)):
        item = number(number_size)
        method = number(2) & 15 if version else 0
        if version > 2 or method > 1 or number(2):  # a data reference to another file
            raise MediaError("unsupported HEIC item location")
        base = number(base_size)
        items[item] = []
        for _ in range(number(2)):
            if version:
                number(index_size)
            offset = base + number(offset_size)
            items[item].append((method, offset, number(length_size)))
    return items


def _item_blocks(path: Path, tables: dict[str, Box]) -> Iterator[Block]:
    """HEIC items with their stored data, and the references between them."""
    if not {"meta/iinf", "meta/iloc"} <= tables.keys():
        raise MediaError("HEIC items cannot be located")
    information, idat = tables["meta/iinf"], tables.get("meta/idat")
    extents = _item_extents(_payload(path, tables["meta/iloc"]))
    entries = information.payload_offset + (8 if _payload(path, information)[0] else 6)
    metadata_items: set[int] = set()
    for entry in read_boxes(path, entries, information.end):
        header = _payload(path, entry)
        number_end = 8 if header[0] >= 3 else 6
        number, kind = int.from_bytes(header[4:number_end], "big"), header[number_end + 2 :][:4]
        if kind == b"Exif" or (kind == b"mime" and b"application/rdf+xml" in header):
            metadata_items.add(number)
            continue
        data = header
        for method, offset, length in extents.get(number, []):
            start = offset + (idat.payload_offset if method and idat else 0)
            part = _payload(path, Box("item", start, length, 0))
            if not length or len(part) != length or (method and idat is None):
                raise MediaError(f"HEIC item {number} cannot be located")
            data += part
        yield f"item {number}", data
    if (references := tables.get("meta/iref")) is not None:
        size = 4 if _payload(path, references)[0] else 2
        for box in read_boxes(path, references.payload_offset + 4, references.end):
            reference = _payload(path, box)
            if int.from_bytes(reference[:size], "big") not in metadata_items:
                yield f"{box.kind} reference", reference


def _box_blocks(path: Path, *, dates: bool) -> tuple[list[Block], list[Span]]:
    """Boxes inside moov and meta by value, and top-level boxes by position."""
    boxes = _top_level_boxes(path)
    media = [box for box in boxes if box.kind == "mdat" and box.size > box.header_size]
    blocks: list[Block] = []
    spans: list[Span] = []
    tables: dict[str, Box] = {}
    for name, box in _leaf_boxes(path, boxes):
        if box.kind in {"moof", "mfra", "sidx", "saio"}:
            raise MediaError(f"unsupported file offsets in {name}")
        if name in {"meta/iinf", "meta/iloc", "meta/iref", "meta/idat"}:
            tables[name] = box
        if name in {"meta/iinf", "meta/iloc", "meta/iref", "mdat", "wide"}:
            continue
        if "/" not in name:
            if name == "uuid":
                name += f" {_payload(path, box)[:16].hex()}"
            spans.append((name, box))
            continue
        payload = _payload(path, box)
        if name in OFFSET_TABLES:
            payload = _relative_offsets(payload, OFFSET_TABLES[name], media)
        elif dates and box.kind in {"mvhd", "tkhd", "mdhd"}:
            payload = payload[:4] + payload[12 if payload[:1] == b"\1" else 8 :]
        blocks.append((name.replace("co64", "stco"), payload))
    if not tables:
        # ExifTool writes media data behind all other boxes but keeps its order.
        return blocks, [*spans, *(("mdat", box) for box in media)]
    if any(name.startswith("moov/") for name, _ in blocks):
        raise MediaError("unsupported combination of movie and image items")
    return [*blocks, *_item_blocks(path, tables)], spans


def _same_bytes(source: Path, before: Box, target: Path, after: Box) -> bool:
    remaining = before.end - before.payload_offset
    if remaining != after.end - after.payload_offset:
        return False
    with source.open("rb") as left, target.open("rb") as right:
        left.seek(before.payload_offset)
        right.seek(after.payload_offset)
        while remaining:
            data = left.read(min(remaining, 1024 * 1024))
            if not data or data != right.read(len(data)):
                return False
            remaining -= len(data)
    return True


def _stored_blocks(path: Path, *, dates: bool) -> tuple[list[Block], list[Span]]:
    with path.open("rb") as stream:
        signature = stream.read(12)
    if signature[4:8] in {b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip"}:
        return _box_blocks(path, dates=dates)
    try:
        if signature.startswith(b"\x89PNG"):
            return [("PNG chunks", png_preservation_hash(path, static=False).encode())], []
        if signature.startswith(b"\xff\xd8"):
            return list(_jpeg_blocks(path.read_bytes())), []
        if signature.startswith(b"RIFF") and signature.endswith(b"WEBP"):
            return list(_webp_blocks(path.read_bytes())), []
    except (IndexError, ValueError, struct.error) as error:
        raise MediaError(f"malformed image: {error}") from error
    raise MediaError("unsupported file format")


def compare_stored_blocks(source: Path, target: Path, changes: PermittedChanges) -> list[str]:
    """Name every stored block that differs although the request does not cover it."""
    permitted = changes.blocks
    with source.open("rb") as stream:
        stream.seek(max(0, source.stat().st_size - 64))
        if EDITED_TRAILERS.search(stream.read()):
            permitted += "|JPEG trailer"
    ignored = re.compile(permitted)

    def compared(path: Path) -> tuple[list[Block], list[Span]]:
        blocks, spans = _stored_blocks(path, dates=changes.dates)
        return (
            [block for block in blocks if not ignored.fullmatch(block[0])],
            [span for span in spans if not ignored.fullmatch(span[0])],
        )

    try:
        before, before_spans = compared(source)
    except MediaError as error:
        raise UnsupportedLayoutError(
            f"Preservation cannot be verified for {source}: {error}"
        ) from error
    try:
        after, after_spans = compared(target)
    except MediaError as error:
        return [f"Stored media data differs: {error}"]
    names = {name for name, _ in set(before) ^ set(after)}
    if not names and before != after:
        names.add("block order")
    if [name for name, _ in before_spans] != [name for name, _ in after_spans]:
        names.add("top-level boxes")
    if not names:
        names.update(
            name
            for (name, left), (_, right) in zip(before_spans, after_spans, strict=True)
            if not _same_bytes(source, left, target, right)
        )
    return [f"Stored media data differs: {name}" for name in sorted(names)]


def _count_values(metadata: dict[str, Any]) -> defaultdict[str, Counter[str]]:
    values: defaultdict[str, Counter[str]] = defaultdict(Counter)
    for key, value in metadata.items():
        if key != "SourceFile":
            values[re.sub(r":Copy\d+(?=:)", "", key)][json.dumps(value)] += 1
    return values


def compare_unrequested_tags(source: Path, target: Path, changes: PermittedChanges) -> list[str]:
    """Name every tag that was lost or changed, and any added display geometry."""
    if changes.tags == ".*":
        return []
    requested = re.compile(changes.tags)
    geometry = re.compile(rf"(EXIF|XMP):(.*:)?({GEOMETRY_TAGS})")
    tags = ("-G0:1:4", "-all:all", "--System:all", "--Composite:all", "--ExifTool:all")
    batch = exif_json_many((source, target), tags, binary=True)
    before, after = (
        _count_values(batch.get(path) or exif_json(path, tags, binary=True))
        for path in (source, target)
    )
    return [
        f"Unrequested metadata differs: {key}"
        for key in sorted(before.keys() | after.keys())
        if not requested.fullmatch(key)
        and not DERIVED_TAGS.fullmatch(key)
        and (before[key] - after[key] or (geometry.fullmatch(key) and after[key] - before[key]))
    ]
