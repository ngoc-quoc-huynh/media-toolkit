import struct
import tempfile
import unittest
from pathlib import Path

from helpers import box

import media.core as CORE
import media.mp4 as MP4
import media.video_args as VIDEO_ARGS


def timing_header(kind: bytes, scale: int, duration: int, version: int = 0) -> bytes:
    payload = bytearray(100)
    payload[0] = version
    offset, width = (24, 8) if version else (16, 4)
    if kind == b"tkhd":
        offset += 4
    else:
        struct.pack_into(">I", payload, offset - 4, scale)
    payload[offset : offset + width] = duration.to_bytes(width, "big")
    return box(kind, payload)


def audio_timing_file(
    edits: tuple[tuple[int, int, int, int], ...],
    *,
    scale: int = 48000,
    media_duration: int = 8192,
    version: int = 0,
    movie_scale: int = 48000,
    sample_timing: bytes = b"",
    tkhd_version: int | None = None,
    mvhd_version: int | None = None,
    edit_list: bool = True,
) -> bytes:
    """`tkhd_version`/`mvhd_version` override `version` for those headers. A 32-bit header
    stores the duration modulo 2**32 so overflow cases can be built."""
    entry_format = ">Qqhh" if version else ">Iihh"
    payload = struct.pack(">II", version << 24, len(edits)) + b"".join(
        struct.pack(entry_format, *entry) for entry in edits
    )
    duration = sum(entry[0] for entry in edits)
    tkhd_version = version if tkhd_version is None else tkhd_version
    mvhd_version = version if mvhd_version is None else mvhd_version

    def header_duration(header_version: int) -> int:
        return duration if header_version else duration % (1 << 32)

    track = box(
        b"trak",
        timing_header(b"tkhd", 0, header_duration(tkhd_version), tkhd_version)
        + (box(b"edts", box(b"elst", payload)) if edit_list else b"")
        + box(
            b"mdia",
            timing_header(b"mdhd", scale, media_duration, version)
            + box(b"hdlr", b"\0" * 8 + b"soun")
            + (box(b"minf", box(b"stbl", sample_timing)) if sample_timing else b""),
        ),
    )
    return (
        box(b"ftyp")
        + box(
            b"moov",
            timing_header(b"mvhd", movie_scale, header_duration(mvhd_version), mvhd_version)
            + track,
        )
        + box(b"mdat", b"unchanged samples")
    )


