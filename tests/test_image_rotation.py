from __future__ import annotations

import contextlib
import io
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from media import cli, core, metadata, short, video


def snapshot(**changes: object) -> dict[str, object]:
    return {
        "File:Main:MIMEType": "image/jpeg",
        "File:Main:ImageDataHash": "a" * 64,
        "File:Main:ImageWidth": 64,
        "File:Main:ImageHeight": 48,
        "IFD0:Main:Orientation": 1,
        **changes,
    }


class ImageRotationTests(unittest.TestCase):
    def test_snapshot_normalizes_copy_numbers_but_rejects_duplicate_orientation(self) -> None:
        raw = snapshot(**{"XMP-tiff:Main:Copy1:Orientation": 1})
        with mock.patch.object(metadata, "exif_json", return_value=raw):
            self.assertEqual(
                metadata.image_rotation_metadata(Path("image.jpg"))["XMP-tiff:Main:Orientation"], 1
            )
        raw["IFD0:Main:Copy2:Orientation"] = 1
        with mock.patch.object(metadata, "exif_json", return_value=raw):
            with self.assertRaisesRegex(core.MediaError, "Ambiguous"):
                metadata.image_rotation_metadata(Path("image.jpg"))

    def test_cli_routes_rotation_as_an_image_edit(self) -> None:
        for angle in metadata.IMAGE_ROTATIONS:
            with self.subTest(angle=angle):
                overrides = metadata.Overrides(rotation=angle)
                with mock.patch.object(short, "edit_file") as edit:
                    short.main(["image.jpg", "-r", str(angle)])
                edit.assert_called_once_with("image.jpg", overrides)
                with mock.patch.object(cli, "edit_file") as edit:
                    cli.main(["edit", "image.jpg", "--rotate", str(angle)])
                edit.assert_called_once_with("image.jpg", overrides)
        with contextlib.redirect_stderr(io.StringIO()):
            for args in (["--rotate", "90"], ["image.jpg", "-r", "45"]):
                with self.assertRaises(SystemExit):
                    short.main(args)
        for value in (45, True, "90", 90.0):
            with self.assertRaises(core.MediaError):
                metadata.validate_overrides(metadata.Overrides(rotation=value))

    def test_remux_rotation_does_not_become_an_image_override(self) -> None:
        with mock.patch.object(cli, "transform") as transform:
            cli.main(["remux", "in.mp4", "out.mp4", "-r", "90"])
        self.assertEqual(transform.call_args.kwargs["overrides"], metadata.Overrides())
        self.assertEqual(transform.call_args.kwargs["rotation"], 90)

    def test_image_and_heic_rotation_arguments(self) -> None:
        for angle, orientation in metadata.IMAGE_ROTATIONS.items():
            for heic in (False, True):
                before = snapshot(**{"XMP-tiff:Main:Orientation": 1})
                if heic:
                    before.update(
                        {"File:Main:MIMEType": "image/heic", "QuickTime:Main:Rotation": 0}
                    )
                with mock.patch.object(metadata, "image_rotation_metadata", return_value=before):
                    actual = metadata.image_rotation_arguments(
                        Path("image.heic" if heic else "image.jpg"), angle
                    )
                expected = [
                    f"-IFD0:Orientation#={orientation}",
                    f"-XMP-tiff:Orientation#={orientation}",
                ]
                if heic:
                    expected.append(f"-QuickTime:Rotation#={(angle // 90) % 4}")
                self.assertEqual(actual, expected)
        with self.assertRaisesRegex(core.MediaError, "use media remux"):
            metadata.image_rotation_arguments(Path("video.mp4"), 90)

    def test_unsupported_or_ambiguous_metadata_fails_closed(self) -> None:
        cases = [
            {"IFD0:Main:Orientation": value} for value in (0, 2, 4, 5, 7, 9, None, True, "6", 6.0)
        ] + [
            {"XMP-tiff:Main:Orientation": 6},
            {"IFD0:Main:Copy1:Orientation": 1},
            {"QuickTime:Main:Mirroring": 0},
            {"File:Main:ImageDataHash": None},
            {"File:Main:ImageDataHash": "bad"},
            {"File:Main:ImageWidth": None},
            {"File:Main:MIMEType": "video/mp4"},
            {"ExifTool:Main:Warning": "malformed data"},
            {"File:Main:MIMEType": "image/heic"},
            {"File:Main:MIMEType": "image/heic", "QuickTime:Main:Rotation": 4},
            {"File:Main:MIMEType": "image/heic", "QuickTime:Main:Rotation": 3},
            {
                "File:Main:MIMEType": "image/heic",
                "QuickTime:Main:Rotation": 0,
                "QuickTime:Doc1:Rotation": 0,
            },
        ]
        for changes in cases:
            with self.subTest(changes=changes), self.assertRaises(core.MediaError):
                metadata.validate_image_rotation_metadata(snapshot(**changes))

    def test_verification_rejects_preservation_failures_and_missing_orientation(self) -> None:
        before = snapshot(
            **{
                "XMP-tiff:Main:Orientation": 1,
                "ICC_Profile:Main:ICC_Profile": "base64:profile",
                "ExifIFD:Main:DateTimeOriginal": "2026:08:31 12:00:00",
                "IFD1:Main:ThumbnailImage": "base64:thumbnail",
                "IFD1:Main:Orientation": 1,
            }
        )
        rotated = {**before, "IFD0:Main:Orientation": 6, "XMP-tiff:Main:Orientation": 6}
        for key in (
            None,
            "File:Main:ImageDataHash",
            "File:Main:ImageWidth",
            "ICC_Profile:Main:ICC_Profile",
            "ExifIFD:Main:DateTimeOriginal",
            "IFD1:Main:ThumbnailImage",
            "IFD1:Main:Orientation",
            "XMP-tiff:Main:Orientation",
        ):
            after = dict(rotated)
            if key == "File:Main:ImageDataHash":
                after[key] = "b" * 64
            elif key == "File:Main:ImageWidth":
                after[key] = 32
            elif key == "IFD1:Main:Orientation":
                after[key] = 3
            elif key is not None:
                after.pop(key)
            with (
                self.subTest(key=key),
                mock.patch.object(metadata, "image_rotation_metadata", side_effect=[before, after]),
            ):
                errors = metadata.compare_image_rotation(
                    Path("before.jpg"), Path("after.jpg"), -90, metadata.Overrides()
                )
                self.assertEqual(bool(errors), key is not None)

    def test_zero_requires_verified_orientation(self) -> None:
        before = snapshot()
        after = snapshot()
        after.pop("IFD0:Main:Orientation")
        with mock.patch.object(metadata, "image_rotation_metadata", side_effect=[before, after]):
            self.assertTrue(
                metadata.compare_image_rotation(
                    Path("a.jpg"), Path("b.jpg"), 0, metadata.Overrides()
                )
            )

    def test_verify_rotation_options_keep_video_mode_restrictions(self) -> None:
        video._validate_verify_options("copy", max_long_edge=None, expected_rotation=90, image=True)
        video._validate_verify_options("remux", max_long_edge=None, expected_rotation=90)
        for mode, image in (("copy", False), ("hevc", False), ("hevc", True), ("remux", True)):
            with self.assertRaises(core.MediaError):
                video._validate_verify_options(
                    mode, max_long_edge=None, expected_rotation=90, image=image
                )


