from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import tempfile
import tomllib
import unittest
from fractions import Fraction
from pathlib import Path
from unittest import mock

import media
import media.cli as MEDIA
import media.core as CORE
import media.metadata as METADATA
import media.mp4 as MP4
import media.operations as OPERATIONS
import media.short as SHORT
import media.video as VIDEO


def box(kind: bytes, payload: bytes = b"", *, extended: bool = False) -> bytes:
    size = len(payload) + (16 if extended else 8)
    if extended:
        return struct.pack(">I4sQ", 1, kind, size) + payload
    return struct.pack(">I4s", size, kind) + payload


def pad_mp4(path: Path, total_size: int = 64 * 1024) -> None:
    with path.open("ab") as handle:
        handle.write(box(b"free", b"\0" * (total_size - 8)))


class ValidationTests(unittest.TestCase):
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

    def test_elapsed_time_format(self) -> None:
        self.assertEqual(OPERATIONS.format_elapsed(0), "00:00:00")
        self.assertEqual(OPERATIONS.format_elapsed(3661.9), "01:01:01")
        self.assertEqual(OPERATIONS.parse_ffmpeg_time("01:02:03.500000"), 3723.5)
        self.assertEqual(
            OPERATIONS.estimated_remaining(100.0, "00:00:25.000000", "0.50x"),
            150.0,
        )
        self.assertIsNone(OPERATIONS.estimated_remaining(100.0, "N/A", "0x"))

    def test_ffmpeg_progress_includes_elapsed_time(self) -> None:
        process = mock.Mock()
        process.stderr = io.StringIO(
            "frame=42\nfps=21.0\nout_time=00:00:02.000000\n"
            "speed=1.05x\nprogress=continue\nprogress=end\n"
        )
        process.wait.return_value = 0
        with mock.patch.object(OPERATIONS, "require_tool", return_value="ffmpeg"):
            with mock.patch.object(OPERATIONS.subprocess, "Popen", return_value=process) as popen:
                with mock.patch.object(
                    OPERATIONS.time, "monotonic", side_effect=[10.0, 11.0, 12.0, 13.0]
                ):
                    terminal = io.StringIO()
                    terminal.isatty = lambda: True
                    with (
                        mock.patch.dict(os.environ, {"TERM": "xterm"}),
                        contextlib.redirect_stderr(terminal) as stderr,
                    ):
                        OPERATIONS.ffmpeg_run(
                            ["-i", "input.mp4", "output.mp4"],
                            label="Encoding",
                            duration_seconds=10.0,
                            show_eta=True,
                        )
        command = popen.call_args.args[0]
        self.assertEqual(command[5:7], ["-stats_period", "1"])
        self.assertIn("-progress", command)
        self.assertIn("pipe:2", command)
        self.assertIn("Encoding: elapsed 00:00:01", stderr.getvalue())
        self.assertIn("eta 00:00:07", stderr.getvalue())
        self.assertIn("Encoding complete: elapsed 00:00:03", stderr.getvalue())

    def test_ffmpeg_progress_is_not_emitted_when_redirected(self) -> None:
        process = mock.Mock()
        process.stderr = io.StringIO("frame=42\nprogress=continue\nprogress=end\n")
        process.wait.return_value = 0
        with mock.patch.object(OPERATIONS, "require_tool", return_value="ffmpeg"):
            with mock.patch.object(OPERATIONS.subprocess, "Popen", return_value=process):
                with mock.patch.object(
                    OPERATIONS.time, "monotonic", side_effect=[10.0, 11.0, 12.0, 13.0]
                ):
                    with contextlib.redirect_stderr(io.StringIO()) as stderr:
                        OPERATIONS.ffmpeg_run(["-i", "input.mp4", "output.mp4"])
        self.assertEqual(stderr.getvalue(), "Processing complete: elapsed 00:00:03\n")

    def test_gps_accepts_decimal_coordinates(self) -> None:
        self.assertEqual(METADATA.parse_gps("51.036703, 12.109936"), ("51.036703", "12.109936"))
        self.assertEqual(METADATA.parse_gps("-0,180"), ("0", "180"))

    def test_gps_rejects_invalid_ranges(self) -> None:
        for value in ("91,0", "0,-181", "1", "nan,2"):
            with self.subTest(value=value), self.assertRaises(CORE.MediaError):
                METADATA.parse_gps(value)

    def test_date_accepts_an_optional_time(self) -> None:
        self.assertEqual(METADATA.parse_date("2026-08-19"), "2026-08-19")
        self.assertEqual(METADATA.parse_date("2026-08-19 14:05"), "2026-08-19 14:05")
        self.assertEqual(METADATA.exif_capture_date("2026-08-19"), "2026:08:19 12:00:00")
        self.assertEqual(METADATA.exif_capture_date("2026-08-19 14:05"), "2026:08:19 14:05:00")
        for value in (
            "2026-02-30",
            "19-08-2026",
            "2026-8-1",
            "2026-08-19 24:00",
            "2026-08-19 1:02",
            "2026-08-19T14:05",
            "2026-08-19 14:05:00",
        ):
            with self.subTest(value=value), self.assertRaises(CORE.MediaError):
                METADATA.parse_date(value)

    def test_video_date_is_compared_in_utc(self) -> None:
        self.assertTrue(
            METADATA.is_expected_capture_date("2026:08:19 14:00:00+02:00", "2026-08-19", "video")
        )
        self.assertFalse(
            METADATA.is_expected_capture_date("2026:08:19 12:00:00+02:00", "2026-08-19", "video")
        )
        self.assertTrue(
            METADATA.is_expected_capture_date(
                "2026:08:19 16:05:00+02:00", "2026-08-19 14:05", "video"
            )
        )

    def test_video_date_edit_verifies_every_written_representation(self) -> None:
        source = {
            "QuickTime:CreateDate": "2020:01:01 01:02:03",
            "Track1:TrackCreateDate": "2020:01:01 01:02:03",
            "Track1:MediaCreateDate": "2020:01:01 01:02:03",
            "Keys:CreationDate": "2020:01:01 01:02:03+00:00",
        }
        target = {
            "QuickTime:CreateDate": "2026:08:19 14:05:00",
            "Track1:TrackCreateDate": "2020:01:01 01:02:03",
            "Track1:MediaCreateDate": "2020:01:01 01:02:03",
        }
        with (
            mock.patch.object(VIDEO, "exif_json", side_effect=[source, target]),
            mock.patch.object(VIDEO, "probe", return_value={}),
        ):
            errors = VIDEO.compare_metadata(
                Path("source.mp4"),
                Path("target.mp4"),
                METADATA.Overrides(date="2026-08-19 14:05"),
                "edit",
            )
        self.assertIn("Video date representation is missing: CreationDate", errors)
        self.assertIn(
            "Video date differs in TrackCreateDate: 2020:01:01 01:02:03",
            errors,
        )
        self.assertIn(
            "Video date differs in MediaCreateDate: 2020:01:01 01:02:03",
            errors,
        )

    def test_tag_changes_are_ordered_and_deduplicated(self) -> None:
        overrides = METADATA.Overrides(tagremove=["a"], tagadd=["b", "c", "c"])
        self.assertEqual(METADATA.apply_tag_changes(["a", "b"], overrides), ["b", "c"])
        replacement = METADATA.Overrides(tagsreplace=["x/y", "x/y", "z"])
        self.assertEqual(METADATA.apply_tag_changes(["old"], replacement), ["x/y", "z"])

    def test_tag_replacement_arguments_use_list_assignment(self) -> None:
        overrides = METADATA.Overrides(tagsreplace=[" events/wedding ", "events/wedding", "x/y"])
        self.assertEqual(
            METADATA.tag_override_arguments(overrides),
            ["-XMP-digiKam:TagsList=events/wedding", "-XMP-digiKam:TagsList=x/y"],
        )

    def test_location_update_preserves_non_coordinate_fields(self) -> None:
        original = "(none) Role=shooting Lat=1.0 Lon=2.0 Alt=3.00 Body=earth Notes=keep"
        updated = METADATA.replace_location_coordinates(original, "51.5", "12.25")
        self.assertEqual(
            updated,
            "(none) Role=shooting Lat=51.5 Lon=12.25 Alt=3.00 Body=earth Notes=keep",
        )

    def test_hevc_rejects_malformed_rotation(self) -> None:
        data = {
            "streams": [
                {
                    "codec_type": "video",
                    "pix_fmt": "yuv420p",
                    "side_data_list": [{"rotation": "invalid"}],
                }
            ]
        }
        with self.assertRaises(CORE.MediaError):
            VIDEO.assert_hevc_supported(data)

    def test_hevc_rejects_alpha_and_multiple_video_streams(self) -> None:
        with self.assertRaisesRegex(CORE.MediaError, "alpha"):
            VIDEO.assert_hevc_supported(
                {
                    "streams": [
                        {
                            "codec_type": "video",
                            "pix_fmt": "gbrap10le",
                            "field_order": "progressive",
                        }
                    ],
                }
            )
        with self.assertRaisesRegex(CORE.MediaError, "exactly one"):
            VIDEO.assert_hevc_supported(
                {
                    "streams": [
                        {"codec_type": "video", "pix_fmt": "yuv420p"},
                        {"codec_type": "video", "pix_fmt": "yuv420p"},
                    ],
                }
            )

    def test_hevc_rejects_reencoding_and_higher_fidelity_pixel_formats(self) -> None:
        hevc_data = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "hevc",
                    "pix_fmt": "yuv420p10le",
                    "width": 3840,
                    "height": 2160,
                    "field_order": "progressive",
                }
            ],
        }
        with self.assertRaisesRegex(CORE.MediaError, "already uses HEVC"):
            VIDEO.assert_hevc_supported(hevc_data)
        VIDEO.assert_hevc_supported(hevc_data, max_long_edge=1920)
        for pixel_format in ("yuv422p10le", "yuv444p", "yuv420p12le"):
            with self.subTest(pixel_format=pixel_format):
                with self.assertRaisesRegex(CORE.MediaError, "could discard chroma or bit-depth"):
                    VIDEO.assert_hevc_supported(
                        {
                            "streams": [
                                {
                                    "codec_type": "video",
                                    "codec_name": "h264",
                                    "pix_fmt": pixel_format,
                                    "field_order": "progressive",
                                }
                            ],
                        }
                    )

    def test_hevc_reencoding_error_precedes_field_order_validation(self) -> None:
        for field_order in (None, "unknown", "tt", "bb", "tb", "bt"):
            with self.subTest(field_order=field_order):
                stream = {
                    "codec_type": "video",
                    "codec_name": "hevc",
                    "pix_fmt": "yuv420p",
                    "width": 3840,
                    "height": 2160,
                }
                if field_order is not None:
                    stream["field_order"] = field_order
                data = {"streams": [stream]}
                for max_long_edge in (None, 3840):
                    with self.subTest(max_long_edge=max_long_edge):
                        with self.assertRaisesRegex(CORE.MediaError, "already uses HEVC"):
                            VIDEO.assert_hevc_supported(data, max_long_edge=max_long_edge)
                with self.assertRaisesRegex(CORE.MediaError, "field order"):
                    VIDEO.assert_hevc_supported(data, max_long_edge=1920)

    def test_hevc_rejects_interlaced_or_unknown_field_order(self) -> None:
        for field_order in (None, "unknown", "tt", "bb", "tb", "bt"):
            with self.subTest(field_order=field_order):
                stream = {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "pix_fmt": "yuv420p",
                    "field_order": field_order,
                }
                with self.assertRaisesRegex(CORE.MediaError, "field order"):
                    VIDEO.assert_hevc_supported({"streams": [stream]})

    def test_hevc_unknown_field_order_requires_complete_progressive_frames(self) -> None:
        for field_order in (None, "unknown"):
            for codec in ("h264", "hevc"):
                with self.subTest(field_order=field_order, codec=codec):
                    stream = {
                        "codec_type": "video",
                        "codec_name": codec,
                        "pix_fmt": "yuv420p",
                        "width": 3840,
                        "height": 2160,
                        "nb_frames": "2",
                    }
                    if field_order is not None:
                        stream["field_order"] = field_order
                    frames = (VIDEO.FrameTiming(0, 1, False), VIDEO.FrameTiming(1, 1, False))
                    with mock.patch.object(
                        VIDEO, "video_frame_timings", return_value=frames
                    ) as decode:
                        VIDEO.assert_hevc_supported(
                            {"streams": [stream]}, max_long_edge=1920, source=Path("source.mp4")
                        )
                    decode.assert_called_once_with(Path("source.mp4"))
                    self.assertEqual(stream.get("field_order"), field_order)
                    for invalid in (
                        (),
                        frames[:1],
                        (*frames[:1], VIDEO.FrameTiming(1, 1, True)),
                        (*frames[:1], VIDEO.FrameTiming(1, 1)),
                    ):
                        with self.subTest(frames=invalid):
                            with mock.patch.object(
                                VIDEO, "video_frame_timings", return_value=invalid
                            ):
                                with self.assertRaisesRegex(CORE.MediaError, "field order"):
                                    VIDEO.assert_hevc_supported(
                                        {"streams": [stream]},
                                        max_long_edge=1920,
                                        source=Path("source.mp4"),
                                    )

    def test_hevc_does_not_decode_known_field_order_or_ineligible_input(self) -> None:
        stream = {
            "codec_type": "video",
            "codec_name": "h264",
            "pix_fmt": "yuv420p",
            "field_order": "progressive",
        }
        with mock.patch.object(VIDEO, "video_frame_timings") as decode:
            VIDEO.assert_hevc_supported({"streams": [stream]}, source=Path("source.mp4"))
            for field_order in ("tt", "bb", "tb", "bt", "invalid", ""):
                with self.subTest(field_order=field_order):
                    with self.assertRaisesRegex(CORE.MediaError, "field order"):
                        VIDEO.assert_hevc_supported(
                            {"streams": [{**stream, "field_order": field_order}]},
                            source=Path("source.mp4"),
                        )
            with self.assertRaisesRegex(CORE.MediaError, "already uses HEVC"):
                VIDEO.assert_hevc_supported(
                    {"streams": [{**stream, "codec_name": "hevc", "field_order": "unknown"}]},
                    source=Path("source.mp4"),
                )
        decode.assert_not_called()

    def test_hevc_verification_resolves_field_order_without_mutating_probe(self) -> None:
        stream = {
            "index": 0,
            "codec_type": "video",
            "codec_name": "h264",
            "width": 64,
            "height": 48,
            "nb_frames": "2",
            "duration": "2",
        }
        frames = (VIDEO.FrameTiming(0, 1, False), VIDEO.FrameTiming(1, 1, False))
        for source_order, target_order in (
            (None, "progressive"),
            ("unknown", "progressive"),
            ("progressive", None),
            ("unknown", "unknown"),
        ):
            with self.subTest(source_order=source_order, target_order=target_order):
                source = {
                    "streams": [{**stream, "field_order": source_order}],
                    "format": {"duration": "2"},
                }
                target = {
                    "streams": [{**stream, "codec_name": "hevc", "field_order": target_order}],
                    "format": {"duration": "2"},
                }
                with mock.patch.object(VIDEO, "video_frame_timings", return_value=frames) as decode:
                    errors = VIDEO._compare_video_probe_metadata(
                        Path("source.mp4"),
                        Path("target.mp4"),
                        source,
                        target,
                        "hevc",
                        (64, 48),
                        False,
                        None,
                    )
                self.assertEqual(errors, [])
                self.assertEqual(decode.call_count, 2)
                self.assertEqual(source["streams"][0]["field_order"], source_order)
                self.assertEqual(target["streams"][0]["field_order"], target_order)

        for invalid_side in (0, 1):
            for interlaced in (True, None):
                with self.subTest(invalid_side=invalid_side, interlaced=interlaced):
                    decoded = [frames, frames]
                    decoded[invalid_side] = (frames[0], VIDEO.FrameTiming(1, 1, interlaced))
                    with mock.patch.object(VIDEO, "video_frame_timings", side_effect=decoded):
                        with self.assertRaisesRegex(CORE.MediaError, "field order"):
                            VIDEO._compare_video_probe_metadata(
                                Path("source.mp4"),
                                Path("target.mp4"),
                                source,
                                target,
                                "hevc",
                                (64, 48),
                                False,
                                None,
                            )

    def test_fixed_hevc_arguments_and_expected_dimensions(self) -> None:
        self.assertEqual(
            VIDEO.remux_arguments(Path("input.mp4"), Path("output.mp4"), -90),
            [
                "-y",
                "-display_rotation:v:0",
                "-90",
                "-i",
                "input.mp4",
                "-map",
                "0",
                "-map_metadata",
                "0",
                "-map_chapters",
                "0",
                "-c",
                "copy",
                "-movflags",
                "+faststart+use_metadata_tags",
                "output.mp4",
            ],
        )
        self.assertEqual(
            VIDEO.remux_arguments(Path("input.mp4"), Path("output.mp4")),
            [
                "-y",
                "-i",
                "input.mp4",
                "-map",
                "0",
                "-map_metadata",
                "0",
                "-map_chapters",
                "0",
                "-c",
                "copy",
                "-movflags",
                "+faststart+use_metadata_tags",
                "output.mp4",
            ],
        )
        arguments = VIDEO.hevc_arguments(
            Path("input.mp4"),
            Path("output.mp4"),
            1920,
            source_stream={
                "color_range": "tv",
                "color_space": "bt709",
                "color_transfer": "bt709",
                "color_primaries": "bt709",
                "chroma_location": "left",
            },
        )
        self.assertEqual(
            arguments,
            [
                "-y",
                "-i",
                "input.mp4",
                "-map",
                "0",
                "-map_metadata",
                "0",
                "-map_chapters",
                "0",
                "-c",
                "copy",
                "-c:v:0",
                "libx265",
                "-preset:v:0",
                "slow",
                "-crf:v:0",
                "20",
                "-pix_fmt:v:0",
                "yuv420p10le",
                "-tag:v:0",
                "hvc1",
                "-fps_mode:v:0",
                "passthrough",
                "-enc_time_base:v:0",
                "demux",
                "-filter:v:0",
                "scale=w='min(1920,iw)':h='min(1920,ih)':"
                "force_original_aspect_ratio=decrease:force_divisible_by=2:"
                "flags=lanczos+accurate_rnd:reset_sar=1,"
                "setparams=range=tv:colorspace=bt709:color_trc=bt709:"
                "color_primaries=bt709:chroma_location=left",
                "-movflags",
                "+faststart+use_metadata_tags",
                "output.mp4",
            ],
        )
        with self.assertRaisesRegex(CORE.MediaError, "cannot preserve color_space"):
            VIDEO.hevc_color_filter({"color_space": "unsafe=value"})
        self.assertEqual(
            VIDEO.hevc_color_filter({}),
            "setparams=range=unknown:colorspace=unknown:color_trc=unknown:"
            "color_primaries=unknown:chroma_location=unknown",
        )
        stream = {"width": 1920, "height": 1080}
        self.assertEqual(VIDEO.expected_hevc_dimensions(stream, None), (1920, 1080))
        self.assertEqual(VIDEO.expected_hevc_dimensions(stream, 1000), (1000, 562))
        self.assertEqual(
            VIDEO.expected_hevc_dimensions({"width": 3840, "height": 2160}, 1920),
            (1920, 1080),
        )
        self.assertEqual(
            VIDEO.expected_hevc_dimensions({"width": 2160, "height": 3840}, 1920),
            (1080, 1920),
        )
        self.assertFalse(VIDEO.hevc_downscale_requested(stream, None))
        self.assertFalse(VIDEO.hevc_downscale_requested(stream, 1920))
        self.assertTrue(VIDEO.hevc_downscale_requested({"width": 3840, "height": 2160}, 1920))
        self.assertTrue(VIDEO.hevc_downscale_requested({"width": 2160, "height": 3840}, 1920))
        for sample_aspect_ratio in ("N/A", "0:1", "invalid"):
            with self.subTest(sample_aspect_ratio=sample_aspect_ratio):
                with self.assertRaisesRegex(CORE.MediaError, "Malformed video sample aspect ratio"):
                    VIDEO.hevc_display_dimensions(
                        {
                            "width": 3840,
                            "height": 2160,
                            "sample_aspect_ratio": sample_aspect_ratio,
                        }
                    )
        anamorphic = {"width": 96, "height": 64, "sample_aspect_ratio": "2:1"}
        self.assertEqual(VIDEO.expected_hevc_dimensions(anamorphic, 96), (96, 32))

    def test_size_summary_reports_savings_and_growth(self) -> None:
        self.assertEqual(
            OPERATIONS.size_summary(1024 * 1024, 768 * 1024),
            "Size: 1.00 MiB -> 768.00 KiB (25.0% smaller)",
        )
        self.assertIn("25.0% larger", OPERATIONS.size_summary(1024, 1280))

    def test_hevc_refuses_larger_output_before_publication(self) -> None:
        probe_data = {
            "format": {"duration": "1.0"},
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "pix_fmt": "yuv420p",
                    "width": 64,
                    "height": 48,
                    "field_order": "progressive",
                }
            ],
        }

        def encode_larger(arguments: list[str], **_: object) -> None:
            Path(arguments[-1]).write_bytes(b"x" * 20)

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            source = directory / "source.mp4"
            output = directory / "output.mp4"
            source.write_bytes(b"s" * 10)
            output.write_bytes(b"existing")
            with (
                mock.patch.object(OPERATIONS, "mp4_layout", return_value=None),
                mock.patch.object(OPERATIONS, "probe", return_value=probe_data),
                mock.patch.object(OPERATIONS, "ffmpeg_run", side_effect=encode_larger),
                mock.patch.object(OPERATIONS, "copy_metadata_with_exiftool"),
                mock.patch.object(OPERATIONS, "apply_overrides"),
                mock.patch.object(OPERATIONS, "verify_files"),
                contextlib.redirect_stdout(io.StringIO()) as stdout,
            ):
                with self.assertRaisesRegex(
                    CORE.MediaError, "HEVC output is not smaller; refusing to publish"
                ):
                    OPERATIONS.transform(
                        source,
                        output,
                        mode="hevc",
                        overrides=METADATA.Overrides(),
                        force=True,
                    )
            self.assertEqual(output.read_bytes(), b"existing")
            self.assertEqual(list(directory.glob(".output.media-*")), [])
            self.assertNotIn("Output:", stdout.getvalue())

    def test_stream_verification_detects_loss_and_timing_changes(self) -> None:
        source = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 64,
                    "height": 48,
                    "time_base": "1/1000",
                    "duration": "1.0",
                },
                {
                    "codec_type": "subtitle",
                    "codec_name": "mov_text",
                    "time_base": "1/1000",
                    "duration": "1.0",
                },
            ],
            "format": {"duration": "1.0"},
            "chapters": [],
        }
        missing = {"streams": source["streams"][:1], "format": {"duration": "1.0"}}
        self.assertIn(
            "Stream count differs", VIDEO.compare_video_probes(source, missing, "remux")[0]
        )
        changed = {
            "streams": [dict(item) for item in source["streams"]],
            "format": {"duration": "1.2"},
            "chapters": [],
        }
        changed["streams"][1]["time_base"] = "1/48000"
        errors = VIDEO.compare_video_probes(source, changed, "remux")
        self.assertTrue(any("time base differs" in error for error in errors))
        self.assertTrue(any("Duration differs" in error for error in errors))

    def test_hevc_verification_checks_field_order_and_unscaled_sar(self) -> None:
        source = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 720,
                    "height": 576,
                    "sample_aspect_ratio": "16:15",
                    "field_order": "progressive",
                    "duration": "1.0",
                }
            ],
            "format": {"duration": "1.0"},
            "chapters": [],
        }
        target = {
            "streams": [
                {
                    **source["streams"][0],
                    "codec_name": "hevc",
                    "sample_aspect_ratio": "1:1",
                    "field_order": "tt",
                }
            ],
            "format": {"duration": "1.0"},
            "chapters": [],
        }
        errors = VIDEO.compare_video_probes(source, target, "hevc", expected_dimensions=(720, 576))
        self.assertTrue(any("sample aspect ratio differs" in error for error in errors))
        self.assertTrue(any("field order differs" in error for error in errors))

    def test_remux_rotation_verification_allows_only_display_matrix_change(self) -> None:
        source = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 64,
                    "height": 48,
                    "time_base": "1/1000",
                    "duration": "1.0",
                    "side_data_list": [{"side_data_type": "Content Light Level Metadata"}],
                }
            ],
            "format": {"duration": "1.0"},
            "chapters": [],
        }
        target = {
            "streams": [
                {
                    **source["streams"][0],
                    "side_data_list": [
                        {"side_data_type": "Content Light Level Metadata"},
                        {
                            "side_data_type": "Display Matrix",
                            "displaymatrix": ""
                            "\n00000000:            0       65536           0"
                            "\n00000001:       -65536           0           0"
                            "\n00000002:            0           0  1073741824\n",
                            "rotation": -90,
                        },
                    ],
                }
            ],
            "format": {"duration": "1.0"},
            "chapters": [],
        }
        self.assertEqual(
            VIDEO.compare_video_probes(source, target, "remux", expected_rotation=-90),
            [],
        )
        target["streams"][0]["side_data_list"][1]["rotation"] = 90
        self.assertTrue(
            any(
                "Video rotation differs" in error
                for error in VIDEO.compare_video_probes(
                    source, target, "remux", expected_rotation=-90
                )
            )
        )

    def test_zero_rotation_verification_accepts_implicit_identity_matrix(self) -> None:
        source = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 64,
                    "height": 48,
                    "time_base": "1/1000",
                    "duration": "1.0",
                }
            ],
            "format": {"duration": "1.0"},
            "chapters": [],
        }
        self.assertEqual(
            VIDEO.compare_video_probes(source, source, "remux", expected_rotation=0),
            [],
        )

    def test_nonzero_rotation_verification_requires_display_matrix(self) -> None:
        source_stream = {
            "codec_type": "video",
            "codec_name": "h264",
            "width": 64,
            "height": 48,
            "time_base": "1/1000",
            "duration": "1.0",
        }
        target_stream = {**source_stream, "tags": {"rotate": "90"}}
        source = {
            "streams": [source_stream],
            "format": {"duration": "1.0"},
            "chapters": [],
        }
        target = {
            "streams": [target_stream],
            "format": {"duration": "1.0"},
            "chapters": [],
        }
        self.assertIn(
            "Video display matrix differs from the requested rotation",
            VIDEO.compare_video_probes(source, target, "remux", expected_rotation=90),
        )

    def test_rotation_verification_rejects_noncanonical_display_matrix(self) -> None:
        stream = {
            "codec_type": "video",
            "side_data_list": [
                {
                    "side_data_type": "Display Matrix",
                    "displaymatrix": (
                        "\n00000000:            0       65536           1"
                        "\n00000001:       -65536           0           0"
                        "\n00000002:            0           0  1073741824\n"
                    ),
                    "rotation": -90,
                }
            ],
        }
        with self.assertRaisesRegex(CORE.MediaError, "non-canonical"):
            MP4.validate_display_matrix(stream)

    def test_rotation_validation_allows_translated_pure_rotation(self) -> None:
        stream = {
            "codec_type": "video",
            "width": 1920,
            "height": 1080,
            "side_data_list": [
                {
                    "side_data_type": "Display Matrix",
                    "displaymatrix": (
                        "\n00000000:            0       65536           0"
                        "\n00000001:       -65536           0           0"
                        "\n00000002:     70778880           0  1073741824\n"
                    ),
                    "rotation": -90,
                }
            ],
        }
        MP4.validate_display_matrix(stream)

    def test_format_and_chapter_timing_are_verified(self) -> None:
        source = {
            "streams": [],
            "format": {"start_time": "0.0", "duration": "10.0"},
            "chapters": [
                {
                    "time_base": "1/1000",
                    "start": 1000,
                    "start_time": "1.0",
                    "end": 2500,
                    "end_time": "2.5",
                    "tags": {"title": "Intro"},
                }
            ],
        }
        target = {
            "streams": [],
            "format": {"start_time": "0.0", "duration": "10.0"},
            "chapters": [
                {
                    "time_base": "1/1000",
                    "start": 1000,
                    "start_time": "1.0",
                    "end": 2500,
                    "end_time": "2.5",
                    "tags": {"title": "Intro"},
                }
            ],
        }
        self.assertEqual(VIDEO.compare_video_probes(source, target, "remux"), [])

        target["format"]["start_time"] = "0.01"
        self.assertTrue(
            any(
                "Format start_time differs" in error
                for error in VIDEO.compare_video_probes(source, target, "remux")
            )
        )

        target["format"]["start_time"] = "0.0"
        target["chapters"][0]["start_time"] = "1.1"
        self.assertTrue(
            any(
                "Chapter 0 start time differs" in error
                for error in VIDEO.compare_video_probes(source, target, "remux")
            )
        )

        target["chapters"][0]["start_time"] = "1.0"
        target["chapters"][0]["tags"] = {"title": "Changed"}
        self.assertTrue(
            any(
                "Chapter 0 metadata differs" in error
                for error in VIDEO.compare_video_probes(source, target, "remux")
            )
        )

    def test_copied_stream_packet_spec_excludes_video(self) -> None:
        source = {
            "streams": [
                {"index": 0, "codec_type": "video"},
                {"index": 1, "codec_type": "audio"},
                {"index": 2, "codec_type": "subtitle"},
            ],
        }
        target = {
            "streams": [
                {"index": 0, "codec_type": "video"},
                {"index": 1, "codec_type": "audio"},
                {"index": 2, "codec_type": "subtitle"},
            ],
        }
        self.assertEqual(
            VIDEO.copied_stream_packet_spec(source, target),
            ((1, 2), (1, 2), (1, 2)),
        )
        target["streams"][1]["codec_type"] = "data"
        self.assertIsNone(VIDEO.copied_stream_packet_spec(source, target))

    def test_hevc_verification_proves_copied_stream_packets(self) -> None:
        source_probe = {
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 64,
                    "height": 48,
                    "time_base": "1/1000",
                    "start_time": "0",
                    "duration": "1",
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "codec_name": "aac",
                    "time_base": "1/48000",
                    "start_time": "0",
                    "duration": "1",
                    "extradata_size": 0,
                    "extradata_hash": None,
                    "disposition": {},
                    "side_data_list": [],
                },
            ],
            "format": {"start_time": "0", "duration": "1"},
            "chapters": [],
        }
        target_probe = {
            "streams": [
                {
                    **source_probe["streams"][0],
                    "codec_name": "hevc",
                },
                dict(source_probe["streams"][1]),
            ],
            "format": dict(source_probe["format"]),
            "chapters": [],
        }
        frames = (VIDEO.FrameTiming(0.0, 1.0, False),)
        source_digest = VIDEO.PacketDigest(2, "a" * 64, 0)
        target_digest = VIDEO.PacketDigest(2, "b" * 64, 0)

        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
            target = Path(temporary) / "target.mp4"
            for digest, expected_errors in (
                (source_digest, []),
                (target_digest, ["Stream 1 packets differ"]),
            ):
                with (
                    mock.patch.object(VIDEO, "exif_json", return_value={}),
                    mock.patch.object(METADATA, "exif_json", return_value={}),
                    mock.patch.object(VIDEO, "probe", side_effect=[source_probe, target_probe]),
                    mock.patch.object(VIDEO, "video_frame_timings", side_effect=[frames, frames]),
                    mock.patch.object(VIDEO, "mp4_layout", return_value=mock.Mock(faststart=True)),
                    mock.patch.object(
                        VIDEO,
                        "remux_packet_digests",
                        side_effect=[(source_digest,), (digest,)],
                    ) as packet_digests,
                ):
                    errors = VIDEO.compare_metadata(
                        source,
                        target,
                        METADATA.Overrides(),
                        "hevc",
                        expected_dimensions=(64, 48),
                    )
                self.assertEqual(
                    [error for error in errors if "packets differ" in error],
                    expected_errors,
                )
                self.assertEqual(packet_digests.call_count, 2)
                self.assertEqual(packet_digests.call_args_list[0].args[1], (1,))
                self.assertEqual(packet_digests.call_args_list[1].args[1], (1,))

    def test_hevc_metadata_verification_uses_b_frame_packet_timing(self) -> None:
        colors = {
            "color_range": "tv",
            "color_space": "bt709",
            "color_transfer": "bt709",
            "color_primaries": "bt709",
            "chroma_location": "left",
        }
        source_probe = {
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 1080,
                    "height": 1440,
                    "time_base": "1/90000",
                    "start_time": "0.017800",
                    "duration": "11.264656",
                    "nb_frames": "344",
                    "field_order": "progressive",
                    "has_b_frames": 0,
                    **colors,
                }
            ],
            "format": {"start_time": "0", "duration": "11.282456"},
            "chapters": [],
        }
        target_probe = {
            "streams": [
                {
                    **source_probe["streams"][0],
                    "codec_name": "hevc",
                    "duration": "11.206789",
                    "has_b_frames": 2,
                }
            ],
            "format": {"start_time": "0", "duration": "11.263333"},
            "chapters": [],
        }
        source_frames = (VIDEO.FrameTiming(11.245156, 0.037300),)
        target_frames = (VIDEO.FrameTiming(11.245156, 0.034244),)
        packet_timings = (
            VIDEO.VideoPacketTiming(11.264656, 11.282456),
            VIDEO.VideoPacketTiming(11.206789, 11.279400),
        )
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
            target = Path(temporary) / "target.mp4"
            with (
                mock.patch.object(VIDEO, "exif_json", return_value={}),
                mock.patch.object(METADATA, "exif_json", return_value={}),
                mock.patch.object(VIDEO, "probe", side_effect=[source_probe, target_probe]),
                mock.patch.object(
                    VIDEO,
                    "video_frame_timings",
                    side_effect=[source_frames, target_frames],
                ),
                mock.patch.object(
                    VIDEO, "video_packet_timing", side_effect=packet_timings
                ) as packet_timing,
                mock.patch.object(VIDEO, "mp4_layout", return_value=mock.Mock(faststart=True)),
            ):
                self.assertEqual(
                    VIDEO.compare_metadata(
                        source,
                        target,
                        METADATA.Overrides(),
                        "hevc",
                        expected_dimensions=(1080, 1440),
                    ),
                    [],
                )
            self.assertEqual(packet_timing.call_count, 2)

    def test_packet_digest_ignores_unrequested_streams(self) -> None:
        process = mock.Mock()
        process.stdout = io.StringIO(
            "stream_index=0|pts=0|dts=0|duration=1|flags=K__|"
            "data_hash=SHA256:" + "a" * 64 + "\n"
            "stream_index=1|pts=0|dts=0|duration=1|flags=K__|"
            "data_hash=SHA256:" + "b" * 64 + "\n"
        )
        process.wait.return_value = 0
        with mock.patch.object(VIDEO, "require_tool", return_value="ffprobe"):
            with mock.patch.object(VIDEO.subprocess, "Popen", return_value=process):
                digests = VIDEO.remux_packet_digests(Path("source.mp4"), (1,))
        self.assertEqual(len(digests), 1)
        self.assertEqual(digests[0].count, 1)

    def test_video_packet_timing_streams_and_rejects_malformed_values(self) -> None:
        process = mock.Mock()
        process.stdout = io.StringIO(
            "pts_time=0.100000|dts_time=0.000000|duration_time=0.040000\n"
            "pts_time=0.060000|dts_time=0.040000|duration_time=0.060000\n"
        )
        process.wait.return_value = 0
        with (
            mock.patch.object(VIDEO, "require_tool", return_value="ffprobe"),
            mock.patch.object(VIDEO.subprocess, "Popen", return_value=process),
        ):
            self.assertEqual(
                VIDEO.video_packet_timing(Path("source.mp4")),
                VIDEO.VideoPacketTiming(0.1, 0.14),
            )

        malformed = mock.Mock()
        malformed.stdout = io.StringIO("pts_time=0.0|dts_time=N/A|duration_time=0.04\n")
        malformed.wait.return_value = 0
        with (
            mock.patch.object(VIDEO, "require_tool", return_value="ffprobe"),
            mock.patch.object(VIDEO.subprocess, "Popen", return_value=malformed),
            self.assertRaisesRegex(CORE.MediaError, "malformed packet timing"),
        ):
            VIDEO.video_packet_timing(Path("source.mp4"))

    def test_stream_verification_allows_container_rounding_only(self) -> None:
        self.assertEqual(VIDEO.stream_timing_tolerance({}, {}), 0.002)
        self.assertEqual(
            VIDEO.stream_timing_tolerance(
                {"time_base": "1/90000"},
                {"time_base": "1/1"},
                maximum=VIDEO.TIMING_ROUNDING_TOLERANCE,
            ),
            0.002,
        )
        source = {
            "streams": [
                {
                    "codec_type": "audio",
                    "codec_name": "aac",
                    "time_base": "1/48000",
                    "duration": "85.652",
                }
            ],
            "format": {"duration": "85.652"},
            "chapters": [],
        }
        rounded = {
            "streams": [
                {
                    "codec_type": "audio",
                    "codec_name": "aac",
                    "time_base": "1/48000",
                    "duration": "85.653333",
                }
            ],
            "format": {"duration": "85.652"},
            "chapters": [],
        }
        self.assertEqual(VIDEO.compare_video_probes(source, rounded, "remux"), [])
        rounded["streams"][0]["duration"] = "85.657"
        self.assertTrue(
            any(
                "duration differs" in error
                for error in VIDEO.compare_video_probes(source, rounded, "remux")
            )
        )

    def test_remux_verification_allows_duration_change_with_packet_proof(self) -> None:
        source = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "hevc",
                    "width": 1920,
                    "height": 1080,
                    "time_base": "1/90000",
                    "start_time": "0.0",
                    "duration": "378.659",
                    "nb_frames": "11299",
                    "extradata_size": 156,
                    "extradata_hash": "SHA256:abc",
                    "disposition": {},
                    "side_data_list": [],
                }
            ],
            "format": {"duration": "378.874083"},
            "chapters": [],
        }
        target = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "hevc",
                    "width": 1920,
                    "height": 1080,
                    "time_base": "1/90000",
                    "start_time": "0.0",
                    "duration": "378.525067",
                    "nb_frames": "11299",
                    "extradata_size": 156,
                    "extradata_hash": "SHA256:abc",
                    "disposition": {},
                    "side_data_list": [],
                }
            ],
            "format": {"duration": "378.874083"},
            "chapters": [],
        }
        self.assertTrue(
            any(
                "duration differs" in error
                for error in VIDEO.compare_video_probes(source, target, "remux")
            )
        )
        self.assertEqual(
            VIDEO.compare_video_probes(
                source,
                target,
                "remux",
                remux_packet_proof=(VIDEO.PacketDigest(11299, "a" * 64, 12054),),
            ),
            [],
        )
        target["format"]["duration"] = "0"
        self.assertTrue(
            any(
                error.startswith("Duration differs")
                for error in VIDEO.compare_video_probes(
                    source,
                    target,
                    "remux",
                    remux_packet_proof=(VIDEO.PacketDigest(11299, "a" * 64, 12054),),
                )
            )
        )
        target["format"]["duration"] = "378.874083"
        target["streams"][0]["extradata_hash"] = "SHA256:changed"
        errors = VIDEO.compare_video_probes(
            source,
            target,
            "remux",
            remux_packet_proof=(VIDEO.PacketDigest(11299, "a" * 64, 12054),),
        )
        self.assertTrue(any("extradata_hash differs" in error for error in errors))
        self.assertTrue(any("duration differs" in error for error in errors))

    def test_remux_packet_proof_remains_fail_closed(self) -> None:
        digest = VIDEO.PacketDigest(100, "a" * 64, 0)
        self.assertEqual(
            VIDEO.compare_remux_packet_digests((digest,), (digest,)),
            [],
        )
        self.assertTrue(
            any(
                "packets differ" in error
                for error in VIDEO.compare_remux_packet_digests(
                    (digest,), (VIDEO.PacketDigest(99, "a" * 64, 0),)
                )
            )
        )
        empty = VIDEO.PacketDigest(0, hashlib.sha256().hexdigest(), 0)
        self.assertTrue(
            any(
                "unavailable" in error
                for error in VIDEO.compare_remux_packet_digests((empty,), (empty,))
            )
        )

    def test_hevc_verification_allows_proven_final_frame_rounding(self) -> None:
        source = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 1920,
                    "height": 1080,
                    "r_frame_rate": "30/1",
                    "time_base": "1/90000",
                    "start_time": "0.011700",
                    "duration": "279.884078",
                    "nb_frames": "6984",
                }
            ],
            "format": {"duration": "279.895778"},
            "chapters": [],
        }
        target = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "hevc",
                    "width": 1920,
                    "height": 1080,
                    "r_frame_rate": "30/1",
                    "time_base": "1/90000",
                    "start_time": "0.011700",
                    "duration": "279.867611",
                    "nb_frames": "6984",
                }
            ],
            "format": {"duration": "279.879311"},
            "chapters": [],
        }
        frame_errors, timing_proof = VIDEO.compare_hevc_frame_timings(
            (
                VIDEO.FrameTiming(0.0, 0.033333),
                VIDEO.FrameTiming(0.033333, 0.050000),
                VIDEO.FrameTiming(0.083333, 0.033333),
                VIDEO.FrameTiming(0.116666, 0.033333),
            ),
            (
                VIDEO.FrameTiming(0.0, 0.033333),
                VIDEO.FrameTiming(0.033333, 0.050000),
                VIDEO.FrameTiming(0.083333, 0.033333),
                VIDEO.FrameTiming(0.116666, 0.033333),
            ),
            0.002,
        )
        self.assertEqual(frame_errors, [])
        self.assertIsNotNone(timing_proof)
        assert timing_proof is not None
        self.assertAlmostEqual(timing_proof.endpoint_delta, 0.0)
        duration_delta = VIDEO.proven_hevc_duration_delta(source, target, timing_proof)
        self.assertAlmostEqual(duration_delta, -0.016467)
        self.assertEqual(
            VIDEO.compare_video_probes(
                source,
                target,
                "hevc",
                expected_dimensions=(1920, 1080),
                allowed_hevc_duration_delta=duration_delta,
            ),
            [],
        )

        target["format"]["duration"] = "279.870000"
        errors = VIDEO.compare_video_probes(
            source,
            target,
            "hevc",
            expected_dimensions=(1920, 1080),
            allowed_hevc_duration_delta=duration_delta,
        )
        self.assertFalse(any("Stream 0 duration differs" in error for error in errors))
        self.assertTrue(any("Duration differs" in error for error in errors))

        target["format"]["duration"] = "279.879311"
        target["streams"][0]["duration"] = "279.800000"
        self.assertAlmostEqual(
            VIDEO.proven_hevc_duration_delta(source, target, timing_proof),
            timing_proof.endpoint_delta,
        )

        target["streams"][0]["duration"] = "279.867611"
        target["streams"][0]["codec_name"] = "h264"
        errors = VIDEO.compare_video_probes(
            source,
            target,
            "remux",
            allowed_hevc_duration_delta=duration_delta,
        )
        self.assertTrue(any("Stream 0 duration differs" in error for error in errors))
        self.assertTrue(any("Duration differs" in error for error in errors))

    def test_hevc_verification_allows_packet_proven_b_frame_durations(self) -> None:
        source = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 1080,
                    "height": 1440,
                    "time_base": "1/90000",
                    "start_time": "0.017800",
                    "duration": "11.264656",
                    "nb_frames": "344",
                    "has_b_frames": 0,
                }
            ],
            "format": {"start_time": "0.0", "duration": "11.282456"},
            "chapters": [],
        }
        target = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "hevc",
                    "width": 1080,
                    "height": 1440,
                    "time_base": "1/90000",
                    "start_time": "0.017800",
                    "duration": "11.206789",
                    "nb_frames": "344",
                    "has_b_frames": 2,
                }
            ],
            "format": {"start_time": "0.0", "duration": "11.263333"},
            "chapters": [],
        }
        frame_proof = VIDEO.FrameTimingProof(
            endpoint_delta=-0.003056,
            source_final_duration=0.037300,
            source_final_timestamp=11.245156,
            target_final_timestamp=11.245156,
            target_final_duration=0.034244,
        )
        proof = VIDEO.proven_hevc_duration_deltas(
            source,
            target,
            frame_proof,
            source_packet_timing=VIDEO.VideoPacketTiming(11.264656, 11.282456),
            target_packet_timing=VIDEO.VideoPacketTiming(11.206789, 11.279400),
        )
        self.assertIsNotNone(proof)
        assert proof is not None
        self.assertAlmostEqual(proof.stream_delta, -0.057867)
        self.assertAlmostEqual(proof.format_delta, -0.019123)
        self.assertEqual(
            VIDEO.compare_video_probes(
                source,
                target,
                "hevc",
                expected_dimensions=(1080, 1440),
                hevc_duration_proof=proof,
            ),
            [],
        )

        self.assertIsNone(
            VIDEO.proven_hevc_duration_deltas(
                source,
                target,
                frame_proof,
                source_packet_timing=VIDEO.VideoPacketTiming(11.264656, 11.282456),
                target_packet_timing=VIDEO.VideoPacketTiming(11.0, 11.279400),
            )
        )
        clipped_target = {
            **target,
            "format": {"start_time": "0.0", "duration": "11.20"},
        }
        self.assertIsNone(
            VIDEO.proven_hevc_duration_deltas(
                source,
                clipped_target,
                frame_proof,
                source_packet_timing=VIDEO.VideoPacketTiming(11.264656, 11.282456),
                target_packet_timing=VIDEO.VideoPacketTiming(11.206789, 11.279400),
            )
        )

        coarse_target = {
            **target,
            "streams": [{**target["streams"][0], "time_base": "1/1"}],
        }
        self.assertIsNone(
            VIDEO.proven_hevc_duration_deltas(
                source,
                coarse_target,
                frame_proof,
                source_packet_timing=VIDEO.VideoPacketTiming(11.264656, 11.282456),
                target_packet_timing=VIDEO.VideoPacketTiming(11.7, 11.279400),
            )
        )
        self.assertIsNone(
            VIDEO.proven_hevc_duration_deltas(
                source,
                target,
                frame_proof,
                source_packet_timing=VIDEO.VideoPacketTiming(11.264656, 11.282456),
                target_packet_timing=VIDEO.VideoPacketTiming(11.206789, 11.25),
            )
        )
        for malformed_b_frames in (True, "1.9", "17", float("inf")):
            with self.subTest(has_b_frames=malformed_b_frames):
                malformed_target = {
                    **target,
                    "streams": [
                        {
                            **target["streams"][0],
                            "has_b_frames": malformed_b_frames,
                        }
                    ],
                }
                self.assertIsNone(
                    VIDEO.proven_hevc_duration_deltas(
                        source,
                        malformed_target,
                        frame_proof,
                        source_packet_timing=VIDEO.VideoPacketTiming(11.264656, 11.282456),
                        target_packet_timing=VIDEO.VideoPacketTiming(11.206789, 11.279400),
                    )
                )

    def test_hevc_probe_rejects_missing_durations_and_inferred_color(self) -> None:
        source = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 64,
                    "height": 48,
                    "time_base": "1/90000",
                    "duration": "N/A",
                }
            ],
            "format": {},
            "chapters": [],
        }
        target = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "hevc",
                    "width": 64,
                    "height": 48,
                    "time_base": "1/90000",
                    "duration": "1",
                    "color_space": "bt709",
                }
            ],
            "format": {"duration": "1"},
            "chapters": [],
        }
        errors = VIDEO.compare_video_probes(source, target, "hevc", expected_dimensions=(64, 48))
        self.assertTrue(any("source video stream duration" in error for error in errors))
        self.assertTrue(any("source format duration" in error for error in errors))
        self.assertTrue(any("color_space differs" in error for error in errors))

    def test_hevc_frame_timing_remains_fail_closed(self) -> None:
        source = (
            VIDEO.FrameTiming(0.0, 0.033333),
            VIDEO.FrameTiming(0.033333, 0.050000),
            VIDEO.FrameTiming(0.083333, 0.033333),
            VIDEO.FrameTiming(0.116666, 0.033333),
        )
        cases = {
            "frame count": source[:-1],
            "timestamp": (
                source[0],
                VIDEO.FrameTiming(0.043333, 0.050000),
                *source[2:],
            ),
            "endpoint": (
                *source[:-1],
                VIDEO.FrameTiming(0.116666, 0.080000),
            ),
        }
        for expected, target in cases.items():
            with self.subTest(expected=expected):
                errors, timing_proof = VIDEO.compare_hevc_frame_timings(source, target, 0.002)
                self.assertTrue(any(expected in error.lower() for error in errors))
                self.assertIsNone(timing_proof)

    def test_hevc_frame_timing_allows_decode_order_duration_reassignment(self) -> None:
        source_frames = (
            VIDEO.FrameTiming(6.161067, 0.033289),
            VIDEO.FrameTiming(6.194356, 0.033300),
            VIDEO.FrameTiming(6.227656, 0.033300),
        )
        target_frames = (
            VIDEO.FrameTiming(6.161067, 0.033300),
            VIDEO.FrameTiming(6.194356, 0.033300),
            VIDEO.FrameTiming(6.227656, 0.133189),
        )
        source_probe = {
            "streams": [
                {
                    "codec_type": "video",
                    "time_base": "1/90000",
                    "duration": "6.260956",
                }
            ],
            "format": {"duration": "6.269896"},
        }
        target_probe = {
            "streams": [
                {
                    "codec_type": "video",
                    "time_base": "1/90000",
                    "duration": "6.260956",
                }
            ],
            "format": {"duration": "6.269896"},
        }
        fallback = VIDEO.matching_hevc_duration_delta(
            source_probe, target_probe, source_frames[-1].duration
        )
        errors, timing_proof = VIDEO.compare_hevc_frame_timings(
            source_frames, target_frames, 0.002, fallback
        )

        self.assertEqual(fallback, 0.0)
        self.assertEqual(errors, [])
        self.assertIsNotNone(timing_proof)
        assert timing_proof is not None
        self.assertEqual(timing_proof.endpoint_delta, 0.0)

        shifted_target_frames = tuple(
            VIDEO.FrameTiming(frame.timestamp + 1.0, frame.duration) for frame in target_frames
        )
        errors, timing_proof = VIDEO.compare_hevc_frame_timings(
            source_frames,
            shifted_target_frames,
            VIDEO.stream_timing_tolerance(
                source_probe["streams"][0],
                {**target_probe["streams"][0], "time_base": "1/1"},
                maximum=VIDEO.TIMING_ROUNDING_TOLERANCE,
            ),
            fallback,
        )
        self.assertTrue(any("timestamp" in error.lower() for error in errors))
        self.assertIsNone(timing_proof)

        target_probe["streams"][0]["duration"] = "6.293956"
        target_probe["format"]["duration"] = "6.304795"
        self.assertIsNone(
            VIDEO.matching_hevc_duration_delta(
                source_probe, target_probe, source_frames[-1].duration
            )
        )
        errors, timing_proof = VIDEO.compare_hevc_frame_timings(source_frames, target_frames, 0.002)
        self.assertTrue(any("endpoint" in error.lower() for error in errors))
        self.assertIsNone(timing_proof)

        self.assertIsNone(
            VIDEO.matching_hevc_duration_delta(source_probe, target_probe, float("nan"))
        )

    def test_hevc_probe_rejects_coarse_time_base_duration_drift(self) -> None:
        source = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 1920,
                    "height": 1080,
                    "time_base": "1/90000",
                    "start_time": "0.0",
                    "duration": "10.0",
                }
            ],
            "format": {"duration": "10.0"},
            "chapters": [],
        }
        target = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "hevc",
                    "width": 1920,
                    "height": 1080,
                    "time_base": "1/1",
                    "start_time": "0.0",
                    "duration": "10.5",
                }
            ],
            "format": {"duration": "10.0"},
            "chapters": [],
        }

        errors = VIDEO.compare_video_probes(
            source,
            target,
            "hevc",
            expected_dimensions=(1920, 1080),
            allowed_hevc_duration_delta=0.0,
        )
        self.assertTrue(any("Stream 0 duration differs" in error for error in errors))

    def test_hevc_probe_verification_rejects_ambiguous_streams(self) -> None:
        source = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 1920,
                    "height": 1080,
                    "r_frame_rate": "30/1",
                    "time_base": "1/90000",
                    "start_time": "0.011700",
                    "duration": "279.884078",
                    "nb_frames": "N/A",
                }
            ],
            "format": {"duration": "279.895778"},
            "chapters": [],
        }
        target = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "hevc",
                    "width": 1920,
                    "height": 1080,
                    "r_frame_rate": "30/1",
                    "time_base": "1/90000",
                    "start_time": "0.011700",
                    "duration": "279.884078",
                    "nb_frames": "N/A",
                }
            ],
            "format": {"duration": "279.895778"},
            "chapters": [],
        }
        errors = VIDEO.compare_video_probes(
            source, target, "hevc", expected_dimensions=(1920, 1080)
        )
        self.assertTrue(any("frame count is malformed" in error.lower() for error in errors))

        source["streams"].append(dict(source["streams"][0]))
        target["streams"].append(dict(target["streams"][0]))
        self.assertEqual(
            VIDEO.compare_video_probes(source, target, "hevc", expected_dimensions=(1920, 1080)),
            ["HEVC verification requires exactly one video stream"],
        )

    def test_video_frame_timings_rejects_malformed_values(self) -> None:
        malformed = subprocess.CompletedProcess(
            [],
            0,
            stdout='{"frames":[{"best_effort_timestamp_time":"0","duration_time":"N/A"}]}',
            stderr="",
        )
        with mock.patch.object(VIDEO, "require_tool", return_value="ffprobe"):
            with mock.patch.object(VIDEO, "run", return_value=malformed):
                with self.assertRaisesRegex(CORE.MediaError, "Malformed video frame timing"):
                    VIDEO.video_frame_timings(Path("source.mp4"))

    def test_video_frame_timings_rejects_non_objects_and_non_increasing_timestamps(self) -> None:
        frame = {"best_effort_timestamp_time": "1", "duration_time": "1", "interlaced_frame": 0}
        for frames, message in (
            ([None], "Malformed video frame 0"),
            ([frame, frame], "Non-increasing video timestamp at frame 1"),
            (
                [frame, {**frame, "best_effort_timestamp_time": "0"}],
                "Non-increasing video timestamp at frame 1",
            ),
        ):
            result = subprocess.CompletedProcess(
                [], 0, stdout=json.dumps({"frames": frames}), stderr=""
            )
            with (
                self.subTest(frames=frames),
                mock.patch.object(VIDEO, "require_tool", return_value="ffprobe"),
                mock.patch.object(VIDEO, "run", return_value=result),
                self.assertRaisesRegex(CORE.MediaError, message),
            ):
                VIDEO.video_frame_timings(Path("source.mp4"))

    def test_video_frame_interlace_flags_fail_closed(self) -> None:
        for value in (0, 1, None, "0", "unknown", False, True, 0.0, 2):
            with self.subTest(value=value):
                frame = {"best_effort_timestamp_time": "0", "duration_time": "1"}
                if value is not None:
                    frame["interlaced_frame"] = value
                result = subprocess.CompletedProcess(
                    [], 0, stdout=json.dumps({"frames": [frame]}), stderr=""
                )
                with (
                    mock.patch.object(VIDEO, "require_tool", return_value="ffprobe"),
                    mock.patch.object(VIDEO, "run", return_value=result),
                ):
                    frames = VIDEO.video_frame_timings(Path("source.mp4"))
                stream = {"field_order": "unknown", "nb_frames": "1"}
                if type(value) is int and value == 0:
                    self.assertEqual(
                        VIDEO.progressive_hevc_stream(stream, frames)["field_order"], "progressive"
                    )
                else:
                    with self.assertRaisesRegex(CORE.MediaError, "field order"):
                        VIDEO.progressive_hevc_stream(stream, frames)

    def test_progressive_frame_proof_rejects_malformed_reported_counts(self) -> None:
        frames = (VIDEO.FrameTiming(0, 1, False),)
        for count in ("N/A", "0", "2", True, "invalid"):
            with self.subTest(count=count):
                with self.assertRaisesRegex(CORE.MediaError, "frame count"):
                    VIDEO.progressive_hevc_stream({"nb_frames": count}, frames)

    def test_video_frame_probe_rejects_decode_errors_and_empty_data(self) -> None:
        valid = '{"frames":[{"best_effort_timestamp_time":"0","duration_time":"1","interlaced_frame":0}]}'
        for output, diagnostics in (
            (valid, "decode error"),
            ("{}", ""),
            ('{"frames":[]}', ""),
            ("invalid", ""),
        ):
            with self.subTest(output=output, diagnostics=diagnostics):
                result = subprocess.CompletedProcess([], 0, stdout=output, stderr=diagnostics)
                with (
                    mock.patch.object(VIDEO, "require_tool", return_value="ffprobe"),
                    mock.patch.object(VIDEO, "run", return_value=result),
                    self.assertRaises(CORE.MediaError),
                ):
                    VIDEO.video_frame_timings(Path("source.mp4"))
        with (
            mock.patch.object(VIDEO, "require_tool", return_value="ffprobe"),
            mock.patch.object(VIDEO, "run", side_effect=CORE.MediaError("Command failed")),
            self.assertRaisesRegex(CORE.MediaError, "Command failed"),
        ):
            VIDEO.video_frame_timings(Path("source.mp4"))

    def test_hevc_verification_requires_expected_dimensions(self) -> None:
        source = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 3840,
                    "height": 2160,
                    "duration": "1.0",
                }
            ],
            "format": {"duration": "1.0"},
            "chapters": [],
        }
        target = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "hevc",
                    "width": 1920,
                    "height": 1080,
                    "duration": "1.0",
                }
            ],
            "format": {"duration": "1.0"},
            "chapters": [],
        }
        errors = VIDEO.compare_video_probes(
            source, target, "hevc", expected_dimensions=(3840, 2160)
        )
        self.assertTrue(any("Video dimensions differ" in error for error in errors))
        self.assertEqual(
            VIDEO.compare_video_probes(source, target, "hevc", expected_dimensions=(1920, 1080)),
            [],
        )
        target["streams"][0]["sample_aspect_ratio"] = "2:1"
        self.assertTrue(
            any(
                "sample aspect ratio is not square" in error
                for error in VIDEO.compare_video_probes(
                    source,
                    target,
                    "hevc",
                    expected_dimensions=(1920, 1080),
                    require_square_pixels=True,
                )
            )
        )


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
        tool = mock.patch.object(OPERATIONS, "require_tool", return_value="exiftool")
        tool.start()
        self.addCleanup(tool.stop)
        self.stdout = io.StringIO()
        redirect = contextlib.redirect_stdout(self.stdout)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def test_validation_reports_mismatch_alongside_missing_gps(self) -> None:
        self.assertEqual(MEDIA.main(["validate", str(self.source)]), 1)
        self.assertIn("expected .webp, found .jpg", self.stdout.getvalue())
        self.assertIn("missing or invalid GPS", self.stdout.getvalue())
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
                self.assertEqual(MEDIA.main(["validate", str(self.source)]), 1)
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

        with mock.patch.object(Path, "unlink", autospec=True, side_effect=fail_second):
            with self.assertRaisesRegex(CORE.MediaError, "simulated unlink failure"):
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
        ):
            with self.assertRaisesRegex(CORE.MediaError, "Rollback incomplete") as error:
                OPERATIONS.publish_extension_fixes(fixes)
        self.assertIn(str(self.output), str(error.exception))
        self.assertEqual(self.output.read_bytes(), b"synthetic image contents and metadata")
        self.assertEqual(second.read_bytes(), b"second")


