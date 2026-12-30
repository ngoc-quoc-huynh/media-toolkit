# Media

Safe metadata editing, remuxing, and HEVC conversion for personal photo and video archives. `media` preserves standard
metadata and Xiaomi/Android and GoPro MP4 atoms, verifies every result, and publishes changes atomically.

## Prerequisites

- Project tool versions from `mise.toml` (Python, uv, FFmpeg, FFprobe, qt-faststart, ExifTool, and Bento4
  `mp4extract`/`mp4edit` for Xiaomi/Android and GoPro MP4 metadata). Checks run against these pinned versions.
- A C compiler (`cc`) to build qt-faststart from the official FFmpeg source archive during `mise install`.
- Perl for ExifTool.
- For the installed command outside mise, `make install` also installs ExifTool and Bento4 with Homebrew.

Install the project tool versions defined in [`mise.toml`](mise.toml), then install the command:

```shell
mise install
make install
```

## Commands

| Task                      | Command                                                                                             |
|---------------------------|-----------------------------------------------------------------------------------------------------|
| Show version              | `media --version`                                                                                   |
| Inspect a file            | `media FILE` or `media inspect FILE [--all] [--validate]`                                           |
| Show GPS                  | `media gps FILE`                                                                                    |
| Validate archive files    | `media validate [FILE_OR_DIRECTORY] [--no-move-failed]`                                              |
| Fix image extensions      | `media fix [FILE_OR_DIRECTORY] [--dry-run]`                                                         |
| Edit metadata             | `media [FILE] [-g LAT,LON] [-d DATE] [-t TAG]... [-x TAG]... [-T TAG]... [-C] [-m append\|replace]` |
| Rotate an image           | `media IMAGE -r\|--rotate 0\|-90\|90\|180`                                                          |
| Copy metadata             | `media -c SOURCE TARGET` or `media metadatacopy SOURCE TARGET`                                      |
| Edit without a backup     | add `--no-backup` to any edit, rotation, or metadata copy                                           |
| Remux without re-encoding | `media remux [FILE_OR_DIRECTORY] [OUTPUT] [-r\|--rotate 0\|-90\|90\|180] [--force]`                 |
| Convert video to HEVC     | `media hevc [FILE_OR_DIRECTORY] [OUTPUT] [-r source\|1080p] [--force]`                              |
| Verify an output          | `media verify SOURCE OUTPUT [--mode MODE] [--rotate 0\|-90\|90\|180]`                               |

Run `media --help` or `media COMMAND --help` for complete options.

Status labels use restrained terminal colors; set `NO_COLOR=1` to disable colors. Redirected output stays plain,
and `TERM=dumb` disables colors and live progress. Progress and operational messages go to stderr; results stay on
stdout. Interactive transforms show metadata/verification stages, while redirected FFmpeg progress reports only
completion or failure. Failed FFmpeg runs include the command and the last 50 diagnostic lines.
HEVC's initial field-order scan and source/output verification scans show decoded frame counts and elapsed time,
updating about once a second in terminals. Scans show percentage and estimated remaining time using the reported
frame count, or decoded video time and duration when the count is unavailable. ETA appears early in the line;
it shows `--:--:--` until enough information is available and may change as decoding speed changes.
Frame scans stay quiet when stderr is redirected.

## Examples

```shell
media "VID 001.mp4"
media IMG_001.jpg -g "51.036703,12.109936" -d 2026-08-19 -t activities/bouldering
media IMG_002.jpg -d "2026-08-19 14:05"
media IMG_002.jpg -r -90
media IMG_002.jpg --rotate 0
media IMG_002.jpg -x activities/bouldering
media IMG_002.jpg -C
media -g "51.036703,12.109936" -t context/friends
media -c source.mp4 target.mp4
media IMG_002.jpg -t context/friends --no-backup
media validate
media validate VID_20260509_215218.mp4
media validate --no-move-failed
media fix --dry-run
media fix locket.jpg
media remux input.mp4
media remux input.mp4 output.mp4
media remux input.mp4 output.mp4 -r -90
media remux input.mp4 output.mp4 -r 0
media remux
media remux videos/
media hevc input.mov -r 1080p
media hevc input.mp4 output.mp4 -r 1080p
media hevc -r 1080p
media hevc videos/ -r 1080p
```

For `hevc` and `remux`, omitting `OUTPUT` creates a command-named subdirectory beside the input,
keeping its complete filename and extension: `input.mov` becomes `hevc/input.mov` or `remux/input.mov`.
The output directory is created if missing; existing real directories are reused. Symbolic-link directories
and non-directory entries are refused. Originals remain unchanged.
An explicit output path takes precedence. Existing outputs require `--force`; collisions are not numbered automatically.

