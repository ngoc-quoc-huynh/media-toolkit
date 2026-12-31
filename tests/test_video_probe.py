import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from media import metadata, video, video_probe
from media.core import MediaError


class VideoProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        # These tests simulate an ANSI terminal even in CI and on Windows.
        self.enterContext(mock.patch("media.console.ansi_supported", return_value=True))

    def read_frames(
        self,
        output: str,
        diagnostics: str = "",
        returncode: int = 0,
        *,
        total_frames: int | None = None,
        label: str = "Scanning video frames",
    ):
        self.process = mock.Mock()
        self.process.stdout = io.StringIO(output)
        self.process.wait.return_value = returncode
        self.process.poll.return_value = None

        def launch(command, **kwargs):
            self.command = command
            kwargs["stderr"].write(diagnostics)
            return self.process

        with (
            mock.patch.object(video_probe, "require_tool", return_value="ffprobe"),
            mock.patch.object(subprocess, "Popen", side_effect=launch),
        ):
            return video_probe.video_frame_timings(
                Path("source.mp4"), total_frames=total_frames, label=label
            )

    def test_frame_scan_reports_live_counts_and_elapsed_time(self) -> None:
        output = io.StringIO()
        output.isatty = lambda: True
        with (
            mock.patch.dict(os.environ, {"TERM": "xterm", "NO_COLOR": "1", "CI": ""}),
            mock.patch("time.monotonic", side_effect=[10, 11, 11.2, 12, 13]),
            contextlib.redirect_stderr(output),
        ):
            frames = self.read_frames(
                "".join(
                    f"best_effort_timestamp_time={i}|duration_time=1|interlaced_frame=0\n"
                    for i in range(3)
                )
            )
        self.assertEqual(len(frames), 3)
        self.assertIn("frame 1", output.getvalue())
        self.assertNotIn("frame 2", output.getvalue())
        self.assertIn("frame 3", output.getvalue())
        self.assertIn("elapsed 00:00:02", output.getvalue())
        self.assertIn("eta --:--:--", output.getvalue())
        self.assertTrue(output.getvalue().endswith("\n"))

    def test_initial_field_order_scan_uses_reported_frame_total(self) -> None:
        output = io.StringIO()
        output.isatty = lambda: True
        process = mock.Mock(
            stdout=io.StringIO(
                "best_effort_timestamp_time=0|duration_time=1|interlaced_frame=0\n"
                "best_effort_timestamp_time=1|duration_time=1|interlaced_frame=0\n"
            )
        )
        process.wait.return_value = 0
        with (
            mock.patch.dict(os.environ, {"TERM": "xterm", "NO_COLOR": "1", "CI": ""}),
            mock.patch("time.monotonic", side_effect=[0, 1, 2, 3]),
            mock.patch.object(video_probe, "require_tool", return_value="ffprobe"),
            mock.patch.object(subprocess, "Popen", return_value=process),
            contextlib.redirect_stderr(output),
        ):
            video.assert_hevc_supported(
                {"streams": [{"codec_type": "video", "pix_fmt": "yuv420p", "nb_frames": "2"}]},
                source=Path("source.mp4"),
            )
        self.assertIn("Checking decoded video field order", output.getvalue())
        self.assertIn("50.0%", output.getvalue())
        self.assertIn("frame 1/2", output.getvalue())
        self.assertIn("eta 00:00:01", output.getvalue())

    def test_frame_scans_estimate_remaining_from_duration_without_frame_total(self) -> None:
        for scan in ("initial", "verification"):
            for stream_duration, format_duration in (("10", "20"), (None, "10"), ("-1", "10")):
                with self.subTest(scan=scan, duration=stream_duration):
                    output = io.StringIO()
                    output.isatty = lambda: True
                    process = mock.Mock(
                        stdout=io.StringIO(
                            "best_effort_timestamp_time=100|duration_time=2|interlaced_frame=0\n"
                            "best_effort_timestamp_time=102|duration_time=2|interlaced_frame=0\n"
                        )
                    )
                    process.wait.return_value = 0
                    data = {
                        "streams": [
                            {
                                "codec_type": "video",
                                "pix_fmt": "yuv420p",
                                "duration": stream_duration,
                            }
                        ],
                        "format": {"duration": format_duration},
                    }
                    with (
                        mock.patch.dict(os.environ, {"TERM": "xterm", "NO_COLOR": "1", "CI": ""}),
                        mock.patch("time.monotonic", side_effect=[0, 1, 2, 3]),
                        mock.patch.object(video_probe, "require_tool", return_value="ffprobe"),
                        mock.patch.object(subprocess, "Popen", return_value=process),
                        contextlib.redirect_stderr(output),
                    ):
                        if scan == "initial":
                            video.assert_hevc_supported(data, source=Path("source.mp4"))
                        else:
                            _, frames = video_probe.hevc_frame_probe(Path("source.mp4"), data)
                            self.assertEqual(len(frames), 2)
                    self.assertIn("20.0%", output.getvalue())
                    self.assertIn("eta 00:00:04", output.getvalue())
                    self.assertIn("40.0%", output.getvalue())
                    self.assertIn("eta 00:00:03", output.getvalue())
                    self.assertIn("frame 2", output.getvalue())

    def test_frame_scan_keeps_eta_visible_on_an_eighty_column_terminal(self) -> None:
        output = io.StringIO()
        output.isatty = lambda: True
        process = mock.Mock(
            stdout=io.StringIO("best_effort_timestamp_time=0|duration_time=1|interlaced_frame=0\n")
        )
        process.wait.return_value = 0
        with (
            mock.patch.dict(os.environ, {"TERM": "xterm", "NO_COLOR": "1", "CI": ""}),
            mock.patch("shutil.get_terminal_size", return_value=os.terminal_size((80, 24))),
            mock.patch("time.monotonic", side_effect=[0, 1, 2]),
            mock.patch.object(video_probe, "require_tool", return_value="ffprobe"),
            mock.patch.object(subprocess, "Popen", return_value=process),
            contextlib.redirect_stderr(output),
        ):
            video.assert_hevc_supported(
                {"streams": [{"codec_type": "video", "pix_fmt": "yuv420p", "nb_frames": "1"}]},
                source=Path("source.mp4"),
            )
        self.assertIn("eta 00:00:00", output.getvalue())

    def test_failed_frame_scan_ends_progress_line_without_success(self) -> None:
        output = io.StringIO()
        output.isatty = lambda: True
        with (
            mock.patch.dict(os.environ, {"TERM": "xterm", "NO_COLOR": "1", "CI": ""}),
            contextlib.redirect_stderr(output),
            self.assertRaises(MediaError),
        ):
            self.read_frames("malformed\n")
        self.assertTrue(output.getvalue().endswith("\n"))
        self.assertNotIn("complete", output.getvalue())
        self.assertNotIn("100.0%", output.getvalue())

    def test_frame_scan_stays_quiet_without_interactive_stderr(self) -> None:
        for environment in ({"TERM": "xterm"}, {"TERM": "dumb"}):
            output = io.StringIO()
            output.isatty = lambda: environment["TERM"] == "dumb"
            with (
                self.subTest(environment=environment),
                mock.patch.dict(os.environ, environment),
                contextlib.redirect_stdout(io.StringIO()) as stdout,
                contextlib.redirect_stderr(output),
            ):
                frames = self.read_frames(
                    "best_effort_timestamp_time=0|duration_time=1|interlaced_frame=0\n"
                )
            self.assertEqual(len(frames), 1)
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(stdout.getvalue(), "")

    def test_frame_scan_progress_fits_terminal_width(self) -> None:
        output = io.StringIO()
        output.isatty = lambda: True
        frame = "best_effort_timestamp_time=0|duration_time=1|interlaced_frame=0\n"
        frames = frame + frame.replace("timestamp_time=0", "timestamp_time=1")
        with (
            mock.patch.dict(os.environ, {"TERM": "xterm", "NO_COLOR": "1", "CI": ""}),
            mock.patch("shutil.get_terminal_size", return_value=os.terminal_size((80, 24))),
            mock.patch("time.monotonic", side_effect=[0, 1, 2, 3]),
            contextlib.redirect_stderr(output),
        ):
            self.read_frames(frames, total_frames=1000, label="Scanning source video frames")
        for line in output.getvalue().split("\x1b[2K\r")[1:]:
            self.assertLessEqual(len(line.rstrip("\n")), 79)
        self.assertIn("frame 2/1000", output.getvalue().split("\x1b[2K\r")[-1])
        self.assertIn("Scanning source video frames", output.getvalue())

    def test_frame_scan_uses_stderr_width_when_stdout_is_redirected(self) -> None:
        output = io.StringIO()
        output.isatty = lambda: True
        output.fileno = lambda: 2

        def terminal_size(descriptor: int) -> os.terminal_size:
            if descriptor != 2:
                raise OSError("redirected stdout")
            return os.terminal_size((25, 24))

        with (
            mock.patch.dict(
                os.environ,
                {"TERM": "xterm", "NO_COLOR": "1", "CI": "", "COLUMNS": "0", "LINES": "0"},
            ),
            mock.patch("os.get_terminal_size", side_effect=terminal_size),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(output),
        ):
            self.read_frames("best_effort_timestamp_time=0|duration_time=1|interlaced_frame=0\n")
        for line in output.getvalue().split("\x1b[2K\r")[1:]:
            self.assertLessEqual(len(line.rstrip("\n")), 24, repr(line))

    def test_video_frame_timings_rejects_malformed_values(self) -> None:
        for timestamp, duration in (
            ("0", "N/A"),
            ("nan", "1"),
            ("inf", "1"),
            ("0", "0"),
            ("0", "-1"),
        ):
            with (
                self.subTest(timestamp=timestamp, duration=duration),
                self.assertRaisesRegex(MediaError, "Malformed video frame timing"),
            ):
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
                        video_probe.progressive_hevc_stream(stream, frames)["field_order"],
                        "progressive",
                    )
                else:
                    with self.assertRaisesRegex(MediaError, "field order"):
                        video_probe.progressive_hevc_stream(stream, frames)

    def test_progressive_frame_proof_rejects_malformed_reported_counts(self) -> None:
        frames = (video_probe.FrameTiming(0, 1, False),)
        for count in ("N/A", "0", "2", True, "invalid"):
            with self.subTest(count=count), self.assertRaisesRegex(MediaError, "frame count"):
                video_probe.progressive_hevc_stream({"nb_frames": count}, frames)

    def test_video_frame_probe_rejects_decode_errors_and_empty_data(self) -> None:
        valid = "best_effort_timestamp_time=0|duration_time=1|interlaced_frame=0\n"
        for output, diagnostics, returncode in (
            (valid, "decode error", 0),
            ("", "", 0),
            ("invalid", "", 0),
            (valid, "failed", 1),
        ):
            with (
                self.subTest(output=output, diagnostics=diagnostics, returncode=returncode),
                self.assertRaises(MediaError),
            ):
                self.read_frames(output, diagnostics, returncode)

    def test_excluded_frame_side_data_and_compact_output(self) -> None:
        frames = self.read_frames(
            "best_effort_timestamp_time=0|duration_time=1|interlaced_frame=0|\n"
        )
        self.assertEqual(frames, (video_probe.FrameTiming(0, 1, False),))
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
            mock.patch.object(video_probe, "require_tool", return_value="ffprobe"),
            mock.patch.object(subprocess, "Popen", side_effect=OSError("launch failed")),
            self.assertRaisesRegex(MediaError, "Could not run ffprobe"),
        ):
            video_probe.video_frame_timings(Path("source.mp4"))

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
                    mock.patch.object(video_probe, "require_tool", return_value="ffprobe"),
                    mock.patch.object(subprocess, "Popen", return_value=process) as launch,
                ):
                    digests = video_probe.remux_packet_digests(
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
                digest = video_probe.PacketDigest(1, "a" * 64, 0)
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
                    video_probe,
                    "video_frame_timings",
                    return_value=(video_probe.FrameTiming(0, 1, False),),
                ),
                mock.patch.object(video, "mp4_layout", return_value=mock.Mock(faststart=True)),
                mock.patch.object(video, "compare_track_headers", return_value=[]),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                video.verify_files(source, target)
                with self.assertRaisesRegex(MediaError, "dimensions differ"):
                    video.verify_files(source, target)
            self.assertEqual(probe.call_args_list, [mock.call(source), mock.call(target)] * 2)
