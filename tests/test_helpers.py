import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import helpers
from helpers import make_symlink, requires_tools


def run_case(case: type[unittest.TestCase]) -> unittest.TestResult:
    result = unittest.TestResult()
    unittest.defaultTestLoader.loadTestsFromTestCase(case).run(result)
    return result


def decorated_case(*tools: str, platform: str | None = None) -> type[unittest.TestCase]:
    @requires_tools(*tools, platform=platform)
    class Case(unittest.TestCase):
        def test_passes(self) -> None:
            pass

    return Case


def decorated_method(*tools: str) -> type[unittest.TestCase]:
    class Case(unittest.TestCase):
        @requires_tools(*tools)
        def test_passes(self) -> None:
            pass

    return Case


class RequireToolsTest(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("MEDIA_REQUIRE_TOOLS", None)

    def which(self, available: set[str]) -> mock._patch:
        return mock.patch.object(
            helpers.shutil, "which", side_effect=lambda name: name if name in available else None
        )

    def test_available_tools_run_the_test(self) -> None:
        with self.which({"ffmpeg", "exiftool"}):
            for case in (decorated_case("ffmpeg", "exiftool"), decorated_method("ffmpeg")):
                result = run_case(case)
                self.assertEqual((result.testsRun, result.skipped, result.failures), (1, [], []))

    def test_missing_tool_skips_without_strict_flag(self) -> None:
        with self.which({"ffmpeg"}):
            for case in (decorated_case("ffmpeg", "exiftool"), decorated_method("exiftool")):
                result = run_case(case)
                self.assertEqual(len(result.skipped), 1)
                self.assertIn("exiftool", result.skipped[0][1])
                self.assertEqual(result.failures, [])

    def test_missing_tool_fails_with_strict_flag(self) -> None:
        os.environ["MEDIA_REQUIRE_TOOLS"] = "1"
        with self.which({"ffmpeg"}):
            for case in (decorated_case("ffmpeg", "exiftool"), decorated_method("exiftool")):
                result = run_case(case)
                self.assertEqual(result.skipped, [])
                self.assertEqual(len(result.failures), 1)
                self.assertIn("MEDIA_REQUIRE_TOOLS=1", result.failures[0][1])
                self.assertIn("exiftool", result.failures[0][1])
                self.assertNotIn("ffmpeg", result.failures[0][1].splitlines()[-1])

    def test_strict_failure_does_not_run_tool_dependent_fixtures(self) -> None:
        os.environ["MEDIA_REQUIRE_TOOLS"] = "1"

        def use_missing_tool(*_: object) -> None:
            raise FileNotFoundError("exiftool")

        with self.which(set()):

            @requires_tools("exiftool")
            class Case(unittest.TestCase):
                setUpClass = classmethod(use_missing_tool)
                tearDownClass = classmethod(use_missing_tool)
                setUp = use_missing_tool
                tearDown = use_missing_tool

                def test_one(self) -> None:
                    pass

                def test_two(self) -> None:
                    pass

        result = run_case(Case)
        self.assertEqual(result.errors, [])
        self.assertEqual(len(result.failures), 2)
        for _, detail in result.failures:
            self.assertIn("Required tools missing under MEDIA_REQUIRE_TOOLS=1: exiftool", detail)

    def test_other_platform_skips_even_with_strict_flag(self) -> None:
        os.environ["MEDIA_REQUIRE_TOOLS"] = "1"
        with self.which(set()), mock.patch.object(helpers.sys, "platform", "linux"):
            result = run_case(decorated_case("sips", platform="darwin"))
        self.assertEqual(len(result.skipped), 1)
        self.assertIn("darwin", result.skipped[0][1])

    def test_matching_platform_still_requires_the_tool(self) -> None:
        os.environ["MEDIA_REQUIRE_TOOLS"] = "1"
        with self.which(set()), mock.patch.object(helpers.sys, "platform", "darwin"):
            result = run_case(decorated_case("sips", platform="darwin"))
        self.assertEqual(len(result.failures), 1)
        self.assertIn("sips", result.failures[0][1])


class MakeSymlinkTest(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("MEDIA_REQUIRE_TOOLS", None)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def symlink_case(self) -> type[unittest.TestCase]:
        directory = self.directory

        class Case(unittest.TestCase):
            def test_link(self) -> None:
                make_symlink(self, directory / "link", directory / "target")

        return Case

    def test_creates_symlink(self) -> None:
        result = run_case(self.symlink_case())
        self.assertTrue(result.wasSuccessful())
        self.assertEqual((self.directory / "link").readlink(), self.directory / "target")

    def test_unsupported_symlink_skips_without_strict_flag(self) -> None:
        with mock.patch.object(Path, "symlink_to", side_effect=OSError("unsupported")):
            result = run_case(self.symlink_case())
        self.assertEqual(len(result.skipped), 1)
        self.assertIn("symlinks are unavailable", result.skipped[0][1])

    def test_unsupported_symlink_fails_with_strict_flag(self) -> None:
        os.environ["MEDIA_REQUIRE_TOOLS"] = "1"
        with mock.patch.object(Path, "symlink_to", side_effect=OSError("unsupported")):
            result = run_case(self.symlink_case())
        self.assertEqual(len(result.failures), 1)
        self.assertIn("symlinks are unavailable", result.failures[0][1])


if __name__ == "__main__":
    unittest.main()
