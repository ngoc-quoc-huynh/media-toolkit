"""Synthetic coverage of Xiaomi moov atom restoration refusals and final verification."""

import tempfile
import unittest
from collections.abc import Callable, Sequence
from pathlib import Path
from unittest import mock

from helpers import box

import media.metadata as METADATA
from media.core import MediaError
from media.mp4 import box_hash, direct_boxes, mp4_layout

UDTA = box(b"udta", b"com.android.manufacturer Xiaomi")
META = box(b"meta", b"com.xiaomi.product.marketname")


def mp4(*children: bytes) -> bytes:
    return box(b"ftyp", b"isom") + box(b"moov", box(b"mvhd") + b"".join(children)) + box(b"mdat")


def extract_writing(payload: bytes) -> Callable[..., None]:
    """Stand in for `mp4extract moov/KIND INPUT OUTPUT`, writing `payload`."""

    def run(command: Sequence[str], **_: object) -> None:
        Path(command[-1]).write_bytes(payload)

    return run


class TemporaryDirectoryTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def write(self, name: str, content: bytes) -> Path:
        path = self.directory / name
        path.write_bytes(content)
        return path


class XiaomiRestoreRefusalTests(TemporaryDirectoryTestCase):
    def layout(self, *children: bytes) -> METADATA.Mp4Layout:
        return mp4_layout(self.write("layout.mp4", mp4(*children)))

    def test_multiple_direct_atoms_are_refused(self) -> None:
        for kind, atom in (("udta", UDTA), ("meta", META)):
            for side in ("source", "target"):
                with self.subTest(kind=kind, side=side):
                    single, double = self.layout(atom), self.layout(atom, atom)
                    source, target = (double, single) if side == "source" else (single, double)
                    with self.assertRaisesRegex(MediaError, f"Multiple direct moov/{kind} boxes"):
                        METADATA.restorable_xiaomi_atoms(source, target)

    def test_detected_metadata_without_moov_atom_is_refused(self) -> None:
        with self.assertRaisesRegex(MediaError, "without a restorable moov atom"):
            METADATA.restorable_xiaomi_atoms(self.layout(), self.layout())

    def test_restored_output_missing_an_atom_is_refused(self) -> None:
        edited = self.write("edited.mp4", mp4(META))
        atom = self.write("source.udta", UDTA)
        with self.assertRaisesRegex(MediaError, "does not contain exactly one moov/udta box"):
            METADATA.verify_restored_xiaomi_atoms(
                "mp4extract", edited, {"udta": atom}, {"udta": "x"}, self.directory
            )

    def test_restored_atom_bytes_must_match_the_source(self) -> None:
        edited = self.write("edited.mp4", mp4(UDTA))
        atom = self.write("source.udta", UDTA)
        hashes = {"udta": METADATA.file_hash(atom)}
        with (
            mock.patch.object(METADATA, "run", side_effect=extract_writing(b"changed udta")),
            self.assertRaisesRegex(MediaError, "moov/udta is not byte-identical"),
        ):
            METADATA.verify_restored_xiaomi_atoms(
                "mp4extract", edited, {"udta": atom}, hashes, self.directory
            )

    def test_restored_atom_hash_must_match_the_recorded_hash(self) -> None:
        edited = self.write("edited.mp4", mp4(UDTA))
        atom = self.write("source.udta", UDTA)
        with (
            mock.patch.object(METADATA, "run", side_effect=extract_writing(UDTA)),
            self.assertRaisesRegex(MediaError, "moov/udta hash differs"),
        ):
            METADATA.verify_restored_xiaomi_atoms(
                "mp4extract", edited, {"udta": atom}, {"udta": "0" * 64}, self.directory
            )

    def test_missing_bento4_output_is_refused_and_target_kept(self) -> None:
        source = self.write("source.mp4", mp4(UDTA))
        target = self.write("target.mp4", mp4())
        before = target.read_bytes()

        def run(command: Sequence[str], **_: object) -> None:
            if command[0] == "mp4extract":
                Path(command[-1]).write_bytes(UDTA)
            # mp4edit "succeeds" without writing its output.

        with (
            mock.patch.object(METADATA, "require_tool", side_effect=lambda name: name),
            mock.patch.object(METADATA, "exif_json", return_value={}),
            mock.patch.object(METADATA, "run", side_effect=run),
            self.assertRaisesRegex(MediaError, "Bento4 did not create a restored output"),
        ):
            METADATA.restore_xiaomi_atoms(source, target)
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(
            sorted(p.name for p in self.directory.iterdir()), ["source.mp4", "target.mp4"]
        )


class FinalXiaomiVerificationTests(TemporaryDirectoryTestCase):
    def baseline(self, content: bytes) -> METADATA.AtomBaseline:
        path = self.write("baseline.mp4", content)
        layout = mp4_layout(path)
        hashes = {"udta": box_hash(path, direct_boxes(layout, "udta")[0])}
        return METADATA.AtomBaseline(hashes, frozenset(), False)

    def test_final_output_missing_an_atom_is_refused(self) -> None:
        target = self.write("final.mp4", mp4(META))
        with self.assertRaisesRegex(
            MediaError, "Final output does not contain exactly one moov/udta"
        ):
            METADATA.verify_final_atom_hashes(target, self.baseline(mp4(UDTA)), set())

    def test_changed_atom_is_refused_unless_an_override_allows_it(self) -> None:
        target = self.write("final.mp4", mp4(box(b"udta", b"com.android.manufacturer Other")))
        baseline = self.baseline(mp4(UDTA))
        with self.assertRaisesRegex(
            MediaError, "Final moov/udta differs without a relevant override"
        ):
            METADATA.verify_final_atom_hashes(target, baseline, set())
        METADATA.verify_final_atom_hashes(target, baseline, {"udta"})

    def test_changed_or_missing_xiaomi_value_is_refused(self) -> None:
        source = {"Keys:AndroidVersion": "14", "Keys:XiaomiModel": "A"}
        for case, target in (
            ("changed", {"Keys:AndroidVersion": "14", "Keys:XiaomiModel": "B"}),
            ("missing", {"Keys:AndroidVersion": "14"}),
        ):
            values = {Path("source.mp4"): source, Path("target.mp4"): target}
            with (
                self.subTest(case),
                mock.patch.object(
                    METADATA, "xiaomi_metadata_values", side_effect=values.__getitem__
                ),
                self.assertRaisesRegex(
                    MediaError, "Final Xiaomi/Android metadata differs: Keys:XiaomiModel"
                ),
            ):
                METADATA.verify_final_xiaomi_values(Path("source.mp4"), Path("target.mp4"))

    def test_xiaomi_values_are_read_only_when_xiaomi_keys_exist(self) -> None:
        with mock.patch.object(METADATA, "exif_json", return_value={"EXIF:Make": "Canon"}) as exif:
            self.assertEqual(METADATA.xiaomi_metadata_values(Path("x.mp4")), {})
        exif.assert_called_once()


if __name__ == "__main__":
    unittest.main()
