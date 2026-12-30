import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import media.cli as MEDIA
import media.core as CORE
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
                    self.assertEqual(
                        MEDIA.command_main(["validate", str(path), "--no-move-failed"]), 1
                    )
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

    def test_validate_accepts_arbitrary_names_without_moving_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            for name in (
                "holiday.jpg",
                "holiday.mp4",
                "IMG_20260230_215218.jpg",
                "VID_20260509_246000.mp4",
            ):
                path = directory / name
                path.write_bytes(b"synthetic media")
                with (
                    self.subTest(name=name),
                    mock.patch.object(OPERATIONS, "require_tool", return_value="exiftool"),
                    mock.patch.object(
                        OPERATIONS,
                        "exif_json",
                        return_value={
                            "File:FileType": "JPEG",
                            "File:MIMEType": "image/jpeg",
                            "Composite:GPSLatitude": 51.5,
                            "Composite:GPSLongitude": 12.25,
                        },
                    ),
                    mock.patch.object(
                        OPERATIONS, "mp4_layout", return_value=mock.Mock(faststart=True)
                    ),
                    contextlib.redirect_stdout(io.StringIO()) as stdout,
                ):
                    self.assertEqual(MEDIA.command_main(["validate", str(path)]), 0)
                    self.assertIn(f"OK: {path}", stdout.getvalue())
                    self.assertIn("Failed: 0 file(s)", stdout.getvalue())
                    self.assertEqual(path.read_bytes(), b"synthetic media")
            self.assertFalse((directory / "failed").exists())

    def test_validate_archive_reports_failed_files_and_summary(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            valid = directory / "VID_20260509_215218.mp4"
            missing_gps = directory / "missing-gps.jpg"
            arbitrary_name = directory / "holiday.jpg"
            not_faststart = directory / "VID_20260509_215220.mov"
            for path in (valid, missing_gps, arbitrary_name, not_faststart):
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
                mock.patch.object(OPERATIONS, "exif_json_many", return_value={}),
                mock.patch.object(OPERATIONS, "exif_json", side_effect=metadata),
                mock.patch.object(OPERATIONS, "mp4_layout", side_effect=layout),
                contextlib.redirect_stdout(io.StringIO()) as stdout,
            ):
                result = OPERATIONS.validate_archive(directory)

        output = stdout.getvalue()
        self.assertEqual(result, 1)
        self.assertIn(f"OK: {valid}", output)
        self.assertIn(f"FAILED: {missing_gps}", output)
        self.assertIn(f"OK: {arbitrary_name}", output)
        self.assertIn(f"FAILED: {not_faststart}", output)
        self.assertIn("video is not faststart", output)
        self.assertIn("Scanned: 4 file(s)", output)
        self.assertIn("Failed: 2 file(s)", output)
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
        self.assertFalse((directory / "failed").exists())


class ArchiveMoveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = self.directory / "IMG_20260509_215218.jpg"
        self.source.write_bytes(b"synthetic image contents and metadata")
        self.destination = self.directory / "failed"
        self.output = self.destination / self.source.name
        self.enterContext(mock.patch.object(OPERATIONS, "require_tool", return_value="exiftool"))
        self.enterContext(mock.patch.object(OPERATIONS, "exif_json_many", return_value={}))
        self.errors = self.enterContext(
            mock.patch.object(OPERATIONS, "archive_file_errors", return_value=["missing GPS"])
        )
        self.stdout = self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def second_source(self) -> Path:
        second = self.directory / "VID_20260509_215219.mp4"
        second.write_bytes(b"synthetic video contents and metadata")
        return second

    def test_default_move_checks_all_files_first_and_preserves_identity_and_timestamps(
        self,
    ) -> None:
        second = self.second_source()
        valid = self.directory / "IMG_20260509_215220.jpg"
        valid.write_bytes(b"valid image")
        originals = {}
        for path in (self.source, second):
            os.utime(path, ns=(1_700_000_000_000_000_000, 1_700_000_001_000_000_000))
            originals[path] = path.stat()

        def errors(path: Path, _metadata: object) -> list[str]:
            self.assertTrue(all(item.exists() for item in (self.source, second, valid)))
            self.assertFalse(self.destination.exists())
            return [] if path == valid else ["missing GPS"]

        self.errors.side_effect = errors
        self.assertEqual(MEDIA.main(["validate", str(self.directory)]), 1)
        for path, before in originals.items():
            output = self.destination / path.name
            self.assertFalse(path.exists())
            after = output.stat()
            self.assertEqual(
                (after.st_dev, after.st_ino, after.st_size, after.st_atime_ns, after.st_mtime_ns),
                (
                    before.st_dev,
                    before.st_ino,
                    before.st_size,
                    before.st_atime_ns,
                    before.st_mtime_ns,
                ),
            )
            self.assertIn(f"Moved: {path} -> {output}", self.stdout.getvalue())
        self.assertEqual(self.output.read_bytes(), b"synthetic image contents and metadata")
        self.assertEqual(
            (self.destination / second.name).read_bytes(), b"synthetic video contents and metadata"
        )
        self.assertEqual(valid.read_bytes(), b"valid image")
        self.assertIn("Scanned: 3 file(s)", self.stdout.getvalue())
        self.assertIn("Failed: 2 file(s)", self.stdout.getvalue())

    def test_single_file_moves_only_that_file(self) -> None:
        second = self.second_source()
        self.assertEqual(MEDIA.main(["validate", str(self.source)]), 1)
        self.errors.assert_called_once_with(self.source, None)
        self.assertTrue(second.exists())
        self.assertFalse(self.source.exists())
        self.assertTrue(self.output.exists())

    def test_default_path_scans_current_directory(self) -> None:
        with contextlib.chdir(self.directory):
            self.assertEqual(MEDIA.main(["validate"]), 1)
        self.assertTrue(self.output.exists())

    def test_opt_out_leaves_files_in_place_without_preparing_moves(self) -> None:
        with mock.patch.object(OPERATIONS, "file_identity") as identity:
            self.assertEqual(MEDIA.main(["validate", str(self.source), "--no-move-failed"]), 1)
            self.assertEqual(OPERATIONS.validate_archive(self.directory, move_failed=False), 1)
        identity.assert_not_called()
        self.assertTrue(self.source.exists())
        self.assertFalse(self.destination.exists())
        self.assertNotIn("Moved:", self.stdout.getvalue())

    def test_valid_files_do_not_create_failed_directory(self) -> None:
        self.errors.return_value = []
        self.assertEqual(OPERATIONS.validate_archive(self.directory), 0)
        self.assertTrue(self.source.exists())
        self.assertFalse(self.destination.exists())

    def test_scan_is_nonrecursive_skips_symlinks_and_can_be_repeated(self) -> None:
        nested = self.directory / "nested"
        nested.mkdir()
        nested_image = nested / "bad.jpg"
        nested_image.write_bytes(b"nested image")
        alias = self.directory / "alias.jpg"
        alias.symlink_to(nested_image)
        self.assertEqual(OPERATIONS.validate_archive(self.directory), 1)
        self.errors.assert_called_once_with(self.source, None)
        self.assertEqual(OPERATIONS.validate_archive(self.directory), 1)
        self.errors.assert_called_once_with(self.source, None)
        self.assertTrue(alias.is_symlink())
        self.assertEqual(nested_image.read_bytes(), b"nested image")
        self.assertTrue(self.output.exists())
        self.assertFalse((self.destination / "failed").exists())

    def test_existing_failed_directory_is_reused_without_touching_other_files(self) -> None:
        self.destination.mkdir()
        existing = self.destination / "other.jpg"
        existing.write_bytes(b"existing failure")
        self.assertEqual(OPERATIONS.validate_archive(self.directory), 1)
        self.assertEqual(existing.read_bytes(), b"existing failure")
        self.assertTrue(self.output.exists())

    def test_failed_directory_and_single_file_inputs_never_create_nested_failed(self) -> None:
        self.destination.mkdir()
        self.source.rename(self.output)
        for target in (self.destination, self.output):
            with self.subTest(target=target):
                self.assertEqual(MEDIA.main(["validate", str(target)]), 1)
                self.assertTrue(self.output.exists())
                self.assertFalse((self.destination / "failed").exists())
        with contextlib.chdir(self.destination):
            self.assertEqual(MEDIA.main(["validate"]), 1)
        self.assertFalse((self.destination / "failed").exists())
        self.assertNotIn("Moved:", self.stdout.getvalue())

    def test_explicit_symlink_file_and_directory_inputs_are_rejected(self) -> None:
        for target in (self.source, self.directory):
            with self.subTest(target=target):
                alias = self.directory / "alias"
                alias.symlink_to(target)
                for move_failed in (False, True):
                    with self.assertRaisesRegex(CORE.MediaError, "symbolic-link target"):
                        OPERATIONS.validate_archive(alias, move_failed=move_failed)
                alias.unlink()
        self.errors.assert_not_called()
        self.assertTrue(self.source.exists())
        self.assertFalse(self.destination.exists())

    def test_failed_destination_must_be_a_real_directory(self) -> None:
        outside = self.directory / "outside"
        outside.mkdir()
        for kind in ("file", "symlink", "dangling symlink"):
            with self.subTest(kind=kind):
                if kind == "file":
                    self.destination.write_bytes(b"keep")
                else:
                    self.destination.symlink_to(
                        outside if kind == "symlink" else outside / "missing"
                    )
                with self.assertRaises(CORE.MediaError):
                    OPERATIONS.validate_archive(self.directory)
                self.assertTrue(self.source.exists())
                self.assertEqual(list(outside.iterdir()), [])
                self.destination.unlink()

    def test_destination_collisions_abort_the_entire_batch(self) -> None:
        second = self.second_source()
        self.destination.mkdir()
        collision = self.destination / second.name
        for kind in ("file", "directory", "symlink", "hardlink"):
            with self.subTest(kind=kind):
                if kind == "file":
                    collision.write_bytes(b"existing")
                elif kind == "directory":
                    collision.mkdir()
                elif kind == "symlink":
                    collision.symlink_to(self.directory / "missing")
                else:
                    os.link(second, collision)
                with self.assertRaisesRegex(CORE.MediaError, "destination already exists"):
                    OPERATIONS.validate_archive(self.directory)
                self.assertTrue(self.source.exists())
                self.assertTrue(second.exists())
                self.assertFalse(self.output.exists())
                if kind == "file":
                    self.assertEqual(collision.read_bytes(), b"existing")
                if kind == "directory":
                    collision.rmdir()
                else:
                    collision.unlink()
        self.assertNotIn("Moved:", self.stdout.getvalue())

    def test_source_changes_during_validation_abort_before_moving_anything(self) -> None:
        second = self.second_source()

        def errors(path: Path, _metadata: object) -> list[str]:
            if path == second:
                self.source.write_bytes(b"changed during validation")
            return ["missing GPS"]

        self.errors.side_effect = errors
        with self.assertRaisesRegex(CORE.MediaError, "File changed"):
            OPERATIONS.validate_archive(self.directory)
        self.assertFalse(self.destination.exists())
        self.assertEqual(self.source.read_bytes(), b"changed during validation")
        self.assertTrue(second.exists())

    def test_source_replaced_with_symlink_is_not_moved(self) -> None:
        target = self.directory / "unrelated.txt"
        target.write_bytes(b"keep")

        def errors(_path: Path, _metadata: object) -> list[str]:
            self.source.unlink()
            self.source.symlink_to(target)
            return ["missing GPS"]

        self.errors.side_effect = errors
        with self.assertRaisesRegex(CORE.MediaError, "File changed"):
            OPERATIONS.validate_archive(self.directory)
        self.assertTrue(self.source.is_symlink())
        self.assertEqual(target.read_bytes(), b"keep")
        self.assertFalse(self.destination.exists())

    def test_unavailable_hard_links_preserve_sources_and_validation_summary(self) -> None:
        with (
            mock.patch.object(OPERATIONS.os, "link", side_effect=OSError("unsupported")),
            self.assertRaisesRegex(CORE.MediaError, "hard-link support"),
        ):
            OPERATIONS.validate_archive(self.directory)
        self.assertTrue(self.source.exists())
        self.assertFalse(self.output.exists())
        self.assertIn("Failed: 1 file(s)", self.stdout.getvalue())
        self.assertNotIn("Moved:", self.stdout.getvalue())

    def test_racing_destination_is_not_overwritten(self) -> None:
        link = os.link

        def race(source, output, **kwargs):
            self.output.write_bytes(b"arrived later")
            link(source, output, **kwargs)

        with (
            mock.patch.object(OPERATIONS.os, "link", side_effect=race),
            self.assertRaises(CORE.MediaError),
        ):
            OPERATIONS.validate_archive(self.directory)
        self.assertTrue(self.source.exists())
        self.assertEqual(self.output.read_bytes(), b"arrived later")

    def test_directory_symlink_appearing_during_creation_is_rejected(self) -> None:
        outside = self.directory / "outside"
        outside.mkdir()
        mkdir = Path.mkdir

        def race(path: Path, *args, **kwargs):
            if path == self.destination:
                path.symlink_to(outside)
            else:
                mkdir(path, *args, **kwargs)

        with (
            mock.patch.object(Path, "mkdir", autospec=True, side_effect=race),
            self.assertRaises(CORE.MediaError),
        ):
            OPERATIONS.validate_archive(self.directory)
        self.assertTrue(self.source.exists())
        self.assertEqual(list(outside.iterdir()), [])

    def test_source_change_after_first_link_rolls_back_without_deleting_changed_file(self) -> None:
        second = self.second_source()
        link = os.link

        def change_second(source, output, **kwargs):
            link(source, output, **kwargs)
            if source == self.source:
                second.write_bytes(b"changed after preflight")

        with (
            mock.patch.object(OPERATIONS.os, "link", side_effect=change_second),
            self.assertRaisesRegex(CORE.MediaError, "File changed"),
        ):
            OPERATIONS.validate_archive(self.directory)
        self.assertTrue(self.source.exists())
        self.assertEqual(second.read_bytes(), b"changed after preflight")
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_second_link_failure_removes_earlier_destination_links(self) -> None:
        second = self.second_source()
        link = os.link

        def fail_second(source, output, **kwargs):
            if source == second:
                raise OSError("second link failed")
            link(source, output, **kwargs)

        with (
            mock.patch.object(OPERATIONS.os, "link", side_effect=fail_second),
            self.assertRaisesRegex(CORE.MediaError, "second link failed"),
        ):
            OPERATIONS.validate_archive(self.directory)
        self.assertTrue(self.source.exists())
        self.assertTrue(second.exists())
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_unlink_failure_restores_completed_moves(self) -> None:
        second = self.second_source()
        unlink = Path.unlink

        def fail_second(path: Path, *args, **kwargs):
            if path == second:
                raise OSError("second unlink failed")
            unlink(path, *args, **kwargs)

        with (
            mock.patch.object(Path, "unlink", autospec=True, side_effect=fail_second),
            self.assertRaisesRegex(CORE.MediaError, "second unlink failed"),
        ):
            OPERATIONS.validate_archive(self.directory)
        self.assertEqual(self.source.read_bytes(), b"synthetic image contents and metadata")
        self.assertEqual(second.read_bytes(), b"synthetic video contents and metadata")
        self.assertEqual(list(self.destination.iterdir()), [])
        self.assertNotIn("Moved:", self.stdout.getvalue())

    def test_incomplete_rollback_retains_and_reports_recoverable_output(self) -> None:
        second = self.second_source()
        unlink = Path.unlink
        link = os.link

        def fail_second(path: Path, *args, **kwargs):
            if path == second:
                raise OSError("second unlink failed")
            unlink(path, *args, **kwargs)

        def fail_restore(source, output, **kwargs):
            if output == self.source:
                raise OSError("restore failed")
            link(source, output, **kwargs)

        with (
            mock.patch.object(Path, "unlink", autospec=True, side_effect=fail_second),
            mock.patch.object(OPERATIONS.os, "link", side_effect=fail_restore),
            self.assertRaisesRegex(CORE.MediaError, "Rollback incomplete") as raised,
        ):
            OPERATIONS.validate_archive(self.directory)
        self.assertIn(str(self.output), str(raised.exception))
        self.assertEqual(self.output.read_bytes(), b"synthetic image contents and metadata")
        self.assertTrue(second.exists())
        self.assertFalse(self.source.exists())

    def test_racing_directory_symlink_cannot_redirect_links_or_rollback(self) -> None:
        second = self.second_source()
        outside = self.directory / "outside"
        outside.mkdir()
        retired = self.directory / "retired"
        link = os.link

        def race(source, output, **kwargs):
            if source == self.source:
                self.destination.rename(retired)
                self.destination.symlink_to(outside)
            link(source, output, **kwargs)

        with (
            mock.patch.object(OPERATIONS.os, "link", side_effect=race),
            self.assertRaisesRegex(CORE.MediaError, "Destination directory changed"),
        ):
            OPERATIONS.validate_archive(self.directory)
        self.assertTrue(self.source.exists())
        self.assertTrue(second.exists())
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(list(retired.iterdir()), [])

    def test_movement_errors_use_cli_failure_exit_code(self) -> None:
        self.destination.write_bytes(b"keep")
        with (
            mock.patch.object(OPERATIONS.sys, "argv", ["media", "validate", str(self.directory)]),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(MEDIA.entrypoint(), 1)
        self.assertIn("not a directory", stderr.getvalue())
        self.assertIn("Failed: 1 file(s)", self.stdout.getvalue())
        self.assertTrue(self.source.exists())

    def test_help_documents_default_move_exception_and_opt_out(self) -> None:
        with (
            contextlib.redirect_stdout(io.StringIO()) as stdout,
            self.assertRaisesRegex(SystemExit, "0"),
        ):
            MEDIA.main(["validate", "--help"])
        self.assertIn("--no-move-failed", stdout.getvalue())
        self.assertIn("failed/", stdout.getvalue())
        self.assertIn("named failed", " ".join(stdout.getvalue().split()))
