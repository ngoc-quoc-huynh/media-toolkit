"""Default `media` interface, used when the first argument is not a subcommand (see `cli.main`).

README documents its options as primary usage, so renaming or removing one is a breaking change.
"""

import argparse
from collections.abc import Sequence
from pathlib import Path

from . import VERSION_LABEL
from .console import BACKUP_HELP, OUTPUT_HELP
from .metadata import IMAGE_ROTATIONS, Overrides
from .operations import edit_directory, edit_file, inspect_file, metadata_copy


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="media",
        description="Media Toolkit — inspect a file or edit photo and video metadata.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""specialized commands:
  media inspect FILE [--all] [--validate]
  media gps FILE
  media validate [FILE_OR_DIRECTORY] [--no-move-failed]
    Move failures into failed/ unless already inside a directory named failed.
  media fix [FILE_OR_DIRECTORY] [--dry-run]
  media tagadd|tagremove FILE TAG...
  media metadatacopy SOURCE TARGET
  media remux INPUT OUTPUT [options]
  media hevc INPUT OUTPUT [options]
  media verify SOURCE OUTPUT"""
        + "\n\n"
        + OUTPUT_HELP
        + "\nMulti-file edits end with an updated-file count and elapsed time after publication."
        + "\nSet MEDIA_NO_UPDATE_CHECK=1 to turn off the daily check for a new version.",
    )
    parser.add_argument("--version", action="version", version=VERSION_LABEL)
    parser.add_argument(
        "--update", action="store_true", help="check for a new version and install it"
    )
    parser.add_argument("file", nargs="?")
    parser.add_argument("-g", "--gps")
    parser.add_argument(
        "-r",
        "--rotate",
        type=int,
        choices=IMAGE_ROTATIONS,
        metavar="DEGREES",
        help="set absolute image display rotation without re-encoding; requires FILE",
    )
    parser.add_argument(
        "-d",
        "--date",
        metavar="DATE",
        help="capture date/time (YYYY-MM-DD [HH:MM])",
    )
    parser.add_argument("-t", "--tag", "--tags", action="append", default=[])
    parser.add_argument("-x", "--tagremove", action="append", default=[])
    parser.add_argument("-T", "--tagsreplace", action="append", default=[])
    parser.add_argument("-C", "--tagsclear", action="store_true", help="remove all digiKam tags")
    parser.add_argument("-m", "--tag-mode", choices=("append", "replace"))
    parser.add_argument("-c", "--copy-meta", nargs=2, metavar=("SOURCE", "TARGET"))
    parser.add_argument("--no-backup", action="store_false", dest="backup", help=BACKUP_HELP)
    return parser


def _editing_requested(args: argparse.Namespace) -> bool:
    return (
        args.gps is not None
        or args.date is not None
        or bool(args.tag)
        or bool(args.tagremove)
        or bool(args.tagsreplace)
        or args.tagsclear
        or args.rotate is not None
    )


def _validate_args(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    *,
    editing: bool,
) -> None:
    if args.update:
        parser.error("use --update on its own")
    if args.rotate is not None and args.file is None:
        parser.error("--rotate requires an image FILE")
    if args.tag_mode and not args.tag:
        parser.error("--tag-mode requires at least one --tag")
    if args.tagsreplace and args.tag:
        parser.error("--tagsreplace cannot be combined with --tag or --tag-mode")
    if args.copy_meta is not None and args.file is not None:
        parser.error("choose only one file or --copy-meta")
    if args.copy_meta is not None and editing:
        parser.error("--copy-meta cannot be combined with metadata changes")
    if args.copy_meta is None and args.file is None and not editing:
        parser.error("provide a file or metadata changes for the current directory")


def _overrides(args: argparse.Namespace) -> Overrides:
    replacing_tags = args.tag_mode == "replace"
    return Overrides(
        gps=args.gps,
        date=args.date,
        tagsreplace=args.tagsreplace or (args.tag if replacing_tags else []),
        tagadd=[] if replacing_tags else args.tag,
        tagremove=args.tagremove,
        tagsclear=args.tagsclear,
        rotation=args.rotate,
    )


def main(argv: Sequence[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    editing = _editing_requested(args)
    _validate_args(parser, args, editing=editing)

    if args.copy_meta is not None:
        metadata_copy(*args.copy_meta, backup=args.backup)
        return
    if args.file is None:
        edit_directory(Path.cwd(), _overrides(args), backup=args.backup)
        return
    if not editing:
        inspect_file(args.file, show_all=False, validate=False)
        return
    edit_file(args.file, _overrides(args), backup=args.backup)
