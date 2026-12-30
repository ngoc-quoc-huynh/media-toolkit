import unittest
from pathlib import Path
from unittest import mock

import media.core as CORE
import media.metadata as METADATA
import media.video as VIDEO


class MetadataTests(unittest.TestCase):
    def test_gps_accepts_decimal_coordinates(self) -> None:
        self.assertEqual(METADATA.parse_gps("51.036703, 12.109936"), ("51.036703", "12.109936"))
        self.assertEqual(METADATA.parse_gps("-0,180"), ("0", "180"))

    def test_gps_rejects_invalid_ranges(self) -> None:
        for value in ("91,0", "0,-181", "1", "nan,2"):
            with self.subTest(value=value), self.assertRaises(CORE.MediaError):
                METADATA.parse_gps(value)

    def test_date_accepts_an_optional_time(self) -> None:
        self.assertEqual(METADATA.parse_date("2026-08-19"), "2026-08-19")
        self.assertEqual(METADATA.parse_date("2026-08-19 14:05"), "2026-08-19 14:05")
        self.assertEqual(METADATA.exif_capture_date("2026-08-19"), "2026:08:19 12:00:00")
        self.assertEqual(METADATA.exif_capture_date("2026-08-19 14:05"), "2026:08:19 14:05:00")
        for value in (
            "2026-02-30",
            "19-08-2026",
            "2026-8-1",
            "2026-08-19 24:00",
            "2026-08-19 1:02",
            "2026-08-19T14:05",
            "2026-08-19 14:05:00",
        ):
            with self.subTest(value=value), self.assertRaises(CORE.MediaError):
                METADATA.parse_date(value)

    def test_video_date_is_compared_in_utc(self) -> None:
        self.assertTrue(
            METADATA.is_expected_capture_date("2026:08:19 14:00:00+02:00", "2026-08-19", "video")
        )
        self.assertFalse(
            METADATA.is_expected_capture_date("2026:08:19 12:00:00+02:00", "2026-08-19", "video")
        )
        self.assertTrue(
            METADATA.is_expected_capture_date(
                "2026:08:19 16:05:00+02:00", "2026-08-19 14:05", "video"
            )
        )

    def test_video_date_edit_verifies_every_written_representation(self) -> None:
        source = {
            "QuickTime:CreateDate": "2020:01:01 01:02:03",
            "Track1:TrackCreateDate": "2020:01:01 01:02:03",
            "Track1:MediaCreateDate": "2020:01:01 01:02:03",
            "Keys:CreationDate": "2020:01:01 01:02:03+00:00",
        }
        target = {
            "QuickTime:CreateDate": "2026:08:19 14:05:00",
            "Track1:TrackCreateDate": "2020:01:01 01:02:03",
            "Track1:MediaCreateDate": "2020:01:01 01:02:03",
        }
        with (
            mock.patch.object(VIDEO, "exif_json", side_effect=[source, target]),
            mock.patch.object(VIDEO, "probe", return_value={}),
            mock.patch.object(VIDEO, "compare_untouched_data", return_value=[]),
        ):
            errors = VIDEO.compare_metadata(
                Path("source.mp4"),
                Path("target.mp4"),
                METADATA.Overrides(date="2026-08-19 14:05"),
                "edit",
            )
        self.assertIn("Video date representation is missing: CreationDate", errors)
        self.assertIn(
            "Video date differs in TrackCreateDate: 2020:01:01 01:02:03",
            errors,
        )
        self.assertIn(
            "Video date differs in MediaCreateDate: 2020:01:01 01:02:03",
            errors,
        )

    def test_tag_changes_are_ordered_and_deduplicated(self) -> None:
        overrides = METADATA.Overrides(tagremove=["a"], tagadd=["b", "c", "c"])
        METADATA.validate_overrides(overrides)
        self.assertEqual(METADATA.apply_tag_changes(["a", "b"], overrides), ["b", "c"])
        replacement = METADATA.Overrides(tagsreplace=["x/y", "x/y", "z"])
        self.assertEqual(METADATA.apply_tag_changes(["old"], replacement), ["x/y", "z"])
        self.assertEqual(
            METADATA.apply_tag_changes(["a", "b"], METADATA.Overrides(tagsclear=True)), []
        )

    def test_tag_replacement_arguments_use_list_assignment(self) -> None:
        overrides = METADATA.Overrides(tagsreplace=[" events/wedding ", "events/wedding", "x/y"])
        self.assertEqual(
            METADATA.tag_override_arguments(overrides),
            ["-XMP-digiKam:TagsList=events/wedding", "-XMP-digiKam:TagsList=x/y"],
        )
        self.assertEqual(
            METADATA.tag_override_arguments(METADATA.Overrides(tagsclear=True)),
            ["-XMP-digiKam:TagsList="],
        )

    def test_exclusive_tag_operations_are_rejected(self) -> None:
        for overrides in (
            METADATA.Overrides(tagsreplace=["new"], tagadd=["add"]),
            METADATA.Overrides(tagsreplace=["new"], tagremove=["old"]),
            METADATA.Overrides(tagsreplace=["new"], tagsclear=True),
            METADATA.Overrides(tagsclear=True, tagadd=["add"]),
            METADATA.Overrides(tagsclear=True, tagremove=["old"]),
        ):
            with self.subTest(overrides=overrides), self.assertRaises(CORE.MediaError):
                METADATA.validate_overrides(overrides)

    def test_tag_edits_allow_xiaomi_metadata_atoms_to_change(self) -> None:
        baseline = METADATA.AtomBaseline(
            hashes={"meta": "meta-hash", "udta": "udta-hash"},
            gps_groups=frozenset(),
            has_keys_creation_date=False,
        )
        for overrides in (
            METADATA.Overrides(tagadd=["new"]),
            METADATA.Overrides(tagremove=["old"]),
            METADATA.Overrides(tagsreplace=["new"]),
            METADATA.Overrides(tagsclear=True),
        ):
            with self.subTest(overrides=overrides):
                self.assertEqual(
                    METADATA.allowed_final_atom_changes(baseline, overrides),
                    {"meta", "udta"},
                )

    def test_location_update_preserves_non_coordinate_fields(self) -> None:
        original = "(none) Role=shooting Lat=1.0 Lon=2.0 Alt=3.00 Body=earth Notes=keep"
        updated = METADATA.replace_location_coordinates(original, "51.5", "12.25")
        self.assertEqual(
            updated,
            "(none) Role=shooting Lat=51.5 Lon=12.25 Alt=3.00 Body=earth Notes=keep",
        )
