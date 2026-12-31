import subprocess
import tempfile
import unittest
from pathlib import Path

from helpers import ffmpeg, make_heic, media


def details(output: str) -> dict[str, str]:
    """The `Name: value` lines before the first empty line."""
    return dict(line.split(": ", 1) for line in output.split("\n\n")[0].splitlines())


class InspectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def inspect(self, *arguments: str | Path) -> str:
        result = media(*arguments)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        return result.stdout

    def test_edited_photo_shows_its_real_rotation_and_every_edited_detail(self) -> None:
        photo = self.directory / "photo.jpg"
        ffmpeg("testsrc=s=64x48", "-frames:v", "1", photo)
        edit = ("-r", "-90", "-g", "-51.5,12.25", "-d", "2026-08-19 14:05", "-t", "a", "-t", "b")
        self.assertEqual(media(photo, *edit, "--no-backup").returncode, 0)

        output = self.inspect(photo)
        shown = details(output)
        self.assertRegex(shown.pop("Size"), r"^\d+\.\d\d KiB$")
        self.assertEqual(
            shown,
            {
                "File": str(photo),
                "Type": "JPEG photo",
                "Dimensions": "48 x 64",
                "Rotation": "-90 (clockwise)",
                "Date": "2026-08-19 14:05:00",
                "GPS": "-51.5, 12.25",
                "Tags": "a, b",
            },
        )
        # A still photo has no duration, bitrate or frame rate.
        everything = self.inspect("inspect", photo, "--all")
        for text in (output, everything):
            self.assertNotRegex(text, r"Duration|Bitrate|fps=|rotation=0")
        self.assertTrue(everything.startswith(output))
        self.assertIn("pix_fmt=", everything)
        self.assertIn("[IFD0]", everything)

    def test_heic_rotation_comes_from_its_container(self) -> None:
        photo = self.directory / "photo.heic"
        make_heic(photo, 64, 48)
        shown = details(self.inspect(photo))
        self.assertEqual((shown["Dimensions"], shown["Rotation"]), ("64 x 48", "none"))
        self.assertEqual(media(photo, "-r", "90", "--no-backup").returncode, 0)
        shown = details(self.inspect(photo))
        self.assertEqual(
            (shown["Type"], shown["Dimensions"], shown["Rotation"]),
            ("HEIC photo", "48 x 64", "90 (counterclockwise)"),
        )

    def test_mirrored_photo_is_not_shown_as_a_plain_rotation(self) -> None:
        photo = self.directory / "photo.jpg"
        ffmpeg("testsrc=s=64x48", "-frames:v", "1", photo)
        command = ["exiftool", "-q", "-overwrite_original", "-n", "-IFD0:Orientation=5", photo]
        subprocess.run(command, check=True)
        shown = details(self.inspect(photo))
        self.assertEqual((shown["Dimensions"], shown["Rotation"]), ("48 x 64", "mirrored"))

    def test_missing_details_are_named_as_missing(self) -> None:
        photo = self.directory / "photo.png"
        ffmpeg("testsrc=s=64x48", "-frames:v", "1", photo)
        shown = details(self.inspect(photo))
        self.assertEqual(
            [shown[name] for name in ("Rotation", "Date", "GPS", "Tags")], ["none"] * 4
        )

    def test_video_shows_plain_details_and_keeps_technical_ones_for_all(self) -> None:
        video = self.directory / "video.mp4"
        sound = ("-f", "lavfi", "-i", "sine=d=2", "-c:v", "libx264", "-c:a", "aac")
        ffmpeg("testsrc=s=64x48:r=30000/1001:d=2", *sound, "-pix_fmt", "yuv420p", video)
        output = self.inspect(video)
        shown = details(output)
        self.assertRegex(shown.pop("Size"), r"^\d+\.\d\d KiB$")
        self.assertEqual(
            shown,
            {
                "File": str(video),
                "Type": "MP4 video",
                "Duration": "00:00:02",
                "Dimensions": "64 x 48",
                "Frame rate": "29.97 fps",
                "Video codec": "h264",
                "Audio codec": "aac",
                "Rotation": "none",
                "Faststart": "no",
                "Date": "none",
                "GPS": "none",
                "Tags": "none",
            },
        )
        everything = self.inspect("inspect", video, "--all")
        self.assertTrue(everything.startswith(output))
        for technical in ("Boxes: ", "Fragmented: no", "Bitrate: ", "Stream: ", "[Track1]"):
            self.assertNotIn(technical, output)
            self.assertIn(technical, everything)

    def test_rotated_video_uses_the_same_rotation_words(self) -> None:
        video = self.directory / "video.mp4"
        ffmpeg("testsrc=s=64x48:d=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", video)
        self.assertEqual(media("remux", video, "-r", "-90").returncode, 0)
        shown = details(self.inspect(self.directory / "remux" / "video.mp4"))
        self.assertEqual(
            (shown["Dimensions"], shown["Rotation"], shown["Faststart"]),
            ("48 x 64", "-90 (clockwise)", "yes"),
        )


if __name__ == "__main__":
    unittest.main()
