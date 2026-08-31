from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from media import metadata, video
from media.core import MediaError


class VideoProbeTests(unittest.TestCase):
    def read_frames(self, output: str, diagnostics: str = "", returncode: int = 0):
        self.process = mock.Mock()
        self.process.stdout = io.StringIO(output)
        self.process.wait.return_value = returncode
        self.process.poll.return_value = None

        def launch(command, **kwargs):
            self.command = command
            kwargs["stderr"].write(diagnostics)
            return self.process

        with (
            mock.patch.object(video, "require_tool", return_value="ffprobe"),
            mock.patch.object(video.subprocess, "Popen", side_effect=launch),
        ):
            return video.video_frame_timings(Path("source.mp4"))

    def test_video_frame_timings_rejects_malformed_values(self) -> None:
        for timestamp, duration in (
            ("0", "N/A"),
            ("nan", "1"),
            ("inf", "1"),
            ("0", "0"),
            ("0", "-1"),
        ):
            with self.subTest(timestamp=timestamp, duration=duration):
                with self.assertRaisesRegex(MediaError, "Malformed video frame timing"):
                    self.read_frames(
                        f"best_effort_timestamp_time={timestamp}|duration_time={duration}\n"
                    )

    def test_video_frame_timings_rejects_non_objects_and_non_increasing_timestamps(self) -> None:
        frame = "best_effort_timestamp_time=1|duration_time=1|interlaced_frame=0\n"
        for output, message in (
            ("invalid\n", "Malformed video frame 0"),
            (frame + frame, "Non-increasing video timestamp at frame 1"),
            (
                frame + frame.replace("timestamp_time=1", "timestamp_time=0"),
                "Non-increasing video timestamp at frame 1",
            ),
            ("duration_time=1|duration_time=2\n", "Malformed video frame 0"),
        ):
            with self.subTest(output=output), self.assertRaisesRegex(MediaError, message):
                self.read_frames(output)

    def test_video_frame_interlace_flags_fail_closed(self) -> None:
        for value in ("0", "1", None, "unknown", "False", "True", "0.0", "2", ""):
            with self.subTest(value=value):
                line = "best_effort_timestamp_time=0|duration_time=1"
                if value is not None:
                    line += f"|interlaced_frame={value}"
                frames = self.read_frames(line + "\n")
                stream = {"field_order": "unknown", "nb_frames": "1"}
                if value == "0":
                    self.assertEqual(
                        video.progressive_hevc_stream(stream, frames)["field_order"], "progressive"
                    )
                else:
                    with self.assertRaisesRegex(MediaError, "field order"):
                        video.progressive_hevc_stream(stream, frames)

    def test_progressive_frame_proof_rejects_malformed_reported_counts(self) -> None:
        frames = (video.FrameTiming(0, 1, False),)
        for count in ("N/A", "0", "2", True, "invalid"):
            with self.subTest(count=count), self.assertRaisesRegex(MediaError, "frame count"):
                video.progressive_hevc_stream({"nb_frames": count}, frames)

    def test_video_frame_probe_rejects_decode_errors_and_empty_data(self) -> None:
        valid = "best_effort_timestamp_time=0|duration_time=1|interlaced_frame=0\n"
        for output, diagnostics, returncode in (
            (valid, "decode error", 0),
            ("", "", 0),
            ("invalid", "", 0),
            (valid, "failed", 1),
        ):
            with self.subTest(output=output, diagnostics=diagnostics, returncode=returncode):
                with self.assertRaises(MediaError):
                    self.read_frames(output, diagnostics, returncode)

    def test_excluded_frame_side_data_and_compact_output(self) -> None:
        frames = self.read_frames(
            "best_effort_timestamp_time=0|duration_time=1|interlaced_frame=0|\n"
        )
        self.assertEqual(frames, (video.FrameTiming(0, 1, False),))
        self.assertIn("compact=p=0:nk=0", self.command)
        self.process.wait.assert_called_once_with()
        self.assertTrue(self.process.stdout.closed)

    def test_malformed_frame_reaps_running_probe(self) -> None:
        with self.assertRaises(MediaError):
            self.read_frames("malformed\n")
        self.process.kill.assert_called_once_with()
        self.process.wait.assert_called_once_with()
        self.assertTrue(self.process.stdout.closed)

    def test_probe_launch_failure_is_reported(self) -> None:
        with (
            mock.patch.object(video, "require_tool", return_value="ffprobe"),
            mock.patch.object(video.subprocess, "Popen", side_effect=OSError("launch failed")),
            self.assertRaisesRegex(MediaError, "Could not run ffprobe"),
        ):
            video.video_frame_timings(Path("source.mp4"))

    def test_packet_selection_keeps_all_requested_indexes(self) -> None:
        for indexes, requested, expected in (
            ((1,), None, "1"),
            ((0, 1), None, None),
            ((1, 2), "a", "a"),
        ):
            with self.subTest(indexes=indexes):
                process = mock.Mock(stdout=io.StringIO(""))
                process.wait.return_value = 0
                with (
                    mock.patch.object(video, "require_tool", return_value="ffprobe"),
                    mock.patch.object(video.subprocess, "Popen", return_value=process) as launch,
                ):
                    digests = video.remux_packet_digests(
                        Path("source.mp4"), indexes, stream_specifier=requested
                    )
                command = launch.call_args.args[0]
                self.assertEqual(len(digests), len(indexes))
                if expected is None:
                    self.assertNotIn("-select_streams", command)
                else:
                    self.assertEqual(command[command.index("-select_streams") + 1], expected)

    def test_copied_stream_selection_retains_mixed_stream_coverage(self) -> None:
        for types, expected in ((("audio", "audio"), "a"), (("audio", "subtitle", "data"), None)):
            with self.subTest(types=types):
                streams = [{"index": 0, "codec_type": "video"}] + [
                    {"index": index, "codec_type": kind} for index, kind in enumerate(types, 1)
                ]
                data = {"streams": streams}
                digest = video.PacketDigest(1, "a" * 64, 0)
                with mock.patch.object(
                    video, "remux_packet_digests", return_value=(digest,) * len(types)
                ) as packets:
                    errors, proof = video._compare_copied_stream_packet_metadata(
                        Path("source"), Path("target"), data, data
                    )
                self.assertEqual(errors, [])
                self.assertEqual(proof, (None,) + (digest,) * len(types))
                self.assertEqual(packets.call_args.kwargs, {"stream_specifier": expected})
                self.assertEqual(packets.call_args.args[1], tuple(range(1, len(types) + 1)))

    def test_verification_reuses_probes_only_within_each_call(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source, target = (
                Path(directory).resolve() / name for name in ("source.mp4", "target.mp4")
            )
            source.touch()
            target.touch()
            stream = {
                "index": 0,
                "codec_type": "video",
                "codec_name": "h264",
                "width": 64,
                "height": 48,
                "field_order": "progressive",
                "nb_frames": "1",
                "duration": "1",
            }
            source_probe = {"streams": [stream], "format": {"duration": "1"}}
            target_probe = {
                "streams": [{**stream, "codec_name": "hevc"}],
                "format": {"duration": "1"},
            }
            changed = {**target_probe, "streams": [{**target_probe["streams"][0], "width": 32}]}
            with (
                mock.patch.object(
                    video, "probe", side_effect=[source_probe, target_probe, source_probe, changed]
                ) as probe,
                mock.patch.object(video, "exif_json", return_value={}),
                mock.patch.object(metadata, "exif_json", return_value={}),
                mock.patch.object(
                    video, "video_frame_timings", return_value=(video.FrameTiming(0, 1, False),)
                ),
                mock.patch.object(video, "mp4_layout", return_value=mock.Mock(faststart=True)),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                video.verify_files(source, target)
                with self.assertRaisesRegex(MediaError, "dimensions differ"):
                    video.verify_files(source, target)
            self.assertEqual(probe.call_args_list, [mock.call(source), mock.call(target)] * 2)
