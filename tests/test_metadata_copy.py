import contextlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import make_heic

from media import core, metadata, operations


class MetadataWriteTests(unittest.TestCase):
    def test_write_result_handling_preserves_success_and_nothing_to_do(self) -> None:
        command = ["exiftool", "target.jpg"]
        for returncode, stdout, stderr in (
            (0, "1 image files updated", ""),
            (0, None, "warning"),
            (1, "Nothing to do", None),
            (1, "", "Nothing to do"),
        ):
            with self.subTest(returncode=returncode, stdout=stdout, stderr=stderr):
                result = subprocess.CompletedProcess(command, returncode, stdout, stderr)
                with mock.patch.object(metadata, "run", return_value=result) as run:
                    metadata._run_metadata_write(command, "cleanup")
                run.assert_called_once_with(command, check=False)

    def test_write_failures_keep_operation_and_diagnostics(self) -> None:
        for operation in ("cleanup", "restoration"):
            for returncode, stdout, stderr in (
                (1, None, "write failed"),
                (2, "Nothing to do", "fatal error"),
                (-9, None, None),
            ):
                with self.subTest(operation=operation, returncode=returncode):
                    result = subprocess.CompletedProcess([], returncode, stdout, stderr)
                    with (
                        mock.patch.object(metadata, "run", return_value=result),
                        self.assertRaises(core.MediaError) as raised,
                    ):
                        metadata._run_metadata_write(["exiftool"], operation)
                    detail = ((stdout or "") + (stderr or "")).strip()
                    self.assertEqual(
                        str(raised.exception), f"ExifTool metadata {operation} failed: {detail}"
                    )

    def test_geometry_arguments_keep_order_and_only_write_exif_and_xmp(self) -> None:
        self.assertEqual(
            metadata._image_geometry_arguments(
                {
                    "IFD0:Orientation": 6,
                    "IFD1:Orientation": 1,
                    "ExifIFD:ExifImageWidth": 32,
                    "XMP-tiff:Orientation": 6,
                    "QuickTime:Rotation": 1,
                    "File:ImageWidth": 32,
                    "RIFF:ImageHeight": 24,
                }
            ),
            [
                "-IFD0:Orientation#=6",
                "-IFD1:Orientation#=1",
                "-ExifIFD:ExifImageWidth#=32",
                "-XMP-tiff:Orientation#=6",
            ],
        )


class XiaomiTemporaryTests(unittest.TestCase):
    def test_restoration_is_prepared_on_target_filesystem(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source, target = (Path(directory) / name for name in ("source.mp4", "target.mp4"))
            target.write_bytes(b"old")

            def edit(command, *, cwd):
                edited = Path(command[-1])
                self.assertEqual(edited.parent.parent, target.parent.resolve())
                self.assertEqual(cwd.resolve(), edited.parent)
                edited.write_bytes(b"restored")

            with (
                mock.patch.object(metadata, "require_tool", side_effect=lambda name: name),
                mock.patch.object(metadata, "mp4_layout"),
                mock.patch.object(metadata, "restorable_camera_atoms", return_value=[]),
                mock.patch.object(metadata, "exif_json", return_value={}),
                mock.patch.object(metadata, "extract_camera_atoms", return_value=({}, {})),
                mock.patch.object(metadata, "camera_edit_commands", return_value=[]),
                mock.patch.object(metadata, "run", side_effect=edit),
                mock.patch.object(metadata, "verify_restored_camera_atoms"),
                mock.patch.object(metadata, "restore_track_headers"),
            ):
                metadata.restore_camera_atoms(source, target)
            self.assertEqual(target.read_bytes(), b"restored")
            self.assertEqual(list(target.parent.iterdir()), [target])


class ImageMetadataCopyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def make_image(self, name: str, size: str) -> Path:
        path = self.root / name
        core.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"testsrc2=size={size}",
                "-frames:v",
                "1",
                str(path),
            ]
        )
        return path

    def test_copy_preserves_target_geometry_and_encoded_image_data(self) -> None:
        for extension in ("jpg", "png", "webp"):
            with self.subTest(extension=extension):
                source = self.make_image(f"source.{extension}", "64x48")
                target = self.make_image(f"target.{extension}", "32x24")
                core.run(
                    [
                        "exiftool",
                        "-overwrite_original",
                        "-Orientation#=8",
                        "-ExifImageWidth=64",
                        "-ExifImageHeight=48",
                        str(source),
                    ]
                )
                core.run(
                    [
                        "exiftool",
                        "-overwrite_original",
                        "-Orientation#=6",
                        "-XMP-tiff:Orientation#=6",
                        "-ExifImageWidth=32",
                        "-ExifImageHeight=24",
                        "-XMP-exif:ExifImageWidth=32",
                        "-XMP-exif:ExifImageHeight=24",
                        str(target),
                    ]
                )
                geometry = metadata.image_geometry(target)
                image_hash = metadata.exif_json(target, ("-ImageDataHash",))
                operations.metadata_copy(source, target)
                self.assertEqual(metadata.image_geometry(target), geometry)
                self.assertEqual(metadata.exif_json(target, ("-ImageDataHash",)), image_hash)

    def test_copy_does_not_add_source_orientation_to_unoriented_target(self) -> None:
        source = self.make_image("source.jpg", "64x48")
        target = self.make_image("target.jpg", "32x24")
        core.run(["exiftool", "-overwrite_original", "-Orientation#=6", str(source)])
        before = metadata.image_geometry(target)
        operations.metadata_copy(source, target)
        self.assertEqual(metadata.image_geometry(target), before)

    def test_copy_keeps_heic_container_rotation(self) -> None:
        source = self.make_image("source.jpg", "64x48")
        target = self.root / "target.heic"
        make_heic(target, 32, 24)
        core.run(
            [
                "exiftool",
                "-overwrite_original",
                "-QuickTime:Rotation#=1",
                "-Orientation#=8",
                str(target),
            ]
        )
        before = metadata.image_geometry(target)
        self.assertEqual(before["QuickTime:Rotation"], 1)
        self.assertEqual(before["IFD0:Orientation"], 8)
        image_hash = metadata.exif_json(target, ("-ImageDataHash",))
        self.assertTrue(image_hash["File:ImageDataHash"])
        operations.metadata_copy(source, target)
        self.assertEqual(metadata.image_geometry(target), before)
        self.assertEqual(metadata.exif_json(target, ("-ImageDataHash",)), image_hash)

    def test_failed_geometry_verification_keeps_original_target(self) -> None:
        source = self.make_image("source.jpg", "64x48")
        target = self.make_image("target.jpg", "32x24")
        before = target.read_bytes()
        real_run = metadata.run

        def drop_orientation(command, **kwargs):
            result = real_run(command, **kwargs)
            if "-TagsFromFile" in command:
                real_run(["exiftool", "-overwrite_original", "-Orientation#=6", command[-1]])
            return result

        with (
            mock.patch.object(metadata, "run", side_effect=drop_orientation),
            self.assertRaisesRegex(core.MediaError, "orientation or dimensions"),
        ):
            operations.metadata_copy(source, target)
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(set(self.root.iterdir()), {source, target})
