#!/usr/bin/env python3
"""Command-line parsing and orchestration for the media command."""

import argparse
import difflib
import os
import sys
from collections.abc import Sequence
from contextlib import nullcontext
from pathlib import Path

from .console import BACKUP_HELP, COMMANDS, DATE_HELP, OUTPUT_HELP, status
from .core import MediaError, is_link, media_kind, reject_reparse_parents, require_file
from .metadata import Overrides
from .mp4 import REMUX_ROTATIONS
from .operations import (
    default_transform_directory,
    edit_file,
    fix_extensions,
    inspect_file,
    metadata_copy,
    show_gps,
    transform,
    transform_directory,
    validate_archive,
)
from .updates import daily_check, update
from .video import verify_files
from .video_args import HEVC_RESOLUTIONS, resolution_max_long_edge


def add_override_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("-g", "--gps", metavar="LAT,LON", help="set GPS coordinates")
    parser.add_argument("-d", "--date", metavar="DATE", help=DATE_HELP)
    parser.add_argument(
        "-t",
        "--tag",
        "--tags",
        "--tagadd",
        dest="tagadd",
        action="append",
        default=[],
        metavar="TAG",
        help="add a tag",
    )
    parser.add_argument(
        "-x", "--tagremove", action="append", default=[], metavar="TAG", help="remove a tag"
    )
    parser.add_argument(
        "-T",
        "--tagsreplace",
        action="append",
        default=[],
        metavar="TAG",
        help="replace all digiKam tags (repeat for multiple tags)",
    )
    parser.add_argument("-C", "--tagsclear", action="store_true", help="remove all digiKam tags")


def add_backup_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--no-backup", action="store_false", dest="backup", help=BACKUP_HELP)


def overrides_from_args(args: argparse.Namespace) -> Overrides:
    return Overrides(
        gps=getattr(args, "gps", None),
        date=getattr(args, "date", None),
        tagadd=list(getattr(args, "tagadd", [])),
        tagremove=list(getattr(args, "tagremove", [])),
        tagsreplace=list(getattr(args, "tagsreplace", [])),
        tagsclear=bool(getattr(args, "tagsclear", False)),
        rotation=getattr(args, "image_rotation", None),
    )


