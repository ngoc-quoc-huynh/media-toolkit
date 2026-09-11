from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import media.metadata as METADATA
import media.mp4 as MP4
import media.operations as OPERATIONS


@unittest.skipUnless(os.environ.get("MEDIA_XIAOMI_FIXTURE"), "MEDIA_XIAOMI_FIXTURE is not set")
class XiaomiIntegrationTests(unittest.TestCase):
    def test_xiaomi_atoms_survive_stream_copy(self) -> None:
        for tool in ("ffmpeg", "ffprobe", "exiftool", "mp4extract", "mp4edit"):
            if shutil.which(tool) is None:
                self.skipTest(f"{tool} is unavailable")
        source = Path(os.environ["MEDIA_XIAOMI_FIXTURE"]).resolve()
        before_hash = METADATA.file_hash(source)
        before_stat = source.stat()
        source_layout = MP4.mp4_layout(source)
        expected = {
            kind: MP4.box_hash(source, MP4.direct_boxes(source_layout, kind)[0])
            for kind in ("udta", "meta")
        }
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "restored.mp4"
            OPERATIONS.transform(
                source,
                output,
                mode="remux",
                overrides=METADATA.Overrides(),
                force=False,
            )
            output_layout = MP4.mp4_layout(output)
            for kind, digest in expected.items():
                self.assertEqual(
                    MP4.box_hash(output, MP4.direct_boxes(output_layout, kind)[0]), digest
                )
            validation = subprocess.run(
                ["exiftool", "-validate", "-warning", "-error", "-s", str(output)],
                check=True,
                text=True,
                capture_output=True,
            )
            self.assertIn("OK", validation.stdout)

            overridden = Path(temporary) / "overridden.mp4"
            overrides = METADATA.Overrides(
                gps="51.036703,12.109936",
                date="2026-08-20",
                tagadd=["tests/override"],
            )
            OPERATIONS.transform(
                source,
                overridden,
                mode="remux",
                overrides=overrides,
                force=False,
            )
            overridden_layout = MP4.mp4_layout(overridden)
            self.assertEqual(
                MP4.box_hash(overridden, MP4.direct_boxes(overridden_layout, "meta")[0]),
                expected["meta"],
            )
            metadata = METADATA.exif_json(overridden)
            self.assertEqual(METADATA.gps_value(metadata), (51.036703, 12.109936))
            self.assertTrue(
                METADATA.is_expected_capture_date(
                    METADATA.capture_date(metadata, "video"), "2026-08-20", "video"
                )
            )
            self.assertIn("tests/override", METADATA.current_tags(metadata))

            tagged = Path(temporary) / "tagged.mp4"
            OPERATIONS.transform(
                source,
                tagged,
                mode="remux",
                overrides=METADATA.Overrides(tagadd=["tests/clear"]),
                force=False,
            )
            self.assertIn("tests/clear", METADATA.current_tags(METADATA.exif_json(tagged)))
            cleared = Path(temporary) / "cleared.mp4"
            OPERATIONS.transform(
                tagged,
                cleared,
                mode="remux",
                overrides=METADATA.Overrides(tagsclear=True),
                force=False,
            )
            self.assertEqual(METADATA.current_tags(METADATA.exif_json(cleared)), [])
        self.assertEqual(METADATA.file_hash(source), before_hash)
        after_stat = source.stat()
        self.assertEqual(after_stat.st_mtime_ns, before_stat.st_mtime_ns)
        self.assertEqual(after_stat.st_size, before_stat.st_size)
