"""Metadata writes must not change anything that was not requested, or must not be published."""

import contextlib
import functools
import io
import re
import struct
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

from helpers import box, png, png_chunk

from media import core, metadata, mp4, operations, preservation, video

PALETTE = b"\xff\x00\x00\x00\x00\xff"
ICC_PROFILE = struct.pack(">I", 132) + b"\0" * 32 + b"acsp" + b"\0" * 88 + struct.pack(">I", 0)
CAMERA_ATOM = box(b"udta", box(b"XMiA", b"com.android.synthetic"))

type Damage = Callable[[Path], None]
# The write each command performs on its prepared copy, and that copy's argument position.
WRITES = {"edit": ("apply_overrides", 0), "copy": ("copy_metadata_with_exiftool", 1)}


def segment(marker: int, payload: bytes) -> bytes:
    return struct.pack(">BBH", 0xFF, marker, len(payload) + 2) + payload


def jpeg(*extra: bytes, trailer: bytes = b"") -> bytes:
    """A structurally valid 16x16 JPEG; nothing in these tests decodes its pixels."""
    return (
        b"\xff\xd8"
        + segment(0xE0, b"JFIF\0\1\1\0\0\1\0\1\0\0")
        + b"".join(extra)
        + segment(0xEE, b"Adobe\0\x64\0\0\0\0\1")
        + segment(0xDB, b"\0" + bytes(range(1, 65)))
        + segment(0xC0, b"\x08\0\x10\0\x10\x01\x01\x11\0")
        + segment(0xC4, b"\0" + b"\1" + b"\0" * 15 + b"\0")
        + segment(0xDA, b"\x01\x01\0\0\x3f\0")
        + b"\x12\x34\xff\0\x56\xff\xd9"
        + trailer
    )


def riff_chunk(kind: bytes, payload: bytes) -> bytes:
    return kind + struct.pack("<I", len(payload)) + payload + b"\0" * (len(payload) % 2)


def webp(*chunks: tuple[bytes, bytes]) -> bytes:
    data = b"WEBP" + b"".join(riff_chunk(kind, payload) for kind, payload in chunks)
    return b"RIFF" + struct.pack("<I", len(data)) + data


VP8 = b"\x10\x02\x00\x9d\x01\x2a" + struct.pack("<HH", 16, 16) + b"image data"
VP8L_ALPHA = b"\x2f" + struct.pack("<I", 15 | 15 << 14 | 1 << 28) + b"image data"
VP8X_ALPHA = b"\x10\0\0\0" + (15).to_bytes(3, "little") * 2


def heic(extra: bytes = b"") -> bytes:
    """A grid image made of one coded image, without Exif or XMP."""

    def entry(number: int, kind: bytes) -> bytes:
        return box(b"infe", b"\2\0\0\0" + struct.pack(">HH", number, 0) + kind + b"\0")

    items = [(1, b"hvc1", b"coded image"), (2, b"grid", b"\0\0\0\1\0\x10\0\x10")]
    properties = (
        box(b"ispe", b"\0" * 4 + struct.pack(">II", 16, 16))
        + box(b"irot", b"\0")
        + box(b"colr", b"nclx" + struct.pack(">HHHB", 1, 13, 1, 0x80))
    )
    associations = b"\0" * 4 + struct.pack(">I", 1) + struct.pack(">HB3B", 1, 3, 0x81, 0x82, 0x83)
    references = b"\0" * 4 + box(b"dimg", struct.pack(">HHH", 2, 1, 1))

    def meta(data_offset: int) -> bytes:
        locations = b"".join(
            # The grid descriptor is stored in idat (construction method 1), as on iPhones.
            struct.pack(">HHHHII", number, number - 1, 0, 1, offset, len(data))
            for (number, _, data), offset in zip(items, (data_offset, 0), strict=True)
        )
        entries = b"".join(entry(number, kind) for number, kind, _ in items)
        return box(
            b"meta",
            b"\0" * 4
            + box(b"hdlr", b"\0" * 8 + b"pict" + b"\0" * 13)
            + box(b"pitm", b"\0" * 4 + struct.pack(">H", 2))
            + box(b"iloc", b"\1\0\0\0\x44\0" + struct.pack(">H", len(items)) + locations)
            + box(b"iinf", b"\0" * 4 + struct.pack(">H", len(items)) + entries)
            + box(b"iref", references)
            + box(b"iprp", box(b"ipco", properties) + box(b"ipma", associations))
            + box(b"idat", items[1][2]),
        )

    file_type = box(b"ftyp", b"heic\0\0\0\0mif1heic")
    header = len(file_type) + len(meta(0)) + 8
    return file_type + meta(header) + box(b"mdat", items[0][2]) + extra


