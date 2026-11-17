"""Fault injection for batch publication: every interrupted batch ends all-old or all-new."""

import contextlib
import errno
import io
import os
import re
import sys
import tempfile
import unittest
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest import mock

import media.metadata as METADATA
import media.operations as operations
from media import cli
from media.core import MediaError

# Filesystem operations the publication paths use to create, replace, and remove files.
# Path.unlink delegates to os.unlink, so wrapping os.unlink covers both.
FAULT_TARGETS: tuple[tuple[object, str], ...] = (
    (operations.os, "link"),
    (operations.os, "replace"),
    (operations.os, "unlink"),
    (operations.tempfile, "mkstemp"),
)


@contextlib.contextmanager
def recorded_temporaries() -> Iterator[list[Path]]:
    """Record the paths `operations.temporary_output` creates, such as publication backups."""
    created: list[Path] = []
    real = operations.temporary_output

    def record(output: Path) -> Path:
        created.append(real(output))
        return created[-1]

    with mock.patch.object(operations, "temporary_output", side_effect=record):
        yield created


def failing(
    name: str,
    error: BaseException,
    when: Callable[[Path, Path], bool],
    *,
    after: bool = False,
) -> contextlib.AbstractContextManager[mock.MagicMock]:
    """Patch `operations.os.<name>` (link or replace) to raise `error` when `when(source, target)`.

    With `after`, the real operation completes first, as when an interrupt lands right after it.
    """
    real = getattr(os, name)

    def operation(source: object, target: object, **kwargs: object) -> None:
        hit = when(Path(str(source)), Path(str(target)))
        if hit and not after:
            raise error
        real(source, target, **kwargs)
        if hit:
            raise error

    return mock.patch.object(operations.os, name, side_effect=operation)


class FaultInjector:
    """Count filesystem operations; optionally raise once, before or after operation `fail_at`."""

    def __init__(
        self,
        fail_at: int | None = None,
        *,
        after: bool = False,
        error: Callable[[], BaseException] = KeyboardInterrupt,
    ) -> None:
        self.fail_at = fail_at
        self.after = after
        self.error = error
        self.calls: list[str] = []
        self.fired = False

    def wrap(self, name: str, real: Callable[..., object]) -> Callable[..., object]:
        def operation(*args: object, **kwargs: object) -> object:
            index = len(self.calls)
            self.calls.append(name)
            armed = not self.fired and index == self.fail_at
            if armed and not self.after:
                self.fired = True
                raise self.error()
            try:
                return real(*args, **kwargs)
            finally:
                # Fire even when the real operation raised (e.g. unlink(missing_ok=True)).
                if armed:
                    self.fired = True
                    raise self.error()

        return operation

    def __enter__(self) -> FaultInjector:
        self.patches = [
            mock.patch.object(owner, name, self.wrap(name, getattr(owner, name)))
            for owner, name in FAULT_TARGETS
        ]
        for patch in self.patches:
            patch.start()
        return self

    def __exit__(self, *_: object) -> None:
        for patch in reversed(self.patches):
            patch.stop()


def snapshot(directory: Path) -> dict[str, bytes]:
    """Visible files only; publication temporaries and backups are dot-files."""
    return {
        path.relative_to(directory).as_posix(): path.read_bytes()
        for path in sorted(directory.rglob("*"))
        if path.is_file() and not path.name.startswith(".")
    }


def hidden_files(directory: Path) -> set[str]:
    return {
        path.relative_to(directory).as_posix()
        for path in directory.rglob(".*")
        if path.is_file() or path.is_symlink()
    }


