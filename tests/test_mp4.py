from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path

from helpers import box

import media.core as CORE
import media.mp4 as MP4


class BoxTests(unittest.TestCase):
    def write_mp4(self, content: bytes) -> Path:
        temporary = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
        temporary.write(content)
        temporary.close()
        self.addCleanup(Path(temporary.name).unlink, missing_ok=True)
        return Path(temporary.name)

    def test_faststart_and_xiaomi_detection(self) -> None:
        children = box(b"mvhd") + box(b"meta", b"com.xiaomi.product.marketname")
        path = self.write_mp4(box(b"ftyp") + box(b"moov", children) + box(b"mdat"))
        layout = MP4.mp4_layout(path)
        self.assertTrue(layout.faststart)
        self.assertFalse(layout.fragmented)
        self.assertTrue(MP4.detects_xiaomi(path, layout))

    def test_xiaomi_detection_in_udta(self) -> None:
        children = box(b"mvhd") + box(b"udta", b"com.android.manufacturer")
        path = self.write_mp4(box(b"ftyp") + box(b"moov", children) + box(b"mdat"))
        self.assertTrue(MP4.detects_xiaomi(path))

    def test_non_faststart_and_fragmented(self) -> None:
        path = self.write_mp4(box(b"ftyp") + box(b"mdat") + box(b"moov", box(b"mvhd")))
        self.assertFalse(MP4.mp4_layout(path).faststart)
        fragmented = self.write_mp4(
            box(b"ftyp") + box(b"moov", box(b"mvhd")) + box(b"moof") + box(b"mdat")
        )
        self.assertIsNone(MP4.mp4_layout(fragmented).faststart)

    def test_extended_box_and_zero_sized_box(self) -> None:
        extended = self.write_mp4(box(b"free", b"1234", extended=True))
        parsed = MP4.read_boxes(extended)
        self.assertEqual((parsed[0].header_size, parsed[0].size), (16, 20))
        zero = self.write_mp4(struct.pack(">I4s", 0, b"mdat") + b"payload")
        self.assertEqual(MP4.read_boxes(zero)[0].size, zero.stat().st_size)

    def test_malformed_box_fails(self) -> None:
        path = self.write_mp4(struct.pack(">I4s", 100, b"free"))
        with self.assertRaises(CORE.MediaError):
            MP4.read_boxes(path)