def swap(old: bytes, new: bytes) -> Damage:
    """Replace one unique byte sequence."""

    def damage(path: Path) -> None:
        data = path.read_bytes()
        if data.count(old) != 1:
            raise AssertionError(f"Expected {old!r} exactly once, found {data.count(old)}")
        path.write_bytes(data.replace(old, new))

    return damage


def patch_box(kind: bytes, offset: int, value: bytes, *, last: bool = False) -> Damage:
    """Overwrite payload bytes of the first or last box of one kind."""

    def damage(path: Path) -> None:
        data = path.read_bytes()
        start = (data.rindex(kind) if last else data.index(kind)) + 4 + offset
        if data[start : start + len(value)] == value:
            raise AssertionError(f"{kind!r} already holds {value!r}")
        path.write_bytes(data[:start] + value + data[start + len(value) :])

    return damage


def write_tag(argument: str) -> Damage:
    return lambda path: exiftool(argument, path=path)


def exiftool(*arguments: str, path: Path) -> None:
    core.run(["exiftool", "-q", "-overwrite_original", *arguments, str(path)])


@functools.cache
def synthetic_video() -> bytes:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "video.mp4"
        core.run(
            [
                *("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x48:rate=25"),
                *("-f", "lavfi", "-i", "sine", "-t", "2", "-c:v", "libx264", "-bf", "2"),
                *("-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"),
                *("-c:a", "aac", "-metadata", "creation_time=2026-08-19T12:05:00Z"),
                *("-timecode", "01:00:00:00", "-movflags", "+write_colr", str(path)),
            ]
        )
        return path.read_bytes()


def with_movie_box(data: bytes, extra: bytes) -> bytes:
    """Append a box to moov, which FFmpeg writes behind the media data."""
    start = data.rindex(b"moov") - 4
    return data[:start] + box(b"moov", data[start + 8 :] + extra)


def with_split_media(data: bytes) -> bytes:
    """Store the media data of a video in two mdat boxes."""
    positions = [
        table.end() + 8 + 4 * index
        for table in re.finditer(b"stco", data)
        for index in range(int.from_bytes(data[table.end() + 4 : table.end() + 8], "big"))
    ]
    offsets = [int.from_bytes(data[at : at + 4], "big") for at in positions]
    start, cut, end = data.index(b"mdat") - 4, sorted(offsets)[1], data.rindex(b"moov") - 4
    result = bytearray(data[:cut] + struct.pack(">I", end - cut + 8) + b"mdat" + data[cut:])
    result[start : start + 4] = struct.pack(">I", cut - start)
    for at, offset in zip(positions, offsets, strict=True):
        result[at + 8 : at + 12] = struct.pack(">I", offset + (8 if offset >= cut else 0))
    return bytes(result)


class PreservationTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def use(self, name: str, data: bytes, donor: bytes | None = None) -> None:
        for path in self.root.iterdir():
            path.unlink()
        self.path = self.root / name
        self.path.write_bytes(data)
        self.donor = self.root / f"donor{self.path.suffix}"
        self.donor.write_bytes(data if donor is None else donor)

    def run_command(self, command: str) -> None:
        # Without a backup, any extra file in the directory is a leftover.
        if command == "edit":
            overrides = metadata.Overrides(tagadd=["archive/test"])
            operations.edit_file(self.path, overrides, backup=False)
        else:
            operations.metadata_copy(self.donor, self.path, backup=False)

    def assert_refused(self, damage: Damage) -> None:
        """Damage the prepared file after the real write, for an edit and for a copy."""
        originals = {path: path.read_bytes() for path in (self.path, self.donor)}
        for command, (name, position) in WRITES.items():
            real_write = getattr(operations, name)

            def damaged_write(*arguments, write=real_write, position=position, **options) -> object:
                result = write(*arguments, **options)
                damage(arguments[position])
                return result

            with self.subTest(command=command):
                try:
                    with (
                        mock.patch.object(operations, name, side_effect=damaged_write),
                        self.assertRaisesRegex(core.MediaError, "differ"),
                    ):
                        self.run_command(command)
                    self.assertEqual(
                        {path: path.read_bytes() for path in self.root.iterdir()}, originals
                    )
                finally:
                    self.path.write_bytes(originals[self.path])

    def assert_accepted(self) -> None:
        originals = {path: path.read_bytes() for path in (self.path, self.donor)}
        for command in WRITES:
            self.run_command(command)
            self.assertEqual(set(self.root.iterdir()), set(originals))
            self.path.write_bytes(originals[self.path])


class ImagePreservationTests(PreservationTestCase):
    def test_png_palette_and_transparency_changes_are_refused(self) -> None:
        def replace_chunk(kind: bytes, old: bytes, new: bytes) -> Damage:
            return swap(png_chunk(kind, old), png_chunk(kind, new))

        self.use("image.png", png([(b"PLTE", PALETTE), (b"tRNS", b"\xff\x80")]))
        self.assert_accepted()
        for kind, damage in (
            ("PLTE", replace_chunk(b"PLTE", PALETTE, PALETTE[3:] + PALETTE[:3])),
            ("tRNS", replace_chunk(b"tRNS", b"\xff\x80", b"\x80\xff")),
        ):
            with self.subTest(kind=kind):
                self.assert_refused(damage)

    def test_jpeg_rendering_segment_changes_are_refused(self) -> None:
        self.use("image.jpg", jpeg(segment(0xE2, b"ICC_PROFILE\0\1\1" + ICC_PROFILE)))
        self.assert_accepted()
        for name, damage in (
            ("quantization", swap(bytes(range(1, 65)), bytes(range(2, 66)))),
            ("colour transform", swap(b"Adobe\0\x64\0\0\0\0\1", b"Adobe\0\x64\0\0\0\0\0")),
            ("frame height", swap(b"\x08\0\x10\0\x10\x01", b"\x08\0\x08\0\x10\x01")),
            ("colour profile", swap(b"acsp", b"acsq")),
            ("image data", swap(b"\x12\x34\xff\0\x56", b"\x12\x35\xff\0\x56")),
        ):
            with self.subTest(name=name):
                self.assert_refused(damage)

    def test_rotation_verification_covers_more_than_the_image_data_hash(self) -> None:
        self.use("image.jpg", jpeg())
        operations.edit_file(self.path, metadata.Overrides(rotation=90))
        video.verify_files(self.donor, self.path, expected_rotation=90)
        swap(bytes(range(1, 65)), bytes(range(2, 66)))(self.path)
        with self.assertRaisesRegex(core.MediaError, "differ"):
            video.verify_files(self.donor, self.path, expected_rotation=90)

    def test_jpeg_second_image_after_the_first_must_survive(self) -> None:
        self.use("image.jpg", jpeg(trailer=b"embedded video or gain map"))
        self.assert_accepted()
        for name, damage in (
            ("changed", swap(b"gain map", b"gain mop")),
            ("removed", swap(b"embedded video or gain map", b"")),
        ):
            with self.subTest(name=name):
                self.assert_refused(damage)

    def test_webp_transparency_changes_are_refused(self) -> None:
        self.use("image.webp", webp((b"VP8X", VP8X_ALPHA), (b"ALPH", b"\0alpha"), (b"VP8 ", VP8)))
        self.assert_accepted()
        for name, damage in (
            ("alpha flag", patch_box(b"VP8X", 4, b"\x04")),
            ("canvas", patch_box(b"VP8X", 8, b"\x07")),
            ("alpha data", swap(b"\0alpha", b"\0alphb")),
        ):
            with self.subTest(name=name):
                self.assert_refused(damage)

    def test_heic_property_and_item_changes_are_refused(self) -> None:
        self.use("image.heic", heic())
        self.assert_accepted()
        for name, damage in (
            ("rotation", patch_box(b"irot", 0, b"\1")),
            ("dimensions", patch_box(b"ispe", 4, struct.pack(">I", 8))),
            ("colour", patch_box(b"colr", 4, struct.pack(">H", 9))),
            ("coded image", swap(b"coded image", b"coded imagf")),
            ("grid", swap(b"\0\0\0\1\0\x10\0\x10", b"\0\0\1\0\0\x10\0\x10")),
        ):
            with self.subTest(name=name):
                self.assert_refused(damage)

    def test_unusual_images_stay_editable(self) -> None:
        second_image = jpeg()
        mpf = segment(0xE2, b"MPF\0II*\0" + b"\0" * 32)
        simple_png = png([(b"PLTE", PALETTE)])
        for name, file_name, data in (
            ("animated PNG", "image.png", png([(b"PLTE", PALETTE)], second_frame=b"\0\1")),
            ("data behind PNG", "image.png", simple_png + b"appended"),
            ("fill bytes", "image.jpg", jpeg().replace(b"\xff\xdb", b"\xff\xff\xff\xdb")),
            ("zero padding", "image.jpg", jpeg(trailer=b"\0" * 64)),
            ("second image", "image.jpg", jpeg(mpf, trailer=second_image)),
            ("missing end marker", "image.jpg", jpeg()[:-2]),
            ("simple lossy", "image.webp", webp((b"VP8 ", VP8))),
            ("simple lossless", "image.webp", webp((b"VP8L", VP8L_ALPHA))),
            ("motion photo", "image.heic", heic(box(b"mpvd", b"video"))),
        ):
            with self.subTest(name=name):
                self.use(file_name, data)
                self.assert_accepted()

    def test_colour_profile_stays_with_the_copy_target(self) -> None:
        profile = segment(0xE2, b"ICC_PROFILE\0\1\1" + ICC_PROFILE)
        for name, own, other in (("kept", profile, b""), ("not added", b"", profile)):
            with self.subTest(name=name):
                self.use("image.jpg", jpeg(own), donor=jpeg(other))
                self.run_command("copy")
                self.assertEqual(b"ICC_PROFILE" in self.path.read_bytes(), bool(own))


