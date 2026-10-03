from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import media.cli as MEDIA
import media.metadata as METADATA
import media.operations as OPERATIONS


class ArchiveTests(unittest.TestCase):
    def test_gps_validation_reports_missing_coordinates(self) -> None:
        self.assertEqual(METADATA.gps_validation_errors({}), ["missing GPS coordinates"])

    def test_gps_validation_reports_empty_fields_even_with_valid_composite_coordinates(
        self,
    ) -> None:
        valid = {"Composite:GPSLatitude": 51.5, "Composite:GPSLongitude": 12.25}
        for tag in (
            "Composite:GPSLatitude",
            "Composite:GPSLongitude",
            METADATA.GPS_LATITUDE_TAG,
            METADATA.GPS_LONGITUDE_TAG,
            METADATA.GPS_LATITUDE_REF_TAG,
            METADATA.GPS_LONGITUDE_REF_TAG,
            METADATA.XMP_GPS_LATITUDE_TAG,
            METADATA.XMP_GPS_LONGITUDE_TAG,
            *METADATA.VIDEO_GPS_TAGS,
        ):
            for value in (None, "", " \t\n"):
                with self.subTest(tag=tag, value=value):
                    errors = METADATA.gps_validation_errors({**valid, tag: value})
                    self.assertIn(f"empty GPS field: {tag}", errors)

    def test_gps_validation_rejects_incomplete_pairs_even_with_valid_other_coordinates(
        self,
    ) -> None:
        for latitude_tag, longitude_tag in (
            ("Composite:GPSLatitude", "Composite:GPSLongitude"),
            (METADATA.GPS_LATITUDE_TAG, METADATA.GPS_LONGITUDE_TAG),
            (METADATA.XMP_GPS_LATITUDE_TAG, METADATA.XMP_GPS_LONGITUDE_TAG),
        ):
            for present, missing in ((latitude_tag, longitude_tag), (longitude_tag, latitude_tag)):
                with self.subTest(present=present):
                    metadata = {
                        "Composite:GPSLatitude": 51.5,
                        "Composite:GPSLongitude": 12.25,
                        present: 1,
                    }
                    metadata.pop(missing, None)
                    self.assertIn(
                        f"incomplete GPS coordinates: missing {missing}",
                        METADATA.gps_validation_errors(metadata),
                    )

    def test_gps_validation_rejects_invalid_fields_even_with_valid_composite_coordinates(
        self,
    ) -> None:
        for latitude_tag, longitude_tag in (
            ("Composite:GPSLatitude", "Composite:GPSLongitude"),
            (METADATA.GPS_LATITUDE_TAG, METADATA.GPS_LONGITUDE_TAG),
            (METADATA.XMP_GPS_LATITUDE_TAG, METADATA.XMP_GPS_LONGITUDE_TAG),
        ):
            for tag, out_of_range in ((latitude_tag, 91), (longitude_tag, 181)):
                for value in ("unknown", "nan", "inf", True, [], {}, out_of_range, -out_of_range):
                    with self.subTest(tag=tag, value=value):
                        metadata = {
                            "Composite:GPSLatitude": 51.5,
                            "Composite:GPSLongitude": 12.25,
                            latitude_tag: 51.5,
                            longitude_tag: 12.25,
                            tag: value,
                        }
                        self.assertIn(
                            f"invalid GPS coordinate: {tag}",
                            METADATA.gps_validation_errors(metadata),
                        )

    def test_gps_validation_accepts_zero_boundaries_and_exif_hemispheres(self) -> None:
        for latitude_tag, longitude_tag in (
            ("Composite:GPSLatitude", "Composite:GPSLongitude"),
            (METADATA.GPS_LATITUDE_TAG, METADATA.GPS_LONGITUDE_TAG),
            (METADATA.XMP_GPS_LATITUDE_TAG, METADATA.XMP_GPS_LONGITUDE_TAG),
        ):
            for latitude, longitude in ((0, 0), (0, 12), (51, 0), (-90, -180), (90, 180)):
                with self.subTest(
                    latitude_tag=latitude_tag, latitude=latitude, longitude=longitude
                ):
                    metadata = {
                        latitude_tag: latitude,
                        longitude_tag: longitude,
                        METADATA.GPS_LATITUDE_REF_TAG: "S",
                        METADATA.GPS_LONGITUDE_REF_TAG: "W",
                    }
                    self.assertEqual(METADATA.gps_validation_errors(metadata), [])

    def test_gps_validation_rejects_unreadable_video_coordinates(self) -> None:
        self.assertEqual(
            METADATA.gps_validation_errors({METADATA.KEYS_GPS_COORDINATES_TAG: "broken"}),
            [f"invalid GPS coordinates: {METADATA.KEYS_GPS_COORDINATES_TAG}"],
        )

    def test_gps_validation_rejects_corrupt_video_fields_alongside_valid_coordinates(self) -> None:
        for tag in METADATA.VIDEO_GPS_TAGS:
            invalid = ["broken", "<err>", True, 0, [], {}]
            if tag == METADATA.LOCATION_INFORMATION_TAG:
                invalid.extend(
                    [
                        "(none) Role=shooting Lat=51.5",
                        "(none) Role=shooting Lon=12.25",
                        "(none) Role=shooting Lat= Lon=12.25",
                        "(none) Role=shooting Lat=nan Lon=12.25",
                        "(none) Role=shooting Lat=51.5 Lon=inf",
                        "(none) Role=shooting Lat=91 Lon=12.25",
                        "(none) Role=shooting Lat=51.5 Lon=-181",
                        "(none) Role=shooting Lat=51.5 Lon=12.25 Lat=91",
                    ]
                )
            else:
                invalid.extend(
                    [
                        "51.5",
                        "51.5 broken",
                        "nan 12.25",
                        "51.5 inf",
                        "91 12.25",
                        "51.5 -181",
                        "51.5 12.25 nan",
                        "51.5 12.25 0 garbage",
                    ]
                )
            for value in invalid:
                with self.subTest(tag=tag, value=value):
                    metadata = {
                        "Composite:GPSLatitude": 51.5,
                        "Composite:GPSLongitude": 12.25,
                        METADATA.XMP_GPS_LATITUDE_TAG: 51.5,
                        METADATA.XMP_GPS_LONGITUDE_TAG: 12.25,
                        tag: value,
                    }
                    self.assertEqual(
                        METADATA.gps_validation_errors(metadata),
                        [f"invalid GPS coordinates: {tag}"],
                    )

    def test_gps_validation_accepts_exiftool_numeric_video_representations(self) -> None:
        for latitude, longitude in ((51.5, -12.25), (0, 0), (-90, -180), (90, 180)):
            for altitude in ("", " 123.45", " -12.5"):
                metadata = {
                    "Composite:GPSLatitude": latitude,
                    "Composite:GPSLongitude": longitude,
                    "ItemList:GPSCoordinates": f"{latitude} {longitude}{altitude}",
                    "Keys:GPSCoordinates": f"{latitude} {longitude}{altitude}",
                    "UserData:GPSCoordinates": f"{latitude} {longitude}{altitude}",
                    METADATA.LOCATION_INFORMATION_TAG: (
                        f"(none) Role=shooting Lat={latitude} Lon={longitude} "
                        "Alt=3.00 Body=earth Notes=keep"
                    ),
                }
                with self.subTest(latitude=latitude, longitude=longitude, altitude=altitude):
                    self.assertEqual(METADATA.gps_validation_errors(metadata), [])

    def test_validate_reports_empty_gps_without_changing_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary).resolve() / "IMG_20260509_215218.jpg"
            path.write_bytes(b"synthetic image")
            for gps in (
                {},
                {METADATA.GPS_LATITUDE_TAG: "", METADATA.GPS_LONGITUDE_TAG: ""},
                {
                    "Composite:GPSLatitude": 51.5,
                    "Composite:GPSLongitude": 12.25,
                    METADATA.XMP_GPS_LATITUDE_TAG: "",
                    METADATA.XMP_GPS_LONGITUDE_TAG: "",
                },
            ):
                with (
                    self.subTest(gps=gps),
                    mock.patch.object(OPERATIONS, "require_tool", return_value="exiftool"),
                    mock.patch.object(
                        OPERATIONS,
                        "exif_json",
                        return_value={
                            "File:FileType": "JPEG",
                            "File:MIMEType": "image/jpeg",
                            **gps,
                        },
                    ),
                    contextlib.redirect_stdout(io.StringIO()) as stdout,
                ):
                    self.assertEqual(MEDIA.command_main(["validate", str(path)]), 1)
                    self.assertIn(
                        "empty GPS field" if gps else "missing GPS coordinates", stdout.getvalue()
                    )
                    self.assertIn(f"FAILED: {path}", stdout.getvalue())
                    self.assertIn("Failed: 1 file(s)", stdout.getvalue())
                    self.assertEqual(path.read_bytes(), b"synthetic image")
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_archive_gps_rejects_non_finite_and_out_of_range_values(self) -> None:
        self.assertTrue(
            METADATA.has_valid_gps(
                {
                    "Composite:GPSLatitude": 51.5,
                    "Composite:GPSLongitude": 12.25,
                }
            )
        )
        for latitude, longitude in (
            ("nan", 12),
            (51, "inf"),
            (91, 12),
            (-91, 12),
            (51, 181),
            (51, -181),
        ):
            with self.subTest(latitude=latitude, longitude=longitude):
                self.assertFalse(
                    METADATA.has_valid_gps(
                        {
                            "Composite:GPSLatitude": latitude,
                            "Composite:GPSLongitude": longitude,
                        }
                    )
                )

    def test_filename_timestamp_allows_prefix_and_suffix(self) -> None:
        for name in (
            "VID_20260509_215218.mp4",
            "holiday-20260509_215218-edited.jpg",
            "20260509_215218_extra.webp",
        ):
            with self.subTest(name=name):
                self.assertTrue(OPERATIONS.has_filename_timestamp(Path(name)))
        for name in (
            "VID_20260230_215218.mp4",
            "VID_20260509_246000.mp4",
            "VID_20260509.mp4",
        ):
            with self.subTest(name=name):
                self.assertFalse(OPERATIONS.has_filename_timestamp(Path(name)))

    def test_validate_archive_reports_failed_files_and_summary(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            valid = directory / "VID_20260509_215218.mp4"
            missing_gps = directory / "IMG_20260509_215219.jpg"
            invalid_name = directory / "holiday.jpg"
            not_faststart = directory / "VID_20260509_215220.mov"
            for path in (valid, missing_gps, invalid_name, not_faststart):
                path.write_bytes(b"test")
            (directory / "ignored.txt").write_text("test")
            nested = directory / "nested"
            nested.mkdir()
            (nested / "IMG_20260509_215220.jpg").write_bytes(b"test")

            def metadata(path: Path) -> dict[str, str | float]:
                if path == missing_gps:
                    return {"File:FileType": "JPEG", "File:MIMEType": "image/jpeg"}
                return {
                    "File:FileType": "JPEG",
                    "File:MIMEType": "image/jpeg",
                    "Composite:GPSLatitude": 51.5,
                    "Composite:GPSLongitude": 12.25,
                }

            def layout(path: Path) -> mock.Mock:
                return mock.Mock(faststart=path != not_faststart)

            with (
                mock.patch.object(OPERATIONS, "require_tool", return_value="exiftool"),
                mock.patch.object(OPERATIONS, "exif_json", side_effect=metadata),
                mock.patch.object(OPERATIONS, "mp4_layout", side_effect=layout),
                contextlib.redirect_stdout(io.StringIO()) as stdout,
            ):
                result = OPERATIONS.validate_archive(directory)

        output = stdout.getvalue()
        self.assertEqual(result, 1)
        self.assertIn(f"OK: {valid}", output)
        self.assertIn(f"FAILED: {missing_gps}", output)
        self.assertIn(f"FAILED: {invalid_name}", output)
        self.assertIn(f"FAILED: {not_faststart}", output)
        self.assertIn("video is not faststart", output)
        self.assertIn("Scanned: 4 file(s)", output)
        self.assertIn("Failed: 3 file(s)", output)
        self.assertIn("Failed files:", output)
        self.assertNotIn("ignored.txt", output)
        self.assertNotIn("nested/IMG", output)

    def test_validate_archive_with_file_checks_only_that_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            selected = directory / "VID_20260509_215218.mp4"
            unselected = directory / "bad.jpg"
            selected.write_bytes(b"test")
            unselected.write_bytes(b"test")
            metadata = {
                "Composite:GPSLatitude": 51.5,
                "Composite:GPSLongitude": 12.25,
            }
            with (
                mock.patch.object(OPERATIONS, "require_tool", return_value="exiftool"),
                mock.patch.object(OPERATIONS, "exif_json", return_value=metadata) as exif_json,
                mock.patch.object(OPERATIONS, "mp4_layout", return_value=mock.Mock(faststart=True)),
                contextlib.redirect_stdout(io.StringIO()) as stdout,
            ):
                result = MEDIA.command_main(["validate", str(selected)])

        self.assertEqual(result, 0)
        exif_json.assert_called_once_with(selected)
        self.assertIn("Scanned: 1 file(s)", stdout.getvalue())
        self.assertIn("Failed: 0 file(s)", stdout.getvalue())
        self.assertNotIn(str(unselected), stdout.getvalue())

    def test_validate_archive_fails_when_directory_has_no_media(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            (directory / "ignored.txt").write_text("test")
            with (
                mock.patch.object(OPERATIONS, "require_tool") as require_tool,
                contextlib.redirect_stdout(io.StringIO()) as stdout,
            ):
                result = OPERATIONS.validate_archive(directory)

        self.assertEqual(result, 1)
        require_tool.assert_not_called()
        self.assertIn("No supported media files found.", stdout.getvalue())
        self.assertIn("Scanned: 0 file(s)", stdout.getvalue())
        self.assertIn("Failed: 0 file(s)", stdout.getvalue())
