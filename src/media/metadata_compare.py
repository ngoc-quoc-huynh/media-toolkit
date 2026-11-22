"""GPS, date, tag, camera, preview, and Xiaomi metadata comparison."""

import math
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .metadata import (
    Overrides,
    apply_tag_changes,
    camera_values,
    capture_date,
    current_tags,
    date_values,
    exif_capture_date,
    expected_gps_representations,
    gps_representations,
    gps_value,
    image_date_values,
    image_gps_values,
    is_expected_capture_date,
    parse_gps,
    xiaomi_metadata_values,
)


def expected_gps_value(
    source_meta: dict[str, Any], overrides: Overrides
) -> tuple[float, float] | None:
    if overrides.gps is not None:
        latitude, longitude = parse_gps(overrides.gps)
        return float(latitude), float(longitude)
    return gps_value(source_meta)


def _compare_gps_coordinates(
    expected_gps: tuple[float, float] | None,
    actual_gps: tuple[float, float] | None,
) -> list[str]:
    if expected_gps is None:
        if actual_gps is not None:
            return [f"Unexpected GPS coordinates: {actual_gps}"]
        return []
    if actual_gps is None or any(
        not math.isclose(left, right, abs_tol=1e-7)
        for left, right in zip(expected_gps, actual_gps, strict=True)
    ):
        return [f"GPS differs: expected {expected_gps}, got {actual_gps}"]
    return []


def _compare_image_gps_values(
    target_meta: dict[str, Any], expected_gps: tuple[float, float]
) -> list[str]:
    errors: list[str] = []
    for representation, value in image_gps_values(target_meta).items():
        if any(
            not math.isclose(left, right, abs_tol=1e-7)
            for left, right in zip(expected_gps, value, strict=True)
        ):
            errors.append(f"{representation} GPS differs: expected {expected_gps}, got {value}")
    return errors


def compare_gps_metadata(
    source_meta: dict[str, Any],
    target_meta: dict[str, Any],
    kind: str,
    overrides: Overrides,
    expected_gps: tuple[float, float] | None,
) -> list[str]:
    actual_gps = gps_value(target_meta)
    errors = _compare_gps_coordinates(expected_gps, actual_gps)
    expected_representations = expected_gps_representations(source_meta, kind, overrides)
    actual_representations = gps_representations(target_meta, kind)
    if actual_representations != expected_representations:
        errors.append(
            "GPS representations differ: "
            f"expected {sorted(expected_representations)}, "
            f"got {sorted(actual_representations)}"
        )
    if kind == "image" and expected_gps is not None:
        errors.extend(_compare_image_gps_values(target_meta, expected_gps))
    return errors


def compare_tag_metadata(
    source_meta: dict[str, Any], target_meta: dict[str, Any], overrides: Overrides
) -> list[str]:
    expected_tags = apply_tag_changes(current_tags(source_meta), overrides)
    actual_tags = current_tags(target_meta)
    if actual_tags != expected_tags:
        return [f"Tags differ: expected {expected_tags}, got {actual_tags}"]
    return []


def _compare_image_date_metadata(
    source_meta: dict[str, Any],
    target_meta: dict[str, Any],
    expected_date: str,
) -> list[str]:
    expected_date_tags = frozenset(image_date_values(source_meta)) or frozenset(
        {
            "ExifIFD:DateTimeOriginal",
            "ExifIFD:CreateDate",
        }
    )
    actual_dates = image_date_values(target_meta)
    errors: list[str] = []
    if frozenset(actual_dates) != expected_date_tags:
        errors.append(
            "Image date representations differ: "
            f"expected {sorted(expected_date_tags)}, got {sorted(actual_dates)}"
        )
    for tag, value in actual_dates.items():
        if not value.startswith(expected_date):
            errors.append(f"Image date differs in {tag}: {value}")
    return errors


def _compare_video_date_metadata(
    source_meta: dict[str, Any],
    target_meta: dict[str, Any],
    kind: str,
    date: str,
) -> list[str]:
    actual_dates = date_values(target_meta, kind)
    required_names = {"CreateDate", "TrackCreateDate", "MediaCreateDate"}
    if any(key.endswith(":CreationDate") for key in source_meta):
        required_names.add("CreationDate")
    errors: list[str] = []
    for name in sorted(required_names):
        values = [value for key, value in actual_dates.items() if key.rsplit(":", 1)[-1] == name]
        if not values:
            errors.append(f"Video date representation is missing: {name}")
        for value in values:
            if not is_expected_capture_date(value, date, kind):
                errors.append(f"Video date differs in {name}: {value}")
    return errors


def remap_track_keys(values: dict[str, str], track_map: Mapping[int, int]) -> dict[str, str]:
    """Rename ExifTool TrackN keys to output track numbers; drop tracks absent from the map."""
    remapped: dict[str, str] = {}
    for key, value in values.items():
        match = re.fullmatch(r"Track(\d+):(.+)", key)
        if match is None:
            remapped[key] = value
        elif (target := track_map.get(int(match.group(1)))) is not None:
            remapped[f"Track{target}:{match.group(2)}"] = value
    return remapped


def compare_capture_date_metadata(
    source_meta: dict[str, Any],
    target_meta: dict[str, Any],
    kind: str,
    overrides: Overrides,
    track_map: Mapping[int, int] | None = None,
) -> list[str]:
    actual_date = capture_date(target_meta, kind)
    if overrides.date is None:
        expected_dates = date_values(source_meta, kind)
        if track_map is not None:
            expected_dates = remap_track_keys(expected_dates, track_map)
        actual_dates = date_values(target_meta, kind)
        if actual_dates != expected_dates:
            return [f"Capture dates differ: expected {expected_dates}, got {actual_dates}"]
        return []

    expected_date = exif_capture_date(overrides.date)
    errors: list[str] = []
    if not is_expected_capture_date(actual_date, overrides.date, kind):
        errors.append(f"Capture date differs: expected {expected_date}, got {actual_date}")
    if kind == "image":
        errors.extend(_compare_image_date_metadata(source_meta, target_meta, expected_date))
    else:
        errors.extend(_compare_video_date_metadata(source_meta, target_meta, kind, overrides.date))
    return errors


def compare_camera_metadata(source_meta: dict[str, Any], target_meta: dict[str, Any]) -> list[str]:
    source_camera, target_camera = camera_values(source_meta), camera_values(target_meta)
    if target_camera != source_camera:
        return [f"Camera metadata differs: expected {source_camera}, got {target_camera}"]
    return []


def compare_preview_metadata(source_meta: dict[str, Any], target_meta: dict[str, Any]) -> list[str]:
    source_preview = "UserData:PreviewImage" in source_meta
    target_preview = "UserData:PreviewImage" in target_meta
    if target_preview != source_preview:
        return [f"PreviewImage presence differs: expected {source_preview}, got {target_preview}"]
    return []


def compare_xiaomi_metadata(
    source: Path,
    target: Path,
    source_meta: dict[str, Any],
    target_meta: dict[str, Any],
) -> list[str]:
    source_xiaomi = xiaomi_metadata_values(source, source_meta)
    target_xiaomi = xiaomi_metadata_values(target, target_meta)
    if target_xiaomi != source_xiaomi:
        return ["Xiaomi/Android metadata differs"]
    return []
