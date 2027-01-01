# Media instructions

## Execution and safety

- Keep work within this repository; preserve unrelated changes and user media.
- Proceed with clear requests; ask only when unresolved ambiguity affects scope, safety, or product policy.
- Require approval for dependency additions, breaking changes, destructive actions, commits, pushes, publishing, or deployment.
- Fail closed unless unrequested metadata, GPS representation, compatible streams, chapters, timing, dimensions,
  orientation, color signaling, timecode, track volume/language, and Xiaomi/GoPro data are preserved and verified.
  The one drop: codecless data tracks FFmpeg cannot write to MP4 (e.g. `tmcd`, GoPro `fdsc`), named in a warning.
- Prepare media-content changes in sibling temporary files; verify before atomic publication and retain batch rollback.
- Reject symlink targets, source/output aliases, media-kind mismatches, changed replacement targets, and collisions.
  Require `--force` for existing transform outputs and exclusive publication for new outputs.
- Keep HEVC fixed at x265 `slow` without its smoothing filter (`no-mcstf`), CRF 20, 4:2:0 10-bit, and `hvc1`;
  accept no arbitrary FFmpeg options.
  Re-encode already-HEVC inputs only when a requested resolution limit actually downscales them; never upscale.
  Refuse HDR/Dolby Vision, interlacing, alpha, multiple video streams, malformed rotation, and chroma or bit-depth loss.
  Publish HEVC only if the verified output is smaller than the source.
- Restore only direct `moov/udta` and `moov/meta` Xiaomi/GoPro camera atoms; never replace `moov`.
  Verify exact restoration except changes required by requested metadata edits.
- Prefer inline commands. Allow self-cleaning temporary resources for media operations and synthetic tests.
  Put other temporary files in the agent's own scratch directory and remove them afterward.
  Ask before creating them anywhere else, where they could mix with user media or reach Git.
- Keep secrets, personal media, generated artifacts, IDE files, and ExifTool backups out of Git.

## Architecture

- Keep runtime Python dependencies empty and install only the `media` command.
- Use FFmpeg/FFprobe for video probing/transforms, ExifTool for metadata, and Bento4 for camera atom restoration.
  If qt-faststart is installed, MP4 remuxes that only relocate `moov` use it instead of FFmpeg.
- Keep FFmpeg transformations video-only; remux by copying streams.
- Keep generated media/container properties output-owned; metadata copy must retain target image geometry.

## Repository-wide checks

- Add focused synthetic regressions for behavior changes, especially preservation and path safety.
- Keep personal Xiaomi tests opt-in through `MEDIA_XIAOMI_FIXTURE`; never copy the fixture into this repository.
- Use mise for Python, uv and media tools. Run Python development tools with `uv run --locked`.
  Before handing off implementation changes, run `make check`.

## Documentation and handoff

- Update `README.md` and CLI help when the public interface changes.
  Add changes that users notice to **Unreleased** in `CHANGELOG.md`.
- When authorized, make small, signed commits following CONTRIBUTING.md's commit-message policy.
- Report changes, checks run, failures/skips, remaining limits, and publication status.
  Distinguish synthetic coverage from real Xiaomi fixture validation; report the fixture skip separately.
