"""Each stream, format, and chapter mismatch in probe comparison produces its own error."""

import unittest
from collections.abc import Callable
from typing import Any

import media.video_compare as VIDEO_COMPARE

Probe = dict[str, Any]


def source_probe() -> Probe:
    return {
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "h264",
                "width": 64,
                "height": 48,
                "time_base": "1/1000",
                "duration": "1.0",
                "nb_frames": "30",
                "field_order": "progressive",
            },
            {"codec_type": "audio", "codec_name": "aac", "time_base": "1/48000", "duration": "1.0"},
        ],
        "format": {"duration": "1.0"},
        "chapters": [{"start": 0, "end": 1000, "tags": {"title": "A"}}],
    }


def changed(change: Callable[[Probe], object]) -> Probe:
    probe = source_probe()
    change(probe)
    return probe


def video(probe: Probe) -> dict[str, Any]:
    return probe["streams"][0]


def audio(probe: Probe) -> dict[str, Any]:
    return probe["streams"][1]


MALFORMED_MATRIX = [{"side_data_type": "Display Matrix", "displaymatrix": "junk", "rotation": 90}]

CASES: tuple[tuple[str, str, dict[str, Any], Callable[[Probe], object]], ...] = (
    ("Chapter count differs: 1 -> 2", "remux", {}, lambda p: p["chapters"].append({})),
    ("Chapter 0 data is malformed", "remux", {}, lambda p: p.update(chapters=["bad"])),
    (
        "Chapter 0 end time differs: 1000 -> 999",
        "remux",
        {},
        lambda p: p["chapters"][0].update(end=999),
    ),
    ("Chapter data is malformed", "remux", {}, lambda p: p.update(chapters={"bad": 1})),
    ("Stream count differs: 2 -> 1", "remux", {}, lambda p: p["streams"].pop()),
    (
        "Format start_time differs: None -> 0.5",
        "remux",
        {},
        lambda p: p["format"].update(start_time="0.5"),
    ),
    ("Duration differs: 1.0 -> 2.0", "remux", {}, lambda p: p["format"].update(duration="2.0")),
    (
        "Video dimensions differ: expected (64, 48), got (32, 48)",
        "remux",
        {},
        lambda p: video(p).update(width=32),
    ),
    (
        "Video field order differs: progressive -> tt",
        "remux",
        {},
        lambda p: video(p).update(field_order="tt"),
    ),
    ("Frame count differs: 30 -> 29", "remux", {}, lambda p: video(p).update(nb_frames="29")),
    ("Video frame count is malformed", "remux", {}, lambda p: video(p).update(nb_frames="x")),
    (
        "Displayed orientation differs: (64, 48) -> (48, 64)",
        "verify",
        {},
        lambda p: video(p).update(width=48, height=64),
    ),
    (
        "Stream 1 codec differs: aac -> mp3",
        "remux",
        {},
        lambda p: audio(p).update(codec_name="mp3"),
    ),
    (
        "Stream 0 is not HEVC: h264",
        "hevc",
        {"expected_dimensions": (64, 48)},
        lambda p: None,
    ),
    (
        "Stream 1 type differs: audio -> subtitle",
        "remux",
        {},
        lambda p: audio(p).update(codec_type="subtitle"),
    ),
    (
        "Stream 0 side_data_list differs",
        "remux",
        {},
        lambda p: video(p).update(side_data_list=[{"side_data_type": "Stereo 3D"}]),
    ),
    (
        "Stream 0 non-display side data differs",
        "remux",
        {"expected_rotation": 0},
        lambda p: video(p).update(side_data_list=[{"side_data_type": "Stereo 3D"}]),
    ),
)


class ProbeMismatchTests(unittest.TestCase):
    def test_identical_probes_compare_clean(self) -> None:
        for mode, options in (("remux", {}), ("verify", {}), ("remux", {"expected_rotation": 0})):
            with self.subTest(mode=mode, options=options):
                self.assertEqual(
                    VIDEO_COMPARE.compare_video_probes(
                        source_probe(), source_probe(), mode, **options
                    ),
                    [],
                )

    def test_each_mismatch_is_reported(self) -> None:
        for message, mode, options, change in CASES:
            with self.subTest(message=message):
                errors = VIDEO_COMPARE.compare_video_probes(
                    source_probe(), changed(change), mode, **options
                )
                self.assertIn(message, errors)

    def test_hevc_may_only_state_the_implied_limited_color_range(self) -> None:
        for mode, pixel_format, before, after, accepted in (
            ("hevc", "yuv420p", None, "tv", True),
            ("hevc", "yuv420p", "unknown", "tv", True),
            ("hevc", "yuv420p", None, "pc", False),
            ("hevc", "yuv420p", "pc", "tv", False),
            ("hevc", "gray", None, "tv", False),
            ("remux", "yuv420p", None, "tv", False),
        ):
            with self.subTest(mode=mode, pixel_format=pixel_format, before=before, after=after):
                source, target = source_probe(), source_probe()
                video(source)["pix_fmt"] = pixel_format
                if before is not None:
                    video(source)["color_range"] = before
                video(target)["color_range"] = after
                errors = VIDEO_COMPARE.compare_video_probes(source, target, mode)
                self.assertEqual(not any("color_range" in error for error in errors), accepted)

    def test_malformed_display_matrix_is_reported_not_raised(self) -> None:
        target = changed(lambda p: video(p).update(side_data_list=MALFORMED_MATRIX))
        errors = VIDEO_COMPARE.compare_video_probes(
            source_probe(), target, "remux", expected_rotation=90
        )
        self.assertEqual(errors, ["Malformed video display matrix metadata."])


if __name__ == "__main__":
    unittest.main()
