"""Atomic media transforms, publication, editing, and archive commands."""

import errno
import filecmp
import itertools
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections import deque
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .console import (
    fit_text,
    format_elapsed,
    interactive,
    progress_prefix,
    safe_text,
    stage,
    status,
    styled,
    terminal_width,
)
from .core import (
    IMAGE_EXTENSIONS,
    MEDIA_EXTENSIONS,
    VIDEO_EXTENSIONS,
    MediaError,
    find_tool,
    is_link,
    is_link_stat,
    media_kind,
    reject_reparse_parents,
    require_file,
    require_tool,
    require_writable_file,
    run,
    tool_failure,
    unreadable,
)
from .metadata import (
    EXIF_BATCH_SIZE,
    IMAGE_ROTATIONS,
    IMPORTANT_TAGS,
    Overrides,
    apply_overrides,
    camera_values,
    capture_date,
    copy_metadata_with_exiftool,
    current_tags,
    exif_json,
    exif_json_many,
    gps_validation_errors,
    gps_value,
    has_media_content,
    restore_camera_atoms,
    validate_overrides,
    verify_final_atoms,
)
from .mp4 import (
    Mp4Layout,
    detects_camera_atoms,
    detects_xiaomi,
    mp4_layout,
    restore_audio_edit_lists,
    restore_track_headers,
    set_display_rotation_matrix,
    stream_rotation,
    validate_display_matrix,
    validate_remux_rotation,
    validated_stream_rotation,
)
from .preservation import copy_changes
from .video import (
    assert_hevc_supported,
    compare_metadata,
    compare_untouched_data,
    verify_files,
)
from .video_args import (
    COLOR_FIELDS,
    AlreadyHevcError,
    expected_hevc_dimensions,
    hevc_arguments,
    preservation_timing_arguments,
    remux_arguments,
)
from .video_probe import (
    codecless_data_streams,
    effective_dimensions,
    frame_count,
    frame_rate,
    numeric_time,
    probe,
    track_number_map,
    video_stream,
    video_streams,
)

WEBP_EXTENSION = ".webp"
WEBP_MIME_TYPE = "image/webp"
ERROR_LIST_SEPARATOR = "\n  - "
PINNED_DIRECTORY_SUPPORTED = (
    hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
    and all(function in os.supports_dir_fd for function in (os.open, os.stat, os.link, os.unlink))
    and os.stat in os.supports_follow_symlinks
    and os.link in os.supports_follow_symlinks
)
IMAGE_FORMATS = {
    ("JPEG", "image/jpeg"): (".jpg", ".jpeg"),
    ("PNG", "image/png"): (".png",),
    ("APNG", "image/apng"): (".png",),
    ("WEBP", WEBP_MIME_TYPE): (WEBP_EXTENSION,),
    ("WEBP (lossless)", WEBP_MIME_TYPE): (WEBP_EXTENSION,),
    ("Extended WEBP", WEBP_MIME_TYPE): (WEBP_EXTENSION,),
    ("Extended WEBP (lossless)", WEBP_MIME_TYPE): (WEBP_EXTENSION,),
    ("HEIC", "image/heic"): (".heic",),
}


@dataclass(frozen=True)
class PreparedEdit:
    path: Path
    temporary: Path
    identity: tuple[int, int, int, int]


@dataclass(frozen=True)
class OutputTarget:
    path: Path
    identity: tuple[int, int, int, int] | None


@dataclass(frozen=True)
class PreparedTransform:
    source: Path
    source_identity: tuple[int, int, int, int]
    target: OutputTarget
    temporary: Path
    source_size: int
    output_size: int


@dataclass(frozen=True)
class PreparedRename:
    source: Path
    output: Path
    identity: tuple[int, int, int, int]


def validate_output_path(source: Path, value: str | Path, force: bool) -> OutputTarget:
    requested = Path(value).expanduser()
    reject_reparse_parents(requested)
    output = requested.parent.resolve() / requested.name
    exists = os.path.lexists(output)
    if is_link(output):
        raise MediaError(f"Refusing a symbolic-link output: {output}")
    if output == source or (output.exists() and os.path.samefile(source, output)):
        raise MediaError("Source and output must be different files.")
    if exists and not output.is_file():
        raise MediaError(f"Output is not a regular file: {output}")
    if exists and not force:
        raise MediaError(f"Output already exists; use --force to replace it: {output}")
    if not output.parent.is_dir():
        raise MediaError(f"Output folder does not exist: {output.parent}")
    return OutputTarget(output, file_identity(output) if exists else None)


def temporary_output(output: Path) -> Path:
    descriptor, name = tempfile.mkstemp(
        prefix=f".{output.stem}.media-", suffix=output.suffix, dir=output.parent
    )
    os.close(descriptor)
    return Path(name)


def publish(temporary: Path, target: OutputTarget) -> None:
    output = target.path
    if target.identity is None:
        try:
            os.link(temporary, output, follow_symlinks=False)
        except FileExistsError as error:
            raise MediaError(
                f"Output appeared before publication; refusing to replace it: {output}"
            ) from error
        except OSError as error:
            raise MediaError(
                f"Could not save the new file; hard-link support is required: {output}: {error}"
            ) from error
        temporary.unlink()
        return
    if is_link(output) or not output.is_file() or file_identity(output) != target.identity:
        raise MediaError(f"Output changed before publication: {output}")
    os.replace(temporary, output)


def expected_frames(stream: dict[str, Any], duration_seconds: float | None) -> int | None:
    """Fragmented videos do not count their frames, so estimate them from the duration."""
    if counted := frame_count(stream.get("nb_frames")):
        return counted
    rate = frame_rate(stream)
    return round(duration_seconds * rate) or None if duration_seconds and rate else None


def ffmpeg_progress_status(
    label: str, elapsed: float, progress: dict[str, str], total_frames: int | None, width: int
) -> str:
    """Put the most useful parts first and leave out whole parts that do not fit."""
    parts: list[str] = []
    frame = frame_count(progress.get("frame"))
    # Count frames: FFmpeg's out_time covers every track and falls back when the audio ends.
    if frame is not None and total_frames:
        parts.append(f"{min(100.0, 100 * frame / total_frames):.1f}%")
        remaining = (
            format_elapsed(elapsed * (total_frames - frame) / frame) if frame else "--:--:--"
        )
        parts.append(f"eta {remaining}")
    parts.append(f"elapsed {format_elapsed(elapsed)}")
    if frame is not None:
        parts.append(f"frame {frame}/{total_frames}" if total_frames else f"frame {frame}")
    if progress.get("fps") not in {None, "N/A"}:
        parts.append(f"fps {progress['fps']}")
    text = f"{label}: {parts[0]}"
    for part in parts[1:]:
        if len(text) + len(part) + 3 > width:
            break
        text += f" | {part}"
    return text


