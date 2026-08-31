#!/usr/bin/env python3
"""Command-line parsing and orchestration for the media command."""

from __future__ import annotations

import argparse
import sys
from typing import Sequence

from .console import OUTPUT_HELP, status
from .core import MediaError
from .metadata import IMAGE_ROTATIONS, Overrides
from .mp4 import REMUX_ROTATIONS
from .operations import (
    edit_file,
    fix_extensions,
    inspect_file,
    metadata_copy,
    show_gps,
    transform,
    validate_archive,
)
from .video import HEVC_RESOLUTIONS, resolution_max_long_edge, verify_files


def add_override_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--gps")
    parser.add_argument("--date", metavar="DATE", help="capture date/time (YYYY-MM-DD [HH:MM])")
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
    parser.add_argument("--tagremove", action="append", default=[], metavar="TAG")
    parser.add_argument("--tagsreplace", action="append", default=[], metavar="TAG")


def overrides_from_args(args: argparse.Namespace) -> Overrides:
    return Overrides(
        gps=getattr(args, "gps", None),
        date=getattr(args, "date", None),
        tagadd=list(getattr(args, "tagadd", [])),
        tagremove=list(getattr(args, "tagremove", [])),
        tagsreplace=list(getattr(args, "tagsreplace", [])),
        rotation=getattr(args, "image_rotation", None),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="media",
        description="Safely manage photo/video metadata and conversions.",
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
        "validate", help="check GPS, filename timestamps, image extensions, and faststart"
    )
    item.add_argument(
        "path",
        nargs="?",
        default=".",
        metavar="FILE_OR_DIRECTORY",
        help="supported file or directory (default: current directory)",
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
    item = commands.add_parser("edit")
    item.add_argument("file")
    add_override_arguments(item)
    item.add_argument(
        "-r",
        "--rotate",
        dest="image_rotation",
        type=int,
        choices=IMAGE_ROTATIONS,
        metavar="DEGREES",
        help="set absolute image display rotation without re-encoding (positive is counter-clockwise)",
    )
    item = commands.add_parser("gpsset")
    item.add_argument("file")
    item.add_argument("coordinates")
    item = commands.add_parser("dateset")
    item.add_argument("file")
    item.add_argument("capturedate", metavar="DATE", help="capture date/time (YYYY-MM-DD [HH:MM])")
    item = commands.add_parser("tagadd")
    item.add_argument("file")
    item.add_argument("tags", nargs="+")
    item = commands.add_parser("tagremove")
    item.add_argument("file")
    item.add_argument("tags", nargs="+")
    item = commands.add_parser("metadatacopy")
    item.add_argument("source")
    item.add_argument("target")
    item = commands.add_parser("remux")
    item.add_argument("input")
    item.add_argument("output")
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
        description="Convert progressive video to HEVC; missing field order is verified by decoding every frame.",
    )
    item.add_argument("input")
    item.add_argument("output")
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
        "edit",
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
    if args.command == "inspect":
        inspect_file(args.file, show_all=args.show_all, validate=args.validate)
    elif args.command == "gps":
        show_gps(args.file)
    elif args.command == "validate":
        return validate_archive(args.path)
    elif args.command == "fix":
        fix_extensions(args.path, dry_run=args.dry_run)
    elif args.command == "edit":
        edit_file(args.file, overrides_from_args(args))
    elif args.command == "gpsset":
        edit_file(args.file, Overrides(gps=args.coordinates))
    elif args.command == "dateset":
        edit_file(args.file, Overrides(date=args.capturedate))
    elif args.command == "tagadd":
        edit_file(args.file, Overrides(tagadd=args.tags))
    elif args.command == "tagremove":
        edit_file(args.file, Overrides(tagremove=args.tags))
    elif args.command == "metadatacopy":
        metadata_copy(args.source, args.target)
    elif args.command == "remux":
        transform(
            args.input,
            args.output,
            mode="remux",
            overrides=overrides_from_args(args),
            force=args.force,
            rotation=args.rotate,
        )
    elif args.command == "hevc":
        transform(
            args.input,
            args.output,
            mode="hevc",
            overrides=overrides_from_args(args),
            force=args.force,
            max_long_edge=resolution_max_long_edge(args.resolution, args.maxlongedge),
        )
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
    from . import short

    short.main(arguments)
    return 0


def entrypoint() -> int:
    try:
        return main()
    except MediaError as error:
        status(f"Error: {error}", "error", stderr=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(entrypoint())
