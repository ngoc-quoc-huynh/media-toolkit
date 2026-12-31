import contextlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import make_heic, png

import media.metadata as METADATA
import media.operations as OPERATIONS
import media.short as SHORT
import media.video as VIDEO
from media.core import MediaError


class MetadataIntegrationTests(unittest.TestCase):
    def test_archive_validation_detects_gps_removed_from_a_synthetic_image(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            image = Path(temporary) / "IMG_20260509_215218.jpg"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=red:size=32x24",
                    "-frames:v",
                    "1",
                    str(image),
                ],
                check=True,
            )
            subprocess.run(
                [
                    "exiftool",
                    "-overwrite_original",
                    "-GPSLatitude=51.5",
                    "-GPSLatitudeRef=N",
                    "-GPSLongitude=12.25",
                    "-GPSLongitudeRef=E",
                    str(image),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            self.assertEqual(OPERATIONS.archive_file_errors(image), [])
            subprocess.run(
                ["exiftool", "-overwrite_original", "-GPS:All=", str(image)],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            before = image.read_bytes()
            self.assertEqual(OPERATIONS.archive_file_errors(image), ["missing GPS coordinates"])
            self.assertEqual(image.read_bytes(), before)
            self.assertEqual(list(image.parent.iterdir()), [image])

    def test_image_edit_and_metadata_copy_restore_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.jpg"
            output = Path(temporary) / "output.jpg"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=red:size=32x24",
                    "-frames:v",
                    "1",
                    "-q:v",
                    "2",
                    str(source),
                ],
                check=True,
            )
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=blue:size=16x12",
                    "-frames:v",
                    "1",
                    "-q:v",
                    "2",
                    str(output),
                ],
                check=True,
            )
            subprocess.run(
                ["exiftool", "-overwrite_original", "-XMP-tiff:Make=Stale Camera", str(output)],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            overrides = METADATA.Overrides(
                gps="51.036703,12.109936",
                date="2026-08-19 14:05",
                tagadd=["activities/bouldering", "events/test"],
            )
            OPERATIONS.edit_file(source, overrides)
            OPERATIONS.metadata_copy(source, output)
            VIDEO.verify_files(source, output, mode="copy")
            metadata = METADATA.exif_json(output)
            self.assertEqual(METADATA.current_tags(metadata), overrides.tagadd)
            self.assertEqual(METADATA.gps_value(metadata), (51.036703, 12.109936))
            self.assertTrue(
                METADATA.capture_date(metadata, "image").startswith("2026:08:19 14:05:00")
            )
            self.assertEqual(
                METADATA.camera_values(metadata), METADATA.camera_values(METADATA.exif_json(source))
            )

    def test_an_edit_is_refused_when_one_metadata_section_cannot_be_written(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            image = Path(temporary) / "image.heic"
            make_heic(image, 64, 48)
            subprocess.run(
                ["exiftool", "-q", "-overwrite_original", "-Make=Camera", str(image)], check=True
            )
            data = bytearray(image.read_bytes())
            entry_count = data.index(b"MM\0*") + 8
            data[entry_count : entry_count + 2] = b"\xff\xff"
            image.write_bytes(data)
            overrides = METADATA.Overrides(gps="51.5,12.25", tagadd=["new"])
            with self.assertRaisesRegex(MediaError, "Truncated IFD0 directory"):
                METADATA.apply_overrides(image, overrides)
            self.assertEqual(image.read_bytes(), data)

    def test_added_tags_go_last_when_other_tags_are_removed_or_repeated(self) -> None:
        cases = (
            (METADATA.Overrides(tagremove=["one"], tagadd=["new"]), ["two", "three", "new"]),
            (METADATA.Overrides(tagadd=["one", "new"]), ["one", "two", "three", "new"]),
            (METADATA.Overrides(tagremove=["one"], tagadd=["one"]), ["two", "three", "one"]),
            (METADATA.Overrides(tagadd=["one"]), ["one", "two", "three"]),
        )
        for overrides, expected in cases:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as temporary:
                image = Path(temporary) / "image.png"
                image.write_bytes(png([(b"PLTE", b"\xff\x00\x00")]))
                OPERATIONS.edit_file(image, METADATA.Overrides(tagsreplace=["one", "two", "three"]))
                OPERATIONS.edit_file(image, overrides)
                self.assertEqual(METADATA.current_tags(METADATA.exif_json(image)), expected)

    def test_directory_tag_replacement_removes_old_tags_and_is_repeatable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            files = [directory / name for name in ("first.jpg", "second.png", "third.mp4")]
            for path in files:
                subprocess.run(
                    [
                        "ffmpeg",
                        "-nostdin",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        "color=red:size=32x24",
                        "-frames:v",
                        "1",
                        str(path),
                    ],
                    check=True,
                )
                subprocess.run(
                    [
                        "exiftool",
                        "-overwrite_original",
                        "-XMP-digiKam:TagsList=events/wedding",
                        "-XMP-digiKam:TagsList=motifs/portrait",
                        str(path),
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                )
            for tags, expected in (
                (["events/wedding"], ["events/wedding"]),
                (
                    [" events/reception ", "context/friends", "events/reception"],
                    ["events/reception", "context/friends"],
                ),
            ):
                for attempt in range(2):
                    with self.subTest(tags=tags, attempt=attempt):
                        arguments = ["-m", "replace"]
                        for tag in tags:
                            arguments.extend(["-t", tag])
                        with (
                            mock.patch.object(SHORT.Path, "cwd", return_value=directory),
                            contextlib.redirect_stdout(io.StringIO()),
                            contextlib.redirect_stderr(io.StringIO()),
                        ):
                            SHORT.main(arguments)
                        for path in files:
                            self.assertEqual(
                                METADATA.current_tags(METADATA.exif_json(path)), expected
                            )
                        self.assertEqual(set(directory.iterdir()), {*files, directory / "backup"})

            with (
                mock.patch.object(SHORT.Path, "cwd", return_value=directory),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                SHORT.main(["-C"])
            for path in files:
                self.assertEqual(METADATA.current_tags(METADATA.exif_json(path)), [])
            self.assertEqual(set(directory.iterdir()), {*files, directory / "backup"})

    def test_video_edit_accepts_an_explicit_capture_time(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            video = Path(temporary) / "source.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=64x48:rate=1",
                    "-t",
                    "1",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    str(video),
                ],
                check=True,
            )
            capture_time = "2026-08-19 14:05"
            OPERATIONS.edit_file(video, METADATA.Overrides(date=capture_time))
            self.assertTrue(
                METADATA.is_expected_capture_date(
                    METADATA.capture_date(METADATA.exif_json(video), "video"),
                    capture_time,
                    "video",
                )
            )

    def test_xmp_only_image_edit_preserves_representations(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            image = Path(temporary) / "source.jpg"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=red:size=32x24",
                    "-frames:v",
                    "1",
                    "-q:v",
                    "2",
                    str(image),
                ],
                check=True,
            )
            subprocess.run(
                [
                    "exiftool",
                    "-overwrite_original",
                    "-n",
                    "-XMP-exif:GPSLatitude=1.5",
                    "-XMP-exif:GPSLongitude=2.25",
                    "-XMP-exif:DateTimeOriginal=2026:08:18 10:00:00",
                    "-XMP-xmp:CreateDate=2026:08:18 10:00:00",
                    "-XMP-photoshop:DateCreated=2026:08:18 10:00:00",
                    str(image),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            OPERATIONS.edit_file(
                image,
                METADATA.Overrides(gps="51.5,-12.25", date="2026-08-20"),
            )
            metadata = METADATA.exif_json(image)
            self.assertEqual(METADATA.gps_representations(metadata, "image"), {"XMP-exif"})
            self.assertEqual(METADATA.gps_value(metadata), (51.5, -12.25))
            self.assertEqual(
                set(METADATA.image_date_values(metadata)),
                {
                    "XMP-exif:DateTimeOriginal",
                    "XMP-xmp:CreateDate",
                    "XMP-photoshop:DateCreated",
                },
            )
            self.assertTrue(
                all(
                    value.startswith("2026:08:20 12:00:00")
                    for value in METADATA.image_date_values(metadata).values()
                )
            )

    def test_metadata_copy_removes_target_only_image_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.jpg"
            target = Path(temporary) / "target.jpg"
            for color, path in (("red", source), ("blue", target)):
                subprocess.run(
                    [
                        "ffmpeg",
                        "-nostdin",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        f"color={color}:size=32x24",
                        "-frames:v",
                        "1",
                        "-q:v",
                        "2",
                        str(path),
                    ],
                    check=True,
                )
            subprocess.run(
                [
                    "exiftool",
                    "-overwrite_original",
                    "-XMP-tiff:Make=Stale Camera",
                    "-XMP-exif:DateTimeOriginal=2020:01:01 01:02:03",
                    str(target),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            OPERATIONS.metadata_copy(source, target)
            metadata = METADATA.exif_json(target)
            self.assertEqual(METADATA.camera_values(metadata), {})
            self.assertEqual(METADATA.date_values(metadata, "image"), {})

    def test_metadata_copy_replaces_target_only_video_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
            target = Path(temporary) / "target.mp4"
            for path in (source, target):
                subprocess.run(
                    [
                        "ffmpeg",
                        "-nostdin",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        "testsrc2=size=64x48:rate=1",
                        "-t",
                        "1",
                        "-c:v",
                        "libx264",
                        "-pix_fmt",
                        "yuv420p",
                        str(path),
                    ],
                    check=True,
                )
            subprocess.run(
                [
                    "exiftool",
                    "-overwrite_original",
                    "-api",
                    "QuickTimeUTC=1",
                    "-QuickTime:CreateDate=2020:01:01 01:02:03Z",
                    "-Keys:Make=Stale Camera",
                    str(target),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            OPERATIONS.metadata_copy(source, target)
            source_metadata = METADATA.exif_json(source)
            target_metadata = METADATA.exif_json(target)
            self.assertEqual(
                METADATA.date_values(target_metadata, "video"),
                METADATA.date_values(source_metadata, "video"),
            )
            self.assertEqual(
                METADATA.camera_values(target_metadata),
                METADATA.camera_values(source_metadata),
            )
