"""Metadata comparison reports each mismatch precisely."""

import unittest
from pathlib import Path
from unittest import mock

import media.metadata_compare as COMPARE
from media.metadata import Overrides

EXIF_GPS = {
    "GPS:GPSLatitude": 51.0,
    "GPS:GPSLatitudeRef": "N",
    "GPS:GPSLongitude": 12.0,
    "GPS:GPSLongitudeRef": "E",
}
NO_CHANGES = Overrides()


class GpsComparisonTests(unittest.TestCase):
    def test_gps_must_be_absent_when_not_expected(self) -> None:
        self.assertEqual(COMPARE._compare_gps_coordinates(None, None), [])
        self.assertEqual(
            COMPARE._compare_gps_coordinates(None, (51.0, 12.0)),
            ["Unexpected GPS coordinates: (51.0, 12.0)"],
        )

    def test_gps_must_match_when_expected(self) -> None:
        self.assertEqual(COMPARE._compare_gps_coordinates((51.0, 12.0), (51.0, 12.0)), [])
        for actual in (None, (51.0, 12.1)):
            with self.subTest(actual=actual):
                self.assertEqual(
                    COMPARE._compare_gps_coordinates((51.0, 12.0), actual),
                    [f"GPS differs: expected (51.0, 12.0), got {actual}"],
                )

    def test_every_image_gps_representation_must_match(self) -> None:
        target = EXIF_GPS | {"XMP-exif:GPSLatitude": 51.0, "XMP-exif:GPSLongitude": 12.5}
        self.assertEqual(
            COMPARE._compare_image_gps_values(target, (51.0, 12.0)),
            ["XMP-exif GPS differs: expected (51.0, 12.0), got (51.0, 12.5)"],
        )

    def test_gps_representations_must_not_change(self) -> None:
        self.assertEqual(
            COMPARE.compare_gps_metadata(EXIF_GPS, EXIF_GPS, "image", NO_CHANGES, (51.0, 12.0)), []
        )
        target = EXIF_GPS | {"XMP-exif:GPSLatitude": 51.0, "XMP-exif:GPSLongitude": 12.0}
        self.assertEqual(
            COMPARE.compare_gps_metadata(EXIF_GPS, target, "image", NO_CHANGES, (51.0, 12.0)),
            ["GPS representations differ: expected ['EXIF'], got ['EXIF', 'XMP-exif']"],
        )