class BatchFaultCase(unittest.TestCase):
    """Subclasses build a batch in `self.directory` and publish it with `publish()`."""

    maxDiff = None

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def fresh_directory(self, name: str) -> Path:
        directory = self.root / name
        directory.mkdir()
        return directory

    def build(self, directory: Path) -> None:
        raise NotImplementedError

    def publish(self, directory: Path) -> None:
        raise NotImplementedError

    def caller_owned(self) -> set[str]:
        """Hidden files the caller, not the publication function, must remove."""
        return set()

    def expected_states(self) -> tuple[dict[str, bytes], dict[str, bytes], int]:
        before = self.fresh_directory("before")
        self.build(before)
        after = self.fresh_directory("after")
        self.build(after)
        with FaultInjector() as recorder:
            self.publish(after)
        self.assertEqual(hidden_files(after), set(), "successful publication left hidden files")
        return snapshot(before), snapshot(after), len(recorder.calls)

    def assert_interrupt_leaves_old_or_new(self) -> None:
        """Interrupt once before and once after every operation.

        Visible files must be all-old or all-new, and no hidden file with content may be
        left behind except caller-owned temporaries. An empty placeholder may remain when the
        interrupt lands inside mkstemp itself: its name is not known yet, so nothing can
        remove it, and it holds no data.
        """
        old, new, operation_count = self.expected_states()
        self.assertGreater(operation_count, 0)
        unsafe: list[str] = []
        leaked: list[str] = []
        for fail_at in range(operation_count):
            for after in (False, True):
                directory = self.fresh_directory(f"run-{fail_at}-{int(after)}")
                self.build(directory)
                owned = self.caller_owned()
                injector = FaultInjector(fail_at, after=after)
                with self.subTest(fail_at=fail_at, after=after):
                    with self.assertRaises(KeyboardInterrupt), injector:
                        self.publish(directory)
                    self.assertTrue(injector.fired)
                point = f"{'after' if after else 'before'} {injector.calls[fail_at]} #{fail_at}"
                if snapshot(directory) not in (old, new):
                    unsafe.append(point)
                left = sorted(
                    name
                    for name in hidden_files(directory) - owned
                    if (directory / name).stat().st_size
                )
                if left:
                    leaked.append(f"{point}: {left}")
        self.assertEqual(unsafe, [], "interrupt left a mixed or lost visible state")
        self.assertEqual(leaked, [], "interrupt left hidden files with content")


