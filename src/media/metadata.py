"""ExifTool metadata operations and exact Xiaomi atom restoration."""

import contextlib
import datetime as dt
import filecmp
import hashlib
import json
import math
import os
import re
import tempfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, BinaryIO

from .core import TOOL_READ_TIMEOUT, MediaError, media_kind, require_tool, run, unreadable
from .mp4 import Box, Mp4Layout, box_hash, direct_boxes, mp4_layout, restore_track_headers

GPS_LATITUDE_TAG = "GPS:GPSLatitude"
GPS_LONGITUDE_TAG = "GPS:GPSLongitude"
GPS_LATITUDE_REF_TAG = "GPS:GPSLatitudeRef"
GPS_LONGITUDE_REF_TAG = "GPS:GPSLongitudeRef"
XMP_GPS_LATITUDE_TAG = "XMP-exif:GPSLatitude"
XMP_GPS_LONGITUDE_TAG = "XMP-exif:GPSLongitude"
KEYS_GPS_COORDINATES_TAG = "Keys:GPSCoordinates"
LOCATION_INFORMATION_TAG = "UserData:LocationInformation"
IMAGE_MIME_TYPE_TAG = "File:Main:MIMEType"
IMAGE_ORIENTATION_SUFFIX = ":Orientation"
IMAGE_ROTATION_SUFFIX = ":Rotation"
EXIF_IMAGE_ORIENTATION_TAG = "IFD0:Main:Orientation"
XMP_IMAGE_ORIENTATION_TAG = "XMP-tiff:Main:Orientation"
HEIC_ROTATION_TAG = "QuickTime:Main:Rotation"
HEIC_MIME_TYPE = "image/heic"
XMP_ALL_ARGUMENT = "-XMP:All"
VIDEO_GPS_TAGS = (
    "ItemList:GPSCoordinates",
    KEYS_GPS_COORDINATES_TAG,
    "UserData:GPSCoordinates",
    LOCATION_INFORMATION_TAG,
)
IMAGE_DATE_TAGS = (
    "ExifIFD:DateTimeOriginal",
    "ExifIFD:CreateDate",
    "XMP-exif:DateTimeOriginal",
    "XMP-xmp:CreateDate",
    "XMP-photoshop:DateCreated",
)
IMAGE_ROTATIONS = {0: 1, -90: 6, 90: 8, 180: 3}
EXIF_BATCH_SIZE = 50
IMPORTANT_TAGS = (
    "-FileType",
    "-MIMEType",
    f"-{GPS_LATITUDE_TAG}",
    f"-{GPS_LATITUDE_REF_TAG}",
    f"-{GPS_LONGITUDE_TAG}",
    f"-{GPS_LONGITUDE_REF_TAG}",
    "-Composite:GPSLatitude",
    "-Composite:GPSLongitude",
    f"-{XMP_GPS_LATITUDE_TAG}",
    f"-{XMP_GPS_LONGITUDE_TAG}",
    "-ItemList:GPSCoordinates",
    f"-{KEYS_GPS_COORDINATES_TAG}",
    "-UserData:GPSCoordinates",
    f"-{LOCATION_INFORMATION_TAG}",
    "-DateTimeOriginal",
    "-EXIF:CreateDate",
    "-XMP-xmp:CreateDate",
    "-XMP-photoshop:DateCreated",
    "-QuickTime:CreateDate",
    "-TrackCreateDate",
    "-MediaCreateDate",
    "-Keys:CreationDate",
    "-Make",
    "-Model",
    "-Android*",
    "-Xiaomi*",
    "-VideoFileType",
    "-XMP-digiKam:TagsList",
    "-PreviewImage",
    "-Orientation",
    "-Rotation",
)


@dataclass
class Overrides:
    gps: str | None = None
    date: str | None = None
    tagadd: list[str] = field(default_factory=list)
    tagremove: list[str] = field(default_factory=list)
    tagsreplace: list[str] = field(default_factory=list)
    tagsclear: bool = False
    rotation: int | None = None

    @property
    def requested(self) -> bool:
        return bool(
            self.gps is not None
            or self.date is not None
            or self.tagadd
            or self.tagremove
            or self.tagsreplace
            or self.tagsclear
            or self.rotation is not None
        )


@dataclass(frozen=True)
class AtomBaseline:
    hashes: dict[str, str]
    gps_groups: frozenset[str]
    has_keys_creation_date: bool


def _exif_read_command(tags: Iterable[str], *, numeric: bool, binary: bool) -> list[str]:
    command = [
        require_tool("exiftool"),
        "-j",
        "-a",
        "-G1",
        "-s",
        "-api",
        "QuickTimeUTC=1",
        "-api",
        "LargeFileSupport=1",
    ]
    if numeric:
        command.append("-n")
    if binary:
        command.append("-b")
    command.extend(tags)
    return command