def read_ffmpeg_output(
    stderr: Iterable[str],
    *,
    label: str,
    started: float,
    total_frames: int | None,
    interactive: bool,
    terminal_width: int,
) -> deque[str]:
    progress: dict[str, str] = {}
    diagnostics: deque[str] = deque(maxlen=50)
    last_rendered: float | None = None
    progress_keys = {
        "bitrate",
        "drop_frames",
        "dup_frames",
        "fps",
        "frame",
        "out_time",
        "out_time_ms",
        "out_time_us",
        "progress",
        "speed",
        "total_size",
    }
    for raw_line in stderr:
        line = raw_line.rstrip("\r\n")
        key, separator, value = line.partition("=")
        if separator and key in progress_keys:
            progress[key] = value
            if key == "progress" and interactive:
                now = time.monotonic()
                if last_rendered is None or now - last_rendered >= 1:
                    status = ffmpeg_progress_status(
                        label, now - started, progress, total_frames, terminal_width
                    )
                    print(
                        progress_prefix(sys.stderr, terminal_width)
                        + styled(fit_text(status, terminal_width), "info", sys.stderr),
                        end="",
                        file=sys.stderr,
                        flush=True,
                    )
                    last_rendered = now
        elif line:
            diagnostics.append(line)
    return diagnostics


def ffmpeg_run(
    arguments: Sequence[str],
    *,
    label: str = "Processing",
    total_frames: int | None = None,
) -> None:
    command = [
        require_tool("ffmpeg"),
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-stats_period",
        "1",
        "-progress",
        "pipe:2",
        "-nostats",
        *arguments,
    ]
    started = time.monotonic()
    show_progress = interactive(sys.stderr)
    width = terminal_width(sys.stderr) if show_progress else 0
    try:
        process = subprocess.Popen(
            command,
            text=True,
            encoding="utf-8",
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            bufsize=1,
        )
    except OSError as error:
        raise MediaError(f"Could not run {command[0]}: {error}") from error

    assert process.stderr is not None
    try:
        diagnostics = read_ffmpeg_output(
            process.stderr,
            label=label,
            started=started,
            total_frames=total_frames,
            interactive=show_progress,
            terminal_width=width,
        )
        returncode = process.wait()
    except BaseException as error:
        try:
            if process.poll() is None:
                process.kill()
            process.wait()
        finally:
            if show_progress:
                print(progress_prefix(sys.stderr, width), file=sys.stderr, flush=True)
        if isinstance(error, UnicodeError):
            raise MediaError("FFmpeg returned invalid UTF-8 output.") from error
        raise
    finally:
        process.stderr.close()

    final = f"{label} {'complete' if returncode == 0 else 'failed'}: elapsed {format_elapsed(time.monotonic() - started)}"
    prefix = progress_prefix(sys.stderr, width) if show_progress else ""
    print(
        prefix + styled(final, "info" if returncode == 0 else "error", sys.stderr),
        file=sys.stderr,
        flush=True,
    )
    if returncode:
        detail = "\n".join(diagnostics).strip()
        raise MediaError(tool_failure(command, returncode, detail))


def format_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024
    raise AssertionError("unreachable")


def size_summary(source_size: int, output_size: int) -> str:
    if source_size <= 0:
        change = "change unavailable"
    else:
        percentage = abs(output_size - source_size) * 100 / source_size
        direction = "smaller" if output_size < source_size else "larger"
        change = f"{percentage:.1f}% {direction}" if output_size != source_size else "same size"
    return f"Size: {format_size(source_size)} -> {format_size(output_size)} ({change})"


def validate_transform_request(
    source_value: str | Path,
    output_value: str | Path,
    *,
    mode: str,
    overrides: Overrides,
    force: bool,
    rotation: int | None,
) -> tuple[Path, OutputTarget]:
    requested_source = Path(source_value).expanduser()
    reject_reparse_parents(requested_source)
    if is_link(requested_source):
        raise MediaError(f"Refusing a symbolic-link source: {source_value}")
    source = require_file(source_value, "Source")
    source_kind = media_kind(source)
    if source_kind != "video":
        raise MediaError(f"Only videos can be converted: {source}")
    target = validate_output_path(source, output_value, force)
    if media_kind(target.path) != source_kind:
        raise MediaError("Input and output must both be images or both be videos.")
    validate_overrides(overrides)
    validate_remux_rotation(rotation)
    if rotation is not None and mode != "remux":
        raise MediaError("--rotate is only supported by remux.")
    return source, target


def copy_transform_without_ffmpeg(
    source: Path,
    output: Path,
    temporary: Path,
    *,
    mode: str,
    overrides: Overrides,
    rotation: int | None,
    layout: Mp4Layout | None,
) -> bool:
    if layout is None:
        return False
    same_extension = source.suffix.lower() == output.suffix.lower()
    unchanged_metadata = not overrides.requested
    if (
        mode == "remux"
        and rotation is not None
        and unchanged_metadata
        and layout.faststart is True
        and same_extension
    ):
        stage("Preparing rotation without re-encoding...")
        shutil.copyfile(source, temporary)
        set_display_rotation_matrix(temporary, rotation)
        return True
    if (
        mode == "remux"
        and rotation is None
        and unchanged_metadata
        and layout.faststart is True
        and same_extension
    ):
        stage("Copying existing faststart video...")
        shutil.copyfile(source, temporary)
        return True
    if (
        mode == "remux"
        and rotation is None
        and unchanged_metadata
        and layout.faststart is False
        and source.suffix.lower() == ".mp4"
        and output.suffix.lower() == ".mp4"
        and (qt_faststart := find_tool("qt-faststart")) is not None
    ):
        stage("Moving the video index to the front...")
        run([qt_faststart, str(source), str(temporary)])
        probe(temporary)
        return True
    return False


def ffmpeg_transform(
    source: Path,
    temporary: Path,
    *,
    mode: str,
    overrides: Overrides,
    max_long_edge: int | None,
    rotation: int | None,
    camera_atoms: bool,
) -> tuple[int, int] | None:
    if camera_atoms:
        require_tool("mp4extract")
        require_tool("mp4edit")
    total_frames: int | None = None
    expected_dimensions: tuple[int, int] | None = None
    source_size = source.stat().st_size
    source_probe = probe(source)
    dropped = codecless_data_streams(source_probe)
    if dropped:
        tracks = ", ".join(
            f"#{item['index']} {item.get('codec_tag_string', 'unknown')}" for item in dropped
        )
        status(f"Left out data tracks that cannot be copied: {tracks}", "warning", stderr=True)
    dropped_indexes = tuple(int(item["index"]) for item in dropped)
    if mode == "remux":
        arguments = remux_arguments(source, temporary, rotation, dropped_indexes)
    elif mode == "hevc":
        if max_long_edge is not None and max_long_edge < 2:
            raise MediaError("--maxlongedge must be at least 2 pixels.")
        source_stream = video_stream(source_probe)
        assert source_stream is not None
        expected_dimensions = expected_hevc_dimensions(source_stream, max_long_edge)
        assert_hevc_supported(source_probe, max_long_edge=max_long_edge, source=source)
        duration_seconds = numeric_time(source_probe.get("format", {}).get("duration"))
        total_frames = expected_frames(source_stream, duration_seconds)
        arguments = hevc_arguments(
            source,
            temporary,
            max_long_edge,
            source_stream=source_stream,
            dropped_indexes=dropped_indexes,
        )
        # FFmpeg stops soon after this size, reports success, and leaves a truncated file.
        arguments[-1:-1] = ["-fs", str(source_size)]
    else:
        raise MediaError(f"Unknown transform mode: {mode}")
    arguments[-1:-1] = preservation_timing_arguments(source, source_probe)
    ffmpeg_run(
        arguments,
        label="Encoding" if mode == "hevc" else "Remuxing",
        total_frames=total_frames,
    )
    if mode == "hevc":
        # Later steps rewrite only moov, so the complete output would be larger than this.
        encoded = sum(box.size for box in mp4_layout(temporary).top_level if box.kind != "moov")
        if encoded >= source_size:
            raise MediaError(
                "The HEVC video would not be smaller, so it was not saved. "
                f"Encoding reached the original size of {format_size(source_size)}."
            )
    restore_audio_edit_lists(source, temporary)
    restore_track_headers(source, temporary, track_number_map(source_probe, probe(temporary)))
    stage("Copying details...")
    copy_metadata_with_exiftool(source, temporary)
    baseline = restore_camera_atoms(source, temporary) if camera_atoms else None
    apply_overrides(temporary, overrides)
    if baseline is not None:
        verify_final_atoms(temporary, baseline, overrides)
    return expected_dimensions