class TransformBatchFaultTests(BatchFaultCase):
    """Two new outputs and one forced replacement, published with `publish_transforms`."""

    names = ("new-a", "forced", "new-b")

    def build(self, directory: Path) -> None:
        self.prepared: list[operations.PreparedTransform] = []
        for name in self.names:
            source = directory / f"{name}-source.mp4"
            source.write_bytes(f"{name} source".encode())
            output = directory / f"{name}.mp4"
            if name == "forced":
                output.write_bytes(b"forced old output")
            target = operations.OutputTarget(
                output, operations.file_identity(output) if output.exists() else None
            )
            temporary = operations.temporary_output(output)
            temporary.write_bytes(f"{name} new output".encode())
            self.prepared.append(
                operations.PreparedTransform(
                    source, operations.file_identity(source), target, temporary, 1, 1
                )
            )

    def publish(self, directory: Path) -> None:
        operations.publish_transforms(self.prepared)

    def caller_owned(self) -> set[str]:
        return {item.temporary.name for item in self.prepared}

    def test_interrupt_at_each_step_leaves_old_or_new_batch(self) -> None:
        self.assert_interrupt_leaves_old_or_new()

    @staticmethod
    def restoring(item: operations.PreparedTransform) -> Callable[[Path, Path], bool]:
        """Match the rollback's replace of `item`'s output, not its publication."""
        return lambda source, target: target == item.target.path and source != item.temporary

    def test_failed_rollback_is_reported_and_keeps_the_backup(self) -> None:
        directory = self.fresh_directory("rollback")
        self.build(directory)
        forced, last = self.prepared[1], self.prepared[2]
        with (
            recorded_temporaries() as backups,
            failing("link", OSError("link failed"), lambda _, target: target == last.target.path),
            failing("replace", OSError("restore failed"), self.restoring(forced)),
            self.assertRaises(MediaError) as raised,
        ):
            operations.publish_transforms(self.prepared)
        [backup] = backups
        self.assertEqual(
            str(raised.exception),
            "Transform publication failed: Could not publish new output; hard-link support is "
            f"required: {last.target.path}: link failed\n"
            "Rollback also failed; retained backups:\n  - restore failed\n"
            f"Backups: {backup}",
        )
        self.assertEqual(backup.read_bytes(), b"forced old output")
        # The first new output was rolled back; the forced output holds the new bytes.
        self.assertFalse(self.prepared[0].target.path.exists())
        self.assertEqual(forced.target.path.read_bytes(), b"forced new output")

    def test_interrupted_rollback_restores_the_rest_and_reports_the_backup(self) -> None:
        directory = self.fresh_directory("interrupted-rollback")
        self.build(directory)
        forced, last = self.prepared[1], self.prepared[2]
        with (
            recorded_temporaries() as backups,
            failing("link", OSError("link failed"), lambda _, target: target == last.target.path),
            failing("replace", KeyboardInterrupt(), self.restoring(forced)),
            self.assertRaises(MediaError) as raised,
        ):
            operations.publish_transforms(self.prepared)
        [backup] = backups
        self.assertEqual(
            str(raised.exception),
            "Transform publication failed: Could not publish new output; hard-link support is "
            f"required: {last.target.path}: link failed\n"
            f"Rollback also failed; retained backups:\n  - {forced.target.path}: rollback "
            f"interrupted\nBackups: {backup}",
        )
        self.assertEqual(backup.read_bytes(), b"forced old output")
        # Rollback continued past the interrupt and removed the first new output.
        self.assertFalse(self.prepared[0].target.path.exists())

    def test_interrupt_after_a_completed_restore_reports_only_what_is_left(self) -> None:
        directory = self.fresh_directory("restored-then-interrupted")
        self.build(directory)
        first, forced, last = self.prepared
        real_unlink = os.unlink

        def unlink(path: object, *args: object, **kwargs: object) -> None:
            if Path(str(path)) == first.target.path:
                raise OSError("unlink failed")
            real_unlink(path, *args, **kwargs)

        with (
            recorded_temporaries() as backups,
            failing("link", OSError("link failed"), lambda _, target: target == last.target.path),
            failing("replace", KeyboardInterrupt(), self.restoring(forced), after=True),
            mock.patch.object(operations.os, "unlink", side_effect=unlink),
            self.assertRaises(MediaError) as raised,
        ):
            operations.publish_transforms(self.prepared)
        # The forced output was restored before the interrupt, so it and its backup are not listed.
        self.assertEqual(
            str(raised.exception),
            "Transform publication failed: Could not publish new output; hard-link support is "
            f"required: {last.target.path}: link failed\n"
            "Rollback also failed; retained backups:\n  - unlink failed",
        )
        self.assertEqual(forced.target.path.read_bytes(), b"forced old output")
        self.assertFalse(backups[0].exists())

    def test_interrupt_with_failed_rollback_is_reported_as_interrupted(self) -> None:
        directory = self.fresh_directory("interrupt-failed-rollback")
        self.build(directory)
        forced, last = self.prepared[1], self.prepared[2]
        with (
            recorded_temporaries() as backups,
            failing("link", KeyboardInterrupt(), lambda _, target: target == last.target.path),
            failing("replace", OSError("restore failed"), self.restoring(forced)),
            self.assertRaises(MediaError) as raised,
        ):
            operations.publish_transforms(self.prepared)
        self.assertEqual(
            str(raised.exception),
            "Transform publication failed: interrupted\n"
            "Rollback also failed; retained backups:\n  - restore failed\n"
            f"Backups: {backups[0]}",
        )
        self.assertIsInstance(raised.exception.__cause__, KeyboardInterrupt)

    def test_output_appearing_mid_batch_rolls_back_and_keeps_the_intruder(self) -> None:
        directory = self.fresh_directory("race")
        self.build(directory)
        before = snapshot(directory)
        intruder = self.prepared[2].target.path
        real_link = os.link

        def racing_link(source: object, target: object, **kwargs: object) -> None:
            if Path(str(target)) == intruder:
                intruder.write_bytes(b"intruder")
            real_link(source, target, **kwargs)

        with (
            mock.patch.object(operations.os, "link", side_effect=racing_link),
            self.assertRaisesRegex(MediaError, "appeared before publication"),
        ):
            operations.publish_transforms(self.prepared)
        self.assertEqual(snapshot(directory), before | {intruder.name: b"intruder"})