def exif_json(
    path: Path,
    tags: Iterable[str] = IMPORTANT_TAGS,
    *,
    numeric: bool = True,
    binary: bool = False,
) -> dict[str, Any]:
    command = [*_exif_read_command(tags, numeric=numeric, binary=binary), str(path)]
    try:
        result = run(command, timeout=TOOL_READ_TIMEOUT, failure=unreadable(path))
        values = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise MediaError(f"ExifTool returned invalid JSON for {path}: {error}") from error
    return values[0] if values else {}


def exif_json_many(
    paths: Sequence[Path], tags: Sequence[str] = IMPORTANT_TAGS, *, binary: bool = False
) -> dict[Path, dict[str, Any]]:
    """Read several files with one ExifTool process.

    Callers must read a file missing from the result with `exif_json`, which reports its error.
    """
    if len(paths) < 2:
        return {}
    command = [*_exif_read_command(tags, numeric=True, binary=binary), *map(str, paths)]
    try:
        result = run(command, check=False, timeout=TOOL_READ_TIMEOUT)
        if result.returncode:
            # One unreadable file fails the whole process; separate it from the others.
            middle = len(paths) // 2
            return exif_json_many(paths[:middle], tags, binary=binary) | exif_json_many(
                paths[middle:], tags, binary=binary
            )
        values = json.loads(result.stdout)
    except MediaError, json.JSONDecodeError:
        return {}
    names = {str(path): path for path in paths}
    return {names[item["SourceFile"]]: item for item in values if item["SourceFile"] in names}


def normalize_list(value: Any) -> list[str]:
    if value is None:
        return []
    return [str(item) for item in (value if isinstance(value, list) else [value])]


def current_tags(metadata: dict[str, Any]) -> list[str]:
    return normalize_list(metadata.get("XMP-digiKam:TagsList"))


def gps_value(metadata: dict[str, Any]) -> tuple[float, float] | None:
    pairs = (
        ("Composite:GPSLatitude", "Composite:GPSLongitude", None, None),
        (XMP_GPS_LATITUDE_TAG, XMP_GPS_LONGITUDE_TAG, None, None),
        (GPS_LATITUDE_TAG, GPS_LONGITUDE_TAG, GPS_LATITUDE_REF_TAG, GPS_LONGITUDE_REF_TAG),
    )
    for latitude_key, longitude_key, latitude_ref_key, longitude_ref_key in pairs:
        latitude = metadata.get(latitude_key)
        longitude = metadata.get(longitude_key)
        if latitude is None or longitude is None:
            continue
        try:
            result = float(latitude), float(longitude)
        except TypeError, ValueError:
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


def has_valid_video_gps(tag: str, value: Any) -> bool:
    if not isinstance(value, str):
        return False
    if tag == LOCATION_INFORMATION_TAG:
        latitudes = re.findall(r"(?<!\S)Lat=(\S*)", value)
        longitudes = re.findall(r"(?<!\S)Lon=(\S*)", value)
        if len(latitudes) != 1 or len(longitudes) != 1:
            return False
        parts = [latitudes[0], longitudes[0]]
    else:
        # ExifTool -n converts ISO 6709 to space-separated decimal coordinates.
        parts = value.split()
        if len(parts) not in (2, 3):
            return False
    try:
        coordinates = [float(part) for part in parts]
    except ValueError, OverflowError:
        return False
    return (
        all(math.isfinite(coordinate) for coordinate in coordinates)
        and abs(coordinates[0]) <= 90
        and abs(coordinates[1]) <= 180
    )


