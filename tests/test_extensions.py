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


class ExtensionFixTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()
        self.source = self.directory / "IMG_20260831_120000.jpg"
        self.source.write_bytes(b"synthetic image contents and metadata")
        self.output = self.source.with_suffix(".webp")
        metadata = mock.patch.object(
            OPERATIONS,
            "exif_json",
            return_value={"File:FileType": "WEBP", "File:MIMEType": "image/webp"},
        )
        self.metadata = metadata.start()
        self.addCleanup(metadata.stop)
        # The synthetic contents are not real images; only the patched reader above knows them.
        self.enterContext(mock.patch.object(OPERATIONS, "exif_json_many", return_value={}))
        tool = mock.patch.object(OPERATIONS, "require_tool", return_value="exiftool")
        tool.start()
        self.addCleanup(tool.stop)
        self.stdout = io.StringIO()
        redirect = contextlib.redirect_stdout(self.stdout)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def test_validation_reports_mismatch_alongside_missing_gps(self) -> None:
        self.assertEqual(MEDIA.main(["validate", str(self.source), "--no-move-failed"]), 1)
        self.assertIn("expected .webp, found .jpg", self.stdout.getvalue())
        self.assertIn("missing GPS coordinates", self.stdout.getvalue())
        self.metadata.assert_called_once_with(self.source)

    def test_supported_formats_and_aliases(self) -> None:
        for file_type, mime_type, suffix, expected in (
            ("JPEG", "image/jpeg", ".jpg", ".jpg"),
            ("JPEG", "image/jpeg", ".JPEG", ".jpeg"),
            ("JPEG", "image/jpeg", ".webp", ".jpg"),
            ("PNG", "image/png", ".jpg", ".png"),
            ("APNG", "image/apng", ".jpg", ".png"),
            ("WEBP", "image/webp", ".jpg", ".webp"),
            ("WEBP (lossless)", "image/webp", ".jpg", ".webp"),
            ("Extended WEBP", "image/webp", ".jpg", ".webp"),
            ("Extended WEBP (lossless)", "image/webp", ".jpg", ".webp"),
            ("HEIC", "image/heic", ".jpg", ".heic"),
        ):
            with self.subTest(file_type=file_type, suffix=suffix):
                self.assertEqual(
                    OPERATIONS.image_extension(
                        Path("image" + suffix),
                        {"File:FileType": file_type, "File:MIMEType": mime_type},
                    ),
                    expected,
                )

    def test_fix_preserves_bytes_identity_and_mtime_without_gps(self) -> None:
        before = self.source.read_bytes()
        identity = OPERATIONS.file_identity(self.source)
        self.assertEqual(MEDIA.main(["fix", str(self.source)]), 0)
        self.assertFalse(self.source.exists())
        self.assertEqual(self.output.read_bytes(), before)
        self.assertEqual(OPERATIONS.file_identity(self.output), identity)
        self.assertIn("Fixed: 1 file(s)", self.stdout.getvalue())
        MEDIA.main(["fix", str(self.output)])
        self.assertIn("Fixed: 0 file(s); unchanged: 1 file(s)", self.stdout.getvalue())

    def test_dry_run_keeps_source_and_creates_nothing(self) -> None:
        self.assertEqual(MEDIA.main(["fix", str(self.source), "--dry-run"]), 0)
        self.assertTrue(self.source.exists())
        self.assertFalse(self.output.exists())
        self.assertIn("Would rename:", self.stdout.getvalue())

    def test_valid_uppercase_jpeg_alias_is_not_renamed(self) -> None:
        source = self.source.with_suffix(".JPEG")
        self.source.rename(source)
        self.metadata.return_value = {"File:FileType": "JPEG", "File:MIMEType": "image/jpeg"}
        OPERATIONS.fix_extensions(source)
        self.assertEqual(list(self.directory.iterdir()), [source])

    def test_unknown_missing_or_conflicting_formats_fail_closed(self) -> None:
        for metadata in (
            {},
            {"File:FileType": "WEBP"},
            {"File:FileType": "WEBP", "File:MIMEType": "image/jpeg"},
            {"File:FileType": "GIF", "File:MIMEType": "image/gif"},
            {"File:FileType": "MP4", "File:MIMEType": "video/mp4"},
            {"File:FileType": [], "File:MIMEType": "image/webp"},
        ):
            with self.subTest(metadata=metadata):
                self.metadata.return_value = metadata
                with self.assertRaises(CORE.MediaError):
                    OPERATIONS.fix_extensions(self.source)
                self.assertEqual(MEDIA.main(["validate", str(self.source), "--no-move-failed"]), 1)
                self.assertEqual(list(self.directory.iterdir()), [self.source])

    def test_preflight_rejects_existing_destinations_including_aliases(self) -> None:
        for kind in ("file", "directory", "symlink", "hardlink"):
            with self.subTest(kind=kind):
                if kind == "file":
                    self.output.write_bytes(b"existing")
                elif kind == "directory":
                    self.output.mkdir()
                elif kind == "symlink":
                    self.output.symlink_to(self.directory / "missing")
                else:
                    os.link(self.source, self.output)
                with self.assertRaisesRegex(CORE.MediaError, "already exists or collides"):
                    OPERATIONS.fix_extensions(self.directory)
                self.assertTrue(self.source.exists())
                if kind == "file":
                    self.assertEqual(self.output.read_bytes(), b"existing")
                if kind == "directory":
                    self.output.rmdir()
                else:
                    self.output.unlink()

    def test_preflight_rejects_two_sources_with_same_destination(self) -> None:
        second = self.source.with_suffix(".png")
        second.write_bytes(b"second")
        with self.assertRaisesRegex(CORE.MediaError, "collides"):
            OPERATIONS.fix_extensions(self.directory)
        self.assertTrue(self.source.exists())
        self.assertTrue(second.exists())
        self.assertFalse(self.output.exists())

    def test_symlink_targets_are_rejected(self) -> None:
        for target in (self.source, self.directory, self.directory / "missing"):
            alias = self.directory / "alias.jpg"
            alias.symlink_to(target)
            with self.assertRaisesRegex(CORE.MediaError, "symbolic-link"):
                OPERATIONS.fix_extensions(alias)
            alias.unlink()
        self.metadata.assert_not_called()

    def test_directory_is_nonrecursive_and_skips_videos_and_symlinks(self) -> None:
        nested = self.directory / "nested"
        nested.mkdir()
        nested_image = nested / "nested.jpg"
        nested_image.write_bytes(b"nested")
        (self.directory / "alias.jpg").symlink_to(nested_image)
        video = self.directory / "video.mp4"
        video.write_bytes(b"video")
        (self.directory / "notes.txt").write_text("ignored")
        OPERATIONS.fix_extensions(self.directory)
        self.metadata.assert_called_once_with(self.source)
        self.assertTrue(nested_image.exists())
        self.assertEqual(video.read_bytes(), b"video")
        self.assertTrue(self.output.exists())

    def test_empty_directory_or_video_only_target_is_rejected(self) -> None:
        empty = self.directory / "empty"
        empty.mkdir()
        video = self.directory / "video.mp4"
        video.write_bytes(b"video")
        for path in (empty, video):
            with self.assertRaisesRegex(CORE.MediaError, "No supported image"):
                OPERATIONS.fix_extensions(path)

    def test_default_path_and_dry_run_dispatch(self) -> None:
        with mock.patch.object(MEDIA, "fix_extensions") as fix:
            MEDIA.main(["fix", "--dry-run"])
        fix.assert_called_once_with(".", dry_run=True)

    def test_probe_failure_aborts_batch_before_any_rename(self) -> None:
        second = self.directory / "second.jpg"
        second.write_bytes(b"second")
        self.metadata.side_effect = [self.metadata.return_value, CORE.MediaError("probe failed")]
        with self.assertRaisesRegex(CORE.MediaError, "probe failed"):
            OPERATIONS.fix_extensions(self.directory)
        self.assertTrue(self.source.exists())
        self.assertTrue(second.exists())
        self.assertFalse(self.output.exists())

    def test_source_changed_after_preflight_is_rejected(self) -> None:
        fixes = OPERATIONS.prepare_extension_fixes([self.source])
        self.source.write_bytes(b"changed")
        with self.assertRaisesRegex(CORE.MediaError, "File changed"):
            OPERATIONS.publish_extension_fixes(fixes)
        self.assertEqual(self.source.read_bytes(), b"changed")
        self.assertFalse(self.output.exists())

    def test_destination_appearing_after_preflight_is_not_overwritten(self) -> None:
        fixes = OPERATIONS.prepare_extension_fixes([self.source])
        self.output.write_bytes(b"arrived later")
        with self.assertRaises(CORE.MediaError):
            OPERATIONS.publish_extension_fixes(fixes)
        self.assertEqual(self.output.read_bytes(), b"arrived later")
        self.assertTrue(self.source.exists())

    def test_link_failure_rolls_back_previously_created_destinations(self) -> None:
        second = self.directory / "second.jpg"
        second.write_bytes(b"second")
        fixes = OPERATIONS.prepare_extension_fixes([self.source, second])
        self.output.parent.joinpath("second.webp").write_bytes(b"arrived later")
        with self.assertRaises(CORE.MediaError):
            OPERATIONS.publish_extension_fixes(fixes)
        self.assertTrue(self.source.exists())
        self.assertTrue(second.exists())
        self.assertFalse(self.output.exists())
        self.assertEqual(second.with_suffix(".webp").read_bytes(), b"arrived later")

    def test_unlink_failure_rolls_back_completed_renames(self) -> None:
        second = self.directory / "second.jpg"
        second.write_bytes(b"second")
        fixes = OPERATIONS.prepare_extension_fixes([self.source, second])
        unlink = Path.unlink

        def fail_second(path: Path, *args, **kwargs) -> None:
            if path == second:
                raise OSError("simulated unlink failure")
            unlink(path, *args, **kwargs)

        with (
            mock.patch.object(Path, "unlink", autospec=True, side_effect=fail_second),
            self.assertRaisesRegex(CORE.MediaError, "simulated unlink failure"),
        ):
            OPERATIONS.publish_extension_fixes(fixes)
        self.assertEqual(set(self.directory.iterdir()), {self.source, second})
        self.assertEqual(second.read_bytes(), b"second")

    def test_failed_rollback_keeps_recoverable_output_and_reports_it(self) -> None:
        second = self.directory / "second.jpg"
        second.write_bytes(b"second")
        fixes = OPERATIONS.prepare_extension_fixes([self.source, second])
        unlink = Path.unlink
        link = os.link

        def fail_second(path: Path, *args, **kwargs) -> None:
            if path == second:
                raise OSError("simulated unlink failure")
            unlink(path, *args, **kwargs)

        def fail_restore(source, output, **kwargs) -> None:
            if output == self.source:
                raise OSError("simulated restore failure")
            link(source, output, **kwargs)

        with (
            mock.patch.object(Path, "unlink", autospec=True, side_effect=fail_second),
            mock.patch.object(OPERATIONS.os, "link", side_effect=fail_restore),
            self.assertRaisesRegex(CORE.MediaError, "Rollback incomplete") as error,
        ):
            OPERATIONS.publish_extension_fixes(fixes)
        self.assertIn(str(self.output), str(error.exception))
        self.assertEqual(self.output.read_bytes(), b"synthetic image contents and metadata")
        self.assertEqual(second.read_bytes(), b"second")