class AlreadyFaststartError(MediaError):
    """A remux input already satisfies the requested container layout."""


class TransformCleanupError(MediaError):
    """A failed transform's temporary output could not be removed."""


def prepare_transform(
    source: Path,
    target: OutputTarget,
    *,
    mode: str,
    overrides: Overrides,
    max_long_edge: int | None = None,
    rotation: int | None = None,
    skip_unchanged_remux: bool = False,
) -> PreparedTransform:
    source_identity = file_identity(source)
    output = target.path
    temporary = temporary_output(output)
    try:
        if rotation is not None:
            source_videos = video_streams(probe(source))
            if len(source_videos) != 1:
                raise MediaError("--rotate requires exactly one video stream.")
            validated_stream_rotation(source_videos[0])
            validate_display_matrix(source_videos[0])
        layout = mp4_layout(source) if source.suffix.lower() in VIDEO_EXTENSIONS else None
        if (
            skip_unchanged_remux
            and mode == "remux"
            and rotation is None
            and not overrides.requested
            and layout is not None
            and layout.faststart is True
            and source.suffix.lower() == output.suffix.lower()
        ):
            raise AlreadyFaststartError("Source is already faststart; no changes requested.")
        camera_atoms = bool(layout and detects_camera_atoms(source, layout))
        copied = copy_transform_without_ffmpeg(
            source,
            output,
            temporary,
            mode=mode,
            overrides=overrides,
            rotation=rotation,
            layout=layout,
        )
        expected_dimensions = (
            None
            if copied
            else ffmpeg_transform(
                source,
                temporary,
                mode=mode,
                overrides=overrides,
                max_long_edge=max_long_edge,
                rotation=rotation,
                camera_atoms=camera_atoms,
            )
        )
        source_size, output_size = source.stat().st_size, temporary.stat().st_size
        if mode == "hevc" and output_size >= source_size:
            raise MediaError(
                "The HEVC video would not be smaller, so it was not saved. "
                + size_summary(source_size, output_size)
            )
        verify_files(
            source,
            temporary,
            overrides=overrides,
            mode=mode,
            expected_dimensions=expected_dimensions,
            max_long_edge=max_long_edge,
            expected_rotation=rotation,
        )
        if is_link(source) or file_identity(source) != source_identity:
            raise MediaError(f"Source changed during preparation: {source}")
        return PreparedTransform(
            source, source_identity, target, temporary, source_size, output_size
        )
    except BaseException as error:
        try:
            temporary.unlink(missing_ok=True)
        except OSError as cleanup_error:
            raise TransformCleanupError(
                f"Could not remove failed transform output: {temporary}: {cleanup_error}"
            ) from error
        raise


def report_transform(item: PreparedTransform, mode: str) -> None:
    status(f"Output: {item.target.path}", "success")
    if mode == "hevc":
        print(size_summary(item.source_size, item.output_size))


def transform(
    source_value: str | Path,
    output_value: str | Path,
    *,
    mode: str,
    overrides: Overrides,
    force: bool,
    max_long_edge: int | None = None,
    rotation: int | None = None,
) -> None:
    source, target = validate_transform_request(
        source_value, output_value, mode=mode, overrides=overrides, force=force, rotation=rotation
    )
    stage(f"Processing: {source.name}")
    item = prepare_transform(
        source,
        target,
        mode=mode,
        overrides=overrides,
        max_long_edge=max_long_edge,
        rotation=rotation,
    )
    try:
        publish(item.temporary, target)
        report_transform(item, mode)
    finally:
        item.temporary.unlink(missing_ok=True)


def publish_transforms(prepared: Sequence[PreparedTransform]) -> None:
    # Record attempted publications too: exclusive publication may link successfully
    # before an interrupted temporary-file cleanup raises.
    attempted: list[tuple[PreparedTransform, tuple[int, int, int, int], bool]] = []
    backups: list[tuple[Path, Path]] = []
    try:
        for item in prepared:
            if is_link(item.source) or file_identity(item.source) != item.source_identity:
                raise MediaError(f"Source changed before publication: {item.source}")
            target = item.target
            if target.identity is not None:
                if is_link(target.path) or file_identity(target.path) != target.identity:
                    raise MediaError(f"Output changed before publication: {target.path}")
                backup = temporary_output(target.path)
                backups.append((target.path, backup))
                backup.unlink()
                os.link(target.path, backup, follow_symlinks=False)
                if is_link(backup) or file_identity(backup) != target.identity:
                    raise MediaError(f"Output changed while backing up: {target.path}")
            identity = file_identity(item.temporary)
            attempted.append((item, identity, False))
            publish(item.temporary, target)
            attempted[-1] = (item, identity, True)
    except BaseException as error:
        rollback_errors = []
        backup_paths = dict(backups)
        for item, identity, published in reversed(attempted):
            output = item.target.path
            try:
                if not os.path.lexists(output):
                    if output in backup_paths:
                        raise MediaError(f"Output disappeared during rollback: {output}")
                    continue
                current = file_identity(output)
                if is_link(output) or current != identity:
                    if not published and item.target.identity is None:
                        continue
                    if not is_link(output) and current == item.target.identity:
                        continue
                    raise MediaError(f"Output changed during rollback: {output}")
                if output in backup_paths:
                    os.replace(backup_paths[output], output)
                else:
                    output.unlink()
            except (OSError, MediaError) as rollback_error:
                rollback_errors.append(str(rollback_error))
            except BaseException:
                # After a second interrupt, roll back the rest and report what is left: the backup
                # until it is restored, or a new output until it is removed.
                if os.path.lexists(backup_paths.get(output, output)):
                    rollback_errors.append(f"{output}: rollback interrupted")
        if rollback_errors:
            retained = [str(backup) for _, backup in backups if os.path.lexists(backup)]
            raise MediaError(
                f"Transform publication failed: {str(error) or 'interrupted'}\n"
                "Rollback also failed; retained backups:\n  - "
                + ERROR_LIST_SEPARATOR.join(rollback_errors)
                + (f"\nBackups: {', '.join(retained)}" if retained else "")
            ) from error
        remove_backups([backup for _, backup in backups])
        raise
    else:
        remove_backups([backup for _, backup in backups])