def gps_validation_errors(metadata: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    pairs = (
        ("Composite:GPSLatitude", "Composite:GPSLongitude"),
        (XMP_GPS_LATITUDE_TAG, XMP_GPS_LONGITUDE_TAG),
        (GPS_LATITUDE_TAG, GPS_LONGITUDE_TAG),
    )
    for latitude_tag, longitude_tag in pairs:
        if latitude_tag not in metadata and longitude_tag not in metadata:
            continue
        for tag, limit in ((latitude_tag, 90), (longitude_tag, 180)):
            if tag not in metadata:
                errors.append(f"incomplete GPS coordinates: missing {tag}")
                continue
            value = metadata[tag]
            if value is None or (isinstance(value, str) and not value.strip()):
                errors.append(f"empty GPS field: {tag}")
                continue
            try:
                coordinate = float(value)
            except TypeError, ValueError, OverflowError:
                errors.append(f"invalid GPS coordinate: {tag}")
                continue
            if isinstance(value, bool) or not math.isfinite(coordinate) or abs(coordinate) > limit:
                errors.append(f"invalid GPS coordinate: {tag}")
    for tag in (GPS_LATITUDE_REF_TAG, GPS_LONGITUDE_REF_TAG, *VIDEO_GPS_TAGS):
        if tag in metadata:
            value = metadata[tag]
            if value is None or (isinstance(value, str) and not value.strip()):
                errors.append(f"empty GPS field: {tag}")
            elif tag in VIDEO_GPS_TAGS and not has_valid_video_gps(tag, value):
                errors.append(f"invalid GPS coordinates: {tag}")
    if not errors and not has_valid_gps(metadata):
        coordinate_tags = {tag for pair in pairs for tag in pair} | set(VIDEO_GPS_TAGS)
        reason = "invalid" if coordinate_tags.intersection(metadata) else "missing"
        errors.append(f"{reason} GPS coordinates")
    return errors


def gps_groups(metadata: dict[str, Any]) -> frozenset[str]:
    return frozenset(tag for tag in VIDEO_GPS_TAGS if tag in metadata)


def gps_representations(metadata: dict[str, Any], kind: str) -> frozenset[str]:
    if kind == "video":
        return gps_groups(metadata)
    representations: set[str] = set()
    if GPS_LATITUDE_TAG in metadata and GPS_LONGITUDE_TAG in metadata:
        representations.add("EXIF")
    if XMP_GPS_LATITUDE_TAG in metadata and XMP_GPS_LONGITUDE_TAG in metadata:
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
    return frozenset({"EXIF" if kind == "image" else KEYS_GPS_COORDINATES_TAG})


def image_date_values(metadata: dict[str, Any]) -> dict[str, str]:
    return {key: str(metadata[key]) for key in IMAGE_DATE_TAGS if key in metadata}


def image_gps_values(metadata: dict[str, Any]) -> dict[str, tuple[float, float]]:
    values: dict[str, tuple[float, float]] = {}
    if GPS_LATITUDE_TAG in metadata and GPS_LONGITUDE_TAG in metadata:
        try:
            latitude = float(metadata[GPS_LATITUDE_TAG])
            longitude = float(metadata[GPS_LONGITUDE_TAG])
        except TypeError, ValueError:
            pass
        else:
            if str(metadata.get(GPS_LATITUDE_REF_TAG, "")).upper() == "S":
                latitude = -abs(latitude)
            if str(metadata.get(GPS_LONGITUDE_REF_TAG, "")).upper() == "W":
                longitude = -abs(longitude)
            values["EXIF"] = (latitude, longitude)
    if XMP_GPS_LATITUDE_TAG in metadata and XMP_GPS_LONGITUDE_TAG in metadata:
        with contextlib.suppress(TypeError, ValueError):
            values["XMP-exif"] = (
                float(metadata[XMP_GPS_LATITUDE_TAG]),
                float(metadata[XMP_GPS_LONGITUDE_TAG]),
            )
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

    def canonical(number: Decimal) -> str:
        return "0" if number == 0 else format(number, "f")

    return canonical(latitude), canonical(longitude)


def parse_date(value: str) -> str:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2})?", value):
        raise MediaError("Date must use YYYY-MM-DD or YYYY-MM-DD HH:MM.")
    try:
        parsed = dt.datetime.fromisoformat(value if " " in value else f"{value} 00:00")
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
    if overrides.tagsclear:
        return []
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
    if overrides.rotation is not None and (
        type(overrides.rotation) is not int or overrides.rotation not in IMAGE_ROTATIONS
    ):
        raise MediaError("--rotate must be one of: 0, -90, 90, 180")
    if overrides.tagsreplace and (overrides.tagadd or overrides.tagremove or overrides.tagsclear):
        raise MediaError("--tagsreplace cannot be combined with another tag operation.")
    if overrides.tagsclear and (overrides.tagadd or overrides.tagremove):
        raise MediaError("--tagsclear cannot be combined with --tagadd or --tagremove.")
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


def exif_write_base() -> list[str]:
    return [
        require_tool("exiftool"),
        "-overwrite_original",
        "-P",
        "-api",
        "LargeFileSupport=1",
        # Since 13.60 ExifTool otherwise skips a damaged section and writes the others.
        "-api",
        "StrictWrite=1",
    ]


def image_gps_override_arguments(
    metadata: dict[str, Any], latitude: str, longitude: str
) -> list[str]:
    arguments: list[str] = []
    representations = gps_representations(metadata, "image") or frozenset({"EXIF"})
    if "EXIF" in representations:
        arguments.extend(
            [
                f"-GPSLatitude={latitude.lstrip('-')}",
                f"-GPSLatitudeRef={'S' if latitude.startswith('-') else 'N'}",
                f"-GPSLongitude={longitude.lstrip('-')}",
                f"-GPSLongitudeRef={'W' if longitude.startswith('-') else 'E'}",
            ]
        )
    if "XMP-exif" in representations:
        arguments.extend(
            [
                f"-{XMP_GPS_LATITUDE_TAG}={latitude}",
                f"-{XMP_GPS_LONGITUDE_TAG}={longitude}",
            ]
        )
    return arguments


