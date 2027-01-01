# Changelog

## Unreleased

## [4.0.0] - 2027-01-01

First release with downloads for Mac (Apple Silicon) and Windows (x64). They include everything
`media` needs.

### Breaking

- Edits keep the original in a `backup` folder beside the file. Use `--no-backup` to turn this off.
- The app is now called Media Toolkit, and `media --version` prints that name. The command is still
  `media`.
- Folder summaries look different, such as `12 created | 3 skipped | 1 failed` or
  `5 updated | 2 unchanged`.
- `media FILE` and `media inspect FILE` show a short list in plain words. Add `--all` to
  `media inspect` for everything.
- Converting a folder returns exit code 1 if a video failed, instead of 0.
- Running `media` from source needs Python 3.15 or newer, instead of 3.14.

### Added

- `media --update` checks for a new version and offers to install it. The Mac and Windows downloads
  also check once a day and ask before installing.
- Folder conversions show the current file and a percentage.

### Changed

- `media validate`, `media remux` and the checks after `media hevc` are faster.
- `media hevc` preserves more grain and can use less memory.
- An edit stops if it would change anything you did not ask for.
- Copying details to another photo with `-c` no longer changes that photo's colors.
- Messages and `media --help` use plain words. Errors give the cause instead of an internal command.
- Edits that change nothing say so and leave the file alone.
- Mistyped commands suggest the right one.
- `media gps` says when a file has no coordinates.

### Fixed

- Adding a tag no longer fails if the same command removes another tag or the file already has it.
- `media hevc` no longer fails on some videos with missing color information.
- The percentage and remaining time of `media hevc` no longer jump back.
- Details of a rotated photo show its real rotation and size.
- Ctrl+C no longer prints a Python error report.
- Hidden control characters in file names can no longer affect your terminal.
