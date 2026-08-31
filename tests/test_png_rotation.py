from __future__ import annotations

import contextlib
import hashlib
import io
import shutil
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

from media import cli, core, metadata, operations, video

SIGNATURE = b"\x89PNG\r\n\x1a\n"
PALETTE = b"\xff\x00\x00\x00\x00\xff"


def chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def png(
    rendering: list[tuple[bytes, bytes]],
    *,
    orientation: int | None = None,
    second_frame: bytes | None = None,
    indexed: bool = True,
) -> bytes:
    data = SIGNATURE + chunk(
        b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 3 if indexed else 2, 0, 0, 0)
    )
    data += b"".join(chunk(kind, value) for kind, value in rendering)
    if orientation is not None:
        exif = b"II" + struct.pack("<HIH", 42, 8, 1)
        exif += struct.pack("<HHIHHI", 0x112, 3, 1, orientation, 0, 0)
        data += chunk(b"eXIf", exif)
    if second_frame is not None:
        data += chunk(b"acTL", struct.pack(">II", 2, 0))
        data += chunk(b"fcTL", struct.pack(">IIIIIHHBB", 0, 1, 1, 0, 0, 1, 10, 0, 0))
    data += chunk(b"IDAT", zlib.compress(b"\0\0" if indexed else b"\0\xff\0\0"))
    if second_frame is not None:
        data += chunk(b"fcTL", struct.pack(">IIIIIHHBB", 1, 1, 1, 0, 0, 1, 10, 0, 0))
        data += chunk(b"fdAT", struct.pack(">I", 2) + zlib.compress(second_frame))
    return data + chunk(b"IEND", b"")


class PngChunkTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "image.png"

    def test_only_exif_and_text_chunks_are_excluded(self) -> None:
        original = png([(b"PLTE", PALETTE)])
        self.path.write_bytes(original)
        expected = metadata.png_preservation_hash(self.path)
        for kind in (b"eXIf", b"iTXt", b"tEXt", b"zTXt"):
            with self.subTest(kind=kind):
                self.path.write_bytes(original[:-12] + chunk(kind, b"metadata") + original[-12:])
                self.assertEqual(metadata.png_preservation_hash(self.path), expected)
        self.path.write_bytes(original[:-12] + chunk(b"vpAg", b"unknown") + original[-12:])
        self.assertNotEqual(metadata.png_preservation_hash(self.path), expected)

    def test_malformed_png_fails_closed(self) -> None:
        original = png([(b"PLTE", PALETTE)])
        for data in (
            b"not a PNG",
            original[:10],
            original[:-1],
            original[:-12],
            SIGNATURE + struct.pack(">I", 0xFFFFFFFF) + b"IDAT",
            original[:-12] + chunk(b"IEND", b"bad"),
            original + b"trailer",
        ):
            with self.subTest(data=data), self.assertRaises(core.MediaError):
                self.path.write_bytes(data)
                metadata.png_preservation_hash(self.path)

    def test_large_chunks_are_hashed_completely(self) -> None:
        original = png([(b"PLTE", PALETTE)])
        data = original[:-12] + chunk(b"vpAg", b"x" * (1024 * 1024 + 1)) + original[-12:]
        self.path.write_bytes(data)
        self.assertEqual(
            metadata.png_preservation_hash(self.path), hashlib.sha256(data[8:]).hexdigest()
        )

    def test_animation_chunks_are_refused_even_with_png_mime(self) -> None:
        for kind in (b"acTL", b"fcTL", b"fdAT"):
            self.path.write_bytes(SIGNATURE + chunk(kind, b""))
            with mock.patch.object(
                metadata, "exif_json", return_value={"File:Main:MIMEType": "image/png"}
            ):
                with (
                    self.subTest(kind=kind),
                    self.assertRaisesRegex(core.MediaError, "APNG rotation"),
                ):
                    metadata.image_rotation_metadata(self.path)
        with self.assertRaisesRegex(core.MediaError, "APNG rotation"):
            metadata.validate_image_rotation_metadata({"File:Main:MIMEType": "image/apng"})


