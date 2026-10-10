# Transform Output Directories Implementation Plan

> **For agentic workers:** Use the executing-plans skill to implement this plan task by task after user approval. Track progress with the checkboxes below.

**Goal:** Future `media remux` and `media hevc` runs place default outputs in a command-named subdirectory, keeping each input's filename and extension.

**Architecture:** Share default-output directory handling in `src/media/operations.py` and reuse existing transformation, verification, and batch publication code. The CLI selects the default location only when no explicit output is supplied. No new flags or dependencies are needed.

**Tech Stack:** Existing Python standard library, unittest, Ruff, and pinned media tools from `mise.toml`.

**Spec:** The in-chat request to change future remux runs, also HEVC. Proposed details below require review before implementation.

## Behavior and constraints

- `media remux input.mp4` creates `remux/input.mp4` beside the source.
- `media hevc input.mov` creates `hevc/input.mov` beside the source.
- Directory inputs and omitted inputs use `<input directory>/remux/` or `<input directory>/hevc/`, with unchanged filenames and extension case.
- Explicit file output paths retain their existing behavior. Directory inputs still reject an explicit positional output.
- Create the output directory if missing; reuse an existing real directory. Reject symlink directories and non-directory entries, including with `--force`.
- Keep existing nonrecursive selection and legacy `_remux`/`_hevc` exclusions. Explicit file inputs can still process those filenames.
- Originals remain untouched. Existing output files require `--force`; preserve alias checks, source and replacement identity checks, verification before publication, exclusive creation, and batch rollback.
- On failure, remove a newly created output directory only if it is still the same directory and empty. Preserve pre-existing directories, racing files, and recovery backups.
- Keep runtime Python dependencies empty and all codec/metadata preservation policies unchanged.
- Do not move existing personal outputs, commit, push, publish, or deploy.

This changes the documented default output location. Implementation approval must include acceptance of that interface change.

## Review focus

- Single-file input outside the working directory: output is beside the source, not in the working directory.
- Existing `remux` or `hevc` path is a symlink or regular file: fail before transformation.
- Collision at a later batch output: fail before preparing any media.
- Failure or interruption: clean up only resources owned by the operation; preserve unrelated files and recovery backups.
- Filenames with spaces, Unicode, or uppercase extensions: preserve the complete original filename.

## Task 1: Implement shared output-directory handling and route both commands

**Files:** Modify `src/media/operations.py`, `src/media/cli.py`, and `tests/test_transform_directory.py`; add single-file routing coverage in `tests/test_cli.py`.

**Interfaces:** Add `default_transform_directory(source_directory: Path, mode: str) -> Iterator[Path]` as a context manager in operations, yielding the validated command-named directory and managing safe cleanup of a directory it creates. Keep existing public `transform` and `transform_directory` signatures.

- [x] Update directory tests to expect `root / mode / source.name`; run them and confirm failures against the old naming.
- [x] Add single-file tests for both modes, relative and absolute inputs, and unchanged explicit output paths. Assert source filenames and bytes remain unchanged.
- [x] Add tests for output-directory symlinks, regular files, existing directories, output collisions with and without `--force`, and Unicode/uppercase filenames.
- [x] Implement the context manager using standard-library directory creation and identity checks. Never resolve an output-directory symlink into an accepted target. Remove only an owned empty directory, without masking the original exception.
- [x] Route default single-file outputs through the context manager around the complete transform operation. Route batch outputs through it around request validation, preparation, publication, and cleanup. Construct output paths as `output_directory / source.name`.
- [x] Adapt existing batch safety regressions to the new paths and filename-based failure triggers. Keep their assertions for hard-link aliases, changed source/replacement, interrupted publication, rollback, and retained backups.
- [x] Add assertions for cleanup of newly created empty directories and preservation of pre-existing directories, racing files, and retained recovery backups after failure. Assert empty input selection creates no output directory.
- [x] Run focused tests:

```sh
PYTHONWARNINGS=error PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src mise exec -- python -m unittest discover -s tests -p 'test_transform_directory.py'
PYTHONWARNINGS=error PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src mise exec -- python -m unittest discover -s tests -p 'test_cli.py'
```

Expected: both suites pass, with no changes to source media.

## Task 2: Document and verify the final behavior

**Files:** Modify `README.md` and output argument help in `src/media/cli.py`.

- [x] Replace default suffix examples with `remux/input.mp4` and `hevc/input.mov`, explaining automatic subdirectory creation and unchanged filenames.
- [x] Update CLI help for both commands and retain documentation for explicit outputs, `--force`, legacy suffix exclusions, and nonrecursive scans.
- [x] Document `media validate remux --no-move-failed` and `media validate hevc --no-move-failed` for checking results separately. Explain that GPS requirements still apply.
- [x] Run the required repository checks:

```sh
PYTHONWARNINGS=error mise exec -- make check
git diff --check
git diff -- src/media/operations.py src/media/cli.py tests/test_transform_directory.py tests/test_cli.py README.md
```

- [x] Review the final diff for unrelated changes and verify the new defaults in both command help screens.
- [x] Report checks passed or failed, any skips, and real Xiaomi fixture validation separately from synthetic coverage. Leave all changes uncommitted.

## Plan review

The plan covers both default invocation forms, preserves explicit output support, and carries the existing safety regressions to the new layout. No implementation, media operation, or verification run is included in this planning task.

## Execution record

- Ruling: Work in the current repository and use this plan as the progress record, following the project instructions to keep work in the repository and avoid extra temporary files. No worktree, scratch ledger, or commits are created.
- Task 1: New path expectations failed against suffix behavior; directory and CLI focused suites then passed (18 and 19 tests). Adapted the existing real synthetic video integration test to the new paths as well.
- Final review: Independent reviewer found no Critical or Important issues.
- Final minor (deferred): Interruption or lstat failure during context entry can leave an empty newly created output directory; retain it conservatively if its identity cannot be established.
- Final ruling: Broader parent-path replacement races remain outside this focused change; existing filesystem publication safeguards are retained. Concurrent parent-path mutation remains an existing limit.
- Final ruling: Codec/metadata/timing/Xiaomi internals remain unchanged; use the repository suite for preservation evidence. Real Xiaomi validation requires the opt-in fixture and is reported separately.
- Task 2: README and CLI help updated; both command help screens checked. Initial full check ran 252 tests with two HEIC fixture errors from sandboxed sips and one real Xiaomi fixture skip. Retrying the unchanged required command with expanded permissions to verify those environmental failures.
- Task 2: Complete. `PYTHONWARNINGS=error mise exec -- make check` passed with expanded permissions: Ruff lint/format passed, 252 tests ran (251 passed, 1 skipped), and top-level CLI help passed. The skipped test requires MEDIA_XIAOMI_FIXTURE; real Xiaomi fixture validation was not performed. Synthetic preservation integration coverage passed for both commands.
- Final diff and whitespace reviewed. No commits, personal media changes, installation, push, or publication performed.