class EditBatchFaultTests(BatchFaultCase):
    """Three in-place edits published with `publish_edits`."""

    names = ("first.jpg", "second.jpg", "third.jpg")

    def build(self, directory: Path) -> None:
        self.prepared: list[operations.PreparedEdit] = []
        for name in self.names:
            path = directory / name
            path.write_bytes(f"{name} old".encode())
            temporary = operations.temporary_output(path)
            temporary.write_bytes(f"{name} new".encode())
            self.prepared.append(
                operations.PreparedEdit(path, temporary, operations.file_identity(path))
            )

    def publish(self, directory: Path) -> None:
        operations.publish_edits(self.prepared)

    def test_interrupt_at_each_step_leaves_old_or_new_batch(self) -> None:
        self.assert_interrupt_leaves_old_or_new()

    def test_file_swapped_before_backup_is_kept_and_batch_rolls_back(self) -> None:
        directory = self.fresh_directory("swap")
        self.build(directory)
        target = self.prepared[1].path
        real_replace = os.replace
        swapped = False

        def swap_before_backup(source: str | Path, destination: str | Path) -> None:
            nonlocal swapped
            if Path(source) == target and not swapped:
                # Another process atomically replaces the file after the identity check.
                swapped = True
                replacement = directory / "replacement"
                replacement.write_bytes(b"swapped in by another process")
                real_replace(replacement, target)
            real_replace(source, destination)

        with (
            mock.patch.object(operations.os, "replace", side_effect=swap_before_backup),
            self.assertRaisesRegex(MediaError, f"File changed before publication: {target}"),
        ):
            operations.publish_edits(self.prepared)
        self.assertTrue(swapped)
        self.assertEqual(
            snapshot(directory),
            {
                "first.jpg": b"first.jpg old",
                "second.jpg": b"swapped in by another process",
                "third.jpg": b"third.jpg old",
            },
        )
        self.assertEqual(hidden_files(directory), set())

    def test_file_created_after_backup_is_kept_and_original_reported(self) -> None:
        directory = self.fresh_directory("intrusion")
        self.build(directory)
        target = self.prepared[1].path
        real_replace = os.replace

        def create_after_backup(source: str | Path, destination: str | Path) -> None:
            real_replace(source, destination)
            if Path(source) == target:
                # Another process creates a file at the now-empty path.
                target.write_bytes(b"created by another process")

        with (
            mock.patch.object(operations.os, "replace", side_effect=create_after_backup),
            self.assertRaises(MediaError) as raised,
        ):
            operations.publish_edits(self.prepared)
        message = str(raised.exception)
        self.assertIn(f"File changed before publication: {target}", message)
        backup = Path(re.search(r"original kept at (.+)\)", message)[1])
        self.assertEqual(backup.read_bytes(), b"second.jpg old")
        self.assertEqual(
            snapshot(directory),
            {
                "first.jpg": b"first.jpg old",
                "second.jpg": b"created by another process",
                "third.jpg": b"third.jpg old",
            },
        )

    def test_missing_hard_link_support_rolls_back_and_explains(self) -> None:
        directory = self.fresh_directory("no-links")
        self.build(directory)
        before = snapshot(directory)
        unsupported = OSError(errno.EPERM, os.strerror(errno.EPERM))
        with (
            mock.patch.object(operations.os, "link", side_effect=unsupported),
            self.assertRaisesRegex(MediaError, "hard-link support is required"),
        ):
            operations.publish_edits(self.prepared)
        self.assertEqual(snapshot(directory), before)
        self.assertEqual(hidden_files(directory), set())

    def test_second_interrupt_during_rollback_restores_the_rest_and_reports(self) -> None:
        directory = self.fresh_directory("double-interrupt")
        self.build(directory)
        second, third = self.prepared[1].path, self.prepared[2].path
        real_replace = os.replace
        rolling_back = False

        def interrupting_replace(source: str | Path, destination: str | Path) -> None:
            nonlocal rolling_back
            if rolling_back and Path(destination) == second:
                raise KeyboardInterrupt
            real_replace(source, destination)
            if Path(source) == third:
                rolling_back = True
                raise KeyboardInterrupt

        with (
            mock.patch.object(operations.os, "replace", side_effect=interrupting_replace),
            self.assertRaises(MediaError) as raised,
        ):
            operations.publish_edits(self.prepared)
        message = str(raised.exception)
        self.assertIn(f"{second}: rollback interrupted (original kept at ", message)
        backup = Path(re.search(r"original kept at (.+)\)", message)[1])
        self.assertEqual(backup.read_bytes(), b"second.jpg old")
        # The second edit stays published; its original is kept in the reported backup.
        self.assertEqual(
            snapshot(directory),
            {
                "first.jpg": b"first.jpg old",
                "second.jpg": b"second.jpg new",
                "third.jpg": b"third.jpg old",
            },
        )


