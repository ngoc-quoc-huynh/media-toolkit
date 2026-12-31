"""Update a small stand-in installation from a local web server."""

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest import mock

from media import cli, short, updates
from media.core import MediaError


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args: object) -> None:
        pass


def write_build(folder: Path, version: str, reported: str | None = None) -> None:
    package = folder / f"runtime-{version}" / "lib/python3.15/media"
    package.mkdir(parents=True)
    (package / "updates.py").touch()
    (folder / f"runtime-{version}" / "file").write_text(version)
    (folder / "media").write_text(f"#!/bin/sh\necho Media Toolkit {reported or version}\n")
    (folder / "media").chmod(0o755)


class UpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.web = temporary / "web"
        self.web.mkdir()
        self.root = temporary / "Media Toolkit"
        write_build(self.root, "1.9.0")
        self.before = self.contents()

        handler = partial(QuietHandler, directory=str(self.web))
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}"
        self.output = io.StringIO()
        for patcher in (
            mock.patch.multiple(
                updates,
                API=f"{url}/latest",
                RELEASES=url,
                ASSET=updates.MACOS_ASSET,
                RUNTIME=self.root / "runtime-1.9.0",
                __version__="1.9.0",
            ),
            mock.patch.object(updates, "interactive", return_value=True),
            mock.patch.dict(os.environ, {"MEDIA_NO_UPDATE_CHECK": ""}),
            contextlib.redirect_stdout(self.output),
        ):
            self.enterContext(patcher)

    def contents(self) -> dict[str, str]:
        return {
            str(path.relative_to(self.root)): path.read_text()
            for path in self.root.rglob("*")
            if path.is_file()
        }

    def publish(self, version: str, *, reported: str | None = None, **asset: object) -> None:
        build = self.web / f"build-{version}"
        write_build(build, version, reported)
        archive = self.web / "download" / f"v{version}" / updates.MACOS_ASSET
        archive.parent.mkdir(parents=True)
        with tarfile.open(archive, "w:gz") as bundle:
            for path in build.iterdir():
                bundle.add(path, path.name)
        digest = f"sha256:{hashlib.sha256(archive.read_bytes()).hexdigest()}"
        entry = {"name": updates.MACOS_ASSET, "digest": digest} | asset
        (self.web / "latest").write_text(json.dumps({"tag_name": f"v{version}", "assets": [entry]}))

    def answer(self, reply: str) -> mock.Mock:
        patcher = mock.patch("builtins.input", return_value=reply)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_confirmed_update_switches_versions_and_keeps_only_the_previous_one(self) -> None:
        unrelated = ("runtime-notes", "runtime-1.0.0", ".update-other")
        for name in unrelated:
            (self.root / name).mkdir()
            (self.root / name / "keep").touch()
        write_build(self.root / "old", "1.8.0")
        (self.root / "old/runtime-1.8.0").rename(self.root / "runtime-1.8.0")
        self.publish("1.10.0")
        self.answer("y")
        updates.update()
        reported = subprocess.check_output([self.root / "media", "--version"], text=True)
        self.assertEqual(reported, "Media Toolkit 1.10.0\n")
        self.assertCountEqual(
            (path.name for path in self.root.iterdir()),
            ["media", "old", "runtime-1.10.0", "runtime-1.9.0", *unrelated],
        )
        for name in unrelated:
            self.assertTrue((self.root / name / "keep").exists())

    def test_failed_daily_install_warns_and_preserves_a_newer_installation(self) -> None:
        write_build(self.root, "2.0.0")
        self.publish("2.0.0", digest="sha256:" + "0" * 64)
        self.answer("y")
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            updates.daily_check()
        self.assertIn("SHA-256", errors.getvalue())
        self.assertTrue((self.root / "runtime-2.0.0/file").exists())

    def test_nothing_changes_without_a_yes_in_a_terminal(self) -> None:
        self.publish("1.10.0")
        self.answer("")
        updates.update()
        question = self.answer("y")
        with mock.patch.object(updates, "interactive", return_value=False):
            updates.update()
        question.assert_not_called()
        self.assertEqual(self.contents(), self.before)
        self.assertEqual(self.output.getvalue().count("Update available: Media Toolkit 1.10.0"), 2)

    def test_failed_launcher_replacement_allows_retrying_the_same_version(self) -> None:
        self.publish("2.0.0")
        self.answer("y")
        for error, expected in (
            (PermissionError("launcher locked"), MediaError),
            (KeyboardInterrupt(), KeyboardInterrupt),
        ):
            with self.subTest(error=error), mock.patch.object(Path, "replace", side_effect=error):
                with self.assertRaisesRegex(expected, str(error)):
                    updates.update()
                self.assertEqual(self.contents(), self.before)
        updates.update()
        self.assertEqual((self.root / "runtime-2.0.0/file").read_text(), "2.0.0")

    def test_interrupt_after_switch_keeps_the_new_runtime(self) -> None:
        self.publish("2.0.0")
        self.answer("y")
        replace = Path.replace

        def interrupt(launcher: Path, target: Path) -> None:
            replace(launcher, target)
            raise KeyboardInterrupt

        with mock.patch.object(Path, "replace", interrupt), self.assertRaises(KeyboardInterrupt):
            updates.update()
        self.assertEqual((self.root / "runtime-2.0.0/file").read_text(), "2.0.0")

    def test_a_bad_release_leaves_the_installed_version_alone(self) -> None:
        self.answer("y")
        for version, release, message in (
            ("2.0.0", {"digest": "sha256:" + "0" * 64}, "1.9.0 is still installed.*SHA-256"),
            ("2.0.1", {"reported": "1.0.0"}, "1.9.0 is still installed.*wrong version"),
            ("2.0.2", {"digest": None}, "not ready"),
            ("2.0.3", {"name": "other.zip"}, "not ready"),
        ):
            with self.subTest(version=version):
                self.publish(version, **release)
                with self.assertRaisesRegex(MediaError, message):
                    updates.update()
                self.assertEqual(self.contents(), self.before)

    def test_unexpected_answers_from_github_are_reported(self) -> None:
        for body in ("", "[]", "{}", '{"tag_name": "v2.0"}', '{"tag_name": "v../../2.0.0"}'):
            with self.subTest(body=body):
                (self.web / "latest").write_text(body)
                with self.assertRaisesRegex(MediaError, "Could not check"):
                    updates.update()

    def test_same_or_older_release_is_up_to_date(self) -> None:
        question = self.answer("y")
        for version in ("1.9.0", "1.8.9"):
            self.publish(version)
            updates.update()
        question.assert_not_called()
        self.assertEqual(self.output.getvalue().count("up to date"), 2)

    def test_source_install_shows_the_commands_instead(self) -> None:
        self.publish("1.10.0", name="other.zip")
        with mock.patch.object(updates, "RUNTIME", None):
            updates.update()
        self.assertIn("uv tool install . --force", self.output.getvalue())

    def test_daily_check_asks_once_a_day(self) -> None:
        self.publish("1.10.0")
        question = self.answer("n")
        updates.daily_check()
        updates.daily_check()
        question.assert_called_once()
        os.utime(self.root / updates.LAST_CHECK, (0, 0))
        updates.daily_check()
        self.assertEqual(question.call_count, 2)

    def test_daily_check_is_silent_offline_and_waits_a_day(self) -> None:
        with mock.patch.object(updates, "latest", side_effect=MediaError("offline")) as latest:
            updates.daily_check()
            updates.daily_check()
        latest.assert_called_once()
        self.assertEqual(self.output.getvalue(), "")

    def test_daily_check_requires_an_interactive_packaged_build_and_can_be_disabled(self) -> None:
        with mock.patch.object(updates, "latest") as latest:
            with mock.patch.object(updates, "interactive", return_value=False):
                updates.daily_check()
            with mock.patch.object(sys, "stdin", None):
                updates.daily_check()
            with mock.patch.dict(os.environ, {"MEDIA_NO_UPDATE_CHECK": "1"}):
                updates.daily_check()
            with mock.patch.object(updates, "RUNTIME", None):
                updates.daily_check()
        latest.assert_not_called()
        self.assertEqual(self.contents(), self.before)


class CommandTests(unittest.TestCase):
    def test_update_works_only_on_its_own(self) -> None:
        with mock.patch.object(cli, "update") as update:
            self.assertEqual(cli.main(["--update"]), 0)
            update.assert_called_once_with()
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                cli.main(["photo.jpg", "--update"])
            update.assert_called_once_with()
        self.assertIn("--update", short.build_parser().format_help())

    def test_daily_check_follows_successful_commands_only(self) -> None:
        for arguments, result, checks in (
            (["inspect", "a.jpg"], 0, 1),
            (["validate"], 1, 0),
            (["--update"], 0, 0),
        ):
            with (
                self.subTest(arguments=arguments),
                mock.patch.object(sys, "argv", ["media", *arguments]),
                mock.patch.object(cli, "main", return_value=result),
                mock.patch.object(cli, "daily_check") as check,
            ):
                self.assertEqual(cli.entrypoint(), result)
                self.assertEqual(check.call_count, checks)


if __name__ == "__main__":
    unittest.main()