@unittest.skipUnless(
    shutil.which("ffmpeg") and shutil.which("exiftool"), "FFmpeg/ExifTool unavailable"
)
class ExtensionIntegrationTests(unittest.TestCase):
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
                        self.assertEqual(MEDIA.main(["validate", str(source)]), 1)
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


class PathSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.source = self.directory / "source.mp4"
        self.source.write_bytes(b"source")

    def test_rejects_same_file_and_existing_output(self) -> None:
        with self.assertRaises(CORE.MediaError):
            OPERATIONS.validate_output_path(self.source.resolve(), self.source, False)
        output = self.directory / "output.mp4"
        output.write_bytes(b"existing")
        with self.assertRaises(CORE.MediaError):
            OPERATIONS.validate_output_path(self.source.resolve(), output, False)

    def test_rejects_hardlink_and_symlink_outputs(self) -> None:
        hardlink = self.directory / "hardlink.mp4"
        os.link(self.source, hardlink)
        with self.assertRaises(CORE.MediaError):
            OPERATIONS.validate_output_path(self.source.resolve(), hardlink, True)
        symlink = self.directory / "symlink.mp4"
        try:
            symlink.symlink_to(self.source)
        except OSError as error:
            self.skipTest(f"symlinks are unavailable: {error}")
        with self.assertRaises(CORE.MediaError):
            OPERATIONS.validate_output_path(self.source.resolve(), symlink, True)

    def test_temporary_output_exists_for_cleanup(self) -> None:
        temporary = OPERATIONS.temporary_output(self.directory / "output.mp4")
        self.addCleanup(temporary.unlink, missing_ok=True)
        self.assertTrue(temporary.is_file())

    def test_publication_rejects_an_output_that_appeared_with_force(self) -> None:
        output = self.directory / "output.mp4"
        target = OPERATIONS.validate_output_path(self.source.resolve(), output, True)
        temporary = OPERATIONS.temporary_output(output)
        self.addCleanup(temporary.unlink, missing_ok=True)
        temporary.write_bytes(b"prepared")
        output.write_bytes(b"appeared")
        with self.assertRaisesRegex(CORE.MediaError, "appeared before publication"):
            OPERATIONS.publish(temporary, target)
        self.assertEqual(output.read_bytes(), b"appeared")

    def test_publication_rejects_a_changed_forced_output(self) -> None:
        output = self.directory / "output.mp4"
        output.write_bytes(b"original")
        target = OPERATIONS.validate_output_path(self.source.resolve(), output, True)
        temporary = OPERATIONS.temporary_output(output)
        self.addCleanup(temporary.unlink, missing_ok=True)
        temporary.write_bytes(b"prepared")
        output.write_bytes(b"changed after validation")
        with self.assertRaisesRegex(CORE.MediaError, "changed before publication"):
            OPERATIONS.publish(temporary, target)
        self.assertEqual(output.read_bytes(), b"changed after validation")

    def test_ffmpeg_transform_rejects_images(self) -> None:
        image = self.directory / "source.jpg"
        image.write_bytes(b"image")
        with self.assertRaisesRegex(CORE.MediaError, "videos only"):
            OPERATIONS.transform(
                image,
                self.directory / "output.jpg",
                mode="hevc",
                overrides=METADATA.Overrides(),
                force=False,
            )

    def test_failed_field_order_proof_preserves_source_and_forced_output(self) -> None:
        output = self.directory / "output.mp4"
        output.write_bytes(b"existing output")
        stream = {
            "index": 0,
            "codec_type": "video",
            "codec_name": "h264",
            "width": 64,
            "height": 48,
            "pix_fmt": "yuv420p",
            "nb_frames": "1",
            "duration": "1",
        }
        source_probe = {"streams": [stream], "format": {"duration": "1"}}
        target_probe = {
            "streams": [{**stream, "codec_name": "hevc"}],
            "format": {"duration": "1"},
        }
        invalid_frames = (VIDEO.FrameTiming(0, 1, True),)
        for failure_stage in ("preflight", "verification"):
            with self.subTest(failure_stage=failure_stage):
                with (
                    mock.patch.object(OPERATIONS, "mp4_layout", return_value=None),
                    mock.patch.object(
                        OPERATIONS, "copy_transform_without_ffmpeg", return_value=False
                    ),
                    mock.patch.object(OPERATIONS, "probe", return_value=source_probe),
                    mock.patch.object(OPERATIONS, "ffmpeg_run") as encode,
                    mock.patch.object(VIDEO, "video_frame_timings", return_value=invalid_frames),
                    contextlib.ExitStack() as stack,
                ):
                    if failure_stage == "verification":
                        stack.enter_context(
                            mock.patch.object(OPERATIONS, "ffmpeg_transform", return_value=(64, 48))
                        )
                        stack.enter_context(mock.patch.object(VIDEO, "exif_json", return_value={}))
                        stack.enter_context(
                            mock.patch.object(METADATA, "exif_json", return_value={})
                        )
                        stack.enter_context(
                            mock.patch.object(
                                VIDEO, "probe", side_effect=[source_probe, target_probe]
                            )
                        )
                    with self.assertRaisesRegex(CORE.MediaError, "field order"):
                        OPERATIONS.transform(
                            self.source,
                            output,
                            mode="hevc",
                            overrides=METADATA.Overrides(),
                            force=True,
                        )
                encode.assert_not_called()
                self.assertEqual(self.source.read_bytes(), b"source")
                self.assertEqual(output.read_bytes(), b"existing output")
                self.assertEqual(set(self.directory.iterdir()), {self.source, output})

    def test_writable_paths_reject_symlinks(self) -> None:
        target = self.directory / "target.mp4"
        target.write_bytes(b"target")
        symlink = self.directory / "target-link.mp4"
        try:
            symlink.symlink_to(target)
        except OSError as error:
            self.skipTest(f"symlinks are unavailable: {error}")
        with self.assertRaisesRegex(CORE.MediaError, "symbolic-link"):
            CORE.require_writable_file(symlink, "Target")
        with self.assertRaisesRegex(CORE.MediaError, "symbolic-link"):
            OPERATIONS.metadata_copy(self.source, symlink)

    def test_failed_edit_verification_does_not_change_original(self) -> None:
        image = self.directory / "source.jpg"
        image.write_bytes(b"original")

        def change_temporary(path: Path, *_: object, **__: object) -> None:
            path.write_bytes(b"changed")

        with mock.patch.object(OPERATIONS, "apply_overrides", side_effect=change_temporary):
            with mock.patch.object(OPERATIONS, "compare_metadata", return_value=["failure"]):
                with self.assertRaisesRegex(CORE.MediaError, "verification failed"):
                    OPERATIONS.prepare_edit(image, METADATA.Overrides(tagadd=["test"]))
        self.assertEqual(image.read_bytes(), b"original")

    def test_batch_publication_rolls_back_on_failure(self) -> None:
        first = self.directory / "first.jpg"
        second = self.directory / "second.jpg"
        first.write_bytes(b"first-old")
        second.write_bytes(b"second-old")
        first_temporary = self.directory / ".first-prepared.jpg"
        second_temporary = self.directory / ".second-prepared.jpg"
        first_temporary.write_bytes(b"first-new")
        second_temporary.write_bytes(b"second-new")
        prepared = [
            OPERATIONS.PreparedEdit(first, first_temporary, OPERATIONS.file_identity(first)),
            OPERATIONS.PreparedEdit(second, second_temporary, OPERATIONS.file_identity(second)),
        ]
        real_replace = os.replace

        def fail_second(source: str | Path, target: str | Path) -> None:
            if Path(source) == second_temporary and Path(target) == second:
                raise OSError("simulated publication failure")
            real_replace(source, target)

        with mock.patch.object(OPERATIONS.os, "replace", side_effect=fail_second):
            with self.assertRaisesRegex(CORE.MediaError, "publication failed"):
                OPERATIONS.publish_edits(prepared)
        self.assertEqual(first.read_bytes(), b"first-old")
        self.assertEqual(second.read_bytes(), b"second-old")

    def test_verify_rejects_mismatched_media_kinds(self) -> None:
        image = self.directory / "source.jpg"
        image.write_bytes(b"image")
        with self.assertRaisesRegex(CORE.MediaError, "both be images or both be videos"):
            VIDEO.verify_files(image, self.source)