def build_parser() -> argparse.ArgumentParser:
    def command(name: str, details: str = "") -> argparse.ArgumentParser:
        return commands.add_parser(name, description=f"{COMMANDS[name][1]} {details}")

    parser = argparse.ArgumentParser(
        prog="media",
        description="Media Toolkit — manage photo and video metadata and conversions.",
        epilog=OUTPUT_HELP,
    )
    commands = parser.add_subparsers(dest="command", required=True)
    item = command("inspect")
    item.add_argument("file", metavar="FILE", help="photo or video")
    item.add_argument("--all", action="store_true", dest="show_all", help="show all details")
    item.add_argument(
        "--validate", action="store_true", help="also let ExifTool check the metadata"
    )
    item = command("gps")
    item.add_argument("file", metavar="FILE", help="photo or video")
    item = command(
        "validate",
        "A file fails if its GPS coordinates are missing or broken, if a photo has the wrong "
        "extension, or if a video is not faststart. Files in a folder named failed stay there.",
    )
    item.add_argument(
        "path",
        nargs="?",
        default=".",
        metavar="FILE_OR_FOLDER",
        help="photo, video or folder (default: current folder, without subfolders)",
    )
    item.add_argument("--no-move-failed", action="store_true", help="only list files that fail")
    item = command("fix", "Nothing else changes.")
    item.add_argument(
        "path",
        nargs="?",
        default=".",
        metavar="FILE_OR_FOLDER",
        help="photo or folder (default: current folder, without subfolders)",
    )
    item.add_argument("--dry-run", action="store_true", help="show the new names without renaming")
    item = command("gpsset")
    item.add_argument("file", metavar="FILE", help="photo or video")
    item.add_argument("coordinates", metavar="LAT,LON", help="such as 51.5,12.25")
    add_backup_argument(item)
    item = command("dateset")
    item.add_argument("file", metavar="FILE", help="photo or video")
    item.add_argument("capturedate", metavar="DATE", help=DATE_HELP)
    add_backup_argument(item)
    item = command("tagadd")
    item.add_argument("file", metavar="FILE", help="photo or video")
    item.add_argument("tags", nargs="+", metavar="TAG", help="one or more tags")
    add_backup_argument(item)
    item = command("tagremove")
    item.add_argument("file", metavar="FILE", help="photo or video")
    item.add_argument("tags", nargs="+", metavar="TAG", help="one or more tags")
    add_backup_argument(item)
    item = command("metadatacopy")
    item.add_argument("source", metavar="SOURCE", help="file to copy from")
    item.add_argument("target", metavar="TARGET", help="file to change")
    add_backup_argument(item)
    conversion_help = (
        "If an output already exists, no videos are converted unless you use --force. "
        "If a video fails during conversion, the others continue and the exit code is 1. "
        "Data tracks that cannot be copied, such as GoPro fdsc, are left out with a warning."
    )
    item = command(
        "remux",
        "In a folder, videos that are already faststart are skipped unless you change "
        "their details or rotation. " + conversion_help,
    )
    item.add_argument(
        "input",
        nargs="?",
        metavar="FILE_OR_FOLDER",
        help="video or folder (default: current folder, without subfolders)",
    )
    item.add_argument(
        "output",
        nargs="?",
        metavar="OUTPUT",
        help="new video, only for a single file (default: same name in remux/)",
    )
    item.add_argument(
        "-r",
        "--rotate",
        type=int,
        choices=REMUX_ROTATIONS,
        metavar="DEGREES",
        help="set the rotation: -90 (clockwise), 90, 180 or 0",
    )
    item.add_argument("--force", action="store_true", help="replace an existing output")
    add_override_arguments(item)
    item = command(
        "hevc",
        "In a folder, videos that are already HEVC are skipped unless -r scales them down. "
        + conversion_help,
    )
    item.add_argument(
        "input",
        nargs="?",
        metavar="FILE_OR_FOLDER",
        help="video or folder (default: current folder, without subfolders)",
    )
    item.add_argument(
        "output",
        nargs="?",
        metavar="OUTPUT",
        help="new video, only for a single file (default: same name in hevc/)",
    )
    hevc_size = item.add_mutually_exclusive_group()
    hevc_size.add_argument(
        "-r",
        "--resolution",
        choices=HEVC_RESOLUTIONS,
        default="source",
        help="scale larger videos down to 1080p (default: keep the size)",
    )
    hevc_size.add_argument("--maxlongedge", type=int, help=argparse.SUPPRESS)
    item.add_argument("--force", action="store_true", help="replace an existing output")
    add_override_arguments(item)
    item = command("verify")
    item.add_argument("source", metavar="SOURCE", help="original file")
    item.add_argument("output", metavar="OUTPUT", help="converted or edited file")
    item.add_argument(
        "--mode",
        choices=("auto", "hevc", "remux", "metadata"),
        default="auto",
        help="how the output was made (default: detect it)",
    )
    item.add_argument(
        "--rotate",
        type=int,
        choices=REMUX_ROTATIONS,
        metavar="DEGREES",
        help="rotation you set: -90, 90, 180 or 0",
    )
    verify_size = item.add_mutually_exclusive_group()
    verify_size.add_argument(
        "-r",
        "--resolution",
        choices=HEVC_RESOLUTIONS,
        default="source",
        help="resolution you converted with (default: source)",
    )
    verify_size.add_argument("--maxlongedge", type=int, help=argparse.SUPPRESS)
    return parser