Both commands also accept a directory; omitting the input uses the current directory. Directory scans process supported
videos (`.mp4`, `.mov`, `.m4v`) in sorted order, without recursing, and skip symlinks and filenames whose stems end in
`_hevc` or `_remux` (case-insensitive). Outputs are created in the input directory's `hevc/` or `remux/` subdirectory,
with their original filenames; `OUTPUT` is only accepted for a file input.
Resolution, rotation, metadata, and `--force` options apply to every selected video. Paths and collisions are checked
before processing; all outputs are prepared and verified before publication, with rollback if publication fails.
Remux batches skip already-faststart inputs when no metadata or rotation changes are requested.
Explicit remux file inputs still create a byte-identical copy in that case.
HEVC batches skip already-HEVC inputs that would not downscale, leaving those files unchanged (including any
requested metadata edits). Skips are reported individually and counted in the summary; a batch where every input
is skipped succeeds. Explicit HEVC file inputs still reject unnecessary re-encoding.
Both batches also skip per-file conversion, verification, and I/O failures, including HEVC outputs that are not
smaller. Failed temporary outputs are removed; the original and any existing output remain unchanged. Each failure
reports its filename and reason, and the summary includes the failure count within the skipped count.
A completed batch returns success even if every file is skipped or fails. Empty selections, invalid options,
path/collision checks, cleanup failures, interruptions, unexpected program errors, and publication failures still
abort the batch. Successful multi-file batches report output paths, counts, and elapsed time.
Explicit file inputs can still process filenames ending in `_hevc` or `_remux`.

`-t` and `-x` may be combined. Neither `-T` nor `-C` may be combined with another tag option. The existing
`-m replace -t TAG` form is equivalent to `-T TAG`.

Metadata changes without `FILE` apply to supported files directly in the current directory. This does not recurse into
subdirectories. Multi-file edits report each updated path, then a count and elapsed-time summary, only after the whole
batch is published successfully. Dates without a time are stored at noon. Explicit MP4/MOV times are interpreted as UTC.

Edits, image rotations, and metadata copies keep the original in a `backup/` subdirectory beside the edited file, with
its name, contents, and modification time unchanged. An existing backup is never replaced: later edits keep the first
original and report it. This goes by name only, so move old backups away before reusing a filename for another file.
To undo an edit, move the backup over the edited file. Each backup takes the full size of the original until deleted;
`--no-backup` skips it. Backups require hard-link support, so drives without it (such as exFAT) need `--no-backup` for
metadata copies and do not support edits. `remux`, `hevc`, `validate`, and `fix` do not create backups.

`media validate` checks supported files directly in the current directory, or only the supplied file. Each file must
contain GPS coordinates; filenames do not need a timestamp. Image extensions must match the detected format;
`.jpg` and `.jpeg` are both valid for JPEG. Videos must also use faststart. The final summary lists the scan count and
every failed file. After checking all files, failures move into a local `failed/` subdirectory with their contents,
metadata, timestamps, and names preserved. For a single
file, the destination is beside that file. Use `--no-move-failed` to leave files in place. Validation inside a directory
named exactly `failed` also leaves files in place, including single-file inputs; it never creates `failed/failed/`.
Moves refuse destination collisions and symlinks, require hard-link support, and roll back on failure. Any validation
or movement failure returns exit code 1.

Check transform results separately with `media validate remux --no-move-failed` or
`media validate hevc --no-move-failed`. These checks still require GPS coordinates; remuxing and encoding
preserve missing GPS unless coordinates are explicitly supplied.

GPS checks report missing, empty, incomplete, nonnumeric, nonfinite, or out-of-range coordinate fields, including
faulty fields alongside valid coordinates. Valid zero coordinates are accepted. Validation does not edit file contents;
it cannot determine whether GPS was lost during transfer or recover a location without the original.

`media fix` corrects extensions of supported images only, without changing file contents or embedded metadata. It
does not fix GPS, dates, or videos. Directory scans are nonrecursive and skip symlinks; explicit symlink targets,
unknown formats, and destination collisions are refused. All renames are preflighted; failures roll back earlier
renames. Renaming requires hard-link support; an abrupt interruption may leave both names for the same file.

## Safety and preservation

- Images preserve EXIF, XMP, IPTC, ICC, GPS, dates, camera data, and archive tags.
- Metadata copy keeps the target image's display orientation, dimensions, and color profile.
- Edits and copies are refused when anything beyond the requested metadata changed. Verification compares every
  other stored part of the file: image data, palette, transparency, color, and trailing data in images; media data,
  timing, and track headers in videos. A video stored in a way this cannot describe, or repacked by Bento4, is
  verified packet by packet instead; such an image is refused.