@unittest.skipUnless(shutil.which("exiftool"), "ExifTool unavailable")
class PngPreservationIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.source = self.directory / "source.png"
        self.target = self.directory / "target.png"

    def assert_old_hashes_match(self) -> None:
        hashes = [
            metadata.exif_json(path, ("-ImageDataHash",))["File:ImageDataHash"]
            for path in (self.source, self.target)
        ]
        self.assertEqual(*hashes)

    def test_palette_transparency_and_gamma_changes_are_rejected(self) -> None:
        rendering = {b"gAMA": struct.pack(">I", 45455), b"PLTE": PALETTE, b"tRNS": b"\xff\xff"}
        self.source.write_bytes(png(list(rendering.items())))
        self.target.write_bytes(png(list(rendering.items()), orientation=6))
        with contextlib.redirect_stdout(io.StringIO()):
            video.verify_files(self.source, self.target, expected_rotation=-90)
        for kind, replacement in (
            (b"PLTE", PALETTE[3:] + PALETTE[:3]),
            (b"tRNS", b"\0\xff"),
            (b"gAMA", struct.pack(">I", 100000)),
        ):
            changed = {**rendering, kind: replacement}
            self.target.write_bytes(png(list(changed.items()), orientation=6))
            with self.subTest(kind=kind):
                self.assert_old_hashes_match()
                with self.assertRaisesRegex(core.MediaError, "PNG:Main:PreservationHash"):
                    video.verify_files(self.source, self.target, expected_rotation=-90)

    def test_rendering_chunk_additions_and_removals_are_rejected(self) -> None:
        for kind, payload in (
            (b"PLTE", PALETTE),
            (b"tRNS", struct.pack(">HHH", 255, 0, 0)),
            (b"gAMA", struct.pack(">I", 45455)),
        ):
            for addition in (True, False):
                before = [] if addition else [(kind, payload)]
                after = [(kind, payload)] if addition else []
                self.source.write_bytes(png(before, indexed=False))
                self.target.write_bytes(png(after, indexed=False, orientation=6))
                with self.subTest(kind=kind, addition=addition):
                    self.assert_old_hashes_match()
                    with self.assertRaisesRegex(core.MediaError, "PNG:Main:PreservationHash"):
                        video.verify_files(self.source, self.target, expected_rotation=-90)

    def test_changed_second_apng_frame_is_rejected(self) -> None:
        self.source.write_bytes(png([(b"PLTE", PALETTE)], second_frame=b"\0\0"))
        self.target.write_bytes(png([(b"PLTE", PALETTE)], second_frame=b"\0\1", orientation=6))
        self.assert_old_hashes_match()
        with self.assertRaisesRegex(core.MediaError, "APNG rotation"):
            video.verify_files(self.source, self.target, expected_rotation=-90)
        # Also refuse an APNG output substituted for a static source.
        self.source.write_bytes(png([(b"PLTE", PALETTE)]))
        with self.assertRaisesRegex(core.MediaError, "APNG rotation"):
            video.verify_files(self.source, self.target, expected_rotation=-90)

    def test_static_palette_png_still_rotates_and_edits_metadata(self) -> None:
        self.source.write_bytes(
            png([(b"gAMA", struct.pack(">I", 45455)), (b"PLTE", PALETTE), (b"tRNS", b"\0\xff")])
        )
        before = metadata.png_preservation_hash(self.source)
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main([str(self.source), "-r", "-90", "-t", "test"])
        after = metadata.image_rotation_metadata(self.source)
        self.assertEqual(after["IFD0:Main:Orientation"], 6)
        self.assertEqual(after["PNG:Main:PreservationHash"], before)

    def test_failed_png_verification_and_apng_preflight_leave_original_untouched(self) -> None:
        self.source.write_bytes(png([(b"PLTE", PALETTE)]))
        original = self.source.read_bytes()

        def corrupt_output(path: Path, *_: object, **__: object) -> None:
            path.write_bytes(png([(b"PLTE", PALETTE[3:] + PALETTE[:3])], orientation=6))

        with mock.patch.object(operations, "apply_overrides", side_effect=corrupt_output):
            with self.assertRaisesRegex(core.MediaError, "PNG:Main:PreservationHash"):
                cli.main([str(self.source), "-r", "-90"])
        self.assertEqual(self.source.read_bytes(), original)
        self.source.write_bytes(png([(b"PLTE", PALETTE)], second_frame=b"\0\1"))
        original = self.source.read_bytes()
        with mock.patch.object(metadata, "run", wraps=metadata.run) as run:
            with self.assertRaisesRegex(core.MediaError, "APNG rotation"):
                cli.main([str(self.source), "-r", "-90"])
        self.assertFalse(any("-overwrite_original" in call.args[0] for call in run.call_args_list))
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(list(self.directory.iterdir()), [self.source])