def command_main(argv: Sequence[str]) -> int:
    args = build_parser().parse_args(argv)
    if args.command in {"hevc", "remux"}:
        source = Path(args.input).expanduser() if args.input is not None else Path.cwd()
        if args.input == "":
            raise MediaError("Source must name a video file.")
        reject_reparse_parents(source)
        if is_link(source):
            raise MediaError(f"Refusing a symbolic-link input: {source}")
        if source.is_dir():
            if args.output is not None:
                raise MediaError("OUTPUT only works with a single video, not with a folder.")
            return transform_directory(
                source,
                mode=args.command,
                overrides=overrides_from_args(args),
                force=args.force,
                max_long_edge=(
                    resolution_max_long_edge(args.resolution, args.maxlongedge)
                    if args.command == "hevc"
                    else None
                ),
                rotation=args.rotate if args.command == "remux" else None,
            )
        if args.output is None:
            source = require_file(source, "Source")
            if media_kind(source) != "video":
                raise MediaError(f"Only videos can be converted: {source}")
        output_context = (
            default_transform_directory(source.parent, args.command)
            if args.output is None
            else nullcontext()
        )
        with output_context as output_directory:
            transform(
                source,
                output_directory / source.name if output_directory is not None else args.output,
                mode=args.command,
                overrides=overrides_from_args(args),
                force=args.force,
                max_long_edge=(
                    resolution_max_long_edge(args.resolution, args.maxlongedge)
                    if args.command == "hevc"
                    else None
                ),
                rotation=args.rotate if args.command == "remux" else None,
            )
        return 0
    if args.command == "inspect":
        inspect_file(args.file, show_all=args.show_all, validate=args.validate)
    elif args.command == "gps":
        show_gps(args.file)
    elif args.command == "validate":
        return validate_archive(args.path, move_failed=not args.no_move_failed)
    elif args.command == "fix":
        fix_extensions(args.path, dry_run=args.dry_run)
    elif args.command == "gpsset":
        edit_file(args.file, Overrides(gps=args.coordinates), backup=args.backup)
    elif args.command == "dateset":
        edit_file(args.file, Overrides(date=args.capturedate), backup=args.backup)
    elif args.command == "tagadd":
        edit_file(args.file, Overrides(tagadd=args.tags), backup=args.backup)
    elif args.command == "tagremove":
        edit_file(args.file, Overrides(tagremove=args.tags), backup=args.backup)
    elif args.command == "metadatacopy":
        metadata_copy(args.source, args.target, backup=args.backup)
    elif args.command == "verify":
        verify_files(
            args.source,
            args.output,
            mode=args.mode,
            max_long_edge=resolution_max_long_edge(args.resolution, args.maxlongedge),
            expected_rotation=args.rotate,
        )
    return 0


def reject_unknown_command(name: str) -> None:
    """Every photo and video has an extension, so another word was meant as a command."""
    path = Path(name)
    if name.startswith("-") or path.suffix or path.name != name or os.path.lexists(path):
        return
    similar = difflib.get_close_matches(name.lower(), COMMANDS, n=1)
    hint = (
        f"Did you mean media {similar[0]}?" if similar else "Run media --help to see all commands."
    )
    raise MediaError(f"No command or file named {name}. {hint}")


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] in COMMANDS:
        return command_main(arguments)
    if arguments == ["--update"]:
        update()
        return 0
    if arguments:
        reject_unknown_command(arguments[0])
    from . import short

    short.main(arguments)
    return 0


def entrypoint() -> int:
    try:
        result = main()
        if result == 0 and sys.argv[1:] != ["--update"]:
            daily_check()
        return result
    except BrokenPipeError:
        # Output was closed early (e.g. `media inspect FILE | head`). Point stdout at devnull so
        # the interpreter's final flush cannot fail again, and exit quietly.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 1
    except KeyboardInterrupt:
        converting = sys.argv[1:2] in (["hevc"], ["remux"])
        status(
            "Stopped: "
            + (
                "your original videos are unchanged."
                if converting
                else "the command did not finish."
            ),
            "warning",
            stderr=True,
        )
        # Hide only the traceback. Python then still ends by SIGINT, which stops shell loops.
        sys.excepthook = lambda *_: None
        raise
    except (MediaError, OSError) as error:
        # OSError covers environment failures such as a full disk or missing permissions.
        status(f"Error: {error}", "error", stderr=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(entrypoint())
