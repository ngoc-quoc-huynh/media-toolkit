"""Exercise a real per-user installation on a disposable Windows CI runner."""

import os
import shutil
import subprocess
import sys
import tomllib
import winreg
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from media import VERSION_LABEL, __version__

INSTALLER = "media-toolkit-windows-x64-setup.exe"
TOOLS = tomllib.loads(Path("mise.toml").read_text())["tools"]
SILENT = ("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART")


def user_path() -> str:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
        try:
            return winreg.QueryValueEx(key, "Path")[0]
        except FileNotFoundError:
            return ""


def smoke(app: Path) -> None:
    tools = app / f"runtime-{__version__}/tools"
    exe = app / "media.exe"
    env = dict(os.environ, PATH=str(Path(os.environ["SYSTEMROOT"]) / "System32"))
    with TemporaryDirectory() as folder:

        def run(*args: str | Path) -> bytes:
            return subprocess.check_output(args, cwd=folder, env=env, timeout=60)

        assert run(exe, "--version").strip() == VERSION_LABEL.encode()
        assert b"Media Toolkit" in run(exe, "--help")
        assert (
            run(tools / "exiftool.exe", "-ver").strip().decode()
            == TOOLS["http:exiftool"]["version"]
        )
        assert b"yuv420p10le" in run(tools / "ffmpeg.exe", "-hide_banner", "-h", "encoder=libx265")
        # The runner's code page holds only the first word.
        movie = Path(folder) / "Müller 動画 & test.mp4"
        run(
            tools / "ffmpeg.exe",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=s=64x64",
            "-frames:v",
            "1",
            movie,
        )
        run(tools / "ffprobe.exe", "-v", "error", movie)
        run(exe, movie, "-t", "Grüße 東京")
        assert "Grüße 東京".encode() in run(exe, "inspect", movie)
        run(tools / "mp4extract.exe", "moov", movie, "moov")
        run(tools / "mp4edit.exe", "--remove", "moov/udta", movie, "edited.mp4")


def main() -> None:
    app = Path(os.environ["LOCALAPPDATA"]) / "Programs/Media Toolkit"
    if os.environ.get("GITHUB_ACTIONS") != "true" or app.exists():
        sys.exit("Use a clean Windows GitHub runner.")
    original = user_path()
    expected = f"{original};{app}" if original else str(app)
    setup = [Path("dist").resolve() / INSTALLER, *SILENT]
    subprocess.run(setup, check=True, timeout=300)
    assert user_path() == expected
    command = shutil.which("media", path=winreg.ExpandEnvironmentStrings(expected))
    assert command and Path(command) == app / "media.exe"
    smoke(app)

    # Updating while the command runs must work and leave the PATH unchanged.
    with (app / "media.exe").open("rb"):
        subprocess.run(setup, check=True, timeout=300)
    assert user_path() == expected
    smoke(app)

    with (app / "version.txt").open("rb"):
        assert subprocess.run(setup, check=False, timeout=300).returncode != 0
    smoke(app)
    keep = app / "unrelated.txt"
    keep.write_text("keep")
    subprocess.run([app / "unins000.exe", *SILENT], check=True, timeout=120)
    deadline = monotonic() + 30
    while (app / "unins000.exe").exists() and monotonic() < deadline:
        sleep(0.25)
    assert user_path() == original
    assert list(app.iterdir()) == [keep]
    assert keep.read_text() == "keep"


if __name__ == "__main__":
    main()
