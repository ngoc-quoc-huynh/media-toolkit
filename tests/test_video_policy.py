import unittest
from pathlib import Path
from unittest import mock

import media.core as CORE
import media.video as VIDEO
import media.video_args as VIDEO_ARGS
import media.video_probe as VIDEO_PROBE


class HevcPolicyTests(unittest.TestCase):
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
        with self.assertRaisesRegex(CORE.MediaError, "transparency"):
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
        with self.assertRaisesRegex(CORE.MediaError, "more than one video track"):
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
        with self.assertRaisesRegex(CORE.MediaError, "already HEVC"):
            VIDEO.assert_hevc_supported(hevc_data)
        VIDEO.assert_hevc_supported(hevc_data, max_long_edge=1920)
        for pixel_format in ("yuv422p10le", "yuv444p", "yuv420p12le"):
            with (
                self.subTest(pixel_format=pixel_format),
                self.assertRaisesRegex(CORE.MediaError, "could lose color detail"),
            ):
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
                    with (
                        self.subTest(max_long_edge=max_long_edge),
                        self.assertRaisesRegex(CORE.MediaError, "already HEVC"),
                    ):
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
                    frames = (
                        VIDEO_PROBE.FrameTiming(0, 1, False),
                        VIDEO_PROBE.FrameTiming(1, 1, False),
                    )
                    with mock.patch.object(
                        VIDEO, "video_frame_timings", return_value=frames
                    ) as decode:
                        VIDEO.assert_hevc_supported(
                            {"streams": [stream]}, max_long_edge=1920, source=Path("source.mp4")
                        )
                    decode.assert_called_once_with(
                        Path("source.mp4"),
                        label="Checking for interlacing",
                        total_frames=2,
                        duration_seconds=None,
                    )
                    self.assertEqual(stream.get("field_order"), field_order)
                    for invalid in (
                        (),
                        frames[:1],
                        (*frames[:1], VIDEO_PROBE.FrameTiming(1, 1, True)),
                        (*frames[:1], VIDEO_PROBE.FrameTiming(1, 1)),
                    ):
                        with (
                            self.subTest(frames=invalid),
                            mock.patch.object(VIDEO, "video_frame_timings", return_value=invalid),
                            self.assertRaisesRegex(CORE.MediaError, "field order"),
                        ):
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
                with (
                    self.subTest(field_order=field_order),
                    self.assertRaisesRegex(CORE.MediaError, "field order"),
                ):
                    VIDEO.assert_hevc_supported(
                        {"streams": [{**stream, "field_order": field_order}]},
                        source=Path("source.mp4"),
                    )
            with self.assertRaisesRegex(CORE.MediaError, "already HEVC"):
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
        frames = (VIDEO_PROBE.FrameTiming(0, 1, False), VIDEO_PROBE.FrameTiming(1, 1, False))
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
                with mock.patch.object(
                    VIDEO_PROBE, "video_frame_timings", return_value=frames
                ) as decode:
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
                    decoded[invalid_side] = (frames[0], VIDEO_PROBE.FrameTiming(1, 1, interlaced))
                    with (
                        mock.patch.object(VIDEO_PROBE, "video_frame_timings", side_effect=decoded),
                        self.assertRaisesRegex(CORE.MediaError, "field order"),
                    ):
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

    def test_transform_arguments_exclude_only_dropped_streams(self) -> None:
        excluded = ["-map", "0", "-map", "-0:2", "-map", "-0:4", "-map_metadata"]
        for arguments in (
            VIDEO_ARGS.remux_arguments(Path("in.mp4"), Path("out.mp4"), dropped_indexes=(2, 4)),
            VIDEO_ARGS.hevc_arguments(Path("in.mp4"), Path("out.mp4"), dropped_indexes=(2, 4)),
        ):
            start = arguments.index("-map")
            self.assertEqual(arguments[start : start + len(excluded)], excluded)

    def test_fixed_hevc_arguments_and_expected_dimensions(self) -> None:
        self.assertEqual(
            VIDEO_ARGS.remux_arguments(Path("input.mp4"), Path("output.mp4"), -90),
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
            VIDEO_ARGS.remux_arguments(Path("input.mp4"), Path("output.mp4")),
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
        arguments = VIDEO_ARGS.hevc_arguments(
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
                "-x265-params:v:0",
                "no-mcstf=1",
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
        with self.assertRaisesRegex(CORE.MediaError, "color setting color_space=.* cannot be kept"):
            VIDEO_ARGS.hevc_color_filter({"color_space": "unsafe=value"})
        self.assertEqual(
            VIDEO_ARGS.hevc_color_filter({}),
            "setparams=range=unknown:colorspace=unknown:color_trc=unknown:"
            "color_primaries=unknown:chroma_location=unknown",
        )
        stream = {"width": 1920, "height": 1080}
        self.assertEqual(VIDEO_ARGS.expected_hevc_dimensions(stream, None), (1920, 1080))
        self.assertEqual(VIDEO_ARGS.expected_hevc_dimensions(stream, 1000), (1000, 562))
        self.assertEqual(
            VIDEO_ARGS.expected_hevc_dimensions({"width": 3840, "height": 2160}, 1920),
            (1920, 1080),
        )
        self.assertEqual(
            VIDEO_ARGS.expected_hevc_dimensions({"width": 2160, "height": 3840}, 1920),
            (1080, 1920),
        )
        self.assertFalse(VIDEO_ARGS.hevc_downscale_requested(stream, None))
        self.assertFalse(VIDEO_ARGS.hevc_downscale_requested(stream, 1920))
        self.assertTrue(VIDEO_ARGS.hevc_downscale_requested({"width": 3840, "height": 2160}, 1920))
        self.assertTrue(VIDEO_ARGS.hevc_downscale_requested({"width": 2160, "height": 3840}, 1920))
        for sample_aspect_ratio in ("N/A", "0:1", "invalid"):
            with (
                self.subTest(sample_aspect_ratio=sample_aspect_ratio),
                self.assertRaisesRegex(CORE.MediaError, "Malformed video sample aspect ratio"),
            ):
                VIDEO_ARGS.hevc_display_dimensions(
                    {
                        "width": 3840,
                        "height": 2160,
                        "sample_aspect_ratio": sample_aspect_ratio,
                    }
                )
        anamorphic = {"width": 96, "height": 64, "sample_aspect_ratio": "2:1"}
        self.assertEqual(VIDEO_ARGS.expected_hevc_dimensions(anamorphic, 96), (96, 32))
