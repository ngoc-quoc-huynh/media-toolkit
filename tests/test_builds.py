"""Check the pinned tools and source links of the builds."""

import tomllib
import unittest
from pathlib import Path

from scripts.build_macos import JELLYFIN, TOOLS

GYAN = "github:GyanD/codexffmpeg"


class BuildTests(unittest.TestCase):
    def test_source_links_match_the_bundled_gpl_tools(self) -> None:
        links = Path("THIRD_PARTY.md").read_text(encoding="utf-8")
        self.assertIn(f"/jellyfin-ffmpeg/tree/v{JELLYFIN})", links)
        self.assertIn(f"built by Gyan | GPLv3 | [{TOOLS[GYAN]['version']}](", links)
        bento = TOOLS["http:bento4"]["version"].replace("-", ".", 2)
        self.assertIn(f"/Bento4/tree/v{bento})", links)

    def test_windows_tools_are_locked_with_a_checksum(self) -> None:
        # Only the release workflow installs these, so nothing else would notice a missing entry.
        lock = tomllib.loads(Path("mise.lock").read_text(encoding="utf-8"))["tools"]
        for name in ("python", GYAN, "http:bento4", "http:exiftool"):
            with self.subTest(name=name):
                pin = TOOLS[name] if isinstance(TOOLS[name], str) else TOOLS[name]["version"]
                locked = [
                    entry["platforms.windows-x64"]["checksum"]
                    for entry in lock[name]
                    if entry["version"] == pin and "platforms.windows-x64" in entry
                ]
                self.assertEqual([value[:7] for value in locked], ["sha256:"])
