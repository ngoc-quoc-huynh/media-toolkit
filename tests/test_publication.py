import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import media.core as CORE
import media.metadata as METADATA
import media.operations as operations
import media.video as VIDEO
import media.video_probe as VIDEO_PROBE
from media.core import MediaError


class PublicationTests(unittest.TestCase):
    def test_unavailable_hard_links_leave_prepared_file_and_destination_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            temporary, output = (Path(directory) / name for name in ("temp", "out"))
            temporary.write_bytes(b"prepared")
            with (
                mock.patch.object(operations.os, "link", side_effect=OSError("not supported")),
                self.assertRaisesRegex(MediaError, "hard-link support"),
            ):
                operations.publish(temporary, operations.OutputTarget(output, None))
            self.assertFalse(output.exists())
            self.assertEqual(temporary.read_bytes(), b"prepared")

    def test_forced_output_needs_no_hard_links(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            temporary, output = (Path(directory) / name for name in ("temp", "out"))
            temporary.write_bytes(b"prepared")
            output.write_bytes(b"existing")
            target = operations.OutputTarget(output, operations.file_identity(output))
            with mock.patch.object(operations.os, "link", side_effect=OSError("not supported")):
                operations.publish(temporary, target)
            self.assertEqual(output.read_bytes(), b"prepared")
            self.assertFalse(temporary.exists())

    def test_exclusive_publication_refuses_racing_files_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            temporary, output, original = (root / name for name in ("temp", "out", "original"))
            original.write_bytes(b"original")
            real_link = os.link
            for symlink in (False, True):
                with self.subTest(symlink=symlink):
                    temporary.write_bytes(b"prepared")

                    def racing_link(source, target, *, symlink=symlink, **kwargs):
                        if symlink:
                            output.symlink_to(original)
                        else:
                            output.write_bytes(b"racing output")
                        real_link(source, target, **kwargs)

                    with (
                        mock.patch.object(operations.os, "link", side_effect=racing_link),
                        self.assertRaisesRegex(MediaError, "appeared before publication"),
                    ):
                        operations.publish(temporary, operations.OutputTarget(output, None))
                    self.assertEqual(temporary.read_bytes(), b"prepared")
                    self.assertEqual(original.read_bytes(), b"original")
                    self.assertEqual(output.is_symlink(), symlink)
                    if not symlink:
                        self.assertEqual(output.read_bytes(), b"racing output")
                    output.unlink()

    def test_publication_moves_prepared_bytes_and_preserves_forced_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            temporary, output = (Path(directory) / name for name in ("temp", "out"))
            for force in (False, True):
                with self.subTest(force=force):
                    temporary.write_bytes(b"new" if force else b"first")
                    identity = operations.file_identity(output) if force else None
                    operations.publish(temporary, operations.OutputTarget(output, identity))
                    self.assertFalse(temporary.exists())
                    self.assertEqual(output.read_bytes(), b"new" if force else b"first")

    def test_ffmpeg_reaps_process_when_output_reading_fails(self) -> None:
        for error in (KeyboardInterrupt(), OSError("read failed"), UnicodeError("bad output")):
            with self.subTest(error=type(error).__name__):
                process = mock.Mock()
                process.stderr = io.StringIO()
                process.poll.return_value = None
                with (
                    mock.patch.object(operations, "require_tool", return_value="ffmpeg"),
                    mock.patch.object(operations.subprocess, "Popen", return_value=process),
                    mock.patch.object(operations, "read_ffmpeg_output", side_effect=error),
                    self.assertRaises(
                        MediaError if isinstance(error, UnicodeError) else type(error)
                    ),
                ):
                    operations.ffmpeg_run([])
                process.kill.assert_called_once_with()
                process.wait.assert_called_once_with()
                self.assertTrue(process.stderr.closed)


class TransformTests(unittest.TestCase):
    def test_size_summary_reports_savings_and_growth(self) -> None:
        self.assertEqual(
            operations.size_summary(1024 * 1024, 768 * 1024),
            "Size: 1.00 MiB -> 768.00 KiB (25.0% smaller)",
        )
        self.assertIn("25.0% larger", operations.size_summary(1024, 1280))

    def test_hevc_refuses_larger_output_before_publication(self) -> None:
        probe_data = {
            "format": {"duration": "1.0"},
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "pix_fmt": "yuv420p",
                    "width": 64,
                    "height": 48,
                    "field_order": "progressive",
                }
            ],
        }

        def encode_larger(arguments: list[str], **_: object) -> None:
            Path(arguments[-1]).write_bytes(b"x" * 20)

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            source = directory / "source.mp4"
            output = directory / "output.mp4"
            source.write_bytes(b"s" * 10)
            output.write_bytes(b"existing")
            with (
                # The source, then the encoded output: here only the complete file is too large.
                mock.patch.object(
                    operations, "mp4_layout", side_effect=[None, mock.Mock(top_level=[])]
                ),
                mock.patch.object(operations, "probe", return_value=probe_data),
                mock.patch.object(operations, "preservation_timing_arguments", return_value=[]),
                mock.patch.object(operations, "restore_audio_edit_lists"),
                mock.patch.object(operations, "restore_track_headers"),
                mock.patch.object(operations, "ffmpeg_run", side_effect=encode_larger),
                mock.patch.object(operations, "copy_metadata_with_exiftool"),
                mock.patch.object(operations, "apply_overrides"),
                mock.patch.object(operations, "verify_files"),
                contextlib.redirect_stdout(io.StringIO()) as stdout,
                self.assertRaisesRegex(
                    CORE.MediaError, "HEVC video would not be smaller, so it was not saved"
                ),
            ):
                operations.transform(
                    source,
                    output,
                    mode="hevc",
                    overrides=METADATA.Overrides(),
                    force=True,
                )
            self.assertEqual(output.read_bytes(), b"existing")
            self.assertEqual(list(directory.glob(".output.media-*")), [])
            self.assertNotIn("Output:", stdout.getvalue())


class PathSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.source = self.directory / "source.mp4"
        self.source.write_bytes(b"source")

    def test_rejects_same_file_and_existing_output(self) -> None:
        with self.assertRaises(CORE.MediaError):
            operations.validate_output_path(self.source.resolve(), self.source, False)
        output = self.directory / "output.mp4"
        output.write_bytes(b"existing")
        with self.assertRaises(CORE.MediaError):
            operations.validate_output_path(self.source.resolve(), output, False)

    def test_rejects_hardlink_and_symlink_outputs(self) -> None:
        hardlink = self.directory / "hardlink.mp4"
        os.link(self.source, hardlink)
        with self.assertRaises(CORE.MediaError):
            operations.validate_output_path(self.source.resolve(), hardlink, True)
        symlink = self.directory / "symlink.mp4"
        symlink.symlink_to(self.source)
        with self.assertRaises(CORE.MediaError):
            operations.validate_output_path(self.source.resolve(), symlink, True)

    def test_output_must_be_a_regular_file_in_an_existing_directory(self) -> None:
        folder = self.directory / "folder.mp4"
        folder.mkdir()
        with self.assertRaisesRegex(CORE.MediaError, "Output is not a regular file"):
            operations.validate_output_path(self.source.resolve(), folder, True)
        with self.assertRaisesRegex(CORE.MediaError, "Output folder does not exist"):
            operations.validate_output_path(
                self.source.resolve(), self.directory / "missing" / "o.mp4", False
            )

    def test_temporary_output_exists_for_cleanup(self) -> None:
        temporary = operations.temporary_output(self.directory / "output.mp4")
        self.addCleanup(temporary.unlink, missing_ok=True)
        self.assertTrue(temporary.is_file())

    def test_publication_rejects_an_output_that_appeared_with_force(self) -> None:
        output = self.directory / "output.mp4"
        target = operations.validate_output_path(self.source.resolve(), output, True)
        temporary = operations.temporary_output(output)
        self.addCleanup(temporary.unlink, missing_ok=True)
        temporary.write_bytes(b"prepared")
        output.write_bytes(b"appeared")
        with self.assertRaisesRegex(CORE.MediaError, "appeared before publication"):
            operations.publish(temporary, target)
        self.assertEqual(output.read_bytes(), b"appeared")

    def test_publication_rejects_a_changed_forced_output(self) -> None:
        output = self.directory / "output.mp4"
        output.write_bytes(b"original")
        target = operations.validate_output_path(self.source.resolve(), output, True)
        temporary = operations.temporary_output(output)
        self.addCleanup(temporary.unlink, missing_ok=True)
        temporary.write_bytes(b"prepared")
        output.write_bytes(b"changed after validation")
        with self.assertRaisesRegex(CORE.MediaError, "changed before publication"):
            operations.publish(temporary, target)
        self.assertEqual(output.read_bytes(), b"changed after validation")

    def test_ffmpeg_transform_rejects_images(self) -> None:
        image = self.directory / "source.jpg"
        image.write_bytes(b"image")
        with self.assertRaisesRegex(CORE.MediaError, "Only videos can be converted"):
            operations.transform(
                image,
                self.directory / "output.jpg",
                mode="hevc",
                overrides=METADATA.Overrides(),
                force=False,
            )

    def test_failed_field_order_proof_preserves_source_and_forced_output(self) -> None:
        output = self.directory / "output.mp4"
        output.write_bytes(b"existing output")
        stream = {
            "index": 0,
            "codec_type": "video",
            "codec_name": "h264",
            "width": 64,
            "height": 48,
            "pix_fmt": "yuv420p",
            "nb_frames": "1",
            "duration": "1",
        }
        source_probe = {"streams": [stream], "format": {"duration": "1"}}
        target_probe = {
            "streams": [{**stream, "codec_name": "hevc"}],
            "format": {"duration": "1"},
        }
        invalid_frames = (VIDEO_PROBE.FrameTiming(0, 1, True),)
        for failure_stage in ("preflight", "verification"):
            with self.subTest(failure_stage=failure_stage):
                with (
                    mock.patch.object(operations, "mp4_layout", return_value=None),
                    mock.patch.object(
                        operations, "copy_transform_without_ffmpeg", return_value=False
                    ),
                    mock.patch.object(operations, "probe", return_value=source_probe),
                    mock.patch.object(operations, "ffmpeg_run") as encode,
                    # Preflight scans through video, verification through video_probe.
                    mock.patch.object(VIDEO, "video_frame_timings", return_value=invalid_frames),
                    mock.patch.object(
                        VIDEO_PROBE, "video_frame_timings", return_value=invalid_frames
                    ),
                    contextlib.ExitStack() as stack,
                ):
                    if failure_stage == "verification":
                        stack.enter_context(
                            mock.patch.object(operations, "ffmpeg_transform", return_value=(64, 48))
                        )
                        stack.enter_context(mock.patch.object(VIDEO, "exif_json", return_value={}))
                        stack.enter_context(
                            mock.patch.object(METADATA, "exif_json", return_value={})
                        )
                        stack.enter_context(
                            mock.patch.object(
                                VIDEO, "probe", side_effect=[source_probe, target_probe]
                            )
                        )
                    with self.assertRaisesRegex(CORE.MediaError, "field order"):
                        operations.transform(
                            self.source,
                            output,
                            mode="hevc",
                            overrides=METADATA.Overrides(),
                            force=True,
                        )
                encode.assert_not_called()
                self.assertEqual(self.source.read_bytes(), b"source")
                self.assertEqual(output.read_bytes(), b"existing output")
                self.assertEqual(set(self.directory.iterdir()), {self.source, output})

    def test_writable_paths_reject_symlinks(self) -> None:
        target = self.directory / "target.mp4"
        target.write_bytes(b"target")
        symlink = self.directory / "target-link.mp4"
        symlink.symlink_to(target)
        with self.assertRaisesRegex(CORE.MediaError, "symbolic-link"):
            CORE.require_writable_file(symlink, "Target")
        with self.assertRaisesRegex(CORE.MediaError, "symbolic-link"):
            operations.metadata_copy(self.source, symlink)

    def test_failed_edit_verification_does_not_change_original(self) -> None:
        image = self.directory / "source.jpg"
        image.write_bytes(b"original")

        def change_temporary(path: Path, *_: object, **__: object) -> bool:
            path.write_bytes(b"changed")
            return True

        with (
            mock.patch.object(operations, "apply_overrides", side_effect=change_temporary),
            mock.patch.object(operations, "compare_metadata", return_value=["failure"]),
            self.assertRaisesRegex(CORE.MediaError, "verification failed"),
        ):
            operations.prepare_edit(image, METADATA.Overrides(tagadd=["test"]))
        self.assertEqual(image.read_bytes(), b"original")

    def test_batch_publication_rolls_back_on_failure(self) -> None:
        first = self.directory / "first.jpg"
        second = self.directory / "second.jpg"
        first.write_bytes(b"first-old")
        second.write_bytes(b"second-old")
        first_temporary = self.directory / ".first-prepared.jpg"
        second_temporary = self.directory / ".second-prepared.jpg"
        first_temporary.write_bytes(b"first-new")
        second_temporary.write_bytes(b"second-new")
        prepared = [
            operations.PreparedEdit(first, first_temporary, operations.file_identity(first)),
            operations.PreparedEdit(second, second_temporary, operations.file_identity(second)),
        ]
        real_link = os.link

        def fail_second(source: str | Path, target: str | Path, **kwargs: object) -> None:
            if Path(source) == second_temporary and Path(target) == second:
                raise OSError("simulated publication failure")
            real_link(source, target, **kwargs)

        with (
            mock.patch.object(operations.os, "link", side_effect=fail_second),
            self.assertRaisesRegex(CORE.MediaError, "publication failed"),
        ):
            operations.publish_edits(prepared)
        self.assertEqual(first.read_bytes(), b"first-old")
        self.assertEqual(second.read_bytes(), b"second-old")

    def test_verify_rejects_mismatched_media_kinds(self) -> None:
        image = self.directory / "source.jpg"
        image.write_bytes(b"image")
        with self.assertRaisesRegex(CORE.MediaError, "both be images or both be videos"):
            VIDEO.verify_files(image, self.source)
