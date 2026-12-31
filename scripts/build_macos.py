"""Build the Mac archive from the locked mise tools and test it before export."""

import gzip
import hashlib
import platform
import shutil
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory

from media import VERSION_LABEL, __version__
from media.updates import MACOS_ASSET as ARCHIVE

LAUNCHER = f"""#!/bin/sh
root=$(/usr/bin/dirname "$0") || exit 1
exec "$root/runtime-{__version__}/bin/python3" -I -S -B -c \\
    'import sys; sys._media_runtime=True; import media.__main__' "$@"
"""
TOOLS = tomllib.loads(Path("mise.toml").read_text())["tools"]
JELLYFIN = TOOLS["github:jellyfin/jellyfin-ffmpeg"]["version"]


def where(name: str) -> Path:
    return Path(subprocess.check_output(["mise", "where", name], text=True).strip())


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def macos(app: Path) -> None:
    runtime = app / f"runtime-{__version__}"
    tools = runtime / "tools"
    tools.mkdir(parents=True)
    (runtime / "bin").mkdir()
    (app / "media").write_text(LAUNCHER)
    (app / "media").chmod(0o755)
    python = where("python")
    if (
        python.resolve() != Path(sys.base_prefix).resolve()
        or platform.python_version() != TOOLS["python"]
    ):
        raise ValueError("Build with the pinned mise interpreter")
    shutil.copy(sys.executable, runtime / "bin/python3")
    stdlib = Path("lib") / f"python{sys.version_info.major}.{sys.version_info.minor}"
    shutil.copytree(
        python / stdlib,
        runtime / stdlib,
        ignore=shutil.ignore_patterns(
            "__pycache__",
            "site-packages",
            "ensurepip",
            "idlelib",
            "tkinter",
            "_tkinter.*",
            "config-*-darwin",
            "venv",
            "*.pyc",
        ),
    )
    package = runtime / stdlib / "media"
    package.mkdir()
    for path in Path("src/media").glob("*.py"):
        if path.is_symlink():
            raise ValueError(f"Refusing a linked module: {path}")
        shutil.copy(path, package)
    ffmpeg = where("github:jellyfin/jellyfin-ffmpeg")
    for name in ("ffmpeg", "ffprobe"):
        shutil.copy(ffmpeg / name, tools)
    bento = where("http:bento4")
    for name in ("mp4extract", "mp4edit"):
        shutil.copy(bento / "bin" / name, tools)
    qt = where("http:qt-faststart")
    subprocess.run(
        [
            "cc",
            "-O2",
            "-mmacosx-version-min=13.0",
            qt / "tools/qt-faststart.c",
            "-o",
            tools / "qt-faststart",
        ],
        check=True,
    )
    exif = where("http:exiftool")
    shutil.copytree(exif / "lib", tools / "lib")
    # Never resolve Perl from the caller's PATH. The licenses require a dated note.
    script = (exif / "exiftool").read_bytes()
    (tools / "exiftool").write_bytes(
        script.replace(
            b"#!/usr/bin/env perl\n",
            b"#!/usr/bin/perl\n# Media Toolkit changed the line above on 2026-12-31.\n",
            1,
        )
    )
    (tools / "exiftool").chmod(0o755)
    licenses = runtime / "licenses"
    licenses.mkdir()
    shutil.copy("LICENSE", runtime)
    shutil.copy(bento / "docs/LICENSE.txt", licenses / "Bento4.txt")
    shutil.copy(qt / "COPYING.GPLv3", licenses / "FFmpeg.txt")
    shutil.copy(qt / "tools/qt-faststart.c", licenses)
    shutil.copy(exif / "README", licenses / "ExifTool.txt")
    (licenses / "FFmpeg-source.txt").write_text(
        f"https://github.com/jellyfin/jellyfin-ffmpeg/tree/v{JELLYFIN}\n"
    )
    for notice in ("THIRD_PARTY.md", "scripts/ffmpeg-notices.txt", "scripts/python-notices.txt"):
        shutil.copy(notice, licenses)
    shutil.copy("README.md", runtime)
    for binary in [
        runtime / "bin/python3",
        *(tools / name for name in ("ffmpeg", "ffprobe", "mp4extract", "mp4edit", "qt-faststart")),
    ]:
        subprocess.run(["codesign", "--verify", binary], check=True)


def smoke(archive: Path, work: Path) -> None:
    installed = work / "Installed 日本語"
    installed.mkdir()
    subprocess.run(["tar", "-xzf", archive, "-C", installed], check=True)
    runtime = installed / f"runtime-{__version__}"
    command = installed / "media"
    tools = runtime / "tools"
    env = {"HOME": str(work), "PATH": "/usr/bin:/bin"}

    def run(*args: str | Path) -> str:
        return subprocess.check_output(args, cwd=work, env=env, text=True, timeout=60)

    if run(command, "--version").strip() != VERSION_LABEL:
        raise ValueError("Installed CLI does not match the release")
    if run(tools / "exiftool", "-ver").strip() != TOOLS["http:exiftool"]["version"]:
        raise ValueError("Unexpected ExifTool version")
    if "yuv420p10le" not in run(tools / "ffmpeg", "-hide_banner", "-h", "encoder=libx265"):
        raise ValueError("Missing 10-bit x265")
    movie = work / "Sample 動画.mp4"
    run(
        tools / "ffmpeg",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=128x96:rate=25",
        "-vf",
        "setparams=range=tv:colorspace=bt709:color_trc=bt709:color_primaries=bt709",
        "-t",
        "1",
        "-c:v",
        "libx264",
        "-crf",
        "1",
        movie,
    )
    run(command, "inspect", movie)
    run(command, "remux", movie)
    run(command, "verify", movie, work / "remux" / movie.name)
    run(command, "hevc", movie, "-r", "1080p")
    run(command, "verify", movie, work / "hevc" / movie.name, "--mode", "hevc")
    run(tools / "mp4extract", "moov", movie, work / "moov")
    run(tools / "mp4edit", "--remove", "moov/udta", movie, work / "test.mp4")


def archive_entry(entry: tarfile.TarInfo) -> tarfile.TarInfo:
    if not entry.isfile():
        raise ValueError(f"Unexpected link or special file: {entry.name}")
    mode = 0o755 if entry.mode & 0o111 else 0o644
    return entry.replace(uid=0, gid=0, uname="", gname="", mtime=0, mode=mode, deep=False)


def main() -> None:
    if (sys.platform, platform.machine()) != ("darwin", "arm64"):
        raise SystemExit("This build requires Apple Silicon.")
    dist = Path.cwd() / "dist"
    if dist.is_symlink():
        raise SystemExit("Refusing a linked output directory")
    dist.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=dist) as directory:
        work = Path(directory)
        app = work / "app"
        macos(app)
        archive = work / ARCHIVE
        with (
            gzip.GzipFile(archive, "wb", compresslevel=6, mtime=0) as compressed,
            tarfile.open(fileobj=compressed, mode="w") as bundle,
        ):
            for path in sorted(app.rglob("*")):
                if path.is_file():
                    bundle.add(
                        path, arcname=path.relative_to(app), recursive=False, filter=archive_entry
                    )
        smoke(archive, work)
        print(f"Tested {archive.name} ({archive.stat().st_size:,} bytes) SHA-256 {sha256(archive)}")
        archive.replace(dist / archive.name)


if __name__ == "__main__":
    main()
