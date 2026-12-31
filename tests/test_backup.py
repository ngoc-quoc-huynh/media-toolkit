"""Edits and metadata copies keep the original in backup/ unless told otherwise."""

import contextlib
import errno
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from helpers import png

from media import cli, operations, short
from media.core import MediaError
from media.metadata import Overrides, current_tags, exif_json

TAG = Overrides(tagadd=["test"])


class BackupTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.backup = self.root / "backup"
        self.paths = [self.root / "a.png", self.root / "b.png"]
        for path in self.paths:
            path.write_bytes(self.original(path))
            os.utime(path, ns=(1_700_000_000_123_456_789, 1_700_000_000_123_456_789))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.stderr = self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def original(self, path: Path) -> bytes:
        return png([(b"PLTE", b"\xff\x00\x00"), (b"tEXt", b"Title\0" + path.name.encode())])

    def files(self) -> dict[str, bytes]:
        return {
            str(path.relative_to(self.root)): path.read_bytes()
            for path in self.root.rglob("*")
            if path.is_file()
        }


class KeptOriginalTests(BackupTestCase):
    """Real ExifTool edits."""

    def test_edit_keeps_the_original_and_later_edits_do_not_touch_it(self) -> None:
        path, backup = self.paths[0], self.backup / "a.png"
        self.assertEqual(cli.main([str(path), "-t", "first"]), 0)
        self.assertEqual(backup.read_bytes(), self.original(path))
        self.assertEqual(backup.stat().st_mtime_ns, 1_700_000_000_123_456_789)
        self.assertIn(f"Originals kept in: {self.backup}\n", self.stderr.getvalue())

        self.assertEqual(cli.main([str(path), "-t", "second"]), 0)
        self.assertEqual(current_tags(exif_json(path)), ["first", "second"])
        self.assertEqual(backup.read_bytes(), self.original(path))
        self.assertIn(f"Earlier backup left unchanged: {backup}\n", self.stderr.getvalue())
        self.assertEqual(self.stderr.getvalue().count("Originals kept in"), 1)
        self.assertEqual(set(self.files()), {"a.png", "b.png", "backup/a.png"})

    def test_folder_edit_keeps_every_original_and_skips_the_backup_folder(self) -> None:
        with mock.patch.object(short.Path, "cwd", return_value=self.root):
            for _ in range(2):
                self.assertEqual(cli.main(["-t", "test"]), 0)
        for path in self.paths:
            self.assertEqual((self.backup / path.name).read_bytes(), self.original(path))
            self.assertEqual(current_tags(exif_json(path)), ["test"])
        self.assertEqual(len(self.files()), 4)

    def test_metadata_copy_keeps_the_target_but_not_the_source(self) -> None:
        source, target = self.paths
        self.assertEqual(cli.main(["-c", str(source), str(target)]), 0)
        self.assertEqual(
            {name: data for name, data in self.files().items() if name.startswith("backup")},
            {"backup/b.png": self.original(target)},
        )
        self.assertNotEqual(target.stat().st_ino, (self.backup / "b.png").stat().st_ino)

    def test_metadata_copy_refuses_a_target_changed_while_it_is_backed_up(self) -> None:
        source, target = self.paths
        real_link = os.link

        def link(path: Path, output: Path, **options: object) -> None:
            path.write_bytes(b"changed meanwhile")
            real_link(path, output, **options)

        with (
            mock.patch.object(operations.os, "link", side_effect=link),
            self.assertRaisesRegex(MediaError, "changed before publication"),
        ):
            operations.metadata_copy(source, target)
        self.assertEqual(
            self.files(), {"a.png": self.original(source), "b.png": b"changed meanwhile"}
        )

    def test_metadata_copy_preserves_a_replacement_saved_after_linking(self) -> None:
        source, target = self.paths
        real_link = os.link

        def link(path: Path, output: Path, **options: object) -> None:
            real_link(path, output, **options)
            replacement = self.root / "new.png"
            replacement.write_bytes(b"new save")
            replacement.replace(path)

        with (
            mock.patch.object(os, "link", side_effect=link),
            self.assertRaisesRegex(MediaError, "changed before publication"),
        ):
            operations.metadata_copy(source, target)
        self.assertEqual(target.read_bytes(), b"new save")
        self.assertEqual((self.backup / target.name).read_bytes(), self.original(target))

    def test_backups_can_be_switched_off(self) -> None:
        path, other = map(str, self.paths)
        for arguments in (
            [path, "-t", "test", "--no-backup"],
            ["-c", path, other, "--no-backup"],
            ["tagadd", path, "more", "--no-backup"],
            ["tagremove", path, "more", "--no-backup"],
            ["gpsset", path, "10.5,20.25", "--no-backup"],
            ["dateset", path, "2024-05-06", "--no-backup"],
            ["metadatacopy", path, other, "--no-backup"],
        ):
            with self.subTest(arguments=arguments):
                self.assertEqual(cli.main(arguments), 0)
                self.assertFalse(self.backup.exists())
        with mock.patch.object(short.Path, "cwd", return_value=self.root):
            self.assertEqual(cli.main(["-t", "folder", "--no-backup"]), 0)
        self.assertFalse(self.backup.exists())