def location_override_argument(path: Path, latitude: str, longitude: str) -> str:
    readable = exif_json(path, (f"-{LOCATION_INFORMATION_TAG}",), numeric=False).get(
        LOCATION_INFORMATION_TAG
    )
    if not isinstance(readable, str):
        raise MediaError(f"Could not read {LOCATION_INFORMATION_TAG}.")
    value = replace_location_coordinates(readable, latitude, longitude)
    return f"-{LOCATION_INFORMATION_TAG}={value}"


def video_gps_override_arguments(
    path: Path, metadata: dict[str, Any], latitude: str, longitude: str
) -> list[str]:
    groups = gps_groups(metadata) or frozenset({KEYS_GPS_COORDINATES_TAG})
    return [
        location_override_argument(path, latitude, longitude)
        if group == LOCATION_INFORMATION_TAG
        else f"-{group}={latitude}, {longitude}"
        for group in sorted(groups)
    ]


def gps_override_arguments(
    path: Path,
    kind: str,
    metadata: dict[str, Any],
    value: str,
) -> list[str]:
    latitude, longitude = parse_gps(value)
    if kind == "image":
        return image_gps_override_arguments(metadata, latitude, longitude)
    return video_gps_override_arguments(path, metadata, latitude, longitude)


def date_override_arguments(kind: str, metadata: dict[str, Any], value: str) -> list[str]:
    exif_date = exif_capture_date(value)
    if kind == "image":
        date_tags = image_date_values(metadata) or {
            "ExifIFD:DateTimeOriginal": "",
            "ExifIFD:CreateDate": "",
        }
        return [f"-{tag}={exif_date}" for tag in date_tags]

    arguments = [
        "-api",
        "QuickTimeUTC=1",
        f"-QuickTime:CreateDate={exif_date}Z",
        f"-TrackCreateDate={exif_date}Z",
        f"-MediaCreateDate={exif_date}Z",
    ]
    if "Keys:CreationDate" in metadata:
        arguments.append(f"-Keys:CreationDate={exif_date}+00:00")
    return arguments


def tag_override_arguments(overrides: Overrides) -> list[str]:
    if overrides.tagsclear:
        return ["-XMP-digiKam:TagsList="]
    if overrides.tagsreplace:
        return [f"-XMP-digiKam:TagsList={tag}" for tag in validate_tags(overrides.tagsreplace)]
    return [f"-XMP-digiKam:TagsList-={tag}" for tag in validate_tags(overrides.tagremove)]


def tag_addition_arguments(existing: list[str], overrides: Overrides) -> list[str]:
    kept = apply_tag_changes(existing, Overrides(tagremove=overrides.tagremove))
    return [
        f"-XMP-digiKam:TagsList+={tag}"
        for tag in validate_tags(overrides.tagadd)
        if tag not in kept
    ]


def has_media_content(path: Path, metadata: dict[str, Any]) -> bool:
    """Compare the kind of file that ExifTool recognized with the kind its name promises."""
    expected = "image/" if media_kind(path) == "image" else ("video/", "audio/")
    return str(metadata.get("File:MIMEType", "")).startswith(expected)


def apply_overrides(path: Path, overrides: Overrides) -> bool:
    """Return whether ExifTool was asked to write the file."""
    validate_overrides(overrides)
    if not overrides.requested:
        return False
    kind = media_kind(path)
    before = exif_json(path)
    if not has_media_content(path, before):
        raise MediaError(unreadable(path))
    tags = current_tags(before)
    only_tags = overrides.gps is None and overrides.date is None and overrides.rotation is None
    if only_tags and apply_tag_changes(tags, overrides) == tags:
        return False
    command = exif_write_base()
    if overrides.rotation is not None:
        command.extend(image_rotation_arguments(path, overrides.rotation))
    if overrides.gps is not None:
        command.extend(gps_override_arguments(path, kind, before, overrides.gps))
    if overrides.date is not None:
        command.extend(date_override_arguments(kind, before, overrides.date))
    command.extend(tag_override_arguments(overrides))
    additions = tag_addition_arguments(tags, overrides)
    if additions and overrides.tagremove:
        # ExifTool inserts added tags where it removed one. A second run appends them.
        run([*command, str(path)])
        command = exif_write_base()
    run([*command, *additions, str(path)])
    return True


