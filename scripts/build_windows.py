"""Build the x64 installer from the locked mise tools."""

import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from media import __version__
from media.updates import WINDOWS_ASSET as INSTALLER

ROOT = Path(__file__).resolve().parents[1]


def where(name: str) -> Path:
    return Path(subprocess.check_output(["mise", "where", name], text=True).strip())


def stage_tools(runtime: Path) -> None:
    tools = runtime / "tools"
    tools.mkdir()
    ffmpeg = where("github:GyanD/codexffmpeg")
    bento = where("http:bento4")
    (exif,) = where("http:exiftool").glob("exiftool-*")
    for folder, names in ((ffmpeg, ("ffmpeg", "ffprobe")), (bento, ("mp4edit", "mp4extract"))):
        for name in names:
            shutil.copyfile(folder / "bin" / f"{name}.exe", tools / f"{name}.exe")
    # Bento4 expects UTF-8 file names, but Windows passes them in the system code page by default.
    for name in ("mp4edit", "mp4extract"):
        subprocess.run(
            [
                "mt",
                "-nologo",
                "-manifest",
                ROOT / "scripts/utf8.manifest",
                f"-outputresource:{tools / name}.exe;#1",
            ],
            check=True,
        )
    shutil.copyfile(exif / "exiftool(-k).exe", tools / "exiftool.exe")
    shutil.copytree(exif / "exiftool_files", tools / "exiftool_files")
    shutil.copyfile(ffmpeg / "LICENSE", runtime / "FFmpeg-LICENSE.txt")
    # Lists the exact FFmpeg commit, build options and library versions.
    shutil.copyfile(ffmpeg / "README.txt", runtime / "FFmpeg-source.txt")
    shutil.copyfile(bento / "docs/LICENSE.txt", runtime / "Bento4-LICENSE.txt")


def main() -> None:
    if sys.platform != "win32":
        raise SystemExit("Use the Windows release workflow.")
    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    compiler = Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe")
    with TemporaryDirectory(dir=dist) as folder:
        work = Path(folder)
        runtime = work / f"runtime-{__version__}"
        python = runtime / "bin"
        shutil.copytree(
            sys.base_prefix,
            python,
            ignore=shutil.ignore_patterns(
                "__pycache__",
                "site-packages",
                "Scripts",
                "include",
                "libs",
                "test",
                "tcl",
                # mise adds these to Python.
                "python3.exe",
                "pip*.cmd",
            ),
        )
        shutil.copytree(
            ROOT / "src/media", python / "Lib/media", ignore=shutil.ignore_patterns("__pycache__")
        )
        for name in (
            "LICENSE",
            "THIRD_PARTY.md",
            "scripts/ffmpeg-notices.txt",
            "scripts/python-notices.txt",
        ):
            shutil.copy(ROOT / name, runtime)
        stage_tools(runtime)
        (work / "version.txt").write_text(__version__, encoding="ascii")
        subprocess.run(
            [
                "cl",
                "/nologo",
                "/O2",
                "/MT",
                "/W4",
                "/WX",
                "/Femedia.exe",
                ROOT / "scripts/launcher.c",
            ],
            cwd=work,
            check=True,
        )
        subprocess.run(
            [
                compiler,
                f"/DVersion={__version__}",
                f"/DApp={work}",
                f"/O{work}",
                f"/F{Path(INSTALLER).stem}",
                ROOT / "scripts/installer.iss",
            ],
            check=True,
        )
        (work / INSTALLER).replace(dist / INSTALLER)


if __name__ == "__main__":
    main()