class VideoPreservationTests(PreservationTestCase):
    def test_video_timing_and_header_changes_are_refused(self) -> None:
        self.use("video.mp4", synthetic_video())
        self.assert_accepted()
        for name, damage in (
            ("media timescale", patch_box(b"mdhd", 12, struct.pack(">I", 25600))),
            ("sample duration", patch_box(b"stts", 12, struct.pack(">I", 1024))),
            ("composition offset", patch_box(b"ctts", 12, struct.pack(">I", 0))),
            ("edit list", patch_box(b"elst", 12, struct.pack(">I", 0))),
            ("chunk offset", patch_box(b"stco", 8, struct.pack(">I", 48))),
            ("rotation", patch_box(b"tkhd", 40, struct.pack(">2i", 0, 65536))),
            ("volume", patch_box(b"tkhd", 36, b"\0\x80", last=True)),
            ("language", patch_box(b"mdhd", 20, b"\x1c\xc7")),
            ("colour", patch_box(b"colr", 4, b"\0\x09")),
        ):
            with self.subTest(name=name):
                self.assert_refused(damage)

    def test_changed_media_data_is_refused(self) -> None:
        self.use("video.mp4", synthetic_video())
        self.assert_refused(patch_box(b"mdat", 2000, b"damage"))

    def test_unusual_videos_stay_editable_and_protected(self) -> None:
        video = synthetic_video()
        gps_table = box(b"gps ", struct.pack(">IIII", 0, 1, video.index(b"mdat") + 100, 50))
        for name, data in (
            ("two media boxes", with_split_media(video)),
            ("dashcam GPS table", with_movie_box(video, gps_table)),
            ("terminated user data", with_movie_box(video, box(b"udta", b"\0" * 4))),
            ("trailing free box", video + box(b"free", b"\0" * 16)),
        ):
            with self.subTest(name=name):
                self.use("video.mp4", data)
                self.assert_accepted()
                self.assert_refused(patch_box(b"mdhd", 12, struct.pack(">I", 25600)))

    def test_moved_gps_table_of_a_dashcam_is_refused(self) -> None:
        video = synthetic_video()
        table = struct.pack(">IIII", 0, 1, video.index(b"mdat") + 100, 50)
        self.use("video.mp4", with_movie_box(video, box(b"gps ", table)))
        self.assert_refused(patch_box(b"gps ", 8, struct.pack(">I", 200)))