def _hash_png_chunk(
    stream: BinaryIO, header: bytes, size: int, digest: Any, *, static: bool
) -> tuple[int, bytes]:
    if len(header) != 8:
        raise MediaError("Truncated PNG chunk header.")
    length, kind = int.from_bytes(header[:4], "big"), header[4:]
    if static and kind in {b"acTL", b"fcTL", b"fdAT"}:
        raise MediaError("APNG rotation is not supported; animation preservation is unverified.")
    remaining = length + 4  # payload and CRC
    if remaining > size - stream.tell():
        raise MediaError("Truncated PNG chunk.")
    if kind in {b"eXIf", b"iTXt", b"tEXt", b"zTXt"}:
        stream.seek(remaining, os.SEEK_CUR)
    else:
        digest.update(header)
        while remaining:
            data = stream.read(min(remaining, 1024 * 1024))
            if not data:
                raise MediaError("Truncated PNG chunk.")
            digest.update(data)
            remaining -= len(data)
    return length, kind


def png_preservation_hash(path: Path, *, static: bool = True) -> str:
    """Hash PNG chunks other than editable EXIF/text.

    Refuse animation chunks and data behind the image, or hash them unless `static`.
    """
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if stream.read(8) != b"\x89PNG\r\n\x1a\n":
            raise MediaError("Invalid PNG signature.")
        while header := stream.read(8):
            length, kind = _hash_png_chunk(stream, header, size, digest, static=static)
            if kind == b"IEND":
                if length or (static and stream.tell() != size):
                    raise MediaError("Invalid PNG end chunk or trailing data.")
                while data := stream.read(1024 * 1024):
                    digest.update(data)
                return digest.hexdigest()
    raise MediaError("Missing PNG end chunk.")


def image_rotation_metadata(path: Path) -> dict[str, Any]:
    raw = exif_json(
        path,
        (
            "-G1:3:4",
            "-api",
            "ImageHashType=SHA256",
            "-EXIF:All",
            XMP_ALL_ARGUMENT,
            "-IPTC:All",
            "-ICC_Profile",
            "-Orientation",
            "-Rotation",
            "-Mirroring",
            "-ImageWidth",
            "-ImageHeight",
            "-ImageDataHash",
            "-MIMEType",
            "-ColorSpace",
            "-ColorComponents",
            "-ColorTransform",
            "-BitDepth",
            "-BitsPerSample",
            "-YCbCrSubSampling",
            "-ColorPrimaries",
            "-TransferCharacteristics",
            "-MatrixCoefficients",
            "-VideoFullRangeFlag",
            "-Warning",
            "-Error",
        ),
        binary=True,
    )
    metadata: dict[str, Any] = {}
    for key, value in raw.items():
        # Family 4 counts repeated tag names even across different metadata groups.
        name = re.sub(r":Copy\d+(?=:)", "", key)
        if name in metadata and (
            metadata[name] != value
            or name.endswith((IMAGE_ORIENTATION_SUFFIX, IMAGE_ROTATION_SUFFIX))
        ):
            raise MediaError(f"Ambiguous image metadata: {name}")
        metadata[name] = value
    if metadata.get(IMAGE_MIME_TYPE_TAG) in {"image/png", "image/apng"}:
        metadata["PNG:Main:PreservationHash"] = png_preservation_hash(path)
    return metadata


def _validate_image_dimensions(metadata: dict[str, Any]) -> None:
    for name in ("ImageWidth", "ImageHeight"):
        values = [
            value
            for key, value in metadata.items()
            if key.endswith(f":{name}") and key.split(":")[0] in {"File", "PNG", "RIFF"}
        ]
        if not values or any(type(value) is not int or value <= 0 for value in values):
            raise MediaError("Could not verify stored image dimensions.")


def _validate_image_orientation_values(metadata: dict[str, Any]) -> None:
    for key, value in metadata.items():
        if key.endswith((":Warning", ":Error", ":Mirroring")):
            raise MediaError(f"Cannot safely rotate image: {key}={value}")
        if key.endswith(IMAGE_ORIENTATION_SUFFIX) and (
            type(value) is not int or value not in IMAGE_ROTATIONS.values()
        ):
            raise MediaError("Mirrored or malformed image orientation is not supported.")


def _validate_image_rotation_consistency(metadata: dict[str, Any]) -> None:
    orientations = [
        metadata[key]
        for key in (EXIF_IMAGE_ORIENTATION_TAG, XMP_IMAGE_ORIENTATION_TAG)
        if key in metadata
    ]
    rotations = {
        key: value for key, value in metadata.items() if key.endswith(IMAGE_ROTATION_SUFFIX)
    }
    if metadata.get(IMAGE_MIME_TYPE_TAG) == HEIC_MIME_TYPE:
        value = rotations.get(HEIC_ROTATION_TAG)
        if len(rotations) != 1 or type(value) is not int or value not in range(4):
            raise MediaError("HEIC rotation requires one existing primary image Rotation tag.")
        orientations.append((1, 8, 3, 6)[value])
    elif rotations:
        raise MediaError("Unexpected image rotation metadata.")
    if len(set(orientations)) > 1:
        raise MediaError("Conflicting image orientation metadata.")
    allowed = {EXIF_IMAGE_ORIENTATION_TAG, "IFD1:Main:Orientation", XMP_IMAGE_ORIENTATION_TAG}
    if any(key.endswith(IMAGE_ORIENTATION_SUFFIX) and key not in allowed for key in metadata):
        raise MediaError("Ambiguous image orientation metadata.")


