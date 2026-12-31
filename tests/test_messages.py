"""Run the real command and tools, and check what a user reads."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from helpers import ffmpeg, media


class MessageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.photo = self.directory / "photo.jpg"
        ffmpeg("testsrc=s=64x48", "-frames:v", "1", self.photo)

    def error(self, *arguments: str | Path) -> str:
        result = media(*arguments)
        self.assertEqual((result.returncode, result.stdout), (1, ""), result.stderr)
        # Internal names of commands, options and temporary files do not help the user.
        self.assertNotRegex(result.stderr, r"-overwrite_original|-show_format|\.media-|/bin/")
        return result.stderr

    def snapshot(self) -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in self.directory.rglob("*") if path.is_file()}

    def test_wrong_photo_extension_is_explained_with_the_fix(self) -> None:
        wrong = self.directory / "wrong.png"
        shutil.copy(self.photo, wrong)
        before = self.snapshot()
        expected = (
            f"Error: Wrong extension: {wrong} is really a JPEG file. "
            "Correct it with media fix, then try again.\n"
        )
        for arguments in (
            (wrong, "-t", "a"),
            (wrong, "-r", "90"),
            ("-c", self.photo, wrong),
        ):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.error(*arguments), expected)
        self.assertEqual(self.snapshot(), before)

    def test_damaged_files_are_named_without_tool_commands(self) -> None:
        video, photo = self.directory / "broken.mp4", self.directory / "broken.jpg"
        for path in (video, photo):
            path.write_bytes(b"not a media file")
        for arguments, path in (
            ((video,), video),
            (("hevc", video), video),
            (("remux", video), video),
            ((photo,), photo),
            ((photo, "-t", "a"), photo),
        ):
            with self.subTest(arguments=arguments):
                self.assertRegex(
                    self.error(*arguments).splitlines()[0],
                    rf"^Error: Could not read {path}\. It may be damaged or incomplete",
                )

    def video(self, name: str, *options: str) -> Path:
        path = self.directory / name
        ffmpeg("testsrc=s=64x48:d=1", "-c:v", "libx264", *options, path)
        return path

    def test_refused_conversions_give_the_reason_in_plain_words(self) -> None:
        color = "setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc"
        for path, reason in (
            (self.photo, "Only videos can be converted"),
            (self.video("hdr.mp4", "-vf", color, "-pix_fmt", "yuv420p10le"), "HDR"),
            (self.video("color.mp4", "-pix_fmt", "yuv444p"), "color detail"),
            (self.video("small.mp4", "-pix_fmt", "yuv420p", "-crf", "51"), "not be smaller"),
        ):
            with self.subTest(path=path.name):
                message = self.error("hevc", path)
                self.assertIn(reason, message)
                self.assertNotRegex(message, r"(?i)publish|preset|refus|bit-depth|director")
                self.assertFalse((self.directory / "hevc").exists())

    def test_failed_video_in_a_folder_is_named_once(self) -> None:
        broken = self.directory / "broken.mp4"
        broken.write_bytes(b"not a media file")
        result = media("hevc", self.directory)
        failure = next(line for line in result.stderr.splitlines() if line.startswith("Failed: "))
        self.assertEqual(failure.count(str(broken)), 1)
        self.assertEqual(result.returncode, 1)

    def test_locked_folder_is_named_once_without_an_error_number(self) -> None:
        video = self.video("clip.mp4", "-pix_fmt", "yuv420p")
        self.directory.chmod(0o500)
        self.addCleanup(self.directory.chmod, 0o700)
        self.assertEqual(
            self.error("remux", video),
            f"Error: Could not use the output folder: {self.directory / 'remux'}: "
            "Permission denied\n",
        )

    def test_repeating_a_date_gps_or_rotation_keeps_the_original(self) -> None:
        for edit in (("-d", "2026-08-19 14:05"), ("-g", "51.5,12.25"), ("-r", "90")):
            with self.subTest(edit=edit):
                first = media(self.photo, *edit, "--no-backup")
                self.assertEqual(first.returncode, 0, first.stderr)
                before = self.photo.stat()
                repeat = media(self.photo, *edit)
                self.assertEqual(repeat.returncode, 0, repeat.stderr)
                self.assertEqual(repeat.stdout, f"No changes needed: {self.photo}\n")
                self.assertEqual(self.photo.stat().st_ino, before.st_ino)
                self.assertFalse((self.directory / "backup").exists())

    def test_clearing_absent_tags_still_checks_the_media_kind(self) -> None:
        wrong = self.photo.rename(self.directory / "photo.mp4")
        before = self.snapshot()
        self.assertIn(f"Could not read {wrong}", self.error(wrong, "-C"))
        self.assertEqual(self.snapshot(), before)

    def test_an_edit_that_changes_nothing_says_so_and_keeps_the_file(self) -> None:
        self.assertEqual(media(self.photo, "-t", "a", "--no-backup").returncode, 0)
        before = self.snapshot()
        for edit in (("-t", "a"), ("-x", "missing"), ("-T", "a"), ("-t", "a", "-x", "missing")):
            with self.subTest(edit=edit):
                result = media(self.photo, *edit)
                self.assertEqual(result.stdout, f"No changes needed: {self.photo}\n")
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertEqual(self.snapshot(), before)
        # A second, real change must still be applied.
        result = media(self.photo, "-x", "missing", "-g", "51.5,12.25", "--no-backup")
        self.assertEqual(result.stdout, f"Updated: {self.photo}\n")

    def test_missing_gps_is_reported_without_adding_a_result(self) -> None:
        message = f"No GPS coordinates: {self.photo}\n"
        result = media("gps", self.photo)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", message))
        # Phones can write GPS fields without a position.
        command = ["exiftool", "-q", "-overwrite_original", "-GPSVersionID=2 3 0 0", self.photo]
        subprocess.run(command, check=True)
        self.assertEqual(media("gps", self.photo).stderr, message)
        self.assertEqual(media(self.photo, "-g", "51.5,12.25", "--no-backup").returncode, 0)
        result = media("gps", self.photo)
        self.assertEqual(result.stderr, "")
        self.assertIn("51.5", result.stdout)

    def test_help_explains_every_command(self) -> None:
        overview = media("--help").stdout
        commands = overview.split("\ncommands:\n")[1].split("\n\n")[0].splitlines()
        explained = {
            usage.split()[1]: text.strip()
            for usage, text in zip(commands[::2], commands[1::2], strict=True)
        }
        self.assertEqual(
            list(explained),
            [
                *("inspect", "gps", "validate", "fix", "gpsset", "dateset", "tagadd"),
                *("tagremove", "metadatacopy", "remux", "hevc", "verify"),
            ],
        )
        for command, text in explained.items():
            with self.subTest(command=command):
                self.assertTrue(text.endswith("."))
                detailed = " ".join(media(command, "--help").stdout.split())
                self.assertIn(text, detailed)
                self.assertNotIn("DIRECTORY", detailed)
        for line in overview.splitlines():
            self.assertLessEqual(len(line), 80)

    def test_mistyped_commands_suggest_the_right_one(self) -> None:
        for arguments, hint in (
            (("inspct", self.photo), "Did you mean media inspect?"),
            (("hevcc",), "Did you mean media hevc?"),
            (("REMUX", self.directory), "Did you mean media remux?"),
            (("convert", self.photo), "Run media --help to see all commands."),
        ):
            with self.subTest(arguments=arguments):
                self.assertEqual(
                    self.error(*arguments),
                    f"Error: No command or file named {arguments[0]}. {hint}\n",
                )
        # Anything that can only be a file keeps its own error.
        for missing in ("missing.jpg", self.directory / "hevcc"):
            with self.subTest(missing=missing):
                self.assertIn("File not found: ", self.error(missing))

    def test_media_alone_points_to_the_help(self) -> None:
        result = media()
        self.assertEqual(result.returncode, 2)
        self.assertIn("media --help", result.stderr)


if __name__ == "__main__":
    unittest.main()