@unittest.skipUnless(
    shutil.which("ffmpeg") and shutil.which("exiftool"), "FFmpeg/ExifTool unavailable"
)
class ImageRotationIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.png = self.directory / "base.png"
        core.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=s=64x48",
                "-frames:v",
                "1",
                str(self.png),
            ]
        )
        self.redirect = contextlib.redirect_stdout(io.StringIO())
        self.redirect.__enter__()
        self.addCleanup(self.redirect.__exit__, None, None, None)

    def make_image(self, extension: str) -> Path:
        path = self.directory / ("image" + extension)
        if extension == ".heic":
            core.run(["sips", "-s", "format", "heic", str(self.png), "--out", str(path)])
        else:
            core.run(["ffmpeg", "-v", "error", "-i", str(self.png), "-frames:v", "1", str(path)])
        return path

    def check_rotations(self, path: Path) -> None:
        if path.suffix == ".jpg":
            core.run(
                [
                    "exiftool",
                    "-overwrite_original",
                    f"-ThumbnailImage<={path}",
                    "-IFD1:Orientation#=1",
                    str(path),
                ]
            )
        core.run(
            [
                "exiftool",
                "-overwrite_original",
                "-IFD0:Orientation#=1",
                "-XMP-tiff:Orientation#=1",
                "-XMP-exif:GPSLatitude=51.5",
                "-XMP-exif:GPSLongitude=12.25",
                "-DateTimeOriginal=2026:08:31 12:00:00",
                "-XMP-dc:Description=synthetic rotation fixture",
                "-XMP-digiKam:TagsList=archive/test",
                str(path),
            ]
        )
        original = self.directory / ("original" + path.suffix)
        shutil.copy2(path, original)
        for angle, orientation in metadata.IMAGE_ROTATIONS.items():
            with self.subTest(extension=path.suffix, angle=angle):
                before_mtime = path.stat().st_mtime_ns
                cli.main([str(path), "-r", str(angle)])
                self.assertEqual(path.stat().st_mtime_ns, before_mtime)
                actual = metadata.image_rotation_metadata(path)
                self.assertEqual(actual["IFD0:Main:Orientation"], orientation)
                self.assertEqual(actual["XMP-tiff:Main:Orientation"], orientation)
                if path.suffix == ".heic":
                    self.assertEqual(actual["QuickTime:Main:Rotation"], (angle // 90) % 4)
                video.verify_files(original, path, expected_rotation=angle)
        cli.main(
            ["edit", str(path), "-r", "0", "--gps", "52,13", "--date", "2026-08-30", "-t", "new"]
        )
        self.assertFalse(list(self.directory.glob(".*.media-*")))
        self.assertFalse(list(self.directory.glob("*_original")))
        original.unlink()
        path.unlink()

    def test_jpeg_png_and_webp_rotate_without_reencoding(self) -> None:
        for extension in (".jpg", ".png", ".webp"):
            with self.subTest(extension=extension):
                self.check_rotations(self.make_image(extension))

    @unittest.skipUnless(shutil.which("sips"), "sips unavailable for synthetic HEIC fixture")
    def test_heic_rotates_both_container_and_exif(self) -> None:
        self.check_rotations(self.make_image(".heic"))

    def test_new_orientation_and_reset_without_existing_exif(self) -> None:
        for extension in (".jpg", ".png", ".webp"):
            path = self.make_image(extension)
            before = metadata.image_rotation_metadata(path)
            self.assertNotIn("IFD0:Main:Orientation", before)
            for angle in (-90, 0):
                cli.main([str(path), "-r", str(angle)])
                self.assertEqual(
                    metadata.image_rotation_metadata(path)["File:Main:ImageDataHash"],
                    before["File:Main:ImageDataHash"],
                )

    def test_failure_and_symlink_leave_original_untouched(self) -> None:
        path = self.make_image(".jpg")
        original = path.read_bytes()
        with mock.patch.object(
            video, "compare_image_rotation", return_value=["synthetic hash mismatch"]
        ):
            with self.assertRaisesRegex(core.MediaError, "hash mismatch"):
                cli.main([str(path), "-r", "90"])
        self.assertEqual(path.read_bytes(), original)
        link = self.directory / "link.jpg"
        link.symlink_to(path)
        with self.assertRaisesRegex(core.MediaError, "symbolic-link"):
            cli.main([str(link), "-r", "90"])
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(list(self.directory.glob(".*.media-*")))


if __name__ == "__main__":
    unittest.main()