- Image `--rotate` edits one file atomically without re-encoding: `-90` is clockwise, `90` counter-clockwise,
  `180` upside down, and `0` clears rotation. These are absolute angles, not added turns. JPEG, PNG, WebP, and HEIC
  use orientation metadata; viewers must honor it. Verification checks encoded image data, stored dimensions,
  color, and preserved metadata, including PNG rendering chunks. APNG rotation, mirrored/conflicting orientations,
  and HEIC files without a single existing primary rotation tag are refused. Use
  `media verify ORIGINAL IMAGE --rotate DEGREES` with a saved original to verify separately.
- Videos preserve streams, chapters, timing, orientation, color signaling, capture metadata, and Xiaomi/GoPro camera atoms
  (`moov/udta` and `moov/meta`, restored byte-for-byte; GoPro keeps model, serials, and settings there).
- FFmpeg conversions drop data tracks FFmpeg cannot write to MP4 (no codec, such as `tmcd` timecode or GoPro `fdsc`)
  and print a warning naming each dropped track. FFmpeg rebuilds the timecode track from the video timecode, which
  verification requires to match the source. GoPro GPS/telemetry (`gpmd`) is a supported track and is kept.
- FFmpeg conversions restore each track's volume and language codes, which FFmpeg resets (GoPro audio is quieter
  than the default volume), and verify them.
- FFmpeg conversions retain source container clocks and copied audio edits, including AAC priming. HEVC presentation
  spans are verified against container edits when frame reordering changes reported decode durations.
  Camera audio duration headers are restored only when decode and composition sample timing tables match exactly.
- Plain MP4-to-MP4 remuxes use FFmpeg's `qt-faststart` when available to relocate container metadata without rewriting
  packets. Equal stored bytes then prove that the container only moved; any difference falls back to comparing
  every packet.
- Remux `--rotate` sets display rotation metadata without re-encoding. Positive degrees rotate counter-clockwise;
  supported values are `0`, `-90`, `90`, and `180`.
- HEVC uses the fixed x265 `slow`, CRF 20, 4:2:0 10-bit `hvc1` preset. Use `media remux` when HEVC input should keep its
  resolution; HEVC re-encoding is accepted only when `-r 1080p` actually downscales a larger video.
- HEVC keeps the source resolution by default. `-r 1080p` (`--resolution 1080p`) uses high-quality Lanczos downscaling,
  preserves the aspect ratio, and never upscales; 16:9 4K becomes 1920x1080 and portrait video becomes 1080x1920.
- HEVC refuses HDR/Dolby Vision, interlaced video, alpha, multiple video streams, malformed rotation, and lossy
  pixel-format reductions. Missing or unknown field order requires every decoded frame to report progressive;
  incomplete decoding or indeterminate frame flags are rejected.
- HEVC publishes only a verified output that is smaller than the source. CRF does not guarantee a reduction, so an
  equal-size or larger temporary output is deleted and reported as a failure. Encoding stops early once the output
  has reached the source size.
- Edits use verified temporary files and atomic replacement. Existing outputs require `--force`; symbolic-link targets
  and source/output aliases are rejected. Publishing a new output or an in-place edit requires hard-link support to
  prevent overwriting a file created by another process.
- Metadata reads (ExifTool JSON, ffprobe stream probes, Bento4 atom extraction) fail after 5 minutes instead of
  hanging. Metadata writes, frame scans, faststart copies, and FFmpeg encodes have no time limit.

## Development

```shell
mise exec -- make style
PYTHONWARNINGS=error mise exec -- make check
```

Run checks through `mise exec` so they use the pinned tools; the version tests fail on other ExifTool, Bento4,
or FFmpeg versions. `PYTHONWARNINGS=error` matches CI, which fails on warnings. Tests are grouped by
responsibility; run one file with
`PYTHONPATH=src mise exec -- python -m unittest discover -s tests -p 'test_video_probe.py'`.

Renovate does not update the `http:` tools (qt-faststart, ExifTool, and Bento4). To bump one, change its
`version` and `checksum` in `mise.toml`, then run `mise lock`.

Set `MEDIA_XIAOMI_FIXTURE` to a Xiaomi MP4 to include the opt-in preservation integration test.

Run `mise exec -- make coverage` for a line and branch coverage report (not part of `make check`).

Tests fail when a pinned tool is missing; only the Xiaomi fixture test and the macOS-only `sips` HEIC tests
(`helpers.macos_only`) may skip.

### Commit messages

Use Conventional Commits (`type: summary` or `type(scope): summary`) with a short
imperative summary. Scope by service or concern when useful; use `chore(deps)` for
routine upgrades. Mark breaking changes with `!` and a `BREAKING CHANGE:` footer
explaining the migration.

Enable the local commit-message hook in each clone:

```shell
git config --local core.hooksPath .githooks
```
