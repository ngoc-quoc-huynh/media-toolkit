#!/usr/bin/env python3
"""Command-line parsing and orchestration for the media command."""

import argparse
import os
import sys
from collections.abc import Sequence
from contextlib import nullcontext
from pathlib import Path

from .console import BACKUP_HELP, OUTPUT_HELP, status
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
    parser.add_argument("-g", "--gps")
    parser.add_argument(
        "-d", "--date", metavar="DATE", help="capture date/time (YYYY-MM-DD [HH:MM])"
    )
    parser.add_argument(
        "-t",
        "--tag",
        "--tags",
        "--tagadd",
        dest="tagadd",
        action="append",
        default=[],
        metavar="TAG",
    )
    parser.add_argument("-x", "--tagremove", action="append", default=[], metavar="TAG")
    parser.add_argument("-T", "--tagsreplace", action="append", default=[], metavar="TAG")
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
    parser = argparse.ArgumentParser(
        prog="media",
        description="Media Toolkit — manage photo and video metadata and conversions.",
        epilog=OUTPUT_HELP,
    )
    commands = parser.add_subparsers(dest="command", required=True)
    item = commands.add_parser("inspect")
    item.add_argument("file")
    item.add_argument("--all", action="store_true", dest="show_all")
    item.add_argument("--validate", action="store_true")
    item = commands.add_parser("gps")
    item.add_argument("file")
    item = commands.add_parser(
        "validate",
        help="validate archive files and move failures into failed/",
        description=(
            "Check for missing, empty, incomplete, or invalid GPS coordinates, image "
            "extensions, and faststart. Move failures into a local "
            "failed/ subdirectory unless already validating inside a directory named failed."
        ),
    )
    item.add_argument(
        "path",
        nargs="?",
        default=".",
        metavar="FILE_OR_DIRECTORY",
        help="supported file or directory (default: current directory)",
    )
    item.add_argument(
        "--no-move-failed", action="store_true", help="report failures without moving files"
    )
    item = commands.add_parser(
        "fix",
        help="correct image extensions without changing file contents",
        description="Rename mismatched image extensions only; leave file contents, GPS, dates, and videos unchanged.",
    )
    item.add_argument(
        "path",
        nargs="?",
        default=".",
        metavar="FILE_OR_DIRECTORY",
        help="supported image or directory (default: current directory; nonrecursive)",
    )
    item.add_argument(
        "--dry-run", action="store_true", help="preview renames without changing files"
    )
    item = commands.add_parser("gpsset")
    item.add_argument("file")
    item.add_argument("coordinates")
    add_backup_argument(item)
    item = commands.add_parser("dateset")
    item.add_argument("file")
    item.add_argument("capturedate", metavar="DATE", help="capture date/time (YYYY-MM-DD [HH:MM])")
    add_backup_argument(item)
    item = commands.add_parser("tagadd")
    item.add_argument("file")
    item.add_argument("tags", nargs="+")
    add_backup_argument(item)
    item = commands.add_parser("tagremove")
    item.add_argument("file")
    item.add_argument("tags", nargs="+")
    add_backup_argument(item)
    item = commands.add_parser("metadatacopy")
    item.add_argument("source")
    item.add_argument("target")
    add_backup_argument(item)
    item = commands.add_parser(
        "remux",
        description=(
            "Remux videos without re-encoding. Directory batches skip already-faststart videos "
            "unless metadata or rotation changes are requested. "
            "Data tracks FFmpeg cannot copy (e.g. tmcd, GoPro fdsc) are dropped with a warning; "
            "the timecode is rebuilt and verified. "
            "Per-file conversion and verification failures are reported and skipped."
        ),
    )
    item.add_argument(
        "input",
        nargs="?",
        metavar="FILE_OR_DIRECTORY",
        help="video or directory (default: current directory; nonrecursive)",
    )
    item.add_argument(
        "output", nargs="?", help="file input only (default: remux/INPUT filename beside source)"
    )
    item.add_argument(
        "-r",
        "--rotate",
        type=int,
        choices=REMUX_ROTATIONS,
        metavar="DEGREES",
        help="set display rotation without re-encoding (positive is counter-clockwise)",
    )
    item.add_argument("--force", action="store_true")
    add_override_arguments(item)
    item = commands.add_parser(
        "hevc",
        description=(
            "Convert progressive video to HEVC; missing field order is verified by decoding every frame. "
            "Interactive frame scans show counts, elapsed time, percentage and ETA using frame totals or video duration. "
            "Directory batches skip already-HEVC videos that need no downscaling. "
            "Data tracks FFmpeg cannot copy (e.g. tmcd, GoPro fdsc) are dropped with a warning; "
            "the timecode is rebuilt and verified. "
            "Per-file conversion and verification failures are reported and skipped."
        ),
    )
    item.add_argument(
        "input",
        nargs="?",
        metavar="FILE_OR_DIRECTORY",
        help="video or directory (default: current directory; nonrecursive)",
    )
    item.add_argument(
        "output", nargs="?", help="file input only (default: hevc/INPUT filename beside source)"
    )
    hevc_size = item.add_mutually_exclusive_group()
    hevc_size.add_argument(
        "-r",
        "--resolution",
        choices=HEVC_RESOLUTIONS,
        default="source",
        help="output resolution limit (default: source)",
    )
    hevc_size.add_argument("--maxlongedge", type=int, help=argparse.SUPPRESS)
    item.add_argument("--force", action="store_true")
    add_override_arguments(item)
    item = commands.add_parser("verify")
    item.add_argument("source")
    item.add_argument("output")
    item.add_argument("--mode", choices=("auto", "hevc", "remux", "metadata"), default="auto")
    item.add_argument(
        "--rotate",
        type=int,
        choices=REMUX_ROTATIONS,
        metavar="DEGREES",
        help="expected image or remux display rotation",
    )
    verify_size = item.add_mutually_exclusive_group()
    verify_size.add_argument(
        "-r",
        "--resolution",
        choices=HEVC_RESOLUTIONS,
        default="source",
        help="expected HEVC resolution limit (default: source)",
    )
    verify_size.add_argument("--maxlongedge", type=int, help=argparse.SUPPRESS)
    return parser


COMMAND_NAMES = frozenset(
    {
        "inspect",
        "gps",
        "validate",
        "fix",
        "gpsset",
        "dateset",
        "tagadd",
        "tagremove",
        "metadatacopy",
        "remux",
        "hevc",
        "verify",
    }
)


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
                raise MediaError("OUTPUT is only supported with a file input.")
            transform_directory(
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
            return 0
        if args.output is None:
            source = require_file(source, "Source")
            if media_kind(source) != "video":
                raise MediaError("FFmpeg transformations support videos only.")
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


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] in COMMAND_NAMES:
        return command_main(arguments)
    if arguments == ["--update"]:
        update()
        return 0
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