@contextmanager
def default_transform_directory(source_directory: Path, mode: str) -> Iterator[Path]:
    if mode not in {"remux", "hevc"}:
        raise MediaError(f"Unsupported transform mode: {mode}")
    with real_directory(source_directory.resolve() / mode, "output") as directory:
        yield directory


@contextmanager
def real_directory(directory: Path, purpose: str) -> Iterator[Path]:
    """Reuse or create a directory; after a failure, remove it again if it is new and empty."""
    created = False
    try:
        try:
            directory.mkdir()
            created = True
        except FileExistsError:
            pass
        identity = directory.lstat()
        if is_link_stat(identity):
            raise MediaError(f"Refusing a symbolic-link {purpose} directory: {directory}")
        if not stat.S_ISDIR(identity.st_mode):
            raise MediaError(f"{purpose.capitalize()} is not a folder: {directory}")
    except OSError as error:
        reason = error.strerror or error
        raise MediaError(f"Could not use the {purpose} folder: {directory}: {reason}") from error
    try:
        yield directory
    except BaseException:
        if created:
            try:
                current = directory.lstat()
                if (current.st_dev, current.st_ino) == (identity.st_dev, identity.st_ino):
                    directory.rmdir()
            except OSError:
                # Preserve unrelated entries and recovery backups; keep the original error.
                pass
        raise


def transform_directory(
    directory_value: str | Path,
    *,
    mode: str,
    overrides: Overrides,
    force: bool,
    max_long_edge: int | None = None,
    rotation: int | None = None,
) -> int:
    """Convert every video in a folder; return the exit code, which is 1 if a video failed."""
    requested = Path(directory_value).expanduser()
    reject_reparse_parents(requested)
    if is_link(requested):
        raise MediaError(f"Refusing a symbolic-link directory: {requested}")
    directory = requested.resolve()
    if not directory.is_dir():
        raise MediaError(f"Folder not found: {directory}")
    if mode == "hevc" and max_long_edge is not None and max_long_edge < 2:
        raise MediaError("--maxlongedge must be at least 2 pixels.")
    files = sorted(
        path
        for path in directory.iterdir()
        if not is_link(path)
        and path.is_file()
        and path.suffix.lower() in VIDEO_EXTENSIONS
        and not path.stem.lower().endswith(("_hevc", "_remux"))
    )
    if not files:
        raise MediaError(f"No videos to convert in: {directory}")
    with default_transform_directory(directory, mode) as output_directory:
        requests = [
            validate_transform_request(
                path,
                output_directory / path.name,
                mode=mode,
                overrides=overrides,
                force=force,
                rotation=rotation,
            )
            for path in files
        ]
        for _, target in requests:
            if any(
                target.path == source
                or (target.path.exists() and os.path.samefile(target.path, source))
                for source in files
            ):
                raise MediaError(f"Output aliases a batch source: {target.path}")
        existing_outputs = [target.path for _, target in requests if target.identity is not None]
        if len({(path.stat().st_dev, path.stat().st_ino) for path in existing_outputs}) != len(
            existing_outputs
        ):
            raise MediaError("Batch outputs alias each other.")
        started = time.monotonic()
        count = len(files)
        noun = "file" if count == 1 else "files"
        status(f"Preparing: {count} video {noun} in {directory}", stderr=True)
        prepared: list[PreparedTransform] = []
        skipped = 0
        failures = 0
        try:
            for index, (source, target) in enumerate(requests, 1):
                stage(f"[{index}/{count}] {source.name}")
                try:
                    item = prepare_transform(
                        source,
                        target,
                        mode=mode,
                        overrides=overrides,
                        max_long_edge=max_long_edge,
                        rotation=rotation,
                        skip_unchanged_remux=True,
                    )
                except AlreadyHevcError:
                    if mode != "hevc":
                        raise
                    skipped += 1
                    status(
                        f"Skipped: {source} (already HEVC; no downscale needed)",
                        "warning",
                        stderr=True,
                    )
                    continue
                except AlreadyFaststartError:
                    if mode != "remux":
                        raise
                    skipped += 1
                    status(
                        f"Skipped: {source} (already faststart; no changes requested)",
                        "warning",
                        stderr=True,
                    )
                    continue
                except TransformCleanupError:
                    raise
                except (MediaError, OSError) as error:
                    failures += 1
                    reason = str(error)
                    name = "" if str(source) in reason else f"{source}: "
                    status(f"Failed: {name}{reason}", "error", stderr=True)
                    continue
                prepared.append(item)
            created = len(prepared)
            if prepared:
                noun = "video" if created == 1 else "videos"
                stage(f"Saving: {created} checked {noun}")
                publish_transforms(prepared)
        finally:
            for item in prepared:
                item.temporary.unlink(missing_ok=True)
        for item in prepared:
            report_transform(item, mode)
        if count > 1 or skipped or failures:
            savings = sum(item.source_size - item.output_size for item in prepared)
            saved = f" | saved {format_size(savings)}" if mode == "hevc" and savings > 0 else ""
            status(
                f"Summary: {created} created | {skipped} skipped | {failures} failed | "
                f"elapsed {format_elapsed(time.monotonic() - started)}{saved}",
                "warning" if failures else "success",
            )
    return 1 if failures else 0


def metadata_copy(
    source_value: str | Path, target_value: str | Path, *, backup: bool = True
) -> None:
    source = require_file(source_value, "Source")
    target = require_writable_file(target_value, "Target")
    if source == target or os.path.samefile(source, target):
        raise MediaError("Source and target must be different files.")
    if media_kind(source) != media_kind(target):
        raise MediaError("Source and target must both be images or both be videos.")
    target_identity = file_identity(target)
    temporary = temporary_output(target)
    try:
        shutil.copy2(target, temporary)
        with explained_errors(temporary, target, source):
            copy_metadata_with_exiftool(source, temporary)
        baseline = None
        if source.suffix.lower() in VIDEO_EXTENSIONS and detects_camera_atoms(source):
            baseline = restore_camera_atoms(source, temporary)
        if baseline:
            verify_final_atoms(temporary, baseline, Overrides())
        changes = copy_changes(media_kind(target), camera_atoms=baseline is not None)
        errors = compare_untouched_data(target, temporary, changes)
        if errors:
            raise MediaError(
                "Metadata copy verification failed:\n  - " + ERROR_LIST_SEPARATOR.join(errors)
            )
        verify_files(source, temporary, mode="copy")
        with keep_originals({target: target_identity}) if backup else nullcontext():
            if is_link(target) or file_identity(target) != target_identity:
                raise MediaError(f"Target changed before publication: {target}")
            os.replace(temporary, target)
        status(f"Details copied to: {target}", "success")
    finally:
        if temporary.exists():
            temporary.unlink()


def file_identity(path: Path) -> tuple[int, int, int, int]:
    info = path.stat(follow_symlinks=False)
    if is_link_stat(info) or not stat.S_ISREG(info.st_mode) or not info.st_ino:
        raise MediaError(f"Cannot establish a regular-file identity: {path}")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def file_problem(path: Path) -> str | None:
    """Find a reason in the file itself for a failed edit."""
    try:
        metadata = exif_json(path)
        if not has_media_content(path, metadata):
            return unreadable(path)
        suffix = path.suffix.lower()
        if suffix in IMAGE_EXTENSIONS and image_extension(path, metadata) != suffix:
            return (
                f"Wrong extension: {path} is really a {metadata['File:FileType']} file. "
                "Correct it with media fix, then try again."
            )
    except MediaError:
        pass
    return None


