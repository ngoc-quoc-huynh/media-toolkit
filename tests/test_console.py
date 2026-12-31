import contextlib
import io
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import media.operations as operations
from media import cli, console, short
from media.core import MediaError
from media.metadata import Overrides


def terminal() -> io.StringIO:
    stream = io.StringIO()
    stream.isatty = lambda: True
    return stream


class ConsoleTests(unittest.TestCase):
    def setUp(self) -> None:
        environment = mock.patch.dict(os.environ, {"TERM": "xterm", "NO_COLOR": "", "CI": ""})
        environment.start()
        self.addCleanup(environment.stop)
        self.enterContext(mock.patch.object(console, "ansi_supported", return_value=True))

    def test_colors_only_the_label_and_preserves_literal_detail(self) -> None:
        for tone, color in console.COLORS.items():
            with self.subTest(tone=tone), contextlib.redirect_stdout(terminal()) as output:
                console.status("Output: /tmp/[red] clip.mp4", tone)
                self.assertEqual(
                    output.getvalue(), f"\x1b[{color}mOutput:\x1b[0m /tmp/[red] clip.mp4\n"
                )

    def test_redirected_output_is_plain(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()) as output:
            console.status("OK: clip.mp4", "success")
        self.assertEqual(output.getvalue(), "OK: clip.mp4\n")

    def test_terminal_and_no_color_settings(self) -> None:
        for environment in (
            {"NO_COLOR": "1"},
            {"NO_COLOR": "0"},
            {"TERM": "dumb"},
            {"TERM": "unknown"},
        ):
            with self.subTest(environment=environment), mock.patch.dict(os.environ, environment):
                with contextlib.redirect_stdout(terminal()) as output:
                    console.status("OK: clip.mp4", "success")
                self.assertEqual(output.getvalue(), "OK: clip.mp4\n")

    def test_stdout_and_stderr_detect_terminals_independently(self) -> None:
        with (
            contextlib.redirect_stdout(io.StringIO()) as output,
            contextlib.redirect_stderr(terminal()) as error,
        ):
            console.status("Output: clip.mp4", "success")
            console.status("Warning: example", "warning", stderr=True)
        self.assertNotIn("\x1b", output.getvalue())
        self.assertEqual(error.getvalue(), "\x1b[33mWarning:\x1b[0m example\n")

    def test_stages_are_interactive_stderr_only(self) -> None:
        for stream, expected in ((terminal(), True), (io.StringIO(), False)):
            with (
                self.subTest(interactive=expected),
                contextlib.redirect_stdout(io.StringIO()) as output,
                contextlib.redirect_stderr(stream),
            ):
                console.stage("Verifying...")
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(bool(stream.getvalue()), expected)

    def test_no_color_keeps_live_progress_but_dumb_terminal_disables_it(self) -> None:
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertTrue(console.interactive(terminal()))
        with mock.patch.dict(os.environ, {"TERM": "dumb"}):
            self.assertFalse(console.interactive(terminal()))

    def test_ci_and_non_ansi_terminals_do_not_emit_escape_sequences(self) -> None:
        with (
            mock.patch.dict(os.environ, {"CI": "true"}),
            contextlib.redirect_stderr(terminal()) as output,
        ):
            console.stage("Verifying...")
            console.status("Warning: example", "warning", stderr=True)
            with console.frame_progress("Scanning") as update:
                update(1, 1)
        self.assertEqual(output.getvalue(), "Warning: example\n")
        with (
            mock.patch.object(console, "ansi_supported", return_value=False),
            mock.patch.object(console, "terminal_width", return_value=8),
            contextlib.redirect_stderr(terminal()) as output,
        ):
            console.status("Warning: example", "warning", stderr=True)
            with console.frame_progress("Scanning") as update:
                update(1, 1)
        self.assertIn("Warning: example\n", output.getvalue())
        self.assertIn("\r        \r", output.getvalue())
        self.assertNotIn("\x1b", output.getvalue())

    def test_control_characters_and_wide_filenames_are_safe(self) -> None:
        self.assertEqual(console.fit_text("海a\u0301b", 3), "海a\u0301")
        self.assertEqual(console.safe_text("clip\x1b[31m\n.mp4"), "clip\\x1b[31m\\n.mp4")
        # macOS puts a narrow no-break space into screenshot names.
        for name in ("10.00.00\u202fAM.png", "\U0001f469\u200d\U0001f4bb.jpg"):
            self.assertEqual(console.safe_text(name), name)
        with (
            mock.patch.object(console, "terminal_width", return_value=8),
            contextlib.redirect_stderr(terminal()) as output,
        ):
            console.stage("海海海海\x1b[31m")
        self.assertNotIn("[31m", output.getvalue())
        self.assertIn("海海海海", output.getvalue())

    def test_inspection_and_validation_escape_filenames(self) -> None:
        path = Path("clip\x1b[31m\n.jpg")
        with (
            mock.patch.object(operations, "require_file", return_value=path),
            mock.patch.object(Path, "stat", return_value=mock.Mock(st_size=1)),
            mock.patch.object(
                operations,
                "exif_json",
                return_value={"File:FileType": "JPEG", "File:MIMEType": "image/jpeg"},
            ),
            mock.patch.object(operations, "inspect_with_exiftool"),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            operations.inspect_file(path, show_all=False, validate=False)
            operations.print_archive_result(path, ["invalid"])
            operations.print_archive_summary([path], [path])
        self.assertEqual(output.getvalue().count(console.safe_text(str(path))), 3)

    def test_frame_progress_clears_on_interruption(self) -> None:
        with (
            contextlib.redirect_stderr(terminal()) as output,
            self.assertRaises(KeyboardInterrupt),
            console.frame_progress("Scanning", 2) as update,
        ):
            update(2, 2)
            raise KeyboardInterrupt
        self.assertTrue(output.getvalue().endswith("\x1b[2K\r\n"))
        self.assertNotIn("100.0%", output.getvalue())

    def test_errors_keep_exit_status_and_stderr(self) -> None:
        with (
            mock.patch.object(cli, "main", side_effect=MediaError("example")),
            contextlib.redirect_stdout(io.StringIO()) as output,
            contextlib.redirect_stderr(terminal()) as error,
        ):
            self.assertEqual(cli.entrypoint(), 1)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(error.getvalue(), "\x1b[31mError:\x1b[0m example\n")

    def test_closed_output_pipe_exits_quietly(self) -> None:
        # A real pipe proves the interpreter's final stdout flush stays quiet too.
        code = (
            "from media import cli\n"
            "def main():\n"
            "    while True:\n"
            "        print('line')\n"
            "cli.main = main\n"
            "raise SystemExit(cli.entrypoint())\n"
        )
        source = str(Path(cli.__file__).parents[1])
        environment = {**os.environ, "PYTHONPATH": source}
        with subprocess.Popen(
            [sys.executable, "-c", code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
        ) as process:
            assert process.stdout is not None and process.stderr is not None
            self.assertEqual(process.stdout.readline(), b"line\n")
            process.stdout.close()
            error = process.stderr.read()
            self.assertEqual(process.wait(timeout=10), 1)
        self.assertEqual(error, b"")

    def test_interrupt_is_explained_and_still_ends_the_process_by_signal(self) -> None:
        # Shell loops only stop when the command itself dies from SIGINT.
        for arguments, message in (
            (["hevc", "a.mp4"], "Stopped: your original videos are unchanged.\n"),
            (["remux"], "Stopped: your original videos are unchanged.\n"),
            (["a.jpg", "-t", "x"], "Stopped: the command did not finish.\n"),
        ):
            code = (
                "import sys\n"
                "from media import cli\n"
                "def main():\n"
                "    raise KeyboardInterrupt\n"
                "cli.main = main\n"
                f"sys.argv = ['media', *{arguments!r}]\n"
                "raise SystemExit(cli.entrypoint())\n"
            )
            source = str(Path(cli.__file__).parents[1])
            with self.subTest(arguments=arguments):
                result = subprocess.run(
                    [sys.executable, "-c", code],
                    check=False,
                    capture_output=True,
                    text=True,
                    env={**os.environ, "PYTHONPATH": source},
                )
                self.assertEqual((result.stdout, result.stderr), ("", message))
                self.assertEqual(result.returncode, -signal.SIGINT)

    def test_help_documents_color_control_for_both_interfaces(self) -> None:
        for parser in (cli.build_parser(), short.build_parser()):
            self.assertIn("NO_COLOR=1", parser.format_help())

    def test_progress_is_cropped_before_adding_style(self) -> None:
        with (
            mock.patch.object(operations.time, "monotonic", return_value=1),
            contextlib.redirect_stderr(terminal()) as output,
        ):
            operations.read_ffmpeg_output(
                ["frame=42\n", "progress=continue\n", "progress=end\n"],
                label="Encoding",
                started=0,
                total_frames=None,
                interactive=True,
                terminal_width=12,
            )
        self.assertEqual(output.getvalue(), "\x1b[2K\r\x1b[36mEncoding: el\x1b[0m")

    def test_ffmpeg_diagnostics_are_bounded_and_exclude_progress(self) -> None:
        diagnostics = operations.read_ffmpeg_output(
            [*(f"diagnostic {i}\n" for i in range(100)), "frame=42\n", "progress=end\n"],
            label="Processing",
            started=0,
            total_frames=None,
            interactive=False,
            terminal_width=80,
        )
        self.assertEqual(diagnostics.maxlen, 50)
        self.assertEqual(list(diagnostics), [f"diagnostic {i}" for i in range(50, 100)])

    def test_ffmpeg_failure_shows_the_last_diagnostics_without_the_command(self) -> None:
        process = mock.Mock()
        process.stderr = io.StringIO("".join(f"diagnostic {i}\n" for i in range(60)))
        process.wait.return_value = 1
        with (
            mock.patch.object(operations, "require_tool", return_value="ffmpeg"),
            mock.patch.object(operations.subprocess, "Popen", return_value=process),
            mock.patch.object(operations.time, "monotonic", side_effect=[0, 3]),
            contextlib.redirect_stdout(io.StringIO()) as output,
            contextlib.redirect_stderr(io.StringIO()) as error,
            self.assertRaises(MediaError) as raised,
        ):
            operations.ffmpeg_run(["-i", "input clip.mp4", "output.mp4"])
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(error.getvalue(), "Processing failed: elapsed 00:00:03\n")
        self.assertTrue(str(raised.exception).startswith("ffmpeg failed (exit code 1):\n"))
        self.assertNotIn("-i", str(raised.exception))
        self.assertNotIn("diagnostic 9\n", str(raised.exception))
        self.assertIn("diagnostic 10\n", str(raised.exception))
        self.assertTrue(str(raised.exception).endswith("diagnostic 59"))

    def test_ffmpeg_launch_failure_names_the_tool_without_success_output(self) -> None:
        with (
            mock.patch.object(operations, "require_tool", return_value="/tools/ffmpeg"),
            mock.patch.object(
                operations.subprocess, "Popen", side_effect=OSError("permission denied")
            ),
            contextlib.redirect_stdout(io.StringIO()) as output,
            contextlib.redirect_stderr(io.StringIO()) as error,
            self.assertRaises(MediaError) as raised,
        ):
            operations.ffmpeg_run(["-i", "input clip.mp4", "output.mp4"])
        self.assertEqual(str(raised.exception), "Could not run /tools/ffmpeg: permission denied")
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(error.getvalue(), "")

    def test_ffmpeg_success_is_quiet_on_stdout_and_dumb_terminal(self) -> None:
        process = mock.Mock()
        process.stderr = io.StringIO("progress=end\n")
        process.wait.return_value = 0
        with (
            mock.patch.dict(os.environ, {"TERM": "dumb"}),
            mock.patch.object(operations, "require_tool", return_value="ffmpeg"),
            mock.patch.object(operations.subprocess, "Popen", return_value=process),
            mock.patch.object(operations.time, "monotonic", side_effect=[0, 3]),
            contextlib.redirect_stdout(io.StringIO()) as output,
            contextlib.redirect_stderr(terminal()) as error,
        ):
            operations.ffmpeg_run(["-i", "input.mp4", "output.mp4"])
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(error.getvalue(), "Processing complete: elapsed 00:00:03\n")


class BatchOutputTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.paths = [self.directory / "a.jpg", self.directory / "b.jpg"]
        for path in self.paths:
            path.write_bytes(b"original")
        self.overrides = Overrides(tagadd=["test"])
        self.backup = self.directory / "backup"
        self.kept = f"Originals kept in: {self.backup}\n"
        self.stdout = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.stderr = self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.enterContext(
            mock.patch.object(
                operations,
                "apply_overrides",
                side_effect=lambda path, *_args, **_kwargs: path.write_bytes(b"edited"),
            )
        )
        self.verify = self.enterContext(
            mock.patch.object(operations, "compare_metadata", return_value=[])
        )

    def test_summary_and_paths_only_follow_successful_publication(self) -> None:
        real_publish = operations.publish_edits

        def publish(prepared: list[operations.PreparedEdit]) -> None:
            self.assertEqual(self.stdout.getvalue(), "")
            real_publish(prepared)

        with (
            mock.patch.object(operations, "publish_edits", side_effect=publish),
            mock.patch.object(operations.time, "monotonic", side_effect=[10, 13.8]),
        ):
            operations.edit_directory(self.directory, self.overrides)
        self.assertEqual(
            self.stdout.getvalue(),
            f"Updated: {self.paths[0]}\nUpdated: {self.paths[1]}\n"
            "Summary: 2 updated | 0 unchanged | elapsed 00:00:03\n",
        )
        self.assertEqual(
            self.stderr.getvalue(), f"Preparing: 2 media files in {self.directory}\n{self.kept}"
        )
        for path in self.paths:
            self.assertEqual(path.read_bytes(), b"edited")
        self.assertEqual(sorted(self.directory.iterdir()), [*self.paths, self.backup])

    def test_interactive_batch_shows_position_and_verification(self) -> None:
        output = terminal()
        with (
            mock.patch.dict(os.environ, {"TERM": "xterm", "CI": "", "NO_COLOR": "1"}),
            mock.patch.object(console, "ansi_supported", return_value=True),
            contextlib.redirect_stderr(output),
        ):
            operations.edit_directory(self.directory, self.overrides, backup=False)
        self.assertIn("[1/2] a.jpg", output.getvalue())
        self.assertIn("[2/2] b.jpg", output.getvalue())
        self.assertEqual(output.getvalue().count("Verifying metadata..."), 2)
        self.assertIn("Publishing: 2 verified media files", output.getvalue())

    def test_files_that_already_match_are_reported_and_left_alone(self) -> None:
        self.paths[0].write_bytes(b"edited")
        operations.edit_directory(self.directory, self.overrides)
        self.assertRegex(
            self.stdout.getvalue(),
            rf"^No changes needed: {self.paths[0]}\nUpdated: {self.paths[1]}\n"
            r"Summary: 1 updated \| 1 unchanged \| elapsed 00:00:\d\d\n$",
        )
        self.assertEqual([path.name for path in self.backup.iterdir()], ["b.jpg"])

    def test_edit_without_any_change_creates_no_backup(self) -> None:
        with mock.patch.object(operations, "apply_overrides", return_value=False):
            operations.edit_file(self.paths[0], self.overrides)
            operations.edit_directory(self.directory, self.overrides)
        self.assertNotIn("Updated", self.stdout.getvalue())
        self.assertEqual(self.stdout.getvalue().count("No changes needed: "), 3)
        self.assertEqual(sorted(self.directory.iterdir()), self.paths)

    def test_preparation_failure_has_no_success_output_and_keeps_originals(self) -> None:
        self.verify.side_effect = [[], ["simulated metadata mismatch"]]
        with self.assertRaisesRegex(MediaError, "verification failed"):
            operations.edit_directory(self.directory, self.overrides)
        self.assertEqual(self.stdout.getvalue(), "")
        for path in self.paths:
            self.assertEqual(path.read_bytes(), b"original")
        self.assertEqual(sorted(self.directory.iterdir()), self.paths)

    def test_publication_failure_rolls_back_without_success_output(self) -> None:
        real_link = os.link
        links = 0

        def link(source: Path, target: Path, **kwargs: object) -> None:
            nonlocal links
            links += 1
            if links == 2:
                raise OSError("simulated second publication failure")
            real_link(source, target, **kwargs)

        with (
            mock.patch.object(operations.os, "link", side_effect=link),
            self.assertRaisesRegex(MediaError, "publication failed"),
        ):
            operations.edit_directory(self.directory, self.overrides, backup=False)
        self.assertEqual(self.stdout.getvalue(), "")
        for path in self.paths:
            self.assertEqual(path.read_bytes(), b"original")
        self.assertEqual(sorted(self.directory.iterdir()), self.paths)

    def test_one_file_directory_omits_redundant_summary(self) -> None:
        self.paths[1].unlink()
        operations.edit_directory(self.directory, self.overrides)
        self.assertEqual(self.stdout.getvalue(), f"Updated: {self.paths[0]}\n")
        self.assertEqual(
            self.stderr.getvalue(), f"Preparing: 1 media file in {self.directory}\n{self.kept}"
        )

    def test_explicit_single_file_output(self) -> None:
        operations.edit_file(self.paths[0], self.overrides)
        self.assertEqual(self.stdout.getvalue(), f"Updated: {self.paths[0]}\n")
        self.assertEqual(self.stderr.getvalue(), self.kept)

    def test_empty_directory_does_not_report_success(self) -> None:
        for path in self.paths:
            path.unlink()
        with self.assertRaisesRegex(MediaError, "No supported media files"):
            operations.edit_directory(self.directory, self.overrides)
        self.assertEqual(self.stdout.getvalue(), "")
        self.assertEqual(self.stderr.getvalue(), "")


class ProgressTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(mock.patch.dict(os.environ, {"CI": ""}))
        self.enterContext(mock.patch.object(console, "ansi_supported", return_value=True))

    def test_ffmpeg_invalid_encoding_is_reaped_and_cleared(self) -> None:
        process = mock.Mock()
        process.stderr = io.StringIO()
        process.poll.return_value = None
        error = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        with (
            mock.patch.dict(os.environ, {"TERM": "xterm"}),
            mock.patch.object(console, "ansi_supported", return_value=True),
            mock.patch.object(operations, "require_tool", return_value="ffmpeg"),
            mock.patch.object(operations.subprocess, "Popen", return_value=process) as popen,
            mock.patch.object(operations, "read_ffmpeg_output", side_effect=error),
            contextlib.redirect_stderr(terminal()) as stderr,
            self.assertRaisesRegex(MediaError, "invalid UTF-8"),
        ):
            operations.ffmpeg_run(["input.mp4"])
        self.assertEqual(popen.call_args.kwargs["encoding"], "utf-8")
        process.kill.assert_called_once()
        process.wait.assert_called_once()
        self.assertTrue(process.stderr.closed)
        self.assertEqual(stderr.getvalue(), "\x1b[2K\r\n")

    def progress(self, *frames: int, total: int | None = 180, width: int = 200) -> list[str]:
        """Render one line per frame count, ten seconds apart."""
        # FFmpeg reports the audio position here until the audio ends, then the video position.
        lines = [
            line
            for index, frame in enumerate(frames)
            for line in (
                f"frame={frame}\n",
                "fps=12.5\n",
                f"out_time=00:00:0{5 - index}.900000\n",
                "progress=continue\n",
            )
        ]
        with (
            mock.patch.dict(os.environ, {"TERM": "xterm", "NO_COLOR": "1"}),
            mock.patch.object(
                operations.time, "monotonic", side_effect=[10 * i for i in range(1, 9)]
            ),
            contextlib.redirect_stderr(terminal()) as output,
        ):
            operations.read_ffmpeg_output(
                lines,
                label="Encoding",
                started=0,
                total_frames=total,
                interactive=True,
                terminal_width=width,
            )
        return output.getvalue().split("\x1b[2K\r")[1:]

    def test_encoding_progress_follows_frames_and_never_goes_back(self) -> None:
        self.assertEqual(
            self.progress(45, 90, 180),
            [
                "Encoding: 25.0% | eta 00:00:30 | elapsed 00:00:10 | frame 45/180 | fps 12.5",
                "Encoding: 50.0% | eta 00:00:20 | elapsed 00:00:20 | frame 90/180 | fps 12.5",
                "Encoding: 100.0% | eta 00:00:00 | elapsed 00:00:30 | frame 180/180 | fps 12.5",
            ],
        )

    def test_encoding_progress_without_a_first_frame_or_a_total(self) -> None:
        self.assertEqual(
            self.progress(0),
            ["Encoding: 0.0% | eta --:--:-- | elapsed 00:00:10 | frame 0/180 | fps 12.5"],
        )
        self.assertEqual(
            self.progress(45, total=None), ["Encoding: elapsed 00:00:10 | frame 45 | fps 12.5"]
        )
        # An estimated total can be a little too low.
        self.assertIn("100.0% | eta 00:00:00", self.progress(181)[0])

    def test_narrow_terminal_drops_whole_parts_and_keeps_the_percentage(self) -> None:
        self.assertEqual(
            self.progress(45, width=60), ["Encoding: 25.0% | eta 00:00:30 | elapsed 00:00:10"]
        )
        self.assertEqual(self.progress(45, width=20), ["Encoding: 25.0%"])

    def test_expected_frames_are_counted_or_estimated(self) -> None:
        for stream, duration, expected in (
            ({"nb_frames": "180", "avg_frame_rate": "30/1"}, 9.0, 180),
            ({"avg_frame_rate": "30000/1001"}, 10.0, 300),
            ({"nb_frames": "0", "avg_frame_rate": "25/1"}, 2.0, 50),
            ({"avg_frame_rate": "0/0"}, 10.0, None),
            ({"avg_frame_rate": "25/1"}, None, None),
            ({}, 10.0, None),
        ):
            with self.subTest(stream=stream, duration=duration):
                self.assertEqual(operations.expected_frames(stream, duration), expected)

    def test_elapsed_time_format(self) -> None:
        self.assertEqual(operations.format_elapsed(0), "00:00:00")
        self.assertEqual(operations.format_elapsed(3661.9), "01:01:01")

    def test_ffmpeg_progress_includes_elapsed_time(self) -> None:
        process = mock.Mock()
        process.stderr = io.StringIO(
            "frame=42\nfps=21.0\nout_time=00:00:02.000000\n"
            "speed=1.05x\nprogress=continue\nprogress=end\n"
        )
        process.wait.return_value = 0
        with (
            mock.patch.object(operations, "require_tool", return_value="ffmpeg"),
            mock.patch.object(operations.subprocess, "Popen", return_value=process) as popen,
            mock.patch.object(operations.time, "monotonic", side_effect=[10.0, 11.0, 12.0, 13.0]),
        ):
            terminal = io.StringIO()
            terminal.isatty = lambda: True
            with (
                mock.patch.dict(os.environ, {"TERM": "xterm"}),
                contextlib.redirect_stderr(terminal) as stderr,
            ):
                operations.ffmpeg_run(
                    ["-i", "input.mp4", "output.mp4"],
                    label="Encoding",
                    total_frames=336,
                )
        command = popen.call_args.args[0]
        self.assertEqual(command[5:7], ["-stats_period", "1"])
        self.assertIn("-progress", command)
        self.assertIn("pipe:2", command)
        self.assertIn("Encoding: 12.5% | eta 00:00:07 | elapsed 00:00:01", stderr.getvalue())
        self.assertIn("Encoding complete: elapsed 00:00:03", stderr.getvalue())

    def test_ffmpeg_progress_is_not_emitted_when_redirected(self) -> None:
        process = mock.Mock()
        process.stderr = io.StringIO("frame=42\nprogress=continue\nprogress=end\n")
        process.wait.return_value = 0
        with (
            mock.patch.object(operations, "require_tool", return_value="ffmpeg"),
            mock.patch.object(operations.subprocess, "Popen", return_value=process),
            mock.patch.object(operations.time, "monotonic", side_effect=[10.0, 13.0]),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            operations.ffmpeg_run(["-i", "input.mp4", "output.mp4"])
        self.assertEqual(stderr.getvalue(), "Processing complete: elapsed 00:00:03\n")