class BoxTests(unittest.TestCase):
    def write_mp4(self, content: bytes) -> Path:
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as temporary:
            temporary.write(content)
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

    def test_gopro_detection_in_udta(self) -> None:
        gopro = box(b"udta", box(b"FIRM", b"HD8.01") + box(b"GPMF", b"DEVC"))
        path = self.write_mp4(box(b"ftyp") + box(b"moov", box(b"mvhd") + gopro) + box(b"mdat"))
        self.assertTrue(MP4.detects_gopro(path))
        self.assertFalse(MP4.detects_xiaomi(path))
        self.assertTrue(MP4.detects_camera_atoms(path))
        plain = box(b"udta", box(b"FIRM", b"HD8.01"))
        path = self.write_mp4(box(b"ftyp") + box(b"moov", box(b"mvhd") + plain) + box(b"mdat"))
        self.assertFalse(MP4.detects_gopro(path))
        self.assertFalse(MP4.detects_camera_atoms(path))

    def test_track_headers_restore_volume_and_language_through_track_map(self) -> None:
        def trak(volume: int, language: int) -> bytes:
            tkhd = box(b"tkhd", bytes(36) + volume.to_bytes(2, "big") + bytes(46))
            mdhd = box(b"mdhd", bytes(20) + language.to_bytes(2, "big") + bytes(2))
            return box(b"trak", tkhd + box(b"mdia", mdhd))

        def mp4(*tracks: bytes) -> Path:
            return self.write_mp4(box(b"ftyp") + box(b"moov", box(b"mvhd") + b"".join(tracks)))

        source = mp4(trak(0x0064, 0), trak(0, 0), trak(0x0100, 0x55C4))
        target = mp4(trak(0x0100, 0x15C7), trak(0, 0x15C7))
        track_map = {1: 1, 3: 2}
        errors = MP4.compare_track_headers(source, target, track_map)
        self.assertEqual(len(errors), 4)
        self.assertIn("Track 1 volume differs: 0x0064 -> 0x0100", errors)
        MP4.restore_track_headers(source, target, track_map)
        self.assertEqual(MP4.track_header_values(target), ((0x0064, 0), (0x0100, 0x55C4)))
        self.assertEqual(MP4.compare_track_headers(source, target, track_map), [])
        with self.assertRaisesRegex(CORE.MediaError, "track count differs"):
            MP4.restore_track_headers(source, target)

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

    def test_audio_edits_and_derived_durations_are_restored_without_moving_samples(self) -> None:
        for version in (0, 1):
            with self.subTest(version=version):
                source_bytes = audio_timing_file(
                    ((2163, -1, 1, 0), (6000, 2112, 1, 0)), version=version
                )
                source = self.write_mp4(source_bytes)
                target = self.write_mp4(
                    audio_timing_file(((51, -1, 1, 0), (8112, 0, 1, 0)), version=version)
                )
                # Generated header properties must stay with the output.
                mvhd = MP4.direct_boxes(MP4.mp4_layout(target), "mvhd")[0]
                with target.open("r+b") as stream:
                    stream.seek(mvhd.payload_offset + 4)
                    stream.write(b"TEST")
                expected = bytearray(source_bytes)
                expected[mvhd.payload_offset + 4 : mvhd.payload_offset + 8] = b"TEST"
                before = MP4.mp4_layout(target)
                MP4.restore_audio_edit_lists(source, target)
                self.assertEqual(target.read_bytes(), expected)
                self.assertEqual(source.read_bytes(), source_bytes)
                self.assertEqual(MP4.mp4_layout(target), before)
                self.assertEqual(MP4.movie_timescale(target), 48000)

    def test_audio_edit_restoration_refuses_incompatible_timelines_before_writing(self) -> None:
        source = self.write_mp4(audio_timing_file(((2163, -1, 1, 0), (6000, 2112, 1, 0))))
        variants = (
            audio_timing_file(((51, -1, 1, 0), (8112, 0, 1, 0)), scale=44100),
            audio_timing_file(((51, -1, 1, 0), (8112, 0, 1, 0)), media_duration=8191),
            audio_timing_file(((51, -1, 1, 0), (8112, 0, 1, 0)), movie_scale=1000),
            audio_timing_file(((8163, 0, 1, 0),)),
            audio_timing_file(((51, -1, 1, 0), (8112, 0, 1, 0)), version=1),
        )
        for content in variants:
            with self.subTest(content=content):
                target = self.write_mp4(content)
                with self.assertRaises(CORE.MediaError):
                    MP4.restore_audio_edit_lists(source, target)
                self.assertEqual(target.read_bytes(), content)

    def test_audio_edit_restoration_refuses_missing_edits_and_overflows_before_writing(
        self,
    ) -> None:
        long_edit = ((1 << 32, 0, 1, 0),)
        timing = box(b"stts", struct.pack(">IIII", 0, 1, 8, 1024))
        cases = (
            (
                "output edit list is missing",
                audio_timing_file(((8163, 0, 1, 0),)),
                audio_timing_file(((8163, 0, 1, 0),), edit_list=False),
            ),
            (
                "media duration overflows",
                audio_timing_file(
                    ((8163, 0, 1, 0),), media_duration=1 << 32, sample_timing=timing, version=1
                ),
                audio_timing_file(((8163, 0, 1, 0),), sample_timing=timing),
            ),
            (
                "track duration overflows",
                audio_timing_file(long_edit, version=1),
                audio_timing_file(long_edit, version=1, tkhd_version=0),
            ),
            (
                "movie duration overflows",
                audio_timing_file(long_edit, version=1),
                audio_timing_file(long_edit, version=1, mvhd_version=0),
            ),
        )
        for message, source_bytes, target_bytes in cases:
            with self.subTest(message=message):
                source = self.write_mp4(source_bytes)
                target = self.write_mp4(target_bytes)
                with self.assertRaisesRegex(CORE.MediaError, message):
                    MP4.restore_audio_edit_lists(source, target)
                self.assertEqual(target.read_bytes(), target_bytes)

    def test_audio_edit_restoration_preserves_duration_header_with_identical_sample_timing(
        self,
    ) -> None:
        timing = box(b"stts", struct.pack(">IIII", 0, 1, 8, 1024))
        for version in (0, 1):
            with self.subTest(version=version):
                source_bytes = audio_timing_file(
                    ((2163, -1, 1, 0), (6000, 2112, 1, 0)),
                    media_duration=8262,
                    sample_timing=timing,
                    version=version,
                )
                source = self.write_mp4(source_bytes)
                target = self.write_mp4(
                    audio_timing_file(
                        ((51, -1, 1, 0), (8112, 0, 1, 0)),
                        media_duration=8192,
                        sample_timing=timing,
                        version=version,
                    )
                )
                MP4.restore_audio_edit_lists(source, target)
                self.assertEqual(target.read_bytes(), source_bytes)
                self.assertEqual(source.read_bytes(), source_bytes)

    def test_audio_duration_restoration_rejects_different_sample_timing_before_writing(
        self,
    ) -> None:
        timing = box(b"stts", struct.pack(">IIII", 0, 1, 8, 1024))
        source = self.write_mp4(
            audio_timing_file(
                ((2163, -1, 1, 0), (6000, 2112, 1, 0)),
                media_duration=8262,
                sample_timing=timing,
            )
        )
        for target_timing in (
            box(b"stts", struct.pack(">IIIIII", 0, 2, 4, 1000, 4, 1048)),
            timing + box(b"ctts", struct.pack(">IIII", 0, 1, 8, 1)),
            timing + timing,
            b"",
        ):
            with self.subTest(target_timing=target_timing):
                content = audio_timing_file(
                    ((51, -1, 1, 0), (8112, 0, 1, 0)),
                    media_duration=8192,
                    sample_timing=target_timing,
                )
                target = self.write_mp4(content)
                with self.assertRaises(CORE.MediaError):
                    MP4.restore_audio_edit_lists(source, target)
                self.assertEqual(target.read_bytes(), content)

    def test_audio_edit_restoration_rejects_unsupported_edits(self) -> None:
        target_bytes = audio_timing_file(((51, -1, 1, 0), (8112, 0, 1, 0)))
        variants = (
            ((2163, -1, 0, 0), (6000, 2112, 1, 0)),
            ((2163, -1, 1, 0), (6000, -2, 1, 0)),
            ((2163, 0, 1, 0), (6000, 2112, 1, 0)),
            ((2163, -1, 1, 0), (6000, 2112, 1, 1)),
            ((1, -1, 1, 0), (2, 0, 1, 0), (3, 0, 1, 0)),
        )
        for edits in variants:
            with self.subTest(edits=edits):
                source = self.write_mp4(audio_timing_file(edits))
                target = self.write_mp4(target_bytes)
                with self.assertRaises(CORE.MediaError):
                    MP4.restore_audio_edit_lists(source, target)
                self.assertEqual(target.read_bytes(), target_bytes)

    def test_audio_edit_restoration_rejects_fragmented_media(self) -> None:
        content = audio_timing_file(((2163, -1, 1, 0), (6000, 2112, 1, 0)))
        source = self.write_mp4(content + box(b"moof"))
        target = self.write_mp4(content)
        with self.assertRaisesRegex(CORE.MediaError, "fragmented"):
            MP4.restore_audio_edit_lists(source, target)
        self.assertEqual(target.read_bytes(), content)

    def test_movie_timescale_rejects_invalid_timing_headers(self) -> None:
        for payload in (b"", b"\2" + b"\0" * 35, b"\0" * 16, b"\0" * 36):
            with self.subTest(payload=payload):
                source = self.write_mp4(box(b"moov", box(b"mvhd", payload)))
                with self.assertRaises(CORE.MediaError):
                    MP4.movie_timescale(source)

    def test_video_edit_duration_requires_one_contiguous_consistent_edit(self) -> None:
        content = audio_timing_file(((480000, 4000, 1, 0),)).replace(b"soun", b"vide")
        path = self.write_mp4(content)
        self.assertEqual(MP4.video_edit_duration(path), 10.0)
        fragmented = self.write_mp4(content + box(b"moof"))
        self.assertIsNone(MP4.video_edit_duration(fragmented))
        delayed = self.write_mp4(
            audio_timing_file(((2163, -1, 1, 0), (6000, 2112, 1, 0))).replace(b"soun", b"vide")
        )
        self.assertIsNone(MP4.video_edit_duration(delayed))
        track = MP4.direct_boxes(MP4.mp4_layout(path), "trak")[0]
        _, header, _ = MP4._track_edit_boxes(path, track, b"vide")
        with path.open("r+b") as stream:
            stream.seek(header.payload_offset + 20)
            stream.write(struct.pack(">I", 479000))
        self.assertIsNone(MP4.video_edit_duration(path))

    def test_audio_edit_restoration_validates_all_tracks_before_writing(self) -> None:
        source_bytes = audio_timing_file(((2163, -1, 1, 0), (6000, 2112, 1, 0)))
        target_bytes = audio_timing_file(((51, -1, 1, 0), (8112, 0, 1, 0)))
        paths = [self.write_mp4(content) for content in (source_bytes, target_bytes)]
        for path in paths:
            layout = MP4.mp4_layout(path)
            movie = next(box for box in layout.top_level if box.kind == "moov")
            track = MP4.direct_boxes(layout, "trak")[0]
            content = path.read_bytes()
            second_track = bytearray(content[track.offset : track.end])
            if path == paths[1]:
                _, _, mdhd = MP4._track_edit_boxes(path, track)
                struct.pack_into(">I", second_track, mdhd.payload_offset - track.offset + 12, 44100)
            movie_payload = content[movie.payload_offset : movie.end] + second_track
            path.write_bytes(box(b"ftyp") + box(b"moov", movie_payload) + box(b"mdat"))
        before = paths[1].read_bytes()
        with self.assertRaises(CORE.MediaError):
            MP4.restore_audio_edit_lists(*paths)
        self.assertEqual(paths[1].read_bytes(), before)

    def test_preservation_arguments_use_container_clocks(self) -> None:
        source = self.write_mp4(audio_timing_file(((8163, 0, 1, 0),)))
        common = ["-copyts", "-avoid_negative_ts", "disabled", "-movie_timescale", "48000"]
        for bases, expected in (
            (("1/600",), [*common, "-video_track_timescale", "600"]),
            (("1/600", "1/600"), [*common, "-video_track_timescale", "600"]),
            (("1/600", "1/90000"), common),
        ):
            with self.subTest(bases=bases):
                data = {"streams": [{"codec_type": "video", "time_base": base} for base in bases]}
                self.assertEqual(VIDEO_ARGS.preservation_timing_arguments(source, data), expected)
        for base in (None, "N/A", "0/600", "-1/600"):
            with self.subTest(base=base), self.assertRaises(CORE.MediaError):
                VIDEO_ARGS.preservation_timing_arguments(
                    source, {"streams": [{"codec_type": "video", "time_base": base}]}
                )