@contextmanager
def explained_errors(temporary: Path, *paths: Path) -> Iterator[None]:
    """Report problems of the files the user named, not of the temporary copy."""
    try:
        yield
    except MediaError as error:
        problem = next(filter(None, map(file_problem, paths)), None)
        message = problem or str(error).replace(str(temporary), str(paths[0]))
        raise MediaError(message) from error


def prepare_edit(path_value: str | Path, overrides: Overrides) -> PreparedEdit | None:
    """Edit and check a copy; return None if the file already matches."""
    path = require_writable_file(path_value)
    media_kind(path)
    validate_overrides(overrides)
    if not overrides.requested:
        raise MediaError("Metadata editing requires at least one change.")
    identity = file_identity(path)
    temporary = temporary_output(path)
    try:
        shutil.copy2(path, temporary)
        with explained_errors(temporary, path):
            changed = apply_overrides(temporary, overrides)
        if not changed:
            temporary.unlink()
            return None
        stage("Checking the edit...")
        errors = compare_metadata(path, temporary, overrides, mode="edit")
        if errors:
            raise MediaError(
                "Metadata edit verification failed:\n  - " + ERROR_LIST_SEPARATOR.join(errors)
            )
        if filecmp.cmp(path, temporary, shallow=False):
            temporary.unlink()
            return None
        if overrides.rotation is not None:
            # ExifTool's -P preserves only whole seconds on some platforms.
            shutil.copystat(path, temporary)
        return PreparedEdit(path, temporary, identity)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


@dataclass(frozen=True)
class EditBackup:
    path: Path
    backup: Path
    # Device and inode of the empty placeholder. Moving the original over it changes them;
    # timestamp or size changes by other software do not.
    placeholder: tuple[int, int]
    # Identity the published temporary keeps at `path` (os.replace preserves it).
    published: tuple[int, int, int, int]


def inode(path: Path) -> tuple[int, int]:
    info = path.stat(follow_symlinks=False)
    return info.st_dev, info.st_ino


def current_identity(path: Path) -> tuple[int, int, int, int] | None:
    try:
        return file_identity(path)
    except FileNotFoundError:
        return None


def holds_original(item: EditBackup) -> bool:
    try:
        return inode(item.backup) != item.placeholder
    except FileNotFoundError:
        return False


def rollback_edit_backups(backups: Sequence[EditBackup]) -> list[str]:
    """Restore moved originals; keep and report any backup whose path changed meanwhile."""
    errors: list[str] = []
    for item in reversed(backups):
        try:
            if not holds_original(item):
                # The original never moved and is still at its path.
                item.backup.unlink(missing_ok=True)
                continue
            current = current_identity(item.path)
            if current is not None and current != item.published:
                errors.append(
                    f"{item.path}: changed during rollback (original kept at {item.backup})"
                )
                continue
            os.replace(item.backup, item.path)
        except BaseException as error:
            # After an error or a second interrupt, restore the rest and report kept originals.
            if holds_original(item):
                reason = error if isinstance(error, OSError) else "rollback interrupted"
                errors.append(f"{item.path}: {reason} (original kept at {item.backup})")
    return errors


def remove_backups(backups: Sequence[Path]) -> None:
    # Backups are full copies; attempt every removal before warning or re-raising an interrupt.
    interrupted: BaseException | None = None
    retained: list[str] = []
    for backup in backups:
        for _attempt in range(2):  # retry once when the removal itself was interrupted
            try:
                backup.unlink(missing_ok=True)
            except OSError as error:
                retained.append(f"{backup}: {error}")
            except BaseException as error:
                interrupted = interrupted or error
                continue
            break
        else:
            # The interrupt may land after the file is already gone.
            if os.path.lexists(backup):
                retained.append(f"{backup}: removal interrupted")
    if retained:
        # One call, so a further interrupt cannot drop some of the warnings.
        status(
            "Warning: could not remove backups:"
            + ERROR_LIST_SEPARATOR
            + ERROR_LIST_SEPARATOR.join(retained),
            "warning",
            stderr=True,
        )
    if interrupted is not None:
        raise interrupted


# os.link errors from filesystems without hard links (for example FAT and exFAT).
NO_HARD_LINKS = frozenset(
    {errno.EPERM, getattr(errno, "ENOTSUP", errno.EPERM), getattr(errno, "EOPNOTSUPP", errno.EPERM)}
)


def publish_edits(prepared: Sequence[PreparedEdit]) -> None:
    backups: list[EditBackup] = []
    try:
        for item in prepared:
            if is_link(item.path) or file_identity(item.path) != item.identity:
                raise MediaError(f"File changed before publication: {item.path}")
            published = file_identity(item.temporary)
            backup = temporary_output(item.path)
            # Record the backup before moving, so an interrupt right after the move can roll back.
            # An interrupt before this append completes can leave the empty placeholder behind.
            backups.append(EditBackup(item.path, backup, inode(backup), published))
            os.replace(item.path, backup)
            # A file swapped in after the check is now the backup; rollback restores it.
            if is_link(backup) or file_identity(backup) != item.identity:
                raise MediaError(f"File changed before publication: {item.path}")
            try:
                # Exclusive: never overwrite a file created at the path since the move.
                os.link(item.temporary, item.path, follow_symlinks=False)
            except FileExistsError as error:
                raise MediaError(f"File changed before publication: {item.path}") from error
            except OSError as error:
                if error.errno not in NO_HARD_LINKS:
                    raise
                raise MediaError(
                    f"Could not save the edit; hard-link support is required: {item.path}: {error}"
                ) from error
            item.temporary.unlink()
    except BaseException as error:
        rollback_errors = rollback_edit_backups(backups)
        if rollback_errors:
            raise MediaError(
                f"Edit publication failed: {str(error) or 'interrupted'}\nRollback also failed:\n  - "
                + ERROR_LIST_SEPARATOR.join(rollback_errors)
            ) from error
        if isinstance(error, MediaError):
            raise
        if not isinstance(error, Exception):
            raise
        raise MediaError(f"Edit publication failed: {error}") from error
    else:
        remove_backups([item.backup for item in backups])
    finally:
        for item in prepared:
            item.temporary.unlink(missing_ok=True)