class ExtensionIntegrationTests(unittest.TestCase):
    def test_validation_moves_failed_image_without_changing_bytes_or_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            source = directory / "IMG_20260509_215218.jpg"
            CORE.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=size=32x24",
                    "-frames:v",
                    "1",
                    str(source),
                ]
            )
            CORE.run(
                [
                    "exiftool",
                    "-overwrite_original",
                    "-XMP-dc:Description=synthetic fixture",
                    "-EXIF:DateTimeOriginal=2026:05:09 21:52:18",
                    str(source),
                ]
            )
            before = source.read_bytes()
            identity = OPERATIONS.file_identity(source)
            with contextlib.redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(MEDIA.main(["validate", str(source)]), 1)
                output = directory / "failed" / source.name
                self.assertEqual(MEDIA.main(["validate", str(output)]), 1)
            self.assertIn("missing GPS coordinates", stdout.getvalue())
            self.assertEqual(output.read_bytes(), before)
            self.assertEqual(OPERATIONS.file_identity(output), identity)
            metadata = METADATA.exif_json(output, ["-XMP-dc:Description", "-EXIF:DateTimeOriginal"])
            self.assertEqual(metadata["XMP-dc:Description"], "synthetic fixture")
            self.assertEqual(metadata["ExifIFD:DateTimeOriginal"], "2026:05:09 21:52:18")
            self.assertFalse(source.exists())
            self.assertFalse((output.parent / "failed").exists())

    def test_real_detected_formats_and_byte_preserving_fixes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            for extension, lossless in (
                (".webp", False),
                (".webp", True),
                (".png", False),
                (".jpg", False),
            ):
                with self.subTest(extension=extension, lossless=lossless):
                    correct = directory / f"IMG_20260831_120000{extension}"
                    CORE.run(
                        [
                            "ffmpeg",
                            "-v",
                            "error",
                            "-f",
                            "lavfi",
                            "-i",
                            "color=red:s=16x16",
                            "-frames:v",
                            "1",
                            *(["-lossless", "1"] if lossless else []),
                            str(correct),
                        ]
                    )
                    self.assertEqual(
                        OPERATIONS.image_extension(correct, METADATA.exif_json(correct)), extension
                    )
                    CORE.run(
                        [
                            "exiftool",
                            "-overwrite_original",
                            "-XMP-exif:GPSLatitude=51.5",
                            "-XMP-exif:GPSLongitude=12.25",
                            "-XMP-dc:Description=synthetic fixture",
                            str(correct),
                        ]
                    )
                    source = correct.with_suffix(".jpg" if extension != ".jpg" else ".png")
                    correct.rename(source)
                    original = source.read_bytes()
                    identity = OPERATIONS.file_identity(source)
                    with contextlib.redirect_stdout(io.StringIO()) as stdout:
                        self.assertEqual(
                            MEDIA.main(["validate", str(source), "--no-move-failed"]), 1
                        )
                        self.assertEqual(MEDIA.main(["fix", str(source)]), 0)
                        self.assertEqual(MEDIA.main(["validate", str(correct)]), 0)
                    self.assertIn(f"expected {extension}", stdout.getvalue())
                    self.assertEqual(correct.read_bytes(), original)
                    self.assertEqual(OPERATIONS.file_identity(correct), identity)
                    self.assertFalse(source.exists())
                    correct.unlink()

    def test_corrupt_image_is_rejected_without_renaming(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "corrupt.jpg"
            source.write_bytes(b"not an image")
            with self.assertRaises(CORE.MediaError):
                OPERATIONS.fix_extensions(source)
            self.assertEqual(source.read_bytes(), b"not an image")
