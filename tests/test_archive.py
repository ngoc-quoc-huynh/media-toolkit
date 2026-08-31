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