@contextmanager
def keep_originals(originals: Mapping[Path, tuple[int, int, int, int]]) -> Iterator[None]:
    """Keep originals in backup/ while the caller replaces them; earlier backups stay as they are.

    Hard links cost no copy, and hold the original before anything is published.
    """
    new: list[tuple[Path, Path]] = []
    earlier: list[Path] = []
    parent = next(iter(originals)).parent
    with real_directory(parent / "backup", "backup") as directory:
        try:
            for path, identity in originals.items():
                backup = directory / path.name
                # Record first, so an interrupt right after the link can still remove it.
                new.append((path, backup))
                try:
                    os.link(path, backup, follow_symlinks=False)
                except FileExistsError as error:
                    new.pop()
                    info = backup.lstat()
                    if is_link_stat(info) or not stat.S_ISREG(info.st_mode):
                        raise MediaError(f"Backup is not a regular file: {backup}") from error
                    earlier.append(backup)
                    continue
                except OSError as error:
                    raise MediaError(
                        f"Could not keep a backup: {path}: {error}. "
                        "Use a drive that supports hard links."
                    ) from error
                if file_identity(backup) != identity:
                    raise MediaError(f"File changed before publication: {path}")
            yield
        except BaseException:
            remove_unneeded_backups(new)
            raise
    if new:
        status(f"Originals kept in: {directory}", stderr=True)
    if len(earlier) == 1:
        status(f"Earlier backup left unchanged: {earlier[0]}", stderr=True)
    elif earlier:
        status(f"Earlier backups left unchanged: {len(earlier)} files in {directory}", stderr=True)


def remove_unneeded_backups(backups: Sequence[tuple[Path, Path]]) -> None:
    for path, backup in backups:
        try:
            # Remove the link only while the original is still, or again, at its own path.
            if inode(path) == inode(backup):
                backup.unlink()
                continue
        except OSError:
            pass
        if os.path.lexists(backup):
            status(f"Original kept at: {backup}", "warning", stderr=True)


def edit_file(path_value: str | Path, overrides: Overrides, *, backup: bool = True) -> None:
    prepared = prepare_edit(path_value, overrides)
    if prepared is None:
        path = require_writable_file(path_value)
        status(f"No changes needed: {path}", "success")
        return
    try:
        with keep_originals({prepared.path: prepared.identity}) if backup else nullcontext():
            publish_edits((prepared,))
    finally:
        prepared.temporary.unlink(missing_ok=True)
    status(f"Updated: {prepared.path}", "success")


def edit_directory(
    directory_value: str | Path, overrides: Overrides, *, backup: bool = True
) -> None:
    requested = Path(directory_value).expanduser()
    reject_reparse_parents(requested)
    if is_link(requested):
        raise MediaError(f"Refusing a symbolic-link target: {requested}")
    directory = requested.resolve()
    if not directory.is_dir():
        raise MediaError(f"Folder not found: {directory}")
    validate_overrides(overrides)
    if not overrides.requested:
        raise MediaError("Directory editing requires at least one metadata change.")
    files = sorted(
        path
        for path in directory.iterdir()
        if not is_link(path) and path.is_file() and path.suffix.lower() in MEDIA_EXTENSIONS
    )
    if not files:
        raise MediaError(f"No supported media files found in: {directory}")
    started = time.monotonic()
    count = len(files)
    noun = "file" if count == 1 else "files"
    status(f"Preparing: {count} media {noun} in {directory}", stderr=True)
    prepared: list[PreparedEdit] = []
    unchanged: list[Path] = []
    try:
        for index, path in enumerate(files, 1):
            stage(f"[{index}/{count}] {path.name}")
            if (item := prepare_edit(path, overrides)) is None:
                unchanged.append(path)
            else:
                prepared.append(item)
        if prepared:
            noun = "file" if len(prepared) == 1 else "files"
            stage(f"Saving: {len(prepared)} checked {noun}")
            originals = {item.path: item.identity for item in prepared}
            with keep_originals(originals) if backup else nullcontext():
                publish_edits(prepared)
    finally:
        for item in prepared:
            item.temporary.unlink(missing_ok=True)
    for path in unchanged:
        status(f"No changes needed: {path}", "success")
    for item in prepared:
        status(f"Updated: {item.path}", "success")
    if count > 1:
        elapsed = format_elapsed(time.monotonic() - started)
        status(
            f"Summary: {len(prepared)} updated | {len(unchanged)} unchanged | elapsed {elapsed}",
            "success",
        )


def print_technical_details(path: Path, kind: str, data: dict[str, Any]) -> None:
    print("\nTechnical details:")
    if kind == "video":
        layout = mp4_layout(path)
        print("Boxes: " + " -> ".join(box.kind for box in layout.top_level))
        print(f"Fragmented: {'yes' if layout.fragmented else 'no'}")
        print(f"Xiaomi/Android atoms: {'yes' if detects_xiaomi(path, layout) else 'no'}")
        if (bitrate := data.get("format", {}).get("bit_rate")) is not None:
            print(f"Bitrate: {bitrate} bit/s")
    for stream in data.get("streams", []):
        print("Stream: " + safe_text(", ".join(inspection_stream_details(stream, kind))))


def rotation_text(rotation: float) -> str:
    degrees = 180 - (180 - rotation) % 360
    direction: dict[float, str] = {0: "none", -90: "-90 (clockwise)", 90: "90 (counterclockwise)"}
    return direction.get(degrees, f"{degrees:g}")


def photo_details(metadata: dict[str, Any]) -> dict[str, str]:
    orientation = metadata.get("IFD0:Orientation", metadata.get("XMP-tiff:Orientation", 1))
    # HEIC viewers use only the container rotation; other formats use the orientation tag.
    if (quarter_turns := metadata.get("QuickTime:Rotation")) is not None:
        orientation = {0: 1, 1: 8, 2: 3, 3: 6}.get(quarter_turns)
    rotations = {value: rotation for rotation, value in IMAGE_ROTATIONS.items()}
    size = str(metadata.get("Composite:ImageSize", "unknown")).split()
    if orientation in {5, 6, 7, 8}:
        size.reverse()
    return {
        "Dimensions": " x ".join(size),
        "Rotation": rotation_text(rotations[orientation])
        if orientation in rotations
        else "mirrored",
    }


def video_details(path: Path, data: dict[str, Any]) -> dict[str, str]:
    details: dict[str, str] = {}
    duration = numeric_time(data.get("format", {}).get("duration"))
    if duration is not None:
        details["Duration"] = format_elapsed(duration)
    video = video_stream(data)
    if video is not None:
        width, height = effective_dimensions(video)
        details["Dimensions"] = f"{width} x {height}"
        if rate := frame_rate(video):
            details["Frame rate"] = f"{round(rate, 2):g} fps"
        details["Video codec"] = str(video.get("codec_name", "unknown"))
    audio = [
        str(stream.get("codec_name", "unknown"))
        for stream in data.get("streams", [])
        if stream.get("codec_type") == "audio"
    ]
    details["Audio codec"] = ", ".join(audio) or "none"
    if video is not None:
        details["Rotation"] = rotation_text(stream_rotation(video))
    layout = mp4_layout(path)
    details["Faststart"] = (
        "not applicable (fragmented)" if layout.fragmented else "yes" if layout.faststart else "no"
    )
    return details


def coordinate_text(value: float) -> str:
    return f"{round(value, 6) + 0.0:.6f}".rstrip("0").rstrip(".")


def edited_details(metadata: dict[str, Any], kind: str) -> dict[str, str]:
    """Show what `media` can edit in the form that its options accept."""
    date = capture_date(metadata, kind) or ""
    gps = gps_value(metadata)
    details = {
        "Date": "none"
        if not date or date.startswith("0000")
        else re.sub(r"^(\d{4}):(\d\d):(\d\d)", r"\1-\2-\3", date),
        "GPS": ", ".join(map(coordinate_text, gps)) if gps else "none",
    }
    if camera := dict.fromkeys(map(str, camera_values(metadata).values())):
        details["Camera"] = " ".join(camera)
    details["Tags"] = ", ".join(current_tags(metadata)) or "none"
    return details