class DateComparisonTests(unittest.TestCase):
    def test_unchanged_dates_must_be_preserved(self) -> None:
        source = {"ExifIFD:DateTimeOriginal": "2026:08:19 14:05:00"}
        self.assertEqual(
            COMPARE.compare_capture_date_metadata(source, source, "image", NO_CHANGES), []
        )
        target = {"ExifIFD:DateTimeOriginal": "2026:08:19 14:06:00"}
        self.assertEqual(
            COMPARE.compare_capture_date_metadata(source, target, "image", NO_CHANGES),
            [
                "Capture dates differ: expected {'ExifIFD:DateTimeOriginal': '2026:08:19 14:05:00'}, "
                "got {'ExifIFD:DateTimeOriginal': '2026:08:19 14:06:00'}"
            ],
        )

    def test_requested_image_date_must_be_written_everywhere(self) -> None:
        overrides = Overrides(date="2026-08-19 14:05")
        source = {
            "ExifIFD:DateTimeOriginal": "2020:01:01 00:00:00",
            "ExifIFD:CreateDate": "2020:01:01 00:00:00",
        }
        written = {
            "ExifIFD:DateTimeOriginal": "2026:08:19 14:05:00",
            "ExifIFD:CreateDate": "2026:08:19 14:05:00",
        }
        self.assertEqual(
            COMPARE.compare_capture_date_metadata(source, written, "image", overrides), []
        )
        errors = COMPARE.compare_capture_date_metadata(
            source,
            {"ExifIFD:DateTimeOriginal": "2026:08:19 14:05:00", "ExifIFD:CreateDate": "2020:01:01"},
            "image",
            overrides,
        )
        self.assertEqual(errors, ["Image date differs in ExifIFD:CreateDate: 2020:01:01"])

    def test_requested_image_date_keeps_the_same_representations(self) -> None:
        overrides = Overrides(date="2026-08-19 14:05")
        source = {"ExifIFD:DateTimeOriginal": "2020:01:01 00:00:00"}
        target = {
            "ExifIFD:DateTimeOriginal": "2026:08:19 14:05:00",
            "XMP-xmp:CreateDate": "2026:08:19 14:05:00",
        }
        errors = COMPARE.compare_capture_date_metadata(source, target, "image", overrides)
        self.assertEqual(
            errors,
            [
                "Image date representations differ: expected ['ExifIFD:DateTimeOriginal'], "
                "got ['ExifIFD:DateTimeOriginal', 'XMP-xmp:CreateDate']"
            ],
        )

    def test_requested_capture_date_must_be_the_primary_date(self) -> None:
        overrides = Overrides(date="2026-08-19 14:05")
        errors = COMPARE.compare_capture_date_metadata(
            {}, {"ExifIFD:DateTimeOriginal": "2020:01:01 00:00:00"}, "image", overrides
        )
        self.assertEqual(
            errors,
            [
                "Capture date differs: expected 2026:08:19 14:05:00, got 2020:01:01 00:00:00",
                "Image date representations differ: expected "
                "['ExifIFD:CreateDate', 'ExifIFD:DateTimeOriginal'], got ['ExifIFD:DateTimeOriginal']",
                "Image date differs in ExifIFD:DateTimeOriginal: 2020:01:01 00:00:00",
            ],
        )


class OtherMetadataComparisonTests(unittest.TestCase):
    def test_tags_must_match_the_requested_changes(self) -> None:
        source = {"XMP-digiKam:TagsList": ["a"]}
        add_b = Overrides(tagadd=["b"])
        self.assertEqual(
            COMPARE.compare_tag_metadata(source, {"XMP-digiKam:TagsList": ["a", "b"]}, add_b), []
        )
        self.assertEqual(
            COMPARE.compare_tag_metadata(source, source, add_b),
            ["Tags differ: expected ['a', 'b'], got ['a']"],
        )

    def test_camera_make_and_model_must_be_preserved(self) -> None:
        source = {"IFD0:Make": "Xiaomi", "IFD0:Model": "13"}
        self.assertEqual(COMPARE.compare_camera_metadata(source, source), [])
        self.assertEqual(
            COMPARE.compare_camera_metadata(source, {"IFD0:Make": "Xiaomi"}),
            [
                "Camera metadata differs: expected {'IFD0:Make': 'Xiaomi', 'IFD0:Model': '13'}, "
                "got {'IFD0:Make': 'Xiaomi'}"
            ],
        )

    def test_preview_image_presence_must_be_preserved(self) -> None:
        source = {"UserData:PreviewImage": "(Binary data)"}
        self.assertEqual(COMPARE.compare_preview_metadata(source, source), [])
        self.assertEqual(
            COMPARE.compare_preview_metadata(source, {}),
            ["PreviewImage presence differs: expected True, got False"],
        )

    def test_xiaomi_values_must_be_preserved(self) -> None:
        values = {
            Path("s.mp4"): {"Keys:XiaomiModel": "A"},
            Path("t.mp4"): {"Keys:XiaomiModel": "B"},
            Path("missing.mp4"): {},
        }
        with mock.patch.object(
            COMPARE, "xiaomi_metadata_values", side_effect=lambda path, _: values[path]
        ):
            self.assertEqual(
                COMPARE.compare_xiaomi_metadata(Path("s.mp4"), Path("s.mp4"), {}, {}), []
            )
            for target in ("t.mp4", "missing.mp4"):
                self.assertEqual(
                    COMPARE.compare_xiaomi_metadata(Path("s.mp4"), Path(target), {}, {}),
                    ["Xiaomi/Android metadata differs"],
                )


if __name__ == "__main__":
    unittest.main()