def with_long_offsets(data: bytes) -> bytes:
    """Store chunk offsets with 64 bits, as qt-faststart does for large files."""
    result = data
    for table in reversed(list(re.finditer(b"stco", data))):
        start, size = table.start() - 4, int.from_bytes(data[table.start() - 4 : table.start()])
        entries = struct.iter_unpack(">I", data[start + 16 : start + size])
        payload = data[start + 8 : start + 16] + b"".join(struct.pack(">Q", *e) for e in entries)
        result = result[:start] + box(b"co64", payload) + result[start + size :]
        for parent in (b"stbl", b"minf", b"mdia", b"trak", b"moov"):
            at = data.rindex(parent, 0, start) - 4
            grown = int.from_bytes(result[at : at + 4]) + len(payload) + 8 - size
            result = result[:at] + struct.pack(">I", grown) + result[at + 4 :]
    return result


class FaststartMoveTests(PreservationTestCase):
    """Equal stored bytes prove a moved container; anything else needs the packet comparison."""

    def setUp(self) -> None:
        super().setUp()
        self.source, self.output = self.root / "source.mp4", self.root / "output.mp4"
        self.source.write_bytes(with_movie_box(synthetic_video(), box(b"note", b"kept")))
        self.digests = self.enterContext(
            mock.patch.object(video, "remux_packet_digests", wraps=video.remux_packet_digests)
        )

    def remux(self, rotation: int | None = None) -> None:
        operations.transform(
            self.source,
            self.output,
            mode="remux",
            overrides=metadata.Overrides(),
            force=True,
            rotation=rotation,
        )

    def test_moved_container_needs_no_packet_comparison(self) -> None:
        self.remux()
        self.assertTrue(mp4.mp4_layout(self.output).faststart)
        self.digests.assert_not_called()
        self.remux(rotation=90)
        self.digests.assert_called()

    def test_any_other_difference_is_left_to_the_packet_comparison(self) -> None:
        self.remux()
        moved = self.output.read_bytes()
        for name, damage, refused in (
            ("file type", patch_box(b"ftyp", 8, b"test"), False),
            ("unknown movie box", swap(b"kept", b"lost"), False),
            ("renamed padding box", swap(box(b"free"), box(b"skip")), False),
            ("added box", lambda path: path.write_bytes(moved + box(b"free", b"new")), False),
            ("media data", patch_box(b"mdat", 2000, b"damage"), True),
            ("chunk offset", patch_box(b"stco", 8, struct.pack(">I", 9000)), True),
            ("media timescale", patch_box(b"mdhd", 12, struct.pack(">I", 25600)), True),
            ("sample size", patch_box(b"stsz", 12, struct.pack(">I", 40)), True),
        ):
            with self.subTest(name=name):
                self.output.write_bytes(moved)
                damage(self.output)
                self.digests.reset_mock()
                with (
                    self.assertRaisesRegex(core.MediaError, "Verification failed")
                    if refused
                    else contextlib.nullcontext()
                ):
                    video.verify_files(self.source, self.output, mode="remux")
                self.digests.assert_called()

    def test_moved_container_with_long_offsets_is_recognised(self) -> None:
        data = with_long_offsets(self.source.read_bytes())
        self.assertIn(b"co64", data)
        self.output.write_bytes(data)
        compare = preservation.compare_stored_blocks
        self.assertEqual(compare(self.source, self.output, preservation.NO_CHANGES), [])
        patch_box(b"co64", 15, bytes([data[data.index(b"co64") + 19] ^ 1]))(self.output)
        self.assertEqual(
            compare(self.source, self.output, preservation.NO_CHANGES),
            ["Stored media data differs: moov/trak/mdia/minf/stbl/stco"],
        )


