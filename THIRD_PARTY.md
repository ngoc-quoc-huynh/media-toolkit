# Third-party software

The Media Toolkit source code uses the [BSD-3-Clause license](LICENSE). The downloads also contain the
separate programs below, which keep their own licenses.

| Program | License | Source code |
| --- | --- | --- |
| FFmpeg for Mac, built by Jellyfin | GPLv3 | [8.1.4-1](https://github.com/jellyfin/jellyfin-ffmpeg/tree/v8.1.4-1) |
| FFmpeg for Windows, built by Gyan | GPLv3 | [9.1](https://github.com/FFmpeg/FFmpeg/commit/74e4393595) |
| Bento4 | GPLv2 or later | [1.6.0-641](https://github.com/axiomatic-systems/Bento4/tree/v1.6.0-641) |
| [ExifTool](https://exiftool.org/) by Phil Harvey | GPL or Artistic License | Included |
| [Strawberry Perl](https://strawberryperl.com/), only on Windows | GPL or Artistic License | [Releases](https://strawberryperl.com/releases.html) |
| [Python](https://www.python.org/), built by Astral | PSF License | [Build project](https://github.com/astral-sh/python-build-standalone) |
| qt-faststart from FFmpeg, only on Mac | Public domain | Included |

For Windows, Media Toolkit replaced the manifest in `mp4edit.exe` and `mp4extract.exe` on 2026-12-31, so
that they accept all file names.

The license texts, notices and more source details are in the `runtime-X.Y.Z` folder of each download,
where `X.Y.Z` is the version.