def validate_image_rotation_metadata(metadata: dict[str, Any]) -> None:
    if metadata.get(IMAGE_MIME_TYPE_TAG) == "image/apng":
        raise MediaError("APNG rotation is not supported; animation preservation is unverified.")
    if metadata.get(IMAGE_MIME_TYPE_TAG) not in {
        "image/jpeg",
        "image/png",
        "image/webp",
        HEIC_MIME_TYPE,
    }:
        raise MediaError("Rotation requires a supported image format.")
    _validate_image_dimensions(metadata)
    _validate_image_orientation_values(metadata)
    digest = metadata.get("File:Main:ImageDataHash")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise MediaError("Could not verify the encoded image data hash.")
    _validate_image_rotation_consistency(metadata)


def image_rotation_arguments(path: Path, rotation: int) -> list[str]:
    if media_kind(path) != "image":
        raise MediaError("Image --rotate only supports images; use media remux for videos.")
    metadata = image_rotation_metadata(path)
    validate_image_rotation_metadata(metadata)
    arguments = [f"-IFD0:Orientation#={IMAGE_ROTATIONS[rotation]}"]
    if XMP_IMAGE_ORIENTATION_TAG in metadata:
        arguments.append(f"-XMP-tiff:Orientation#={IMAGE_ROTATIONS[rotation]}")
    if metadata.get(IMAGE_MIME_TYPE_TAG) == HEIC_MIME_TYPE:
        arguments.append(f"-QuickTime:Rotation#={(rotation // 90) % 4}")
    return arguments


