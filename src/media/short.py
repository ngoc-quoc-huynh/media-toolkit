"""Direct script-style metadata interface for the media command."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

from . import __version__
from .metadata import Overrides
from .operations import edit_directory, edit_file, inspect_file, metadata_copy


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="media",
        description="Inspect or edit media directly, using the former Zsh helper style.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""specialized commands:
  media inspect FILE [--all] [--validate]
  media gps FILE
  media validate [FILE_OR_DIRECTORY]
  media edit FILE [metadata options]
  media metadatacopy SOURCE TARGET
  media remux INPUT OUTPUT [options]
  media hevc INPUT OUTPUT [options]
  media verify SOURCE OUTPUT""",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("file", nargs="?")
    parser.add_argument("-g", "--gps")
    parser.add_argument(
        "-d", "--date", metavar="DATE",
        help="capture date/time (YYYY-MM-DD [HH:MM])",
    )
    parser.add_argument("-t", "--tag", "--tags", action="append", default=[])
    parser.add_argument("-m", "--tag-mode", choices=("append", "replace"))
    parser.add_argument("-c", "--copy-meta", nargs=2, metavar=("SOURCE", "TARGET"))
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.tag_mode and not args.tag:
        parser.error("--tag-mode requires at least one --tag")
    editing = args.gps is not None or args.date is not None or bool(args.tag)
    selected = sum((args.copy_meta is not None, args.file is not None))
    if selected > 1:
        parser.error("choose only one file or --copy-meta")
    if args.copy_meta:
        if editing:
            parser.error("--copy-meta cannot be combined with metadata changes")
        metadata_copy(*args.copy_meta)
        return 0
    if args.file is None:
        if not editing:
            parser.error("provide a file or metadata changes for the current directory")
        overrides = Overrides(
            gps=args.gps,
            date=args.date,
            tagsreplace=args.tag if args.tag_mode == "replace" else [],
            tagadd=args.tag if args.tag_mode != "replace" else [],
        )
        edit_directory(Path.cwd(), overrides)
        return 0
    if not editing:
        inspect_file(args.file, show_all=False, validate=False)
        return 0
    edit_file(
        args.file,
        Overrides(
            gps=args.gps,
            date=args.date,
            tagsreplace=args.tag if args.tag_mode == "replace" else [],
            tagadd=args.tag if args.tag_mode != "replace" else [],
        ),
    )
    return 0
