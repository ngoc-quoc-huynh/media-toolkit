"""Installed media tools must match the versions pinned in mise.toml."""

import re
import subprocess
import tomllib
import unittest
from pathlib import Path

from helpers import requires_tools

MISE_TOOLS = tomllib.loads((Path(__file__).parents[1] / "mise.toml").read_text())["tools"]


def pinned(name: str) -> str:
    entry = MISE_TOOLS[name]
    return entry if isinstance(entry, str) else entry["version"]


def output(*command: str) -> str:
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    return result.stdout + result.stderr


class PinnedToolVersionTests(unittest.TestCase):
    """Run `make check` through `mise exec` so these resolve to the pinned tools."""

    @requires_tools("ffmpeg")
    def test_ffmpeg_matches_pin(self) -> None:
        self.assertRegex(
            output("ffmpeg", "-version").splitlines()[0],
            rf"^ffmpeg version {re.escape(pinned('ffmpeg'))}\b",
        )

    @requires_tools("exiftool")
    def test_exiftool_matches_pin(self) -> None:
        self.assertEqual(output("exiftool", "-ver").strip(), pinned("http:exiftool"))

    @requires_tools("mp4info")
    def test_bento4_matches_pin(self) -> None:
        # The SDK build "1-6-0-641" reports itself as "Bento4 Version 1.6.0.0".
        release = ".".join(pinned("http:bento4").split("-")[:3])
        self.assertIn(f"Bento4 Version {release}.", output("mp4info"))


if __name__ == "__main__":
    unittest.main()
