import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

import media.core as CORE
import media.metadata as METADATA
import media.video_probe as VIDEO_PROBE


class RunTimeoutTests(unittest.TestCase):
    def test_timeout_kills_slow_command_and_reports_it(self) -> None:
        command = [sys.executable, "-c", "import time; time.sleep(30)"]
        started = time.monotonic()
        with self.assertRaisesRegex(CORE.MediaError, r"^Timed out after 0\.2s: .*sleep\(30\)"):
            CORE.run(command, timeout=0.2)
        self.assertLess(time.monotonic() - started, 10)

    def test_default_has_no_timeout(self) -> None:
        result = CORE.run([sys.executable, "-c", "print('ok')"])
        self.assertEqual(result.stdout, "ok\n")


class ReadOnlyToolTimeoutTests(unittest.TestCase):
    """Bounded metadata reads get a timeout; writes, scans, and encodes never do."""

    def completed(self, stdout: str) -> mock.Mock:
        return mock.Mock(stdout=stdout)

    def test_exiftool_json_read_uses_read_timeout(self) -> None:
        with (
            mock.patch.object(METADATA, "require_tool", return_value="exiftool"),
            mock.patch.object(METADATA, "run", return_value=self.completed("[{}]")) as run,
        ):
            METADATA.exif_json(Path("image.jpg"))
        self.assertEqual(run.call_args.kwargs.get("timeout"), CORE.TOOL_READ_TIMEOUT)

    def test_ffprobe_header_probe_uses_read_timeout(self) -> None:
        with (
            mock.patch.object(VIDEO_PROBE, "require_tool", return_value="ffprobe"),
            mock.patch.object(
                VIDEO_PROBE, "run", return_value=self.completed(json.dumps({}))
            ) as run,
        ):
            VIDEO_PROBE.probe(Path("video.mp4"))
        self.assertEqual(run.call_args.kwargs.get("timeout"), CORE.TOOL_READ_TIMEOUT)

    def test_bento4_atom_extraction_uses_read_timeout(self) -> None:
        box = mock.Mock(kind="udta")
        with (
            mock.patch.object(METADATA, "run") as run,
            mock.patch.object(METADATA, "file_hash", return_value="hash"),
        ):
            METADATA.extract_camera_atoms("mp4extract", Path("in.mp4"), [(0, box)], Path("work"))
        self.assertEqual(run.call_args.kwargs.get("timeout"), CORE.TOOL_READ_TIMEOUT)

    def test_bento4_restored_atom_extraction_uses_read_timeout(self) -> None:
        with (
            mock.patch.object(METADATA, "mp4_layout"),
            mock.patch.object(METADATA, "direct_boxes", return_value=[mock.Mock()]),
            mock.patch.object(METADATA, "run") as run,
            mock.patch.object(METADATA.filecmp, "cmp", return_value=True),
            mock.patch.object(METADATA, "file_hash", return_value="hash"),
        ):
            METADATA.verify_restored_camera_atoms(
                "mp4extract",
                Path("out.mp4"),
                {"udta": Path("source.udta")},
                {"udta": "hash"},
                Path("work"),
            )
        self.assertEqual(run.call_args.kwargs.get("timeout"), CORE.TOOL_READ_TIMEOUT)


if __name__ == "__main__":
    unittest.main()
