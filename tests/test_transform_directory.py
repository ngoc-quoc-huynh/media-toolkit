from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import media.cli as cli
import media.operations as operations
import media.video as video
from media.core import MediaError
from media.metadata import Overrides


class DirectoryTransformTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.stdout = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.stderr = self.enterContext(contextlib.redirect_stderr(io.StringIO()))
        self.sources = [self.root / "a.mp4", self.root / "b.MOV"]
        for source in self.sources:
            source.write_bytes(b"source video")

    def prepare(self, source, target, **kwargs):
        temporary = operations.temporary_output(target.path)
        temporary.write_bytes(b"encoded")
        return operations.PreparedTransform(
            source, operations.file_identity(source), target, temporary, 12, 7
        )

    def run_directory(self, **kwargs) -> None:
        operations.transform_directory(
            self.root, mode="remux", overrides=Overrides(), force=False, **kwargs
        )

    def test_cli_defaults_and_selection_publish_only_direct_original_videos(self) -> None:
        nested = self.root / "nested"
        nested.mkdir()
        (nested / "nested.mp4").write_bytes(b"nested")
        for name in ("photo.jpg", "old_hevc.mp4", "old_remux.mov", "notes.txt"):
            (self.root / name).write_bytes(b"ignored")
        (self.root / "linked.mp4").symlink_to(self.sources[0])
        for mode in ("remux", "hevc"):
            with self.subTest(mode=mode):
                seen = []

                def prepare(source, target, **kwargs):
                    seen.append((source.name, kwargs))
                    return self.prepare(source, target, **kwargs)

                arguments = [mode, "--force", "-g", "51.5,12.25", "-r"]
                arguments.append("1080p" if mode == "hevc" else "-90")
                if mode == "hevc":
                    arguments.insert(1, str(self.root))
                with (
                    mock.patch.object(Path, "cwd", return_value=self.root),
                    mock.patch.object(operations, "prepare_transform", side_effect=prepare),
                    mock.patch.object(
                        operations, "probe", return_value={"streams": [{"codec_type": "video"}]}
                    ),
                    mock.patch.object(operations, "validated_stream_rotation"),
                    mock.patch.object(operations, "validate_display_matrix"),
                ):
                    self.assertEqual(cli.main(arguments), 0)
                self.assertEqual([name for name, _ in seen], ["a.mp4", "b.MOV"])
                for _, options in seen:
                    self.assertEqual(options["overrides"], Overrides(gps="51.5,12.25"))
                    self.assertEqual(options["max_long_edge"], 1920 if mode == "hevc" else None)
                    self.assertEqual(options["rotation"], None if mode == "hevc" else -90)
                self.assertTrue((self.root / mode / "a.mp4").is_file())
                self.assertEqual((self.root / mode / "a.mp4").read_bytes(), b"encoded")
                self.assertEqual((self.root / mode / "b.MOV").read_bytes(), b"encoded")
        self.assertIn("Summary: 2", self.stdout.getvalue())

    def test_directory_rejects_explicit_output_and_symlink_input(self) -> None:
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        for mode in ("hevc", "remux"):
            with self.assertRaisesRegex(MediaError, "OUTPUT"):
                cli.main([mode, str(self.root), str(self.root / "out.mp4")])
            with self.assertRaisesRegex(MediaError, "symbolic-link"):
                cli.main([mode, str(alias)])

    def test_hevc_batch_skips_only_inputs_that_need_no_downscale(self) -> None:
        for limit, width, created, skipped in (
            (None, 3840, 1, 1),
            (1920, 1920, 1, 1),
            (1920, 3840, 2, 0),
        ):
            with self.subTest(limit=limit, width=width):

                def prepare(source, target, **kwargs):
                    video.assert_hevc_supported(
                        {
                            "streams": [
                                {
                                    "codec_type": "video",
                                    "codec_name": "hevc" if source == self.sources[0] else "h264",
                                    "pix_fmt": "yuv420p10le",
                                    "width": width,
                                    "height": 1080,
                                    "field_order": "progressive",
                                }
                            ]
                        },
                        max_long_edge=kwargs["max_long_edge"],
                    )
                    return self.prepare(source, target, **kwargs)

                with mock.patch.object(operations, "prepare_transform", side_effect=prepare):
                    operations.transform_directory(
                        self.root,
                        mode="hevc",
                        overrides=Overrides(),
                        force=True,
                        max_long_edge=limit,
                    )
                output = self.root / "hevc"
                self.assertEqual(len(list(output.iterdir())), created)
                self.assertEqual((output / "b.MOV").read_bytes(), b"encoded")
                self.assertEqual(self.sources[0].read_bytes(), b"source video")
                self.assertIn(
                    f"{created} files created | {skipped} skipped", self.stdout.getvalue()
                )
                if skipped:
                    self.assertIn("Skipped:", self.stderr.getvalue())

    def test_all_hevc_inputs_skipped_is_successful(self) -> None:
        data = {
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "hevc",
                    "width": 1920,
                    "height": 1080,
                    "pix_fmt": "yuv420p10le",
                    "field_order": "progressive",
                }
            ]
        }
        with (
            mock.patch.object(operations, "mp4_layout", return_value=None),
            mock.patch.object(operations, "probe", return_value=data),
        ):
            self.assertEqual(cli.main(["hevc", str(self.root)]), 0)
        self.assertEqual(list((self.root / "hevc").iterdir()), [])
        self.assertIn("0 files created | 2 skipped", self.stdout.getvalue())
        self.assertNotIn("Publishing:", self.stderr.getvalue())

    def test_hevc_batch_other_errors_still_abort_without_publication(self) -> None:
        def prepare(source, target, **kwargs):
            if source == self.sources[1]:
                raise MediaError("Input already uses HEVC; verification failed")
            return self.prepare(source, target, **kwargs)

        with (
            mock.patch.object(operations, "prepare_transform", side_effect=prepare),
            self.assertRaisesRegex(MediaError, "verification failed"),
        ):
            operations.transform_directory(
                self.root,
                mode="hevc",
                overrides=Overrides(),
                force=False,
            )
        self.assertEqual(sorted(self.root.iterdir()), self.sources)

    def test_empty_selection_is_an_error(self) -> None:
        for source in self.sources:
            source.unlink()
        with self.assertRaisesRegex(MediaError, "No supported"):
            self.run_directory()
        self.assertFalse((self.root / "remux").exists())

    def test_output_directory_rejects_symlinks_and_regular_files(self) -> None:
        for mode in ("remux", "hevc"):
            output = self.root / mode
            for kind in ("symlink", "file", "dangling"):
                with self.subTest(mode=mode, kind=kind):
                    if kind == "file":
                        output.write_bytes(b"unrelated")
                    else:
                        output.symlink_to(self.root if kind == "symlink" else self.root / "missing")
                    try:
                        with (
                            mock.patch.object(
                                operations, "prepare_transform", side_effect=self.prepare
                            ),
                            self.assertRaisesRegex(MediaError, "directory|symbolic-link"),
                        ):
                            operations.transform_directory(
                                self.root, mode=mode, overrides=Overrides(), force=True
                            )
                    finally:
                        output.unlink()
                    self.assertEqual(sorted(self.root.iterdir()), self.sources)

    def test_existing_output_directory_survives_preparation_failure(self) -> None:
        output = self.root / "remux"
        output.mkdir()
        with (
            mock.patch.object(operations, "prepare_transform", side_effect=MediaError("failed")),
            self.assertRaisesRegex(MediaError, "failed"),
        ):
            self.run_directory()
        self.assertTrue(output.is_dir())
        self.assertEqual(list(output.iterdir()), [])

    def test_new_output_directory_preserves_unrelated_file_on_failure(self) -> None:
        output = self.root / "remux" / "unrelated.txt"

        def prepare(*args, **kwargs):
            output.write_bytes(b"unrelated")
            raise MediaError("failed")

        with (
            mock.patch.object(operations, "prepare_transform", side_effect=prepare),
            self.assertRaisesRegex(MediaError, "failed"),
        ):
            self.run_directory()
        self.assertEqual(output.read_bytes(), b"unrelated")

    def test_replaced_output_directory_is_not_removed_on_failure(self) -> None:
        output = self.root / "remux"
        moved = self.root / "retained"

        def prepare(*args, **kwargs):
            output.rename(moved)
            output.mkdir()
            raise MediaError("failed")

        with (
            mock.patch.object(operations, "prepare_transform", side_effect=prepare),
            self.assertRaisesRegex(MediaError, "failed"),
        ):
            self.run_directory()
        self.assertTrue(output.is_dir())
        self.assertTrue(moved.is_dir())

    def test_all_collisions_are_checked_before_preparation(self) -> None:
        output = self.root / "remux" / "b.MOV"
        output.parent.mkdir(exist_ok=True)
        output.write_bytes(b"existing")
        with self.assertRaisesRegex(MediaError, "already exists"):
            self.run_directory()
        self.assertFalse((self.root / "remux" / "a.mp4").exists())
        self.assertEqual(output.read_bytes(), b"existing")

    def test_cross_batch_hardlink_alias_and_symlink_output_are_rejected(self) -> None:
        output = self.root / "remux" / "a.mp4"
        output.parent.mkdir()
        for symlink in (False, True):
            if symlink:
                output.symlink_to(self.sources[1])
            else:
                os.link(self.sources[1], output)
            with self.assertRaisesRegex(MediaError, "alias|symbolic-link"):
                operations.transform_directory(
                    self.root, mode="remux", overrides=Overrides(), force=True
                )
            output.unlink()

    def test_preparation_failure_leaves_no_outputs_or_temporaries(self) -> None:
        def prepare(source, target, **kwargs):
            if source.name == "b.MOV":
                raise MediaError("verification failed")
            return self.prepare(source, target, **kwargs)

        with (
            mock.patch.object(operations, "prepare_transform", side_effect=prepare),
            self.assertRaisesRegex(MediaError, "verification failed"),
        ):
            self.run_directory()
        self.assertEqual(sorted(self.root.iterdir()), self.sources)
        self.assertNotIn("Output:", self.stdout.getvalue())

    def test_publication_failure_rolls_back_new_and_forced_outputs(self) -> None:
        for force in (False, True):
            with self.subTest(force=force):
                outputs = [self.root / "remux" / "a.mp4", self.root / "remux" / "b.MOV"]
                if force:
                    (self.root / "remux").mkdir()
                    for output in outputs:
                        output.write_bytes(b"original output")
                original_inodes = [path.stat().st_ino for path in outputs] if force else []
                real_publish = operations.publish

                def publish(temporary, target):
                    if target.path.name == "b.MOV":
                        raise MediaError("publication failed")
                    real_publish(temporary, target)

                with (
                    mock.patch.object(operations, "prepare_transform", side_effect=self.prepare),
                    mock.patch.object(operations, "publish", side_effect=publish),
                    self.assertRaisesRegex(MediaError, "publication failed"),
                ):
                    operations.transform_directory(
                        self.root, mode="remux", overrides=Overrides(), force=force
                    )
                for index, output in enumerate(outputs):
                    if force:
                        self.assertEqual(output.read_bytes(), b"original output")
                        self.assertEqual(output.stat().st_ino, original_inodes[index])
                        output.unlink()
                    else:
                        self.assertFalse(output.exists())
                if force:
                    self.assertEqual(list((self.root / "remux").iterdir()), [])
                    (self.root / "remux").rmdir()
                self.assertEqual(sorted(self.root.iterdir()), self.sources)

    def test_changed_replacement_is_preserved_and_earlier_output_rolled_back(self) -> None:
        output = self.root / "remux" / "b.MOV"
        output.parent.mkdir(exist_ok=True)
        output.write_bytes(b"original")

        def prepare(source, target, **kwargs):
            result = self.prepare(source, target, **kwargs)
            if source.name == "b.MOV":
                output.write_bytes(b"unrelated changed replacement")
            return result

        with (
            mock.patch.object(operations, "prepare_transform", side_effect=prepare),
            self.assertRaisesRegex(MediaError, "changed"),
        ):
            operations.transform_directory(
                self.root, mode="remux", overrides=Overrides(), force=True
            )
        self.assertEqual(output.read_bytes(), b"unrelated changed replacement")
        self.assertFalse((self.root / "remux" / "a.mp4").exists())
        self.assertEqual(sorted(self.root.iterdir()), sorted([*self.sources, output.parent]))

    def test_new_output_collision_during_publication_preserves_racing_file(self) -> None:
        output = self.root / "remux" / "b.MOV"
        real_publish = operations.publish

        def publish(temporary, target):
            if target.path == output:
                output.write_bytes(b"racing output")
            real_publish(temporary, target)

        with (
            mock.patch.object(operations, "prepare_transform", side_effect=self.prepare),
            mock.patch.object(operations, "publish", side_effect=publish),
            self.assertRaisesRegex(MediaError, "appeared before publication") as failure,
        ):
            self.run_directory()
        self.assertEqual(output.read_bytes(), b"racing output")
        self.assertFalse((self.root / "remux" / "a.mp4").exists())
        self.assertNotIn("Rollback also failed", str(failure.exception))

    def test_interrupted_publication_rolls_back(self) -> None:
        real_publish = operations.publish

        def publish(temporary, target):
            real_publish(temporary, target)
            if target.path.name == "b.MOV":
                raise KeyboardInterrupt

        with (
            mock.patch.object(operations, "prepare_transform", side_effect=self.prepare),
            mock.patch.object(operations, "publish", side_effect=publish),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.run_directory()
        self.assertEqual(sorted(self.root.iterdir()), self.sources)

    def test_changed_source_aborts_and_rolls_back(self) -> None:
        def prepare(source, target, **kwargs):
            result = self.prepare(source, target, **kwargs)
            if source.name == "b.MOV":
                source.write_bytes(b"changed source")
            return result

        with (
            mock.patch.object(operations, "prepare_transform", side_effect=prepare),
            self.assertRaisesRegex(MediaError, "Source changed"),
        ):
            self.run_directory()
        self.assertEqual(sorted(self.root.iterdir()), self.sources)
        self.assertEqual(self.sources[1].read_bytes(), b"changed source")

    def test_missing_published_replacement_retains_recovery_backup(self) -> None:
        output = self.root / "remux" / "a.mp4"
        output.parent.mkdir(exist_ok=True)
        output.write_bytes(b"original output")
        real_publish = operations.publish

        def publish(temporary, target):
            if target.path.name == "b.MOV":
                output.unlink()
                raise MediaError("publication failed")
            real_publish(temporary, target)

        with (
            mock.patch.object(operations, "prepare_transform", side_effect=self.prepare),
            mock.patch.object(operations, "publish", side_effect=publish),
            self.assertRaisesRegex(MediaError, "Rollback also failed") as failure,
        ):
            operations.transform_directory(
                self.root, mode="remux", overrides=Overrides(), force=True
            )
        backups = list((self.root / "remux").glob(".a.media-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), b"original output")
        self.assertIn(str(backups[0]), str(failure.exception))

    def test_interrupted_changed_replacement_retains_backup(self) -> None:
        output = self.root / "remux" / "a.mp4"
        output.parent.mkdir(exist_ok=True)
        output.write_bytes(b"original output")
        real_publish = operations.publish

        def publish(temporary, target):
            real_publish(temporary, target)
            output.write_bytes(b"unrelated changed output")
            raise KeyboardInterrupt

        with (
            mock.patch.object(operations, "prepare_transform", side_effect=self.prepare),
            mock.patch.object(operations, "publish", side_effect=publish),
            self.assertRaisesRegex(MediaError, "Rollback also failed"),
        ):
            operations.transform_directory(
                self.root, mode="remux", overrides=Overrides(), force=True
            )
        self.assertEqual(output.read_bytes(), b"unrelated changed output")
        backups = list((self.root / "remux").glob(".a.media-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), b"original output")

    def test_interrupted_missing_replacement_retains_backup(self) -> None:
        output = self.root / "remux" / "a.mp4"
        output.parent.mkdir(exist_ok=True)
        output.write_bytes(b"original output")
        real_publish = operations.publish

        def publish(temporary, target):
            real_publish(temporary, target)
            output.unlink()
            raise KeyboardInterrupt

        with (
            mock.patch.object(operations, "prepare_transform", side_effect=self.prepare),
            mock.patch.object(operations, "publish", side_effect=publish),
            self.assertRaisesRegex(MediaError, "Rollback also failed"),
        ):
            operations.transform_directory(
                self.root, mode="remux", overrides=Overrides(), force=True
            )
        self.assertFalse(output.exists())
        backups = list((self.root / "remux").glob(".a.media-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), b"original output")
