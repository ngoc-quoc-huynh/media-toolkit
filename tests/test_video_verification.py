import unittest

import media.core as CORE
import media.metadata as METADATA
import media.metadata_compare as METADATA_COMPARE
import media.mp4 as MP4
import media.video_compare as VIDEO_COMPARE
import media.video_probe as VIDEO_PROBE


class VideoVerificationTests(unittest.TestCase):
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
        errors = VIDEO_COMPARE.compare_video_probes(
            source, target, "hevc", expected_dimensions=(720, 576)
        )
        self.assertTrue(any("sample aspect ratio differs" in error for error in errors))
        self.assertTrue(any("field order differs" in error for error in errors))

    def test_verification_requires_video_timecode_to_survive(self) -> None:
        video = {"codec_type": "video", "codec_name": "h264", "width": 64, "height": 48}
        source = {
            "streams": [{**video, "tags": {"timecode": "17:30:20:21"}}],
            "format": {},
            "chapters": [],
        }
        for tags in ({}, {"timecode": "00:00:00:00"}):
            with self.subTest(tags=tags):
                target = {**source, "streams": [{**video, "tags": tags}]}
                errors = VIDEO_COMPARE.compare_video_probes(source, target, "remux")
                self.assertTrue(any("timecode differs" in error for error in errors))
        self.assertFalse(
            any(
                "timecode" in error
                for error in VIDEO_COMPARE.compare_video_probes(source, source, "remux")
            )
        )

    def test_codecless_data_streams_are_the_only_streams_left_out(self) -> None:
        streams = [
            {"index": 0, "codec_type": "video", "codec_name": "h264"},
            {"index": 1, "codec_type": "data", "codec_tag_string": "tmcd"},
            {"index": 2, "codec_type": "data", "codec_name": "bin_data"},
            {"index": 3, "codec_type": "audio"},
            {"index": 4, "codec_type": "data", "codec_name": "", "codec_tag_string": "fdsc"},
        ]
        data = {"streams": streams, "format": {}}
        self.assertEqual(
            [item["index"] for item in VIDEO_PROBE.codecless_data_streams(data)], [1, 4]
        )
        filtered = VIDEO_PROBE.without_codecless_data_streams(data)
        self.assertEqual([item["index"] for item in filtered["streams"]], [0, 2, 3])
        self.assertEqual(len(data["streams"]), 5)

    def test_track_map_skips_dropped_tracks_and_follows_rebuilt_timecode(self) -> None:
        def stream(index: int, kind: str, codec: str | None, tag: str) -> dict[str, object]:
            item: dict[str, object] = {"index": index, "codec_type": kind, "codec_tag_string": tag}
            return item if codec is None else {**item, "codec_name": codec}

        source = {
            "streams": [
                stream(0, "video", "h264", "avc1"),
                stream(1, "audio", "aac", "mp4a"),
                stream(2, "data", None, "tmcd"),
                stream(3, "data", "bin_data", "gpmd"),
                stream(4, "data", None, "fdsc"),
            ]
        }
        target = {
            "streams": [
                stream(0, "video", "hevc", "hvc1"),
                stream(1, "audio", "aac", "mp4a"),
                stream(2, "data", "bin_data", "gpmd"),
                stream(3, "data", None, "tmcd"),
            ]
        }
        self.assertEqual(VIDEO_PROBE.track_number_map(source, target), {1: 1, 2: 2, 4: 3, 3: 4})
        self.assertIsNone(VIDEO_PROBE.track_number_map(target | {"streams": []}, target))
        with self.assertRaisesRegex(CORE.MediaError, "Unexpected codecless data track"):
            VIDEO_PROBE.track_number_map(
                {"streams": [*source["streams"][:2], source["streams"][4]]}, target
            )

    def test_capture_dates_follow_track_map(self) -> None:
        date = "2025:02:08 18:30:20+01:00"
        source = {
            "QuickTime:CreateDate": date,
            "Track1:TrackCreateDate": date,
            "Track2:TrackCreateDate": "2025:01:01 00:00:00",
            "Track3:TrackCreateDate": date,
        }
        target = {
            "QuickTime:CreateDate": date,
            "Track1:TrackCreateDate": "2025:01:01 00:00:00",
            "Track2:TrackCreateDate": date,
        }
        overrides = METADATA.Overrides()
        self.assertEqual(
            METADATA_COMPARE.compare_capture_date_metadata(
                source, target, "video", overrides, track_map={2: 1, 3: 2}
            ),
            [],
        )
        self.assertTrue(
            METADATA_COMPARE.compare_capture_date_metadata(
                source, target, "video", overrides, track_map={1: 1, 2: 2}
            )
        )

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
            VIDEO_COMPARE.compare_video_probes(source, target, "remux", expected_rotation=-90),
            [],
        )
        target["streams"][0]["side_data_list"][1]["rotation"] = 90
        self.assertTrue(
            any(
                "Video rotation differs" in error
                for error in VIDEO_COMPARE.compare_video_probes(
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
            VIDEO_COMPARE.compare_video_probes(source, source, "remux", expected_rotation=0),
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
            VIDEO_COMPARE.compare_video_probes(source, target, "remux", expected_rotation=90),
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

    def test_stream_verification_allows_container_rounding_only(self) -> None:
        self.assertEqual(VIDEO_PROBE.stream_timing_tolerance({}, {}), 0.002)
        self.assertEqual(
            VIDEO_PROBE.stream_timing_tolerance(
                {"time_base": "1/90000"},
                {"time_base": "1/1"},
                maximum=VIDEO_PROBE.TIMING_ROUNDING_TOLERANCE,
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
        self.assertEqual(VIDEO_COMPARE.compare_video_probes(source, rounded, "remux"), [])
        rounded["streams"][0]["duration"] = "85.657"
        self.assertTrue(
            any(
                "duration differs" in error
                for error in VIDEO_COMPARE.compare_video_probes(source, rounded, "remux")
            )
        )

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
        errors = VIDEO_COMPARE.compare_video_probes(
            source, target, "hevc", expected_dimensions=(3840, 2160)
        )
        self.assertTrue(any("Video dimensions differ" in error for error in errors))
        self.assertEqual(
            VIDEO_COMPARE.compare_video_probes(
                source, target, "hevc", expected_dimensions=(1920, 1080)
            ),
            [],
        )
        target["streams"][0]["sample_aspect_ratio"] = "2:1"
        self.assertTrue(
            any(
                "sample aspect ratio is not square" in error
                for error in VIDEO_COMPARE.compare_video_probes(
                    source,
                    target,
                    "hevc",
                    expected_dimensions=(1920, 1080),
                    require_square_pixels=True,
                )
            )
        )
