import contextlib
import io
import json
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest import mock

from helpers import box, pad_mp4

import media.metadata as METADATA
import media.mp4 as MP4
import media.operations as OPERATIONS
import media.video as VIDEO
import media.video_args as VIDEO_ARGS
import media.video_probe as VIDEO_PROBE
from media.core import MediaError


class VideoIntegrationTests(unittest.TestCase):
    def test_real_frame_scan_reports_progress_without_changing_timings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=64x48:rate=10:duration=0.5",
                    "-c:v",
                    "libx264",
                    str(source),
                ],
                check=True,
            )
            original = source.read_bytes()
            output = io.StringIO()
            output.isatty = lambda: True
            with (
                mock.patch.dict(os.environ, {"TERM": "xterm", "NO_COLOR": "1", "CI": ""}),
                mock.patch("media.console.ansi_supported", return_value=True),
                mock.patch("shutil.get_terminal_size", return_value=os.terminal_size((160, 24))),
                contextlib.redirect_stderr(output),
                contextlib.redirect_stdout(io.StringIO()) as stdout,
            ):
                data, frames = VIDEO.hevc_frame_probe(
                    source, VIDEO.probe(source), label="Scanning output video frames"
                )
            self.assertEqual(
                frames, tuple(VIDEO_PROBE.FrameTiming(i / 10, 0.1, False) for i in range(5))
            )
            self.assertEqual(data["streams"][0]["field_order"], "progressive")
            self.assertIn("Scanning output video frames", output.getvalue())
            self.assertIn("frame 5/5", output.getvalue())
            self.assertIn("100.0%", output.getvalue())
            self.assertEqual(stdout.getvalue(), "")
            self.assertEqual(source.read_bytes(), original)

    def test_threaded_frame_scan_matches_one_thread_and_refuses_damage(self) -> None:
        real_popen = subprocess.Popen
        for encoder in ("libx264", "libx265"):
            with self.subTest(encoder=encoder), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "source.mp4"
                subprocess.run(
                    [
                        *("ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi"),
                        *("-i", "testsrc2=size=320x240:rate=25:duration=2"),
                        *("-c:v", encoder, "-x265-params", "log-level=error", str(source)),
                    ],
                    check=True,
                )

                def one_thread(command: list[str], **options: object) -> subprocess.Popen[str]:
                    threads = command.index("-threads") + 1
                    self.assertEqual(command[threads], "0")
                    command = [*command[:threads], "1", *command[threads + 1 :]]
                    return real_popen(command, **options)

                frames = VIDEO_PROBE.video_frame_timings(source)
                self.assertEqual(len(frames), 50)
                with mock.patch.object(VIDEO_PROBE.subprocess, "Popen", side_effect=one_thread):
                    self.assertEqual(VIDEO_PROBE.video_frame_timings(source), frames)

                packets = VIDEO_PROBE.remux_packet_digests(source, (0,))
                data = bytearray(source.read_bytes())
                middle = data.index(b"mdat") + (data.rindex(b"moov") - data.index(b"mdat")) // 2
                data[middle : middle + 4000] = bytes(255 - n for n in data[middle : middle + 4000])
                source.write_bytes(data)
                self.assertNotEqual(VIDEO_PROBE.remux_packet_digests(source, (0,)), packets)
                with self.assertRaisesRegex(MediaError, "Could not reliably decode"):
                    VIDEO_PROBE.video_frame_timings(source)

    def test_conversions_preserve_audio_duration_header_beyond_sample_table_total(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.mov"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=64x48:rate=10:duration=0.5",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:sample_rate=48000:duration=0.5",
                    "-vf",
                    "setparams=range=tv:colorspace=bt709:color_trc=bt709:color_primaries=bt709",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    str(source),
                ],
                check=True,
            )
            track = MP4.direct_boxes(MP4.mp4_layout(source), "trak")[1]
            _, _, media = MP4._track_edit_boxes(source, track)
            scale, duration, offset, width = MP4._timing_header(source, media)
            with source.open("r+b") as stream:
                stream.seek(offset)
                stream.write((duration + 70).to_bytes(width, "big"))
            pad_mp4(source)
            original = source.read_bytes()
            packets = VIDEO.remux_packet_digests(source, (1,))
            for mode in ("hevc", "remux"):
                with self.subTest(mode=mode):
                    target = Path(directory) / f"{mode}.mp4"
                    OPERATIONS.transform(
                        source, target, mode=mode, overrides=METADATA.Overrides(), force=False
                    )
                    target_track = MP4.direct_boxes(MP4.mp4_layout(target), "trak")[1]
                    _, _, target_media = MP4._track_edit_boxes(target, target_track)
                    self.assertEqual(
                        MP4._timing_header(target, target_media)[:2], (scale, duration + 70)
                    )
                    self.assertEqual(VIDEO.remux_packet_digests(target, (1,)), packets)
                    self.assertEqual(source.read_bytes(), original)

    def test_gopro_conversions_drop_codecless_tracks_and_restore_camera_atoms(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "base.mov"
            source = Path(directory) / "source.mov"
            atom = Path(directory) / "gopro.udta"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=64x48:rate=10:duration=0.5",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:sample_rate=48000:duration=0.5",
                    "-vf",
                    "setparams=range=tv:colorspace=bt709:color_trc=bt709:color_primaries=bt709",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-timecode",
                    "01:02:03:04",
                    str(base),
                ],
                check=True,
            )
            atom.write_bytes(box(b"udta", box(b"FIRM", b"HD8.01") + box(b"GPMF", b"DEVC")))
            edit_arguments = ["mp4edit"]
            if MP4.direct_boxes(MP4.mp4_layout(base), "udta"):
                edit_arguments.extend(["--remove", "moov/udta"])
            edit_arguments.extend(["--insert", f"moov:{atom}", str(base), str(source)])
            subprocess.run(edit_arguments, check=True)
            self.assertTrue(MP4.detects_gopro(source))
            # GoPro-like track headers: quieter audio and undetermined languages.
            with source.open("r+b") as stream:
                for number, track in enumerate(MP4.direct_boxes(MP4.mp4_layout(source), "trak")):
                    volume, language = MP4._track_header_offsets(source, track)
                    stream.seek(language)
                    stream.write(b"\0\0")
                    if number == 1:
                        stream.seek(volume)
                        stream.write((0x0064).to_bytes(2, "big"))
            source_headers = MP4.track_header_values(source)
            self.assertEqual(source_headers[1], (0x0064, 0))
            source_udta = MP4.direct_boxes(MP4.mp4_layout(source), "udta")[0]
            source_streams = VIDEO.probe(source)["streams"]
            self.assertEqual(
                [stream.get("codec_name") for stream in source_streams], ["h264", "aac", None]
            )
            timecode = source_streams[0]["tags"]["timecode"]
            pad_mp4(source)
            original = source.read_bytes()
            for mode in ("hevc", "remux"):
                with self.subTest(mode=mode), contextlib.redirect_stderr(io.StringIO()) as stderr:
                    target = Path(directory) / f"{mode}.mp4"
                    OPERATIONS.transform(
                        source, target, mode=mode, overrides=METADATA.Overrides(), force=False
                    )
                    streams = VIDEO.probe(target)["streams"]
                    self.assertEqual(streams[0]["tags"]["timecode"], timecode)
                    self.assertEqual(
                        [stream.get("codec_name") for stream in streams[:2]],
                        ["hevc" if mode == "hevc" else "h264", "aac"],
                    )
                    self.assertIn(
                        "Left out data tracks that cannot be copied: #2 tmcd", stderr.getvalue()
                    )
                    self.assertEqual(MP4.track_header_values(target), source_headers)
                    target_udta = MP4.direct_boxes(MP4.mp4_layout(target), "udta")[0]
                    self.assertEqual(
                        MP4.box_hash(target, target_udta), MP4.box_hash(source, source_udta)
                    )
                    self.assertEqual(source.read_bytes(), original)
                    # FFmpeg's default audio volume must fail verification, not pass silently.
                    target_audio = MP4.direct_boxes(MP4.mp4_layout(target), "trak")[1]
                    with target.open("r+b") as stream:
                        stream.seek(MP4._track_header_offsets(target, target_audio)[0])
                        stream.write((0x0100).to_bytes(2, "big"))
                    with self.assertRaisesRegex(
                        MediaError, r"Track 2 volume differs: 0x0064 -> 0x0100"
                    ):
                        VIDEO.verify_files(source, target, mode=mode)

    def test_directory_transforms_preserve_synthetic_videos_and_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "a.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=s=64x48:r=10:d=0.5",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=0.5",
                    "-vf",
                    "setparams=range=tv:colorspace=bt709:color_trc=bt709:color_primaries=bt709",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    str(source),
                ],
                check=True,
            )
            pad_mp4(source)
            second = root / "b.mp4"
            shutil.copy2(source, second)
            invalid = root / "broken.mp4"
            invalid.write_bytes(b"invalid media")
            originals = {path: path.read_bytes() for path in (source, second)}
            packets = VIDEO.remux_packet_digests(source, (0, 1))
            for mode in ("remux", "hevc"):
                with self.subTest(mode=mode):
                    overrides = METADATA.Overrides(date="2026-08-19 14:05")
                    OPERATIONS.transform_directory(
                        root, mode=mode, overrides=overrides, force=False
                    )
                    self.assertFalse((root / mode / invalid.name).exists())
                    self.assertEqual(invalid.read_bytes(), b"invalid media")
                    for path, original in originals.items():
                        output = root / mode / path.name
                        self.assertEqual(path.read_bytes(), original)
                        self.assertEqual(
                            VIDEO.compare_metadata(
                                path,
                                output,
                                overrides,
                                mode,
                                expected_dimensions=(64, 48) if mode == "hevc" else None,
                            ),
                            [],
                        )
                        if mode == "remux":
                            self.assertEqual(VIDEO.remux_packet_digests(output, (0, 1)), packets)
                        else:
                            self.assertLess(output.stat().st_size, path.stat().st_size)
                            self.assertEqual(
                                VIDEO.probe(output)["streams"][0]["codec_name"], "hevc"
                            )
            self.assertFalse(list(root.rglob(".*.media-*")))

    def test_mov_conversions_preserve_delayed_aac_priming_and_variable_video_timing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mov"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=64x48:rate=60:duration=0.1",
                    "-itsoffset",
                    "0.0224",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:sample_rate=48000:duration=0.5",
                    "-filter:v",
                    "setpts=N/(60*TB)+if(gte(N\\,3)\\,0.1/TB\\,0),"
                    "setparams=range=tv:colorspace=bt709:color_trc=bt709:color_primaries=bt709",
                    "-fps_mode",
                    "vfr",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-movie_timescale",
                    "48000",
                    "-video_track_timescale",
                    "600",
                    str(source),
                ],
                check=True,
            )
            # Model Apple's edit list: positive presentation delay combined
            # with 2112 samples of AAC priming in the same copied track.
            audio_track = MP4.direct_boxes(MP4.mp4_layout(source), "trak")[1]
            edits = next(
                child
                for child in MP4.read_boxes(source, audio_track.payload_offset, audio_track.end)
                if child.kind == "edts"
            )
            edit = MP4.read_boxes(source, edits.payload_offset, edits.end)[0]
            with source.open("r+b") as stream:
                stream.seek(edit.payload_offset)
                version, count, delay, empty, rate, fraction, duration, start, _, _ = struct.unpack(
                    ">IIIihhIihh", stream.read(32)
                )
                self.assertEqual(
                    (version, count, empty, rate, fraction, start), (0, 2, -1, 1, 0, 0)
                )
                self.assertGreater(delay, 0)
                stream.seek(edit.payload_offset + 8)
                stream.write(
                    struct.pack(">IihhIihh", delay + 2112, -1, 1, 0, duration - 2112, 2112, 1, 0)
                )
            pad_mp4(source)
            source_bytes = source.read_bytes()
            source_probe = VIDEO.probe(source)
            source_packets = VIDEO.remux_packet_digests(source, (1,))
            self.assertEqual(source_probe["streams"][0]["time_base"], "1/600")
            self.assertGreater(float(source_probe["streams"][1]["start_time"]), 0.044)
            for mode in ("remux", "hevc"):
                for extension in (".mov", ".mp4"):
                    with self.subTest(mode=mode, extension=extension):
                        output = Path(temporary) / f"{mode}{extension}"
                        OPERATIONS.transform(
                            source, output, mode=mode, overrides=METADATA.Overrides(), force=False
                        )
                        output_probe = VIDEO.probe(output)
                        self.assertEqual(output_probe["streams"][0]["time_base"], "1/600")
                        self.assertEqual(VIDEO.remux_packet_digests(output, (1,)), source_packets)
                        self.assertEqual(
                            output_probe["streams"][1]["start_time"],
                            source_probe["streams"][1]["start_time"],
                        )
                        self.assertEqual(source.read_bytes(), source_bytes)

    def test_streamed_frame_and_selected_packet_proofs_match_full_probe(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=s=64x48:r=10:d=1",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=1000:duration=1",
                    "-map",
                    "0:v",
                    "-map",
                    "1:a",
                    "-map",
                    "1:a",
                    "-c:v",
                    "libx264",
                    "-c:a",
                    "aac",
                    str(path),
                ],
                check=True,
            )
            result = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_frames",
                    "-show_entries",
                    "frame=best_effort_timestamp_time,duration_time,interlaced_frame:frame_side_data=",
                    "-of",
                    "json",
                    str(path),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            expected = tuple(
                VIDEO_PROBE.FrameTiming(
                    float(frame["best_effort_timestamp_time"]),
                    float(frame["duration_time"]),
                    bool(frame["interlaced_frame"]),
                )
                for frame in json.loads(result.stdout)["frames"]
            )
            self.assertEqual(VIDEO.video_frame_timings(path), expected)
            full = VIDEO.remux_packet_digests(path, (1, 2))
            self.assertTrue(all(item.count > 0 for item in full))
            self.assertEqual(VIDEO.remux_packet_digests(path, (1, 2), stream_specifier="a"), full)
            self.assertEqual(VIDEO.remux_packet_digests(path, (1,)), full[:1])

    def test_remux_sets_rotation_without_reencoding(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
            output = Path(temporary) / "output.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=64x48:rate=1",
                    "-t",
                    "1",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    str(source),
                ],
                check=True,
            )
            tkhd = MP4.video_track_tkhd(source)
            with source.open("r+b") as stream:
                stream.seek(MP4.tkhd_matrix_offset(source, tkhd))
                stream.write(struct.pack(">9i", 0, 65536, 0, -65536, 0, 0, 48 * 65536, 0, 1 << 30))
            OPERATIONS.transform(
                source,
                output,
                mode="remux",
                overrides=METADATA.Overrides(),
                force=False,
                rotation=-90,
            )
            source_probe = VIDEO.probe(source)
            output_probe = VIDEO.probe(output)
            self.assertTrue(
                MP4.rotation_matches(
                    MP4.validated_stream_rotation(VIDEO_PROBE.video_streams(output_probe)[0]),
                    -90,
                )
            )
            VIDEO.verify_files(source, output, mode="remux", expected_rotation=-90)
            self.assertEqual(
                VIDEO.remux_packet_digests(source, VIDEO_PROBE.stream_indexes(source_probe)),
                VIDEO.remux_packet_digests(output, VIDEO_PROBE.stream_indexes(output_probe)),
            )

    def test_already_faststart_remux_copies_file_and_skips_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
            output = Path(temporary) / "output.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=64x48:rate=1",
                    "-t",
                    "1",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    str(source),
                ],
                check=True,
            )
            OPERATIONS.transform(
                source, output, mode="remux", overrides=METADATA.Overrides(), force=False
            )
            self.assertEqual(source.read_bytes(), output.read_bytes())
            original = source.read_bytes()
            OPERATIONS.transform_directory(
                source.parent, mode="remux", overrides=METADATA.Overrides(), force=False
            )
            self.assertEqual(list((source.parent / "remux").iterdir()), [])
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(output.read_bytes(), original)

    def test_non_faststart_mp4_remux_relocates_container_without_packet_rewrite(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
            output = Path(temporary) / "output.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=64x48:rate=5",
                    "-t",
                    "1",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    str(source),
                ],
                check=True,
            )
            self.assertFalse(MP4.mp4_layout(source).faststart)

            with mock.patch.object(
                OPERATIONS, "ffmpeg_run", side_effect=AssertionError("unexpected remux")
            ):
                OPERATIONS.transform(
                    source,
                    output,
                    mode="remux",
                    overrides=METADATA.Overrides(),
                    force=False,
                )

            self.assertTrue(MP4.mp4_layout(output).faststart)
            source_probe = VIDEO.probe(source)
            output_probe = VIDEO.probe(output)
            self.assertEqual(
                VIDEO.remux_packet_digests(source, VIDEO_PROBE.stream_indexes(source_probe)),
                VIDEO.remux_packet_digests(output, VIDEO_PROBE.stream_indexes(output_probe)),
            )

    def test_udta_only_xiaomi_atom_survives_remux(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            base = directory / "base.mp4"
            source = directory / "source.mp4"
            atom = directory / "xiaomi.udta"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=64x48:rate=1",
                    "-t",
                    "1",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    str(base),
                ],
                check=True,
            )
            atom.write_bytes(box(b"udta", box(b"XMiA", b"com.android.synthetic")))
            edit_arguments = ["mp4edit"]
            if MP4.direct_boxes(MP4.mp4_layout(base), "udta"):
                edit_arguments.extend(["--remove", "moov/udta"])
            edit_arguments.extend(["--insert", f"moov:{atom}", str(base), str(source)])
            subprocess.run(edit_arguments, check=True)
            self.assertTrue(MP4.detects_xiaomi(source))
            source_udta = MP4.direct_boxes(MP4.mp4_layout(source), "udta")[0]
            source_bytes = source.read_bytes()
            for name in ("archive", "archive:2026"):
                with self.subTest(directory=name):
                    destination = directory / name
                    destination.mkdir()
                    output = destination / "output.mov"
                    OPERATIONS.transform(
                        source, output, mode="remux", overrides=METADATA.Overrides(), force=False
                    )
                    output_udta = MP4.direct_boxes(MP4.mp4_layout(output), "udta")[0]
                    self.assertEqual(
                        MP4.box_hash(output, output_udta), MP4.box_hash(source, source_udta)
                    )
                    self.assertEqual(source.read_bytes(), source_bytes)
                    self.assertEqual(list(destination.iterdir()), [output])

    def test_hevc_conversion_preserves_audio_and_timing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
            output = Path(temporary) / "output.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=64x48:rate=5",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:sample_rate=48000",
                    "-t",
                    "1",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-filter:v",
                    "setparams=range=tv:colorspace=bt709:color_trc=bt709:color_primaries=bt709",
                    "-c:a",
                    "aac",
                    "-shortest",
                    str(source),
                ],
                check=True,
            )
            pad_mp4(source)
            OPERATIONS.transform(
                source,
                output,
                mode="hevc",
                overrides=METADATA.Overrides(),
                force=False,
                max_long_edge=32,
            )
            streams = VIDEO.probe(output)["streams"]
            self.assertEqual([stream["codec_type"] for stream in streams], ["video", "audio"])
            self.assertEqual(streams[0]["codec_name"], "hevc")
            self.assertEqual(VIDEO_PROBE.effective_dimensions(streams[0]), (32, 24))
            self.assertEqual(
                [streams[0].get(field) for field in VIDEO_ARGS.COLOR_FIELDS],
                ["tv", "bt709", "bt709", "bt709", "left"],
            )
            self.assertEqual(streams[1]["codec_name"], "aac")
            # x265 writes its settings into the video.
            self.assertTrue(b" no-mcstf " in output.read_bytes())
            VIDEO.verify_files(source, output, max_long_edge=32)

    def write_noisy_video(self, path: Path) -> None:
        """A video that becomes larger at the fixed HEVC quality.

        FFmpeg only notices its size limit after every 256 KiB, so this needs incompressible frames.
        """
        subprocess.run(
            [
                *("ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi"),
                *("-i", "testsrc2=size=160x120:rate=25:duration=4"),
                *("-vf", "noise=alls=80:allf=t", "-c:v", "libx264", "-pix_fmt", "yuv420p"),
                *("-crf", "30", str(path)),
            ],
            check=True,
        )

    def test_hevc_encoding_stops_when_the_output_reaches_the_source_size(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary).resolve() / "source.mp4"
            self.write_noisy_video(source)
            original = source.read_bytes()
            encodings = []

            def encode(arguments: list[str], **options: object) -> None:
                real_run(arguments, **options)
                encodings.append(arguments)
                frames = VIDEO.probe(Path(arguments[-1]))["streams"][0]["nb_frames"]
                self.assertLess(int(frames), 100)

            real_run = OPERATIONS.ffmpeg_run
            errors = io.StringIO()
            with (
                mock.patch.object(OPERATIONS, "ffmpeg_run", side_effect=encode),
                mock.patch.object(OPERATIONS, "copy_metadata_with_exiftool") as write_metadata,
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(errors),
            ):
                with self.assertRaisesRegex(
                    MediaError, "HEVC video would not be smaller, so it was not saved"
                ):
                    OPERATIONS.transform(
                        source,
                        source.with_name("output.mp4"),
                        mode="hevc",
                        overrides=METADATA.Overrides(),
                        force=False,
                    )
                OPERATIONS.transform_directory(
                    source.parent, mode="hevc", overrides=METADATA.Overrides(), force=False
                )
            write_metadata.assert_not_called()
            self.assertEqual(len(encodings), 2)
            self.assertRegex(errors.getvalue(), r"Failed: .*HEVC video would not be smaller")
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(
                [path for path in source.parent.rglob("*") if path.is_file()], [source]
            )

    def test_hevc_output_cut_below_the_source_size_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
            self.write_noisy_video(source)
            pad_mp4(source, 1024 * 1024)

            def encode_part(arguments: list[str], **options: object) -> None:
                limit = arguments.index("-fs") + 1
                self.assertEqual(arguments[limit], str(source.stat().st_size))
                real_run([*arguments[:limit], "300000", *arguments[limit + 1 :]], **options)

            real_run = OPERATIONS.ffmpeg_run
            with (
                mock.patch.object(OPERATIONS, "ffmpeg_run", side_effect=encode_part),
                contextlib.redirect_stdout(io.StringIO()),
                self.assertRaisesRegex(MediaError, "frame count differs"),
            ):
                OPERATIONS.transform(
                    source,
                    source.with_name("output.mp4"),
                    mode="hevc",
                    overrides=METADATA.Overrides(),
                    force=False,
                )
            self.assertEqual(list(Path(temporary).iterdir()), [source])

    def test_hevc_accepts_a_source_without_a_color_range(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
            output = Path(temporary) / "output.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=64x48:rate=5",
                    "-t",
                    "1",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    str(source),
                ],
                check=True,
            )
            pad_mp4(source)
            self.assertNotIn("color_range", VIDEO_PROBE.probe(source)["streams"][0])
            OPERATIONS.transform(
                source, output, mode="hevc", overrides=METADATA.Overrides(), force=False
            )
            self.assertEqual(VIDEO_PROBE.probe(output)["streams"][0]["color_range"], "tv")

    def test_hevc_conversion_preserves_variable_frame_timing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
            output = Path(temporary) / "output.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=64x48:rate=30",
                    "-frames:v",
                    "6",
                    "-vf",
                    "setpts=N/(30*TB)+if(gte(N\\,3)\\,0.05/TB\\,0),"
                    "setparams=range=tv:colorspace=bt709:color_trc=bt709:"
                    "color_primaries=bt709",
                    "-fps_mode",
                    "vfr",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-color_range",
                    "tv",
                    "-colorspace",
                    "bt709",
                    "-color_trc",
                    "bt709",
                    "-color_primaries",
                    "bt709",
                    str(source),
                ],
                check=True,
            )
            pad_mp4(source)
            OPERATIONS.transform(
                source, output, mode="hevc", overrides=METADATA.Overrides(), force=False
            )
            source_frames = VIDEO.video_frame_timings(source)
            output_frames = VIDEO.video_frame_timings(output)
            self.assertEqual(
                [frame.timestamp for frame in output_frames],
                [frame.timestamp for frame in source_frames],
            )

    def test_hevc_downscale_allows_hevc_source(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=64x48:rate=5",
                    "-t",
                    "1",
                    "-c:v",
                    "libx265",
                    "-preset",
                    "fast",
                    "-crf",
                    "18",
                    "-pix_fmt",
                    "yuv420p10le",
                    "-tag:v",
                    "hvc1",
                    str(source),
                ],
                check=True,
            )
            pad_mp4(source)
            original_probe = VIDEO.probe
            source_bytes = source.read_bytes()
            for field_order in ("progressive", None, "unknown"):
                with self.subTest(field_order=field_order):
                    output = Path(temporary) / f"output-{field_order}.mp4"

                    def field_order_probe(
                        path: Path, field_order: str | None = field_order
                    ) -> dict:
                        data = original_probe(path)
                        if path == source:
                            stream = VIDEO_PROBE.video_streams(data)[0]
                            if field_order is None:
                                stream.pop("field_order", None)
                            else:
                                stream["field_order"] = field_order
                        return data

                    with (
                        mock.patch.object(VIDEO, "probe", side_effect=field_order_probe),
                        mock.patch.object(OPERATIONS, "probe", side_effect=field_order_probe),
                    ):
                        OPERATIONS.transform(
                            source,
                            output,
                            mode="hevc",
                            overrides=METADATA.Overrides(),
                            force=False,
                            max_long_edge=32,
                        )
                        VIDEO.verify_files(source, output, max_long_edge=32)
                    output_stream = VIDEO_PROBE.video_streams(original_probe(output))[0]
                    self.assertEqual(output_stream["codec_name"], "hevc")
                    self.assertEqual(VIDEO_PROBE.effective_dimensions(output_stream), (32, 24))
                    self.assertEqual(source.read_bytes(), source_bytes)

    def test_scaled_hevc_normalizes_anamorphic_video(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
            output = Path(temporary) / "output.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=96x64:rate=5",
                    "-t",
                    "1",
                    "-vf",
                    "setsar=2/1,setparams=range=tv:colorspace=bt709:"
                    "color_trc=bt709:color_primaries=bt709",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-color_range",
                    "tv",
                    "-colorspace",
                    "bt709",
                    "-color_trc",
                    "bt709",
                    "-color_primaries",
                    "bt709",
                    str(source),
                ],
                check=True,
            )
            pad_mp4(source)
            OPERATIONS.transform(
                source,
                output,
                mode="hevc",
                overrides=METADATA.Overrides(),
                force=False,
                max_long_edge=96,
            )
            source_stream = VIDEO_PROBE.video_stream(VIDEO.probe(source))
            output_stream = VIDEO_PROBE.video_stream(VIDEO.probe(output))
            self.assertIsNotNone(source_stream)
            self.assertIsNotNone(output_stream)
            assert source_stream is not None and output_stream is not None
            self.assertEqual(VIDEO_PROBE.sample_aspect_ratio(source_stream), Fraction(2))
            self.assertEqual(VIDEO_PROBE.effective_dimensions(output_stream), (96, 32))
            self.assertEqual(VIDEO_PROBE.sample_aspect_ratio(output_stream), Fraction(1))
            VIDEO.verify_files(source, output, max_long_edge=96)

    def test_video_remux_preserves_one_gps_representation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.mp4"
            output = Path(temporary) / "output.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=64x48:rate=1",
                    "-t",
                    "1",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    str(source),
                ],
                check=True,
            )
            subprocess.run(
                [
                    "exiftool",
                    "-overwrite_original",
                    "-UserData:GPSCoordinates=51.036703, 12.109936",
                    str(source),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            OPERATIONS.transform(
                source,
                output,
                mode="remux",
                overrides=METADATA.Overrides(),
                force=False,
            )
            source_metadata = METADATA.exif_json(source)
            output_metadata = METADATA.exif_json(output)
            self.assertEqual(
                METADATA.gps_groups(output_metadata), METADATA.gps_groups(source_metadata)
            )