def inspection_stream_details(stream: dict[str, Any], kind: str) -> list[str]:
    details = [
        f"stream {stream.get('index', '?')}",
        stream.get("codec_type", "unknown"),
        stream.get("codec_name", "unknown"),
    ]
    if stream.get("codec_type") == "video":
        details.append(f"stored={stream.get('width')}x{stream.get('height')}")
        if kind == "video":
            width, height = effective_dimensions(stream)
            details.extend(
                [
                    f"display={width}x{height}",
                    f"rotation={stream_rotation(stream):g}",
                    f"fps={stream.get('avg_frame_rate', 'unknown')}",
                ]
            )
        details.extend(
            [
                f"pix_fmt={stream.get('pix_fmt', 'unknown')}",
                "color=" + "/".join(str(stream.get(field, "unknown")) for field in COLOR_FIELDS),
            ]
        )
    elif stream.get("codec_type") == "audio":
        details.extend(
            [
                f"rate={stream.get('sample_rate', 'unknown')}",
                f"channels={stream.get('channels', 'unknown')}",
            ]
        )
    if stream.get("bit_rate") is not None:
        details.append(f"bitrate={stream['bit_rate']}")
    return details


def inspect_with_exiftool(path: Path, *, show_all: bool, validate: bool) -> None:
    exiftool = require_tool("exiftool")
    if show_all:
        print("\nMetadata:", flush=True)
        run(
            [
                exiftool,
                "-a",
                "-G1",
                "-s",
                "-api",
                "QuickTimeUTC=1",
                "-api",
                "LargeFileSupport=1",
                str(path),
            ],
            capture=False,
        )
    if validate:
        print("\nValidation:", flush=True)
        run(
            [
                exiftool,
                "-validate",
                "-warning",
                "-error",
                "-a",
                "-G1",
                "-s",
                "-api",
                "LargeFileSupport=1",
                str(path),
            ],
            capture=False,
        )


def inspect_file(path_value: str | Path, *, show_all: bool, validate: bool) -> None:
    path = require_file(path_value)
    kind = media_kind(path)
    metadata = exif_json(path, (*IMPORTANT_TAGS, "-ImageSize"))
    if not has_media_content(path, metadata):
        raise MediaError(unreadable(path))
    data = probe(path) if kind == "video" or show_all else {}
    details = {
        "File": str(path),
        "Type": f"{metadata['File:FileType']} {'video' if kind == 'video' else 'photo'}",
        "Size": format_size(path.stat().st_size),
        **(video_details(path, data) if kind == "video" else photo_details(metadata)),
        **edited_details(metadata, kind),
    }
    for name, value in details.items():
        print(f"{name}: {safe_text(value)}")
    if show_all:
        print_technical_details(path, kind, data)
    inspect_with_exiftool(path, show_all=show_all, validate=validate)


def show_gps(path_value: str | Path) -> None:
    path = require_file(path_value)
    output = run(
        [
            require_tool("exiftool"),
            "-a",
            "-G1",
            "-s",
            "-n",
            "-GPS*",
            "-LocationInformation",
            str(path),
        ],
        failure=unreadable(path),
    ).stdout
    print(output, end="")
    if not re.search(r"GPSLatitude|GPSCoordinates|LocationInformation", output):
        status(f"No GPS coordinates: {path}", "warning", stderr=True)


def validation_files(path_value: str | Path) -> list[Path]:
    requested = Path(path_value).expanduser()
    reject_reparse_parents(requested)
    if is_link(requested):
        raise MediaError(f"Refusing a symbolic-link target: {requested}")
    path = requested.resolve()
    if path.is_file():
        media_kind(path)
        return [path]
    if not path.is_dir():
        raise MediaError(f"File or folder not found: {path}")
    return sorted(
        candidate
        for candidate in path.iterdir()
        if not is_link(candidate)
        and candidate.is_file()
        and candidate.suffix.lower() in MEDIA_EXTENSIONS
    )


def image_extension(path: Path, metadata: dict[str, Any]) -> str:
    file_type = metadata.get("File:FileType")
    mime_type = metadata.get("File:MIMEType")
    if not isinstance(file_type, str) or not isinstance(mime_type, str):
        raise MediaError("missing detected image format")
    extensions = IMAGE_FORMATS.get((file_type, mime_type))
    if extensions is None:
        raise MediaError(f"unsupported or ambiguous image format: {file_type} ({mime_type})")
    suffix = path.suffix.lower()
    return suffix if suffix in extensions else extensions[0]


def archive_metadata_errors(path: Path, metadata: dict[str, Any] | None = None) -> list[str]:
    try:
        metadata = metadata or exif_json(path)
    except MediaError as error:
        return [str(error)]
    errors = gps_validation_errors(metadata)
    if path.suffix.lower() in IMAGE_EXTENSIONS:
        try:
            extension = image_extension(path, metadata)
            if extension != path.suffix.lower():
                errors.append(
                    f"image extension mismatch: expected {extension}, found {path.suffix}"
                )
        except MediaError as error:
            errors.append(str(error))
    return errors


def archive_video_errors(path: Path) -> list[str]:
    if path.suffix.lower() not in VIDEO_EXTENSIONS:
        return []
    try:
        faststart = mp4_layout(path).faststart
    except MediaError as error:
        return [str(error)]
    if faststart is not True:
        return ["video is not faststart"]
    return []


def archive_file_errors(path: Path, metadata: dict[str, Any] | None = None) -> list[str]:
    errors = archive_metadata_errors(path, metadata)
    errors.extend(archive_video_errors(path))
    return errors


def print_archive_result(path: Path, errors: Sequence[str]) -> bool:
    if not errors:
        status(f"OK: {safe_text(str(path))}", "success")
        return True
    status(f"FAILED: {safe_text(str(path))}", "error")
    for error in errors:
        print(f"  - {safe_text(error)}")
    return False


def print_archive_summary(files: Sequence[Path], failed: Sequence[Path]) -> None:
    status(f"\nScanned: {len(files)} file(s)")
    status(f"Failed: {len(failed)} file(s)", "error" if failed else "success")
    if failed:
        print("Failed files:")
        for path in failed:
            print(f"  {safe_text(str(path))}")


def validate_archive(path_value: str | Path = ".", *, move_failed: bool = True) -> int:
    files = validation_files(path_value)
    if not files:
        status("No supported media files found.", "warning")
        print_archive_summary(files, ())
        return 1
    require_tool("exiftool")
    directory = files[0].parent
    move_failed = move_failed and directory.name != "failed"
    try:
        identities = {path: file_identity(path) for path in files} if move_failed else {}
    except OSError as error:
        raise MediaError(f"Could not prepare validation files: {error}") from error
    failed: list[Path] = []
    for batch in itertools.batched(files, EXIF_BATCH_SIZE, strict=False):
        stage(f"Reading metadata: {batch[0].name}")
        metadata = exif_json_many(batch)
        for path in batch:
            if not print_archive_result(path, archive_file_errors(path, metadata.get(path))):
                failed.append(path)
    print_archive_summary(files, failed)
    if failed and move_failed:
        move_failed_files(failed, identities)
    return 1 if failed else 0


