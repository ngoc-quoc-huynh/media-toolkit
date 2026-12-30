"""One ExifTool process may read many files, with the same results as one process per file."""

import contextlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import png

from media import core, metadata, operations

IMAGE = png([(b"PLTE", b"\xff\x00\x00")])


class MetadataBatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def write(self, *names: str, data: bytes = IMAGE) -> list[Path]:
        paths = [self.root / name for name in names]
        for path in paths:
            path.write_bytes(data)
        return paths

    @contextlib.contextmanager
    def counted_processes(self):
        with mock.patch.object(core.subprocess, "run", side_effect=subprocess.run) as run:
            yield run

    def validate(self) -> str:
        with contextlib.redirect_stdout(io.StringIO()) as output:
            operations.validate_archive(self.root, move_failed=False)
        return output.getvalue()

    def test_one_process_reads_several_files(self) -> None:
        paths = self.write("a.png", "b.png", "c.png")
        core.run(["exiftool", "-q", "-overwrite_original", "-GPSLatitude=1", str(paths[1])])
        expected = {path: metadata.exif_json(path) for path in paths}
        with self.counted_processes() as run:
            self.assertEqual(metadata.exif_json_many(paths), expected)
        self.assertEqual(run.call_count, 1)

    def test_folder_validation_starts_one_process(self) -> None:
        self.write("a.png", "b.png", "c.png")
        with self.counted_processes() as run:
            self.assertEqual(self.validate().count("missing GPS coordinates"), 3)
        self.assertEqual(run.call_count, 1)

    def test_problem_files_are_reported_like_single_reads(self) -> None:
        self.write("a.png", "line\nbreak.png", "-dash.png", "wrong.jpg", "ünïcode %d.png")
        self.write("empty.png", data=b"")
        self.write("unknown.png", data=b"not an image")
        batched = self.validate()
        with mock.patch.object(operations, "exif_json_many", return_value={}):
            self.assertEqual(batched, self.validate())
        self.assertIn("expected .png, found .jpg", batched)
        self.assertIn("Scanned: 7 file(s)", batched)

    def test_failed_batches_leave_files_to_single_reads(self) -> None:
        paths = self.write("a.png", "b.png")
        for name, result in (
            ("timeout", core.MediaError("Timed out")),
            ("exit status", mock.Mock(returncode=1, stdout='[{"SourceFile": "a"}]')),
            ("invalid JSON", mock.Mock(returncode=0, stdout="[{")),
            ("foreign file", mock.Mock(returncode=0, stdout='[{"SourceFile": "other"}]')),
        ):
            with (
                self.subTest(name=name),
                mock.patch.object(metadata, "run", side_effect=[result] * 3) as run,
            ):
                self.assertEqual(metadata.exif_json_many(paths), {})
                self.assertEqual(run.call_args.kwargs["timeout"], core.TOOL_READ_TIMEOUT)

    def test_file_changed_after_a_batch_read_is_not_renamed(self) -> None:
        paths = self.write("a.jpg", "b.jpg")
        real_read = operations.exif_json_many

        def read_then_change(*arguments):
            values = real_read(*arguments)
            paths[1].write_bytes(IMAGE + b"changed")
            return values

        with (
            mock.patch.object(operations, "exif_json_many", side_effect=read_then_change),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(core.MediaError, "changed"),
        ):
            operations.fix_extensions(self.root)
        self.assertEqual(sorted(self.root.iterdir()), paths)


if __name__ == "__main__":
    unittest.main()