class ShortInterfaceTests(unittest.TestCase):
    def test_version_uses_package_version(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            with self.assertRaisesRegex(SystemExit, "0"):
                MEDIA.main(["--version"])
        self.assertEqual(stdout.getvalue(), f"media {media.__version__}\n")

    def test_package_declares_only_media_entrypoint(self) -> None:
        project = Path(__file__).resolve().parents[1]
        pyproject = (project / "pyproject.toml").read_text()
        scripts = pyproject.split("[project.scripts]", 1)[1].split("[", 1)[0].strip()
        self.assertEqual(scripts, 'media = "media.cli:entrypoint"')

    def test_package_uses_runtime_version_for_wheel_metadata(self) -> None:
        project = Path(__file__).resolve().parents[1]
        pyproject = tomllib.loads((project / "pyproject.toml").read_text())
        self.assertNotIn("version", pyproject["project"])
        self.assertEqual(pyproject["project"]["dynamic"], ["version"])
        self.assertEqual(
            pyproject["tool"]["setuptools"]["dynamic"]["version"],
            {"attr": "media.__version__"},
        )

    def test_tag_aliases_are_repeatable(self) -> None:
        media_args = MEDIA.build_parser().parse_args(
            ["edit", "image.jpg", "-t", "one", "--tags", "two"]
        )
        self.assertEqual(media_args.tagadd, ["one", "two"])
        short_args = SHORT.build_parser().parse_args(["image.jpg", "--tag", "one", "--tags", "two"])
        self.assertEqual(short_args.tag, ["one", "two"])

    def test_media_dispatches_script_style_arguments(self) -> None:
        with mock.patch.object(SHORT, "main") as short_main:
            self.assertEqual(MEDIA.main(["image.jpg", "-t", "context/friends"]), 0)
        short_main.assert_called_once_with(["image.jpg", "-t", "context/friends"])

    def test_empty_edit_values_are_not_treated_as_inspection(self) -> None:
        self.assertTrue(METADATA.Overrides(gps="").requested)
        with self.assertRaises(CORE.MediaError):
            METADATA.validate_overrides(METADATA.Overrides(gps=""))
        with mock.patch.object(SHORT, "edit_file") as edit_file:
            SHORT.main(["image.jpg", "--gps", ""])
        edit_file.assert_called_once_with("image.jpg", METADATA.Overrides(gps=""))

    def test_no_file_edits_current_directory(self) -> None:
        overrides = METADATA.Overrides(gps="51.5,12.25", tagadd=["context/friends"])
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            with (
                mock.patch.object(SHORT.Path, "cwd", return_value=directory),
                mock.patch.object(SHORT, "edit_directory") as edit_directory,
            ):
                SHORT.main(["-g", "51.5,12.25", "-t", "context/friends"])
        edit_directory.assert_called_once_with(directory, overrides)

    def test_directory_edit_uses_supported_files_without_recursing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            expected = [directory / "a.jpg", directory / "b.mp4"]
            for path in [*expected, directory / "ignored.txt"]:
                path.write_bytes(b"test")
            nested = directory / "nested"
            nested.mkdir()
            (nested / "nested.jpg").write_bytes(b"test")
            external = directory.parent / f"{directory.name}-external.jpg"
            external.write_bytes(b"external")
            self.addCleanup(external.unlink, missing_ok=True)
            symlink = directory / "linked.jpg"
            try:
                symlink.symlink_to(external)
            except OSError:
                pass
            overrides = METADATA.Overrides(tagadd=["context/friends"])
            prepared = [
                OPERATIONS.PreparedEdit(path, directory / f".{path.name}.prepared", (0, 0, 0, 0))
                for path in expected
            ]
            with mock.patch.object(
                OPERATIONS, "prepare_edit", side_effect=prepared
            ) as prepare_edit:
                with mock.patch.object(OPERATIONS, "publish_edits") as publish_edits:
                    OPERATIONS.edit_directory(directory, overrides)
        self.assertEqual(
            prepare_edit.call_args_list,
            [mock.call(path, overrides) for path in expected],
        )
        publish_edits.assert_called_once_with(prepared)

    def test_convert_subcommand_is_not_available(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            MEDIA.build_parser().parse_args(["convert", "input.mp4", "output.mp4"])

    def test_missing_gps_interfaces_are_removed(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                MEDIA.build_parser().parse_args(["missinggps"])
            with self.assertRaises(SystemExit):
                SHORT.build_parser().parse_args(["--missing-gps"])

    def test_hevc_cli_uses_fixed_quality_and_verify_has_modes(self) -> None:
        remux = MEDIA.build_parser().parse_args(
            [
                "remux",
                "input.mp4",
                "output.mp4",
                "-r",
                "-90",
            ]
        )
        self.assertEqual(remux.rotate, -90)
        reset_rotation = MEDIA.build_parser().parse_args(
            [
                "remux",
                "input.mp4",
                "output.mp4",
                "-r",
                "0",
            ]
        )
        self.assertEqual(reset_rotation.rotate, 0)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            MEDIA.build_parser().parse_args(
                [
                    "remux",
                    "input.mp4",
                    "output.mp4",
                    "--rotate",
                    "45",
                ]
            )
        hevc = MEDIA.build_parser().parse_args(["hevc", "input.mp4", "output.mp4"])
        self.assertFalse(hasattr(hevc, "crf"))
        self.assertFalse(hasattr(hevc, "preset"))
        self.assertEqual(hevc.resolution, "source")
        self.assertIsNone(VIDEO.resolution_max_long_edge(hevc.resolution, hevc.maxlongedge))
        hevc_1080p = MEDIA.build_parser().parse_args(
            [
                "hevc",
                "input.mp4",
                "output.mp4",
                "-r",
                "1080p",
            ]
        )
        self.assertEqual(
            VIDEO.resolution_max_long_edge(hevc_1080p.resolution, hevc_1080p.maxlongedge),
            1920,
        )
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                MEDIA.build_parser().parse_args(
                    [
                        "hevc",
                        "input.mp4",
                        "output.mp4",
                        "--crf",
                        "22",
                    ]
                )
            with self.assertRaises(SystemExit):
                MEDIA.build_parser().parse_args(
                    [
                        "hevc",
                        "input.mp4",
                        "output.mp4",
                        "--resolution",
                        "1080p",
                        "--maxlongedge",
                        "1920",
                    ]
                )
        verify = MEDIA.build_parser().parse_args(
            [
                "verify",
                "input.mp4",
                "output.mp4",
                "--mode",
                "hevc",
                "--resolution",
                "1080p",
            ]
        )
        self.assertEqual(verify.mode, "hevc")
        self.assertEqual(
            VIDEO.resolution_max_long_edge(verify.resolution, verify.maxlongedge),
            1920,
        )
        rotated_verify = MEDIA.build_parser().parse_args(
            [
                "verify",
                "input.mp4",
                "output.mp4",
                "--mode",
                "remux",
                "--rotate",
                "90",
            ]
        )
        self.assertEqual(rotated_verify.rotate, 90)


class BoxTests(unittest.TestCase):
    def write_mp4(self, content: bytes) -> Path:
        temporary = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
        temporary.write(content)
        temporary.close()
        self.addCleanup(Path(temporary.name).unlink, missing_ok=True)
        return Path(temporary.name)

    def test_faststart_and_xiaomi_detection(self) -> None:
        children = box(b"mvhd") + box(b"meta", b"com.xiaomi.product.marketname")
        path = self.write_mp4(box(b"ftyp") + box(b"moov", children) + box(b"mdat"))
        layout = MP4.mp4_layout(path)
        self.assertTrue(layout.faststart)
        self.assertFalse(layout.fragmented)
        self.assertTrue(MP4.detects_xiaomi(path, layout))

    def test_xiaomi_detection_in_udta(self) -> None:
        children = box(b"mvhd") + box(b"udta", b"com.android.manufacturer")
        path = self.write_mp4(box(b"ftyp") + box(b"moov", children) + box(b"mdat"))
        self.assertTrue(MP4.detects_xiaomi(path))

    def test_non_faststart_and_fragmented(self) -> None:
        path = self.write_mp4(box(b"ftyp") + box(b"mdat") + box(b"moov", box(b"mvhd")))
        self.assertFalse(MP4.mp4_layout(path).faststart)
        fragmented = self.write_mp4(
            box(b"ftyp") + box(b"moov", box(b"mvhd")) + box(b"moof") + box(b"mdat")
        )
        self.assertIsNone(MP4.mp4_layout(fragmented).faststart)

    def test_extended_box_and_zero_sized_box(self) -> None:
        extended = self.write_mp4(box(b"free", b"1234", extended=True))
        parsed = MP4.read_boxes(extended)
        self.assertEqual((parsed[0].header_size, parsed[0].size), (16, 20))
        zero = self.write_mp4(struct.pack(">I4s", 0, b"mdat") + b"payload")
        self.assertEqual(MP4.read_boxes(zero)[0].size, zero.stat().st_size)

    def test_malformed_box_fails(self) -> None:
        path = self.write_mp4(struct.pack(">I4s", 100, b"free"))
        with self.assertRaises(CORE.MediaError):
            MP4.read_boxes(path)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg is unavailable")
class IntegrationTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("exiftool"), "ExifTool is unavailable")
    def test_remux_sets_rotation_without_reencoding(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
            output = Path(temporary) / "output.mp4"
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
                    "-movflags",
                    "+faststart",
                    str(source),
                ],
                check=True,
            )
            tkhd = MP4.video_track_tkhd(source)
            with source.open("r+b") as stream:
                stream.seek(MP4.tkhd_matrix_offset(source, tkhd))
                stream.write(struct.pack(">9i", 0, 65536, 0, -65536, 0, 0, 48 * 65536, 0, 1 << 30))
            OPERATIONS.transform(
                source,
                output,
                mode="remux",
                overrides=METADATA.Overrides(),
                force=False,
                rotation=-90,
            )
            source_probe = VIDEO.probe(source)
            output_probe = VIDEO.probe(output)
            self.assertTrue(
                MP4.rotation_matches(
                    MP4.validated_stream_rotation(VIDEO.video_streams(output_probe)[0]),
                    -90,
                )
            )
            VIDEO.verify_files(source, output, mode="remux", expected_rotation=-90)
            self.assertEqual(
                VIDEO.remux_packet_digests(source, VIDEO.stream_indexes(source_probe)),
                VIDEO.remux_packet_digests(output, VIDEO.stream_indexes(output_probe)),
            )

    def test_already_faststart_remux_is_byte_identical(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
            output = Path(temporary) / "output.mp4"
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
                    "-movflags",
                    "+faststart",
                    str(source),
                ],
                check=True,
            )
            OPERATIONS.transform(
                source, output, mode="remux", overrides=METADATA.Overrides(), force=False
            )
            self.assertEqual(source.read_bytes(), output.read_bytes())

    @unittest.skipUnless(
        shutil.which("qt-faststart") and shutil.which("exiftool"),
        "qt-faststart or ExifTool is unavailable",
    )
    def test_non_faststart_mp4_remux_relocates_container_without_packet_rewrite(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
            output = Path(temporary) / "output.mp4"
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
                    "testsrc2=size=64x48:rate=5",
                    "-t",
                    "1",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    str(source),
                ],
                check=True,
            )
            self.assertFalse(MP4.mp4_layout(source).faststart)

            with mock.patch.object(
                OPERATIONS, "ffmpeg_run", side_effect=AssertionError("unexpected remux")
            ):
                OPERATIONS.transform(
                    source,
                    output,
                    mode="remux",
                    overrides=METADATA.Overrides(),
                    force=False,
                )

            self.assertTrue(MP4.mp4_layout(output).faststart)
            source_probe = VIDEO.probe(source)
            output_probe = VIDEO.probe(output)
            self.assertEqual(
                VIDEO.remux_packet_digests(source, VIDEO.stream_indexes(source_probe)),
                VIDEO.remux_packet_digests(output, VIDEO.stream_indexes(output_probe)),
            )

    @unittest.skipUnless(
        shutil.which("exiftool") and shutil.which("mp4extract") and shutil.which("mp4edit"),
        "ExifTool or Bento4 is unavailable",
    )
    def test_udta_only_xiaomi_atom_survives_remux(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            base = directory / "base.mp4"
            source = directory / "source.mp4"
            output = directory / "output.mov"
            atom = directory / "xiaomi.udta"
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
                    str(base),
                ],
                check=True,
            )
            atom.write_bytes(box(b"udta", box(b"XMiA", b"com.android.synthetic")))
            edit_arguments = ["mp4edit"]
            if MP4.direct_boxes(MP4.mp4_layout(base), "udta"):
                edit_arguments.extend(["--remove", "moov/udta"])
            edit_arguments.extend(["--insert", f"moov:{atom}", str(base), str(source)])
            subprocess.run(edit_arguments, check=True)
            self.assertTrue(MP4.detects_xiaomi(source))
            source_udta = MP4.direct_boxes(MP4.mp4_layout(source), "udta")[0]
            OPERATIONS.transform(
                source, output, mode="remux", overrides=METADATA.Overrides(), force=False
            )
            output_udta = MP4.direct_boxes(MP4.mp4_layout(output), "udta")[0]
            self.assertEqual(MP4.box_hash(output, output_udta), MP4.box_hash(source, source_udta))

    @unittest.skipUnless(shutil.which("exiftool"), "ExifTool is unavailable")
    def test_hevc_conversion_preserves_audio_and_timing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
            output = Path(temporary) / "output.mp4"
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
                    "testsrc2=size=64x48:rate=5",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:sample_rate=48000",
                    "-t",
                    "1",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-filter:v",
                    "setparams=range=tv:colorspace=bt709:color_trc=bt709:color_primaries=bt709",
                    "-c:a",
                    "aac",
                    "-shortest",
                    str(source),
                ],
                check=True,
            )
            pad_mp4(source)
            OPERATIONS.transform(
                source,
                output,
                mode="hevc",
                overrides=METADATA.Overrides(),
                force=False,
                max_long_edge=32,
            )
            streams = VIDEO.probe(output)["streams"]
            self.assertEqual([stream["codec_type"] for stream in streams], ["video", "audio"])
            self.assertEqual(streams[0]["codec_name"], "hevc")
            self.assertEqual(VIDEO.effective_dimensions(streams[0]), (32, 24))
            self.assertEqual(
                [streams[0].get(field) for field in VIDEO.COLOR_FIELDS],
                ["tv", "bt709", "bt709", "bt709", "left"],
            )
            self.assertEqual(streams[1]["codec_name"], "aac")
            VIDEO.verify_files(source, output, max_long_edge=32)

    @unittest.skipUnless(shutil.which("exiftool"), "ExifTool is unavailable")
    def test_hevc_conversion_preserves_variable_frame_timing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
            output = Path(temporary) / "output.mp4"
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
                    "testsrc2=size=64x48:rate=30",
                    "-frames:v",
                    "6",
                    "-vf",
                    "setpts=N/(30*TB)+if(gte(N\\,3)\\,0.05/TB\\,0),"
                    "setparams=range=tv:colorspace=bt709:color_trc=bt709:"
                    "color_primaries=bt709",
                    "-fps_mode",
                    "vfr",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-color_range",
                    "tv",
                    "-colorspace",
                    "bt709",
                    "-color_trc",
                    "bt709",
                    "-color_primaries",
                    "bt709",
                    str(source),
                ],
                check=True,
            )
            pad_mp4(source)
            OPERATIONS.transform(
                source, output, mode="hevc", overrides=METADATA.Overrides(), force=False
            )
            source_frames = VIDEO.video_frame_timings(source)
            output_frames = VIDEO.video_frame_timings(output)
            self.assertEqual(
                [frame.timestamp for frame in output_frames],
                [frame.timestamp for frame in source_frames],
            )

    @unittest.skipUnless(shutil.which("exiftool"), "ExifTool is unavailable")
    def test_hevc_downscale_allows_hevc_source(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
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
                    "testsrc2=size=64x48:rate=5",
                    "-t",
                    "1",
                    "-c:v",
                    "libx265",
                    "-preset",
                    "fast",
                    "-crf",
                    "18",
                    "-pix_fmt",
                    "yuv420p10le",
                    "-tag:v",
                    "hvc1",
                    str(source),
                ],
                check=True,
            )
            pad_mp4(source)
            original_probe = VIDEO.probe
            source_bytes = source.read_bytes()
            for field_order in ("progressive", None, "unknown"):
                with self.subTest(field_order=field_order):
                    output = Path(temporary) / f"output-{field_order}.mp4"

                    def field_order_probe(
                        path: Path, field_order: str | None = field_order
                    ) -> dict:
                        data = original_probe(path)
                        if path == source:
                            stream = VIDEO.video_streams(data)[0]
                            if field_order is None:
                                stream.pop("field_order", None)
                            else:
                                stream["field_order"] = field_order
                        return data

                    with (
                        mock.patch.object(VIDEO, "probe", side_effect=field_order_probe),
                        mock.patch.object(OPERATIONS, "probe", side_effect=field_order_probe),
                    ):
                        OPERATIONS.transform(
                            source,
                            output,
                            mode="hevc",
                            overrides=METADATA.Overrides(),
                            force=False,
                            max_long_edge=32,
                        )
                        VIDEO.verify_files(source, output, max_long_edge=32)
                    output_stream = VIDEO.video_streams(original_probe(output))[0]
                    self.assertEqual(output_stream["codec_name"], "hevc")
                    self.assertEqual(VIDEO.effective_dimensions(output_stream), (32, 24))
                    self.assertEqual(source.read_bytes(), source_bytes)

    @unittest.skipUnless(shutil.which("exiftool"), "ExifTool is unavailable")
    def test_scaled_hevc_normalizes_anamorphic_video(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
            output = Path(temporary) / "output.mp4"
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
                    "testsrc2=size=96x64:rate=5",
                    "-t",
                    "1",
                    "-vf",
                    "setsar=2/1,setparams=range=tv:colorspace=bt709:"
                    "color_trc=bt709:color_primaries=bt709",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-color_range",
                    "tv",
                    "-colorspace",
                    "bt709",
                    "-color_trc",
                    "bt709",
                    "-color_primaries",
                    "bt709",
                    str(source),
                ],
                check=True,
            )
            pad_mp4(source)
            OPERATIONS.transform(
                source,
                output,
                mode="hevc",
                overrides=METADATA.Overrides(),
                force=False,
                max_long_edge=96,
            )
            source_stream = VIDEO.video_stream(VIDEO.probe(source))
            output_stream = VIDEO.video_stream(VIDEO.probe(output))
            self.assertIsNotNone(source_stream)
            self.assertIsNotNone(output_stream)
            assert source_stream is not None and output_stream is not None
            self.assertEqual(VIDEO.sample_aspect_ratio(source_stream), Fraction(2))
            self.assertEqual(VIDEO.effective_dimensions(output_stream), (96, 32))
            self.assertEqual(VIDEO.sample_aspect_ratio(output_stream), Fraction(1))
            VIDEO.verify_files(source, output, max_long_edge=96)

    @unittest.skipUnless(shutil.which("exiftool"), "ExifTool is unavailable")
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

    @unittest.skipUnless(shutil.which("exiftool"), "ExifTool is unavailable")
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
                        self.assertEqual(set(directory.iterdir()), set(files))

    @unittest.skipUnless(shutil.which("exiftool"), "ExifTool is unavailable")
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

    @unittest.skipUnless(shutil.which("exiftool"), "ExifTool is unavailable")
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

    @unittest.skipUnless(shutil.which("exiftool"), "ExifTool is unavailable")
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

    @unittest.skipUnless(shutil.which("exiftool"), "ExifTool is unavailable")
    def test_video_remux_preserves_one_gps_representation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
            output = Path(temporary) / "output.mp4"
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
                    str(source),
                ],
                check=True,
            )
            subprocess.run(
                [
                    "exiftool",
                    "-overwrite_original",
                    "-UserData:GPSCoordinates=51.036703, 12.109936",
                    str(source),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            OPERATIONS.transform(
                source,
                output,
                mode="remux",
                overrides=METADATA.Overrides(),
                force=False,
            )
            source_metadata = METADATA.exif_json(source)
            output_metadata = METADATA.exif_json(output)
            self.assertEqual(
                METADATA.gps_groups(output_metadata), METADATA.gps_groups(source_metadata)
            )

    @unittest.skipUnless(shutil.which("exiftool"), "ExifTool is unavailable")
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


@unittest.skipUnless(os.environ.get("MEDIA_XIAOMI_FIXTURE"), "MEDIA_XIAOMI_FIXTURE is not set")
class XiaomiIntegrationTests(unittest.TestCase):
    def test_xiaomi_atoms_survive_stream_copy(self) -> None:
        for tool in ("ffmpeg", "ffprobe", "exiftool", "mp4extract", "mp4edit"):
            if shutil.which(tool) is None:
                self.skipTest(f"{tool} is unavailable")
        source = Path(os.environ["MEDIA_XIAOMI_FIXTURE"]).resolve()
        before_hash = METADATA.file_hash(source)
        before_stat = source.stat()
        source_layout = MP4.mp4_layout(source)
        expected = {
            kind: MP4.box_hash(source, MP4.direct_boxes(source_layout, kind)[0])
            for kind in ("udta", "meta")
        }
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "restored.mp4"
            OPERATIONS.transform(
                source,
                output,
                mode="remux",
                overrides=METADATA.Overrides(),
                force=False,
            )
            output_layout = MP4.mp4_layout(output)
            for kind, digest in expected.items():
                self.assertEqual(
                    MP4.box_hash(output, MP4.direct_boxes(output_layout, kind)[0]), digest
                )
            validation = subprocess.run(
                ["exiftool", "-validate", "-warning", "-error", "-s", str(output)],
                check=True,
                text=True,
                capture_output=True,
            )
            self.assertIn("OK", validation.stdout)

            overridden = Path(temporary) / "overridden.mp4"
            overrides = METADATA.Overrides(
                gps="51.036703,12.109936",
                date="2026-08-20",
                tagadd=["tests/override"],
            )
            OPERATIONS.transform(
                source,
                overridden,
                mode="remux",
                overrides=overrides,
                force=False,
            )
            overridden_layout = MP4.mp4_layout(overridden)
            self.assertEqual(
                MP4.box_hash(overridden, MP4.direct_boxes(overridden_layout, "meta")[0]),
                expected["meta"],
            )
            metadata = METADATA.exif_json(overridden)
            self.assertEqual(METADATA.gps_value(metadata), (51.036703, 12.109936))
            self.assertTrue(
                METADATA.is_expected_capture_date(
                    METADATA.capture_date(metadata, "video"), "2026-08-20", "video"
                )
            )
            self.assertIn("tests/override", METADATA.current_tags(metadata))
        self.assertEqual(METADATA.file_hash(source), before_hash)
        after_stat = source.stat()
        self.assertEqual(after_stat.st_mtime_ns, before_stat.st_mtime_ns)
        self.assertEqual(after_stat.st_size, before_stat.st_size)


if __name__ == "__main__":
    unittest.main()