def compare_image_rotation(
    source: Path, target: Path, rotation: int, overrides: Overrides
) -> list[str]:
    before, after = image_rotation_metadata(source), image_rotation_metadata(target)
    validate_image_rotation_metadata(before)
    validate_image_rotation_metadata(after)
    expected = {EXIF_IMAGE_ORIENTATION_TAG: IMAGE_ROTATIONS[rotation]}
    if XMP_IMAGE_ORIENTATION_TAG in before:
        expected[XMP_IMAGE_ORIENTATION_TAG] = IMAGE_ROTATIONS[rotation]
    if before.get(IMAGE_MIME_TYPE_TAG) == HEIC_MIME_TYPE:
        expected[HEIC_ROTATION_TAG] = (rotation // 90) % 4
    errors = []
    for key, value in expected.items():
        if after.get(key) != value:
            errors.append(f"Image orientation differs: expected {key}={value}")
    changed = {EXIF_IMAGE_ORIENTATION_TAG, XMP_IMAGE_ORIENTATION_TAG, HEIC_ROTATION_TAG}
    if overrides.gps is not None:
        changed.update(
            f"GPS:Main:{name}"
            for name in ("GPSLatitude", "GPSLatitudeRef", "GPSLongitude", "GPSLongitudeRef")
        )
        changed.update(("XMP-exif:Main:GPSLatitude", "XMP-exif:Main:GPSLongitude"))
    if overrides.date is not None:
        changed.update(tag.replace(":", ":Main:") for tag in IMAGE_DATE_TAGS)
    if overrides.tagadd or overrides.tagremove or overrides.tagsreplace or overrides.tagsclear:
        changed.add("XMP-digiKam:Main:TagsList")
    # ExifTool relocates thumbnail bytes when adding or growing an EXIF directory.
    changed.update(("SourceFile", "IFD1:Main:ThumbnailOffset"))
    for key, value in before.items():
        if key not in changed and after.get(key) != value:
            errors.append(f"Image data or metadata differs: {key}")
    return errors


IMAGE_GEOMETRY_TAGS = (
    "Orientation",
    "Rotation",
    "Mirroring",
    "ExifImageWidth",
    "ExifImageHeight",
    "ImageWidth",
    "ImageHeight",
    "PixelXDimension",
    "PixelYDimension",
)


def image_geometry(path: Path) -> dict[str, Any]:
    raw = exif_json(path, ("-G1:4", *(f"-{tag}" for tag in IMAGE_GEOMETRY_TAGS)))
    values: dict[str, Any] = {}
    for key, value in raw.items():
        if key == "SourceFile":
            continue
        name = re.sub(r":Copy\d+(?=:)", "", key)
        if name in values and (
            values[name] != value
            or name.endswith((IMAGE_ORIENTATION_SUFFIX, IMAGE_ROTATION_SUFFIX, ":Mirroring"))
        ):
            raise MediaError(f"Ambiguous image geometry: {name}")
        values[name] = value
    return values


def _image_geometry_arguments(geometry: dict[str, Any]) -> list[str]:
    arguments: list[str] = []
    for key, value in geometry.items():
        group = key.split(":", 1)[0]
        if group in {"IFD0", "IFD1", "ExifIFD"} or group.startswith("XMP-"):
            arguments.append(f"-{key}#={value}")
    return arguments


def _run_metadata_write(command: list[str], operation: str) -> None:
    result = run(command, check=False)
    detail = (result.stdout or "") + (result.stderr or "")
    if result.returncode not in (0, 1) or (
        result.returncode == 1 and "Nothing to do" not in detail
    ):
        raise MediaError(f"ExifTool metadata {operation} failed: {detail.strip()}")


def copy_metadata_with_exiftool(source: Path, target: Path) -> None:
    kind = media_kind(target)
    geometry = image_geometry(target) if kind == "image" else None
    cleanup = exif_write_base()
    if kind == "image":
        cleanup.extend(
            [
                "-EXIF:All=",
                "-XMP:All=",
                "-IPTC:All=",
            ]
        )
    else:
        cleanup.extend(
            [
                "-XMP:All=",
                "-QuickTime:CreateDate=",
                "-TrackCreateDate=",
                "-MediaCreateDate=",
                "-ItemList:GPSCoordinates=",
                f"-{KEYS_GPS_COORDINATES_TAG}=",
                "-UserData:GPSCoordinates=",
                f"-{LOCATION_INFORMATION_TAG}=",
                "-Keys:CreationDate=",
                "-Keys:Make=",
                "-Keys:Model=",
            ]
        )
    cleanup.append(str(target))
    _run_metadata_write(cleanup, "cleanup")

    command = [*exif_write_base(), "-TagsFromFile", str(source)]
    if geometry is not None:
        command.extend(
            [
                "-EXIF:All",
                XMP_ALL_ARGUMENT,
                "-IPTC:All",
                *(f"--{tag}" for tag in IMAGE_GEOMETRY_TAGS),
            ]
        )
        # Restore target-owned EXIF/XMP geometry after the broad metadata cleanup.
        # Container dimensions and HEIC rotation are read-only here and verified below.
        command.extend(_image_geometry_arguments(geometry))
    else:
        command.extend(
            [
                XMP_ALL_ARGUMENT,
                "-QuickTime:CreateDate",
                "-TrackCreateDate",
                "-MediaCreateDate",
                "-ItemList:GPSCoordinates",
                f"-{KEYS_GPS_COORDINATES_TAG}",
                "-UserData:GPSCoordinates",
                f"-{LOCATION_INFORMATION_TAG}",
                "-Keys:CreationDate",
                "-Keys:Make",
                "-Keys:Model",
            ]
        )
    command.append(str(target))
    _run_metadata_write(command, "restoration")
    if geometry is not None and image_geometry(target) != geometry:
        raise MediaError("Metadata copy changed target image orientation or dimensions.")


def file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def restorable_camera_atoms(
    source_layout: Mp4Layout, target_layout: Mp4Layout
) -> list[tuple[int, Box]]:
    atoms: list[tuple[int, Box]] = []
    for kind in ("udta", "meta"):
        source_matches = direct_boxes(source_layout, kind)
        target_matches = direct_boxes(target_layout, kind)
        if len(source_matches) > 1 or len(target_matches) > 1:
            raise MediaError(f"Multiple direct moov/{kind} boxes are not supported.")
        if source_matches:
            position = source_layout.moov_children.index(source_matches[0])
            atoms.append((position, source_matches[0]))
    if not atoms:
        raise MediaError("Camera metadata was detected without a restorable moov atom.")
    return atoms


def extract_camera_atoms(
    mp4extract: str,
    source: Path,
    atoms: list[tuple[int, Box]],
    work: Path,
) -> tuple[dict[str, Path], dict[str, str]]:
    atom_files: dict[str, Path] = {}
    hashes: dict[str, str] = {}
    for _, box in atoms:
        atom_file = work / f"source.{box.kind}"
        run(
            [mp4extract, f"moov/{box.kind}", str(source), str(atom_file)], timeout=TOOL_READ_TIMEOUT
        )
        atom_files[box.kind] = atom_file
        hashes[box.kind] = file_hash(atom_file)
    return atom_files, hashes


def camera_edit_commands(
    target_layout: Mp4Layout,
    atoms: list[tuple[int, Box]],
    atom_files: dict[str, Path],
) -> list[str]:
    commands: list[str] = []
    remaining = len(target_layout.moov_children)
    for kind in ("udta", "meta"):
        if direct_boxes(target_layout, kind):
            commands.extend(["--remove", f"moov/{kind}"])
            remaining -= 1
    for inserted, (source_position, box) in enumerate(sorted(atoms)):
        position = min(source_position, remaining + inserted)
        # Bento4 uses ':' as a delimiter; resolve atom basenames from its working directory.
        commands.extend(["--insert", f"moov:{atom_files[box.kind].name}:{position}"])
    return commands


def verify_restored_camera_atoms(
    mp4extract: str,
    edited: Path,
    atom_files: dict[str, Path],
    hashes: dict[str, str],
    work: Path,
) -> None:
    restored_layout = mp4_layout(edited)
    for kind, expected_hash in hashes.items():
        matches = direct_boxes(restored_layout, kind)
        if len(matches) != 1:
            raise MediaError(f"Restored output does not contain exactly one moov/{kind} box.")
        extracted = work / f"restored.{kind}"
        run([mp4extract, f"moov/{kind}", str(edited), str(extracted)], timeout=TOOL_READ_TIMEOUT)
        if not filecmp.cmp(atom_files[kind], extracted, shallow=False):
            raise MediaError(f"Restored moov/{kind} is not byte-identical to the source.")
        if file_hash(extracted) != expected_hash:
            raise MediaError(f"Restored moov/{kind} hash differs from the source.")


def restore_camera_atoms(source: Path, target: Path) -> AtomBaseline:
    mp4extract, mp4edit = require_tool("mp4extract"), require_tool("mp4edit")
    source_layout, target_layout = mp4_layout(source), mp4_layout(target)
    atoms = restorable_camera_atoms(source_layout, target_layout)
    metadata = exif_json(source)
    with tempfile.TemporaryDirectory(prefix="media-atoms-", dir=target.parent) as temporary:
        work = Path(temporary)
        atom_files, hashes = extract_camera_atoms(mp4extract, source, atoms, work)
        commands = camera_edit_commands(target_layout, atoms, atom_files)
        edited = work / f"edited{target.suffix}"
        run([mp4edit, *commands, str(target.resolve()), str(edited.resolve())], cwd=work)
        if not edited.is_file() or not edited.stat().st_size:
            raise MediaError("Bento4 did not create a restored output.")
        verify_restored_camera_atoms(mp4extract, edited, atom_files, hashes, work)
        # Bento4 rewrites an unspecified track language.
        restore_track_headers(target, edited)
        os.replace(edited, target)

    return AtomBaseline(hashes, gps_groups(metadata), "Keys:CreationDate" in metadata)


def allowed_final_atom_changes(baseline: AtomBaseline, overrides: Overrides) -> set[str]:
    allowed: set[str] = set()
    if overrides.gps is not None:
        groups = baseline.gps_groups or frozenset({KEYS_GPS_COORDINATES_TAG})
        if any(group.startswith("Keys:") for group in groups):
            allowed.add("meta")
        if any(not group.startswith("Keys:") for group in groups):
            allowed.add("udta")
    if overrides.date is not None and baseline.has_keys_creation_date:
        allowed.add("meta")
    if overrides.tagadd or overrides.tagremove or overrides.tagsreplace or overrides.tagsclear:
        allowed.update(("meta", "udta"))
    return allowed


def verify_final_atom_hashes(target: Path, baseline: AtomBaseline, allowed: set[str]) -> None:
    layout = mp4_layout(target)
    for kind, expected_hash in baseline.hashes.items():
        matches = direct_boxes(layout, kind)
        if len(matches) != 1:
            raise MediaError(f"Final output does not contain exactly one moov/{kind} box.")
        if kind not in allowed and box_hash(target, matches[0]) != expected_hash:
            raise MediaError(f"Final moov/{kind} differs without a relevant override.")


def verify_final_atoms(target: Path, baseline: AtomBaseline, overrides: Overrides) -> None:
    """Compare the atoms' bytes; `verify_files` compares their Xiaomi/Android values."""
    verify_final_atom_hashes(target, baseline, allowed_final_atom_changes(baseline, overrides))


def capture_date(metadata: dict[str, Any], kind: str) -> str | None:
    keys = IMAGE_DATE_TAGS if kind == "image" else ("QuickTime:CreateDate",)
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
        parsed = parsed.replace(
            tzinfo=dt.timezone(sign * dt.timedelta(hours=hours, minutes=minutes))
        )
    else:
        parsed = parsed.replace(tzinfo=dt.UTC)
    expected_utc = dt.datetime.strptime(expected, "%Y:%m:%d %H:%M:%S").replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC) == expected_utc


def date_values(metadata: dict[str, Any], kind: str) -> dict[str, str]:
    if kind == "image":
        return image_date_values(metadata)
    names = {"CreateDate", "TrackCreateDate", "MediaCreateDate", "CreationDate"}
    return {key: str(value) for key, value in metadata.items() if key.rsplit(":", 1)[-1] in names}


def camera_values(metadata: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in metadata.items() if key.endswith((":Make", ":Model"))}