class CameraAtomCopyTests(PreservationTestCase):
    def use_camera_donor(self, target: bytes) -> None:
        self.use(
            "video.mp4",
            target,
            donor=with_movie_box(synthetic_video().replace(b"udta", b"free"), CAMERA_ATOM),
        )

    def test_unspecified_track_language_survives(self) -> None:
        self.use_camera_donor(synthetic_video())
        patch_box(b"mdhd", 20, b"\x7f\xff")(self.path)
        expected = mp4.track_header_values(self.path)
        self.run_command("copy")
        self.assertIn(b"com.android.synthetic", self.path.read_bytes())
        self.assertEqual(mp4.track_header_values(self.path), expected)

    def test_camera_value_changed_after_the_atom_check_is_refused(self) -> None:
        self.use_camera_donor(synthetic_video())
        exiftool("-Keys:AndroidVersion=16", "-Keys:AndroidModel=kept", path=self.donor)
        original = self.path.read_bytes()
        real_check = operations.verify_final_atoms

        def damaged_after_check(target, *arguments):
            real_check(target, *arguments)
            swap(b"kept", b"lost")(target)

        with (
            mock.patch.object(operations, "verify_final_atoms", side_effect=damaged_after_check),
            self.assertRaisesRegex(core.MediaError, "Xiaomi/Android metadata differs"),
        ):
            self.run_command("copy")
        self.assertEqual(self.path.read_bytes(), original)

    def test_media_is_protected_even_when_bento4_repacks_it(self) -> None:
        for name, data in (
            ("plain", synthetic_video()),
            ("split", with_split_media(synthetic_video())),
        ):
            with self.subTest(name=name):
                self.use_camera_donor(data)
                real_write = operations.restore_camera_atoms
                original = self.path.read_bytes()
                for damage in (
                    patch_box(b"mdhd", 12, struct.pack(">I", 25600)),
                    patch_box(b"tkhd", 36, b"\0\x80", last=True),
                    patch_box(b"mdat", 2000, b"damage"),
                ):

                    def damaged_write(source, target, damage=damage):
                        baseline = real_write(source, target)
                        damage(target)
                        return baseline

                    with (
                        mock.patch.object(
                            operations, "restore_camera_atoms", side_effect=damaged_write
                        ),
                        self.assertRaisesRegex(core.MediaError, "differ"),
                    ):
                        self.run_command("copy")
                    self.assertEqual(self.path.read_bytes(), original)
                self.run_command("copy")
                self.assertNotEqual(self.path.read_bytes(), original)


class UnrequestedMetadataTests(PreservationTestCase):
    def test_lost_or_added_image_metadata_is_refused(self) -> None:
        self.use("image.png", png([(b"PLTE", PALETTE)]))
        exiftool("-PNG:Comment=kept", "-ExposureTime=1/50", path=self.path)
        self.donor.write_bytes(self.path.read_bytes())
        self.assert_accepted()
        for argument in ("-PNG:Comment=", "-Orientation#=6"):
            with self.subTest(argument=argument):
                self.assert_refused(write_tag(argument))

    def test_video_copy_may_replace_image_size_tags_in_xmp(self) -> None:
        # Video editors store tiff:Orientation in XMP; the track matrix rotates the video.
        self.use("video.mp4", synthetic_video())
        exiftool("-XMP-tiff:Orientation#=1", "-XMP-tiff:ImageWidth=64", path=self.path)
        self.run_command("copy")
        self.assertNotIn(b"tiff:Orientation", self.path.read_bytes())
        exiftool("-XMP-tiff:Orientation#=1", path=self.donor)
        self.run_command("copy")
        self.assertIn(b"tiff:Orientation", self.path.read_bytes())

    def test_lost_video_metadata_is_refused(self) -> None:
        self.use("video.mp4", synthetic_video())
        names = ("Keys:Description", "UserData:Comment", "ItemList:Title")
        exiftool(*(f"-{name}=kept" for name in names), path=self.path)
        self.assert_accepted()
        for name in names:
            with self.subTest(name=name):
                self.assert_refused(write_tag(f"-{name}="))


if __name__ == "__main__":
    unittest.main()