def move_failed_files(
    files: Sequence[Path], identities: dict[Path, tuple[int, int, int, int]]
) -> None:
    if sys.platform == "win32" or not PINNED_DIRECTORY_SUPPORTED:
        raise MediaError(
            "Moving failed files requires no-follow directory descriptors. "
            "Use --no-move-failed on this platform."
        )
    destination = files[0].parent / "failed"
    moves = [PreparedRename(path, destination / path.name, identities[path]) for path in files]
    try:
        if is_link(destination):
            raise MediaError(f"Refusing a symbolic-link failed directory: {destination}")
        if os.path.lexists(destination) and not destination.is_dir():
            raise MediaError(f"Failed destination is not a folder: {destination}")
        for item in moves:
            require_rename_identity(item.source, item.identity, "failed-file move")
            if os.path.lexists(item.output):
                raise MediaError(f"Failed-file destination already exists: {item.output}")
        destination.mkdir(exist_ok=True)
        # Pin the destination so replacing it with a symlink cannot redirect writes or rollback.
        descriptor = os.open(destination, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            publish_renames(moves, operation="failed-file move", output_directory_fd=descriptor)
        finally:
            os.close(descriptor)
    except OSError as error:
        raise MediaError(f"Failed-file move failed: {error}") from error
    for item in moves:
        status(f"Moved: {item.source} -> {item.output}")


def prepare_extension_fixes(files: Sequence[Path]) -> list[PreparedRename]:
    fixes: list[PreparedRename] = []
    outputs: set[Path] = set()
    for batch in itertools.batched(files, EXIF_BATCH_SIZE, strict=False):
        # Identities come first so that a file changed after its metadata was read is refused.
        identities = {source: file_identity(source) for source in map(require_writable_file, batch)}
        metadata = exif_json_many(tuple(identities))
        for source, identity in identities.items():
            extension = image_extension(source, metadata.get(source) or exif_json(source))
            if source.suffix.lower() == extension:
                continue
            output = source.with_suffix(extension)
            if os.path.lexists(output) or output in outputs:
                raise MediaError(f"Extension fix destination already exists or collides: {output}")
            outputs.add(output)
            fixes.append(PreparedRename(source, output, identity))
    return fixes


def require_rename_identity(
    path: Path,
    identity: tuple[int, int, int, int],
    operation: str,
    *,
    directory_fd: int | None = None,
) -> None:
    info = os.stat(
        path if directory_fd is None else path.name,
        dir_fd=directory_fd,
        follow_symlinks=False,
    )
    actual = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    if is_link_stat(info) or not stat.S_ISREG(info.st_mode) or actual != identity:
        raise MediaError(f"File changed during {operation}: {path}")


def rename_output_exists(path: Path, directory_fd: int | None) -> bool:
    try:
        os.stat(
            path if directory_fd is None else path.name,
            dir_fd=directory_fd,
            follow_symlinks=False,
        )
    except FileNotFoundError:
        return False
    return True


def publish_renames(
    items: Sequence[PreparedRename],
    *,
    operation: str,
    output_directory_fd: int | None = None,
) -> None:
    def require_output_directory(path: Path) -> None:
        if output_directory_fd is None:
            return
        actual = path.parent.stat(follow_symlinks=False)
        expected = os.fstat(output_directory_fd)
        if not stat.S_ISDIR(actual.st_mode) or (actual.st_dev, actual.st_ino) != (
            expected.st_dev,
            expected.st_ino,
        ):
            raise MediaError(f"Destination directory changed during {operation}: {path.parent}")

    linked: list[PreparedRename] = []
    try:
        # Exclusive links prevent overwriting a destination even if it appears after preflight.
        # Keep every original name until all destination links have been verified.
        for item in items:
            require_output_directory(item.output)
            require_rename_identity(item.source, item.identity, operation)
            # Record before linking so an interrupt right after the link is rolled back.
            linked.append(item)
            try:
                os.link(
                    item.source,
                    item.output if output_directory_fd is None else item.output.name,
                    dst_dir_fd=output_directory_fd,
                    follow_symlinks=False,
                )
            except OSError as error:
                linked.pop()
                raise MediaError(
                    f"Could not create destination; hard-link support is required: {item.output}: {error}"
                ) from error
            require_rename_identity(
                item.output, item.identity, operation, directory_fd=output_directory_fd
            )
        for item in linked:
            require_output_directory(item.output)
            require_rename_identity(item.source, item.identity, operation)
            require_rename_identity(
                item.output, item.identity, operation, directory_fd=output_directory_fd
            )
            item.source.unlink()
    except BaseException as error:
        rollback_errors = []
        for item in reversed(linked):
            try:
                if not rename_output_exists(item.output, output_directory_fd) and os.path.lexists(
                    item.source
                ):
                    # Interrupted before the link was created; the source was never touched.
                    require_rename_identity(item.source, item.identity, operation)
                    continue
                require_rename_identity(
                    item.output, item.identity, operation, directory_fd=output_directory_fd
                )
                if not os.path.lexists(item.source):
                    os.link(
                        item.output if output_directory_fd is None else item.output.name,
                        item.source,
                        src_dir_fd=output_directory_fd,
                        follow_symlinks=False,
                    )
                require_rename_identity(item.source, item.identity, operation)
                if output_directory_fd is None:
                    item.output.unlink()
                else:
                    os.unlink(item.output.name, dir_fd=output_directory_fd)
            except BaseException as rollback_error:
                # After an error or a second interrupt, roll back the rest and report this item.
                reason = (
                    rollback_error
                    if isinstance(rollback_error, OSError | MediaError)
                    else "rollback interrupted"
                )
                rollback_errors.append(f"{item.output}: {reason}")
        if rollback_errors:
            raise MediaError(
                f"{operation.capitalize()} failed: {str(error) or 'interrupted'}\n"
                "Rollback incomplete; retained paths:\n  - "
                + ERROR_LIST_SEPARATOR.join(rollback_errors)
            ) from error
        if not isinstance(error, Exception):
            raise
        raise MediaError(f"{operation.capitalize()} failed: {error}") from error


def publish_extension_fixes(fixes: Sequence[PreparedRename]) -> None:
    publish_renames(fixes, operation="extension fix")


def fix_extensions(path_value: str | Path = ".", *, dry_run: bool = False) -> None:
    requested = Path(path_value).expanduser()
    reject_reparse_parents(requested)
    if is_link(requested):
        raise MediaError(f"Refusing a symbolic-link target: {requested}")
    files = [
        path for path in validation_files(requested) if path.suffix.lower() in IMAGE_EXTENSIONS
    ]
    if not files:
        raise MediaError("No supported image files found.")
    require_tool("exiftool")
    try:
        fixes = prepare_extension_fixes(files)
        if not dry_run:
            publish_extension_fixes(fixes)
    except OSError as error:
        raise MediaError(f"Extension fix failed: {error}") from error
    for item in fixes:
        status(f"{'Would rename' if dry_run else 'Renamed'}: {item.source} -> {item.output}")
    status(
        f"{'Would fix' if dry_run else 'Fixed'}: {len(fixes)} file(s); "
        f"unchanged: {len(files) - len(fixes)} file(s)"
    )
