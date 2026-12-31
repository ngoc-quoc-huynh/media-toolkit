"""Default `media` interface, used when the first argument is not a subcommand (see `cli.main`).

README documents its options as primary usage, so renaming or removing one is a breaking change.
"""

import argparse
from collections.abc import Sequence
from pathlib import Path

from . import VERSION_LABEL
from .console import BACKUP_HELP, COMMANDS, DATE_HELP, OUTPUT_HELP
from .metadata import IMAGE_ROTATIONS, Overrides
from .operations import edit_directory, edit_file, inspect_file, metadata_copy


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="media",
        description="Media Toolkit — show and edit photo and video details, and convert videos.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="commands:\n"
        + "\n".join(f"  media {name} {use}\n      {text}" for name, (use, text) in COMMANDS.items())
        + '\n\nRun "media COMMAND --help" to see all options of a command.'
        + "\n\n"
        + OUTPUT_HELP
        + "\nEdits without FILE change every photo and video in the current folder."
        + "\nOriginals go in backup/."
        + "\nSet MEDIA_NO_UPDATE_CHECK=1 to turn off the daily check for a new version.",
    )
    parser.add_argument("--version", action="version", version=VERSION_LABEL)
    parser.add_argument(
        "--update", action="store_true", help="check for a new version and install it"
    )
    parser.add_argument("file", nargs="?", help="photo or video to inspect or edit")
    parser.add_argument("-g", "--gps", metavar="LAT,LON", help="set GPS coordinates")
    parser.add_argument(
        "-r",
        "--rotate",
        type=int,
        choices=IMAGE_ROTATIONS,
        metavar="DEGREES",
        help="set the photo rotation: -90 (clockwise), 90, 180 or 0; needs FILE",
    )
    parser.add_argument(
        "-d",
        "--date",
        metavar="DATE",
        help=DATE_HELP,
    )
    parser.add_argument("-t", "--tag", "--tags", action="append", default=[], help="add a tag")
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
    parser.add_argument(
        "-m",
        "--tag-mode",
        choices=("append", "replace"),
        help="with -t: add to the current tags (default) or replace them",
    )
    parser.add_argument(
        "-c",
        "--copy-meta",
        nargs=2,
        metavar=("SOURCE", "TARGET"),
        help="copy details from one file to another",
    )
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
        parser.error("name a photo or video, or run media --help to see all options")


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