class BackupSafetyTests(BackupTestCase):
    """Failures around publication; the edit itself is simulated."""

    def setUp(self) -> None:
        super().setUp()
        self.originals = self.files()

        def edit(path: Path, *_: object, **__: object) -> bool:
            path.write_bytes(b"edited")
            return True

        self.enterContext(mock.patch.object(operations, "apply_overrides", side_effect=edit))
        self.enterContext(mock.patch.object(operations, "compare_metadata", return_value=[]))

    def assert_refused(self, message: str, expected: dict[str, bytes] | None = None) -> None:
        with self.assertRaisesRegex(MediaError, message):
            operations.edit_directory(self.root, TAG)
        self.assertEqual(self.files(), self.originals if expected is None else expected)
        self.assertNotIn("kept in", self.stderr.getvalue())

    def fail_link(self, number: int, error: BaseException) -> None:
        real_link, links = os.link, []

        def link(source: Path, target: Path, **options: object) -> None:
            links.append(target)
            if len(links) == number:
                raise error
            real_link(source, target, **options)

        self.enterContext(mock.patch.object(operations.os, "link", side_effect=link))

    def test_failed_publication_removes_new_backups(self) -> None:
        # Links 1 and 2 keep the originals, link 3 publishes the first edit.
        self.fail_link(4, OSError("simulated failure"))
        self.assert_refused("Edit publication failed")
        self.assertFalse(self.backup.exists())

    def test_interrupted_publication_removes_new_backups(self) -> None:
        self.fail_link(4, KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            operations.edit_directory(self.root, TAG)
        self.assertEqual(self.files(), self.originals)
        self.assertFalse(self.backup.exists())

    def test_failure_leaves_existing_backups_alone(self) -> None:
        self.backup.mkdir()
        (self.backup / "a.png").write_bytes(b"first original")
        self.fail_link(3, OSError("simulated failure"))
        self.assert_refused(
            "Edit publication failed", {**self.originals, "backup/a.png": b"first original"}
        )

    def test_backup_stays_when_the_original_cannot_be_restored(self) -> None:
        real_publish = operations.publish_edits

        def publish(prepared: list[operations.PreparedEdit]) -> None:
            real_publish(prepared[:1])
            raise MediaError("simulated failed rollback")

        with (
            mock.patch.object(operations, "publish_edits", side_effect=publish),
            self.assertRaisesRegex(MediaError, "failed rollback"),
        ):
            operations.edit_directory(self.root, TAG)
        self.assertEqual(
            self.files(),
            {
                "a.png": b"edited",
                "b.png": self.originals["b.png"],
                "backup/a.png": self.originals["a.png"],
            },
        )

    def test_edits_need_hard_links_even_without_backups(self) -> None:
        with mock.patch.object(os, "link", side_effect=OSError(errno.ENOTSUP, "unsupported")):
            self.assert_refused("Could not keep a backup.*drive")
            with self.assertRaisesRegex(MediaError, "hard-link support is required"):
                operations.edit_directory(self.root, TAG, backup=False)
        self.assertEqual(self.files(), self.originals)
        self.assertFalse(self.backup.exists())

    def test_file_changed_before_its_backup_is_refused(self) -> None:
        real_prepare = operations.prepare_edit

        def prepare(path: Path, overrides: Overrides) -> operations.PreparedEdit:
            item = real_prepare(path, overrides)
            path.write_bytes(b"changed meanwhile")
            return item

        with mock.patch.object(operations, "prepare_edit", side_effect=prepare):
            self.assert_refused(
                "changed before publication",
                {"a.png": b"changed meanwhile", "b.png": b"changed meanwhile"},
            )

    def test_unusable_backup_locations_are_refused(self) -> None:
        with tempfile.TemporaryDirectory() as outside:
            for name, create, message in (
                ("linked folder", lambda: self.backup.symlink_to(outside), "symbolic-link backup"),
                ("file", lambda: self.backup.write_bytes(b"data"), "not a directory"),
            ):
                with self.subTest(name=name):
                    create()
                    self.originals = self.files()
                    self.assert_refused(message)
                    self.assertEqual(os.listdir(outside), [])
                    self.backup.unlink()
            self.originals = self.files()
            self.backup.mkdir()
            for name, create in (
                ("linked backup", lambda path: path.symlink_to(self.paths[0])),
                ("folder instead of a backup", lambda path: path.mkdir()),
            ):
                with self.subTest(name=name):
                    create(self.backup / "b.png")
                    self.assert_refused("not a regular file", self.files())
                    self.assertEqual(self.paths[0].read_bytes(), self.originals["a.png"])
                    self.assertEqual(os.listdir(self.backup), ["b.png"])
                    path = self.backup / "b.png"
                    path.rmdir() if path.is_dir() and not path.is_symlink() else path.unlink()


if __name__ == "__main__":
    unittest.main()
