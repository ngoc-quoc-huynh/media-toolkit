"""Synthetic platform and executable-discovery safety checks."""

import contextlib
import io
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from helpers import png

import media.core as core
import media.metadata as metadata
import media.operations as operations
import media.video_probe as video_probe


class ToolDiscoveryTests(unittest.TestCase):
    def test_packaged_build_uses_only_its_own_tools(self) -> None:
        runtime = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with (
            mock.patch.object(core, "RUNTIME", runtime),
            mock.patch.object(core.shutil, "which", return_value="/other/ffmpeg"),
        ):
            with self.assertRaisesRegex(core.MediaError, "Repair or reinstall"):
                core.require_tool("ffmpeg")
            bundled = runtime / "tools" / ("ffmpeg.exe" if core.WINDOWS else "ffmpeg")
            bundled.parent.mkdir()
            bundled.touch()
            self.assertEqual(core.require_tool("ffmpeg"), str(bundled))

    def test_source_install_searches_path(self) -> None:
        with (
            mock.patch.object(core.shutil, "which", return_value=None),
            self.assertRaisesRegex(core.MediaError, "add their directory to PATH"),
        ):
            core.require_tool("ffmpeg")


class WindowsArgumentTests(unittest.TestCase):
    def test_exiftool_receives_any_tag_and_file_name(self) -> None:
        real_run = subprocess.run

        def run_with_code_page(command: list[str], **options: object) -> object:
            # Windows gives ExifTool its command line in the system code page.
            return real_run([value.encode("cp1252", "replace") for value in command], **options)

        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        image = root / "Grüße 日本 \\new.png"
        image.write_bytes(png([(b"PLTE", b"\xff\x00\x00")]))
        tags = ["Müller", "東京", "back\\slash", "two\nlines"]
        with (
            mock.patch.object(core, "WINDOWS", True),
            mock.patch.object(core.subprocess, "run", side_effect=run_with_code_page),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            operations.edit_file(image, metadata.Overrides(tagadd=tags), backup=False)
        self.assertEqual(metadata.current_tags(metadata.exif_json(image)), tags)


class PlatformSafetyTests(unittest.TestCase):
    def test_invalid_probe_output_is_rejected(self) -> None:
        command = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(bytes([255]))"]
        with self.assertRaisesRegex(core.MediaError, "Invalid UTF-8 output"):
            video_probe.read_probe_lines(command, lambda _: None)

    def test_reparse_points_are_links_even_without_symlink_mode(self) -> None:
        info = SimpleNamespace(
            st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT
        )
        self.assertTrue(core.is_link_stat(info))
        info.st_file_attributes = 0
        self.assertFalse(core.is_link_stat(info))

    def test_unsupported_directory_pinning_refuses_before_creating_destination(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jpg"
            source.write_bytes(b"original")
            identity = operations.file_identity(source)
            with (
                mock.patch.object(operations, "PINNED_DIRECTORY_SUPPORTED", False),
                self.assertRaisesRegex(core.MediaError, "--no-move-failed"),
            ):
                operations.move_failed_files([source], {source: identity})
            self.assertEqual(source.read_bytes(), b"original")
            self.assertFalse((root / "failed").exists())
