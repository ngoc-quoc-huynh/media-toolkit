# Media Repo Instructions

## Goal

Maintain a safe command-line tool for personal photo and video archives. Priorities: metadata preservation, correctness,
security, simplicity, and efficient processing.

## Scope

- Python 3.14 or newer provides the `media` CLI and uses only the standard library at runtime.
- FFmpeg and FFprobe own video probing, remuxing, and HEVC encoding. ExifTool owns standard metadata operations.
- Bento4 `mp4extract` and `mp4edit` own exact Xiaomi/Android MP4 atom restoration.
- Supported images are HEIC, JPEG, PNG, and WebP. Supported videos are M4V, MOV, and MP4.
- FFmpeg transformations are video-only. `remux` copies streams; `hevc` uses the fixed x265 preset.
- The project installs only the `media` command. Do not add a separate `exif` entry point.

## Rules

- Preserve unrelated working-tree changes and user media. Never modify the separate workstation or homelab repositories.
- Fail closed when metadata, stream layout, timing, dimensions, orientation, color signaling, or Xiaomi atoms cannot be
  preserved and verified.
- Keep writes atomic: prepare a sibling temporary file, verify it, then replace the target. Preserve directory-edit
  rollback.
- Reject symbolic-link targets, source/output aliases, unsafe replacement, and media-kind mismatches.
- Keep the HEVC policy fixed at x265 `slow`, CRF 20, 4:2:0 10-bit, and `hvc1`. Do not accept arbitrary FFmpeg options.
- Preserve compatible non-video streams, chapters, timestamps, capture metadata, and source GPS representation.
- Refuse HEVC re-encoding, HDR/Dolby Vision, alpha video, multiple video streams, malformed rotation, and pixel-format
  conversions that would discard chroma resolution or more than 10 bits of precision.
- Restore only direct `moov/udta` and `moov/meta` Xiaomi atoms. Never replace the complete `moov` atom.
- Keep generated codec, dimensions, bitrate, sample tables, offsets, and container-owned properties with the output.
- Keep secrets, personal media, generated builds, egg-info, IDE files, and ExifTool backup files out of Git.
- Do not add runtime Python dependencies without a clear requirement and user approval.

## Working Style

- Inspect current code, tests, and documentation before changing behavior.
- Make small, focused changes. Avoid broad refactors unless requested.
- Do not create temporary files or directories. Use inline commands
  (pipes, heredocs, `python -c`) instead. If a temporary file or directory
  is unavoidable, ask first and remove it when finished.
- When committing, use Conventional Commits (`type: summary` or `type(scope): summary`)
  with a short imperative summary. Scope by service or concern when useful. Use `chore(deps)` for routine upgrades.
  Mark breaking changes with `!` and a `BREAKING CHANGE:` footer explaining the migration.
- Keep public commands concise and scriptable. Update `README.md` and `--help` when an interface changes.
- Add regression coverage for every preservation or path-safety fix. Use synthetic files in temporary directories.
- Keep real Xiaomi media opt-in through `MEDIA_XIAOMI_FIXTURE`; never commit or copy a personal fixture into the
  repository.
- Run `PYTHONWARNINGS=error make check` before handoff. Report the skipped Xiaomi fixture separately.
- Use the versions in `mise.toml`; prefix commands with `mise exec --` when the tools are not already active.
- Keep commits small, focused, signed, and independently understandable. Do not push unless explicitly requested.
- Keep `AGENTS.md` and `README.md` minimal. Put detailed behavior in tests and clear code rather than long prose.
- Distinguish synthetic validation from proof against a real Xiaomi fixture or user media.

## Response Format

For implementation handoffs, use:

- **Plan**
- **Changes**
- **Verification**
- **Commit**
- **Remaining limits**

Keep outputs concise and copy/paste ready. Include checks that could not run and state whether any output was published.
