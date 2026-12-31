"""Run the real command and tools, and check what a user reads."""

import shutil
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

    def test_failed_video_in_a_folder_is_named_once(self) -> None:
        broken = self.directory / "broken.mp4"
        broken.write_bytes(b"not a media file")
        result = media("hevc", self.directory)
        failure = next(line for line in result.stderr.splitlines() if line.startswith("Failed: "))
        self.assertEqual(failure.count(str(broken)), 1)


if __name__ == "__main__":
    unittest.main()
