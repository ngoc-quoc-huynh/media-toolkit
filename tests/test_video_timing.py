import hashlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import media.core as CORE
import media.metadata as METADATA
import media.video as VIDEO
import media.video_compare as VIDEO_COMPARE
import media.video_probe as VIDEO_PROBE
import media.video_timing as VIDEO_TIMING


class VideoTimingTests(unittest.TestCase):
    def test_hevc_edit_span_requires_complete_frame_timestamps_and_matching_container_end(
        self,
    ) -> None:
        source_frames = (
            VIDEO_PROBE.FrameTiming(0, 0.016667),
            VIDEO_PROBE.FrameTiming(17.35, 0.016667),
        )
        target_frames = (source_frames[0], VIDEO_PROBE.FrameTiming(17.35, 0.066667))
        cases = (
            (17.366667, 17.366667, target_frames, True),
            (None, 17.366667, target_frames, False),
            (17.366667, None, target_frames, False),
            (17.366667, 17.316667, target_frames, False),
            (17.416667, 17.416667, target_frames, False),
            (17.366667, 17.366667, target_frames[:1], False),
            (
                17.366667,
                17.366667,
                (source_frames[0], VIDEO_PROBE.FrameTiming(17.34, 0.066667)),
                False,
            ),
        )
        for source_span, target_span, frames, expected in cases:
            with (
                self.subTest(source_span=source_span, target_span=target_span, frames=frames),
                mock.patch.object(
                    VIDEO, "video_edit_duration", side_effect=(source_span, target_span)
                ),
            ):
                self.assertEqual(
                    VIDEO._hevc_edit_span_matches(
                        Path("source.mov"), Path("target.mp4"), source_frames, frames
                    ),
                    expected,
                )

    def test_hevc_edit_span_proof_handles_reordering_without_accepting_clipping(self) -> None:
        source_stream = {
            "codec_type": "video",
            "codec_name": "h264",
            "width": 64,
            "height": 48,
            "time_base": "1/600",
            "start_time": "0",
            "duration": "17.366667",
            "has_b_frames": 2,
        }
        target_stream = {**source_stream, "codec_name": "hevc", "duration": "17.316667"}
        source = {
            "streams": [source_stream],
            "format": {"start_time": "0", "duration": "17.423459"},
        }
        target = {"streams": [target_stream], "format": source["format"]}
        source_frames = (
            VIDEO_PROBE.FrameTiming(0, 0.016667),
            VIDEO_PROBE.FrameTiming(17.35, 0.016667),
        )
        target_frames = (source_frames[0], VIDEO_PROBE.FrameTiming(17.35, 0.066667))
        source_packets = VIDEO_PROBE.VideoPacketTiming(17.366667, 17.366667)
        target_packets = VIDEO_PROBE.VideoPacketTiming(17.316667, 17.416667)
        cases = (
            (target, target_packets, (17.366667, 17.366667), True),
            (target, target_packets, (17.366667, 17.316667), False),
            (target, VIDEO_PROBE.VideoPacketTiming(17.3, 17.416667), (17.366667, 17.366667), False),
            (target, VIDEO_PROBE.VideoPacketTiming(17.316667, 17.5), (17.366667, 17.366667), False),
            (
                {**target, "streams": [{**target_stream, "has_b_frames": 0}]},
                target_packets,
                (17.366667, 17.366667),
                False,
            ),
            (
                {**target, "format": {"start_time": "0", "duration": "17.379459"}},
                target_packets,
                (17.366667, 17.366667),
                False,
            ),
        )
        for data, packets, spans, accepted in cases:
            with self.subTest(target=data, packets=packets, spans=spans):
                with (
                    mock.patch.object(VIDEO, "video_edit_duration", side_effect=spans),
                    mock.patch.object(
                        VIDEO, "video_packet_timing", side_effect=(source_packets, packets)
                    ),
                ):
                    errors, delta, proof = VIDEO._compare_hevc_timing_metadata(
                        Path("source.mov"),
                        Path("target.mp4"),
                        source,
                        data,
                        source_frames,
                        target_frames,
                    )
                errors += VIDEO_COMPARE.compare_video_probes(
                    source,
                    data,
                    "hevc",
                    expected_dimensions=(64, 48),
                    allowed_hevc_duration_delta=delta,
                    hevc_duration_proof=proof,
                )
                self.assertEqual(not errors, accepted)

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
            "Stream count differs", VIDEO_COMPARE.compare_video_probes(source, missing, "remux")[0]
        )
        changed = {
            "streams": [dict(item) for item in source["streams"]],
            "format": {"duration": "1.2"},
            "chapters": [],
        }
        changed["streams"][1]["time_base"] = "1/48000"
        errors = VIDEO_COMPARE.compare_video_probes(source, changed, "remux")
        self.assertTrue(any("time base differs" in error for error in errors))
        self.assertTrue(any("Duration differs" in error for error in errors))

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
        self.assertEqual(VIDEO_COMPARE.compare_video_probes(source, target, "remux"), [])

        target["format"]["start_time"] = "0.01"
        self.assertTrue(
            any(
                "Format start_time differs" in error
                for error in VIDEO_COMPARE.compare_video_probes(source, target, "remux")
            )
        )

        target["format"]["start_time"] = "0.0"
        target["chapters"][0]["start_time"] = "1.1"
        self.assertTrue(
            any(
                "Chapter 0 start time differs" in error
                for error in VIDEO_COMPARE.compare_video_probes(source, target, "remux")
            )
        )

        target["chapters"][0]["start_time"] = "1.0"
        target["chapters"][0]["tags"] = {"title": "Changed"}
        self.assertTrue(
            any(
                "Chapter 0 metadata differs" in error
                for error in VIDEO_COMPARE.compare_video_probes(source, target, "remux")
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
            VIDEO_PROBE.copied_stream_packet_spec(source, target),
            ((1, 2), (1, 2), (1, 2)),
        )
        target["streams"][1]["codec_type"] = "data"
        self.assertIsNone(VIDEO_PROBE.copied_stream_packet_spec(source, target))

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
        frames = (VIDEO_PROBE.FrameTiming(0.0, 1.0, False),)
        source_digest = VIDEO_PROBE.PacketDigest(2, "a" * 64, 0)
        target_digest = VIDEO_PROBE.PacketDigest(2, "b" * 64, 0)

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
                    mock.patch.object(
                        VIDEO_PROBE, "video_frame_timings", side_effect=[frames, frames]
                    ),
                    mock.patch.object(VIDEO, "mp4_layout", return_value=mock.Mock(faststart=True)),
                    mock.patch.object(VIDEO, "compare_track_headers", return_value=[]),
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
        source_frames = (VIDEO_PROBE.FrameTiming(11.245156, 0.037300),)
        target_frames = (VIDEO_PROBE.FrameTiming(11.245156, 0.034244),)
        packet_timings = (
            VIDEO_PROBE.VideoPacketTiming(11.264656, 11.282456),
            VIDEO_PROBE.VideoPacketTiming(11.206789, 11.279400),
        )
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
            target = Path(temporary) / "target.mp4"
            with (
                mock.patch.object(VIDEO, "exif_json", return_value={}),
                mock.patch.object(METADATA, "exif_json", return_value={}),
                mock.patch.object(VIDEO, "probe", side_effect=[source_probe, target_probe]),
                mock.patch.object(
                    VIDEO_PROBE,
                    "video_frame_timings",
                    side_effect=[source_frames, target_frames],
                ),
                mock.patch.object(
                    VIDEO, "video_packet_timing", side_effect=packet_timings
                ) as packet_timing,
                mock.patch.object(VIDEO, "mp4_layout", return_value=mock.Mock(faststart=True)),
                mock.patch.object(VIDEO, "compare_track_headers", return_value=[]),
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
            "data_hash=SHA512/256:" + "a" * 64 + "\n"
            "stream_index=1|pts=0|dts=0|duration=1|flags=K__|"
            "data_hash=SHA512/256:" + "b" * 64 + "\n"
        )
        process.wait.return_value = 0
        with (
            mock.patch.object(VIDEO_PROBE, "require_tool", return_value="ffprobe"),
            mock.patch.object(subprocess, "Popen", return_value=process),
        ):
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
            mock.patch.object(VIDEO_PROBE, "require_tool", return_value="ffprobe"),
            mock.patch.object(subprocess, "Popen", return_value=process),
        ):
            self.assertEqual(
                VIDEO.video_packet_timing(Path("source.mp4")),
                VIDEO_PROBE.VideoPacketTiming(0.1, 0.14),
            )

        malformed = mock.Mock()
        malformed.stdout = io.StringIO("pts_time=0.0|dts_time=N/A|duration_time=0.04\n")
        malformed.wait.return_value = 0
        with (
            mock.patch.object(VIDEO_PROBE, "require_tool", return_value="ffprobe"),
            mock.patch.object(subprocess, "Popen", return_value=malformed),
            self.assertRaisesRegex(CORE.MediaError, "malformed packet timing"),
        ):
            VIDEO.video_packet_timing(Path("source.mp4"))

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
                for error in VIDEO_COMPARE.compare_video_probes(source, target, "remux")
            )
        )
        self.assertEqual(
            VIDEO_COMPARE.compare_video_probes(
                source,
                target,
                "remux",
                remux_packet_proof=(VIDEO_PROBE.PacketDigest(11299, "a" * 64, 12054),),
            ),
            [],
        )
        target["format"]["duration"] = "0"
        self.assertTrue(
            any(
                error.startswith("Duration differs")
                for error in VIDEO_COMPARE.compare_video_probes(
                    source,
                    target,
                    "remux",
                    remux_packet_proof=(VIDEO_PROBE.PacketDigest(11299, "a" * 64, 12054),),
                )
            )
        )
        target["format"]["duration"] = "378.874083"
        target["streams"][0]["extradata_hash"] = "SHA256:changed"
        errors = VIDEO_COMPARE.compare_video_probes(
            source,
            target,
            "remux",
            remux_packet_proof=(VIDEO_PROBE.PacketDigest(11299, "a" * 64, 12054),),
        )
        self.assertTrue(any("extradata_hash differs" in error for error in errors))
        self.assertTrue(any("duration differs" in error for error in errors))

    def test_remux_packet_proof_remains_fail_closed(self) -> None:
        digest = VIDEO_PROBE.PacketDigest(100, "a" * 64, 0)
        self.assertEqual(
            VIDEO_TIMING.compare_remux_packet_digests((digest,), (digest,)),
            [],
        )
        self.assertTrue(
            any(
                "packets differ" in error
                for error in VIDEO_TIMING.compare_remux_packet_digests(
                    (digest,), (VIDEO_PROBE.PacketDigest(99, "a" * 64, 0),)
                )
            )
        )
        empty = VIDEO_PROBE.PacketDigest(0, hashlib.sha256().hexdigest(), 0)
        self.assertTrue(
            any(
                "unavailable" in error
                for error in VIDEO_TIMING.compare_remux_packet_digests((empty,), (empty,))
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
        frame_errors, timing_proof = VIDEO_TIMING.compare_hevc_frame_timings(
            (
                VIDEO_PROBE.FrameTiming(0.0, 0.033333),
                VIDEO_PROBE.FrameTiming(0.033333, 0.050000),
                VIDEO_PROBE.FrameTiming(0.083333, 0.033333),
                VIDEO_PROBE.FrameTiming(0.116666, 0.033333),
            ),
            (
                VIDEO_PROBE.FrameTiming(0.0, 0.033333),
                VIDEO_PROBE.FrameTiming(0.033333, 0.050000),
                VIDEO_PROBE.FrameTiming(0.083333, 0.033333),
                VIDEO_PROBE.FrameTiming(0.116666, 0.033333),
            ),
            0.002,
        )
        self.assertEqual(frame_errors, [])
        self.assertIsNotNone(timing_proof)
        assert timing_proof is not None
        self.assertAlmostEqual(timing_proof.endpoint_delta, 0.0)
        duration_delta = VIDEO_TIMING.proven_hevc_duration_delta(source, target, timing_proof)
        self.assertAlmostEqual(duration_delta, -0.016467)
        self.assertEqual(
            VIDEO_COMPARE.compare_video_probes(
                source,
                target,
                "hevc",
                expected_dimensions=(1920, 1080),
                allowed_hevc_duration_delta=duration_delta,
            ),
            [],
        )

        target["format"]["duration"] = "279.870000"
        errors = VIDEO_COMPARE.compare_video_probes(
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
            VIDEO_TIMING.proven_hevc_duration_delta(source, target, timing_proof),
            timing_proof.endpoint_delta,
        )

        target["streams"][0]["duration"] = "279.867611"
        target["streams"][0]["codec_name"] = "h264"
        errors = VIDEO_COMPARE.compare_video_probes(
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
        frame_proof = VIDEO_PROBE.FrameTimingProof(
            endpoint_delta=-0.003056,
            source_final_duration=0.037300,
            source_final_timestamp=11.245156,
            target_final_timestamp=11.245156,
            target_final_duration=0.034244,
        )
        proof = VIDEO_TIMING.proven_hevc_duration_deltas(
            source,
            target,
            frame_proof,
            source_packet_timing=VIDEO_PROBE.VideoPacketTiming(11.264656, 11.282456),
            target_packet_timing=VIDEO_PROBE.VideoPacketTiming(11.206789, 11.279400),
        )
        self.assertIsNotNone(proof)
        assert proof is not None
        self.assertAlmostEqual(proof.stream_delta, -0.057867)
        self.assertAlmostEqual(proof.format_delta, -0.019123)
        self.assertEqual(
            VIDEO_COMPARE.compare_video_probes(
                source,
                target,
                "hevc",
                expected_dimensions=(1080, 1440),
                hevc_duration_proof=proof,
            ),
            [],
        )

        self.assertIsNone(
            VIDEO_TIMING.proven_hevc_duration_deltas(
                source,
                target,
                frame_proof,
                source_packet_timing=VIDEO_PROBE.VideoPacketTiming(11.264656, 11.282456),
                target_packet_timing=VIDEO_PROBE.VideoPacketTiming(11.0, 11.279400),
            )
        )
        clipped_target = {
            **target,
            "format": {"start_time": "0.0", "duration": "11.20"},
        }
        self.assertIsNone(
            VIDEO_TIMING.proven_hevc_duration_deltas(
                source,
                clipped_target,
                frame_proof,
                source_packet_timing=VIDEO_PROBE.VideoPacketTiming(11.264656, 11.282456),
                target_packet_timing=VIDEO_PROBE.VideoPacketTiming(11.206789, 11.279400),
            )
        )

        coarse_target = {
            **target,
            "streams": [{**target["streams"][0], "time_base": "1/1"}],
        }
        self.assertIsNone(
            VIDEO_TIMING.proven_hevc_duration_deltas(
                source,
                coarse_target,
                frame_proof,
                source_packet_timing=VIDEO_PROBE.VideoPacketTiming(11.264656, 11.282456),
                target_packet_timing=VIDEO_PROBE.VideoPacketTiming(11.7, 11.279400),
            )
        )
        self.assertIsNone(
            VIDEO_TIMING.proven_hevc_duration_deltas(
                source,
                target,
                frame_proof,
                source_packet_timing=VIDEO_PROBE.VideoPacketTiming(11.264656, 11.282456),
                target_packet_timing=VIDEO_PROBE.VideoPacketTiming(11.206789, 11.25),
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
                    VIDEO_TIMING.proven_hevc_duration_deltas(
                        source,
                        malformed_target,
                        frame_proof,
                        source_packet_timing=VIDEO_PROBE.VideoPacketTiming(11.264656, 11.282456),
                        target_packet_timing=VIDEO_PROBE.VideoPacketTiming(11.206789, 11.279400),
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
        errors = VIDEO_COMPARE.compare_video_probes(
            source, target, "hevc", expected_dimensions=(64, 48)
        )
        self.assertTrue(any("source video stream duration" in error for error in errors))
        self.assertTrue(any("source format duration" in error for error in errors))
        self.assertTrue(any("color_space differs" in error for error in errors))

    def test_hevc_frame_timing_remains_fail_closed(self) -> None:
        source = (
            VIDEO_PROBE.FrameTiming(0.0, 0.033333),
            VIDEO_PROBE.FrameTiming(0.033333, 0.050000),
            VIDEO_PROBE.FrameTiming(0.083333, 0.033333),
            VIDEO_PROBE.FrameTiming(0.116666, 0.033333),
        )
        cases = {
            "frame count": source[:-1],
            "timestamp": (
                source[0],
                VIDEO_PROBE.FrameTiming(0.043333, 0.050000),
                *source[2:],
            ),
            "endpoint": (
                *source[:-1],
                VIDEO_PROBE.FrameTiming(0.116666, 0.080000),
            ),
        }
        for expected, target in cases.items():
            with self.subTest(expected=expected):
                errors, timing_proof = VIDEO_TIMING.compare_hevc_frame_timings(
                    source, target, 0.002
                )
                self.assertTrue(any(expected in error.lower() for error in errors))
                self.assertIsNone(timing_proof)

    def test_hevc_frame_timing_allows_decode_order_duration_reassignment(self) -> None:
        source_frames = (
            VIDEO_PROBE.FrameTiming(6.161067, 0.033289),
            VIDEO_PROBE.FrameTiming(6.194356, 0.033300),
            VIDEO_PROBE.FrameTiming(6.227656, 0.033300),
        )
        target_frames = (
            VIDEO_PROBE.FrameTiming(6.161067, 0.033300),
            VIDEO_PROBE.FrameTiming(6.194356, 0.033300),
            VIDEO_PROBE.FrameTiming(6.227656, 0.133189),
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
        fallback = VIDEO_TIMING.matching_hevc_duration_delta(
            source_probe, target_probe, source_frames[-1].duration
        )
        errors, timing_proof = VIDEO_TIMING.compare_hevc_frame_timings(
            source_frames, target_frames, 0.002, fallback
        )

        self.assertEqual(fallback, 0.0)
        self.assertEqual(errors, [])
        self.assertIsNotNone(timing_proof)
        assert timing_proof is not None
        self.assertEqual(timing_proof.endpoint_delta, 0.0)

        shifted_target_frames = tuple(
            VIDEO_PROBE.FrameTiming(frame.timestamp + 1.0, frame.duration)
            for frame in target_frames
        )
        errors, timing_proof = VIDEO_TIMING.compare_hevc_frame_timings(
            source_frames,
            shifted_target_frames,
            VIDEO_PROBE.stream_timing_tolerance(
                source_probe["streams"][0],
                {**target_probe["streams"][0], "time_base": "1/1"},
                maximum=VIDEO_PROBE.TIMING_ROUNDING_TOLERANCE,
            ),
            fallback,
        )
        self.assertTrue(any("timestamp" in error.lower() for error in errors))
        self.assertIsNone(timing_proof)

        target_probe["streams"][0]["duration"] = "6.293956"
        target_probe["format"]["duration"] = "6.304795"
        self.assertIsNone(
            VIDEO_TIMING.matching_hevc_duration_delta(
                source_probe, target_probe, source_frames[-1].duration
            )
        )
        errors, timing_proof = VIDEO_TIMING.compare_hevc_frame_timings(
            source_frames, target_frames, 0.002
        )
        self.assertTrue(any("endpoint" in error.lower() for error in errors))
        self.assertIsNone(timing_proof)

        self.assertIsNone(
            VIDEO_TIMING.matching_hevc_duration_delta(source_probe, target_probe, float("nan"))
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

        errors = VIDEO_COMPARE.compare_video_probes(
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
        errors = VIDEO_COMPARE.compare_video_probes(
            source, target, "hevc", expected_dimensions=(1920, 1080)
        )
        self.assertTrue(any("frame count is malformed" in error.lower() for error in errors))

        source["streams"].append(dict(source["streams"][0]))
        target["streams"].append(dict(target["streams"][0]))
        self.assertEqual(
            VIDEO_COMPARE.compare_video_probes(
                source, target, "hevc", expected_dimensions=(1920, 1080)
            ),
            ["HEVC verification requires exactly one video stream"],
        )
