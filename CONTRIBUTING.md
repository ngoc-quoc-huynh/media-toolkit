# Contributing to Media Toolkit

Report a bug, run Media Toolkit from source, change the code or, as a maintainer, publish a release.
Please follow the [code of conduct](CODE_OF_CONDUCT.md).

## Report a bug or suggest a feature

Check the [existing issues](https://github.com/ngoc-quoc-huynh/media-toolkit/issues), then
[open a new one](https://github.com/ngoc-quoc-huynh/media-toolkit/issues/new/choose).
Issues are public. Do not attach private photos or videos, and remove GPS coordinates, names and
folder paths from the output.

## Run from source

These steps work on Apple Silicon Macs and x64 Linux. Linux also needs a C compiler.

1. Clone the repository and open its folder.

   ```sh
   git clone https://github.com/ngoc-quoc-huynh/media-toolkit.git
   cd media-toolkit
   ```

2. Install [mise](https://mise.jdx.dev/installing-mise.html) and
   [activate it in your shell](https://mise.jdx.dev/getting-started.html).
3. Review [mise.toml](mise.toml), then install the tools and `media`.

   ```sh
   mise trust
   mise install
   make install
   media --version
   ```

If `media` is not found, run `uv tool update-shell` and open a new terminal.

### Use it in other folders

The repository's mise settings apply only in this folder. To use `media` elsewhere,
make sure FFmpeg, FFprobe, and ExifTool are on your global `PATH`. For example:

```sh
mise use -g ffmpeg exiftool
```

Videos with camera data, such as those from Xiaomi and GoPro, also need Bento4 on your `PATH`.

## Make a change

1. Enable the commit message check. You need this once per clone.

   ```sh
   git config --local core.hooksPath .githooks
   ```

2. Create a branch from `main` and keep the change small. The code is in `src/media/`, the tests are
   in `tests/` and the build scripts are in `scripts/`. [AGENTS.md](AGENTS.md) lists the project rules.
3. Add tests for changed behavior. Use generated photos and videos, never personal ones.
4. If a command changes, update its `--help` text and the [README](README.md). Add changes that users
   notice to **Unreleased** in the [changelog](CHANGELOG.md).
5. Format the code, then run the same checks as CI.

   ```sh
   make fix_style
   make check
   ```

### Test commands

`make check` runs the style and type checks, the full pytest suite and a CLI smoke test.
Both `make check` and `make test` use pytest-xdist to choose the worker count automatically (`-n auto`).
uv installs Ruff, mypy, pytest and pytest-xdist in `.venv` on the first run.
To run a tool directly, use `uv run --locked ruff check src tests scripts` or `uv run --locked mypy`.

The **Media Toolkit** workflow runs these checks and tests the installed CLI on pull requests
and every push to `main`. You can also run it manually from GitHub Actions.

| Task | Command |
| --- | --- |
| Check formatting, lint and types | `make check_style` |
| Apply Ruff fixes and formatting | `make fix_style` |
| Run all tests in parallel | `make test` |
| Run all tests serially | `uv run --locked pytest` |
| Run one test file | `uv run --locked pytest tests/test_video_probe.py` |
| Include the Xiaomi test | `MEDIA_XIAOMI_FIXTURE=/path/to/xiaomi.mp4 make check` |

Tests fail if a tool is missing or if ExifTool, Bento4 or FFmpeg has another version than the pinned
one. Pytest fails the run if a test or module skips. The only exception is the real Xiaomi video
test when `MEDIA_XIAOMI_FIXTURE` is unset or empty.

### Update a pinned tool

Python development tools are in the `dev` group in `pyproject.toml`. After changing a version,
run `uv lock` and commit `uv.lock` with the change.

`mise.toml` pins Python, uv and the media tools. Renovate proposes updates. Before merging,
finish them by hand:

- **qt-faststart, ExifTool and Bento4:** verify the new archives, update their checksums in
  `mise.toml` and run `mise lock`. For Bento4, also update `THIRD_PARTY.md`.
- **FFmpeg:** update `THIRD_PARTY.md` and `scripts/ffmpeg-notices.txt`. Windows uses Gyan's build
  instead of Jellyfin's, because the Windows build from Jellyfin contains fdk-aac, whose license is
  incompatible with the GPL.

### Commit messages

Use [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/): `type: summary` or
`type(scope): summary`.

- Keep the summary short and imperative.
- Use `chore(deps)` for routine updates.
- Mark breaking changes with `!` and a `BREAKING CHANGE:` footer that explains how to migrate.

## Releases (maintainers)

1. Update the version in `src/media/__init__.py`. In [CHANGELOG.md](CHANGELOG.md), move the finished
   entries from **Unreleased** to a heading such as `## [4.0.0] - YYYY-MM-DD`. Commit both.
2. Push a tag that matches the version, in the form `vX.Y.Z`. GitHub builds and tests the Windows setup
   and the Mac archive. If everything passes, it creates a draft release with both files and that
   version's changelog entry.
3. Install both files with the [README steps](README.md#install) and convert a video with each.
4. On GitHub, open the draft under **Releases**, check the notes and publish it.

To test the builds without creating a draft, run **Release** under **Actions** on GitHub.
Download the Mac archive and Windows installer directly from the run's artifacts.