class ExtensionFixFaultTests(BatchFaultCase):
    """Three renames published with `publish_renames` (as `media fix` does)."""

    def build(self, directory: Path) -> None:
        self.items: list[operations.PreparedRename] = []
        for stem in ("a", "b", "c"):
            source = directory / f"{stem}.jpg"
            source.write_bytes(f"{stem} png bytes".encode())
            self.items.append(
                operations.PreparedRename(
                    source, source.with_suffix(".png"), operations.file_identity(source)
                )
            )

    def publish(self, directory: Path) -> None:
        operations.publish_renames(self.items, operation="extension fix")

    def test_interrupt_at_each_step_leaves_old_or_new_batch(self) -> None:
        self.assert_interrupt_leaves_old_or_new()

    def test_destination_appearing_before_link_keeps_it_and_rolls_back(self) -> None:
        directory = self.fresh_directory("race")
        self.build(directory)
        intruder = self.items[1].output
        real_link = os.link

        def racing_link(source: object, destination: object, **kwargs: object) -> None:
            if Path(str(destination)) == intruder:
                intruder.write_bytes(b"intruder")
            real_link(source, destination, **kwargs)

        with (
            mock.patch.object(operations.os, "link", side_effect=racing_link),
            self.assertRaisesRegex(MediaError, "Could not create destination"),
        ):
            self.publish(directory)
        self.assertEqual(
            snapshot(directory),
            {
                "a.jpg": b"a png bytes",
                "b.jpg": b"b png bytes",
                "b.png": b"intruder",
                "c.jpg": b"c png bytes",
            },
        )

    def test_second_interrupt_during_rollback_rolls_back_the_rest_and_reports(self) -> None:
        directory = self.fresh_directory("double-interrupt")
        self.build(directory)
        real_unlink = os.unlink
        interrupts = {"b.jpg", "b.png"}  # forward unlink of b's source, then its rollback

        def interrupting_unlink(path: object, *args: object, **kwargs: object) -> None:
            name = Path(str(path)).name
            if name in interrupts:
                interrupts.remove(name)
                raise KeyboardInterrupt
            real_unlink(path, *args, **kwargs)

        with (
            mock.patch.object(os, "unlink", side_effect=interrupting_unlink),
            self.assertRaisesRegex(
                MediaError,
                r"(?s)^Extension fix failed: interrupted\n.*b\.png: rollback interrupted$",
            ),
        ):
            self.publish(directory)
        self.assertEqual(interrupts, set())
        self.assertEqual(
            snapshot(directory),
            {
                "a.jpg": b"a png bytes",
                "b.jpg": b"b png bytes",
                "b.png": b"b png bytes",
                "c.jpg": b"c png bytes",
            },
        )


