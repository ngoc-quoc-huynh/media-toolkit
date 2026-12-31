import contextlib
import io
import os
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

import media
import media.cli as MEDIA
import media.core as CORE
import media.metadata as METADATA
import media.operations as OPERATIONS
import media.short as SHORT
import media.video_args as VIDEO_ARGS


class ShortInterfaceTests(unittest.TestCase):
    def test_optional_output_rejects_empty_input(self) -> None:
        for command in ("hevc", "remux"):
            for source in ("",):
                with (
                    self.subTest(command=command, source=source),
                    self.assertRaisesRegex(CORE.MediaError, "Source"),
                ):
                    MEDIA.main([command, source])

    def test_transform_optional_output_dispatch(self) -> None:
        for command in ("hevc", "remux"):
            for relative in (False, True):
                for explicit in (False, True):
                    with (
                        self.subTest(command=command, relative=relative, explicit=explicit),
                        tempfile.TemporaryDirectory(dir=Path.cwd()) as directory,
                        contextlib.redirect_stdout(io.StringIO()),
                    ):
                        root = Path(directory).resolve()
                        source = root / "clip name ⚙️.M4V"
                        source.write_bytes(b"source video")
                        output = root / "custom.mp4" if explicit else root / command / source.name
                        argument = str(source.relative_to(Path.cwd())) if relative else str(source)
                        arguments = [command, argument]
                        if explicit:
                            arguments.append(str(output))
                        arguments.extend(["-g", "51.5,12.25", "-r"])
                        arguments.append("1080p" if command == "hevc" else "-90")

                        def prepare(source, target, **options):
                            self.assertEqual(options["mode"], command)
                            self.assertEqual(
                                options["overrides"], METADATA.Overrides(gps="51.5,12.25")
                            )
                            self.assertEqual(
                                options.get("max_long_edge"), 1920 if command == "hevc" else None
                            )
                            self.assertEqual(
                                options.get("rotation"), None if command == "hevc" else -90
                            )
                            temporary = OPERATIONS.temporary_output(target.path)
                            temporary.write_bytes(b"encoded")
                            return OPERATIONS.PreparedTransform(
                                source, OPERATIONS.file_identity(source), target, temporary, 12, 7
                            )

                        with (
                            mock.patch.object(OPERATIONS, "prepare_transform", side_effect=prepare),
                            mock.patch.object(
                                OPERATIONS,
                                "probe",
                                return_value={"streams": [{"codec_type": "video"}]},
                            ),
                            mock.patch.object(OPERATIONS, "validated_stream_rotation"),
                            mock.patch.object(OPERATIONS, "validate_display_matrix"),
                        ):
                            self.assertEqual(MEDIA.main(arguments), 0)
                        self.assertTrue(output.is_file())
                        self.assertEqual(output.read_bytes(), b"encoded")
                        self.assertEqual(source.read_bytes(), b"source video")
                        if explicit:
                            self.assertFalse((root / command).exists())

    def test_generated_transform_outputs_retain_path_safety(self) -> None:
        for command in ("hevc", "remux"):
            for kind in ("existing", "symlink", "hardlink"):
                for force in (False, True):
                    with (
                        self.subTest(command=command, kind=kind, force=force),
                        tempfile.TemporaryDirectory() as directory,
                    ):
                        source = Path(directory) / "clip.mp4"
                        output = Path(directory) / command / "clip.mp4"
                        output.parent.mkdir()
                        source.write_bytes(b"source")
                        if kind == "existing":
                            output.write_bytes(b"existing")
                        elif kind == "symlink":
                            output.symlink_to(source)
                        else:
                            os.link(source, output)
                        arguments = [command, str(source)]
                        if force:
                            arguments.append("--force")
                        if kind == "existing" and force:
                            targets = []

                            def validate(source_value, output_value, **kwargs):
                                kwargs.pop("max_long_edge", None)
                                kwargs.setdefault("rotation", None)
                                targets.append(
                                    OPERATIONS.validate_transform_request(
                                        source_value, output_value, **kwargs
                                    )[1]
                                )

                            with mock.patch.object(MEDIA, "transform", side_effect=validate):
                                self.assertEqual(MEDIA.main(arguments), 0)
                            self.assertEqual(targets[0].path, output.resolve())
                            self.assertIsNotNone(targets[0].identity)
                        else:
                            message = {
                                "existing": "Output already exists",
                                "symlink": "symbolic-link output",
                                "hardlink": "different files",
                            }[kind]
                            with self.assertRaisesRegex(CORE.MediaError, message):
                                MEDIA.main(arguments)
                        self.assertEqual(source.read_bytes(), b"source")
                        self.assertEqual(
                            output.read_bytes(), b"existing" if kind == "existing" else b"source"
                        )

    def test_version_uses_package_version(self) -> None:
        with (
            contextlib.redirect_stdout(io.StringIO()) as stdout,
            self.assertRaisesRegex(SystemExit, "0"),
        ):
            MEDIA.main(["--version"])
        self.assertEqual(stdout.getvalue(), f"Media Toolkit {media.__version__}\n")

    def test_package_declares_only_media_entrypoint(self) -> None:
        project = Path(__file__).resolve().parents[1]
        pyproject = (project / "pyproject.toml").read_text()
        scripts = pyproject.split("[project.scripts]", 1)[1].split("[", 1)[0].strip()
        self.assertEqual(scripts, 'media = "media.cli:entrypoint"')

    def test_package_uses_runtime_version_for_wheel_metadata(self) -> None:
        project = Path(__file__).resolve().parents[1]
        pyproject = tomllib.loads((project / "pyproject.toml").read_text())
        self.assertNotIn("version", pyproject["project"])
        self.assertEqual(pyproject["project"]["dynamic"], ["version"])
        self.assertEqual(
            pyproject["tool"]["setuptools"]["dynamic"]["version"],
            {"attr": "media.__version__"},
        )

    def test_tag_aliases_are_repeatable(self) -> None:
        short_args = SHORT.build_parser().parse_args(["image.jpg", "--tag", "one", "--tags", "two"])
        self.assertEqual(short_args.tag, ["one", "two"])

    def test_all_edit_options_have_short_forms(self) -> None:
        args = SHORT.build_parser().parse_args(
            [
                "image.jpg",
                "-g",
                "51.5,12.25",
                "-d",
                "2026-09-11",
                "-x",
                "old",
                "-r",
                "0",
            ]
        )
        self.assertEqual(args.gps, "51.5,12.25")
        self.assertEqual(args.date, "2026-09-11")
        self.assertEqual(args.tagremove, ["old"])
        self.assertEqual(args.rotate, 0)

        edit_clear = SHORT.build_parser().parse_args(["image.jpg", "-C"])
        self.assertTrue(edit_clear.tagsclear)
        edit_replace = SHORT.build_parser().parse_args(["image.jpg", "-T", "one", "-T", "two"])
        self.assertEqual(edit_replace.tagsreplace, ["one", "two"])

        for command in ("remux", "hevc"):
            parsed = MEDIA.build_parser().parse_args(
                [command, "input.mp4", "output.mp4", "-g", "51.5,12.25", "-C"]
            )
            self.assertEqual(parsed.gps, "51.5,12.25")
            self.assertTrue(parsed.tagsclear)

    def test_short_tag_edit_aliases_dispatch(self) -> None:
        cases = (
            (["image.jpg", "-x", "one", "-x", "two"], {"tagremove": ["one", "two"]}),
            (["image.jpg", "-T", "one", "-T", "two"], {"tagsreplace": ["one", "two"]}),
            (["image.jpg", "-C"], {"tagsclear": True}),
            (["image.jpg", "--tagsclear"], {"tagsclear": True}),
        )
        for arguments, values in cases:
            with (
                self.subTest(arguments=arguments),
                mock.patch.object(SHORT, "edit_file") as edit_file,
            ):
                SHORT.main(arguments)
            edit_file.assert_called_once_with(
                "image.jpg", METADATA.Overrides(**values), backup=True
            )

    def test_conflicting_short_tag_replacement_inputs_are_rejected(self) -> None:
        for arguments in (
            ["image.jpg", "-t", "old", "-T", "new"],
            ["image.jpg", "-m", "replace", "-t", "old", "-T", "new"],
        ):
            with (
                self.subTest(arguments=arguments),
                contextlib.redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                SHORT.main(arguments)

    def test_edit_subcommand_is_not_available(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            MEDIA.build_parser().parse_args(["edit", "image.jpg", "-C"])

    def test_tagsclear_without_file_edits_current_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            with (
                mock.patch.object(SHORT.Path, "cwd", return_value=directory),
                mock.patch.object(SHORT, "edit_directory") as edit_directory,
            ):
                SHORT.main(["-C"])
        edit_directory.assert_called_once_with(
            directory, METADATA.Overrides(tagsclear=True), backup=True
        )

    def test_media_dispatches_script_style_arguments(self) -> None:
        with mock.patch.object(SHORT, "main") as short_main:
            self.assertEqual(MEDIA.main(["image.jpg", "-t", "context/friends"]), 0)
        short_main.assert_called_once_with(["image.jpg", "-t", "context/friends"])

    def test_existing_folder_is_not_taken_for_a_mistyped_command(self) -> None:
        with (
            tempfile.TemporaryDirectory() as temporary,
            contextlib.chdir(temporary),
            mock.patch.object(SHORT, "main") as short_main,
        ):
            Path("hevcc").mkdir()
            MEDIA.main(["hevcc"])
        short_main.assert_called_once_with(["hevcc"])

    def test_empty_edit_values_are_not_treated_as_inspection(self) -> None:
        self.assertTrue(METADATA.Overrides(gps="").requested)
        with self.assertRaises(CORE.MediaError):
            METADATA.validate_overrides(METADATA.Overrides(gps=""))
        with mock.patch.object(SHORT, "edit_file") as edit_file:
            SHORT.main(["image.jpg", "--gps", ""])
        edit_file.assert_called_once_with("image.jpg", METADATA.Overrides(gps=""), backup=True)

    def test_no_file_edits_current_directory(self) -> None:
        overrides = METADATA.Overrides(gps="51.5,12.25", tagadd=["context/friends"])
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            with (
                mock.patch.object(SHORT.Path, "cwd", return_value=directory),
                mock.patch.object(SHORT, "edit_directory") as edit_directory,
            ):
                SHORT.main(["-g", "51.5,12.25", "-t", "context/friends"])
        edit_directory.assert_called_once_with(directory, overrides, backup=True)

    def test_directory_edit_uses_supported_files_without_recursing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            expected = [directory / "a.jpg", directory / "b.mp4"]
            for path in [*expected, directory / "ignored.txt"]:
                path.write_bytes(b"test")
            nested = directory / "nested"
            nested.mkdir()
            (nested / "nested.jpg").write_bytes(b"test")
            external = directory.parent / f"{directory.name}-external.jpg"
            external.write_bytes(b"external")
            self.addCleanup(external.unlink, missing_ok=True)
            symlink = directory / "linked.jpg"
            with contextlib.suppress(OSError):
                symlink.symlink_to(external)
            overrides = METADATA.Overrides(tagadd=["context/friends"])
            prepared = [
                OPERATIONS.PreparedEdit(path, directory / f".{path.name}.prepared", (0, 0, 0, 0))
                for path in expected
            ]
            with (
                mock.patch.object(OPERATIONS, "prepare_edit", side_effect=prepared) as prepare_edit,
                mock.patch.object(OPERATIONS, "publish_edits") as publish_edits,
            ):
                OPERATIONS.edit_directory(directory, overrides, backup=False)
        self.assertEqual(
            prepare_edit.call_args_list,
            [mock.call(path, overrides) for path in expected],
        )
        publish_edits.assert_called_once_with(prepared)

    def test_convert_subcommand_is_not_available(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            MEDIA.build_parser().parse_args(["convert", "input.mp4", "output.mp4"])

    def test_missing_gps_interfaces_are_removed(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                MEDIA.build_parser().parse_args(["missinggps"])
            with self.assertRaises(SystemExit):
                SHORT.build_parser().parse_args(["--missing-gps"])

    def test_hevc_cli_uses_fixed_quality_and_verify_has_modes(self) -> None:
        remux = MEDIA.build_parser().parse_args(
            [
                "remux",
                "input.mp4",
                "output.mp4",
                "-r",
                "-90",
            ]
        )
        self.assertEqual(remux.rotate, -90)
        reset_rotation = MEDIA.build_parser().parse_args(
            [
                "remux",
                "input.mp4",
                "output.mp4",
                "-r",
                "0",
            ]
        )
        self.assertEqual(reset_rotation.rotate, 0)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            MEDIA.build_parser().parse_args(
                [
                    "remux",
                    "input.mp4",
                    "output.mp4",
                    "--rotate",
                    "45",
                ]
            )
        hevc = MEDIA.build_parser().parse_args(["hevc", "input.mp4", "output.mp4"])
        self.assertFalse(hasattr(hevc, "crf"))
        self.assertFalse(hasattr(hevc, "preset"))
        self.assertEqual(hevc.resolution, "source")
        self.assertIsNone(VIDEO_ARGS.resolution_max_long_edge(hevc.resolution, hevc.maxlongedge))
        hevc_1080p = MEDIA.build_parser().parse_args(
            [
                "hevc",
                "input.mp4",
                "output.mp4",
                "-r",
                "1080p",
            ]
        )
        self.assertEqual(
            VIDEO_ARGS.resolution_max_long_edge(hevc_1080p.resolution, hevc_1080p.maxlongedge),
            1920,
        )
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                MEDIA.build_parser().parse_args(
                    [
                        "hevc",
                        "input.mp4",
                        "output.mp4",
                        "--crf",
                        "22",
                    ]
                )
            with self.assertRaises(SystemExit):
                MEDIA.build_parser().parse_args(
                    [
                        "hevc",
                        "input.mp4",
                        "output.mp4",
                        "--resolution",
                        "1080p",
                        "--maxlongedge",
                        "1920",
                    ]
                )
        verify = MEDIA.build_parser().parse_args(
            [
                "verify",
                "input.mp4",
                "output.mp4",
                "--mode",
                "hevc",
                "--resolution",
                "1080p",
            ]
        )
        self.assertEqual(verify.mode, "hevc")
        self.assertEqual(
            VIDEO_ARGS.resolution_max_long_edge(verify.resolution, verify.maxlongedge),
            1920,
        )
        rotated_verify = MEDIA.build_parser().parse_args(
            [
                "verify",
                "input.mp4",
                "output.mp4",
                "--mode",
                "remux",
                "--rotate",
                "90",
            ]
        )
        self.assertEqual(rotated_verify.rotate, 90)