class FailedFileMoveFaultTests(BatchFaultCase):
    """Three failed-file moves into `failed/` (as `media validate` does)."""

    def build(self, directory: Path) -> None:
        self.files = []
        for stem in ("a", "b", "c"):
            path = directory / f"{stem}.jpg"
            path.write_bytes(f"{stem} bytes".encode())
            self.files.append(path)
        self.identities = {path: operations.file_identity(path) for path in self.files}

    def publish(self, directory: Path) -> None:
        operations.move_failed_files(self.files, self.identities)

    def test_interrupt_at_each_step_leaves_old_or_new_batch(self) -> None:
        self.assert_interrupt_leaves_old_or_new()


class PublicationRefusalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def prepared_edits(self) -> list[operations.PreparedEdit]:
        prepared = []
        for name in ("first.jpg", "second.jpg"):
            path = self.directory / name
            path.write_bytes(f"{name} old".encode())
            temporary = operations.temporary_output(path)
            temporary.write_bytes(f"{name} new".encode())
            prepared.append(
                operations.PreparedEdit(path, temporary, operations.file_identity(path))
            )
        return prepared

    def test_file_changed_after_preparation_is_not_published(self) -> None:
        prepared = self.prepared_edits()
        second = prepared[1].path
        second.write_bytes(b"edited elsewhere")
        with (
            mock.patch.object(operations.os, "replace", wraps=os.replace) as replace,
            self.assertRaisesRegex(MediaError, f"File changed before publication: {second}"),
        ):
            operations.publish_edits(prepared)
        # The changed file is refused before it is moved, not moved and then restored.
        self.assertNotIn(second, [Path(call.args[0]) for call in replace.call_args_list])
        self.assertEqual(
            snapshot(self.directory),
            {
                "first.jpg": b"first.jpg old",
                "second.jpg": b"edited elsewhere",
            },
        )
        self.assertEqual(hidden_files(self.directory), set())

    def test_failed_rollback_is_reported_and_keeps_the_backup(self) -> None:
        prepared = self.prepared_edits()
        first, second = (item.path for item in prepared)
        with (
            recorded_temporaries() as backups,
            failing(
                "link", OSError("publish failed"), lambda source, _: source == prepared[1].temporary
            ),
            failing("replace", OSError("restore failed"), lambda _, target: target == first),
            self.assertRaises(MediaError) as raised,
        ):
            operations.publish_edits(prepared)
        # The original survives in the retained backup, which the error names.
        first_backup, second_backup = backups
        self.assertEqual(first_backup.read_bytes(), b"first.jpg old")
        self.assertFalse(second_backup.exists())
        self.assertEqual(
            str(raised.exception),
            "Edit publication failed: publish failed\nRollback also failed:\n"
            f"  - {first}: restore failed (original kept at {first_backup})",
        )
        self.assertEqual(second.read_bytes(), b"second.jpg old")

    def test_touched_placeholder_never_replaces_the_original(self) -> None:
        prepared = self.prepared_edits()
        first = prepared[0].path
        real_replace = os.replace

        def touch_placeholder_then_interrupt(source: str | Path, destination: str | Path) -> None:
            if Path(source) == first:
                # A sync tool or network filesystem changes the placeholder's timestamps.
                os.utime(destination, ns=(1, 1))
                raise KeyboardInterrupt
            real_replace(source, destination)

        with (
            mock.patch.object(
                operations.os, "replace", side_effect=touch_placeholder_then_interrupt
            ),
            self.assertRaises(KeyboardInterrupt),
        ):
            operations.publish_edits(prepared)
        self.assertEqual(first.read_bytes(), b"first.jpg old")
        self.assertEqual(hidden_files(self.directory), set())

    def test_interrupt_with_failed_rollback_is_reported_as_interrupted(self) -> None:
        prepared = self.prepared_edits()
        first = prepared[0].path
        with (
            recorded_temporaries() as backups,
            failing("link", KeyboardInterrupt(), lambda source, _: source == prepared[1].temporary),
            failing("replace", OSError("restore failed"), lambda _, target: target == first),
            self.assertRaises(MediaError) as raised,
        ):
            operations.publish_edits(prepared)
        self.assertEqual(
            str(raised.exception),
            "Edit publication failed: interrupted\nRollback also failed:\n"
            f"  - {first}: restore failed (original kept at {backups[0]})",
        )
        self.assertIsInstance(raised.exception.__cause__, KeyboardInterrupt)

    def test_error_before_recording_the_backup_leaves_no_placeholder(self) -> None:
        prepared = self.prepared_edits()
        real_identity = operations.file_identity

        def identity(path: Path) -> tuple[int, int, int, int]:
            if path == prepared[0].temporary:
                raise OSError("stat failed")
            return real_identity(path)

        with (
            mock.patch.object(operations, "file_identity", side_effect=identity),
            self.assertRaisesRegex(MediaError, "^Edit publication failed: stat failed$"),
        ):
            operations.publish_edits(prepared)
        self.assertEqual(hidden_files(self.directory), set())

    def test_file_changed_after_publication_is_kept_and_reported(self) -> None:
        prepared = self.prepared_edits()
        first = prepared[0].path
        real_link = os.link

        def change_first_then_fail(source: object, destination: object, **kwargs: object) -> None:
            if Path(str(source)) == prepared[1].temporary:
                first.write_bytes(b"written by another app")
                raise OSError("publish failed")
            real_link(source, destination, **kwargs)

        with (
            recorded_temporaries() as backups,
            mock.patch.object(operations.os, "link", side_effect=change_first_then_fail),
            self.assertRaises(MediaError) as raised,
        ):
            operations.publish_edits(prepared)
        first_backup, second_backup = backups
        self.assertEqual(first_backup.read_bytes(), b"first.jpg old")
        self.assertFalse(second_backup.exists())
        self.assertEqual(
            str(raised.exception),
            "Edit publication failed: publish failed\nRollback also failed:\n"
            f"  - {first}: changed during rollback (original kept at {first_backup})",
        )
        self.assertEqual(first.read_bytes(), b"written by another app")
        self.assertEqual(prepared[1].path.read_bytes(), b"second.jpg old")


class BackupCleanupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.backups = []
        for name in ("a", "b", "c"):
            backup = self.directory / f".{name}.media-backup.jpg"
            backup.write_bytes(b"full-size copy")
            self.backups.append(backup)

    def test_interrupt_while_warning_still_removes_the_other_backups(self) -> None:
        real_unlink = os.unlink
        first = self.backups[0]

        def unlink(path: object, *args: object, **kwargs: object) -> None:
            if Path(str(path)) == first:
                raise PermissionError("locked")
            real_unlink(path, *args, **kwargs)

        with (
            mock.patch.object(operations.os, "unlink", side_effect=unlink),
            mock.patch.object(operations, "status", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            operations.remove_backups(self.backups)
        self.assertEqual(hidden_files(self.directory), {first.name})

    def test_backups_left_behind_are_reported_in_one_warning(self) -> None:
        real_unlink = os.unlink
        locked, interrupted, _ = self.backups
        interrupt = KeyboardInterrupt()

        def unlink(path: object, *args: object, **kwargs: object) -> None:
            if Path(str(path)) == locked:
                raise PermissionError("locked")
            if Path(str(path)) == interrupted:
                raise interrupt
            real_unlink(path, *args, **kwargs)

        with (
            mock.patch.object(operations.os, "unlink", side_effect=unlink),
            mock.patch.object(operations, "status") as status,
            self.assertRaises(KeyboardInterrupt) as raised,
        ):
            operations.remove_backups(self.backups)
        self.assertIs(raised.exception, interrupt)
        self.assertEqual(hidden_files(self.directory), {locked.name, interrupted.name})
        status.assert_called_once_with(
            f"Warning: could not remove backups:\n  - {locked}: locked\n"
            f"  - {interrupted}: removal interrupted",
            "warning",
            stderr=True,
        )

    def test_backup_removed_before_the_interrupt_is_not_reported(self) -> None:
        real_unlink = os.unlink
        second = self.backups[1]

        def unlink(path: object, *args: object, **kwargs: object) -> None:
            # Both attempts are interrupted, the first right after removing the file.
            try:
                real_unlink(path, *args, **kwargs)
            finally:
                if Path(str(path)) == second:
                    raise KeyboardInterrupt

        with (
            mock.patch.object(operations.os, "unlink", side_effect=unlink),
            mock.patch.object(operations, "status") as status,
            self.assertRaises(KeyboardInterrupt),
        ):
            operations.remove_backups(self.backups)
        self.assertEqual(hidden_files(self.directory), set())
        status.assert_not_called()


class DiskFullTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    @staticmethod
    def partial_copy_then_enospc(source: Path, target: Path, *_: object, **__: object) -> None:
        Path(target).write_bytes(Path(source).read_bytes()[:3])
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(target))

    def test_enospc_while_preparing_an_edit_keeps_original_and_removes_temporary(self) -> None:
        image = self.directory / "image.jpg"
        image.write_bytes(b"original bytes")
        with (
            mock.patch.object(
                operations.shutil, "copy2", side_effect=self.partial_copy_then_enospc
            ),
            mock.patch.object(operations, "apply_overrides") as apply,
            self.assertRaises(OSError) as raised,
        ):
            operations.edit_file(image, METADATA.Overrides(tagadd=["test"]))
        self.assertEqual(raised.exception.errno, errno.ENOSPC)
        apply.assert_not_called()
        self.assertEqual(snapshot(self.directory), {"image.jpg": b"original bytes"})
        self.assertEqual(hidden_files(self.directory), set())

    def test_cli_reports_disk_full_as_error_without_traceback(self) -> None:
        image = self.directory / "image.jpg"
        image.write_bytes(b"original bytes")
        with (
            mock.patch.object(sys, "argv", ["media", str(image), "-t", "test"]),
            mock.patch.object(
                operations.shutil, "copy2", side_effect=self.partial_copy_then_enospc
            ),
            contextlib.redirect_stdout(io.StringIO()) as output,
            contextlib.redirect_stderr(io.StringIO()) as error,
        ):
            self.assertEqual(cli.entrypoint(), 1)
        self.assertEqual(output.getvalue(), "")
        self.assertRegex(error.getvalue(), r"^Error: .*No space left on device")
        self.assertNotIn("Traceback", error.getvalue())
        self.assertEqual(snapshot(self.directory), {"image.jpg": b"original bytes"})
        self.assertEqual(hidden_files(self.directory), set())

    def test_enospc_during_publication_rolls_back_the_batch(self) -> None:
        paths = [self.directory / name for name in ("a.jpg", "b.jpg")]
        prepared = []
        for path in paths:
            path.write_bytes(b"old")
            temporary = operations.temporary_output(path)
            temporary.write_bytes(b"new")
            prepared.append(
                operations.PreparedEdit(path, temporary, operations.file_identity(path))
            )
        # Operations per edit: mkstemp (backup), replace (original), link and unlink (temporary).
        # Index 4 is the second edit's backup creation, after the first edit is published.
        disk_full = FaultInjector(4, error=lambda: OSError(errno.ENOSPC, os.strerror(errno.ENOSPC)))
        with disk_full, self.assertRaisesRegex(MediaError, "Edit publication failed"):
            operations.publish_edits(prepared)
        self.assertTrue(disk_full.fired)
        self.assertEqual(snapshot(self.directory), {"a.jpg": b"old", "b.jpg": b"old"})
        self.assertEqual(hidden_files(self.directory), set())


if __name__ == "__main__":
    unittest.main()
